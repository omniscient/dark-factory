#!/usr/bin/env python3
"""
Dark factory run record — writes per-stage verdicts to runs.jsonl and Seq.

Two subcommands:
  record   — write one event line (called from entrypoint or on_failure trap)
  assemble — end-of-run aggregation from artifact files + archon cost JSON
"""

import argparse
import fcntl
import gzip
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import tempfile
import traceback
import urllib.error
import urllib.request
import zlib
from datetime import datetime, timezone

from . import model_proxy
from . import rotation
from . import session_usage
from . import verdict as _verdict
from .failure_taxonomy import class_for_signature

SCHEDULER_STATE_DIR = pathlib.Path(os.environ.get("SCHEDULER_STATE_DIR", "/var/lib/dark-factory"))
JSONL_PATH = SCHEDULER_STATE_DIR / "runs.jsonl"
SEQ_URL = os.environ.get("SEQ_URL", "http://seq:5341")

POLICY_VERSION = "1.2"
GATE_STAGE_NAMES = ("validation", "conformance", "review")
_BLOCKING_VERDICTS = {
    "validation": {"FAIL"},
    "conformance": {"BLOCKED"},
    "review": {"BLOCKED"},
}
CONFORMANCE_CYCLE_PENALTY = 0.10
REVIEW_ADVISORY_PENALTY = 0.05
SCORE_FLOOR = 0.25

# run_id is embedded in an on-disk path (artifacts_root / run_id / "run-record.json");
# reject anything that isn't a plain path segment before joining, so a crafted run_id
# (e.g. containing "..", "/") can't traverse outside artifacts_root.
_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _run_record_path(artifacts_root: pathlib.Path, run_id: str) -> "pathlib.Path | None":
    if not run_id or not _SAFE_RUN_ID_RE.fullmatch(run_id):
        return None
    return artifacts_root / run_id / "run-record.json"


def _durable_run_record_path(run_id: str) -> "pathlib.Path | None":
    if not run_id or not _SAFE_RUN_ID_RE.fullmatch(run_id):
        return None
    return SCHEDULER_STATE_DIR / "run-records" / f"{run_id}.json"


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _append_jsonl(record: dict) -> None:
    JSONL_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(JSONL_PATH, "a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            fh.write(json.dumps(record) + "\n")
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def append_stop_record(record: dict) -> None:
    """Public wrapper for a breaker stop-condition audit row (#198 R8) — writes to
    runs.jsonl only, no Seq post (unlike cmd_record/_post_seq, which are for actual
    run verdicts, not breaker decisions)."""
    _append_jsonl(record)


def _post_seq(record: dict) -> None:
    payload = {
        "Events": [
            {
                "Timestamp": record.get("timestamp", _timestamp()),
                "Level": "Information",
                "MessageTemplate": (
                    "factory.stage.{Stage} verdict={Verdict} issue=#{IssueNumber}"
                ),
                "Properties": {
                    "gen_ai.system": record.get("gen_ai.system", "dark-factory"),
                    "gen_ai.operation.name": record.get(
                        "gen_ai.operation.name",
                        f"stage.{record.get('stage', 'unknown')}",
                    ),
                    "gen_ai.usage.input_tokens": record.get("gen_ai.usage.input_tokens"),
                    "gen_ai.usage.output_tokens": record.get("gen_ai.usage.output_tokens"),
                    "Stage": record.get("stage", ""),
                    "Verdict": record.get("verdict", ""),
                    "IssueNumber": record.get("issue_number", 0),
                    "Intent": record.get("intent", ""),
                    "RunId": record.get("run_id", ""),
                    "CostUsd": record.get("cost_usd"),
                    "DurationMs": record.get("duration_ms"),
                },
            }
        ]
    }
    _post_seq_raw(payload)


def _post_seq_raw(payload: dict) -> None:
    endpoint = f"{SEQ_URL.rstrip('/')}/api/events/raw"
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        endpoint, data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            resp.read()
    except Exception:
        pass  # non-fatal: Seq is always best-effort, whether or not the local ledger write succeeded


def cmd_record(args) -> None:
    details: dict = {}
    for kv in args.detail or []:
        k, _, v = kv.partition("=")
        if v.isdigit():
            details[k] = int(v)
        else:
            try:
                details[k] = float(v)
            except ValueError:
                details[k] = v

    record: dict = {
        "run_id": args.run_id,
        "issue_number": args.issue,
        "intent": args.intent,
        "stage": args.stage,
        "verdict": args.verdict,
        # Who produced this row: "factory" (default, every existing caller) or
        # "target-loop:<name>" for rows written on behalf of a target loop (#199/#378).
        # getattr so callers that build a bare Namespace without the flag keep working.
        "origin": getattr(args, "origin", None) or "factory",
        "side_effect_level": getattr(args, "side_effect_level", None) or 1,
        "side_effect_profile": getattr(args, "side_effect_profile", None) or "unknown",
        "gen_ai.system": "dark-factory",
        "gen_ai.operation.name": f"stage.{args.stage}",
        "gen_ai.usage.input_tokens": args.tokens_in,
        "gen_ai.usage.output_tokens": args.tokens_out,
        "cost_usd": args.cost_usd,
        "duration_ms": args.duration_ms,
        "timestamp": _timestamp(),
    }
    if details:
        record["detail"] = details

    try:
        _append_jsonl(record)
    except OSError as exc:
        print(f"run-record: ledger append failed ({JSONL_PATH}): {exc}", file=sys.stderr)
        _post_seq(record)  # best-effort — the only remaining place this verdict can land
        emit_health_event(
            "factory.run_record.ledger_write_failed",
            record["issue_number"], record["run_id"],
            {"stage": record["stage"], "path": str(JSONL_PATH), "error": str(exc)[:500]},
        )
        raise
    _post_seq(record)


def emit_health_event(event: str, issue: int, run_id: str, detail: dict) -> None:
    """Non-blocking recurrence-detection signal (df#300), callable in-process.

    Used by both the `run-record health-event` CLI subcommand (cmd_health_event,
    unchanged behavior) and cli.py's `cost-report-check` handler (#182).
    """
    payload = {
        "Events": [
            {
                "Timestamp": _timestamp(),
                "Level": "Warning",
                "MessageTemplate": "{Event} issue=#{IssueNumber} run={RunId}",
                "Properties": {
                    "Event": event,
                    "IssueNumber": issue,
                    "RunId": run_id,
                    **detail,
                },
            }
        ]
    }
    try:
        _post_seq_raw(payload)
    except Exception:
        pass  # non-fatal: this is best-effort observability, not a gate


def cmd_health_event(args) -> None:
    """Lightweight, non-blocking recurrence-detection signal (df#300).

    Distinct from cmd_record's per-stage events: this is a named incident signal
    (e.g. 'factory.cost_report.missing'), not a stage verdict, so it gets its own
    MessageTemplate rather than overloading Stage/Verdict fields with an event name.
    """
    details: dict = {}
    for kv in args.detail or []:
        k, _, v = kv.partition("=")
        details[k] = v
    emit_health_event(args.event, args.issue, args.run_id, details)


def _iter_json_documents(text: str):
    """Yield each top-level JSON value in text (mirrors `jq -s`).

    `archon workflow cost --json` emits the run as a single PRETTY-PRINTED
    (multi-line, indent=2) object; `--quiet` suppresses its pino log lines.
    Parsing line-by-line breaks on the indented object — every fragment is
    invalid JSON — so decode the stream value-by-value with raw_decode and
    resync to the next line on any non-JSON noise (e.g. a leaked pino line).
    """
    decoder = json.JSONDecoder()
    i, n = 0, len(text)
    while i < n:
        while i < n and text[i] in " \t\r\n":
            i += 1
        if i >= n:
            break
        try:
            obj, end = decoder.raw_decode(text, i)
        except json.JSONDecodeError:
            nl = text.find("\n", i)
            if nl == -1:
                break
            i = nl + 1
            continue
        yield obj
        i = end


def _find_run_obj(content: str) -> "dict | None":
    """Scan already-read JSON document text for the first object carrying a run id."""
    for obj in _iter_json_documents(content):
        candidates = obj if isinstance(obj, list) else [obj]
        for cand in candidates:
            if isinstance(cand, dict) and (cand.get("run_id") or cand.get("runId")):
                return cand
    return None


def _node_cost(n: dict):
    """A node's reported cost. A key present with a null value is an unknown cost (a
    local-routed node, #558, contract §4.10) and stays None; an absent key stays 0."""
    value = n.get("costUsd") or n.get("cost_usd")
    if value:
        return value
    if any(n.get(k) is not None for k in ("costUsd", "cost_usd")):
        return 0  # a reported zero stays a zero
    if "costUsd" in n or "cost_usd" in n:
        return None
    return 0


# The Claude Agent SDK's ModelUsage keys (#645) -> a node's `models` entry keys.
_ARCHON_MODEL_USAGE_KEYS = (
    ("inputTokens", "input_tokens"),
    ("outputTokens", "output_tokens"),
    ("cacheReadInputTokens", "cache_read_input_tokens"),
    ("cacheCreationInputTokens", "cache_creation_input_tokens"),
    ("costUSD", "cost_usd"),
)


def _archon_models(model_usage) -> list:
    """One `models` entry per modelUsage key, the model ID unmodified (#645 requirement 6).
    A value that is not an object (the placeholder 1 in older fixtures) yields the ID alone."""
    if not isinstance(model_usage, dict):
        return []
    out = []
    for model_id in sorted(k for k in model_usage if isinstance(k, str) and k):
        usage = model_usage[model_id]
        entry = {"model": model_id}
        if isinstance(usage, dict):
            for src, dst in _ARCHON_MODEL_USAGE_KEYS:
                value = usage.get(src)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    entry[dst] = value
        out.append(entry)
    return out


def _models_field(models) -> str:
    """A node's `model` string: the full ID, several sorted and joined with ",", or ""."""
    return ",".join(sorted({m["model"] for m in models or [] if m.get("model")}))


def _nodes_from_run_obj(run_obj: dict) -> list:
    """Map a run object's nodes to OTel field names."""
    nodes = []
    for n in run_obj.get("nodes") or []:
        models = _archon_models(n.get("modelUsage") or n.get("model_usage") or {})
        node = {
            "node_id": n.get("nodeId") or n.get("node_id", ""),
            "model": _models_field(models),
            "gen_ai.usage.input_tokens": (
                n.get("inputTokens") or n.get("input_tokens") or 0
            ),
            "gen_ai.usage.output_tokens": (
                n.get("outputTokens") or n.get("output_tokens") or 0
            ),
            "cost_usd": _node_cost(n),
            "duration_ms": n.get("durationMs") or n.get("duration_ms") or 0,
        }
        if models:
            node["models"] = models   # the Archon fallback (#645); usage_source set later
        nodes.append(node)
    return nodes


def _parse_archon_cost(path: pathlib.Path) -> list:
    """Map archon workflow cost JSON nodes to OTel field names."""
    if path is None or not path.exists():
        return []
    try:
        content = path.read_text(encoding="utf-8").strip()
        if not content:
            return []
        run_obj = _find_run_obj(content)
        if run_obj is None:
            return []
        return _nodes_from_run_obj(run_obj)
    except Exception:
        return []


def _parse_archon_cost_with_capture(
    path: "pathlib.Path | None", *, exit_code: int, stderr_text: str
) -> "tuple[list, dict]":
    """Like _parse_archon_cost, but distinguishes "archon ran fine, genuinely zero
    nodes" from "the command errored / its output didn't parse" (df#300).

    ok=False when: nonzero exit code, OR the file is missing/empty/unparseable.
    ok=True when: exit_code==0 AND a run object was found (nodes may still be []
    if archon itself reports no nodes — that is a legitimate zero, not a capture
    failure).
    """
    stderr_excerpt = (stderr_text or "").strip()[-2000:]
    if exit_code != 0:
        return [], {"ok": False, "exit_code": exit_code, "stderr_excerpt": stderr_excerpt}

    if path is None or not path.exists():
        return [], {"ok": False, "exit_code": exit_code, "stderr_excerpt": stderr_excerpt}

    try:
        content = path.read_text(encoding="utf-8").strip()
    except OSError:
        return [], {"ok": False, "exit_code": exit_code, "stderr_excerpt": stderr_excerpt}

    if not content:
        return [], {"ok": False, "exit_code": exit_code, "stderr_excerpt": stderr_excerpt}

    run_obj = _find_run_obj(content)

    if run_obj is None:
        return [], {"ok": False, "exit_code": exit_code, "stderr_excerpt": stderr_excerpt}

    nodes = _nodes_from_run_obj(run_obj)
    return nodes, {"ok": True, "exit_code": exit_code, "stderr_excerpt": stderr_excerpt}


# --- Per-node cost capture (#453) -------------------------------------------------
# The workflow YAML Archon actually executes: the clone's own copy, else the baked one
# (entrypoint.sh copies the baked workflows into a target clone that has none).
WORKFLOW_YAML_REL = pathlib.Path(".archon") / "workflows" / "archon-dark-factory.yaml"
BAKED_WORKFLOW_PATH = pathlib.Path("/opt/dark-factory/workflows/archon-dark-factory.yaml")
_NODE_TYPE_KEYS = ("command", "prompt", "bash")
_AI_NODE_TYPES = ("command", "prompt")
# Archon's `archon workflow run` progress line: `[<command ?? id>] Started|Completed (..)|
# Failed: ..|Skipped (..)`. Anchored at line start; the token must be a known name. Each
# event word is also anchored to its exact trailing shape (bare end-of-line for Started,
# "(" for Completed/Skipped, ":" for Failed) so a streamed agent/tool line that merely
# starts with e.g. "[implement] Started <more text>" is not mistaken for Archon's own
# progress line (df#453 advisory).
_NODE_LOG_RE = re.compile(
    r"^\[([A-Za-z0-9_-]+)\]\s+"
    r"(Started(?=\s*$)|Completed(?=\s*\()|Failed(?=:)|Skipped(?=\s*\())"
)


def _load_workflow_node_maps(clone_dir) -> "tuple[dict, dict] | None":
    """(node_id -> "command"|"prompt"|"bash", log token -> node_id), or None.

    Archon names a command: node by its command: value in its log lines
    (`[dark-factory-implement] Started` for id `implement`) and every other node by its
    id:, so both are log tokens. A token two nodes claim is dropped as ambiguous. None
    when neither the clone's nor the baked workflow YAML loads — node types are then
    unknown and nothing may be classified (an unknown type is never treated as bash).
    """
    try:
        import yaml
    except ImportError:
        return None
    for path in (pathlib.Path(clone_dir or ".") / WORKFLOW_YAML_REL, BAKED_WORKFLOW_PATH):
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        wf_nodes = doc.get("nodes") if isinstance(doc, dict) else None
        if not isinstance(wf_nodes, list):
            continue
        node_types: dict = {}
        log_tokens: dict = {}
        ambiguous: set = set()
        for n in wf_nodes:
            if not isinstance(n, dict) or not isinstance(n.get("id"), str):
                continue
            node_id = n["id"]
            kind = next((k for k in _NODE_TYPE_KEYS if k in n), None)
            if kind:
                node_types[node_id] = kind
            names = [node_id]
            if isinstance(n.get("command"), str):
                names.append(n["command"])
            for name in names:
                if log_tokens.get(name, node_id) != node_id:
                    ambiguous.add(name)
                log_tokens[name] = node_id
        for name in ambiguous:
            log_tokens.pop(name, None)
        if node_types:
            return node_types, log_tokens
    return None


def _parse_node_log(log_file, log_tokens: dict) -> "dict | None":
    """node_id -> last Started/Completed/Failed event from the tee'd
    `archon workflow run` output ($TMP_OUT), in first-seen order; Skipped only when it is
    the node's sole event. None when the file is absent/unreadable or no line names a
    known node.

    The log also carries every agent's streamed output, so a line start is a real "\n"
    only (a trailing "\r" is dropped): a bare "\r" or a Unicode separator such as U+2028
    inside agent prose does not begin a line. A node that ran never reads as Skipped: a
    Skipped line seen alongside a Started/Completed/Failed one for the same node is
    ignored, so a prose `[<name>] Skipped (..)` line cannot turn a node whose usage Archon
    lost back into a genuine zero (the #388 shape).
    """
    if not log_file:
        return None
    try:
        text = pathlib.Path(log_file).read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return None
    events: dict = {}
    for line in text.split("\n"):
        m = _NODE_LOG_RE.match(line[:-1] if line.endswith("\r") else line)
        if not m or m.group(1) not in log_tokens:
            continue
        node_id, event = log_tokens[m.group(1)], m.group(2)
        if event == "Skipped" and events.get(node_id, "Skipped") != "Skipped":
            continue
        events[node_id] = event
    return events or None


def _classify_node_capture(nodes: list, node_types: dict, log_events: "dict | None") -> "tuple[list, list]":
    """Mark each node cost_capture completed/missing (#453). Returns (nodes, missing).

    A reported command:/prompt: node with all-zero usage lost its usage in Archon: it is
    missing/no_usage_reported with null cost/tokens (duration kept). A bash: zero is real.
    With a parsed log, a command:/prompt: node that started but is absent from the cost
    report is appended as missing/not_in_cost_report; a Skipped node never ran and is not
    emitted, and an absent bash: node spent nothing and is not emitted either. A node that
    IS reported (present in the cost report, e.g. a `when:`-gated node Archon still lists
    with zero usage) but whose only log event is Skipped never ran either, so its zero is
    genuine, not a missing-capture — it is left as completed rather than flagged missing
    (_parse_node_log reports Skipped only for a node with no other event).
    """
    out: list = []
    missing: list = []
    for node in nodes:
        node = dict(node)
        zero = not any(
            node.get(k)
            for k in ("cost_usd", "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens")
        )
        skipped = (log_events or {}).get(node.get("node_id")) == "Skipped"
        if node_types.get(node.get("node_id")) in _AI_NODE_TYPES and zero and not skipped:
            node.update({
                "gen_ai.usage.input_tokens": None,
                "gen_ai.usage.output_tokens": None,
                "cost_usd": None,
                "cost_capture": "missing",
                "reason": "no_usage_reported",
            })
            missing.append({"node_id": node.get("node_id", ""), "reason": "no_usage_reported"})
        elif node.get("cost_usd") is None:
            # Reported, but its cost is unknown (#558): tokens kept, and the null cost
            # nulls every cost total it joins instead of reading as 0.
            node["cost_capture"] = "cost_unknown"
        else:
            node["cost_capture"] = "completed"
        out.append(node)
    reported = {n.get("node_id") for n in nodes}
    for node_id, event in (log_events or {}).items():
        if node_id in reported or event == "Skipped" or node_types.get(node_id) not in _AI_NODE_TYPES:
            continue
        out.append({
            "node_id": node_id,
            "model": "",
            "gen_ai.usage.input_tokens": None,
            "gen_ai.usage.output_tokens": None,
            "cost_usd": None,
            "duration_ms": None,
            "cost_capture": "missing",
            "reason": "not_in_cost_report",
        })
        missing.append({"node_id": node_id, "reason": "not_in_cost_report"})
    return out, missing


def _sum_usage(nodes: list) -> "tuple":
    # An unknown (null) cost is not zero (#558): any one makes the cost sum null.
    costs = [n.get("cost_usd", 0) for n in nodes]
    return (
        sum(n.get("gen_ai.usage.input_tokens", 0) for n in nodes),
        sum(n.get("gen_ai.usage.output_tokens", 0) for n in nodes),
        None if any(c is None for c in costs) else sum(costs),
    )


def _capture_totals(nodes: list, *, capture_ok: bool, clone_dir, archon_log_file,
                    issue: int, run_id: str) -> "tuple[list, dict]":
    """Classify per-node cost capture and build run-record totals (#453).

    totals.cost_usd/token totals keep their fully-measured meaning: null when capture
    failed (df#300) or is partial. known_* sum only completed nodes. Emits one
    non-blocking health event per missing node, plus one when the workflow YAML or the
    node log is unavailable.
    """
    totals = {
        "gen_ai.usage.input_tokens": None,
        "gen_ai.usage.output_tokens": None,
        "cost_usd": None,
        "cost_capture": "unavailable",
        "node_log": "unavailable",
        "known_cost_usd": None,
        "known_input_tokens": None,
        "known_output_tokens": None,
        "missing_nodes": [],
    }
    if not capture_ok:
        return nodes, totals

    maps = _load_workflow_node_maps(clone_dir)
    if maps is None:
        emit_health_event(
            "factory.cost_report.node_types_unavailable", issue, run_id,
            {"clone_dir": str(clone_dir)},
        )
        tin, tout, cost = _sum_usage(nodes)
        totals.update({
            "gen_ai.usage.input_tokens": tin,
            "gen_ai.usage.output_tokens": tout,
            "cost_usd": cost,
            "cost_capture": "unknown",
        })
        return nodes, totals

    node_types, log_tokens = maps
    log_events = _parse_node_log(archon_log_file, log_tokens)
    if log_events is None:
        emit_health_event(
            "factory.cost_report.node_log_unavailable", issue, run_id,
            {"archon_log_file": str(archon_log_file or "")},
        )
    nodes, missing = _classify_node_capture(nodes, node_types, log_events)
    for entry in missing:
        emit_health_event("factory.cost_report.node_missing", issue, run_id, dict(entry))

    counted = [n for n in nodes if n.get("cost_capture") in ("completed", "cost_unknown")]
    priced = [n for n in counted if n.get("cost_capture") == "completed"]
    known_in, known_out, _ = _sum_usage(counted)
    # A cost_unknown node (#558) is excluded from the known cost like a missing node; with no
    # priced node to bound it, the known cost is unknown (null) — never a fabricated 0.
    known_cost = _sum_usage(priced)[2] if priced or not counted else None
    cost_unknown = len(priced) != len(counted)
    complete = not missing
    totals.update({
        "gen_ai.usage.input_tokens": known_in if complete else None,
        "gen_ai.usage.output_tokens": known_out if complete else None,
        "cost_usd": known_cost if complete and not cost_unknown else None,
        "cost_capture": "complete" if complete else "partial",
        "node_log": "unavailable" if log_events is None else "parsed",
        "known_cost_usd": known_cost,
        "known_input_tokens": known_in,
        "known_output_tokens": known_out,
        "missing_nodes": missing,
    })
    return nodes, totals


# --- Model, cache-token and cost capture (#645) -------------------------------------
_USAGE_CACHE_KEYS = ("cache_read_input_tokens", "cache_creation_input_tokens")


def _called_model(node: dict, node_types: "dict | None", windows: dict) -> bool:
    """Whether a node called a model: a command:/prompt: node that ran (a log window, a
    reported usage, or a missing-capture mark). With no workflow YAML, any reported usage."""
    reported = bool(
        node.get("gen_ai.usage.input_tokens") or node.get("gen_ai.usage.output_tokens")
        or node.get("cost_usd") or node.get("models")
    )
    if node_types is None:
        return reported
    node_id = node.get("node_id")
    return node_types.get(node_id) in _AI_NODE_TYPES and (
        reported or node_id in windows or node.get("cost_capture") == "missing"
    )


def _archon_reconciled(models: list, cost) -> bool:
    costs = [m["cost_usd"] for m in models if isinstance(m.get("cost_usd"), (int, float))]
    return (bool(costs) and isinstance(cost, (int, float))
            and abs(sum(costs) - cost) <= session_usage.ARCHON_COST_EPSILON)


def _with_usage_keys(node: dict, called: bool, figures: "dict | None", hosting) -> dict:
    """A node with #645's additive keys. Pre-existing keys keep their values; `model`
    becomes the full ID(s) of `models`. figures: session_usage's result for the node."""
    node = dict(node)
    if not called:
        node.pop("models", None)
        node["model"] = ""
        node["usage_source"] = "none"
        return node
    if figures:
        models, source = [dict(m) for m in figures["models"]], figures["usage_source"]
    elif node.get("models"):
        models, source = [dict(m) for m in node["models"]], "archon"
    else:
        models, source = [], "none"
    local = hosting == "local"
    if local:
        # Contract §4.10: a local-routed node's cost is unknown, never a Claude-priced figure.
        for m in models:
            m.pop("cost_usd", None)
    node["model"] = _models_field(models)
    if models:
        node["models"] = models
    else:
        node.pop("models", None)
    for key in _USAGE_CACHE_KEYS:
        values = [m[key] for m in models if session_usage._is_int(m.get(key))]
        if values:
            node[f"gen_ai.usage.{key}"] = sum(values)
    node["usage_source"] = source
    if source == "archon":
        node["usage_reconciled"] = _archon_reconciled(models, node.get("cost_usd"))
    elif source != "none":
        node["usage_reconciled"] = figures["usage_reconciled"]
    if source == "cli_cost_state" and not local:
        node["cost_usd_session_delta"] = figures["cost_usd_session_delta"]
    node["hosting_location"] = "local" if local else ("cloud" if hosting == "cloud" else None)
    return node


def _apply_session_usage(nodes: list, totals: dict, *, transcripts_dir, started_at,
                         archon_log_file, clone_dir, hosting) -> "tuple[list, dict, dict]":
    """#645: per-node model/cache/cost-delta keys, the new totals, and the run-level
    unattributed sessions and harness version. Without transcripts_dir only the Archon
    modelUsage fallback can fill a node."""
    maps = _load_workflow_node_maps(clone_dir)
    node_types = maps[0] if maps else None
    all_windows: dict = {}
    transcripts = None
    try:   # never lose the record over the log
        all_windows = session_usage.read_node_windows(
            archon_log_file, [n.get("node_id") for n in nodes])
    except Exception as exc:
        print(f"run-record: session usage not read ({type(exc).__name__})", file=sys.stderr)
    try:   # never lose the record over the transcripts
        if transcripts_dir:
            transcripts = session_usage.load_transcripts(transcripts_dir, started_at)
            if transcripts["skipped_for_size"]:
                print(f"run-record: {len(transcripts['skipped_for_size'])} session transcript "
                      "file(s) skipped (over the size bound)", file=sys.stderr)
    except Exception as exc:
        print(f"run-record: session usage not read ({type(exc).__name__})", file=sys.stderr)
    called = {n.get("node_id") for n in nodes if _called_model(n, node_types, all_windows)}
    windows = {k: v for k, v in all_windows.items() if k in called}
    attributed: dict = {"nodes": {}, "unattributed_sessions": []}
    harness_version = transcripts["harness_version"] if transcripts else None
    if transcripts:
        try:
            attributed = session_usage.attribute(
                transcripts, windows,
                {n.get("node_id"): (n.get("gen_ai.usage.input_tokens"),
                                    n.get("gen_ai.usage.output_tokens"))
                 for n in nodes if n.get("node_id") in called},
                {n.get("node_id"): n.get("cost_usd") for n in nodes if n.get("node_id") in called},
            )
        except Exception as exc:
            print(f"run-record: session transcripts not attributed ({type(exc).__name__})",
                  file=sys.stderr)
    nodes = [
        _with_usage_keys(n, n.get("node_id") in called,
                         attributed["nodes"].get(n.get("node_id")), hosting)
        for n in nodes
    ]
    totals = dict(totals)
    for key in _USAGE_CACHE_KEYS:
        values = [n[f"gen_ai.usage.{key}"] for n in nodes if f"gen_ai.usage.{key}" in n]
        if values:
            totals[f"gen_ai.usage.{key}"] = sum(values)
    totals["cost_usd_deduplicated"] = None if totals.get("cost_usd") is None else round(sum(
        n["cost_usd_session_delta"] if "cost_usd_session_delta" in n else (n.get("cost_usd") or 0)
        for n in nodes
    ), 10)
    # Fail closed: complete only when every model-calling node has its session delta or is
    # known to be the first file of its chain (so its Archon cost is not cumulative). A node
    # with no transcript figures could be a resumed one whose cost is still overstated.
    totals["cost_usd_deduplicated_complete"] = all(
        "cost_usd_session_delta" in n
        or attributed["nodes"].get(n.get("node_id"), {}).get("first_of_chain") is True
        for n in nodes if n.get("node_id") in called
    )
    run_keys = {"unattributed_sessions": attributed["unattributed_sessions"],
                "harness_version": harness_version}
    return nodes, totals, run_keys


def _parse_artifact_stage(name: str, content: str) -> "dict | None":
    """Extract stage verdict and metadata from a verdict artifact .md file.

    Thin per-name wrapper over verdict.parse_verdict's generic STATUS/GATE_TYPE/
    FINDINGS_COUNT/SEVERITY parse for the names whose original loop already had
    last-STATUS-line-wins semantics (conformance/review), each keeping its own
    extra-detail overlay (cycles/blockers/advisory) and its own pre-existing
    loose-fallback heuristic, byte-identical to before this refactor.

    validation's original loop instead `break`s on the *first* STATUS: match
    (first-wins) -- a different precedence than the shared generic parser's
    last-wins scan -- so it keeps its own bespoke first-wins loop rather than
    delegating, to avoid silently changing behavior for hypothetical multi-STATUS
    content. conflict_resolution never used the STATUS: schema at all
    (CONFLICT_VERDICT=/**Status:** instead) and stays fully independent, exactly
    as before. A name this function has no bespoke overlay for (e.g. a target
    loop's own GATE_TYPE) falls through to the generic parser directly — new
    capability, not exercised by cmd_assemble's fixed artifact_names today.
    """
    if not content.strip():
        return None

    lines = content.splitlines()

    if name == "validation":
        verdict = None
        for line in lines:
            if line.startswith("STATUS:"):
                verdict = line.split(":", 1)[1].strip()
                break
        if verdict is None:
            verdict = (
                "PASS" if "PASS" in content else ("FAIL" if "FAIL" in content else None)
            )
        if verdict is None:
            return None
        return {"stage": name, "verdict": verdict}

    if name == "conflict_resolution":
        verdict = None
        for line in lines:
            if line.startswith("CONFLICT_VERDICT="):
                verdict = line.split("=", 1)[1].strip()
                break
            if "**Status:**" in line:
                verdict = line.split("**Status:**", 1)[1].strip().strip("*").strip()
                break
        if verdict is None:
            verdict = "RESOLVED" if "RESOLVED" in content else "none"
        return {"stage": name, "verdict": verdict}

    # conformance, review, and any name with no bespoke overlay share the generic
    # parser's last-STATUS-line-wins semantics -- matching conformance/review's
    # original no-break loops exactly.
    parsed = _verdict.parse_verdict(content) or {}
    verdict = parsed.get("status")
    detail: dict = {}

    if name == "conformance":
        for line in lines:
            if line.startswith("CYCLES:"):
                try:
                    detail["cycles"] = int(line.split(":", 1)[1].strip())
                except ValueError:
                    pass
        if verdict is None:
            if "⛔" in content:
                verdict = "BLOCKED"
            elif "Conforms" in content or "Minor" in content or "PASS" in content:
                verdict = "PASS"

    elif name == "review":
        for line in lines:
            if line.startswith("BLOCKERS:"):
                try:
                    detail["blockers"] = int(line.split(":", 1)[1].strip())
                except ValueError:
                    pass
            elif line.startswith("ADVISORY:"):
                try:
                    detail["advisory"] = int(line.split(":", 1)[1].strip())
                except ValueError:
                    pass
        if verdict is None:
            verdict = (
                "PASS" if "PASS" in content else ("BLOCKED" if "BLOCKED" in content else None)
            )

    # else: no bespoke overlay for this name — verdict/detail stay exactly what the
    # generic parser produced (the new fallback path).

    if verdict is None:
        return None

    result: dict = {"stage": name, "verdict": verdict}
    result.update(detail)
    return result


def _compute_outcome(status: str, stages: list, *, artifact_check: "dict | None" = None) -> dict:
    """Deterministic outcome.state / outcome.score policy (policy_version 1.1).

    failed/blocked/clean_abort always score 0.0 regardless of token spend — the
    mechanical enforcement of "don't reward raw token reduction over correctness." See
    docs/archive/2026-07-16-harness-economics-ledger-cpm-design.md "Outcome-score
    policy" (1.0) and docs/superpowers/specs/2026-11-22-run-record-artifact-scoring-design.md
    (1.1).

    artifact_check is passed by cmd_assemble for refine/plan runs only (#447). With zero
    gate stages, a run that committed no spec/plan is clean_abort when needs-discussion
    is on the issue and failed otherwise (including an unknown label state). None keeps
    the pre-1.1 unconditional produced_ungated scoring for every other intent.
    """
    stage_by_name = {s["stage"]: s for s in stages if s.get("stage") in GATE_STAGE_NAMES}
    gate_stages = [stage_by_name[name] for name in GATE_STAGE_NAMES if name in stage_by_name]
    cycles = stage_by_name.get("conformance", {}).get("cycles") or 0
    advisory = stage_by_name.get("review", {}).get("advisory") or 0

    if status != "completed":
        state = "failed"
    elif any(
        stage_by_name.get(name, {}).get("verdict") in _BLOCKING_VERDICTS[name]
        for name in GATE_STAGE_NAMES
    ):
        state = "blocked"
    elif not gate_stages:
        if artifact_check is None or artifact_check.get("artifact_present"):
            state = "produced_ungated"
        elif artifact_check.get("needs_discussion"):
            state = "clean_abort"
        else:
            state = "failed"
    else:
        state = "delivered_with_findings" if (cycles or advisory) else "delivered_clean"

    penalties = []
    if state in ("failed", "blocked", "clean_abort"):
        score = 0.0
    elif state == "produced_ungated":
        score = 1.0
    else:
        score = 1.0
        if cycles:
            delta = round(-CONFORMANCE_CYCLE_PENALTY * cycles, 4)
            score += delta
            penalties.append({"reason": "conformance_cycles", "count": cycles, "delta": delta})
        if advisory:
            delta = round(-REVIEW_ADVISORY_PENALTY * advisory, 4)
            score += delta
            penalties.append({"reason": "review_advisory", "count": advisory, "delta": delta})
        score = max(SCORE_FLOOR, min(1.0, round(score, 4)))

    evidence = {
        "status": status,
        "gate_stages": gate_stages,
        "penalties": penalties,
        "ungated": state == "produced_ungated",
    }
    if artifact_check is not None:
        evidence["artifact_check"] = artifact_check

    return {"state": state, "score": score, "evidence": evidence}


LEDGER_PATH = pathlib.Path(
    os.environ.get("MODEL_PROXY_LEDGER_PATH", "/var/lib/dark-factory/request-ledger.jsonl")
)


def _wall_clock_seconds(started_at: str, completed_at: str) -> int:
    try:
        start = datetime.strptime(started_at, "%Y-%m-%dT%H:%M:%SZ")
        end = datetime.strptime(completed_at, "%Y-%m-%dT%H:%M:%SZ")
        return max(0, int((end - start).total_seconds()))
    except (ValueError, TypeError):
        return 0


def _started_epoch(started_at) -> "float | None":
    """started_at ("%Y-%m-%dT%H:%M:%SZ", UTC) as epoch seconds; None (a full ledger scan) when it
    does not parse (#652 R6)."""
    try:
        return datetime.strptime(started_at, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except (ValueError, TypeError):
        return None


def _iter_ledger_paths(ledger_path: pathlib.Path, since_epoch: "float | None" = None):
    """The live ledger, then its generations by descending number (#652 R1, R2).

    Generations are found by whole suffix (rotation.generations): `.N` and `.N.gz`, never a
    `.N.gz.tmp.*` compression in progress. When both forms of one number exist only the plain
    file is yielded. With since_epoch, a generation last modified (lstat) before it is not
    yielded, because none of its rows can be newer. The live file is always yielded, present
    or not. This is the one reader-side source of generation paths:
    preview_helper.ledger_files_ok and every ledger reader here use it, and it is importable
    for scripts/reconcile_cost_reports.py, which still reads only the live ledger (#652 R8)."""
    ledger_path = pathlib.Path(ledger_path)
    yield ledger_path
    found = rotation.generations(ledger_path)
    for number in sorted(found, reverse=True):
        path = found[number].get("plain") or found[number]["gz"]
        if since_epoch is not None:
            try:
                if os.lstat(path).st_mtime < since_epoch:
                    continue
            except OSError:
                continue
        yield path


READ_LOCK_WAIT_SECONDS = 2.0
# The longest ledger line the reader will hold (#652 R3). model_proxy's rows are a few
# kilobytes; a file with a longer line is abandoned, like an archive over its bound.
MAX_LEDGER_LINE_BYTES = 1024 * 1024


class _AbandonedGeneration(Exception):
    """A .gz generation decompressed past its bound (#652 R3)."""


def _generation_bound() -> int:
    # A real generation is at most the rotation threshold plus one row (#652 R3, W6). Never
    # below the default threshold's bound: generations rotated before an operator lowered
    # MODEL_PROXY_MAX_BYTES (and the legacy 100 MiB backups) must still be read.
    return 2 * max(model_proxy.MAX_LEDGER_BYTES, model_proxy.DEFAULT_MAX_LEDGER_BYTES)


def _open_ledger_snapshot(ledger_path: pathlib.Path, since_epoch) -> list:
    """[(path, fd, size_limit, is_gz)] for every file the read will use (#652 R4, R5).

    Listing and opening happen under LOCK_SH on <ledger>.lock, which is opened without O_CREAT
    and given up after READ_LOCK_WAIT_SECONDS. In that case (R5) the read proceeds unlocked
    with the same result shape. The live file's size is noted under the lock and the read
    stops there. An open descriptor survives the rename and the removal of a plain
    generation, so the set is a consistent snapshot and the read itself holds no writer back.
    A generation on the live file's own inode (a rotation interrupted between link and
    unlink, W2) is not read twice."""
    opened, seen = [], set()
    try:
        with rotation.locked(rotation.lock_path(ledger_path), timeout=READ_LOCK_WAIT_SECONDS,
                             shared=True, create=False):
            for index, path in enumerate(_iter_ledger_paths(ledger_path, since_epoch)):
                is_live = index == 0
                result = rotation.open_regular(path, None if is_live else _generation_bound())
                if result is None:
                    continue
                fd, info = result
                if (info.st_dev, info.st_ino) in seen:
                    os.close(fd)
                    continue
                seen.add((info.st_dev, info.st_ino))
                opened.append((path, fd, info.st_size if is_live else None,
                               path.name.endswith(".gz")))
    except BaseException:
        for entry in opened:
            os.close(entry[1])
        raise
    return opened


def _ledger_lines(path, fd, size_limit, is_gz):
    """The lines of one opened ledger file. A plain file is read from its descriptor; the live
    file only up to size_limit. A .gz is decompressed as a stream, never loaded whole, and
    abandoned once more than _generation_bound() decompressed bytes have been read (R3), so
    a forged archive cannot exhaust memory."""
    def capped(line):
        # A row is a few kilobytes. A "line" that fills the cap without ending is not a row:
        # reading on would hold up to the whole file in memory (one 1 GiB line in a 5 MB
        # forged .gz cost 444 MiB with the default threshold before this cap).
        if len(line) > MAX_LEDGER_LINE_BYTES:
            raise _AbandonedGeneration(f"a line over {MAX_LEDGER_LINE_BYTES} bytes")
        return line

    with os.fdopen(fd, "rb", closefd=False) as raw:
        if not is_gz:
            remaining = size_limit
            while remaining is None or remaining > 0:
                step = MAX_LEDGER_LINE_BYTES + 1
                line = raw.readline(step if remaining is None else min(step, remaining))
                if not line:
                    return
                if remaining is not None:
                    remaining -= len(line)
                yield capped(line)
            return
        bound = _generation_bound()
        budget = bound
        with gzip.GzipFile(fileobj=raw, mode="rb") as stream:
            while True:
                line = stream.readline(min(budget, MAX_LEDGER_LINE_BYTES) + 1)
                if not line:
                    return
                budget -= len(line)
                if budget < 0:
                    raise _AbandonedGeneration(f"over {bound} decompressed bytes")
                yield capped(line)


def _read_ledger(ledger_path, since_epoch, keep) -> tuple:
    """(rows for which keep(row) is true, ledger_available) over the live ledger and every
    generation _iter_ledger_paths yields. ledger_available is True when at least one file was
    opened. A generation is read whole or not at all: an unreadable or abandoned one
    contributes no row and logs one line. keep() is deliberately unguarded: a forged row it
    raises on propagates, as before #652 (preview_helper.record_outcome relies on that)."""
    opened = _open_ledger_snapshot(pathlib.Path(ledger_path), since_epoch)
    rows = []
    try:
        for path, fd, size_limit, is_gz in opened:
            found = []
            try:
                for line in _ledger_lines(path, fd, size_limit, is_gz):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if keep(row):
                        found.append(row)
            except (_AbandonedGeneration, OSError, EOFError, zlib.error) as exc:
                rotation.log(f"abandoned {path}: {exc}")
                continue
            rows.extend(found)
    finally:
        for _, fd, _, _ in opened:
            os.close(fd)
    return rows, bool(opened)


def _read_ledger_rows(run_id: str, ledger_path: pathlib.Path,
                      since_epoch: "float | None" = None) -> tuple:
    """Scan the live ledger plus every rotated generation for rows matching run_id.

    Returns (rows, ledger_available). ledger_available distinguishes "the ledger exists and
    genuinely has zero rows for this run" from "no ledger data at all" (the opt-in
    model-proxy was never enabled). See the spec's "Graceful degradation" section. With
    since_epoch (the run's start), generations last modified before it are not opened
    (#652 R1, R6)."""
    return _read_ledger(ledger_path, since_epoch, lambda row: row.get("run_id") == run_id)


def _compute_retry_spend(rows: list) -> dict:
    """Ledger retry_count is always 0 (single-pass forwarder) — retries are
    reconstructed from rows with a failure status instead. See model_proxy.py's
    build_ledger_row docstring.
    """
    failed = [r for r in rows if isinstance(r.get("status"), int) and r["status"] >= 400]
    tokens = sum(
        r.get("gen_ai.usage.input_tokens", 0) + r.get("gen_ai.usage.output_tokens", 0)
        for r in failed
    )
    return {"tokens": tokens, "request_count": len(failed)}


def _compute_ledger_mechanics(rows: list) -> dict:
    total_input = sum(r.get("gen_ai.usage.input_tokens", 0) for r in rows)
    total_cache_read = sum(r.get("gen_ai.usage.cache_read_input_tokens", 0) for r in rows)
    total_cache_creation = sum(r.get("gen_ai.usage.cache_creation_input_tokens", 0) for r in rows)
    cache_denominator = total_input + total_cache_read + total_cache_creation
    cache_hit_ratio = (total_cache_read / cache_denominator) if cache_denominator else None
    tool_schema_overhead_bytes = sum(r.get("tool_bytes", 0) for r in rows)
    system_bytes_vals = [r.get("system_bytes", 0) for r in rows if r.get("system_bytes")]
    largest_tools = []
    for r in rows:
        largest_tools.extend(r.get("largest_tools") or [])
    largest_tools = sorted(largest_tools, key=lambda t: t.get("bytes", 0), reverse=True)[:5]
    return {
        "cache_hit_ratio": cache_hit_ratio,
        "tool_schema_overhead_bytes": tool_schema_overhead_bytes,
        "system_prompt_bytes": max(system_bytes_vals) if system_bytes_vals else 0,
        "largest_tools": largest_tools,
    }


def _compute_harness_economics(
    *, run_id: str, status: str, stages: list, totals: dict,
    started_at: str, completed_at: str, ledger_path: pathlib.Path,
    artifact_check: "dict | None" = None, ledger: "tuple | None" = None,
) -> dict:
    tokens_in = totals.get("gen_ai.usage.input_tokens")
    tokens_out = totals.get("gen_ai.usage.output_tokens")
    tokens_per_task = None if tokens_in is None or tokens_out is None else tokens_in + tokens_out
    cost_per_task = totals.get("cost_usd")

    outcome = _compute_outcome(status, stages, artifact_check=artifact_check)
    factory_cpm = (
        outcome["score"] * 1_000_000 / tokens_per_task if tokens_per_task else None
    )

    # cmd_assemble passes the rows it already read (#558); backfill reads them here.
    rows, ledger_available = ledger if ledger is not None else _read_ledger_rows(
        run_id, ledger_path, since_epoch=_started_epoch(started_at))
    if ledger_available:
        retry_spend = _compute_retry_spend(rows)
        ledger_mechanics = _compute_ledger_mechanics(rows)
    else:
        retry_spend = {"tokens": None, "request_count": None}
        ledger_mechanics = None

    if outcome["state"] in ("failed", "blocked"):
        failure_spend = {"tokens": tokens_per_task, "basis": "whole_run"}
    else:
        failure_spend = {"tokens": retry_spend["tokens"] or 0, "basis": "retry_only"}
    # #238 (policy 1.2): failure spend per failure class. Ledger rows count requests and
    # sum their input+output tokens per adapter class here (as _compute_retry_spend does);
    # `run-record annotate-failure` adds the run's own phase-level class (from its error
    # signature) to the assembled record afterwards. Observed spend only: a class's
    # declared token_budget_multiplier lives in failure_taxonomy, never here.
    by_class: dict = {}
    if ledger_available:
        for row in rows:
            rc = row.get("failure_class")
            if not rc:
                continue
            entry = by_class.setdefault(rc, {"tokens": 0, "basis": "ledger_rows", "request_count": 0})
            entry["tokens"] += row.get("gen_ai.usage.input_tokens", 0) + row.get("gen_ai.usage.output_tokens", 0)
            entry["request_count"] += 1
    failure_spend["by_class"] = by_class

    return {
        "policy_version": POLICY_VERSION,
        "cost_per_task": cost_per_task,
        "tokens_per_task": tokens_per_task,
        "wall_clock_seconds": _wall_clock_seconds(started_at, completed_at),
        "outcome": outcome,
        "factory_cpm": factory_cpm,
        "retry_spend": retry_spend,
        "failure_spend": failure_spend,
        "ledger_available": ledger_available,
        "ledger_rows_correlated": len(rows),
        "ledger_mechanics": ledger_mechanics,
    }


# Request and Result contracts (contract §4.7), versioned independently.
MODEL_DISPATCH_REQUEST_VERSION = "1.0"
MODEL_DISPATCH_RESULT_VERSION = "1.0"
_PAYLOAD_DECISION_KEYS = ("payload_class", "endpoint_id", "secret_reference", "allow", "reason")


def _compute_model_dispatch(rows: list) -> dict:
    """run_record["model_dispatch"] (#558) from this run's request-ledger rows.

    request is the proxy's startup payload_decision() (its payload_decision column), copied
    from the first row — never recomputed here. result aggregates the rows: one endpoint_id or
    null (more than one is failed, never resolved to one), outcome ok/failed by failure class,
    unknown when the run has no rows.
    """
    decision = rows[0].get("payload_decision") if rows else None
    if isinstance(decision, dict):
        request = {"schema_version": MODEL_DISPATCH_REQUEST_VERSION, **decision}
    else:
        request = {"schema_version": MODEL_DISPATCH_REQUEST_VERSION,
                   **{k: None for k in _PAYLOAD_DECISION_KEYS}, "reason": "no endpoint selected"}
    if not rows:
        return {"request": request, "result": {
            "schema_version": MODEL_DISPATCH_RESULT_VERSION, "outcome": "unknown",
            "endpoint_id": None, "hosting_location": None, "role": None,
            "correlation": "unknown", "request_count": 0, "failure_classes_seen": []}}

    def _single(key):
        values = {r.get(key) for r in rows}
        return next(iter(values)) if len(values) == 1 else None

    endpoints_split = len({r.get("endpoint_id") for r in rows}) > 1
    failures = sorted({r["failure_class"] for r in rows if r.get("failure_class")})
    return {"request": request, "result": {
        "schema_version": MODEL_DISPATCH_RESULT_VERSION,
        "outcome": "failed" if failures or endpoints_split else "ok",
        "endpoint_id": _single("endpoint_id"),
        "hosting_location": _single("hosting_location"),
        "role": _single("role"),
        "correlation": ("inferred_pointer"
                        if all(r.get("correlation") == "inferred_pointer" for r in rows)
                        else "unknown"),
        "request_count": len(rows),
        "failure_classes_seen": failures,
    }}


NEEDS_DISCUSSION_LABEL = "needs-discussion"
LABEL_LOOKUP_TIMEOUT_SECONDS = 30
# Same providers CLI the refine-push/plan-push-and-advance DAG nodes shell out to
# ($CLONE_DIR/dark-factory/scripts/factory_core/providers/cli.py — this module's sibling).
_PROVIDERS_CLI = pathlib.Path(__file__).resolve().parent / "providers" / "cli.py"


def _check_needs_discussion(issue) -> tuple:
    """Live needs-discussion lookup for a completed, artifact-less refine/plan run (#447).

    Returns (needs_discussion, lookup_ok). Fails closed: a timeout, non-zero exit,
    unparseable output, or a response without a "labels" key (GitHubTracker.get_item
    returns {} when gh fails) is (False, False) — an unknown label state scores as a
    failure, never as a clean abort, matching the DAG nodes' own `|| true` direction.
    """
    try:
        result = subprocess.run(
            [sys.executable, str(_PROVIDERS_CLI), "tracker", "get",
             "--id", str(issue), "--fields", "labels"],
            capture_output=True, text=True, timeout=LABEL_LOOKUP_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            return False, False
        labels = json.loads(result.stdout)["labels"]
        names = {label.get("name") if isinstance(label, dict) else label for label in labels}
    except Exception:
        return False, False
    return NEEDS_DISCUSSION_LABEL in names, True


def _artifact_is_fresh(path: pathlib.Path, started_at: str) -> bool:
    """True if path's mtime is not older than this run's --started-at (#447 advisory, #573).

    `archon workflow cost --last` can hand back an earlier workflow run's id when the
    current run was never recorded there (see _archon_workflow_run_id) — without this
    check, that earlier run's push-result.json or gate-stage .md file in the sibling
    directory would be mistaken for this run's artifact. Unparseable started_at or an
    unreadable mtime fails closed (not fresh): an unverifiable timestamp must not be
    treated as evidence (a stale review.md could score this run blocked, a stale
    push-result.json a spurious produced_ungated/1.0).
    """
    try:
        started = datetime.strptime(started_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except (ValueError, TypeError, OSError):
        return False
    return mtime >= started


def _archon_workflow_run_id(archon_cost_path: "pathlib.Path | None") -> "str | None":
    """Workflow run id from `archon workflow cost --last --json` output, or None.

    Archon gives every DAG node its own $ARTIFACTS_DIR, runs/<workflow run id> (see
    FACTORY_RUN_CONFIG_JSON in entrypoint.sh), a sibling of the entrypoint's runs/<RUN_ID>
    that cmd_assemble receives as --artifacts-dir — so refine-push/plan-push-and-advance's
    push-result.json (#447) and the validate/conformance/code-review nodes' gate-stage
    .md files (#573) live under this id, not under args.artifacts_dir.
    """
    if archon_cost_path is None or not archon_cost_path.exists():
        return None
    try:
        run_obj = _find_run_obj(archon_cost_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    run_id = (run_obj or {}).get("run_id") or (run_obj or {}).get("runId")
    if not isinstance(run_id, str) or not _SAFE_RUN_ID_RE.fullmatch(run_id):
        return None
    return run_id


def cmd_assemble(args) -> None:
    artifacts_dir = pathlib.Path(args.artifacts_dir)
    out_file = pathlib.Path(args.out_file)

    # Resolved once, shared by the gate-stage loop and the push-result.json block (#573).
    archon_path = pathlib.Path(args.archon_cost_json) if args.archon_cost_json else None
    workflow_run_id = _archon_workflow_run_id(archon_path)
    workflow_dir = artifacts_dir.parent / workflow_run_id if workflow_run_id is not None else None
    # #573 advisory: when the resolved workflow run is this entrypoint's own run,
    # workflow_dir and artifacts_dir are the same directory — the "sibling" probe below
    # would compare a gate file's mtime against itself and could log it as both own_dir
    # and stale. Skip the probe in that case; the plain own_dir lookup already covers it.
    workflow_dir_is_own_dir = (
        workflow_dir is not None and workflow_dir.resolve() == artifacts_dir.resolve()
    )

    stages = []
    artifacts: dict = {}
    artifact_names = ["validation", "conformance", "review", "conflict_resolution"]

    # #573: the validate, conformance and code-review DAG nodes write validation.md,
    # conformance.md and review.md into archon's per-workflow-run $ARTIFACTS_DIR, a
    # sibling of args.artifacts_dir (see _archon_workflow_run_id), never into the
    # entrypoint's own directory. Same resolution as #447's push-result.json below: the
    # own-dir path is the default and a fresh sibling copy wins. A stale sibling (an
    # earlier workflow run's leftover) is never read: its review.md could score this run
    # blocked. conflict_resolution.md is not a gate stage and keeps its own-dir lookup.
    gate_artifact_lookup = {
        "workflow_run_id": workflow_run_id,
        "workflow_dir_exists": workflow_dir is not None and workflow_dir.is_dir(),
        "found": [],
        "stale": [],
        "own_dir": [],
        # #583: gate files that existed but could not be read (not valid UTF-8, a
        # directory with the name, ...) — skipped, never losing the whole record.
        "unreadable": [],
    }
    for name in artifact_names:
        md_path = artifacts_dir / f"{name}.md"
        source = "own_dir"
        if name in GATE_STAGE_NAMES and workflow_dir is not None and not workflow_dir_is_own_dir:
            sibling = workflow_dir / f"{name}.md"
            if sibling.exists():
                if _artifact_is_fresh(sibling, args.started_at):
                    md_path, source = sibling, "found"
                else:
                    gate_artifact_lookup["stale"].append(name)
        if md_path.exists():
            try:
                content = md_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                # #583: an unreadable gate file is a visible missing-evidence condition,
                # not a lost record: skip it, name it in the lookup (it is NOT counted
                # as found/own_dir evidence since it could not be read), and emit one
                # health event so the skip is not silent. It must not count as accepted
                # delivery — the stage simply does not appear in stages/artifacts.
                gate_artifact_lookup["unreadable"].append(name)
                print(
                    f"run-record: gate artifact {md_path} unreadable "
                    f"({type(exc).__name__}); skipped, record still written",
                    file=sys.stderr,
                )
                emit_health_event(
                    "factory.run_record.gate_artifact_unreadable",
                    args.issue, args.run_id,
                    {"artifact": name, "source": source, "error": type(exc).__name__},
                )
                continue
            if name in GATE_STAGE_NAMES:
                gate_artifact_lookup[source].append(name)
            artifacts[name] = content
            stage = _parse_artifact_stage(name, content)
            if stage:
                stages.append(stage)

    if (
        args.status == "completed"
        and args.intent in ("fix", "continue")
        and not any(s["stage"] in GATE_STAGE_NAMES for s in stages)
    ):
        print(
            "WARNING: run-record: no gate-stage artifacts found "
            f"(workflow_run_id={workflow_run_id}, "
            f"workflow_dir_exists={gate_artifact_lookup['workflow_dir_exists']})",
            file=sys.stderr,
        )

    stderr_text = ""
    stderr_file = getattr(args, "archon_cost_stderr_file", None)
    if stderr_file:
        try:
            stderr_text = pathlib.Path(stderr_file).read_text(encoding="utf-8")
        except OSError:
            stderr_text = ""
    exit_code = getattr(args, "archon_cost_exit_code", 0) or 0
    nodes, archon_cost_capture = _parse_archon_cost_with_capture(
        archon_path, exit_code=exit_code, stderr_text=stderr_text
    )

    # The request ledger, read once (#558): it decides the local-run cost override below and
    # feeds harness_economics and model_dispatch.
    ledger_path = pathlib.Path(args.ledger_path) if args.ledger_path else LEDGER_PATH
    ledger_rows, ledger_available = _read_ledger_rows(
        args.run_id, ledger_path, since_epoch=_started_epoch(args.started_at))
    local_run = any(r.get("hosting_location") == "local" for r in ledger_rows)

    # Capture failed -> totals null, not zero (df#300); otherwise classify every node's
    # cost capture (#453) — a measured zero (no AI nodes) still totals 0.
    nodes, totals = _capture_totals(
        nodes,
        capture_ok=bool(archon_cost_capture.get("ok")),
        clone_dir=getattr(args, "clone_dir", None) or ".",
        archon_log_file=getattr(args, "archon_log_file", None),
        issue=args.issue,
        run_id=args.run_id,
    )
    if local_run:
        # Contract §4.10: a local-routed run's cost is unknown — null, never the harness's
        # Claude-priced figure and never 0 (sum([]) included). Token counts are kept.
        # #608: the capture status says "not applicable", never "complete" beside a null
        # cost; the cost report renders such costs as unknown, never $0.
        nodes = [dict(n, cost_usd=None) for n in nodes]
        totals = dict(totals, cost_usd=None, known_cost_usd=None, cost_capture="not_applicable")

    model_dispatch = _compute_model_dispatch(ledger_rows)
    # #645: additive model/cache/cost-delta capture; no pre-existing value changes.
    nodes, totals, usage_run = _apply_session_usage(
        nodes, totals,
        transcripts_dir=getattr(args, "transcripts_dir", None),
        started_at=args.started_at,
        archon_log_file=getattr(args, "archon_log_file", None),
        clone_dir=getattr(args, "clone_dir", None) or ".",
        hosting="local" if local_run else model_dispatch["result"]["hosting_location"],
    )

    from . import adapter
    try:
        loops = adapter.get(args.clone_dir, "loops") or []
    except Exception:
        loops = []

    # #447: a refine/plan run's whole deliverable is one committed spec/plan doc.
    # refine-push/plan-push-and-advance write push-result.json only when
    # push_gate_check.sh found it — into archon's per-workflow-run $ARTIFACTS_DIR, a
    # sibling of args.artifacts_dir (see _archon_workflow_run_id). On a completed run its
    # absence means no artifact; then the live needs-discussion label separates a clean
    # abort from a silent death. Never looked up on the failure-trap path (--status
    # failed scores failed anyway).
    artifact_check = None
    artifact_push_path = artifacts_dir / "push-result.json"
    if args.intent in ("refine", "plan"):
        if workflow_dir is not None:
            workflow_push_path = workflow_dir / "push-result.json"
            if workflow_push_path.exists() and _artifact_is_fresh(
                workflow_push_path, args.started_at
            ):
                artifact_push_path = workflow_push_path
        if artifact_push_path.exists():
            artifact_check = {"artifact_present": True}
        elif args.status == "completed":
            needs_discussion, lookup_ok = _check_needs_discussion(args.issue)
            artifact_check = {
                "artifact_present": False,
                "needs_discussion": needs_discussion,
                "label_lookup": "ok" if lookup_ok else "error",
                "workflow_run_id": workflow_run_id,
            }

    run_record = {
        "run_id": args.run_id,
        "issue_number": args.issue,
        "intent": args.intent,
        "started_at": args.started_at or _timestamp(),
        "completed_at": _timestamp(),
        "status": args.status,
        "stages": stages,
        "nodes": nodes,
        "artifacts": artifacts,
        "loops": loops,
        "archon_cost_capture": archon_cost_capture,
        "totals": totals,
        "unattributed_sessions": usage_run["unattributed_sessions"],
        "factory_instance": os.environ.get("FACTORY_INSTANCE", ""),
        "target_repo": os.environ.get("FACTORY_REPO_SLUG", ""),
        "harness": {"name": "claude-code", "version": usage_run["harness_version"]},
    }
    if artifact_check is not None:
        run_record["artifact_check"] = artifact_check  # replayed by backfill-economics
    # Scoring-neutral lookup evidence (#573): never passed to _compute_outcome. It is what
    # separates post-fix records from the historical blind-scored ones (no policy bump).
    run_record["gate_artifact_lookup"] = gate_artifact_lookup
    run_record["harness_economics"] = _compute_harness_economics(
        run_id=args.run_id,
        status=run_record["status"],
        stages=stages,
        totals=run_record["totals"],
        started_at=run_record["started_at"],
        completed_at=run_record["completed_at"],
        ledger_path=ledger_path,
        artifact_check=artifact_check,
        ledger=(ledger_rows, ledger_available),
    )
    # Request/Result contracts (#558): additive, computed independently like harness_economics.
    run_record["model_dispatch"] = model_dispatch

    trace_path = artifacts_dir / "memory-trace.json"
    if trace_path.exists():
        try:
            run_record["memory_trace"] = json.loads(trace_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    # Written by refine-push/plan-push-and-advance (#473): the verified push outcome
    # (pushed, branch, local/remote sha, captured error). Same optional, schema-free
    # fold as memory-trace.json — these are plain DAG bash steps, not verdict gates.
    # Folded from artifact_push_path: for refine/plan, the fresh sibling copy in archon's
    # workflow-run directory when the artifact_check block above found one (#573); every
    # other intent reads --artifacts-dir only (no implement-path node writes the file).
    if artifact_push_path.exists():
        try:
            run_record["push_result"] = json.loads(artifact_push_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(run_record, indent=2), encoding="utf-8")

    ts = _timestamp()
    for stage in stages:
        record: dict = {
            "run_id": args.run_id,
            "issue_number": args.issue,
            "intent": args.intent,
            "stage": stage["stage"],
            "verdict": stage["verdict"],
            "side_effect_level": getattr(args, "side_effect_level", None) or 1,
            "side_effect_profile": getattr(args, "side_effect_profile", None) or "unknown",
            "gen_ai.system": "dark-factory",
            "gen_ai.operation.name": f"stage.{stage['stage']}",
            "gen_ai.usage.input_tokens": None,
            "gen_ai.usage.output_tokens": None,
            "cost_usd": None,
            "duration_ms": None,
            "timestamp": ts,
        }
        extra = {k: v for k, v in stage.items() if k not in ("stage", "verdict")}
        if extra:
            record["detail"] = extra
        _append_jsonl(record)
        _post_seq(record)

    durable_path = _durable_run_record_path(args.run_id)
    if durable_path is not None:
        try:
            durable_path.parent.mkdir(parents=True, exist_ok=True)
            durable_path.write_text(json.dumps(run_record, indent=2), encoding="utf-8")
        except OSError as exc:
            print(f"run-record: failed to write durable record {durable_path}: {exc}", file=sys.stderr)


def _annotate_failure_class(path: "pathlib.Path | None", run_id: str, failure_class: str) -> None:
    """Set failure_spend.by_class[failure_class] from this record's own failure_spend (#238).

    Skips, without writing, anything that is not a regular file (a symlink is never
    followed), does not parse to a JSON object for run_id, or has no failure_spend dict.
    Rewrites through a temp file in the same directory and os.replace, keeping the file's
    mode; an OSError leaves the file as it was and removes the temp file.
    """
    if path is None:
        return
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        # fstat the fd we actually have open, not a separate lstat(path) call: that would
        # leave a window where a regular file swapped for something else between the two
        # calls is read anyway, with the stale lstat's mode later applied to the rewrite.
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return
        with os.fdopen(fd, encoding="utf-8") as fh:
            fd = None  # fdopen now owns the fd; avoid closing it twice
            record = json.load(fh)
    except (OSError, ValueError):
        return
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    if not isinstance(record, dict) or record.get("run_id") != run_id:
        return
    he = record.get("harness_economics")
    fs = he.get("failure_spend") if isinstance(he, dict) else None
    if not isinstance(fs, dict):
        return
    by_class = fs.get("by_class")
    if not isinstance(by_class, dict):
        by_class = fs["by_class"] = {}
    entry = by_class.get(failure_class)
    if not isinstance(entry, dict):
        entry = by_class[failure_class] = {}
    elif entry.get("basis") == "ledger_rows":
        # The ledger part already counted this class: keep it apart under "ledger", so the
        # record's tokens/basis below never sit next to a count of ledger requests.
        entry = by_class[failure_class] = {"ledger": entry}
    # The record's failure_spend tokens/basis (fs["basis"] can be "whole_run" or
    # "retry_only", not always "the run's whole-run spend").
    entry.update({"tokens": fs.get("tokens"), "basis": fs.get("basis")})
    tmp = None
    try:
        tmp_fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(record, indent=2))
        os.chmod(tmp, stat.S_IMODE(st.st_mode))
        os.replace(tmp, path)
    except OSError as exc:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        print(f"run-record: annotate-failure could not rewrite {path}: {exc}", file=sys.stderr)


def cmd_annotate_failure(args) -> None:
    """Record the failure signature's class on this run's assembled record (#238).

    Called by entrypoint.sh's on_failure after the signature write, which runs after
    `assemble`. The out-file and the durable copy are each annotated from their own content;
    one is never copied onto the other. Appends nothing to runs.jsonl, posts nothing to Seq
    (assembling again would do both) and always exits 0. Consequence: runs.jsonl rows and
    the Seq event already emitted by `assemble` for this run never carry this run's own
    phase-level failure class — only run-record.json and its durable copy do. A consumer
    that reads runs.jsonl/Seq instead of the run record will not see it.
    """
    failure_class = class_for_signature(args.failure_signature)
    for path in (pathlib.Path(args.out_file), _durable_run_record_path(args.run_id)):
        try:
            _annotate_failure_class(path, args.run_id, failure_class)
        except Exception as exc:  # never fail the ERR trap that calls this
            print(f"run-record: annotate-failure skipped {path}: {exc}", file=sys.stderr)


def _build_issue_economics(issue_number: int, *, ledger_path: pathlib.Path, artifacts_root: pathlib.Path) -> dict:
    """Read-only rollup over request-ledger.jsonl, grouped by run/issue/phase.

    Overlays dollar/outcome figures from each run's own retained run-record.json —
    never recomputes them independently (see spec's "Cost source" section). Produces
    no new persisted file.
    """
    runs: dict = {}
    # The full-history reader (#652 R6): no since_epoch, the same lock rule, .gz through R3.
    rows, _ = _read_ledger(ledger_path, None,
                           lambda row: int(row.get("issue_number") or 0) == issue_number)
    for row in rows:
        run_id = row.get("run_id", "unknown")
        bucket = runs.setdefault(run_id, {
            "intent": row.get("intent", "unknown"),
            "stage": row.get("stage", "unknown"),
            "rows": [],
        })
        bucket["rows"].append(row)

    result_runs = {}
    for run_id, bucket in runs.items():
        rows = bucket["rows"]
        entry = {
            "intent": bucket["intent"],
            "stage": bucket["stage"],
            "request_count": len(rows),
            "retry_spend": _compute_retry_spend(rows),
            "ledger_mechanics": _compute_ledger_mechanics(rows),
            "cost_usd": None,
            "outcome_state": None,
            "factory_cpm": None,
        }
        record_path = _run_record_path(artifacts_root, run_id)
        if record_path is not None and record_path.exists():
            try:
                record = json.loads(record_path.read_text(encoding="utf-8"))
                entry["cost_usd"] = record.get("totals", {}).get("cost_usd")
                he = record.get("harness_economics") or {}
                entry["outcome_state"] = he.get("outcome", {}).get("state")
                entry["factory_cpm"] = he.get("factory_cpm")
            except (json.JSONDecodeError, OSError):
                pass
        result_runs[run_id] = entry

    return {"issue_number": issue_number, "runs": result_runs}


def cmd_issue_economics(args) -> None:
    result = _build_issue_economics(
        args.issue,
        ledger_path=pathlib.Path(args.ledger_path) if args.ledger_path else LEDGER_PATH,
        artifacts_root=pathlib.Path(args.artifacts_root),
    )
    print(json.dumps(result, indent=2))


def _backfill_run_economics(run_id: str, *, artifacts_root: pathlib.Path, ledger_path: pathlib.Path) -> bool:
    """Best-effort, degrade-only recompute of harness_economics for a retained run.

    Returns False (skipped, not an error) when the run's run-record.json directory
    no longer exists — bounded by artifact retention, per the spec's backfill section.
    """
    record_path = _run_record_path(artifacts_root, run_id)
    if record_path is None or not record_path.exists():
        return False
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return False

    record["harness_economics"] = _compute_harness_economics(
        run_id=run_id,
        status=record.get("status", "completed"),
        stages=record.get("stages", []),
        totals=record.get("totals", {}),
        started_at=record.get("started_at", ""),
        completed_at=record.get("completed_at", ""),
        ledger_path=ledger_path,
        # Replay cmd_assemble's recorded refine/plan input (#447) — never a new lookup.
        # Absent (pre-1.1 records, other intents) -> None -> legacy scoring.
        artifact_check=record.get("artifact_check"),
    )
    record_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    return True


def _backfill_usage(run_id: str, transcripts_dir) -> dict:
    """#645 requirement 8: add the usage keys to an existing durable run record from
    retained transcripts. The original is first copied to <run_id>.pre-645.json (never
    overwritten); the record is then replaced through a temporary file and a rename.
    runs.jsonl is never rewritten. A node with no cost-matched file is left untouched."""
    path = _durable_run_record_path(run_id)
    if path is None or not path.is_file():
        return {"run_id": run_id, "backfilled_nodes": [], "reason": "no_record"}
    original = path.read_bytes()
    record = json.loads(original)
    nodes = record.get("nodes") or []
    transcripts = session_usage.load_transcripts(transcripts_dir)
    found = session_usage.backfill(
        transcripts,
        {n["node_id"]: {"cost_usd": n.get("cost_usd"),
                        "tokens": (n.get("gen_ai.usage.input_tokens"),
                                   n.get("gen_ai.usage.output_tokens"))}
         for n in nodes if isinstance(n.get("node_id"), str)},
    )
    if not found:
        return {"run_id": run_id, "backfilled_nodes": [], "reason": "no_match",
                "skipped_for_size": transcripts["skipped_for_size"]}
    hosting = ((record.get("model_dispatch") or {}).get("result") or {}).get("hosting_location")
    record["nodes"] = [
        dict(_with_usage_keys(n, True, found[n["node_id"]], hosting), backfilled=True)
        if n.get("node_id") in found else n
        for n in nodes
    ]
    stat_before = path.stat()
    pre = path.with_name(f"{run_id}.pre-645.json")
    tmp_pre = path.with_name(f".{run_id}.pre-645.json.tmp")
    try:
        tmp_pre.write_bytes(original)
        os.link(tmp_pre, pre)  # atomic: `pre` only ever appears fully written
        os.utime(pre, (stat_before.st_atime, stat_before.st_mtime))
    except FileExistsError:
        pass
    finally:
        tmp_pre.unlink(missing_ok=True)
    tmp = path.with_name(f".{run_id}.json.tmp")
    tmp.write_text(json.dumps(record, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    os.utime(path, (stat_before.st_atime, stat_before.st_mtime))
    return {"run_id": run_id, "backfilled_nodes": sorted(found),
            "skipped_for_size": transcripts["skipped_for_size"]}


def cmd_backfill_usage(args) -> None:
    if not pathlib.Path(args.transcripts_dir).is_dir():
        print(f"run-record: --transcripts-dir {args.transcripts_dir} is not a directory",
              file=sys.stderr)
        sys.exit(2)
    print(json.dumps(_backfill_usage(args.run_id, args.transcripts_dir)))


def cmd_backfill_economics(args) -> None:
    ok = _backfill_run_economics(
        args.run_id,
        artifacts_root=pathlib.Path(args.artifacts_root),
        ledger_path=pathlib.Path(args.ledger_path) if args.ledger_path else LEDGER_PATH,
    )
    print(json.dumps({"run_id": args.run_id, "backfilled": ok}))


def main() -> None:
    parser = argparse.ArgumentParser(description="Dark factory run record")
    sub = parser.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("record", help="Write one stage event")
    r.add_argument("--run-id", required=True)
    r.add_argument("--issue", type=int, required=True)
    r.add_argument("--intent", required=True)
    r.add_argument("--stage", required=True)
    r.add_argument("--verdict", required=True)
    r.add_argument("--origin", default="factory",
                   help='row producer: "factory" (default) or "target-loop:<loop_name>"')
    r.add_argument("--side-effect-level", type=int, default=None)
    r.add_argument("--side-effect-profile", default=None)
    r.add_argument("--tokens-in", type=int, default=None)
    r.add_argument("--tokens-out", type=int, default=None)
    r.add_argument("--cost-usd", type=float, default=None)
    r.add_argument("--duration-ms", type=int, default=None)
    r.add_argument("--detail", nargs="*", metavar="KEY=VAL")

    he = sub.add_parser("health-event", help="Emit a non-blocking recurrence-detection signal")
    he.add_argument("--run-id", required=True)
    he.add_argument("--issue", type=int, required=True)
    he.add_argument("--event", required=True)
    he.add_argument("--detail", nargs="*", metavar="KEY=VAL")

    a = sub.add_parser("assemble", help="Assemble end-of-run record from artifacts")
    a.add_argument("--run-id", required=True)
    a.add_argument("--issue", type=int, required=True)
    a.add_argument("--intent", required=True)
    a.add_argument("--started-at", default="")
    a.add_argument("--artifacts-dir", required=True)
    a.add_argument("--archon-cost-json")
    a.add_argument("--archon-cost-exit-code", type=int, default=0)
    a.add_argument("--archon-cost-stderr-file")
    a.add_argument("--archon-log-file", default=None,
                   help="tee'd `archon workflow run` output, for per-node status (#453)")
    a.add_argument("--out-file", required=True)
    a.add_argument("--status", default="completed")
    a.add_argument("--ledger-path", default=None)
    a.add_argument("--clone-dir", default=os.environ.get("CLONE_DIR", "."))
    a.add_argument("--side-effect-level", type=int, default=None)
    a.add_argument("--side-effect-profile", default=None)
    a.add_argument("--transcripts-dir", default=None,
                   help="Claude Code session transcripts root, for per-node usage (#645)")

    ie = sub.add_parser("issue-economics", help="Read-only cross-run rollup for an issue")
    ie.add_argument("--issue", type=int, required=True)
    ie.add_argument("--artifacts-root", required=True)
    ie.add_argument("--ledger-path", default=None)

    be = sub.add_parser("backfill-economics", help="Degrade-only historical harness_economics recompute")
    be.add_argument("--run-id", required=True)
    be.add_argument("--artifacts-root", required=True)
    be.add_argument("--ledger-path", default=None)

    af = sub.add_parser("annotate-failure",
                        help="Add the failure signature's class to an assembled record (#238)")
    af.add_argument("--run-id", required=True)
    af.add_argument("--out-file", required=True)
    af.add_argument("--failure-signature", required=True)

    bu = sub.add_parser("backfill-usage",
                        help="Add model/cache usage to a durable run record from retained transcripts")
    bu.add_argument("--run-id", required=True)
    bu.add_argument("--transcripts-dir", required=True)

    parsed = parser.parse_args()
    if parsed.cmd == "record":
        try:
            cmd_record(parsed)
        except OSError:
            traceback.print_exc()   # the CLI path is the interactive/debug one
            sys.exit(4)
    elif parsed.cmd == "health-event":
        cmd_health_event(parsed)
    elif parsed.cmd == "assemble":
        cmd_assemble(parsed)
    elif parsed.cmd == "issue-economics":
        cmd_issue_economics(parsed)
    elif parsed.cmd == "backfill-economics":
        cmd_backfill_economics(parsed)
    elif parsed.cmd == "backfill-usage":
        cmd_backfill_usage(parsed)
    elif parsed.cmd == "annotate-failure":
        cmd_annotate_failure(parsed)


if __name__ == "__main__":
    main()
