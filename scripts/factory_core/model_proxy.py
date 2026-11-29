#!/usr/bin/env python3
"""Dark factory model traffic proxy — transparent Anthropic passthrough + request ledger.

Generic reverse proxy for ANTHROPIC_BASE_URL: forwards every request to the real
Anthropic API unchanged (streaming responses forwarded byte-for-byte), while writing
a compact per-request ledger row and optional raw artifacts. See
docs/archive/2026-07-11-transparent-model-proxy-design.md.

Local destination (#558; docs/archive/2026-11-25-hybrid-runtime-adapter-design.md):
when FACTORY_MODEL_ENDPOINT is set, main() resolves the endpoint once at startup through
providers.model_adapter — never providers.preflight(), which needs GH_TOKEN — and exits
non-zero on any problem before binding. A local entry's upstream is its verified base_url;
no code path reaches the cloud default. Interfaces this process must hold for a local
selection: FACTORY_MODEL_ENDPOINT, FACTORY_MODEL_REGISTRY_SHA256, MODEL_PROXY_UPSTREAM
(optional; must equal the entry's base_url when set), ANTHROPIC_BASE_URL and the four
ANTHROPIC_DEFAULT_{OPUS,SONNET,HAIKU,FABLE}_MODEL aliases (checked by the loader), and the
variable named by the entry's secret_reference. The proxy service receives them for the
classify-preview-helper lane only, through run-compose.yml's preview-helper-proxy service
(#634), whose literal entrypoint adds `--intent classify-preview-helper`; dispatching that
intent at all is still gated on #587.
"""
import argparse
import asyncio
import contextlib
import fcntl
import gzip
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timezone

import aiohttp
from aiohttp import web

from factory_core import rotation

LEDGER_PATH = pathlib.Path(
    os.environ.get("MODEL_PROXY_LEDGER_PATH", "/var/lib/dark-factory/request-ledger.jsonl")
)
# Sidecar lock (#634): preview-helper-proxy and factory-model-proxy can share this same
# LEDGER_PATH (the helper mounts scheduler_state but sets no MODEL_PROXY_LEDGER_PATH of its
# own), so rotation and append must be serialized across processes, not just within one. A
# lock file that is never itself rotated/renamed lets append_ledger() hold one lock across
# both steps below, instead of flocking LEDGER_PATH only for the append. The lock path is
# derived from LEDGER_PATH at call time (_ledger_lock_path), so it always sits beside the
# ledger actually being written.
CURRENT_RUN_PATH = pathlib.Path(
    os.environ.get("MODEL_PROXY_CURRENT_RUN_PATH")
    or f"{os.environ.get('CURRENT_RUN_DIR', '/var/lib/dark-factory')}/current-run.json"
)
RAW_ARTIFACT_DIR = pathlib.Path(
    os.environ.get("RAW_ARTIFACT_DIR", "/var/lib/dark-factory/request-artifacts")
)
UPSTREAM = os.environ.get("MODEL_PROXY_UPSTREAM", "https://api.anthropic.com")
PORT = int(os.environ.get("MODEL_PROXY_PORT", "8787"))
DEFAULT_MAX_LEDGER_BYTES = 100 * 1024 * 1024
MAX_LEDGER_BYTES = int(os.environ.get("MODEL_PROXY_MAX_BYTES", str(DEFAULT_MAX_LEDGER_BYTES)))
# The compression swap's wait on the ledger lock (#652 W4); append_ledger's own wait is unbounded.
LEDGER_SWAP_LOCK_SECONDS = 5
# No backup count (#652 W9): rotation keeps every generation, numbered and compressed
# (factory_core/rotation.py); pruning is a manual operator action (docs/configuration.md).
RAW_ARTIFACT_CAPTURE = os.environ.get("RAW_ARTIFACT_CAPTURE", "false").lower() == "true"
RAW_ARTIFACT_RETENTION_DAYS = int(os.environ.get("RAW_ARTIFACT_RETENTION_DAYS", "7"))
SEQ_URL = os.environ.get("SEQ_URL", "http://seq:5341")

# Adapter identity on every ledger row (#558): which code path produced the row.
ADAPTER_ID = "model_proxy/anthropic-messages-passthrough"

# x-factory-correlation carries no secret, but §4.3 puts every correlation header in the
# redaction set; its fields are already ledger columns (#558).
_REDACT_EXACT = {"authorization", "x-api-key", "api-key", "x-factory-correlation"}
_REDACT_PATTERN = re.compile(r"^x-factory-.*-(token|secret)$", re.IGNORECASE)


def redact_headers(headers: dict) -> dict:
    """Return a copy of headers with credential-like values replaced."""
    redacted = {}
    for key, value in headers.items():
        if key.lower() in _REDACT_EXACT or _REDACT_PATTERN.match(key):
            redacted[key] = "[REDACTED]"
        else:
            redacted[key] = value
    return redacted


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_current_run(path=None) -> dict:
    """Best-effort correlation read — never raises, defaults to unknown.

    `stage` is written by entrypoint.sh from INTENT (see Task 7): exact for
    single-phase intents (refine/plan/deconflict/close/fix-main/recheck), "unknown"
    for multi-phase intents (fix/continue) where no investigated Archon data source
    exposes per-node timing — see the plan's Architecture "Stage attribution" note.
    `declared_role` is the dispatching harness's FACTORY_DISPATCH_ROLE, present only when
    set (#559) — pointer-grade, consulted only when an endpoint is selected. `path` defaults
    to CURRENT_RUN_PATH; create_app() passes a per-app one.
    """
    try:
        data = json.loads((CURRENT_RUN_PATH if path is None else path).read_text(encoding="utf-8"))
        return {
            "run_id": data.get("run_id") or "unknown",
            "issue_number": int(data.get("issue_number") or 0),
            "intent": data.get("intent") or "unknown",
            "stage": data.get("stage") or "unknown",
            "declared_role": data.get("role"),
        }
    except Exception:
        return {"run_id": "unknown", "issue_number": 0, "intent": "unknown", "stage": "unknown",
                "declared_role": None}


def _correlation_state(run: dict) -> str:
    """§4.4: the current-run.json pointer is today's only correlation source — never upgraded."""
    return "unknown" if run["run_id"] == "unknown" else "inferred_pointer"


def build_ledger_row(
    *, endpoint, method, model, status, duration_ms, input_tokens, output_tokens,
    cache_read_tokens, cache_creation_tokens, tool_count, tool_bytes, system_bytes,
    request_bytes, largest_tools, streamed, run_id=None, issue_number=None, intent=None,
    stage=None, endpoint_id=None, hosting_location="cloud", role=None, request_id=None,
    failure_class=None, correlation="unknown", adapter_id=ADAPTER_ID, payload_decision=None,
) -> dict:
    return {
        "timestamp": _timestamp(),
        "run_id": run_id or "unknown",
        "issue_number": int(issue_number or 0),
        "intent": intent or "unknown",
        "stage": stage or "unknown",
        "persona": "unknown",
        "endpoint": endpoint,
        "method": method,
        "model": model,
        "status": status,
        "duration_ms": duration_ms,
        "gen_ai.usage.input_tokens": input_tokens,
        "gen_ai.usage.output_tokens": output_tokens,
        "gen_ai.usage.cache_read_input_tokens": cache_read_tokens,
        "gen_ai.usage.cache_creation_input_tokens": cache_creation_tokens,
        "tool_count": tool_count,
        "tool_bytes": tool_bytes,
        "system_bytes": system_bytes,
        "request_bytes": request_bytes,
        "largest_tools": largest_tools,
        "streamed": streamed,
        # Always 0: the proxy is a single-pass forwarder (one inbound request ->
        # one outbound request, never retried at this layer — see requirement 2/3).
        # Claude-Code-level retries/fallbacks arrive as separate HTTP requests and
        # become their own correlated ledger rows; see the Architecture section's
        # "Retry/fallback metadata" note and the rollout doc.
        "retry_count": 0,
        # Request/Result contract columns (#558, contract §4.7). None/"cloud" on the default
        # path; the model column above is the backend model (a local row's served_name).
        "endpoint_id": endpoint_id,
        "hosting_location": hosting_location,
        "role": role,
        "request_id": request_id,
        "failure_class": failure_class,
        "correlation": correlation,
        "adapter_id": adapter_id,
        "payload_decision": payload_decision,
    }


def _ledger_lock_path() -> pathlib.Path:
    return LEDGER_PATH.with_suffix(LEDGER_PATH.suffix + ".lock")


@contextlib.contextmanager
def _ledger_locked():
    """LOCK_EX on the sidecar lock, waited for without bound: append_ledger's wait (#634),
    unchanged by #652. The compression swap does not use it (_ledger_swap_locked)."""
    with open(_ledger_lock_path(), "a", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
        try:
            yield True
        finally:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)


def _ledger_swap_locked():
    """LOCK_EX on the sidecar lock for the compression swap and recovery removals (#652 W4,
    W5), given up after LEDGER_SWAP_LOCK_SECONDS so compression tasks cannot pile up in the
    default executor behind a held lock; the generation is then left plain, still readable."""
    return rotation.locked(_ledger_lock_path(), timeout=LEDGER_SWAP_LOCK_SECONDS)


def append_ledger(row: dict) -> "int | None":
    LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Rotate-and-append under one lock (#634): locking LEDGER_PATH itself only covered the
    # write, so two processes could both pass the rotate check at once and clobber/misplace
    # rows. The lock file is never rotated/renamed, so it stays a stable mutex for both steps.
    with _ledger_locked():
        created = rotation.rotate_locked(LEDGER_PATH, MAX_LEDGER_BYTES)
        with open(LEDGER_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    # #652: the generation this call rotated out, still plain. compress_ledger_generation
    # compresses it with the lock released; _persist_ledger submits that as its own task.
    return created


def compress_ledger_generation(number: int) -> None:
    """Compress ledger generation `number` and run the recovery pass (#652 W3-W5). The ledger
    lock is held only for the brief swap. Never raises; failures are logged."""
    rotation.compress_and_recover(LEDGER_PATH, number, threshold=MAX_LEDGER_BYTES,
                                  lock=_ledger_swap_locked)


def post_seq_ledger(row: dict) -> None:
    payload = {
        "Events": [
            {
                "Timestamp": row.get("timestamp", _timestamp()),
                "Level": "Information",
                "MessageTemplate": "factory.model_proxy.request endpoint={Endpoint} status={Status}",
                "Properties": {
                    "gen_ai.system": "dark-factory-model-proxy",
                    "gen_ai.operation.name": "model_proxy.request",
                    "gen_ai.usage.input_tokens": row.get("gen_ai.usage.input_tokens", 0),
                    "gen_ai.usage.output_tokens": row.get("gen_ai.usage.output_tokens", 0),
                    "Endpoint": row.get("endpoint", ""),
                    "Model": row.get("model", ""),
                    "Status": row.get("status", 0),
                    "DurationMs": row.get("duration_ms", 0),
                    "RunId": row.get("run_id", ""),
                    "IssueNumber": row.get("issue_number", 0),
                    "Intent": row.get("intent", ""),
                    "ToolCount": row.get("tool_count", 0),
                    "ToolBytes": row.get("tool_bytes", 0),
                    "SystemBytes": row.get("system_bytes", 0),
                    "RequestBytes": row.get("request_bytes", 0),
                },
            }
        ]
    }
    endpoint = f"{SEQ_URL.rstrip('/')}/api/events/raw"
    data = json.dumps(payload).encode()
    req = urllib.request.Request(endpoint, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            resp.read()
    except Exception:
        pass  # non-fatal: ledger file was already written


def write_raw_artifact(run_id: str, seq: int, payload: dict) -> None:
    if not RAW_ARTIFACT_CAPTURE:
        return
    run_dir = RAW_ARTIFACT_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / f"{seq}.json").write_text(json.dumps(payload), encoding="utf-8")


def sweep_raw_artifacts() -> None:
    if not RAW_ARTIFACT_DIR.exists():
        return
    cutoff = time.time() - (RAW_ARTIFACT_RETENTION_DAYS * 86400)
    for run_dir in RAW_ARTIFACT_DIR.iterdir():
        if not run_dir.is_dir():
            continue
        try:
            if run_dir.stat().st_mtime < cutoff:
                for f in run_dir.iterdir():
                    f.unlink()
                run_dir.rmdir()
        except OSError:
            continue  # best-effort — a sweep failure must never crash the proxy


_TOKEN_RE = re.compile(rb'"input_tokens"\s*:\s*(\d+)|"output_tokens"\s*:\s*(\d+)')


def _extract_usage_from_bytes(data: bytes) -> dict:
    """Best-effort scan for token usage in a (possibly streamed) SSE/JSON body.

    Non-streaming responses are fully parsed as JSON by the caller; this is the
    fallback used for SSE bodies, where we must not buffer/parse the full stream.
    Returns the LAST matches seen (Anthropic emits running usage updates).
    """
    usage = {"input_tokens": 0, "output_tokens": 0}
    for m in _TOKEN_RE.finditer(data):
        if m.group(1):
            usage["input_tokens"] = int(m.group(1))
        elif m.group(2):
            usage["output_tokens"] = int(m.group(2))
    return usage


def _measure_request(body_bytes: bytes) -> dict:
    tool_count = tool_bytes = system_bytes = 0
    largest_tools = []
    try:
        parsed = json.loads(body_bytes) if body_bytes else {}
        tools = parsed.get("tools") or []
        tool_count = len(tools)
        tool_sizes = [
            {"name": t.get("name", "?"), "bytes": len(json.dumps(t))} for t in tools
        ]
        tool_bytes = sum(t["bytes"] for t in tool_sizes)
        largest_tools = sorted(tool_sizes, key=lambda t: t["bytes"], reverse=True)[:5]
        system = parsed.get("system", "")
        system_bytes = len(system) if isinstance(system, str) else len(json.dumps(system))
    except (json.JSONDecodeError, AttributeError):
        pass
    return {
        "tool_count": tool_count,
        "tool_bytes": tool_bytes,
        "system_bytes": system_bytes,
        "largest_tools": largest_tools,
    }


# Compression tasks in flight (#652 W3): held so a pending future is not garbage-collected.
_PENDING_COMPRESSIONS: set = set()


async def _persist_ledger(row: dict) -> None:
    """Write the ledger row and post it to Seq off the event loop.

    append_ledger does blocking flock/write and post_seq_ledger does a blocking
    urlopen (timeout=5) — run both in the default thread executor so a slow
    disk or unreachable Seq never stalls concurrent streaming requests. A rotation's
    compression (#652 W3) is its own executor task: this request does not wait for it, and
    its failure is logged inside compress_ledger_generation, never raised here.
    """
    loop = asyncio.get_running_loop()
    created = await loop.run_in_executor(None, append_ledger, row)
    if created is not None:
        task = loop.run_in_executor(None, compress_ledger_generation, created)
        _PENDING_COMPRESSIONS.add(task)
        task.add_done_callback(_PENDING_COMPRESSIONS.discard)
    await loop.run_in_executor(None, post_seq_ledger, row)


class _DownstreamGone(Exception):
    """The client side of a proxied response went away mid-write (classified cancellation)."""


# Every failure handle_proxy records as a ledger row; anything else is a bug and propagates.
_HANDLED_ERRORS = (aiohttp.ClientError, TimeoutError, OSError, _DownstreamGone,
                   asyncio.CancelledError)


def _error_body(error_type, message, failure_class, endpoint_id) -> dict:
    return {"error": {"type": error_type, "message": message,
                      "failure_class": failure_class, "endpoint_id": endpoint_id}}


def _decode_scan(scan: bytes, encoding: str) -> bytes:
    """The session runs auto_decompress=False (see _startup), so scans hold raw wire bytes —
    decompress a local copy for parsing; the client receives the untouched stream."""
    if encoding in ("gzip", "deflate"):
        try:
            return gzip.decompress(scan) if encoding == "gzip" else zlib.decompress(scan)
        except (OSError, EOFError, zlib.error):  # EOFError: a truncated/partial gzip member
            pass  # ledger falls back to zero-usage rather than failing the request
    return scan


# The streamed early model check re-parses the buffer on every chunk until it finds the model
# field. message_start is the stream's first event, so past this many buffered bytes it stops
# (a model-less or undecodable stream would otherwise cost O(n^2)); the end-of-stream check
# still runs.
_EARLY_MODEL_SCAN_BYTES = 16 * 1024


async def _write_downstream(response: web.StreamResponse, chunk: bytes) -> None:
    try:
        await response.write(chunk)
    except ConnectionError as exc:  # includes aiohttp.ClientConnectionResetError
        raise _DownstreamGone(str(exc)) from exc


async def handle_proxy(request: web.Request) -> web.StreamResponse:
    start = time.monotonic()
    body_bytes = await request.read()
    measurements = _measure_request(body_bytes)
    model = ""
    try:
        model = (json.loads(body_bytes) if body_bytes else {}).get("model", "")
    except json.JSONDecodeError:
        pass

    correlation = read_current_run(request.app["current_run_path"])
    dest = request.app["local_destination"]
    local = dest is not None and dest["hosting_location"] == "local"
    ma = None
    role = role_reason = None
    role_refused = False
    if dest is not None:
        # Lazy, as in main(): the default cloud path never loads the adapter (#558) or the
        # role binding (#559), so a pointer's declared role is never consulted there.
        from factory_core.providers import model_adapter as ma
        from factory_core.providers import role_isolation
        role, role_reason = role_isolation.bind_dispatch_role(
            dest["hosting_location"], correlation["declared_role"])
        role_refused = role_reason in role_isolation.REFUSALS
    # Request/Result ledger columns (#558). role is the bound dispatch role (#559): actor on
    # every local row, adapter-refused rows included; the declared role (or None) on a selected
    # cloud entry; None on a role refusal and on the default path. request_id exists once a
    # request is signed.
    columns = {
        "endpoint_id": dest["endpoint_id"] if dest else None,
        "hosting_location": dest["hosting_location"] if dest else "cloud",
        "role": role,
        "request_id": None,
        "correlation": _correlation_state(correlation),
        "payload_decision": dict(dest["payload_decision"]) if dest else None,
    }

    def _row(status, failure_class, *, usage=None, streamed=False):
        usage = usage or {}
        return build_ledger_row(
            endpoint=request.path, method=request.method, model=model, status=status,
            duration_ms=int((time.monotonic() - start) * 1000),
            input_tokens=usage.get("input_tokens", 0),
            output_tokens=usage.get("output_tokens", 0),
            cache_read_tokens=0, cache_creation_tokens=0, streamed=streamed,
            request_bytes=len(body_bytes), **measurements,
            run_id=correlation["run_id"], issue_number=correlation["issue_number"],
            intent=correlation["intent"], stage=correlation["stage"],
            failure_class=failure_class, **columns,
        )

    if role_refused:
        # #559: a declared role this destination may not carry — refused before any outbound
        # call, on a local and a selected cloud entry alike; never coerced to another role.
        message = (f"dispatch role refused on {dest['hosting_location']} endpoint "
                   f"'{dest['endpoint_id']}': {role_reason}")
        await _persist_ledger(_row(403, ma.DESTINATION_POLICY_DENIAL))
        return web.json_response(
            _error_body(ma.REFUSAL_TYPE, message, ma.DESTINATION_POLICY_DENIAL,
                        dest["endpoint_id"]),
            status=403)

    if local:
        # Every refusal happens here, before any outbound call (spec Req. 9, 10, 4).
        try:
            ma.check_request(dest, request.method, request.path, body_bytes)
            fwd_headers = ma.strip_and_sign_headers(dict(request.headers), dest)
        except ma.AdapterRefusal as refusal:
            await _persist_ledger(_row(refusal.status, refusal.failure_class))
            return web.json_response(
                _error_body(ma.REFUSAL_TYPE, refusal.message, refusal.failure_class,
                            dest["endpoint_id"]),
                status=refusal.status)
        header_value, envelope = ma.build_correlation(dest, correlation, role)
        fwd_headers[ma.CORRELATION_HEADER] = header_value
        columns["role"], columns["request_id"] = envelope["role"], envelope["request_id"]
        bounds = ma.resolve_timeout(dest)
        # The verified entry's base_url — never UPSTREAM (spec Req. 3).
        upstream_url = f"{dest['upstream'].rstrip('/')}{request.path_qs}"
        # sock_read stays None: aiohttp runs it before the first byte too, which would cap
        # time_to_first_token at idle. Both ride the rolling deadline below (§4.6).
        timeout = aiohttp.ClientTimeout(total=bounds["total"], connect=bounds["connect"],
                                        sock_read=None)
        first_token_seconds, idle_seconds = bounds["time_to_first_token"], bounds["idle"]
        handled = _HANDLED_ERRORS + (ma.AdapterRefusal,)
    else:
        upstream_url = f"{UPSTREAM.rstrip('/')}{request.path_qs}"
        fwd_headers = {k: v for k, v in request.headers.items() if k.lower() != "host"}
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10)
        first_token_seconds = idle_seconds = None
        handled = _HANDLED_ERRORS

    session = request.app["client_session"]
    loop = asyncio.get_running_loop()
    response = None
    usage_scan = bytearray()
    # One rolling upstream-wait deadline (§4.6): time_to_first_token until the first body
    # byte, then idle_seconds per wait between chunks; disarmed while a chunk is written
    # downstream. asyncio.timeout(None) is never re-armed on the cloud path, so never fires.
    deadline = asyncio.timeout(first_token_seconds)
    first_byte_seen = False

    def _got_chunk():
        nonlocal first_byte_seen
        first_byte_seen = True
        deadline.reschedule(None)

    def _await_next_chunk():
        if idle_seconds is not None:
            deadline.reschedule(loop.time() + idle_seconds)

    try:
        async with deadline:
            async with session.request(
                request.method, upstream_url, headers=fwd_headers, data=body_bytes,
                timeout=timeout, allow_redirects=not local,
            ) as upstream_resp:
                encoding = upstream_resp.headers.get("Content-Encoding", "").lower()
                is_streamed = "text/event-stream" in upstream_resp.headers.get("Content-Type", "")
                if local:
                    ma.check_response_status(upstream_resp.status)
                if local and not is_streamed:
                    # Buffered, so a malformed body is refused with a real error before prepare().
                    async for chunk in upstream_resp.content.iter_any():
                        _got_chunk()
                        usage_scan.extend(chunk)
                        _await_next_chunk()
                    deadline.reschedule(None)
                    scan = _decode_scan(bytes(usage_scan), encoding)
                    ma.check_json_body(upstream_resp.status, scan)
                    # #559: refused before prepare(), so the client gets a real error body.
                    ma.check_response_model(dest, scan, streamed=False)
                response = web.StreamResponse(
                    status=upstream_resp.status, headers=upstream_resp.headers
                )
                await response.prepare(request)
                if local and not is_streamed:
                    await _write_downstream(response, bytes(usage_scan))
                else:
                    model_confirmed = False
                    async for chunk in upstream_resp.content.iter_any():
                        _got_chunk()
                        if (local and not model_confirmed
                                and len(usage_scan) < _EARLY_MODEL_SCAN_BYTES):
                            # #559: check as soon as the message_start frame is buffered —
                            # before this chunk (which carries it) is forwarded — so a
                            # fallback/swapped model is refused right away, not after
                            # message_stop has already reached the client looking complete.
                            candidate = _decode_scan(bytes(usage_scan) + chunk, encoding)
                            model_confirmed = ma.check_response_model(
                                dest, candidate, streamed=True)
                        await _write_downstream(response, chunk)
                        usage_scan.extend(chunk)
                        _await_next_chunk()
                    deadline.reschedule(None)
                    if local:
                        scan = _decode_scan(bytes(usage_scan), encoding)
                        ma.check_sse_complete(upstream_resp.status, scan)
                        if not model_confirmed:
                            # message_start never arrived (or decoding never caught up,
                            # e.g. a gzip stream): fall back to the full-body check.
                            ma.check_response_model(dest, scan, streamed=True)
                await response.write_eof()
    except handled as exc:
        prepared = response is not None and response.prepared
        if prepared and request.transport is not None:
            # No JSON error can follow a prepared response: abort without a clean EOF so the
            # client sees a truncated stream, never one that looks complete (spec Req. 12).
            request.transport.abort()
        failure_class = None
        if ma is not None:
            expired = deadline.expired()
            failure_class = ma.classify_failure(
                exc, ttft_expired=expired and not first_byte_seen,
                idle_expired=expired and first_byte_seen,
                downstream_gone=isinstance(exc, _DownstreamGone))
        refusal = ma is not None and isinstance(exc, ma.AdapterRefusal)
        status = exc.status if refusal else 504
        # Shielded: a cancelled handler still records its row (§4.6: never a silent hang).
        await asyncio.shield(_persist_ledger(_row(status, failure_class)))
        if isinstance(exc, asyncio.CancelledError):
            raise  # never swallowed
        if prepared:
            # The aborted response is all the client gets; aiohttp's finish_response() absorbs
            # the write_eof() ConnectionError quietly (re-raising would log a traceback).
            return response
        if refusal:
            return web.json_response(
                _error_body(ma.REFUSAL_TYPE, exc.message, failure_class, columns["endpoint_id"]),
                status=status)
        return web.json_response(
            _error_body("factory_model_proxy_upstream_error", f"upstream request failed: {exc}",
                        failure_class, columns["endpoint_id"]),
            status=504)

    scan_bytes = _decode_scan(bytes(usage_scan), encoding)
    if is_streamed:
        usage = _extract_usage_from_bytes(scan_bytes)
    else:
        try:
            usage = json.loads(scan_bytes).get("usage", {})
            usage = {
                "input_tokens": usage.get("input_tokens", 0),
                "output_tokens": usage.get("output_tokens", 0),
            }
        except json.JSONDecodeError:
            usage = {"input_tokens": 0, "output_tokens": 0}

    failure_class = ma.status_failure_class(upstream_resp.status) if local else None
    await _persist_ledger(_row(upstream_resp.status, failure_class, usage=usage,
                               streamed=is_streamed))

    if RAW_ARTIFACT_CAPTURE:
        seq = int(time.time() * 1000)
        artifact = {
            "request_headers": redact_headers(dict(request.headers)),
            "request_path": request.path,
            "request_body": body_bytes.decode("utf-8", errors="replace"),
            "response_status": upstream_resp.status,
            "response_headers": redact_headers(dict(upstream_resp.headers)),
            # scan_bytes holds the full forwarded response (decompressed locally when
            # the upstream was gzip/deflate; the client got the raw wire bytes) —
            # requirement 6 asks for request/response artifacts, so persist both
            # sides, not request-only.
            "response_body": scan_bytes.decode("utf-8", errors="replace"),
        }
        if local:
            # What actually left for the local endpoint: signed and correlated, redacted (#558).
            artifact["forwarded_request_headers"] = redact_headers(fwd_headers)
        write_raw_artifact(correlation["run_id"], seq, artifact)
    return response


def create_app(destination=None, current_run_path=None) -> web.Application:
    app = web.Application()
    app["client_session"] = None
    # The endpoint resolved once at startup (#558); None on the cloud-default path.
    app["local_destination"] = destination
    # This app's correlation pointer (#559); None reads the module-level CURRENT_RUN_PATH.
    app["current_run_path"] = current_run_path
    app.router.add_route("*", "/{tail:.*}", handle_proxy)

    async def _startup(app):
        # Must be built here, not in create_app() itself: create_app() runs
        # synchronously in main() before web.run_app() creates and starts its
        # own event loop, so a session built eagerly binds to the wrong loop.
        # auto_decompress=False: upstream headers (Content-Encoding/Content-Length)
        # are forwarded verbatim, so the body must stay the raw wire bytes too —
        # otherwise compressed non-streaming responses reach the client as
        # plaintext under a gzip header with the compressed length.
        app["client_session"] = aiohttp.ClientSession(auto_decompress=False)

    async def _cleanup(app):
        if app["client_session"] is not None:
            await app["client_session"].close()

    app.on_startup.append(_startup)
    app.on_cleanup.append(_cleanup)
    return app


def _parse_args(argv):
    parser = argparse.ArgumentParser(prog="factory_core.model_proxy", allow_abbrev=False)
    # Written only in run-compose.yml's preview-helper-proxy entrypoint (#634); never read from
    # the environment. Present at all (even "") means a helper proxy: no cloud fallback.
    parser.add_argument("--intent", default=None,
                        help="the dispatch intent this proxy serves (preview-helper-proxy only)")
    return parser.parse_args(argv)


def _same_proxy_address(a: str, b: str) -> bool:
    """True when two base_urls name the same host:port (#634).

    A bare `.rstrip("/")` string compare misses a scheme-relative or casing mismatch, e.g.
    `http://preview-helper-proxy:8787/v1` or `http://PREVIEW-HELPER-PROXY:8787` against
    `http://preview-helper-proxy:8787` — both reach the same socket. Compare the parsed
    hostname (case-insensitively) and port instead; the path/scheme are irrelevant here.
    """
    pa, pb = urllib.parse.urlsplit(a), urllib.parse.urlsplit(b)
    return (pa.hostname or "").lower() == (pb.hostname or "").lower() and pa.port == pb.port


def main(argv=None) -> None:
    # argv None means no arguments, never sys.argv: callers that pass nothing get today's
    # behaviour (#634). The module entry point below passes sys.argv[1:].
    args = _parse_args([] if argv is None else argv)
    destination = None
    endpoint_id = os.environ.get("FACTORY_MODEL_ENDPOINT")
    if args.intent is not None and not endpoint_id:
        print(f"factory-model-proxy: --intent {args.intent!r} is given but "
              "FACTORY_MODEL_ENDPOINT is not set — a helper proxy never falls back to the "
              "cloud default", file=sys.stderr)
        sys.exit(1)
    if endpoint_id:
        # Lazy: the default cloud path never loads the adapter or registry code (#558).
        from factory_core.providers import model_adapter, model_endpoint
        try:
            destination = model_adapter.resolve_local_destination(
                model_endpoint.staged_registry_dir(), endpoint_id, intent=args.intent)
        except model_adapter.DestinationError as e:
            for problem in e.problems:
                print(f"factory-model-proxy: {problem}", file=sys.stderr)
            sys.exit(1)
        if args.intent is not None:
            # A helper proxy serves one verified local entry or nothing (#634): a cloud entry
            # would otherwise bind as a passthrough to UPSTREAM.
            problem = None
            if destination["hosting_location"] != "local":
                problem = (f"--intent {args.intent!r} needs a local endpoint, but "
                           f"'{destination['endpoint_id']}' is "
                           f"hosting_location={destination['hosting_location']} — a helper "
                           "proxy never forwards to the cloud default")
            elif _same_proxy_address(destination["upstream"],
                                     model_endpoint.HELPER_PROXY_BASE_URL):
                problem = (f"endpoint '{destination['endpoint_id']}' base_url is the helper "
                           "proxy's own address — a proxy must never forward to its own address")
            if problem:
                print(f"factory-model-proxy: {problem}", file=sys.stderr)
                sys.exit(1)
    sweep_raw_artifacts()
    web.run_app(create_app(destination), port=PORT)


if __name__ == "__main__":
    main(sys.argv[1:])
