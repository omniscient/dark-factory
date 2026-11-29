import fcntl
import gzip
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from factory_core import run_record as rr

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"


def _is_root() -> bool:
    """os.geteuid() is Unix-only; on Windows report non-root so the chmod-based tests
    are governed by their own platform skipif instead of failing collection
    (operator plan gate, #395)."""
    return getattr(os, "geteuid", lambda: -1)() == 0


# ---------------------------------------------------------------------------
# JSONL_PATH / SCHEDULER_STATE_DIR hermeticity (df#300)
# ---------------------------------------------------------------------------

def test_jsonl_path_derives_from_scheduler_state_dir(monkeypatch):
    import importlib
    monkeypatch.setenv("SCHEDULER_STATE_DIR", "/tmp/fake-state-dir-xyz")
    reloaded = importlib.reload(rr)
    try:
        assert str(reloaded.JSONL_PATH) == "/tmp/fake-state-dir-xyz/runs.jsonl"
        assert str(reloaded.SCHEDULER_STATE_DIR) == "/tmp/fake-state-dir-xyz"
    finally:
        monkeypatch.delenv("SCHEDULER_STATE_DIR", raising=False)
        importlib.reload(rr)  # restore module-level state for subsequent tests


@pytest.fixture(autouse=True)
def _hermetic_scheduler_state_dir(tmp_path, monkeypatch):
    """Never let a test write to the real /var/lib/dark-factory (df#300).

    SCHEDULER_STATE_DIR defaults to that real, writable-by-factory-user path;
    without this, any test exercising cmd_assemble's durable per-run-id write
    would pollute production state the same way the pre-#300 bash tests did.
    Individual tests may still override rr.SCHEDULER_STATE_DIR explicitly to
    assert on the durable-write path itself.
    """
    monkeypatch.setattr(rr, "SCHEDULER_STATE_DIR", tmp_path / "scheduler-state")
    # #453: cmd_assemble now emits health events and falls back to the baked workflow
    # YAML — keep both off the real Seq endpoint and the image's /opt copy.
    monkeypatch.setattr(rr, "SEQ_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(rr, "BAKED_WORKFLOW_PATH", tmp_path / "no-baked-workflow.yaml")


# ---------------------------------------------------------------------------
# record command
# ---------------------------------------------------------------------------

class _RecordArgs:
    run_id = "abc123"
    issue = 333
    intent = "new"
    stage = "conformance"
    verdict = "PASS"
    tokens_in = 1000
    tokens_out = 500
    cost_usd = 0.01
    duration_ms = 5000
    detail = ["cycles=2"]


def test_record_writes_jsonl(tmp_path, monkeypatch):
    jsonl = tmp_path / "runs.jsonl"
    monkeypatch.setattr(rr, "JSONL_PATH", jsonl)
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)

    rr.cmd_record(_RecordArgs())

    lines = jsonl.read_text().strip().splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["stage"] == "conformance"
    assert rec["verdict"] == "PASS"
    assert rec["gen_ai.usage.input_tokens"] == 1000
    assert rec["gen_ai.usage.output_tokens"] == 500
    assert rec["gen_ai.system"] == "dark-factory"
    assert rec["gen_ai.operation.name"] == "stage.conformance"
    assert rec["detail"]["cycles"] == 2


class _RecordArgsWithProfile(_RecordArgs):
    side_effect_level = 4
    side_effect_profile = "v1"


def test_record_writes_side_effect_fields(tmp_path, monkeypatch):
    jsonl = tmp_path / "runs.jsonl"
    monkeypatch.setattr(rr, "JSONL_PATH", jsonl)
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)

    rr.cmd_record(_RecordArgsWithProfile())

    rec = json.loads(jsonl.read_text().strip())
    assert rec["side_effect_level"] == 4
    assert rec["side_effect_profile"] == "v1"


def test_record_side_effect_fields_default_when_absent(tmp_path, monkeypatch):
    """getattr guard, same precedent as 'origin' — a bare Namespace without the flags
    (no CLI --side-effect-level/--side-effect-profile) must never crash, and must never
    claim a wider profile than it can prove (R6 fail-closed default)."""
    jsonl = tmp_path / "runs.jsonl"
    monkeypatch.setattr(rr, "JSONL_PATH", jsonl)
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)

    rr.cmd_record(_RecordArgs())

    rec = json.loads(jsonl.read_text().strip())
    assert rec["side_effect_level"] == 1
    assert rec["side_effect_profile"] == "unknown"


def test_record_appends_multiple(tmp_path, monkeypatch):
    jsonl = tmp_path / "runs.jsonl"
    monkeypatch.setattr(rr, "JSONL_PATH", jsonl)
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)

    for verdict in ("PASS", "FAIL"):
        args = type("A", (), {**vars(_RecordArgs), "verdict": verdict})()
        rr.cmd_record(args)

    lines = jsonl.read_text().strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["verdict"] == "PASS"
    assert json.loads(lines[1])["verdict"] == "FAIL"


def test_record_detail_empty(tmp_path, monkeypatch):
    jsonl = tmp_path / "runs.jsonl"
    monkeypatch.setattr(rr, "JSONL_PATH", jsonl)
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)

    args = type("A", (), {**vars(_RecordArgs), "detail": None})()
    rr.cmd_record(args)

    rec = json.loads(jsonl.read_text().strip())
    assert "detail" not in rec


def test_record_detail_float(tmp_path, monkeypatch):
    jsonl = tmp_path / "runs.jsonl"
    monkeypatch.setattr(rr, "JSONL_PATH", jsonl)
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)

    args = type("A", (), {**vars(_RecordArgs), "detail": ["cost=1.23", "count=5"]})()
    rr.cmd_record(args)

    rec = json.loads(jsonl.read_text().strip())
    assert rec["detail"]["cost"] == pytest.approx(1.23)
    assert rec["detail"]["count"] == 5


def test_record_defaults_to_null_not_zero(tmp_path, monkeypatch):
    jsonl = tmp_path / "runs.jsonl"
    monkeypatch.setattr(rr, "JSONL_PATH", jsonl)
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)

    class _Args:
        run_id = "abc"
        issue = 1
        intent = "fix"
        stage = "implement"
        verdict = "PASS"
        tokens_in = None
        tokens_out = None
        cost_usd = None
        duration_ms = None
        detail = None

    rr.cmd_record(_Args())
    rec = json.loads(jsonl.read_text().strip())
    assert rec["gen_ai.usage.input_tokens"] is None
    assert rec["gen_ai.usage.output_tokens"] is None
    assert rec["cost_usd"] is None
    assert rec["duration_ms"] is None


def test_record_explicit_zero_stays_zero_not_null(tmp_path, monkeypatch):
    jsonl = tmp_path / "runs.jsonl"
    monkeypatch.setattr(rr, "JSONL_PATH", jsonl)
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)

    class _Args:
        run_id = "abc"
        issue = 1
        intent = "fix"
        stage = "implement"
        verdict = "PASS"
        tokens_in = 0
        tokens_out = 0
        cost_usd = 0.0
        duration_ms = 0
        detail = None

    rr.cmd_record(_Args())
    rec = json.loads(jsonl.read_text().strip())
    assert rec["gen_ai.usage.input_tokens"] == 0
    assert rec["gen_ai.usage.output_tokens"] == 0


def test_post_seq_is_nonfatal(tmp_path, monkeypatch):
    jsonl = tmp_path / "runs.jsonl"
    monkeypatch.setattr(rr, "JSONL_PATH", jsonl)
    monkeypatch.setattr(rr, "SEQ_URL", "http://unreachable-host-99999:5341")

    # Should not raise even when Seq is unreachable
    rr.cmd_record(_RecordArgs())
    assert jsonl.exists()


@pytest.mark.skipif(_is_root(), reason="chmod 0o444 has no effect as root")
def test_record_ledger_write_failure_is_loud(tmp_path, monkeypatch, capsys):
    jsonl = tmp_path / "runs.jsonl"
    jsonl.write_text("")
    jsonl.chmod(0o444)
    monkeypatch.setattr(rr, "JSONL_PATH", jsonl)

    posted = []
    monkeypatch.setattr(rr, "_post_seq", lambda r: posted.append(r))
    health_events = []
    monkeypatch.setattr(
        rr, "emit_health_event",
        lambda event, issue, run_id, detail: health_events.append((event, issue, run_id, detail)),
    )

    with pytest.raises(OSError):
        rr.cmd_record(_RecordArgs())

    # Seq still gets the verdict -- the only remaining place it can land.
    assert len(posted) == 1
    assert posted[0]["stage"] == "conformance"

    assert len(health_events) == 1
    event, issue, run_id, detail = health_events[0]
    assert event == "factory.run_record.ledger_write_failed"
    assert issue == _RecordArgs.issue
    assert run_id == _RecordArgs.run_id
    assert detail["stage"] == "conformance"
    assert detail["path"] == str(jsonl)
    assert "error" in detail

    assert str(jsonl) in capsys.readouterr().err


# ---------------------------------------------------------------------------
# _parse_archon_cost
# ---------------------------------------------------------------------------

def test_parse_archon_cost_basic(tmp_path):
    cost_json = tmp_path / "cost.json"
    cost_json.write_text(json.dumps({
        "runId": "xyz",
        "nodes": [
            {
                "nodeId": "implement",
                "inputTokens": 120000,
                "outputTokens": 52000,
                "costUsd": 0.34,
                "durationMs": 300000,
                "modelUsage": {"claude-sonnet-4-6-20251101": 1},
            }
        ],
        "totals": {"costUsd": 0.34, "inputTokens": 120000, "outputTokens": 52000},
    }))

    nodes = rr._parse_archon_cost(cost_json)
    assert len(nodes) == 1
    assert nodes[0]["node_id"] == "implement"
    assert nodes[0]["gen_ai.usage.input_tokens"] == 120000
    assert nodes[0]["gen_ai.usage.output_tokens"] == 52000
    assert nodes[0]["cost_usd"] == pytest.approx(0.34)
    assert nodes[0]["duration_ms"] == 300000
    # #645: IDs are never shortened; the placeholder value still parses (ID alone).
    assert nodes[0]["model"] == "claude-sonnet-4-6-20251101"
    assert nodes[0]["models"] == [{"model": "claude-sonnet-4-6-20251101"}]


def test_parse_archon_cost_missing_file(tmp_path):
    assert rr._parse_archon_cost(tmp_path / "nonexistent.json") == []


def test_parse_archon_cost_empty_file(tmp_path):
    f = tmp_path / "cost.json"
    f.write_text("")
    assert rr._parse_archon_cost(f) == []


# ---------------------------------------------------------------------------
# _parse_archon_cost_with_capture (df#300)
# ---------------------------------------------------------------------------

def test_parse_archon_cost_capture_ok_when_nodes_present(tmp_path):
    cost_json = tmp_path / "cost.json"
    cost_json.write_text(json.dumps({
        "runId": "xyz",
        "nodes": [{"nodeId": "implement", "inputTokens": 1, "outputTokens": 1,
                   "costUsd": 0.01, "durationMs": 100, "modelUsage": {}}],
    }))
    nodes, capture = rr._parse_archon_cost_with_capture(cost_json, exit_code=0, stderr_text="")
    assert len(nodes) == 1
    assert capture == {"ok": True, "exit_code": 0, "stderr_excerpt": ""}


def test_parse_archon_cost_capture_not_ok_on_nonzero_exit(tmp_path):
    cost_json = tmp_path / "cost.json"
    cost_json.write_text("")
    nodes, capture = rr._parse_archon_cost_with_capture(
        cost_json, exit_code=127, stderr_text="archon: command not found\n"
    )
    assert nodes == []
    assert capture["ok"] is False
    assert capture["exit_code"] == 127
    assert "command not found" in capture["stderr_excerpt"]


def test_parse_archon_cost_capture_ok_valid_json_zero_nodes(tmp_path):
    # Archon ran fine and genuinely reports zero nodes (e.g. an ungated refine/plan
    # run) — this must NOT be flagged as a capture failure.
    cost_json = tmp_path / "cost.json"
    cost_json.write_text(json.dumps({"runId": "xyz", "nodes": []}))
    nodes, capture = rr._parse_archon_cost_with_capture(cost_json, exit_code=0, stderr_text="")
    assert nodes == []
    assert capture == {"ok": True, "exit_code": 0, "stderr_excerpt": ""}


def test_parse_archon_cost_capture_not_ok_on_unparseable_output(tmp_path):
    cost_json = tmp_path / "cost.json"
    cost_json.write_text("not json at all {{{")
    nodes, capture = rr._parse_archon_cost_with_capture(cost_json, exit_code=0, stderr_text="")
    assert nodes == []
    assert capture["ok"] is False
    assert capture["exit_code"] == 0


# ---------------------------------------------------------------------------
# _parse_artifact_stage
# ---------------------------------------------------------------------------

def test_parse_artifact_validation_pass():
    stage = rr._parse_artifact_stage("validation", "STATUS: PASS\nSome detail\n")
    assert stage["stage"] == "validation"
    assert stage["verdict"] == "PASS"


def test_parse_artifact_validation_fail():
    stage = rr._parse_artifact_stage("validation", "STATUS: FAIL\nError details\n")
    assert stage["verdict"] == "FAIL"


def test_parse_artifact_conformance_with_cycles():
    content = "STATUS: PASS\nCYCLES: 2\nVERDICT: Approved\n"
    stage = rr._parse_artifact_stage("conformance", content)
    assert stage["verdict"] == "PASS"
    assert stage["cycles"] == 2


def test_parse_artifact_conformance_blocked():
    content = "⛔ Material divergence\n"
    stage = rr._parse_artifact_stage("conformance", content)
    assert stage["verdict"] == "BLOCKED"


def test_parse_artifact_review_with_blockers():
    content = "STATUS: PASS\nBLOCKERS: 0\nADVISORY: 3\n"
    stage = rr._parse_artifact_stage("review", content)
    assert stage["verdict"] == "PASS"
    assert stage["blockers"] == 0
    assert stage["advisory"] == 3


def test_parse_artifact_conflict_none():
    content = "CONFLICT_VERDICT=none\n"
    stage = rr._parse_artifact_stage("conflict_resolution", content)
    assert stage["verdict"] == "none"


def test_parse_artifact_conflict_resolved():
    content = "**Status:** RESOLVED\nBranch: feat/123\n"
    stage = rr._parse_artifact_stage("conflict_resolution", content)
    assert stage["verdict"] == "RESOLVED"


def test_parse_artifact_missing_returns_none():
    assert rr._parse_artifact_stage("validation", "") is None


def test_parse_artifact_stage_generic_fallback_for_unseen_gate_type():
    # A name run_record.py has no bespoke overlay for (e.g. a future target-loop
    # GATE_TYPE) still round-trips through the shared generic parser — proving the
    # refactor's delegation, not just the four hardcoded names, actually works.
    content = "STATUS: BLOCKED\nGATE_TYPE: loop:nightly-scan-triage\nFINDINGS_COUNT: 1\nSEVERITY: high\n"
    result = rr._parse_artifact_stage("loop:nightly-scan-triage", content)
    assert result["stage"] == "loop:nightly-scan-triage"
    assert result["verdict"] == "BLOCKED"


def test_parse_artifact_validation_keeps_first_status_line_wins():
    # validation's original loop does `break` on the first STATUS: match (first-wins);
    # conformance/review deliberately have no break (last-wins). The shared
    # verdict.parse_verdict is last-wins throughout, so validation must NOT be routed
    # through it for STATUS extraction -- this pins that the refactor preserves
    # validation's distinct precedence rather than silently changing it.
    content = "STATUS: PASS\nsome prose\nSTATUS: FAIL\n"
    result = rr._parse_artifact_stage("validation", content)
    assert result["verdict"] == "PASS"


def test_parse_artifact_conformance_keeps_last_status_line_wins():
    # conformance's original loop has no break -- last STATUS: line wins. Pin this
    # explicitly so the shared parser's last-wins semantics are the *intended* match
    # for conformance/review, not an accidental side effect of delegation.
    content = "STATUS: PASS\nSTATUS: BLOCKED\nCYCLES: 1\n"
    result = rr._parse_artifact_stage("conformance", content)
    assert result["verdict"] == "BLOCKED"


# ---------------------------------------------------------------------------
# _compute_outcome
# ---------------------------------------------------------------------------

def test_outcome_failed_when_status_not_completed():
    out = rr._compute_outcome("failed", [])
    assert out["state"] == "failed"
    assert out["score"] == 0.0
    assert out["evidence"]["ungated"] is False


def test_outcome_blocked_on_validation_fail():
    stages = [{"stage": "validation", "verdict": "FAIL"}]
    out = rr._compute_outcome("completed", stages)
    assert out["state"] == "blocked"
    assert out["score"] == 0.0


def test_outcome_blocked_on_conformance_blocked():
    stages = [
        {"stage": "validation", "verdict": "PASS"},
        {"stage": "conformance", "verdict": "BLOCKED", "cycles": 3},
    ]
    out = rr._compute_outcome("completed", stages)
    assert out["state"] == "blocked"
    assert out["score"] == 0.0


def test_outcome_blocked_on_review_blocked():
    stages = [{"stage": "review", "verdict": "BLOCKED", "blockers": 2}]
    out = rr._compute_outcome("completed", stages)
    assert out["state"] == "blocked"


def test_outcome_produced_ungated_when_no_gate_stages():
    # e.g. a refine/plan run — conflict_resolution alone is not a gate stage.
    stages = [{"stage": "conflict_resolution", "verdict": "none"}]
    out = rr._compute_outcome("completed", stages)
    assert out["state"] == "produced_ungated"
    assert out["score"] == 1.0
    assert out["evidence"]["ungated"] is True


def test_outcome_delivered_clean_zero_friction():
    stages = [
        {"stage": "validation", "verdict": "PASS"},
        {"stage": "conformance", "verdict": "PASS", "cycles": 0},
        {"stage": "review", "verdict": "PASS", "blockers": 0, "advisory": 0},
    ]
    out = rr._compute_outcome("completed", stages)
    assert out["state"] == "delivered_clean"
    assert out["score"] == 1.0
    assert out["evidence"]["penalties"] == []


def test_outcome_delivered_with_findings_conformance_cycles():
    stages = [
        {"stage": "validation", "verdict": "PASS"},
        {"stage": "conformance", "verdict": "PASS", "cycles": 2},
        {"stage": "review", "verdict": "PASS", "blockers": 0, "advisory": 0},
    ]
    out = rr._compute_outcome("completed", stages)
    assert out["state"] == "delivered_with_findings"
    assert out["score"] == pytest.approx(0.80)  # 1.0 - 0.10*2
    assert out["evidence"]["penalties"] == [
        {"reason": "conformance_cycles", "count": 2, "delta": -0.20}
    ]


def test_outcome_delivered_with_findings_review_advisory():
    stages = [
        {"stage": "review", "verdict": "PASS", "blockers": 0, "advisory": 3},
    ]
    out = rr._compute_outcome("completed", stages)
    assert out["state"] == "delivered_with_findings"
    assert out["score"] == pytest.approx(0.85)  # 1.0 - 0.05*3


def test_outcome_score_floor_at_quarter():
    stages = [
        {"stage": "conformance", "verdict": "PASS", "cycles": 20},
        {"stage": "review", "verdict": "PASS", "advisory": 20},
    ]
    out = rr._compute_outcome("completed", stages)
    assert out["score"] == 0.25


def test_outcome_evidence_includes_gate_stages_only():
    stages = [
        {"stage": "validation", "verdict": "PASS"},
        {"stage": "conflict_resolution", "verdict": "RESOLVED"},
    ]
    out = rr._compute_outcome("completed", stages)
    names = [s["stage"] for s in out["evidence"]["gate_stages"]]
    assert names == ["validation"]


# ---------------------------------------------------------------------------
# _wall_clock_seconds
# ---------------------------------------------------------------------------

def test_wall_clock_seconds_basic():
    secs = rr._wall_clock_seconds("2026-06-12T04:00:00Z", "2026-06-12T04:05:30Z")
    assert secs == 330


def test_wall_clock_seconds_malformed_returns_zero():
    assert rr._wall_clock_seconds("not-a-date", "2026-06-12T04:00:00Z") == 0
    assert rr._wall_clock_seconds("", "") == 0


def test_wall_clock_seconds_never_negative():
    # started_at after completed_at (clock skew) must not go negative.
    secs = rr._wall_clock_seconds("2026-06-12T04:05:00Z", "2026-06-12T04:00:00Z")
    assert secs == 0


# ---------------------------------------------------------------------------
# _read_ledger_rows
# ---------------------------------------------------------------------------

def _ledger_row(run_id="run-1", status=200, in_tok=10, out_tok=5):
    return {
        "run_id": run_id, "status": status,
        "gen_ai.usage.input_tokens": in_tok, "gen_ai.usage.output_tokens": out_tok,
        "gen_ai.usage.cache_read_input_tokens": 0, "gen_ai.usage.cache_creation_input_tokens": 0,
        "tool_bytes": 100, "system_bytes": 50, "largest_tools": [{"name": "Bash", "bytes": 40}],
    }


def test_read_ledger_rows_missing_file_not_available(tmp_path):
    rows, available = rr._read_ledger_rows("run-1", tmp_path / "missing.jsonl")
    assert rows == []
    assert available is False


def test_read_ledger_rows_filters_by_run_id(tmp_path):
    path = tmp_path / "request-ledger.jsonl"
    path.write_text(
        json.dumps(_ledger_row("run-1")) + "\n" + json.dumps(_ledger_row("run-2")) + "\n"
    )
    rows, available = rr._read_ledger_rows("run-1", path)
    assert available is True
    assert len(rows) == 1
    assert rows[0]["run_id"] == "run-1"


def test_read_ledger_rows_includes_rotation_backups(tmp_path):
    path = tmp_path / "request-ledger.jsonl"
    path.write_text(json.dumps(_ledger_row("run-1", in_tok=1)) + "\n")
    backup = tmp_path / "request-ledger.jsonl.1"
    backup.write_text(json.dumps(_ledger_row("run-1", in_tok=2)) + "\n")
    rows, available = rr._read_ledger_rows("run-1", path)
    assert available is True
    assert len(rows) == 2


def test_read_ledger_rows_skips_malformed_lines(tmp_path):
    path = tmp_path / "request-ledger.jsonl"
    path.write_text("not json\n" + json.dumps(_ledger_row("run-1")) + "\n")
    rows, available = rr._read_ledger_rows("run-1", path)
    assert len(rows) == 1


# ---------------------------------------------------------------------------
# _compute_retry_spend / _compute_ledger_mechanics
# ---------------------------------------------------------------------------

def test_compute_retry_spend_counts_failed_rows_only():
    rows = [_ledger_row(status=200, in_tok=10, out_tok=5), _ledger_row(status=529, in_tok=7, out_tok=3)]
    spend = rr._compute_retry_spend(rows)
    assert spend == {"tokens": 10, "request_count": 1}


def _write_generation(directory, name, rows, mtime=None):
    """A ledger generation file: gzip-compressed when the name says .gz (or .gz.tmp.*)."""
    path = directory / name
    data = "".join(json.dumps(r) + "\n" for r in rows).encode()
    if name.endswith(".gz") or ".gz.tmp." in name:
        data = gzip.compress(data)
    path.write_bytes(data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_temporary_file_is_not_a_generation(tmp_path):
    ledger = tmp_path / "request-ledger.jsonl"
    ledger.write_text(json.dumps(_ledger_row("run-1", in_tok=1)) + "\n")
    gz = _write_generation(tmp_path, "request-ledger.jsonl.1.gz", [_ledger_row("run-1", in_tok=2)])
    _write_generation(tmp_path, "request-ledger.jsonl.2.gz.tmp.0123456789abcdef",
                      [_ledger_row("run-1", in_tok=9)])
    assert list(rr._iter_ledger_paths(ledger)) == [ledger, gz]


def test_plain_preferred_when_both_forms_exist(tmp_path):
    ledger = tmp_path / "request-ledger.jsonl"
    ledger.write_text(json.dumps(_ledger_row("run-1", in_tok=1)) + "\n")
    plain = _write_generation(tmp_path, "request-ledger.jsonl.1", [_ledger_row("run-1", in_tok=2)])
    _write_generation(tmp_path, "request-ledger.jsonl.1.gz",
                      [_ledger_row("run-1", in_tok=2), _ledger_row("run-1", in_tok=7)])
    assert list(rr._iter_ledger_paths(ledger)) == [ledger, plain]
    rows, _ = rr._read_ledger_rows("run-1", ledger)
    assert [r["gen_ai.usage.input_tokens"] for r in rows] == [1, 2]


def test_reader_finds_rows_in_live_plain_and_gz(tmp_path):
    ledger = tmp_path / "request-ledger.jsonl"
    ledger.write_text(json.dumps(_ledger_row("run-1", in_tok=1)) + "\n")
    _write_generation(tmp_path, "request-ledger.jsonl.3", [_ledger_row("run-1", in_tok=2)])
    _write_generation(tmp_path, "request-ledger.jsonl.2.gz", [_ledger_row("run-1", in_tok=3)])
    _write_generation(tmp_path, "request-ledger.jsonl.1.gz", [_ledger_row("run-1", in_tok=4),
                                                              _ledger_row("run-2", in_tok=99)])
    rows, available = rr._read_ledger_rows("run-1", ledger)
    assert available is True
    assert [r["gen_ai.usage.input_tokens"] for r in rows] == [1, 2, 3, 4]


def test_generations_older_than_the_run_are_not_opened(tmp_path, monkeypatch):
    from factory_core import rotation
    ledger = tmp_path / "request-ledger.jsonl"
    ledger.write_text(json.dumps(_ledger_row("run-1", in_tok=1)) + "\n")
    started = time.time() - 600
    old = _write_generation(tmp_path, "request-ledger.jsonl.1.gz", [_ledger_row("run-1", in_tok=2)],
                            mtime=started - 3600)
    _write_generation(tmp_path, "request-ledger.jsonl.2", [_ledger_row("run-1", in_tok=3)],
                      mtime=started + 60)
    opened = []
    original = rotation.open_regular
    monkeypatch.setattr(rotation, "open_regular",
                        lambda path, *a, **k: opened.append(Path(path)) or original(path, *a, **k))
    rows, _ = rr._read_ledger_rows("run-1", ledger, since_epoch=started)
    assert sorted(r["gen_ai.usage.input_tokens"] for r in rows) == [1, 3]
    assert old not in opened


def test_oversized_gz_is_abandoned(tmp_path, monkeypatch, capsys):
    import tracemalloc
    from factory_core import model_proxy as mp
    monkeypatch.setattr(mp, "MAX_LEDGER_BYTES", 100_000)  # bound: 200,000 decompressed bytes
    monkeypatch.setattr(mp, "DEFAULT_MAX_LEDGER_BYTES", 100_000)
    ledger = tmp_path / "request-ledger.jsonl"
    ledger.write_text(json.dumps(_ledger_row("run-1", in_tok=1)) + "\n")
    _write_generation(tmp_path, "request-ledger.jsonl.2", [_ledger_row("run-1", in_tok=2)])
    forged = tmp_path / "request-ledger.jsonl.1.gz"
    with gzip.open(forged, "wb") as fh:
        fh.write((json.dumps(_ledger_row("run-1", in_tok=3)) + "\n").encode())
        chunk = b"0" * (1 << 20)
        for _ in range(50):  # 50 MiB in one line, about 50 KB compressed
            fh.write(chunk)
    assert forged.stat().st_size < 200_000  # passes the open-time size check: R3 must stop it
    capsys.readouterr()
    tracemalloc.start()
    try:
        rows, available = rr._read_ledger_rows("run-1", ledger)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert available is True
    assert sorted(r["gen_ai.usage.input_tokens"] for r in rows) == [1, 2]  # the forged one adds nothing
    assert peak < 5 * 1024 * 1024
    assert capsys.readouterr().err.count("factory-rotation: abandoned ") == 1


@pytest.mark.parametrize("name", ["request-ledger.jsonl.1", "request-ledger.jsonl.1.gz"])
def test_a_lowered_threshold_still_reads_older_generations(tmp_path, monkeypatch, name):
    from factory_core import model_proxy as mp
    monkeypatch.setattr(mp, "MAX_LEDGER_BYTES", 1_000)  # the operator lowered it after rotating
    ledger = tmp_path / "request-ledger.jsonl"
    ledger.write_text(json.dumps(_ledger_row("run-1", in_tok=1)) + "\n")
    old = [_ledger_row("run-1", in_tok=2)] + [dict(_ledger_row("run-2"), pad="x" * 500)] * 20
    _write_generation(tmp_path, name, old)
    assert sum(len(json.dumps(r)) for r in old) > 2 * mp.MAX_LEDGER_BYTES
    rows, available = rr._read_ledger_rows("run-1", ledger)
    assert available is True
    assert sorted(r["gen_ai.usage.input_tokens"] for r in rows) == [1, 2]


@pytest.mark.parametrize("where", ["gz", "plain", "live"])
def test_a_line_over_the_cap_abandons_the_file(tmp_path, monkeypatch, capsys, where):
    # R3 with the DEFAULT threshold: the decompressed-bytes bound alone is 200 MiB, and one
    # line may fill it. The line cap keeps the reader's memory flat whatever the threshold.
    import tracemalloc
    monkeypatch.setattr(rr, "MAX_LEDGER_LINE_BYTES", 64 * 1024)
    ledger = tmp_path / "request-ledger.jsonl"
    good = (json.dumps(_ledger_row("run-1", in_tok=1)) + "\n").encode()
    long_line = good + b"0" * (8 * 1024 * 1024)  # one valid row, then 8 MiB with no newline
    if where == "live":
        ledger.write_bytes(long_line)
        _write_generation(tmp_path, "request-ledger.jsonl.1", [_ledger_row("run-1", in_tok=2)])
    else:
        ledger.write_bytes(good)
        name = "request-ledger.jsonl.1" + (".gz" if where == "gz" else "")
        (tmp_path / name).write_bytes(gzip.compress(long_line) if where == "gz" else long_line)
        _write_generation(tmp_path, "request-ledger.jsonl.2", [_ledger_row("run-1", in_tok=2)])
    capsys.readouterr()
    tracemalloc.start()
    try:
        rows, available = rr._read_ledger_rows("run-1", ledger)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert available is True
    # The file with the long line is read whole or not at all; the other file still counts.
    assert [r["gen_ai.usage.input_tokens"] for r in rows] == ([2] if where == "live" else [1, 2])
    assert peak < 2 * 1024 * 1024
    assert capsys.readouterr().err.count("factory-rotation: abandoned ") == 1


def test_append_is_not_blocked_while_a_reader_reads(tmp_path, monkeypatch):
    from factory_core import model_proxy as mp
    ledger = tmp_path / "request-ledger.jsonl"
    monkeypatch.setattr(mp, "LEDGER_PATH", ledger)
    mp.append_ledger(_ledger_row("run-1"))  # also creates request-ledger.jsonl.lock
    reading, release = threading.Event(), threading.Event()
    original = rr._ledger_lines

    def slow_lines(*args):
        reading.set()
        release.wait(10)
        yield from original(*args)

    monkeypatch.setattr(rr, "_ledger_lines", slow_lines)
    result = {}
    reader = threading.Thread(target=lambda: result.update(read=rr._read_ledger_rows("run-1", ledger)))
    reader.start()
    try:
        assert reading.wait(5)
        writer = threading.Thread(target=mp.append_ledger, args=(_ledger_row("run-1"),))
        started = time.monotonic()
        writer.start()
        writer.join(2)
        elapsed = time.monotonic() - started
    finally:
        release.set()
        reader.join(10)
    assert not writer.is_alive() and elapsed < 1.5  # it would wait the full 10 s if the read held the lock
    assert len(result["read"][0]) == 1  # the snapshot predates the second append


def test_reader_does_not_create_the_lock_file(tmp_path):
    ledger = tmp_path / "request-ledger.jsonl"
    ledger.write_text(json.dumps(_ledger_row("run-1")) + "\n")
    rows, available = rr._read_ledger_rows("run-1", ledger)
    assert (len(rows), available) == (1, True)
    assert not (tmp_path / "request-ledger.jsonl.lock").exists()


def test_reader_proceeds_when_the_lock_is_held(tmp_path):
    ledger = tmp_path / "request-ledger.jsonl"
    ledger.write_text(json.dumps(_ledger_row("run-1")) + "\n")
    expected = rr._read_ledger_rows("run-1", ledger)
    with open(tmp_path / "request-ledger.jsonl.lock", "a") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        started = time.monotonic()
        result = rr._read_ledger_rows("run-1", ledger)
        elapsed = time.monotonic() - started
    assert result == expected
    assert elapsed < 3


_ROTATING_WRITER = (
    "import sys, time\n"
    "from factory_core import model_proxy as mp\n"
    "writer, count = sys.argv[1], int(sys.argv[2])\n"
    "for i in range(count):\n"
    "    created = mp.append_ledger({'run_id': 'run-c', 'writer': writer, 'i': i, 'pad': 'x' * 20})\n"
    "    if created is not None:\n"
    "        mp.compress_ledger_generation(created)\n"
    "    time.sleep(0.002)\n"
)


def test_concurrent_read_is_consistent(tmp_path):
    # Writers rotate about every 25 rows; every read must be a snapshot: per writer, the
    # rows 0..k with none missing and none repeated. The writers sleep 2 ms between rows so
    # the reader's LOCK_SH|LOCK_NB polling is not starved past READ_LOCK_WAIT_SECONDS (which
    # would drop it to the unlocked R5 path). On a failure here, check for starvation first.
    ledger = tmp_path / "request-ledger.jsonl"
    env = dict(os.environ, PYTHONPATH=str(_SCRIPTS_DIR), MODEL_PROXY_LEDGER_PATH=str(ledger),
               MODEL_PROXY_MAX_BYTES="2000")
    writers = [subprocess.Popen([sys.executable, "-c", _ROTATING_WRITER, str(w), "300"], env=env,
                                stderr=subprocess.DEVNULL) for w in range(4)]
    reads = 0
    try:
        while any(p.poll() is None for p in writers):
            rows, _ = rr._read_ledger_rows("run-c", ledger)
            by_writer = {}
            for row in rows:
                by_writer.setdefault(row["writer"], []).append(row["i"])
            for writer, seen in by_writer.items():
                assert sorted(seen) == list(range(len(seen))), (
                    f"read {reads}: writer {writer} has a missing or repeated row")
            reads += 1
    finally:
        for p in writers:
            p.wait(timeout=120)
    assert [p.returncode for p in writers] == [0] * 4
    assert reads >= 10
    rows, _ = rr._read_ledger_rows("run-c", ledger)
    assert len(rows) == 1200


def test_compute_retry_spend_zero_when_no_failures():
    rows = [_ledger_row(status=200)]
    assert rr._compute_retry_spend(rows) == {"tokens": 0, "request_count": 0}


def test_compute_ledger_mechanics_cache_hit_ratio():
    rows = [
        {**_ledger_row(in_tok=100), "gen_ai.usage.cache_read_input_tokens": 40},
    ]
    mech = rr._compute_ledger_mechanics(rows)
    assert mech["cache_hit_ratio"] == pytest.approx(40 / 140)
    assert mech["tool_schema_overhead_bytes"] == 100
    assert mech["largest_tools"][0]["name"] == "Bash"


def test_compute_ledger_mechanics_empty_rows():
    mech = rr._compute_ledger_mechanics([])
    assert mech["cache_hit_ratio"] is None
    assert mech["tool_schema_overhead_bytes"] == 0
    assert mech["largest_tools"] == []


# ---------------------------------------------------------------------------
# assemble command
# ---------------------------------------------------------------------------

class _AssembleArgs:
    run_id = "abc123"
    issue = 333
    intent = "new"
    started_at = "2026-06-12T04:00:00Z"
    archon_cost_json = None
    status = "completed"
    ledger_path = None
    clone_dir = "."

    def __init__(self, artifacts_dir, out_file):
        self.artifacts_dir = str(artifacts_dir)
        self.out_file = str(out_file)


def test_assemble_builds_run_record(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    (tmp_path / "validation.md").write_text("STATUS: PASS\n")
    (tmp_path / "conformance.md").write_text("STATUS: PASS\nCYCLES: 1\n")
    (tmp_path / "review.md").write_text("STATUS: PASS\nBLOCKERS: 0\nADVISORY: 2\n")

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    rr.cmd_assemble(args)

    assert out.exists()
    rec = json.loads(out.read_text())
    assert rec["run_id"] == "abc123"
    assert rec["issue_number"] == 333
    assert len(rec["stages"]) == 3
    stages_by_name = {s["stage"]: s for s in rec["stages"]}
    assert stages_by_name["validation"]["verdict"] == "PASS"
    assert stages_by_name["conformance"]["cycles"] == 1
    assert stages_by_name["review"]["blockers"] == 0
    assert rec["artifacts"]["validation"] == "STATUS: PASS\n"
    assert rec["started_at"] == "2026-06-12T04:00:00Z"
    assert rec["completed_at"]


def test_assemble_missing_artifacts_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    rr.cmd_assemble(args)

    rec = json.loads(out.read_text())
    assert rec["stages"] == []
    assert rec["artifacts"] == {}


@pytest.mark.parametrize("kind", ["undecodable_bytes", "directory_named_review_md"])
def test_assemble_skips_unreadable_gate_file_but_still_writes_record(tmp_path, monkeypatch, kind):
    """#583: an unreadable gate file (not valid UTF-8, or a directory with that name)
    must skip the file — never lose the whole run record or the cost report."""
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")
    events = []
    monkeypatch.setattr(rr, "emit_health_event",
                        lambda event, issue, run_id, detail: events.append((event, issue, run_id, detail)))

    (tmp_path / "validation.md").write_text("STATUS: PASS\n")
    if kind == "undecodable_bytes":
        (tmp_path / "review.md").write_bytes(b"\xff\xfe\x00\x01")
    else:
        (tmp_path / "review.md").mkdir()

    out = tmp_path / "run-record.json"
    rr.cmd_assemble(_AssembleArgs(tmp_path, out))

    assert out.exists()
    rec = json.loads(out.read_text())
    assert rec["artifacts"] == {"validation": "STATUS: PASS\n"}
    assert rec["gate_artifact_lookup"]["unreadable"] == ["review"]
    assert [e[0] for e in events] == ["factory.run_record.gate_artifact_unreadable"]
    assert events[0][1] == 333
    assert events[0][2] == "abc123"
    assert events[0][3]["artifact"] == "review"


def test_run_record_paths_reject_trailing_newline_run_id(tmp_path):
    """#583: `$` would let "ok-1\\n" through; fullmatch must not (can't escape runs/, but
    the segment must stay a plain path segment)."""
    assert rr._run_record_path(tmp_path / "root", "ok-1\n") is None
    assert rr._durable_run_record_path("ok-1\n") is None
    # positive control: a plain segment still passes
    assert rr._run_record_path(tmp_path / "root", "ok-1") == tmp_path / "root" / "ok-1" / "run-record.json"
    assert rr._durable_run_record_path("ok-1") == rr.SCHEDULER_STATE_DIR / "run-records" / "ok-1.json"


def test_assemble_incorporates_archon_cost(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    cost_json = tmp_path / "cost.json"
    cost_json.write_text(json.dumps({
        "runId": "abc123",
        "nodes": [{"nodeId": "implement", "inputTokens": 100, "outputTokens": 50,
                   "costUsd": 0.01, "durationMs": 60000, "modelUsage": {}}],
        "totals": {"costUsd": 0.01, "inputTokens": 100, "outputTokens": 50},
    }))

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    args.archon_cost_json = str(cost_json)
    rr.cmd_assemble(args)

    rec = json.loads(out.read_text())
    assert len(rec["nodes"]) == 1
    assert rec["nodes"][0]["gen_ai.usage.input_tokens"] == 100
    assert rec["totals"]["gen_ai.usage.input_tokens"] == 100
    assert rec["totals"]["cost_usd"] == pytest.approx(0.01)


def test_assemble_records_archon_cost_capture_ok(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    cost_json = tmp_path / "cost.json"
    cost_json.write_text(json.dumps({
        "runId": "abc123",
        "nodes": [{"nodeId": "implement", "inputTokens": 1, "outputTokens": 1,
                   "costUsd": 0.01, "durationMs": 1, "modelUsage": {}}],
    }))

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    args.archon_cost_json = str(cost_json)
    args.archon_cost_exit_code = 0
    args.archon_cost_stderr_file = None
    rr.cmd_assemble(args)

    rec = json.loads(out.read_text())
    assert rec["archon_cost_capture"] == {"ok": True, "exit_code": 0, "stderr_excerpt": ""}


def test_assemble_records_archon_cost_capture_failure_when_nodes_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    stderr_file = tmp_path / "archon-cost.stderr"
    stderr_file.write_text("archon: unknown command 'workflow cost'\n")

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    args.archon_cost_json = str(tmp_path / "does-not-exist.json")
    args.archon_cost_exit_code = 127
    args.archon_cost_stderr_file = str(stderr_file)
    rr.cmd_assemble(args)

    rec = json.loads(out.read_text())
    assert rec["archon_cost_capture"]["ok"] is False
    assert rec["archon_cost_capture"]["exit_code"] == 127
    assert "unknown command" in rec["archon_cost_capture"]["stderr_excerpt"]


def test_assemble_writes_durable_per_run_record(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")
    state_dir = tmp_path / "state"
    monkeypatch.setattr(rr, "SCHEDULER_STATE_DIR", state_dir)

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    rr.cmd_assemble(args)

    durable_path = state_dir / "run-records" / "abc123.json"
    assert durable_path.exists()
    durable_rec = json.loads(durable_path.read_text())
    ephemeral_rec = json.loads(out.read_text())
    assert durable_rec == ephemeral_rec


def test_assemble_durable_write_upserts_same_run_id(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")
    state_dir = tmp_path / "state"
    monkeypatch.setattr(rr, "SCHEDULER_STATE_DIR", state_dir)

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    rr.cmd_assemble(args)  # first write (e.g. on_failure path)
    args.status = "completed"
    rr.cmd_assemble(args)  # second write for the same run_id (success path overwrite)

    durable_path = state_dir / "run-records" / "abc123.json"
    durable_rec = json.loads(durable_path.read_text())
    assert durable_rec["status"] == "completed"


def test_assemble_emits_jsonl_per_stage(tmp_path, monkeypatch):
    jsonl = tmp_path / "runs.jsonl"
    monkeypatch.setattr(rr, "JSONL_PATH", jsonl)
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    (tmp_path / "validation.md").write_text("STATUS: PASS\n")
    (tmp_path / "conformance.md").write_text("STATUS: PASS\nCYCLES: 0\n")

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    rr.cmd_assemble(args)

    lines = jsonl.read_text().strip().splitlines()
    assert len(lines) == 2
    stages = [json.loads(l)["stage"] for l in lines]
    assert "validation" in stages
    assert "conformance" in stages


class _AssembleArgsWithProfile(_AssembleArgs):
    side_effect_level = 5
    side_effect_profile = "v1"


def test_assemble_stage_records_carry_side_effect_fields(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    (tmp_path / "validation.md").write_text("STATUS: PASS\n")

    out = tmp_path / "run-record.json"
    args = _AssembleArgsWithProfile(tmp_path, out)
    rr.cmd_assemble(args)

    lines = [json.loads(l) for l in (tmp_path / "runs.jsonl").read_text().strip().splitlines()]
    assert lines and all(l["side_effect_level"] == 5 for l in lines)
    assert all(l["side_effect_profile"] == "v1" for l in lines)


def test_assemble_stage_stub_rows_use_null_not_zero(tmp_path, monkeypatch):
    jsonl = tmp_path / "runs.jsonl"
    monkeypatch.setattr(rr, "JSONL_PATH", jsonl)
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    (tmp_path / "validation.md").write_text("STATUS: PASS\n")

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    rr.cmd_assemble(args)

    line = json.loads(jsonl.read_text().strip().splitlines()[0])
    assert line["gen_ai.usage.input_tokens"] is None
    assert line["gen_ai.usage.output_tokens"] is None
    assert line["cost_usd"] is None
    assert line["duration_ms"] is None


# ---------------------------------------------------------------------------
# harness_economics (via cmd_assemble)
# ---------------------------------------------------------------------------

def test_assemble_attaches_harness_economics_ungated(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)  # no validation/conformance/review artifacts
    rr.cmd_assemble(args)

    rec = json.loads(out.read_text())
    he = rec["harness_economics"]
    assert he["policy_version"] == rr.POLICY_VERSION
    assert he["outcome"]["state"] == "produced_ungated"
    assert he["outcome"]["score"] == 1.0
    assert he["ledger_available"] is False
    assert he["ledger_rows_correlated"] == 0
    assert he["ledger_mechanics"] is None
    assert he["retry_spend"] == {"tokens": None, "request_count": None}
    assert he["failure_spend"] == {"tokens": 0, "basis": "retry_only", "by_class": {}}


def test_assemble_harness_economics_delivered_clean_with_cost(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    (tmp_path / "validation.md").write_text("STATUS: PASS\n")
    (tmp_path / "conformance.md").write_text("STATUS: PASS\nCYCLES: 0\n")
    (tmp_path / "review.md").write_text("STATUS: PASS\nBLOCKERS: 0\nADVISORY: 0\n")

    cost_json = tmp_path / "cost.json"
    cost_json.write_text(json.dumps({
        "runId": "abc123",
        "nodes": [{"nodeId": "implement", "inputTokens": 800000, "outputTokens": 200000,
                   "costUsd": 2.5, "durationMs": 1000, "modelUsage": {}}],
        "totals": {"costUsd": 2.5, "inputTokens": 800000, "outputTokens": 200000},
    }))

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    args.archon_cost_json = str(cost_json)
    rr.cmd_assemble(args)

    rec = json.loads(out.read_text())
    he = rec["harness_economics"]
    assert he["outcome"]["state"] == "delivered_clean"
    assert he["cost_per_task"] == pytest.approx(2.5)
    assert he["tokens_per_task"] == 1_000_000
    assert he["factory_cpm"] == pytest.approx(1.0)  # score 1.0 * 1e6 / 1_000_000 tokens


def test_assemble_harness_economics_tokens_zero_cpm_null(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    rr.cmd_assemble(args)

    rec = json.loads(out.read_text())
    assert rec["harness_economics"]["factory_cpm"] is None


def test_assemble_harness_economics_status_failed(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    args.status = "failed"
    rr.cmd_assemble(args)

    rec = json.loads(out.read_text())
    assert rec["status"] == "failed"
    assert rec["harness_economics"]["outcome"]["state"] == "failed"
    assert rec["harness_economics"]["outcome"]["score"] == 0.0


def test_assemble_harness_economics_failure_spend_whole_run_when_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    (tmp_path / "validation.md").write_text("STATUS: FAIL\n")

    cost_json = tmp_path / "cost.json"
    cost_json.write_text(json.dumps({
        "runId": "abc123",
        "nodes": [{"nodeId": "implement", "inputTokens": 100, "outputTokens": 50,
                   "costUsd": 0.01, "durationMs": 1000, "modelUsage": {}}],
        "totals": {"costUsd": 0.01, "inputTokens": 100, "outputTokens": 50},
    }))

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    args.archon_cost_json = str(cost_json)
    rr.cmd_assemble(args)

    rec = json.loads(out.read_text())
    he = rec["harness_economics"]
    assert he["outcome"]["state"] == "blocked"
    assert he["failure_spend"] == {"tokens": 150, "basis": "whole_run", "by_class": {}}


def test_assemble_harness_economics_with_ledger_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    ledger = tmp_path / "request-ledger.jsonl"
    ledger.write_text(
        json.dumps({
            "run_id": "abc123", "status": 200,
            "gen_ai.usage.input_tokens": 10, "gen_ai.usage.output_tokens": 5,
            "gen_ai.usage.cache_read_input_tokens": 2, "tool_bytes": 30, "system_bytes": 10,
            "largest_tools": [],
        }) + "\n" +
        json.dumps({
            "run_id": "abc123", "status": 529,
            "gen_ai.usage.input_tokens": 7, "gen_ai.usage.output_tokens": 3,
            "gen_ai.usage.cache_read_input_tokens": 0, "tool_bytes": 20, "system_bytes": 10,
            "largest_tools": [],
        }) + "\n"
    )
    monkeypatch.setattr(rr, "LEDGER_PATH", ledger)

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    rr.cmd_assemble(args)

    rec = json.loads(out.read_text())
    he = rec["harness_economics"]
    assert he["ledger_available"] is True
    assert he["ledger_rows_correlated"] == 2
    assert he["retry_spend"] == {"tokens": 10, "request_count": 1}
    assert he["ledger_mechanics"]["cache_hit_ratio"] == pytest.approx(2 / 19)


# ---------------------------------------------------------------------------
# issue-economics
# ---------------------------------------------------------------------------

def test_build_issue_economics_groups_by_run_issue_phase(tmp_path):
    ledger = tmp_path / "request-ledger.jsonl"
    ledger.write_text(
        json.dumps({"run_id": "run-1", "issue_number": 235, "intent": "implement",
                    "stage": "implement", "status": 200,
                    "gen_ai.usage.input_tokens": 100, "gen_ai.usage.output_tokens": 50}) + "\n" +
        json.dumps({"run_id": "run-1", "issue_number": 235, "intent": "implement",
                    "stage": "implement", "status": 529,
                    "gen_ai.usage.input_tokens": 20, "gen_ai.usage.output_tokens": 5}) + "\n" +
        json.dumps({"run_id": "run-2", "issue_number": 235, "intent": "plan",
                    "stage": "plan", "status": 200,
                    "gen_ai.usage.input_tokens": 10, "gen_ai.usage.output_tokens": 5}) + "\n" +
        json.dumps({"run_id": "run-3", "issue_number": 999, "intent": "implement",
                    "stage": "implement", "status": 200,
                    "gen_ai.usage.input_tokens": 999, "gen_ai.usage.output_tokens": 999}) + "\n"
    )
    artifacts_root = tmp_path / "runs"
    (artifacts_root / "run-1").mkdir(parents=True)
    (artifacts_root / "run-1" / "run-record.json").write_text(json.dumps({
        "totals": {"cost_usd": 1.5},
        "harness_economics": {"outcome": {"state": "delivered_clean", "score": 1.0},
                               "factory_cpm": 5714.0},
    }))
    # run-2 has no retained run-record.json — overlay must degrade gracefully.

    result = rr._build_issue_economics(235, ledger_path=ledger, artifacts_root=artifacts_root)

    assert set(result["runs"].keys()) == {"run-1", "run-2"}
    run1 = result["runs"]["run-1"]
    assert run1["intent"] == "implement"
    assert run1["stage"] == "implement"
    assert run1["request_count"] == 2
    assert run1["retry_spend"] == {"tokens": 25, "request_count": 1}
    assert run1["cost_usd"] == pytest.approx(1.5)
    assert run1["outcome_state"] == "delivered_clean"
    assert run1["factory_cpm"] == pytest.approx(5714.0)

    run2 = result["runs"]["run-2"]
    assert run2["cost_usd"] is None
    assert run2["outcome_state"] is None


def test_build_issue_economics_no_rows_for_issue(tmp_path):
    ledger = tmp_path / "request-ledger.jsonl"
    ledger.write_text(json.dumps({"run_id": "run-1", "issue_number": 1, "intent": "x",
                                   "stage": "x", "status": 200,
                                   "gen_ai.usage.input_tokens": 1, "gen_ai.usage.output_tokens": 1}) + "\n")
    result = rr._build_issue_economics(999, ledger_path=ledger, artifacts_root=tmp_path / "runs")
    assert result["runs"] == {}


# ---------------------------------------------------------------------------
# backfill-economics
# ---------------------------------------------------------------------------

def test_backfill_economics_full_recompute(tmp_path):
    run_dir = tmp_path / "runs" / "run-1"
    run_dir.mkdir(parents=True)
    (run_dir / "run-record.json").write_text(json.dumps({
        "run_id": "run-1", "status": "completed",
        "started_at": "2026-06-12T04:00:00Z", "completed_at": "2026-06-12T04:01:00Z",
        "stages": [{"stage": "validation", "verdict": "PASS"}],
        "totals": {"gen_ai.usage.input_tokens": 100, "gen_ai.usage.output_tokens": 50, "cost_usd": 0.02},
    }))
    ledger = tmp_path / "request-ledger.jsonl"
    ledger.write_text(json.dumps({"run_id": "run-1", "status": 200,
                                   "gen_ai.usage.input_tokens": 100, "gen_ai.usage.output_tokens": 50}) + "\n")

    ok = rr._backfill_run_economics("run-1", artifacts_root=tmp_path / "runs", ledger_path=ledger)
    assert ok is True

    updated = json.loads((run_dir / "run-record.json").read_text())
    assert "harness_economics" in updated
    assert updated["harness_economics"]["ledger_available"] is True
    # "validation" is a gate stage (GATE_STAGE_NAMES, Task 1) with verdict PASS and no
    # friction signals present -> delivered_clean, not produced_ungated (which requires
    # zero gate stages).
    assert updated["harness_economics"]["outcome"]["state"] == "delivered_clean"


def test_backfill_economics_ledger_rotated_away_degrades(tmp_path):
    run_dir = tmp_path / "runs" / "run-2"
    run_dir.mkdir(parents=True)
    (run_dir / "run-record.json").write_text(json.dumps({
        "run_id": "run-2", "status": "completed",
        "started_at": "2026-06-12T04:00:00Z", "completed_at": "2026-06-12T04:01:00Z",
        "stages": [], "totals": {"gen_ai.usage.input_tokens": 0, "gen_ai.usage.output_tokens": 0, "cost_usd": 0.0},
    }))
    missing_ledger = tmp_path / "no-such-ledger.jsonl"

    ok = rr._backfill_run_economics("run-2", artifacts_root=tmp_path / "runs", ledger_path=missing_ledger)
    assert ok is True

    updated = json.loads((run_dir / "run-record.json").read_text())
    assert updated["harness_economics"]["ledger_available"] is False


def test_backfill_economics_missing_run_record_skipped(tmp_path):
    ok = rr._backfill_run_economics("no-such-run", artifacts_root=tmp_path / "runs", ledger_path=tmp_path / "ledger.jsonl")
    assert ok is False


# ── memory-trace pickup tests (issue #647) ─────────────────────────────────

def test_assemble_picks_up_memory_trace(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    trace = {
        "schema_version": 1,
        "retrieval_mechanism": "flatfile-pathtag",
        "phase": "implement",
        "affected_files": [],
        "files_loaded": [],
        "fallback_used": False,
    }
    (tmp_path / "memory-trace.json").write_text(json.dumps(trace))

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    rr.cmd_assemble(args)

    rec = json.loads(out.read_text())
    assert "memory_trace" in rec
    assert rec["memory_trace"]["schema_version"] == 1
    assert rec["memory_trace"]["retrieval_mechanism"] == "flatfile-pathtag"


def test_issue_economics_reads_gz_generations(tmp_path):
    ledger = tmp_path / "request-ledger.jsonl"
    row = {"issue_number": 235, "intent": "implement", "stage": "implement", "status": 200,
           "gen_ai.usage.input_tokens": 1, "gen_ai.usage.output_tokens": 1}
    ledger.write_text(json.dumps(dict(row, run_id="run-1")) + "\n")
    _write_generation(tmp_path, "request-ledger.jsonl.1.gz", [dict(row, run_id="run-2")])
    result = rr._build_issue_economics(235, ledger_path=ledger, artifacts_root=tmp_path / "runs")
    assert set(result["runs"]) == {"run-1", "run-2"}


def _backfill_with_generations(tmp_path, started_at):
    """A retained run-1 record plus a ledger: one live row, three rows in a generation from an
    hour before 2026-06-12T04:00:00Z, one row in a generation from a minute after it."""
    run_dir = tmp_path / "runs" / "run-1"
    run_dir.mkdir(parents=True)
    (run_dir / "run-record.json").write_text(json.dumps({
        "run_id": "run-1", "status": "completed",
        "started_at": started_at, "completed_at": "2026-06-12T04:01:00Z",
        "stages": [], "totals": {"gen_ai.usage.input_tokens": 1, "gen_ai.usage.output_tokens": 1},
    }))
    epoch = datetime(2026, 6, 12, 4, 0, 0, tzinfo=timezone.utc).timestamp()
    ledger = tmp_path / "request-ledger.jsonl"
    ledger.write_text(json.dumps(_ledger_row("run-1")) + "\n")
    _write_generation(tmp_path, "request-ledger.jsonl.1", [_ledger_row("run-1")] * 3, mtime=epoch - 3600)
    _write_generation(tmp_path, "request-ledger.jsonl.2", [_ledger_row("run-1")], mtime=epoch + 60)
    assert rr._backfill_run_economics("run-1", artifacts_root=tmp_path / "runs", ledger_path=ledger)
    return json.loads((run_dir / "run-record.json").read_text())["harness_economics"]


def test_backfill_read_is_bounded_by_started_at(tmp_path):
    economics = _backfill_with_generations(tmp_path, "2026-06-12T04:00:00Z")
    assert economics["ledger_rows_correlated"] == 2  # live + .2; .1 ended before the run began


def test_unparseable_started_at_means_a_full_scan(tmp_path):
    economics = _backfill_with_generations(tmp_path, "not-a-timestamp")
    assert economics["ledger_rows_correlated"] == 5


def test_assemble_read_is_bounded_by_started_at(tmp_path, monkeypatch):
    # cmd_assemble passes the run's started_at (2026-06-12T04:00:00Z in _AssembleArgs) (R6).
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    ledger = tmp_path / "request-ledger.jsonl"
    monkeypatch.setattr(rr, "LEDGER_PATH", ledger)
    epoch = datetime(2026, 6, 12, 4, 0, 0, tzinfo=timezone.utc).timestamp()
    ledger.write_text(json.dumps(_ledger_row("abc123")) + "\n")
    _write_generation(tmp_path, "request-ledger.jsonl.1", [_ledger_row("abc123")] * 3, mtime=epoch - 3600)
    out = tmp_path / "run-record.json"
    rr.cmd_assemble(_AssembleArgs(tmp_path, out))
    assert json.loads(out.read_text())["harness_economics"]["ledger_rows_correlated"] == 1


def test_assemble_no_memory_trace_key_when_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    rr.cmd_assemble(args)

    rec = json.loads(out.read_text())
    assert "memory_trace" not in rec


def test_assemble_tolerates_malformed_memory_trace(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    (tmp_path / "memory-trace.json").write_text("not valid json {{{")

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    rr.cmd_assemble(args)  # must not raise

    rec = json.loads(out.read_text())
    assert "memory_trace" not in rec


def test_assemble_tolerates_unreadable_memory_trace(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    # Create a directory where the file is expected — causes read failure
    (tmp_path / "memory-trace.json").mkdir()

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    rr.cmd_assemble(args)  # must not raise

    rec = json.loads(out.read_text())
    assert "memory_trace" not in rec


# ── loops: surfacing in run record (issue #195) ────────────────────────────

def test_assemble_surfaces_loops_from_adapter(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    clone_dir = tmp_path / "clone"
    (clone_dir / ".factory").mkdir(parents=True)
    (clone_dir / ".factory" / "adapter.yaml").write_text(
        "loops:\n"
        "  - name: nightly-scan-triage\n"
        "    purpose: Triage overnight scanner false positives\n"
        "    side_effect_level: 2\n"
        "    discovery:\n"
        "      trigger: 'cron:0 6 * * *'\n"
        "      inputs: []\n"
        "    handoff:\n"
        "      outputs: []\n"
        "      manifest: handoffs/triage_handoff.py\n"
        "    verification:\n"
        "      verifier: verifiers/triage_verifier.py\n"
        "      stop_condition: stop_conditions/triage_stop.py\n"
        "    persistence:\n"
        "      artifacts: []\n"
        "    scheduling:\n"
        "      failure_behavior: escalate_to_human\n"
    )

    artifacts_dir = tmp_path / "artifacts"; artifacts_dir.mkdir()
    out = tmp_path / "run-record.json"
    args = _AssembleArgs(artifacts_dir, out)
    args.clone_dir = str(clone_dir)
    rr.cmd_assemble(args)

    rec = json.loads(out.read_text())
    assert rec["loops"] == [{
        "name": "nightly-scan-triage",
        "purpose": "Triage overnight scanner false positives",
        "side_effect_level": 2,
        "discovery": {"trigger": "cron:0 6 * * *", "inputs": []},
        "handoff": {"outputs": [], "manifest": "handoffs/triage_handoff.py"},
        "verification": {
            "verifier": "verifiers/triage_verifier.py",
            "stop_condition": "stop_conditions/triage_stop.py",
        },
        "persistence": {"artifacts": []},
        "scheduling": {"failure_behavior": "escalate_to_human"},
    }]


def test_assemble_no_adapter_file_loops_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    clone_dir = tmp_path / "clone"; clone_dir.mkdir()
    artifacts_dir = tmp_path / "artifacts"; artifacts_dir.mkdir()
    out = tmp_path / "run-record.json"
    args = _AssembleArgs(artifacts_dir, out)
    args.clone_dir = str(clone_dir)
    rr.cmd_assemble(args)

    rec = json.loads(out.read_text())
    assert rec["loops"] == []


def test_assemble_malformed_adapter_loops_empty_fail_open(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    clone_dir = tmp_path / "clone"
    (clone_dir / ".factory").mkdir(parents=True)
    (clone_dir / ".factory" / "adapter.yaml").write_text("{broken: [")

    artifacts_dir = tmp_path / "artifacts"; artifacts_dir.mkdir()
    out = tmp_path / "run-record.json"
    args = _AssembleArgs(artifacts_dir, out)
    args.clone_dir = str(clone_dir)
    rr.cmd_assemble(args)  # must not raise

    rec = json.loads(out.read_text())
    assert rec["loops"] == []


def test_assemble_default_clone_dir_when_unset(tmp_path, monkeypatch):
    """_AssembleArgs instances that don't set clone_dir explicitly still work
    (class attribute default '.') — existing tests in this file rely on this."""
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    artifacts_dir = tmp_path / "artifacts"; artifacts_dir.mkdir()
    out = tmp_path / "run-record.json"
    args = _AssembleArgs(artifacts_dir, out)
    rr.cmd_assemble(args)  # must not raise even without explicit clone_dir

    rec = json.loads(out.read_text())
    assert "loops" in rec


# ---------------------------------------------------------------------------
# health-event (factory.cost_report.missing and similar recurrence signals)
# ---------------------------------------------------------------------------

class _HealthEventArgs:
    run_id = "abc123"
    issue = 300
    event = "factory.cost_report.missing"
    detail = ["nodes_count=0", "archon_cost_capture_ok=False"]


def test_health_event_posts_to_seq(monkeypatch):
    posted = {}
    monkeypatch.setattr(rr, "_post_seq_raw", lambda payload: posted.update(payload))

    rr.cmd_health_event(_HealthEventArgs())

    assert posted["Events"][0]["MessageTemplate"] == "{Event} issue=#{IssueNumber} run={RunId}"
    props = posted["Events"][0]["Properties"]
    assert props["Event"] == "factory.cost_report.missing"
    assert props["IssueNumber"] == 300
    assert props["RunId"] == "abc123"
    assert props["nodes_count"] == "0"
    assert props["archon_cost_capture_ok"] == "False"


def test_health_event_nonfatal_on_seq_failure(monkeypatch):
    def _raise(payload):
        raise Exception("unreachable")
    monkeypatch.setattr(rr, "_post_seq_raw", _raise)

    rr.cmd_health_event(_HealthEventArgs())  # must not raise


def test_emit_health_event_posts_seq_payload(monkeypatch):
    posted = {}
    monkeypatch.setattr(rr, "_post_seq_raw", lambda payload: posted.update(payload=payload))

    rr.emit_health_event(
        "factory.cost_report.missing", issue=300, run_id="run-1",
        detail={"nodes_count": "0", "archon_cost_capture_ok": "false"},
    )

    event = posted["payload"]["Events"][0]
    assert event["Properties"]["Event"] == "factory.cost_report.missing"
    assert event["Properties"]["IssueNumber"] == 300
    assert event["Properties"]["RunId"] == "run-1"
    assert event["Properties"]["nodes_count"] == "0"


def test_emit_health_event_swallows_post_exceptions(monkeypatch):
    def _boom(payload):
        raise RuntimeError("network down")
    monkeypatch.setattr(rr, "_post_seq_raw", _boom)
    rr.emit_health_event("factory.cost_report.missing", issue=1, run_id="r", detail={})  # no raise

    rr.cmd_health_event(_HealthEventArgs())  # must not raise


def test_append_stop_record_writes_jsonl_no_seq(tmp_path, monkeypatch):
    # Module is imported as `rr` in this file (l.8: `from factory_core import
    # run_record as rr`) — every existing test uses that alias, not `run_record`.
    jsonl = tmp_path / "runs.jsonl"
    monkeypatch.setattr(rr, "JSONL_PATH", jsonl)
    posted = []
    monkeypatch.setattr(rr, "_post_seq_raw", lambda payload: posted.append(payload))
    rr.append_stop_record({"stage": "stop_condition", "verdict": "STOPPED"})
    lines = jsonl.read_text().strip().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == {"stage": "stop_condition", "verdict": "STOPPED"}
    assert posted == []


# --- #378 (split from #199/R6): origin on runs.jsonl rows -----------------------------

def test_record_defaults_origin_to_factory(tmp_path, monkeypatch):
    jsonl = tmp_path / "runs.jsonl"
    monkeypatch.setattr(rr, "JSONL_PATH", jsonl)
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)

    rr.cmd_record(_RecordArgs())  # _RecordArgs has no 'origin' attribute

    rec = json.loads(jsonl.read_text().strip())
    assert rec["origin"] == "factory"


def test_record_passes_through_explicit_origin(tmp_path, monkeypatch):
    jsonl = tmp_path / "runs.jsonl"
    monkeypatch.setattr(rr, "JSONL_PATH", jsonl)
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)

    class _OriginArgs(_RecordArgs):
        origin = "target-loop:nightly-scan-triage"

    rr.cmd_record(_OriginArgs())

    rec = json.loads(jsonl.read_text().strip())
    assert rec["origin"] == "target-loop:nightly-scan-triage"


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl import in the subprocess")
def test_cli_record_accepts_origin_flag(tmp_path):
    import subprocess
    jsonl = tmp_path / "runs.jsonl"
    # Hermetic: the subprocess resolves SCHEDULER_STATE_DIR from the env (#362), and the
    # unreachable SEQ_URL mirrors test_post_seq_is_nonfatal's pattern.
    env = {
        **os.environ, "SCHEDULER_STATE_DIR": str(tmp_path),
        "SEQ_URL": "http://unreachable-host-99999:5341",
    }
    result = subprocess.run(
        [sys.executable, "-m", "factory_core.run_record", "record",
         "--run-id", "r1", "--issue", "1", "--intent", "intake", "--stage", "manifest_intake",
         "--verdict", "ACCEPTED", "--origin", "target-loop:x"],
        cwd=str(Path(__file__).parent.parent / "scripts"),
        capture_output=True, text=True, env=env,
    )
    assert result.returncode == 0, result.stderr
    rec = json.loads(jsonl.read_text().strip())
    assert rec["origin"] == "target-loop:x"


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl import in the subprocess")
@pytest.mark.skipif(_is_root(), reason="chmod 0o444 has no effect as root")
def test_cli_record_exits_nonzero_on_unwritable_ledger(tmp_path):
    import subprocess
    jsonl = tmp_path / "runs.jsonl"
    jsonl.write_text("")
    jsonl.chmod(0o444)
    env = {
        **os.environ, "SCHEDULER_STATE_DIR": str(tmp_path),
        "SEQ_URL": "http://unreachable-host-99999:5341",
    }
    result = subprocess.run(
        [sys.executable, "-m", "factory_core.run_record", "record",
         "--run-id", "r1", "--issue", "1", "--intent", "intake", "--stage", "manifest_intake",
         "--verdict", "ACCEPTED"],
        cwd=str(Path(__file__).parent.parent / "scripts"),
        capture_output=True, text=True, env=env,
    )
    assert result.returncode == 4, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "runs.jsonl" in result.stderr


# ── push_result: refine-push/plan-push-and-advance outcome (issue #473) ────

def test_assemble_picks_up_push_result(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    push = {
        "node": "refine-push",
        "branch": "refine/issue-473-x",
        "pushed": False,
        "local_sha": "a" * 40,
        "remote_sha": "",
        "error": "remote: rejected",
    }
    (tmp_path / "push-result.json").write_text(json.dumps(push))

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    rr.cmd_assemble(args)

    rec = json.loads(out.read_text())
    assert rec["push_result"] == push


def test_assemble_no_push_result_key_when_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    rr.cmd_assemble(args)

    rec = json.loads(out.read_text())
    assert "push_result" not in rec


def test_assemble_tolerates_malformed_push_result(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")

    (tmp_path / "push-result.json").write_text("not valid json {{{")

    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    rr.cmd_assemble(args)  # must not raise

    rec = json.loads(out.read_text())
    assert "push_result" not in rec


# ── artifact_check: artifact-less refine/plan scoring (issue #447) ─────────

_NO_GATE_STAGES = [{"stage": "conflict_resolution", "verdict": "none"}]
_CHECK_PRESENT = {"artifact_present": True}
_CHECK_CLEAN_ABORT = {"artifact_present": False, "needs_discussion": True, "label_lookup": "ok"}
_CHECK_SILENT_DEATH = {"artifact_present": False, "needs_discussion": False, "label_lookup": "ok"}
_CHECK_LOOKUP_ERROR = {"artifact_present": False, "needs_discussion": False, "label_lookup": "error"}


def test_policy_version_is_1_2():
    assert rr.POLICY_VERSION == "1.2"


def test_outcome_artifact_present_stays_produced_ungated():
    out = rr._compute_outcome("completed", _NO_GATE_STAGES, artifact_check=_CHECK_PRESENT)
    assert out["state"] == "produced_ungated"
    assert out["score"] == 1.0
    assert out["evidence"]["ungated"] is True
    assert out["evidence"]["artifact_check"] == _CHECK_PRESENT


def test_outcome_no_artifact_with_needs_discussion_is_clean_abort():
    out = rr._compute_outcome("completed", [], artifact_check=_CHECK_CLEAN_ABORT)
    assert out["state"] == "clean_abort"
    assert out["score"] == 0.0
    assert out["evidence"]["ungated"] is False
    assert out["evidence"]["penalties"] == []
    assert out["evidence"]["artifact_check"] == _CHECK_CLEAN_ABORT


def test_outcome_no_artifact_without_label_is_failed():
    out = rr._compute_outcome("completed", [], artifact_check=_CHECK_SILENT_DEATH)
    assert out["state"] == "failed"
    assert out["score"] == 0.0
    assert out["evidence"]["ungated"] is False
    assert out["evidence"]["artifact_check"] == _CHECK_SILENT_DEATH


def test_outcome_no_artifact_lookup_error_fails_closed():
    out = rr._compute_outcome("completed", [], artifact_check=_CHECK_LOOKUP_ERROR)
    assert out["state"] == "failed"
    assert out["score"] == 0.0
    assert out["evidence"]["artifact_check"]["label_lookup"] == "error"


def test_outcome_without_artifact_check_is_byte_identical_legacy():
    # R1 regression pin: omitting the kwarg (every non-refine/plan run) yields exactly
    # the pre-#447 dict — no new evidence key, same state/score.
    legacy = {
        "state": "produced_ungated",
        "score": 1.0,
        "evidence": {"status": "completed", "gate_stages": [], "penalties": [], "ungated": True},
    }
    assert rr._compute_outcome("completed", _NO_GATE_STAGES) == legacy
    assert rr._compute_outcome("completed", _NO_GATE_STAGES, artifact_check=None) == legacy


def test_outcome_artifact_check_never_overrides_status_or_gate_precedence():
    assert rr._compute_outcome("failed", [], artifact_check=_CHECK_CLEAN_ABORT)["state"] == "failed"
    blocking = [{"stage": "validation", "verdict": "FAIL"}]
    assert rr._compute_outcome("completed", blocking, artifact_check=_CHECK_CLEAN_ABORT)["state"] == "blocked"
    passing = [{"stage": "validation", "verdict": "PASS"}]
    assert rr._compute_outcome("completed", passing, artifact_check=_CHECK_SILENT_DEATH)["state"] == "delivered_clean"


def _economics(tmp_path, artifact_check=None, **overrides):
    kwargs = dict(
        run_id="run-447", status="completed", stages=[],
        totals={"gen_ai.usage.input_tokens": 300, "gen_ai.usage.output_tokens": 200, "cost_usd": 0.1},
        started_at="2026-11-22T00:00:00Z", completed_at="2026-11-22T00:01:00Z",
        ledger_path=tmp_path / "no-ledger.jsonl",
    )
    kwargs.update(overrides)
    if artifact_check is None:
        return rr._compute_harness_economics(**kwargs)
    return rr._compute_harness_economics(artifact_check=artifact_check, **kwargs)


def test_harness_economics_clean_abort_keeps_retry_only_failure_spend(tmp_path):
    he = _economics(tmp_path, artifact_check=_CHECK_CLEAN_ABORT)
    assert he["policy_version"] == "1.2"
    assert he["outcome"]["state"] == "clean_abort"
    assert he["factory_cpm"] == 0.0
    assert he["failure_spend"] == {"tokens": 0, "basis": "retry_only", "by_class": {}}


def test_harness_economics_artifactless_failed_is_whole_run_spend(tmp_path):
    he = _economics(tmp_path, artifact_check=_CHECK_SILENT_DEATH)
    assert he["outcome"]["state"] == "failed"
    assert he["factory_cpm"] == 0.0
    assert he["failure_spend"] == {"tokens": 500, "basis": "whole_run", "by_class": {}}


def test_harness_economics_artifact_present_scores_like_legacy(tmp_path):
    he = _economics(tmp_path, artifact_check=_CHECK_PRESENT)
    assert he["outcome"]["state"] == "produced_ungated"
    assert he["factory_cpm"] == pytest.approx(2000.0)  # 1.0 * 1e6 / 500 tokens
    assert he["failure_spend"] == {"tokens": 0, "basis": "retry_only", "by_class": {}}


def test_harness_economics_without_artifact_check_unchanged(tmp_path):
    he = _economics(tmp_path)
    assert he["outcome"]["state"] == "produced_ungated"
    assert "artifact_check" not in he["outcome"]["evidence"]
    assert he["factory_cpm"] == pytest.approx(2000.0)
    assert he["failure_spend"] == {"tokens": 0, "basis": "retry_only", "by_class": {}}


def test_failure_spend_by_class_counts_ledger_failure_rows(tmp_path):
    rows = [
        {"run_id": "run-447", "status": 504, "failure_class": "timeout_idle",
         "gen_ai.usage.input_tokens": 30, "gen_ai.usage.output_tokens": 5},
        {"run_id": "run-447", "status": 504, "failure_class": "timeout_idle",
         "gen_ai.usage.input_tokens": 10},
        {"run_id": "run-447", "status": 200, "failure_class": None,
         "gen_ai.usage.input_tokens": 999, "gen_ai.usage.output_tokens": 999},
        {"run_id": "run-447", "status": 403, "failure_class": "destination_policy_denial"},
    ]
    he = _economics(tmp_path, ledger=(rows, True))
    # Per-class tokens are summed from the rows' own usage, like retry_spend; a row
    # without usage fields counts as 0.
    assert he["failure_spend"]["by_class"] == {
        "timeout_idle": {"tokens": 45, "basis": "ledger_rows", "request_count": 2},
        "destination_policy_denial": {"tokens": 0, "basis": "ledger_rows", "request_count": 1},
    }
    # No ledger: an empty dict, never a missing key.
    assert _economics(tmp_path)["failure_spend"]["by_class"] == {}


class _FakeCompleted:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = ""


def _fake_tracker_run(monkeypatch, *, stdout="", returncode=0, exc=None):
    calls = []

    def _run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if exc is not None:
            raise exc
        return _FakeCompleted(returncode=returncode, stdout=stdout)

    monkeypatch.setattr(rr.subprocess, "run", _run)
    return calls


def test_providers_cli_path_resolves_to_real_file():
    assert rr._PROVIDERS_CLI.is_file()
    assert rr._PROVIDERS_CLI.parts[-2:] == ("providers", "cli.py")


def test_check_needs_discussion_label_present(monkeypatch):
    labels = {"labels": [{"name": "plan-pending-review"}, {"name": "needs-discussion"}]}
    calls = _fake_tracker_run(monkeypatch, stdout=json.dumps(labels))
    assert rr._check_needs_discussion(447) == (True, True)
    cmd, kwargs = calls[0]
    assert cmd == [sys.executable, str(rr._PROVIDERS_CLI), "tracker", "get",
                   "--id", "447", "--fields", "labels"]
    assert kwargs["timeout"] == rr.LABEL_LOOKUP_TIMEOUT_SECONDS
    assert kwargs["capture_output"] is True


def test_check_needs_discussion_label_absent(monkeypatch):
    _fake_tracker_run(monkeypatch, stdout=json.dumps({"labels": [{"name": "ready-for-agent"}]}))
    assert rr._check_needs_discussion(447) == (False, True)


def test_check_needs_discussion_no_labels_is_a_successful_lookup(monkeypatch):
    _fake_tracker_run(monkeypatch, stdout=json.dumps({"labels": []}))
    assert rr._check_needs_discussion(447) == (False, True)


def test_check_needs_discussion_accepts_plain_string_labels(monkeypatch):
    # JiraTracker.get_item returns labels as bare strings, GitHub as {"name": ...}.
    _fake_tracker_run(monkeypatch, stdout=json.dumps({"labels": ["needs-discussion"]}))
    assert rr._check_needs_discussion(447) == (True, True)


@pytest.mark.parametrize("stdout,returncode", [
    ("{}", 0),                       # GitHubTracker.get_item's own gh-failure fallback
    ("not json {{{", 0),
    (json.dumps({"labels": None}), 0),
    (json.dumps({"labels": [{"name": "needs-discussion"}]}), 1),
])
def test_check_needs_discussion_fails_closed_on_bad_response(monkeypatch, stdout, returncode):
    _fake_tracker_run(monkeypatch, stdout=stdout, returncode=returncode)
    assert rr._check_needs_discussion(447) == (False, False)


def test_check_needs_discussion_fails_closed_on_timeout(monkeypatch):
    import subprocess
    _fake_tracker_run(monkeypatch, exc=subprocess.TimeoutExpired(cmd="tracker", timeout=30))
    assert rr._check_needs_discussion(447) == (False, False)


def test_check_needs_discussion_fails_closed_on_oserror(monkeypatch):
    _fake_tracker_run(monkeypatch, exc=OSError("no python"))
    assert rr._check_needs_discussion(447) == (False, False)


@pytest.mark.parametrize("payload,expected", [
    ({"run_id": "b5f8d7c0f8bee469b23f19643b208214", "nodes": []}, "b5f8d7c0f8bee469b23f19643b208214"),
    ({"runId": "wf-run", "nodes": []}, "wf-run"),
    ({"run_id": "../../etc", "nodes": []}, None),   # _SAFE_RUN_ID_RE path-traversal guard
    ({"run_id": 42, "nodes": []}, None),
    ({"nodes": []}, None),
])
def test_archon_workflow_run_id_from_cost_json(tmp_path, payload, expected):
    cost = tmp_path / "cost.json"
    cost.write_text(json.dumps(payload))
    assert rr._archon_workflow_run_id(cost) == expected


def test_archon_workflow_run_id_missing_or_unparseable(tmp_path):
    assert rr._archon_workflow_run_id(None) is None
    assert rr._archon_workflow_run_id(tmp_path / "absent.json") is None
    garbage = tmp_path / "garbage.json"
    garbage.write_text("No cost data available for run x (archon-dark-factory).")
    assert rr._archon_workflow_run_id(garbage) is None


def _artifact_assemble_args(tmp_path, monkeypatch, *, intent, status="completed"):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")
    args = _AssembleArgs(tmp_path, tmp_path / "run-record.json")
    args.intent = intent
    args.status = status
    return args


def _split_artifact_dirs(tmp_path, monkeypatch, *, intent):
    """Production layout: entrypoint's runs/<RUN_ID> (--artifacts-dir) and archon's
    runs/<workflow run id> (every DAG node's $ARTIFACTS_DIR) are sibling directories."""
    entry_dir = tmp_path / "runs" / "entry-run"
    workflow_dir = tmp_path / "runs" / "wf-run"
    entry_dir.mkdir(parents=True)
    workflow_dir.mkdir(parents=True)
    cost = tmp_path / "cost.json"
    cost.write_text(json.dumps({"run_id": "wf-run", "nodes": []}))
    args = _artifact_assemble_args(entry_dir, monkeypatch, intent=intent)
    args.archon_cost_json = str(cost)
    return args, entry_dir, workflow_dir


def _stub_lookup(monkeypatch, result):
    calls = []

    def _fake(issue):
        calls.append(issue)
        return result

    monkeypatch.setattr(rr, "_check_needs_discussion", _fake)
    return calls


def _forbid_lookup(monkeypatch):
    def _boom(issue):
        raise AssertionError("_check_needs_discussion must not be called here")

    monkeypatch.setattr(rr, "_check_needs_discussion", _boom)


def test_assemble_refine_finds_push_result_in_workflow_run_dir(tmp_path, monkeypatch):
    _forbid_lookup(monkeypatch)
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="refine")
    (workflow_dir / "push-result.json").write_text(json.dumps({"node": "refine-push", "pushed": True}))
    rr.cmd_assemble(args)

    rec = json.loads((entry_dir / "run-record.json").read_text())
    assert rec["artifact_check"] == {"artifact_present": True}
    # #573 R2b: the push_result fold reads the same resolved path as artifact_check.
    assert rec["push_result"] == {"node": "refine-push", "pushed": True}
    assert rec["harness_economics"]["outcome"]["state"] == "produced_ungated"
    assert rec["harness_economics"]["outcome"]["score"] == 1.0


def test_assemble_plan_split_dirs_no_push_result_is_failed(tmp_path, monkeypatch):
    calls = _stub_lookup(monkeypatch, (False, True))
    args, entry_dir, _ = _split_artifact_dirs(tmp_path, monkeypatch, intent="plan")
    rr.cmd_assemble(args)

    assert calls == [333]
    rec = json.loads((entry_dir / "run-record.json").read_text())
    assert rec["artifact_check"] == {
        "artifact_present": False, "needs_discussion": False,
        "label_lookup": "ok", "workflow_run_id": "wf-run",
    }
    assert rec["harness_economics"]["outcome"]["state"] == "failed"
    assert "push_result" not in rec


# _AssembleArgs.started_at, as an epoch — the freshness check compares a sibling
# artifact's mtime against it (_artifact_is_fresh; review fixup of #447, generalized by #573).
_ASSEMBLE_STARTED_EPOCH = 1781236800  # 2026-06-12T04:00:00Z


def _write_workflow_artifact(directory, filename, content, *, mtime=None):
    path = directory / filename
    path.write_text(content)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


@pytest.mark.parametrize("offset,expected", [(-1, False), (0, True), (1, True)])
def test_artifact_is_fresh_compares_mtime_to_started_at(tmp_path, offset, expected):
    path = _write_workflow_artifact(
        tmp_path, "review.md", "STATUS: PASS\n", mtime=_ASSEMBLE_STARTED_EPOCH + offset
    )
    assert rr._artifact_is_fresh(path, "2026-06-12T04:00:00Z") is expected


def test_artifact_is_fresh_fails_closed(tmp_path):
    path = _write_workflow_artifact(tmp_path, "review.md", "STATUS: PASS\n")
    assert rr._artifact_is_fresh(path, "not-a-timestamp") is False
    assert rr._artifact_is_fresh(path, "") is False
    assert rr._artifact_is_fresh(tmp_path / "absent.md", "2026-06-12T04:00:00Z") is False
    # #573 R3: renamed, not aliased — the helper is no longer push-result-specific.
    assert not hasattr(rr, "_push_result_is_fresh")


def test_assemble_refine_stale_workflow_push_result_is_failed(tmp_path, monkeypatch):
    # `archon workflow cost --last` handed back an EARLIER workflow run's id: its
    # push-result.json predates this run's --started-at, so it is not this run's artifact.
    calls = _stub_lookup(monkeypatch, (False, True))
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="refine")
    assert args.started_at == "2026-06-12T04:00:00Z"
    _write_workflow_artifact(
        workflow_dir, "push-result.json", json.dumps({"node": "refine-push", "pushed": True}),
        mtime=_ASSEMBLE_STARTED_EPOCH - 1,
    )
    rr.cmd_assemble(args)

    assert calls == [333]
    rec = json.loads((entry_dir / "run-record.json").read_text())
    assert rec["artifact_check"] == {
        "artifact_present": False, "needs_discussion": False,
        "label_lookup": "ok", "workflow_run_id": "wf-run",
    }
    outcome = rec["harness_economics"]["outcome"]
    assert outcome["state"] == "failed"
    assert outcome["score"] == 0.0


@pytest.mark.parametrize("offset", [0, 1])  # mtime == started_at counts as fresh (>=)
def test_assemble_refine_fresh_workflow_push_result_is_produced_ungated(
    tmp_path, monkeypatch, offset
):
    _forbid_lookup(monkeypatch)
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="refine")
    assert args.started_at == "2026-06-12T04:00:00Z"
    _write_workflow_artifact(
        workflow_dir, "push-result.json", json.dumps({"node": "refine-push", "pushed": True}),
        mtime=_ASSEMBLE_STARTED_EPOCH + offset,
    )
    rr.cmd_assemble(args)

    rec = json.loads((entry_dir / "run-record.json").read_text())
    assert rec["artifact_check"] == {"artifact_present": True}
    outcome = rec["harness_economics"]["outcome"]
    assert outcome["state"] == "produced_ungated"
    assert outcome["score"] == 1.0


@pytest.mark.parametrize("started_at", ["", "not-a-timestamp", "2026-06-12 04:00:00"])
def test_assemble_refine_unparseable_started_at_ignores_workflow_push_result(
    tmp_path, monkeypatch, started_at
):
    # Direction pinned: an unparseable --started-at fails STRICT. The sibling
    # push-result.json cannot be proven to belong to this run, so it is not counted and
    # the run scores failed (never a spurious produced_ungated/1.0) — even though the
    # file was written just now. A delivered run can score failed this way.
    calls = _stub_lookup(monkeypatch, (False, True))
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="refine")
    (workflow_dir / "push-result.json").write_text(json.dumps({"node": "refine-push", "pushed": True}))
    args.started_at = started_at
    rr.cmd_assemble(args)

    assert calls == [333]
    rec = json.loads((entry_dir / "run-record.json").read_text())
    assert rec["artifact_check"]["artifact_present"] is False
    assert rec["artifact_check"]["workflow_run_id"] == "wf-run"
    assert rec["harness_economics"]["outcome"]["state"] == "failed"


def test_assemble_refine_with_push_result_is_produced_ungated(tmp_path, monkeypatch):
    # Same-directory fallback (no cost JSON -> workflow run id unresolved).
    # pushed: false is still "artifact found" (R3) — no third branch.
    _forbid_lookup(monkeypatch)
    (tmp_path / "push-result.json").write_text(json.dumps({"node": "refine-push", "pushed": False}))
    args = _artifact_assemble_args(tmp_path, monkeypatch, intent="refine")
    rr.cmd_assemble(args)

    rec = json.loads((tmp_path / "run-record.json").read_text())
    assert rec["artifact_check"] == {"artifact_present": True}
    assert rec["push_result"] == {"node": "refine-push", "pushed": False}
    outcome = rec["harness_economics"]["outcome"]
    assert outcome["state"] == "produced_ungated"
    assert outcome["score"] == 1.0
    assert outcome["evidence"]["artifact_check"] == {"artifact_present": True}


def test_assemble_malformed_push_result_still_counts_as_artifact(tmp_path, monkeypatch):
    _forbid_lookup(monkeypatch)
    (tmp_path / "push-result.json").write_text("not valid json {{{")
    args = _artifact_assemble_args(tmp_path, monkeypatch, intent="plan")
    rr.cmd_assemble(args)

    rec = json.loads((tmp_path / "run-record.json").read_text())
    assert rec["artifact_check"] == {"artifact_present": True}
    assert rec["harness_economics"]["outcome"]["state"] == "produced_ungated"
    assert "push_result" not in rec


def test_assemble_plan_no_artifact_with_label_is_clean_abort(tmp_path, monkeypatch):
    calls = _stub_lookup(monkeypatch, (True, True))
    args = _artifact_assemble_args(tmp_path, monkeypatch, intent="plan")
    rr.cmd_assemble(args)

    assert calls == [333]
    rec = json.loads((tmp_path / "run-record.json").read_text())
    expected = {"artifact_present": False, "needs_discussion": True,
                "label_lookup": "ok", "workflow_run_id": None}
    assert rec["artifact_check"] == expected
    he = rec["harness_economics"]
    assert he["outcome"]["state"] == "clean_abort"
    assert he["outcome"]["score"] == 0.0
    assert he["outcome"]["evidence"]["artifact_check"] == expected
    assert he["failure_spend"]["basis"] == "retry_only"


def test_assemble_refine_no_artifact_no_label_is_failed(tmp_path, monkeypatch):
    calls = _stub_lookup(monkeypatch, (False, True))
    args = _artifact_assemble_args(tmp_path, monkeypatch, intent="refine")
    rr.cmd_assemble(args)

    assert calls == [333]
    rec = json.loads((tmp_path / "run-record.json").read_text())
    assert rec["artifact_check"] == {"artifact_present": False, "needs_discussion": False,
                                     "label_lookup": "ok", "workflow_run_id": None}
    he = rec["harness_economics"]
    assert he["outcome"]["state"] == "failed"
    assert he["outcome"]["score"] == 0.0
    assert he["failure_spend"]["basis"] == "whole_run"


def test_assemble_refine_no_artifact_lookup_error_is_failed(tmp_path, monkeypatch):
    _stub_lookup(monkeypatch, (False, False))
    args = _artifact_assemble_args(tmp_path, monkeypatch, intent="refine")
    rr.cmd_assemble(args)

    rec = json.loads((tmp_path / "run-record.json").read_text())
    assert rec["artifact_check"] == {"artifact_present": False, "needs_discussion": False,
                                     "label_lookup": "error", "workflow_run_id": None}
    assert rec["harness_economics"]["outcome"]["state"] == "failed"
    assert rec["harness_economics"]["outcome"]["evidence"]["artifact_check"]["label_lookup"] == "error"


def test_assemble_refine_lookup_timeout_end_to_end_fails_closed(tmp_path, monkeypatch):
    # Real _check_needs_discussion, raising subprocess: proves the helper's catch end to end.
    import subprocess
    _fake_tracker_run(monkeypatch, exc=subprocess.TimeoutExpired(cmd="tracker", timeout=30))
    args = _artifact_assemble_args(tmp_path, monkeypatch, intent="refine")
    rr.cmd_assemble(args)  # must not raise

    rec = json.loads((tmp_path / "run-record.json").read_text())
    assert rec["artifact_check"]["label_lookup"] == "error"
    assert rec["artifact_check"]["needs_discussion"] is False
    assert rec["harness_economics"]["outcome"]["state"] == "failed"


def test_assemble_refine_failure_trap_never_looks_up(tmp_path, monkeypatch):
    # entrypoint.sh's on_failure path: --status failed, no push-result.json.
    _forbid_lookup(monkeypatch)
    args = _artifact_assemble_args(tmp_path, monkeypatch, intent="refine", status="failed")
    rr.cmd_assemble(args)

    rec = json.loads((tmp_path / "run-record.json").read_text())
    assert "artifact_check" not in rec
    assert rec["harness_economics"]["outcome"]["state"] == "failed"
    assert "artifact_check" not in rec["harness_economics"]["outcome"]["evidence"]


@pytest.mark.parametrize("intent", ["close", "new", "deconflict", "fix-main"])
def test_assemble_non_refine_plan_intents_unchanged(tmp_path, monkeypatch, intent):
    # R1 regression pin at the cmd_assemble level: no lookup, no artifact_check key,
    # today's unconditional produced_ungated/1.0 for zero gate stages.
    _forbid_lookup(monkeypatch)
    args = _artifact_assemble_args(tmp_path, monkeypatch, intent=intent)
    rr.cmd_assemble(args)

    rec = json.loads((tmp_path / "run-record.json").read_text())
    assert "artifact_check" not in rec
    outcome = rec["harness_economics"]["outcome"]
    assert outcome == {
        "state": "produced_ungated",
        "score": 1.0,
        "evidence": {"status": "completed", "gate_stages": [], "penalties": [], "ungated": True},
    }


def test_assemble_non_refine_plan_ignores_workflow_run_dir(tmp_path, monkeypatch):
    # The workflow-dir resolution is refine/plan-only: a close run's record is untouched
    # even when a push-result.json sits in the workflow run's directory.
    _forbid_lookup(monkeypatch)
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="close")
    (workflow_dir / "push-result.json").write_text(json.dumps({"pushed": True}))
    rr.cmd_assemble(args)

    rec = json.loads((entry_dir / "run-record.json").read_text())
    assert "artifact_check" not in rec
    assert "push_result" not in rec
    assert rec["harness_economics"]["outcome"]["state"] == "produced_ungated"


# ── gate-stage artifacts in archon's workflow-run directory (issue #573) ───

_FRESH_EPOCH = _ASSEMBLE_STARTED_EPOCH + 1
_STALE_EPOCH = _ASSEMBLE_STARTED_EPOCH - 1
_CLEAN_GATES = {
    "validation.md": "STATUS: PASS\n",
    "conformance.md": "STATUS: PASS\nCYCLES: 0\n",
    "review.md": "STATUS: PASS\nBLOCKERS: 0\nADVISORY: 0\n",
}
_BLOCKED_REVIEW = "STATUS: BLOCKED\nBLOCKERS: 1\nADVISORY: 0\n"


def _write_gates(directory, files, *, mtime=_FRESH_EPOCH):
    for filename, content in files.items():
        _write_workflow_artifact(directory, filename, content, mtime=mtime)


def _assembled(args, entry_dir):
    rr.cmd_assemble(args)
    return json.loads((entry_dir / "run-record.json").read_text())


@pytest.mark.parametrize("intent", ["fix", "continue"])
def test_assemble_reads_gate_stages_from_workflow_run_dir(tmp_path, monkeypatch, intent):
    # Direct #573 regression: in production the three gate files exist ONLY in archon's
    # workflow-run directory. Before the fix, stages stayed [] and every completed
    # implement run scored produced_ungated/1.0.
    _forbid_lookup(monkeypatch)
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent=intent)
    _write_gates(workflow_dir, _CLEAN_GATES)
    rec = _assembled(args, entry_dir)

    assert [s["stage"] for s in rec["stages"]] == ["validation", "conformance", "review"]
    assert rec["artifacts"]["review"] == _CLEAN_GATES["review.md"]
    outcome = rec["harness_economics"]["outcome"]
    assert outcome["state"] == "delivered_clean"
    assert outcome["score"] == 1.0
    assert outcome["evidence"]["ungated"] is False
    assert "artifact_check" not in rec


def test_assemble_workflow_run_dir_gate_findings_are_penalized(tmp_path, monkeypatch):
    _forbid_lookup(monkeypatch)
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="fix")
    _write_gates(workflow_dir, {
        "validation.md": "STATUS: PASS\n",
        "conformance.md": "STATUS: PASS\nCYCLES: 2\n",
        "review.md": "STATUS: PASS\nBLOCKERS: 0\nADVISORY: 1\n",
    })
    outcome = _assembled(args, entry_dir)["harness_economics"]["outcome"]
    assert outcome["state"] == "delivered_with_findings"
    assert outcome["score"] == 0.75


@pytest.mark.parametrize("filename,content", [
    ("review.md", _BLOCKED_REVIEW),
    ("conformance.md", "STATUS: BLOCKED\n"),
    ("validation.md", "STATUS: FAIL\n"),
], ids=["review", "conformance", "validation"])
def test_assemble_blocking_verdict_in_workflow_run_dir_is_blocked(
    tmp_path, monkeypatch, filename, content
):
    _forbid_lookup(monkeypatch)
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="fix")
    _write_gates(workflow_dir, {**_CLEAN_GATES, filename: content})
    outcome = _assembled(args, entry_dir)["harness_economics"]["outcome"]
    assert outcome["state"] == "blocked"
    assert outcome["score"] == 0.0


def test_assemble_review_blocker_count_without_blocked_verdict_is_not_blocked(
    tmp_path, monkeypatch
):
    # The verdict blocks, not the count (_BLOCKING_VERDICTS).
    _forbid_lookup(monkeypatch)
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="fix")
    _write_gates(workflow_dir, {**_CLEAN_GATES, "review.md": "STATUS: PASS\nBLOCKERS: 1\n"})
    outcome = _assembled(args, entry_dir)["harness_economics"]["outcome"]
    assert outcome["state"] == "delivered_clean"
    assert outcome["score"] == 1.0


def test_assemble_stale_workflow_run_dir_gate_stages_are_ignored(tmp_path, monkeypatch):
    # `archon workflow cost --last` handed back an EARLIER workflow run's id: its
    # BLOCKED review.md predates this run's --started-at and must not score it blocked.
    _forbid_lookup(monkeypatch)
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="fix")
    _write_gates(workflow_dir, {**_CLEAN_GATES, "review.md": _BLOCKED_REVIEW}, mtime=_STALE_EPOCH)
    rec = _assembled(args, entry_dir)

    assert rec["stages"] == []
    assert rec["artifacts"] == {}
    outcome = rec["harness_economics"]["outcome"]
    assert outcome["state"] == "produced_ungated"
    assert outcome["score"] == 1.0


@pytest.mark.parametrize("started_at", ["", "not-a-timestamp", "2026-06-12 04:00:00"])
def test_assemble_unparseable_started_at_ignores_workflow_run_dir_gate_stages(
    tmp_path, monkeypatch, started_at
):
    _forbid_lookup(monkeypatch)
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="fix")
    _write_gates(workflow_dir, {**_CLEAN_GATES, "review.md": _BLOCKED_REVIEW})
    args.started_at = started_at
    rec = _assembled(args, entry_dir)

    assert rec["stages"] == []
    assert rec["harness_economics"]["outcome"]["state"] == "produced_ungated"


def test_assemble_fresh_workflow_run_dir_copy_wins_over_own_dir(tmp_path, monkeypatch):
    _forbid_lookup(monkeypatch)
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="fix")
    (entry_dir / "review.md").write_text(_BLOCKED_REVIEW)
    _write_gates(workflow_dir, {"review.md": "STATUS: PASS\nBLOCKERS: 0\nADVISORY: 0\n"})
    rec = _assembled(args, entry_dir)

    assert rec["stages"] == [{"stage": "review", "verdict": "PASS", "blockers": 0, "advisory": 0}]
    assert rec["artifacts"]["review"] == "STATUS: PASS\nBLOCKERS: 0\nADVISORY: 0\n"
    assert rec["harness_economics"]["outcome"]["state"] == "delivered_clean"


def test_assemble_own_dir_gate_stage_used_when_workflow_run_dir_lacks_it(tmp_path, monkeypatch):
    _forbid_lookup(monkeypatch)
    args, entry_dir, _ = _split_artifact_dirs(tmp_path, monkeypatch, intent="fix")
    (entry_dir / "validation.md").write_text("STATUS: FAIL\n")
    rec = _assembled(args, entry_dir)

    assert rec["stages"] == [{"stage": "validation", "verdict": "FAIL"}]
    assert rec["harness_economics"]["outcome"]["state"] == "blocked"


def test_assemble_failure_trap_reads_workflow_run_dir_gate_stages(tmp_path, monkeypatch):
    # entrypoint.sh's on_failure call site (--status failed): stages are now populated,
    # the state stays failed/0.0.
    _forbid_lookup(monkeypatch)
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="fix")
    args.status = "failed"
    _write_gates(workflow_dir, {**_CLEAN_GATES, "review.md": _BLOCKED_REVIEW})
    rec = _assembled(args, entry_dir)

    assert [s["stage"] for s in rec["stages"]] == ["validation", "conformance", "review"]
    outcome = rec["harness_economics"]["outcome"]
    assert outcome["state"] == "failed"
    assert outcome["score"] == 0.0


# Shape of commands/dark-factory-validate.md's free-form report: no STATUS: line.
_FREEFORM_VALIDATION = (
    "# Validation Results\n\n"
    "- Unit tests: PASS\n"
    "- Endpoint tests: FAIL (2 failures)\n\n"
    "Final status: FAIL\n"
)


def test_assemble_freeform_validation_md_pins_substring_heuristic(tmp_path, monkeypatch):
    # Known parser gap (#573 spec, Assumptions): with no STATUS: line, the substring
    # heuristic in _parse_artifact_stage sees "PASS" first and reads this FAIL report as
    # PASS. Pinned as-is so the follow-up that fixes the heuristic changes it deliberately.
    _forbid_lookup(monkeypatch)
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="fix")
    _write_gates(workflow_dir, {"validation.md": _FREEFORM_VALIDATION})
    rec = _assembled(args, entry_dir)

    assert rec["stages"] == [{"stage": "validation", "verdict": "PASS"}]
    assert rec["harness_economics"]["outcome"]["state"] == "delivered_clean"


def test_assemble_conflict_resolution_in_workflow_run_dir_not_read(tmp_path, monkeypatch):
    # Known gap, left for a follow-up ticket: conflict_resolution.md keeps its own-dir
    # lookup. Pinned so widening it is a deliberate change.
    _forbid_lookup(monkeypatch)
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="continue")
    _write_gates(workflow_dir, {"conflict_resolution.md": "CONFLICT_VERDICT=RESOLVED\n"})
    rec = _assembled(args, entry_dir)

    assert "conflict_resolution" not in rec["artifacts"]
    assert rec["stages"] == []


def test_assemble_conflict_resolution_in_own_dir_still_read(tmp_path, monkeypatch):
    _forbid_lookup(monkeypatch)
    args, entry_dir, _ = _split_artifact_dirs(tmp_path, monkeypatch, intent="continue")
    (entry_dir / "conflict_resolution.md").write_text("CONFLICT_VERDICT=RESOLVED\n")
    rec = _assembled(args, entry_dir)

    assert rec["artifacts"]["conflict_resolution"] == "CONFLICT_VERDICT=RESOLVED\n"
    assert rec["stages"] == [{"stage": "conflict_resolution", "verdict": "RESOLVED"}]


_NO_GATE_WARNING = "WARNING: run-record: no gate-stage artifacts found"


def test_assemble_gate_artifact_lookup_records_workflow_run_dir_hits(
    tmp_path, monkeypatch, capsys
):
    _forbid_lookup(monkeypatch)
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="fix")
    _write_gates(workflow_dir, _CLEAN_GATES)
    rec = _assembled(args, entry_dir)

    assert rec["gate_artifact_lookup"] == {
        "workflow_run_id": "wf-run",
        "workflow_dir_exists": True,
        "found": ["validation", "conformance", "review"],
        "stale": [],
        "own_dir": [],
        "unreadable": [],
    }
    # Scoring-neutral: never part of the outcome evidence.
    assert "gate_artifact_lookup" not in rec["harness_economics"]["outcome"]["evidence"]
    assert _NO_GATE_WARNING not in capsys.readouterr().err


def test_assemble_gate_artifact_lookup_sibling_wins_is_not_own_dir(tmp_path, monkeypatch):
    _forbid_lookup(monkeypatch)
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="fix")
    (entry_dir / "review.md").write_text(_BLOCKED_REVIEW)
    (entry_dir / "validation.md").write_text("STATUS: PASS\n")
    _write_gates(workflow_dir, {"review.md": "STATUS: PASS\n"})
    lookup = _assembled(args, entry_dir)["gate_artifact_lookup"]

    assert lookup["found"] == ["review"]
    assert lookup["own_dir"] == ["validation"]


def test_assemble_stale_gate_stages_are_listed_and_warned(tmp_path, monkeypatch, capsys):
    _forbid_lookup(monkeypatch)
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="fix")
    _write_gates(workflow_dir, _CLEAN_GATES, mtime=_STALE_EPOCH)
    rec = _assembled(args, entry_dir)

    assert rec["gate_artifact_lookup"] == {
        "workflow_run_id": "wf-run",
        "workflow_dir_exists": True,
        "found": [],
        "stale": ["validation", "conformance", "review"],
        "own_dir": [],
        "unreadable": [],
    }
    err = capsys.readouterr().err
    assert f"{_NO_GATE_WARNING} (workflow_run_id=wf-run, workflow_dir_exists=True)" in err


def test_assemble_absent_workflow_run_dir_is_recorded_and_warned(tmp_path, monkeypatch, capsys):
    # The id resolves but runs/<id>/ does not exist: the silent path R4 exists to surface.
    _forbid_lookup(monkeypatch)
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="continue")
    workflow_dir.rmdir()
    rec = _assembled(args, entry_dir)

    assert rec["gate_artifact_lookup"] == {
        "workflow_run_id": "wf-run",
        "workflow_dir_exists": False,
        "found": [],
        "stale": [],
        "own_dir": [],
        "unreadable": [],
    }
    assert rec["harness_economics"]["outcome"]["state"] == "produced_ungated"
    err = capsys.readouterr().err
    assert f"{_NO_GATE_WARNING} (workflow_run_id=wf-run, workflow_dir_exists=False)" in err


def test_assemble_no_cost_json_is_recorded_and_warned(tmp_path, monkeypatch, capsys):
    _forbid_lookup(monkeypatch)
    args = _artifact_assemble_args(tmp_path, monkeypatch, intent="fix")
    rr.cmd_assemble(args)

    rec = json.loads((tmp_path / "run-record.json").read_text())
    assert rec["gate_artifact_lookup"] == {
        "workflow_run_id": None,
        "workflow_dir_exists": False,
        "found": [],
        "stale": [],
        "own_dir": [],
        "unreadable": [],
    }
    err = capsys.readouterr().err
    assert f"{_NO_GATE_WARNING} (workflow_run_id=None, workflow_dir_exists=False)" in err


def test_assemble_gate_artifact_lookup_records_own_dir_reads(tmp_path, monkeypatch, capsys):
    _forbid_lookup(monkeypatch)
    for filename, content in _CLEAN_GATES.items():
        (tmp_path / filename).write_text(content)
    args = _artifact_assemble_args(tmp_path, monkeypatch, intent="fix")
    rr.cmd_assemble(args)

    rec = json.loads((tmp_path / "run-record.json").read_text())
    assert rec["gate_artifact_lookup"]["own_dir"] == ["validation", "conformance", "review"]
    assert rec["gate_artifact_lookup"]["found"] == []
    assert _NO_GATE_WARNING not in capsys.readouterr().err


@pytest.mark.parametrize("mtime", [_FRESH_EPOCH, _STALE_EPOCH])
def test_assemble_workflow_run_dir_equal_to_own_dir_is_own_dir_only(tmp_path, monkeypatch, mtime):
    # The cost JSON's run_id names the entrypoint's own directory: the sibling probe is
    # skipped, so a gate file is listed once, as own_dir — never as found (fresh) nor as
    # both stale and own_dir (stale). The own-dir read has no freshness guard.
    _forbid_lookup(monkeypatch)
    entry_dir = tmp_path / "runs" / "entry-run"
    entry_dir.mkdir(parents=True)
    cost = tmp_path / "cost.json"
    cost.write_text(json.dumps({"run_id": "entry-run", "nodes": []}))
    args = _artifact_assemble_args(entry_dir, monkeypatch, intent="fix")
    args.archon_cost_json = str(cost)
    _write_gates(entry_dir, _CLEAN_GATES, mtime=mtime)
    rec = _assembled(args, entry_dir)

    assert rec["gate_artifact_lookup"] == {
        "workflow_run_id": "entry-run",
        "workflow_dir_exists": True,
        "found": [],
        "stale": [],
        "own_dir": ["validation", "conformance", "review"],
        "unreadable": [],
    }
    assert rec["harness_economics"]["outcome"]["state"] == "delivered_clean"


@pytest.mark.parametrize("intent,status", [
    ("close", "completed"),
    ("new", "completed"),
    ("deconflict", "completed"),
    ("fix", "failed"),
    ("continue", "failed"),
])
def test_assemble_no_gate_warning_only_for_completed_fix_continue(
    tmp_path, monkeypatch, capsys, intent, status
):
    _forbid_lookup(monkeypatch)
    args = _artifact_assemble_args(tmp_path, monkeypatch, intent=intent, status=status)
    rr.cmd_assemble(args)

    rec = json.loads((tmp_path / "run-record.json").read_text())
    assert "gate_artifact_lookup" in rec
    assert _NO_GATE_WARNING not in capsys.readouterr().err


def test_assemble_plan_folds_fresh_failed_push_result_from_workflow_run_dir(
    tmp_path, monkeypatch
):
    # #573 R2b: a fresh sibling {"pushed": false} is folded, so cost_report.py's
    # **Push:** FAILED line can fire for a real run.
    _forbid_lookup(monkeypatch)
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="plan")
    _write_workflow_artifact(
        workflow_dir, "push-result.json", json.dumps({"pushed": False, "error": "x"}),
        mtime=_FRESH_EPOCH,
    )
    rec = _assembled(args, entry_dir)

    assert rec["artifact_check"] == {"artifact_present": True}
    assert rec["push_result"] == {"pushed": False, "error": "x"}


def test_assemble_refine_stale_workflow_push_result_is_not_folded(tmp_path, monkeypatch):
    _stub_lookup(monkeypatch, (False, True))
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="refine")
    _write_workflow_artifact(
        workflow_dir, "push-result.json", json.dumps({"node": "refine-push", "pushed": True}),
        mtime=_STALE_EPOCH,
    )
    rec = _assembled(args, entry_dir)

    assert rec["artifact_check"]["artifact_present"] is False
    assert "push_result" not in rec


def test_assemble_refine_malformed_workflow_push_result_is_not_folded(tmp_path, monkeypatch):
    _forbid_lookup(monkeypatch)
    args, entry_dir, workflow_dir = _split_artifact_dirs(tmp_path, monkeypatch, intent="refine")
    _write_workflow_artifact(workflow_dir, "push-result.json", "not valid json {{{", mtime=_FRESH_EPOCH)
    rec = _assembled(args, entry_dir)

    assert rec["artifact_check"] == {"artifact_present": True}
    assert "push_result" not in rec


def _stored_refine_record(tmp_path, run_id, **extra):
    run_dir = tmp_path / "runs" / run_id
    run_dir.mkdir(parents=True)
    record = {
        "run_id": run_id, "intent": "refine", "status": "completed",
        "started_at": "2026-11-22T04:00:00Z", "completed_at": "2026-11-22T04:01:00Z",
        "stages": [],
        "totals": {"gen_ai.usage.input_tokens": 100, "gen_ai.usage.output_tokens": 50, "cost_usd": 0.02},
    }
    record.update(extra)
    path = run_dir / "run-record.json"
    path.write_text(json.dumps(record))
    return path


def test_backfill_keeps_failed_verdict_for_artifactless_refine(tmp_path, monkeypatch):
    _forbid_lookup(monkeypatch)  # backfill replays, never looks up
    path = _stored_refine_record(tmp_path, "run-sd", artifact_check=_CHECK_SILENT_DEATH)
    ok = rr._backfill_run_economics("run-sd", artifacts_root=tmp_path / "runs",
                                    ledger_path=tmp_path / "no-ledger.jsonl")
    assert ok is True
    updated = json.loads(path.read_text())
    assert updated["artifact_check"] == _CHECK_SILENT_DEATH
    he = updated["harness_economics"]
    assert he["policy_version"] == "1.2"
    assert he["outcome"]["state"] == "failed"
    assert he["outcome"]["score"] == 0.0


def test_backfill_keeps_clean_abort_verdict(tmp_path, monkeypatch):
    _forbid_lookup(monkeypatch)
    path = _stored_refine_record(tmp_path, "run-ca", artifact_check=_CHECK_CLEAN_ABORT)
    rr._backfill_run_economics("run-ca", artifacts_root=tmp_path / "runs",
                               ledger_path=tmp_path / "no-ledger.jsonl")
    he = json.loads(path.read_text())["harness_economics"]
    assert he["outcome"]["state"] == "clean_abort"
    assert he["failure_spend"]["basis"] == "retry_only"


def test_backfill_legacy_record_without_artifact_check_unchanged(tmp_path, monkeypatch):
    _forbid_lookup(monkeypatch)
    path = _stored_refine_record(tmp_path, "run-legacy")
    rr._backfill_run_economics("run-legacy", artifacts_root=tmp_path / "runs",
                               ledger_path=tmp_path / "no-ledger.jsonl")
    updated = json.loads(path.read_text())
    assert "artifact_check" not in updated
    outcome = updated["harness_economics"]["outcome"]
    assert outcome["state"] == "produced_ungated"
    assert outcome["score"] == 1.0
    assert "artifact_check" not in outcome["evidence"]


# ---------------------------------------------------------------------------
# per-node cost capture (#453)
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parents[1]

_WORKFLOW_FIXTURE = """\
name: archon-dark-factory
nodes:
  - id: parse-intent
    prompt: classify the request
  - id: fetch-issue
    bash: echo fetch
  - id: digest-comments
    bash: echo digest
  - id: implement
    command: dark-factory-implement
  - id: classify-preview
    prompt: classify the preview
  - id: validate
    command: dark-factory-validate
  - id: conformance
    command: dark-factory-conformance
  - id: push-and-pr
    bash: echo push
"""


def _clone_with_workflow(root, text=_WORKFLOW_FIXTURE):
    wf_dir = root / "clone" / ".archon" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "archon-dark-factory.yaml").write_text(text)
    return root / "clone"


def _cost_node(node_id, tin=0, tout=0, cost=0, ms=1000):
    return {"nodeId": node_id, "inputTokens": tin, "outputTokens": tout,
            "costUsd": cost, "durationMs": ms, "modelUsage": {}}


# MarketHawk #388 (2026-09-26 17:28Z, fix, failed): `implement` completed in 25m 55s
# with zero reported usage; the four other AI nodes account for the whole $1.89.
_COST_388 = {
    "runId": "wf388",
    "nodes": [
        _cost_node("parse-intent", 20, 297, 0.0097, 5200),
        _cost_node("fetch-issue", ms=1800),
        _cost_node("implement", ms=1_555_000),
        _cost_node("classify-preview", 40, 600, 0.0203, 6000),
        _cost_node("validate", 30, 9000, 0.62, 240_000),
        _cost_node("conformance", 22, 17800, 1.24, 300_000),
    ],
}

# Archon names command: nodes by command name, everything else by id (#453).
_LOG_388 = """\
Starting dark factory: Fix issue #388
[parse-intent] Started
[parse-intent] Completed (5.2s)
[fetch-issue] Started
[fetch-issue] Completed (1.8s)
[digest-comments] Skipped (when_condition)
[dark-factory-implement] Started
  agent output quoting [dark-factory-plan] Started mid-line
[not-a-node] Started
[dark-factory-implement] Completed (25m 55s)
[classify-preview] Started
[classify-preview] Completed (6.0s)
[dark-factory-validate] Started
[dark-factory-validate] Completed (4m 0s)
[dark-factory-conformance] Started
[dark-factory-conformance] Completed (5m 0s)
"""

_COST_HEALTHY = {
    "runId": "wfok",
    "nodes": [
        _cost_node("parse-intent", 20, 270, 0.0207, 7800),
        _cost_node("fetch-issue", ms=1800),
        _cost_node("implement", 300, 52000, 4.1, 1_200_000),
    ],
}

_LOG_HEALTHY = """\
[parse-intent] Started
[parse-intent] Completed (7.8s)
[fetch-issue] Started
[fetch-issue] Completed (1.8s)
[digest-comments] Skipped (when_condition)
[dark-factory-implement] Started
[dark-factory-implement] Completed (20m 0s)
"""


@pytest.fixture
def health_events(monkeypatch):
    events = []
    monkeypatch.setattr(
        rr, "emit_health_event",
        lambda event, issue, run_id, detail: events.append((event, detail)),
    )
    return events


def _assemble_with_capture(root, monkeypatch, cost_obj, *, log_text=None, clone=None,
                           status="completed", exit_code=0):
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(rr, "JSONL_PATH", root / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", root / "no-ledger.jsonl")
    cost_json = root / "cost.json"
    cost_json.write_text(json.dumps(cost_obj))
    out = root / "run-record.json"
    args = _AssembleArgs(root, out)
    args.intent = "fix"
    args.status = status
    args.archon_cost_json = str(cost_json)
    args.archon_cost_exit_code = exit_code
    args.clone_dir = str(clone if clone is not None else _clone_with_workflow(root))
    if log_text is not None:
        log = root / "archon-run.log"
        log.write_text(log_text)
        args.archon_log_file = str(log)
    rr.cmd_assemble(args)
    return json.loads(out.read_text())


def _by_id(rec):
    return {n["node_id"]: n for n in rec["nodes"]}


def test_node_maps_from_clone_workflow(tmp_path):
    clone = _clone_with_workflow(tmp_path)
    node_types, log_tokens = rr._load_workflow_node_maps(clone)
    assert node_types["implement"] == "command"
    assert node_types["parse-intent"] == "prompt"
    assert node_types["fetch-issue"] == "bash"
    assert log_tokens["dark-factory-implement"] == "implement"
    assert log_tokens["parse-intent"] == "parse-intent"


def test_node_maps_real_workflow_keys_command_nodes_by_command_name(tmp_path):
    # Guards the rejected draft's bug: Archon logs `[dark-factory-implement]`, the cost
    # report says `implement` — the map must join the two for the shipped DAG.
    real = (_REPO_ROOT / "workflows" / "archon-dark-factory.yaml").read_text()
    node_types, log_tokens = rr._load_workflow_node_maps(_clone_with_workflow(tmp_path, real))
    assert log_tokens["dark-factory-implement"] == "implement"
    assert log_tokens["dark-factory-conformance"] == "conformance"
    assert node_types["implement"] == "command"
    assert node_types["classify-preview"] == "prompt"
    assert node_types["fetch-issue"] == "bash"


def test_node_maps_fall_back_to_baked_workflow(tmp_path, monkeypatch):
    baked = tmp_path / "baked.yaml"
    baked.write_text(_WORKFLOW_FIXTURE)
    monkeypatch.setattr(rr, "BAKED_WORKFLOW_PATH", baked)
    (tmp_path / "bare-clone").mkdir()
    node_types, _ = rr._load_workflow_node_maps(tmp_path / "bare-clone")
    assert node_types["implement"] == "command"


def test_node_maps_none_when_no_workflow_loads(tmp_path):
    assert rr._load_workflow_node_maps(tmp_path / "nowhere") is None
    assert rr._load_workflow_node_maps(_clone_with_workflow(tmp_path, "nodes: [broken")) is None


def test_node_maps_drop_ambiguous_log_token(tmp_path):
    text = (
        "nodes:\n"
        "  - id: a\n    command: shared-cmd\n"
        "  - id: b\n    command: shared-cmd\n"
    )
    _, log_tokens = rr._load_workflow_node_maps(_clone_with_workflow(tmp_path, text))
    assert "shared-cmd" not in log_tokens
    assert log_tokens["a"] == "a"


# --- _parse_node_log ---

_TOKENS = {"parse-intent": "parse-intent", "dark-factory-implement": "implement",
           "implement": "implement", "digest-comments": "digest-comments",
           "dark-factory-validate": "validate", "validate": "validate"}


def test_parse_node_log_maps_command_names_and_ignores_noise(tmp_path):
    log = tmp_path / "run.log"
    log.write_text(_LOG_388)
    events = rr._parse_node_log(str(log), _TOKENS)
    assert events == {
        "parse-intent": "Completed",
        "digest-comments": "Skipped",
        "implement": "Completed",
        "validate": "Completed",
    }
    assert list(events) == ["parse-intent", "digest-comments", "implement", "validate"]


def test_parse_node_log_reads_failed_with_colon(tmp_path):
    log = tmp_path / "run.log"
    log.write_text("[dark-factory-implement] Started\n"
                   "[dark-factory-implement] Failed: blast radius HUMAN_REQUIRED\n")
    assert rr._parse_node_log(str(log), _TOKENS) == {"implement": "Failed"}


def test_parse_node_log_none_when_unusable(tmp_path):
    assert rr._parse_node_log(None, _TOKENS) is None
    assert rr._parse_node_log("", _TOKENS) is None
    assert rr._parse_node_log(str(tmp_path / "absent.log"), _TOKENS) is None
    noise = tmp_path / "noise.log"
    noise.write_text("hello\n  [dark-factory-implement] Started\n[unknown] Started\n")
    assert rr._parse_node_log(str(noise), _TOKENS) is None


def _log(tmp_path, text):
    log = tmp_path / "run.log"
    log.write_bytes(text.encode("utf-8"))
    return str(log)


def test_parse_node_log_started_with_trailing_text_is_not_a_started_event(tmp_path):
    # Archon prints a bare "[<name>] Started"; an agent line that goes on is prose.
    assert rr._parse_node_log(
        _log(tmp_path, "[dark-factory-implement] Started more text\n"), _TOKENS) is None
    assert rr._parse_node_log(
        _log(tmp_path, "[dark-factory-implement] Completed soon\n"
                       "[dark-factory-implement] Failed badly\n"
                       "[dark-factory-implement] Skipped it\n"), _TOKENS) is None


@pytest.mark.parametrize("sep", ["\u2028", "\u2029", "\x0b", "\x0c", "\x85", "\r"])
def test_parse_node_log_only_a_newline_starts_a_line(tmp_path, sep):
    text = f"agent prose{sep}[dark-factory-implement] Started\n"
    assert rr._parse_node_log(_log(tmp_path, text), _TOKENS) is None


def test_parse_node_log_reads_crlf_lines(tmp_path):
    text = "[dark-factory-implement] Started\r\n[dark-factory-implement] Completed (1s)\r\n"
    assert rr._parse_node_log(_log(tmp_path, text), _TOKENS) == {"implement": "Completed"}


def test_parse_node_log_skipped_never_overrides_a_real_event(tmp_path):
    text = ("[dark-factory-implement] Started\n"
            "[dark-factory-implement] Completed (25m 55s)\n"
            "[dark-factory-implement] Skipped (x)\n"
            "[dark-factory-validate] Skipped (x)\n"
            "[dark-factory-validate] Started\n"
            "[digest-comments] Skipped (when_condition)\n")
    assert rr._parse_node_log(_log(tmp_path, text), _TOKENS) == {
        "implement": "Completed", "validate": "Started", "digest-comments": "Skipped"}


# --- _classify_node_capture ---

_TYPES = {"parse-intent": "prompt", "fetch-issue": "bash", "digest-comments": "bash",
          "implement": "command", "validate": "command", "push-and-pr": "bash"}


def _rec_node(node_id, tin=0, tout=0, cost=0, ms=1000):
    return {"node_id": node_id, "model": "", "gen_ai.usage.input_tokens": tin,
            "gen_ai.usage.output_tokens": tout, "cost_usd": cost, "duration_ms": ms}


def test_classify_bash_zero_stays_completed():
    nodes, missing = rr._classify_node_capture([_rec_node("fetch-issue")], _TYPES, None)
    assert nodes[0]["cost_capture"] == "completed"
    assert nodes[0]["cost_usd"] == 0
    assert missing == []


def test_classify_ai_node_with_usage_is_completed():
    nodes, missing = rr._classify_node_capture(
        [_rec_node("implement", 10, 20, 0.5)], _TYPES, None)
    assert nodes[0]["cost_capture"] == "completed"
    assert "reason" not in nodes[0]
    assert missing == []


def test_classify_zero_command_node_is_missing_no_usage_reported():
    # The #388 shape: present in the cost report, real duration, all-zero usage.
    nodes, missing = rr._classify_node_capture(
        [_rec_node("implement", ms=1_555_000)], _TYPES, None)
    node = nodes[0]
    assert node["cost_capture"] == "missing"
    assert node["reason"] == "no_usage_reported"
    assert node["cost_usd"] is None
    assert node["gen_ai.usage.input_tokens"] is None
    assert node["gen_ai.usage.output_tokens"] is None
    assert node["duration_ms"] == 1_555_000
    assert missing == [{"node_id": "implement", "reason": "no_usage_reported"}]


def test_classify_zero_prompt_node_is_missing():
    nodes, _ = rr._classify_node_capture([_rec_node("parse-intent")], _TYPES, None)
    assert nodes[0]["cost_capture"] == "missing"


def test_classify_node_not_in_workflow_is_not_flagged():
    nodes, missing = rr._classify_node_capture([_rec_node("target-loop-x")], _TYPES, None)
    assert nodes[0]["cost_capture"] == "completed"
    assert missing == []


@pytest.mark.parametrize("event", ["Started", "Completed", "Failed"])
def test_classify_ran_but_absent_node_is_missing_not_in_cost_report(event):
    nodes, missing = rr._classify_node_capture(
        [_rec_node("parse-intent", 1, 1, 0.01)], _TYPES,
        {"parse-intent": "Completed", "validate": event})
    assert [n["node_id"] for n in nodes] == ["parse-intent", "validate"]
    added = nodes[1]
    assert added["cost_capture"] == "missing"
    assert added["reason"] == "not_in_cost_report"
    assert added["cost_usd"] is None
    assert added["duration_ms"] is None
    assert missing == [{"node_id": "validate", "reason": "not_in_cost_report"}]


def test_reported_zero_usage_ai_node_only_skipped_in_log_is_not_missing(tmp_path):
    # A when:-gated node Archon still lists with zero usage never ran: its zero is real.
    events = rr._parse_node_log(
        _log(tmp_path, "[dark-factory-implement] Skipped (when_condition)\n"), _TOKENS)
    nodes, missing = rr._classify_node_capture([_rec_node("implement")], _TYPES, events)
    assert nodes[0]["cost_capture"] == "completed"
    assert nodes[0]["cost_usd"] == 0
    assert missing == []


def test_prose_skipped_line_does_not_hide_a_388_shaped_node(tmp_path):
    # #388: implement ran to completion and Archon reported zero usage. A later agent
    # line shaped like a Skipped progress line must not turn that back into a real $0.
    events = rr._parse_node_log(
        _log(tmp_path, "[dark-factory-implement] Started\n"
                       "[dark-factory-implement] Completed (25m 55s)\n"
                       "[dark-factory-implement] Skipped (x)\n"), _TOKENS)
    nodes, missing = rr._classify_node_capture(
        [_rec_node("implement", ms=1_555_000)], _TYPES, events)
    assert nodes[0]["cost_capture"] == "missing"
    assert nodes[0]["cost_usd"] is None
    assert missing == [{"node_id": "implement", "reason": "no_usage_reported"}]


def test_classify_skipped_node_is_omitted():
    nodes, missing = rr._classify_node_capture(
        [_rec_node("parse-intent", 1, 1, 0.01)], _TYPES, {"digest-comments": "Skipped"})
    assert [n["node_id"] for n in nodes] == ["parse-intent"]
    assert missing == []


def test_classify_failed_bash_node_absent_from_report_is_not_missing():
    nodes, missing = rr._classify_node_capture(
        [_rec_node("parse-intent", 1, 1, 0.01)], _TYPES, {"push-and-pr": "Failed"})
    assert [n["node_id"] for n in nodes] == ["parse-intent"]
    assert missing == []


def test_classify_does_not_mutate_input_nodes():
    original = [_rec_node("implement")]
    rr._classify_node_capture(original, _TYPES, None)
    assert original == [_rec_node("implement")]


# --- cmd_assemble integration ---

def test_assemble_388_shape_marks_implement_missing(tmp_path, monkeypatch, health_events):
    rec = _assemble_with_capture(tmp_path, monkeypatch, _COST_388, log_text=_LOG_388,
                                 status="failed")
    nodes = _by_id(rec)
    assert list(nodes) == ["parse-intent", "fetch-issue", "implement",
                           "classify-preview", "validate", "conformance"]
    assert nodes["implement"]["cost_capture"] == "missing"
    assert nodes["implement"]["reason"] == "no_usage_reported"
    assert nodes["implement"]["cost_usd"] is None
    assert nodes["implement"]["duration_ms"] == 1_555_000
    assert nodes["fetch-issue"]["cost_capture"] == "completed"
    totals = rec["totals"]
    assert totals["cost_capture"] == "partial"
    assert totals["node_log"] == "parsed"
    assert totals["cost_usd"] is None
    assert totals["gen_ai.usage.input_tokens"] is None
    assert totals["gen_ai.usage.output_tokens"] is None
    assert totals["known_cost_usd"] == pytest.approx(1.89)
    assert totals["known_input_tokens"] == 112
    assert totals["known_output_tokens"] == 27697
    assert totals["missing_nodes"] == [{"node_id": "implement", "reason": "no_usage_reported"}]
    assert health_events == [
        ("factory.cost_report.node_missing", {"node_id": "implement", "reason": "no_usage_reported"}),
    ]


def test_assemble_healthy_run_stays_complete(tmp_path, monkeypatch, health_events):
    rec = _assemble_with_capture(tmp_path, monkeypatch, _COST_HEALTHY, log_text=_LOG_HEALTHY)
    totals = rec["totals"]
    assert totals["cost_capture"] == "complete"
    assert totals["node_log"] == "parsed"
    assert totals["missing_nodes"] == []
    assert totals["cost_usd"] == 0.0207 + 0 + 4.1  # same sum, same order as before #453
    assert totals["gen_ai.usage.input_tokens"] == 320
    assert totals["gen_ai.usage.output_tokens"] == 52270
    assert totals["known_cost_usd"] == totals["cost_usd"]
    assert [n["cost_capture"] for n in rec["nodes"]] == ["completed"] * 3
    assert health_events == []


def test_assemble_started_but_unreported_node_is_missing(tmp_path, monkeypatch, health_events):
    log = _LOG_HEALTHY + "[dark-factory-validate] Started\n"
    rec = _assemble_with_capture(tmp_path, monkeypatch, _COST_HEALTHY, log_text=log,
                                 status="failed")
    validate = _by_id(rec)["validate"]
    assert validate["cost_capture"] == "missing"
    assert validate["reason"] == "not_in_cost_report"
    assert rec["totals"]["cost_capture"] == "partial"
    assert rec["totals"]["known_cost_usd"] == pytest.approx(4.1207)
    assert ("factory.cost_report.node_missing",
            {"node_id": "validate", "reason": "not_in_cost_report"}) in health_events


def test_assemble_failed_node_absent_from_report_is_missing(tmp_path, monkeypatch, health_events):
    cost = {"runId": "wff", "nodes": [_cost_node("parse-intent", 20, 297, 0.0097, 5200)]}
    log = ("[parse-intent] Started\n[parse-intent] Completed (5.2s)\n"
           "[dark-factory-implement] Started\n"
           "[dark-factory-implement] Failed: blast radius HUMAN_REQUIRED\n")
    rec = _assemble_with_capture(tmp_path, monkeypatch, cost, log_text=log, status="failed")
    assert _by_id(rec)["implement"]["reason"] == "not_in_cost_report"
    assert rec["totals"]["missing_nodes"] == [{"node_id": "implement", "reason": "not_in_cost_report"}]


@pytest.mark.parametrize("log_text", [None, "", "no node lines here\n"])
def test_assemble_without_usable_log_synthesizes_nothing(tmp_path, monkeypatch, health_events, log_text):
    rec = _assemble_with_capture(tmp_path, monkeypatch, _COST_388, log_text=log_text,
                                 status="failed")
    assert "validate" in _by_id(rec)  # reported nodes only — nothing appended
    assert len(rec["nodes"]) == len(_COST_388["nodes"])
    assert rec["totals"]["node_log"] == "unavailable"
    # Requirement 1 still applies without a log.
    assert _by_id(rec)["implement"]["reason"] == "no_usage_reported"
    assert [e for e, _ in health_events] == [
        "factory.cost_report.node_log_unavailable",
        "factory.cost_report.node_missing",
    ]


def test_assemble_empty_log_path_from_on_failure_is_tolerated(tmp_path, monkeypatch, health_events):
    # on_failure passes "${TMP_OUT:-}" — empty when it fires before the workflow loop.
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")
    cost_json = tmp_path / "cost.json"
    cost_json.write_text(json.dumps(_COST_HEALTHY))
    args = _AssembleArgs(tmp_path, tmp_path / "run-record.json")
    args.archon_cost_json = str(cost_json)
    args.clone_dir = str(_clone_with_workflow(tmp_path))
    args.archon_log_file = ""
    rr.cmd_assemble(args)
    rec = json.loads((tmp_path / "run-record.json").read_text())
    assert rec["totals"]["node_log"] == "unavailable"
    assert rec["totals"]["cost_capture"] == "complete"


def test_assemble_capture_failure_skips_classification(tmp_path, monkeypatch, health_events):
    rec = _assemble_with_capture(tmp_path, monkeypatch, _COST_388, log_text=_LOG_388,
                                 status="failed", exit_code=1)
    assert rec["nodes"] == []
    assert rec["totals"]["cost_capture"] == "unavailable"
    assert rec["totals"]["cost_usd"] is None
    assert rec["totals"]["known_cost_usd"] is None
    assert health_events == []


def test_assemble_unloadable_workflow_classifies_nothing(tmp_path, monkeypatch, health_events):
    (tmp_path / "bare-clone").mkdir()
    rec = _assemble_with_capture(tmp_path, monkeypatch, _COST_388, log_text=_LOG_388,
                                 clone=tmp_path / "bare-clone", status="failed")
    assert all("cost_capture" not in n for n in rec["nodes"])
    assert _by_id(rec)["implement"]["cost_usd"] == 0  # never guessed to be bash or missing
    totals = rec["totals"]
    assert totals["cost_capture"] == "unknown"
    assert totals["cost_usd"] == pytest.approx(1.89)  # today's value, unchanged
    assert totals["gen_ai.usage.input_tokens"] == 112
    assert totals["known_cost_usd"] is None
    assert [e for e, _ in health_events] == ["factory.cost_report.node_types_unavailable"]


def test_assemble_cli_accepts_archon_log_file(monkeypatch):
    seen = {}
    monkeypatch.setattr(rr, "cmd_assemble", lambda a: seen.update(vars(a)))
    monkeypatch.setattr(sys, "argv", [
        "run_record", "assemble", "--run-id", "r1", "--issue", "1", "--intent", "fix",
        "--artifacts-dir", "/tmp/a", "--out-file", "/tmp/a/run-record.json",
        "--archon-log-file", "/tmp/a/archon-run.log",
    ])
    rr.main()
    assert seen["archon_log_file"] == "/tmp/a/archon-run.log"


def test_partial_capture_leaves_outcome_scoring_untouched(tmp_path, monkeypatch, health_events):
    # #447/#453: outcome.state/score read stages + status only; a partial token sum must
    # never feed factory_cpm or tokens_per_task.
    partial = _assemble_with_capture(tmp_path / "partial", monkeypatch, _COST_388,
                                     log_text=_LOG_388)
    healthy = _assemble_with_capture(tmp_path / "healthy", monkeypatch, _COST_HEALTHY,
                                     log_text=_LOG_HEALTHY)
    he = partial["harness_economics"]
    assert he["outcome"] == healthy["harness_economics"]["outcome"]
    assert he["outcome"]["state"] == "produced_ungated"
    assert he["factory_cpm"] is None
    assert he["tokens_per_task"] is None
    assert he["cost_per_task"] is None
    assert healthy["harness_economics"]["factory_cpm"] is not None


def test_healthy_run_comment_is_byte_identical_to_pre_453_shape(tmp_path, monkeypatch, health_events):
    from factory_core import cost_report as cr

    rec = _assemble_with_capture(tmp_path, monkeypatch, _COST_HEALTHY, log_text=_LOG_HEALTHY)
    legacy = json.loads(json.dumps(rec))  # the record as cmd_assemble wrote it before #453
    for key in ("cost_capture", "node_log", "known_cost_usd", "known_input_tokens",
                "known_output_tokens", "missing_nodes"):
        del legacy["totals"][key]
    for node in legacy["nodes"]:
        del node["cost_capture"]
    render = lambda r: cr.render(r, prior_comment_body="", timestamp="2026-11-22 12:00 UTC",
                                 intent="fix")
    assert render(rec) == render(legacy)
    assert "| **Subtotal** | | **320** | **52.2K** |" in render(rec)


# ---------------------------------------------------------------------------
# #558: an unknown (null) cost is never coerced to 0
# ---------------------------------------------------------------------------

def test_nodes_from_run_obj_keeps_an_explicit_null_cost():
    nodes = rr._nodes_from_run_obj({"nodes": [
        {"nodeId": "a", "costUsd": None, "inputTokens": 5},
        {"nodeId": "b", "inputTokens": 1},
        {"nodeId": "c", "costUsd": 0},
        {"nodeId": "d", "cost_usd": None},
        {"nodeId": "e", "costUsd": 0.25},
    ]})
    assert [n["cost_usd"] for n in nodes] == [None, 0, 0, None, 0.25]


def test_null_cost_node_is_cost_unknown_with_tokens_kept():
    nodes, missing = rr._classify_node_capture(
        [{"node_id": "implement", "cost_usd": None,
          "gen_ai.usage.input_tokens": 5, "gen_ai.usage.output_tokens": 1}],
        {"implement": "command"}, None)
    assert missing == []
    assert nodes[0]["cost_capture"] == "cost_unknown"
    assert nodes[0]["gen_ai.usage.input_tokens"] == 5


def test_sum_usage_nulls_the_cost_without_a_type_error():
    assert rr._sum_usage([{"cost_usd": 0.5, "gen_ai.usage.input_tokens": 1,
                           "gen_ai.usage.output_tokens": 1},
                          {"cost_usd": None, "gen_ai.usage.input_tokens": 2,
                           "gen_ai.usage.output_tokens": 3}]) == (3, 4, None)
    assert rr._sum_usage([{"cost_usd": 0.5}, {}]) == (0, 0, 0.5)


def _stub_node_maps(monkeypatch):
    monkeypatch.setattr(rr, "_load_workflow_node_maps", lambda clone_dir: ({"implement": "command", "review": "command"}, {}))
    monkeypatch.setattr(rr, "_parse_node_log", lambda log_file, tokens: None)
    monkeypatch.setattr(rr, "emit_health_event", lambda *a, **k: None)


def test_capture_totals_mixed_null_cost_keeps_the_known_lower_bound(monkeypatch):
    _stub_node_maps(monkeypatch)
    _, totals = rr._capture_totals(
        [{"node_id": "implement", "cost_usd": 0.5,
          "gen_ai.usage.input_tokens": 5, "gen_ai.usage.output_tokens": 1},
         {"node_id": "review", "cost_usd": None,
          "gen_ai.usage.input_tokens": 2, "gen_ai.usage.output_tokens": 2}],
        capture_ok=True, clone_dir=".", archon_log_file=None, issue=1, run_id="r")
    assert totals["cost_usd"] is None
    assert totals["known_cost_usd"] == pytest.approx(0.5)
    assert totals["gen_ai.usage.input_tokens"] == 7 and totals["known_output_tokens"] == 3


def test_capture_totals_null_cost_is_null_not_zero(monkeypatch):
    _stub_node_maps(monkeypatch)
    nodes, totals = rr._capture_totals(
        [{"node_id": "implement", "cost_usd": None,
          "gen_ai.usage.input_tokens": 5, "gen_ai.usage.output_tokens": 1}],
        capture_ok=True, clone_dir=".", archon_log_file=None, issue=1, run_id="r")
    assert totals["cost_usd"] is None and totals["known_cost_usd"] is None
    assert totals["gen_ai.usage.input_tokens"] == 5 and totals["known_input_tokens"] == 5
    assert totals["missing_nodes"] == []


# ---------------------------------------------------------------------------
# #558: model_dispatch (Request/Result contracts) and the local-run cost override
# ---------------------------------------------------------------------------

LOCAL_DECISION = {"payload_class": "local_only", "endpoint_id": "local-test",
                  "secret_reference": "LOCAL_GATEWAY_TOKEN", "allow": True,
                  "reason": "effective class accepted by endpoint"}


def _dispatch_row(run_id="abc123", **kw):
    row = {**_ledger_row(run_id=run_id), "endpoint_id": None, "hosting_location": "cloud",
           "role": None, "request_id": None, "failure_class": None,
           "correlation": "inferred_pointer",
           "adapter_id": "model_proxy/anthropic-messages-passthrough", "payload_decision": None}
    row.update(kw)
    return row


def _local_row(**kw):
    return _dispatch_row(**{"endpoint_id": "local-test", "hosting_location": "local",
                            "role": "actor", "request_id": "r-1",
                            "payload_decision": dict(LOCAL_DECISION), **kw})


def test_model_dispatch_without_rows_is_unknown():
    md = rr._compute_model_dispatch([])
    assert md["request"] == {"schema_version": "1.0", "payload_class": None, "endpoint_id": None,
                             "secret_reference": None, "allow": None,
                             "reason": "no endpoint selected"}
    assert md["result"] == {"schema_version": "1.0", "outcome": "unknown", "endpoint_id": None,
                            "hosting_location": None, "role": None, "correlation": "unknown",
                            "request_count": 0, "failure_classes_seen": []}


def test_model_dispatch_cloud_parity():
    md = rr._compute_model_dispatch([_dispatch_row(), _dispatch_row()])
    assert md["request"]["reason"] == "no endpoint selected"
    assert md["result"] == {"schema_version": "1.0", "outcome": "ok", "endpoint_id": None,
                            "hosting_location": "cloud", "role": None,
                            "correlation": "inferred_pointer", "request_count": 2,
                            "failure_classes_seen": []}


def test_model_dispatch_copies_the_payload_decision_never_a_secret():
    md = rr._compute_model_dispatch([_local_row(), _local_row()])
    assert md["request"] == {"schema_version": "1.0", **LOCAL_DECISION}
    assert md["result"]["endpoint_id"] == "local-test" and md["result"]["role"] == "actor"
    assert md["result"]["hosting_location"] == "local" and md["result"]["outcome"] == "ok"


def test_model_dispatch_failures_and_unknown_correlation():
    md = rr._compute_model_dispatch([
        _local_row(failure_class="timeout_idle"), _local_row(failure_class="cancellation"),
        _local_row(failure_class="timeout_idle", correlation="unknown")])
    assert md["result"]["outcome"] == "failed"
    assert md["result"]["failure_classes_seen"] == ["cancellation", "timeout_idle"]
    assert md["result"]["correlation"] == "unknown"


def test_model_dispatch_two_endpoints_is_failed_with_null_endpoint():
    md = rr._compute_model_dispatch([_local_row(), _local_row(endpoint_id="local-other")])
    assert md["result"]["endpoint_id"] is None and md["result"]["outcome"] == "failed"


def _assemble_with_ledger(tmp_path, monkeypatch, rows, nodes):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text("".join(json.dumps(r) + "\n" for r in rows))
    monkeypatch.setattr(rr, "LEDGER_PATH", ledger)
    cost_json = tmp_path / "cost.json"
    cost_json.write_text(json.dumps({"runId": "abc123", "nodes": nodes}))
    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    args.archon_cost_json = str(cost_json)
    rr.cmd_assemble(args)
    return json.loads(out.read_text())


def test_assemble_local_run_records_null_cost_never_zero(tmp_path, monkeypatch):
    rec = _assemble_with_ledger(tmp_path, monkeypatch, [_local_row()], [
        {"nodeId": "implement", "inputTokens": 100, "outputTokens": 50, "costUsd": 0.42,
         "durationMs": 1000, "modelUsage": {}},
        {"nodeId": "fetch-issue", "inputTokens": 0, "outputTokens": 0, "costUsd": 0,
         "durationMs": 10, "modelUsage": {}},
    ])
    assert [n["cost_usd"] for n in rec["nodes"]] == [None, None]
    assert rec["totals"]["cost_usd"] is None and rec["totals"]["known_cost_usd"] is None
    # #608: the capture status must match the null cost — not applicable, not "complete"
    assert rec["totals"]["cost_capture"] == "not_applicable"
    assert rec["harness_economics"]["cost_per_task"] is None
    assert rec["nodes"][0]["gen_ai.usage.input_tokens"] == 100
    assert rec["totals"]["gen_ai.usage.input_tokens"] == 100
    assert rec["model_dispatch"]["result"]["hosting_location"] == "local"
    assert rec["model_dispatch"]["request"] == {"schema_version": "1.0", **LOCAL_DECISION}
    assert "0.42" not in json.dumps(rec["totals"])


def test_assemble_cloud_run_keeps_its_cost_and_gains_model_dispatch(tmp_path, monkeypatch):
    rec = _assemble_with_ledger(tmp_path, monkeypatch, [_dispatch_row()], [
        {"nodeId": "implement", "inputTokens": 100, "outputTokens": 50, "costUsd": 0.01,
         "durationMs": 1000, "modelUsage": {}}])
    assert rec["totals"]["cost_usd"] == pytest.approx(0.01)
    assert rec["harness_economics"]["cost_per_task"] == pytest.approx(0.01)
    assert rec["harness_economics"]["ledger_rows_correlated"] == 1
    assert rec["model_dispatch"]["result"]["hosting_location"] == "cloud"
    assert rec["model_dispatch"]["result"]["role"] is None


def test_assemble_without_a_ledger_has_unknown_model_dispatch(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", tmp_path / "no-ledger.jsonl")
    out = tmp_path / "run-record.json"
    rr.cmd_assemble(_AssembleArgs(tmp_path, out))
    rec = json.loads(out.read_text())
    assert rec["model_dispatch"]["result"]["outcome"] == "unknown"
    assert rec["harness_economics"]["ledger_available"] is False


def test_assemble_reads_the_ledger_once(tmp_path, monkeypatch):
    reads = []
    real = rr._read_ledger_rows
    monkeypatch.setattr(rr, "_read_ledger_rows",
                        lambda run_id, path, **kw: reads.append(run_id) or real(run_id, path, **kw))
    _assemble_with_ledger(tmp_path, monkeypatch, [_dispatch_row()], [])
    assert reads == ["abc123"]


# ---------------------------------------------------------------------------
# #645: model, cache-token and cost capture
# ---------------------------------------------------------------------------

_USAGE_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "session_usage"
_U_T0 = 1_795_806_798_000
_OPUS, _HAIKU, _SONNET = "claude-opus-5-5", "claude-haiku-4-5-20251001", "claude-sonnet-5"
_PRE_645_NODE_KEYS = ("node_id", "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens",
                      "cost_usd", "duration_ms", "cost_capture")
_NEW_645_NODE_KEYS = ("models", "gen_ai.usage.cache_read_input_tokens",
                      "gen_ai.usage.cache_creation_input_tokens", "usage_source",
                      "usage_reconciled", "cost_usd_session_delta", "hosting_location")
_NEW_645_RUN_KEYS = ("unattributed_sessions", "factory_instance", "target_repo", "harness")
_NEW_645_TOTALS_KEYS = ("gen_ai.usage.cache_read_input_tokens",
                        "gen_ai.usage.cache_creation_input_tokens",
                        "cost_usd_deduplicated", "cost_usd_deduplicated_complete")

_USAGE_WORKFLOW = """\
name: archon-dark-factory
nodes:
  - id: parse-intent
    prompt: classify the request
  - id: fetch-issue
    bash: echo fetch
  - id: conformance
    command: dark-factory-conformance
  - id: code-review
    command: dark-factory-code-review
  - id: revise-advisory
    command: dark-factory-revise-advisory
"""


def _u_iso(ms):
    from factory_core import session_usage
    return session_usage.ms_to_iso(ms)


def _u_assistant(mid, ms, model, tin, tout, cr=0, cc=0):
    return {"type": "assistant", "timestamp": _u_iso(ms), "isSidechain": False,
            "version": "2.1.282",
            "message": {"id": mid, "model": model,
                        "usage": {"input_tokens": tin, "output_tokens": tout,
                                  "cache_read_input_tokens": cr,
                                  "cache_creation_input_tokens": cc}}}


def _u_user(text, ms):
    return {"type": "user", "timestamp": _u_iso(ms), "isSidechain": False,
            "message": {"role": "user", "content": text}}


def _u_mu(tin, tout, cr, cc, cost):
    return {"inputTokens": tin, "outputTokens": tout, "cacheReadInputTokens": cr,
            "cacheCreationInputTokens": cc, "costUSD": cost}


def _u_cs(start, total, usage):
    return {"type": "cost-state", "startTime": start, "totalCostUSD": total, "modelUsage": usage}


def _u_write(path, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))


def _u_log_line(ms, msg, node=None, **kw):
    line = {"level": 30, "time": ms, "pid": 1, "hostname": "scrubbed",
            "module": "workflow.dag-executor", "msg": msg}
    if node:
        line["nodeId"] = node
    line.update(kw)
    return json.dumps(line)


def _u_log():
    t = _U_T0
    lines = [
        _u_log_line(t, "dag_workflow_starting"),
        _u_log_line(t + 1, "dag_node_started", "parse-intent", provider="claude"),
        _u_log_line(t + 900, "dag_node_completed", "parse-intent", durationMs=899),
        _u_log_line(t + 901, "dag_node_started", "fetch-issue", type="bash"),
        _u_log_line(t + 950, "dag_node_completed", "fetch-issue", durationMs=49),
        _u_log_line(t + 1000, "dag_node_started", "conformance", provider="claude"),
        _u_log_line(t + 1999, "dag_node_completed", "conformance"),
        _u_log_line(t + 2000, "dag_node_started", "code-review", provider="claude"),
        _u_log_line(t + 2999, "dag_node_completed", "code-review"),
        _u_log_line(t + 4000, "dag_node_started", "revise-advisory", provider="claude"),
        _u_log_line(t + 4999, "dag_node_completed", "revise-advisory"),
        _u_log_line(t + 5000, "dag_workflow_finished"),
    ]
    return "Running workflow: archon-dark-factory\n[parse-intent] Started\n" + "\n".join(lines) + "\n"


_U_COST = {"runId": "wf645", "nodes": [
    _cost_node("parse-intent", 20, 294, 0.0096, 899),
    _cost_node("fetch-issue", ms=49),
    _cost_node("conformance", 20, 200, 1.0, 999),
    _cost_node("code-review", 20, 200, 2.1, 999),
    _cost_node("revise-advisory", 20, 200, 3.1, 999),
]}


def _u_transcripts(root, *, last_cost_state=False):
    """parse-intent's session, Archon's title session, and one session resumed across
    conformance -> code-review -> revise-advisory (each file repeats the earlier ones)."""
    t = _U_T0
    proj = root / "-workspace-target"
    _u_write(proj / "p.jsonl", [
        _u_user("Parse this command", t + 40),
        _u_assistant("p1", t + 100, _HAIKU, 20, 294),
        _u_cs(t + 2, 0.0096, {_HAIKU: _u_mu(1040, 307, 15408, 2750, 0.0096)}),
    ])
    _u_write(proj / "q.jsonl", [
        _u_user("Generate a concise conversation title for this request", t + 50),
        _u_assistant("q1", t + 60, _SONNET, 2, 10),
        _u_cs(t + 3, 0.0143, {_SONNET: _u_mu(2, 10, 0, 0, 0.0133),
                              _HAIKU: _u_mu(966, 13, 0, 0, 0.001)}),
    ])
    msgs = [_u_assistant(f"c{i}", t + ms, _OPUS, 10, 100, 500, 25)
            for i, ms in enumerate((1100, 1200, 2100, 2200, 4100, 4200), start=1)]
    start = t + 1000
    _u_write(proj / "a.jsonl", [_u_user("conformance", t + 1001)] + msgs[:2] + [
        _u_cs(start, 1.0, {_OPUS: _u_mu(20, 200, 1000, 50, 0.9), _HAIKU: _u_mu(5, 5, 0, 0, 0.1)})])
    _u_write(proj / "b.jsonl", msgs[:4] + [
        _u_cs(start, 2.1, {_OPUS: _u_mu(40, 400, 3000, 80, 2.0), _HAIKU: _u_mu(5, 5, 0, 0, 0.1)})])
    _u_write(proj / "c.jsonl", msgs[:6] + ([
        _u_cs(start, 3.1, {_OPUS: _u_mu(60, 600, 4000, 130, 3.0), _HAIKU: _u_mu(5, 5, 0, 0, 0.1)})]
        if last_cost_state else []))
    return root


def _u_assemble(tmp_path, monkeypatch, *, transcripts=None, name="run"):
    root = tmp_path / name
    clone = _clone_with_workflow(root, _USAGE_WORKFLOW)
    monkeypatch.setattr(rr, "_check_needs_discussion", lambda issue: (False, True))
    rec = _assemble_with_capture(root, monkeypatch, _U_COST, log_text=_u_log(), clone=clone)
    if transcripts is None:
        return rec
    args = _AssembleArgs(root, root / "run-record.json")
    args.intent = "fix"
    args.archon_cost_json = str(root / "cost.json")
    args.archon_cost_exit_code = 0
    args.archon_log_file = str(root / "archon-run.log")
    args.clone_dir = str(clone)
    args.transcripts_dir = str(transcripts)
    rr.cmd_assemble(args)
    return json.loads((root / "run-record.json").read_text())


def test_nodes_from_run_obj_real_sdk_model_usage_two_models():
    obj = json.loads((_USAGE_FIXTURES / "archon-cost-sdk-model-usage.json").read_text())
    node = rr._nodes_from_run_obj(obj)[0]
    assert node["model"] == "claude-opus-5-5,claude-sonnet-5"   # full IDs, sorted, joined
    assert node["models"] == [
        {"model": "claude-opus-5-5", "input_tokens": 12, "output_tokens": 4100,
         "cache_read_input_tokens": 610000, "cache_creation_input_tokens": 30500,
         "cost_usd": 1.019869},
        {"model": "claude-sonnet-5", "input_tokens": 90, "output_tokens": 22298,
         "cache_read_input_tokens": 4283508, "cache_creation_input_tokens": 121337,
         "cost_usd": 1.5652096},
    ]
    assert node["gen_ai.usage.input_tokens"] == 90   # Archon's node-level numbers unchanged


def test_nodes_from_run_obj_null_model_usage_is_empty():
    node = rr._nodes_from_run_obj({"nodes": [{"nodeId": "x", "modelUsage": None}]})[0]
    assert node["model"] == "" and "models" not in node


def test_archon_fallback_sets_usage_source_and_reconciles_on_cost():
    obj = json.loads((_USAGE_FIXTURES / "archon-cost-sdk-model-usage.json").read_text())
    node = rr._with_usage_keys(rr._nodes_from_run_obj(obj)[0], True, None, None)
    assert node["usage_source"] == "archon"
    assert node["usage_reconciled"] is True   # 1.019869 + 1.5652096 == 2.5850786
    assert node["gen_ai.usage.cache_read_input_tokens"] == 4893508
    assert node["hosting_location"] is None   # hosting unknown (no ledger rows passed)


def test_node_with_no_figures_gets_none_and_no_numeric_key():
    node = rr._with_usage_keys({"node_id": "implement", "model": "", "cost_usd": 1.0},
                               True, None, None)
    assert node["usage_source"] == "none" and node["model"] == ""
    for key in ("models", "gen_ai.usage.cache_read_input_tokens",
                "gen_ai.usage.cache_creation_input_tokens", "usage_reconciled",
                "cost_usd_session_delta"):
        assert key not in node


def test_local_node_never_carries_a_claude_priced_cost():
    figures = {"usage_source": "cli_cost_state", "usage_reconciled": False,
               "cost_usd_session_delta": 1.0,
               "models": [{"model": _OPUS, "input_tokens": 1, "output_tokens": 2,
                           "cache_read_input_tokens": 3, "cache_creation_input_tokens": 4,
                           "cost_usd": 1.0}]}
    node = rr._with_usage_keys({"node_id": "implement", "cost_usd": None}, True, figures, "local")
    assert node["hosting_location"] == "local"
    assert "cost_usd_session_delta" not in node
    assert all("cost_usd" not in m for m in node["models"])


def test_assemble_records_model_cache_and_session_delta(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_INSTANCE", "dark-factory-self")
    monkeypatch.setenv("FACTORY_REPO_SLUG", "omniscient/dark-factory")
    rec = _u_assemble(tmp_path, monkeypatch, transcripts=_u_transcripts(tmp_path / "tx"))
    by = _by_id(rec)
    assert by["parse-intent"]["model"] == _HAIKU
    assert by["parse-intent"]["usage_source"] == "cli_cost_state"
    assert by["parse-intent"]["usage_reconciled"] is True
    assert by["parse-intent"]["gen_ai.usage.cache_read_input_tokens"] == 15408
    assert by["conformance"]["model"] == f"{_HAIKU},{_OPUS}"
    assert by["conformance"]["cost_usd_session_delta"] == pytest.approx(1.0)
    assert by["code-review"]["model"] == _OPUS
    assert by["code-review"]["cost_usd"] == pytest.approx(2.1)            # Archon's, unchanged
    assert by["code-review"]["cost_usd_session_delta"] == pytest.approx(1.1)
    assert by["revise-advisory"]["usage_source"] == "transcript_messages"
    assert "cost_usd_session_delta" not in by["revise-advisory"]
    assert by["fetch-issue"]["model"] == "" and by["fetch-issue"]["usage_source"] == "none"
    assert not any(k in by["fetch-issue"] for k in _NEW_645_NODE_KEYS if k != "usage_source")
    # No ledger rows in this fixture, so hosting is unknown rather than assumed "cloud".
    assert all(n["hosting_location"] is None for n in rec["nodes"] if n["node_id"] != "fetch-issue")
    assert rec["totals"]["gen_ai.usage.cache_read_input_tokens"] == 15408 + 1000 + 2000 + 1000
    assert rec["totals"]["gen_ai.usage.cache_creation_input_tokens"] == 2750 + 50 + 30 + 50
    assert [s["first_prompt"] for s in rec["unattributed_sessions"]] == [
        "Generate a concise conversation title for this request"]
    assert rec["unattributed_sessions"][0]["window_node"] == "parse-intent"
    assert rec["unattributed_sessions"][0]["cost_usd"] == pytest.approx(0.0143)
    assert rec["factory_instance"] == "dark-factory-self"
    assert rec["target_repo"] == "omniscient/dark-factory"
    assert rec["harness"] == {"name": "claude-code", "version": "2.1.282"}
    assert all(isinstance(n["model"], str) for n in rec["nodes"])


@pytest.mark.parametrize("last_cost_state,dedup,complete", [
    (False, 0.0096 + 1.0 + 1.1 + 3.1, False),   # revise-advisory falls back to Archon's 3.1
    (True, 0.0096 + 1.0 + 1.1 + 1.0, True),
], ids=["last-file-killed", "every-delta"])
def test_assemble_deduplicated_total(tmp_path, monkeypatch, last_cost_state, dedup, complete):
    rec = _u_assemble(tmp_path, monkeypatch,
                      transcripts=_u_transcripts(tmp_path / "tx", last_cost_state=last_cost_state))
    assert rec["totals"]["cost_usd"] == pytest.approx(6.2096)   # unchanged meaning
    assert rec["totals"]["cost_usd_deduplicated"] == pytest.approx(dedup)
    assert rec["totals"]["cost_usd_deduplicated_complete"] is complete


def test_assemble_existing_values_unchanged_by_transcripts(tmp_path, monkeypatch):
    plain = _u_assemble(tmp_path, monkeypatch, name="plain")
    rich = _u_assemble(tmp_path, monkeypatch, transcripts=_u_transcripts(tmp_path / "tx"),
                       name="rich")
    for key in ("cost_usd", "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens",
                "known_cost_usd", "cost_capture"):
        assert json.dumps(plain["totals"][key]) == json.dumps(rich["totals"][key]), key
    for a, b in zip(plain["nodes"], rich["nodes"]):
        for key in _PRE_645_NODE_KEYS:
            assert json.dumps(a.get(key)) == json.dumps(b.get(key)), (a["node_id"], key)
    assert plain["unattributed_sessions"] == []
    assert plain["totals"]["cost_usd_deduplicated_complete"] is False
    assert plain["harness"] == {"name": "claude-code", "version": None}
    assert {n["usage_source"] for n in plain["nodes"]} == {"none"}


def test_assemble_without_log_or_transcripts_still_writes_new_keys(tmp_path, monkeypatch):
    root = tmp_path / "bare"
    rec = _assemble_with_capture(root, monkeypatch, _U_COST,
                                 clone=_clone_with_workflow(root, _USAGE_WORKFLOW))
    assert all(k in rec for k in _NEW_645_RUN_KEYS)
    assert all(k in rec["totals"] for k in ("cost_usd_deduplicated",
                                            "cost_usd_deduplicated_complete"))
    assert "gen_ai.usage.cache_read_input_tokens" not in rec["totals"]   # unknown, never 0
    # No transcript figures: a resumed node's cumulative cost may still be in the total.
    assert rec["totals"]["cost_usd_deduplicated_complete"] is False


def _strip_645(record):
    rec = json.loads(json.dumps(record))
    for key in _NEW_645_RUN_KEYS:
        rec.pop(key, None)
    for key in _NEW_645_TOTALS_KEYS:
        rec["totals"].pop(key, None)
    for node in rec["nodes"]:
        for key in _NEW_645_NODE_KEYS:
            node.pop(key, None)
    return rec


def test_new_record_shape_renders_like_before_in_every_reader(tmp_path, monkeypatch, capsys):
    import importlib.util
    import reconcile_cost_reports
    from factory_core import cost_report
    rec = _u_assemble(tmp_path, monkeypatch, transcripts=_u_transcripts(tmp_path / "tx"))
    old = _strip_645(rec)
    assert all(isinstance(n["model"], str) for n in rec["nodes"])
    assert cost_report.check_renderable(rec) is None
    assert (cost_report.render(rec, "", "2026-11-27 18:48 UTC", "fix")
            == cost_report.render(old, "", "2026-11-27 18:48 UTC", "fix"))

    spec = importlib.util.spec_from_file_location(
        "run_summary", _REPO_ROOT / ".claude" / "skills" / "operator" / "scripts" / "run_summary.py")
    run_summary = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(run_summary)
    outputs = []
    for record in (rec, old):
        monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(json.dumps(record) + "\n"))
        run_summary.records()
        outputs.append(capsys.readouterr().out)
    assert outputs[0] == outputs[1] and outputs[0]

    reports = []
    for i, record in enumerate((rec, old)):
        state = tmp_path / f"state{i}"
        (state / "run-records").mkdir(parents=True)
        (state / "run-records" / "abc123.json").write_text(json.dumps(record))
        reports.append(reconcile_cost_reports.build_reconciliation_report(state_dir=state))
    assert reports[0] == reports[1]
    assert reports[0]["recoverable"][0]["cost_usd"] == pytest.approx(6.2096)


# --- backfill-usage (#645 requirement 8) ---------------------------------------------

def _u_durable(monkeypatch, tmp_path, record):
    state = tmp_path / "state"
    monkeypatch.setattr(rr, "SCHEDULER_STATE_DIR", state)
    path = state / "run-records" / f"{record['run_id']}.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(record, indent=2))
    return path


def _u_old_record():
    return {"run_id": "3ff088b6", "nodes": [
        {"node_id": "conformance", "model": "", "gen_ai.usage.input_tokens": 20,
         "gen_ai.usage.output_tokens": 200, "cost_usd": 1.0, "duration_ms": 1},
        {"node_id": "code-review", "model": "", "gen_ai.usage.input_tokens": 20,
         "gen_ai.usage.output_tokens": 200, "cost_usd": 2.1, "duration_ms": 1},
        {"node_id": "revise-advisory", "model": "", "gen_ai.usage.input_tokens": 20,
         "gen_ai.usage.output_tokens": 200, "cost_usd": 9.99, "duration_ms": 1},
    ], "totals": {"cost_usd": 13.09}, "model_dispatch": {"result": {"hosting_location": None}}}


def test_backfill_usage_matches_by_cost_and_keeps_the_original(tmp_path, monkeypatch):
    path = _u_durable(monkeypatch, tmp_path, _u_old_record())
    original = path.read_bytes()
    tx = _u_transcripts(tmp_path / "tx")
    os.utime(path, (1_700_000_000, 1_700_000_000))
    renames = []
    real_replace = os.replace
    monkeypatch.setattr(rr.os, "replace", lambda a, b: (renames.append((a, b)), real_replace(a, b)))

    result = rr._backfill_usage("3ff088b6", str(tx))

    assert result["backfilled_nodes"] == ["code-review", "conformance"]
    by = {n["node_id"]: n for n in json.loads(path.read_text())["nodes"]}
    assert by["conformance"]["backfilled"] is True
    assert by["conformance"]["model"] == f"{_HAIKU},{_OPUS}"
    assert by["code-review"]["cost_usd_session_delta"] == pytest.approx(1.1)
    assert by["code-review"]["cost_usd"] == pytest.approx(2.1)
    assert by["revise-advisory"] == _u_old_record()["nodes"][2]   # no matching file: untouched
    pre = path.with_name("3ff088b6.pre-645.json")
    assert pre.read_bytes() == original
    assert [Path(b).name for _, b in renames] == ["3ff088b6.json"]
    assert path.stat().st_mtime == 1_700_000_000

    pre.write_text("kept")
    rr._backfill_usage("3ff088b6", str(tx))
    assert pre.read_text() == "kept"   # the first copy is never overwritten
    assert not (rr.SCHEDULER_STATE_DIR / "runs.jsonl").exists()


def test_backfill_usage_no_record_or_no_match(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "SCHEDULER_STATE_DIR", tmp_path / "state")
    assert rr._backfill_usage("nope", str(tmp_path))["reason"] == "no_record"
    record = _u_old_record()
    for n in record["nodes"]:
        n["cost_usd"] = 42.0
    path = _u_durable(monkeypatch, tmp_path, record)
    before = path.read_bytes()
    assert rr._backfill_usage("3ff088b6", str(_u_transcripts(tmp_path / "tx")))["reason"] == "no_match"
    assert path.read_bytes() == before
    assert not path.with_name("3ff088b6.pre-645.json").exists()


def test_backfill_usage_cli(tmp_path, monkeypatch, capsys):
    _u_durable(monkeypatch, tmp_path, _u_old_record())
    tx = _u_transcripts(tmp_path / "tx")
    monkeypatch.setattr(sys, "argv", ["run_record", "backfill-usage", "--run-id", "3ff088b6",
                                      "--transcripts-dir", str(tx)])
    rr.main()
    assert json.loads(capsys.readouterr().out)["backfilled_nodes"] == ["code-review", "conformance"]
    monkeypatch.setattr(sys, "argv", ["run_record", "backfill-usage", "--run-id", "3ff088b6",
                                      "--transcripts-dir", str(tmp_path / "missing")])
    with pytest.raises(SystemExit) as exc:
        rr.main()
    assert exc.value.code == 2


def test_backfill_usage_reads_the_gzipped_transcript_store(tmp_path, monkeypatch):
    # The store written by _keep_run_transcripts holds only *.jsonl.gz files.
    import gzip
    path = _u_durable(monkeypatch, tmp_path, _u_old_record())
    tx = _u_transcripts(tmp_path / "tx")
    for f in list(tx.rglob("*.jsonl")):
        st = f.stat()
        gz = f.with_name(f.name + ".gz")
        gz.write_bytes(gzip.compress(f.read_bytes()))
        os.utime(gz, (st.st_atime, st.st_mtime))
        f.unlink()
    assert not list(tx.rglob("*.jsonl"))

    result = rr._backfill_usage("3ff088b6", str(tx))

    assert result["backfilled_nodes"] == ["code-review", "conformance"]
    by = {n["node_id"]: n for n in json.loads(path.read_text())["nodes"]}
    assert by["conformance"]["model"] == f"{_HAIKU},{_OPUS}"


def _u_oversized(tx, monkeypatch):
    """A transcript under tx over a monkeypatched MAX_FILE_BYTES (#656); the fixture files
    of _u_transcripts are each far under it."""
    from factory_core import session_usage
    monkeypatch.setattr(session_usage, "MAX_FILE_BYTES", 8192)
    _u_write(tx / "-workspace-target" / "zz-oversized.jsonl",
             [dict(_u_assistant(f"z{i}", _U_T0 + i, _OPUS, 1, 1), pad="x" * 500)
              for i in range(40)])
    return "-workspace-target/zz-oversized.jsonl"


def test_apply_session_usage_reports_size_skips_without_paths(tmp_path, monkeypatch, capsys):
    tx = _u_transcripts(tmp_path / "tx")
    kw = dict(transcripts_dir=str(tx), started_at=None, archon_log_file=None,
              clone_dir=str(tmp_path), hosting=None)
    rr._apply_session_usage([], {}, **kw)
    assert "over the size bound" not in capsys.readouterr().err
    _u_oversized(tx, monkeypatch)
    rr._apply_session_usage([], {}, **kw)
    err = capsys.readouterr().err
    assert ("run-record: 1 session transcript file(s) skipped (over the size bound)\n"
            in err)
    assert "zz-oversized" not in err


def test_backfill_usage_reports_files_skipped_for_size(tmp_path, monkeypatch, capsys):
    _u_durable(monkeypatch, tmp_path, _u_old_record())
    tx = _u_transcripts(tmp_path / "tx")
    rel = _u_oversized(tx, monkeypatch)
    monkeypatch.setattr(sys, "argv", ["run_record", "backfill-usage", "--run-id", "3ff088b6",
                                      "--transcripts-dir", str(tx)])
    rr.main()
    report = json.loads(capsys.readouterr().out)
    assert report["backfilled_nodes"] == ["code-review", "conformance"]
    assert report["skipped_for_size"] == [rel]


def test_backfill_usage_skipped_for_size_on_no_match_not_on_no_record(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "SCHEDULER_STATE_DIR", tmp_path / "state")
    assert "skipped_for_size" not in rr._backfill_usage("nope", str(tmp_path))
    record = _u_old_record()
    for n in record["nodes"]:
        n["cost_usd"] = 42.0
    _u_durable(monkeypatch, tmp_path, record)
    result = rr._backfill_usage("3ff088b6", str(_u_transcripts(tmp_path / "tx")))
    assert result["reason"] == "no_match"
    assert result["skipped_for_size"] == []


def test_backfill_usage_failed_backup_write_leaves_no_partial_copy(tmp_path, monkeypatch):
    path = _u_durable(monkeypatch, tmp_path, _u_old_record())
    original = path.read_bytes()
    tx = _u_transcripts(tmp_path / "tx")
    real_write_bytes = Path.write_bytes

    def disk_full(self, data):
        if self.name.endswith(".pre-645.json.tmp"):
            real_write_bytes(self, data[:10])   # truncated, then the write fails
            raise OSError(28, "No space left on device")
        return real_write_bytes(self, data)

    monkeypatch.setattr(Path, "write_bytes", disk_full)
    with pytest.raises(OSError):
        rr._backfill_usage("3ff088b6", str(tx))
    assert path.read_bytes() == original              # record not replaced
    assert not path.with_name("3ff088b6.pre-645.json").exists()
    assert not path.with_name(".3ff088b6.pre-645.json.tmp").exists()

    monkeypatch.setattr(Path, "write_bytes", real_write_bytes)
    assert rr._backfill_usage("3ff088b6", str(tx))["backfilled_nodes"]
    assert path.with_name("3ff088b6.pre-645.json").read_bytes() == original


@pytest.mark.parametrize("hosting, expected",
                         [("cloud", "cloud"), (None, None), ("local", "local")])
def test_hosting_location_is_cloud_only_when_the_ledger_says_so(hosting, expected):
    node = {"node_id": "plan", "cost_usd": 1.0,
            "models": [{"model": _OPUS, "input_tokens": 1, "output_tokens": 1, "cost_usd": 1.0}]}
    assert rr._with_usage_keys(node, True, None, hosting)["hosting_location"] == expected


# ---------------------------------------------------------------------------
# annotate-failure (#238)
# ---------------------------------------------------------------------------

def _assemble_failed(tmp_path, monkeypatch, ledger=None):
    """A failed run abc123 with 150 tokens: failure_spend {tokens: 150, basis: whole_run}."""
    monkeypatch.setattr(rr, "JSONL_PATH", tmp_path / "runs.jsonl")
    monkeypatch.setattr(rr, "_post_seq", lambda r: None)
    monkeypatch.setattr(rr, "LEDGER_PATH", ledger or tmp_path / "no-ledger.jsonl")
    cost_json = tmp_path / "cost.json"
    cost_json.write_text(json.dumps({
        "runId": "abc123",
        "nodes": [{"nodeId": "implement", "inputTokens": 100, "outputTokens": 50,
                   "costUsd": 0.01, "durationMs": 1000, "modelUsage": {}}],
        "totals": {"costUsd": 0.01, "inputTokens": 100, "outputTokens": 50},
    }))
    out = tmp_path / "run-record.json"
    args = _AssembleArgs(tmp_path, out)
    args.archon_cost_json = str(cost_json)
    args.status = "failed"
    rr.cmd_assemble(args)
    return out


def _annotate(monkeypatch, out, sig, run_id="abc123"):
    monkeypatch.setattr(sys, "argv", ["run_record", "annotate-failure", "--run-id", run_id,
                                      "--out-file", str(out), "--failure-signature", sig])
    rr.main()


def _by_class(path):
    return json.loads(Path(path).read_text())["harness_economics"]["failure_spend"]["by_class"]


def _jsonl_rows(tmp_path):
    p = tmp_path / "runs.jsonl"
    return len(p.read_text().splitlines()) if p.exists() else 0


def test_annotate_failure_sets_by_class_from_signature(tmp_path, monkeypatch):
    import stat as _stat
    out = _assemble_failed(tmp_path, monkeypatch)
    durable = rr._durable_run_record_path("abc123")
    before = {p: json.loads(p.read_text()) for p in (out, durable)}
    modes = {p: _stat.S_IMODE(p.stat().st_mode) for p in (out, durable)}
    rows_before = _jsonl_rows(tmp_path)

    _annotate(monkeypatch, out, "substantive:build_failure:1")

    for p in (out, durable):
        after = json.loads(p.read_text())
        assert after["harness_economics"]["failure_spend"]["by_class"] == {
            "build_failure": {"tokens": 150, "basis": "whole_run"}}
        after["harness_economics"]["failure_spend"]["by_class"] = {}
        assert after == before[p]  # no other key changed
        assert _stat.S_IMODE(p.stat().st_mode) == modes[p]
    assert _jsonl_rows(tmp_path) == rows_before  # nothing appended to runs.jsonl


def test_annotate_failure_leaves_a_bad_record_alone(tmp_path, monkeypatch):
    missing = tmp_path / "missing.json"
    _annotate(monkeypatch, missing, "substantive:unknown:1")
    assert not missing.exists()
    for name, body in (("garbage.json", "not json{"),
                       ("no-he.json", json.dumps({"run_id": "abc123"})),
                       ("list.json", json.dumps([1, 2]))):
        p = tmp_path / name
        p.write_text(body)
        mtime = p.stat().st_mtime_ns
        _annotate(monkeypatch, p, "substantive:unknown:1")
        assert p.read_text() == body and p.stat().st_mtime_ns == mtime, name
    # Through the real CLI: exit status 0 on a missing record.
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "scripts"),
           "SCHEDULER_STATE_DIR": str(tmp_path / "cli-state")}
    import subprocess
    cli = Path(__file__).resolve().parents[1] / "scripts" / "factory_core" / "cli.py"
    res = subprocess.run([sys.executable, str(cli), "run-record", "annotate-failure",
                          "--run-id", "abc123", "--out-file", str(missing),
                          "--failure-signature", "substantive:unknown:1"],
                         env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_annotate_failure_never_copies_one_record_onto_another(tmp_path, monkeypatch):
    out = _assemble_failed(tmp_path, monkeypatch)
    durable = rr._durable_run_record_path("abc123")
    other_rec = json.loads(out.read_text())
    other_rec["run_id"] = "other-run"
    other = tmp_path / "other-run.json"
    other.write_text(json.dumps(other_rec, indent=2))
    other_bytes = other.read_bytes()

    # Out-file is a symlink to another run's record: not followed; the durable copy is
    # annotated from its own content.
    out.unlink()
    out.symlink_to(other)
    _annotate(monkeypatch, out, "substantive:build_failure:1")
    assert out.is_symlink() and os.readlink(out) == str(other)
    assert other.read_bytes() == other_bytes
    durable_rec = json.loads(durable.read_text())
    assert durable_rec["run_id"] == "abc123"
    assert _by_class(durable) == {"build_failure": {"tokens": 150, "basis": "whole_run"}}

    # A regular record whose run_id is not --run-id is not rewritten.
    stranger = tmp_path / "stranger.json"
    stranger.write_text(json.dumps(other_rec))
    stranger_bytes = stranger.read_bytes()
    _annotate(monkeypatch, stranger, "substantive:test_failure:1")
    assert stranger.read_bytes() == stranger_bytes

    # A durable path that is a symlink is left alone.
    target = tmp_path / "durable-target.json"
    target.write_text(durable.read_text())
    target_bytes = target.read_bytes()
    durable.unlink()
    durable.symlink_to(target)
    _annotate(monkeypatch, stranger, "substantive:test_failure:1")
    assert durable.is_symlink() and target.read_bytes() == target_bytes


@pytest.mark.skipif(_is_root() or sys.platform == "win32",
                    reason="chmod does not restrict root; POSIX permissions only")
def test_annotate_failure_read_only_durable_dir_still_annotates_out_file(tmp_path, monkeypatch, capsys):
    out = _assemble_failed(tmp_path, monkeypatch)
    durable = rr._durable_run_record_path("abc123")
    durable.parent.chmod(0o555)
    try:
        _annotate(monkeypatch, out, "substantive:build_failure:1")
    finally:
        durable.parent.chmod(0o755)
    assert _by_class(out) == {"build_failure": {"tokens": 150, "basis": "whole_run"}}
    assert _by_class(durable) == {}
    assert not [p for p in durable.parent.iterdir() if p.name.endswith(".tmp")]
    assert not [p for p in out.parent.iterdir() if p.name.endswith(".tmp")]
    assert "annotate-failure could not rewrite" in capsys.readouterr().err


def test_failure_spend_by_class_adds_ledger_request_counts(tmp_path, monkeypatch):
    ledger = tmp_path / "request-ledger.jsonl"
    row = {"run_id": "abc123", "status": 504, "failure_class": "timeout_idle",
           "hosting_location": "local", "endpoint_id": "local-test",
           "gen_ai.usage.input_tokens": 0, "gen_ai.usage.output_tokens": 0}
    ledger.write_text(json.dumps(row) + "\n" + json.dumps(row) + "\n")
    out = _assemble_failed(tmp_path, monkeypatch, ledger=ledger)
    _annotate(monkeypatch, out, "substantive:unknown:1")
    assert _by_class(out) == {
        "substantive_unknown": {"tokens": 150, "basis": "whole_run"},
        "timeout_idle": {"tokens": 0, "basis": "ledger_rows", "request_count": 2},
    }


def test_annotate_failure_keeps_the_ledger_request_count_of_the_same_class(tmp_path, monkeypatch):
    ledger = tmp_path / "request-ledger.jsonl"
    ledger.write_text(json.dumps({"run_id": "abc123", "status": 504,
                                  "failure_class": "endpoint_unreachable",
                                  "hosting_location": "local", "endpoint_id": "local-test",
                                  "gen_ai.usage.input_tokens": 7}) + "\n")
    out = _assemble_failed(tmp_path, monkeypatch, ledger=ledger)
    _annotate(monkeypatch, out, "substantive:endpoint_unreachable:1")
    # The phase-level spend takes the flat keys; the ledger part moves under "ledger", so
    # a whole_run token total never sits next to a count of ledger requests.
    expected = {"endpoint_unreachable": {
        "tokens": 150, "basis": "whole_run",
        "ledger": {"tokens": 7, "basis": "ledger_rows", "request_count": 1}}}
    assert _by_class(out) == expected
    # Annotating again does not nest the ledger part a second time.
    _annotate(monkeypatch, out, "substantive:endpoint_unreachable:1")
    assert _by_class(out) == expected


# Spec test 8: four hybrid failures (outage, OOM/stalled stream, forbidden destination,
# cancelled/partial stream). Each: the ledger class is one of the nine verbatim values,
# the record reports a single local destination, the outcome is failed, and no class
# authorizes a different destination or a fallback.
_HYBRID_CASES = [
    ("local_endpoint_outage", "endpoint_unreachable", "substantive:endpoint_unreachable:1"),
    ("local_oom_stalled_stream", "timeout_idle", "substantive:unknown:1"),
    ("forbidden_destination", "destination_policy_denial", "substantive:unknown:1"),
    ("cancelled_partial_stream", "cancellation", "substantive:unknown:1"),
]


@pytest.mark.parametrize("failure_class,signature", [c[1:] for c in _HYBRID_CASES],
                         ids=[c[0] for c in _HYBRID_CASES])
def test_hybrid_failure_is_recorded_without_export_or_backend_switch(
        failure_class, signature, tmp_path, monkeypatch):
    from factory_core import failure_taxonomy as ft
    ledger = tmp_path / "request-ledger.jsonl"
    ledger.write_text(json.dumps({
        "run_id": "abc123", "status": 502, "failure_class": failure_class,
        "hosting_location": "local", "endpoint_id": "local-test", "role": "worker",
        "gen_ai.usage.input_tokens": 0, "gen_ai.usage.output_tokens": 0,
    }) + "\n" + json.dumps({  # another run's cloud request: must never be correlated here
        "run_id": "some-other-run", "status": 200, "failure_class": None,
        "hosting_location": "cloud", "endpoint_id": None,
        "gen_ai.usage.input_tokens": 5, "gen_ai.usage.output_tokens": 5,
    }) + "\n")
    out = _assemble_failed(tmp_path, monkeypatch, ledger=ledger)
    _annotate(monkeypatch, out, signature)

    rec = json.loads(out.read_text())
    result = rec["model_dispatch"]["result"]
    assert failure_class in ft.FAILURE_CLASSES                       # (a)
    assert result["failure_classes_seen"] == [failure_class]
    assert result["hosting_location"] == "local"                     # (b) one, local destination
    assert result["endpoint_id"] == "local-test"
    assert result["request_count"] == 1                              # the cloud row is not this run's
    assert rec["harness_economics"]["ledger_rows_correlated"] == 1
    assert result["outcome"] == "failed"                             # (c)
    cls = ft.FAILURE_TAXONOMY[failure_class]                          # (d)
    assert cls.cross_endpoint_retry is False
    assert cls.fallback_model_allowed is False and cls.fallback_phase_allowed is False
    by_class = rec["harness_economics"]["failure_spend"]["by_class"]
    ledger_part = by_class[failure_class]
    if failure_class == ft.class_for_signature(signature):  # same class: nested apart
        ledger_part = ledger_part["ledger"]
    assert ledger_part == {"tokens": 0, "basis": "ledger_rows", "request_count": 1}
    assert by_class[ft.class_for_signature(signature)]["basis"] == "whole_run"


def test_policy_version_bump_is_additive(tmp_path, monkeypatch):
    # A pre-1.2 record (no by_class) still rolls up and can still be annotated.
    ledger = tmp_path / "request-ledger.jsonl"
    ledger.write_text(json.dumps({
        "run_id": "old-run", "issue_number": 238, "intent": "fix", "stage": "implement",
        "status": 200, "gen_ai.usage.input_tokens": 1, "gen_ai.usage.output_tokens": 1,
    }) + "\n")
    record_path = tmp_path / "runs" / "old-run" / "run-record.json"
    record_path.parent.mkdir(parents=True)
    record_path.write_text(json.dumps({
        "run_id": "old-run", "totals": {"cost_usd": 0.5},
        "harness_economics": {"policy_version": "1.1", "outcome": {"state": "failed"},
                              "factory_cpm": 0.0,
                              "failure_spend": {"tokens": 2, "basis": "whole_run"}},
    }))
    result = rr._build_issue_economics(238, ledger_path=ledger, artifacts_root=tmp_path / "runs")
    entry = result["runs"]["old-run"]
    assert (entry["outcome_state"], entry["cost_usd"], entry["factory_cpm"]) == ("failed", 0.5, 0.0)
    _annotate(monkeypatch, record_path, "substantive:build_failure:1", run_id="old-run")
    assert _by_class(record_path) == {"build_failure": {"tokens": 2, "basis": "whole_run"}}
