"""Shape factory run data for runs.sh. Read-only; stdin in, text out.

  python run_summary.py records   # stdin: one run-record JSON per line
  python run_summary.py nodes     # stdin: raw `docker logs` of a run container
  python run_summary.py transcripts <dir>   # token use per copied transcript (incl. subagents)
"""
import json
import re
import sys


def records() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        nodes = d.get("nodes") or []
        cost = sum((n.get("cost_usd") or 0) for n in nodes)
        ms = sum((n.get("duration_ms") or 0) for n in nodes)
        hot = sorted(nodes, key=lambda n: -(n.get("cost_usd") or 0))[:3]
        hot_s = ", ".join("%s=$%.2f" % (n.get("node_id"), n.get("cost_usd") or 0) for n in hot)
        print(
            "#%-5s %-9s %-10s %-16s %5.1fmin $%6.2f nodes=%-2d run=%s  %s"
            % (
                d.get("issue_number"),
                d.get("intent", "?"),
                d.get("status", "?"),
                str(d.get("started_at", ""))[:16],
                ms / 60000,
                cost,
                len(nodes),
                str(d.get("run_id", ""))[:8],
                hot_s,
            )
        )


def nodes() -> None:
    wanted = re.compile(
        r"dag_node_(started|completed|failed)|side_effect_level=|side-effect guard:"
        r"|rate_limit_event|dag_workflow_finished"
    )
    for line in sys.stdin:
        if not wanted.search(line):
            continue
        # archon logs a rate_limit_event with status "allowed" on every call; only the
        # rejected/paused ones are events (the "allowed" flood hid the node lines).
        if "rate_limit_event" in line and '"status":"allowed"' in line.replace(" ", ""):
            continue
        m = re.search(r"\{.*\}", line)
        d = None
        if m:
            try:
                d = json.loads(m.group(0))
            except json.JSONDecodeError:
                d = None
        if d and "nodeId" in d:
            print("%-19s %-22s %s" % (str(d.get("time", ""))[:19], str(d.get("msg", ""))[:22], d.get("nodeId", "")))
        else:
            print(line.strip()[:160])


def transcripts() -> None:
    """Token use per transcript file under argv[2], subagents included, so a node's cost can
    be split between its phase agent and the reviewers it spawned. Tokens, not dollars:
    prices change, and the model id is printed beside them."""
    import os
    root = sys.argv[2]
    rows = []
    for dirpath, _, files in os.walk(root):
        for name in files:
            if not name.endswith(".jsonl"):
                continue
            path = os.path.join(dirpath, name)
            seen, models, label = set(), set(), ""
            t = {"turns": 0, "in": 0, "cw": 0, "cr": 0, "out": 0}
            with open(path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        o = json.loads(line)
                    except ValueError:
                        continue
                    if not label and o.get("type") == "user":
                        c = (o.get("message") or {}).get("content")
                        if isinstance(c, list):
                            c = next((b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text"), "")
                        label = re.sub(r"\s+", " ", str(c or "")).replace("---", "").strip()[:60]
                    if o.get("type") != "assistant":
                        continue
                    m = o.get("message") or {}
                    if m.get("id") in seen:
                        continue
                    seen.add(m.get("id"))
                    u = m.get("usage") or {}
                    models.add(m.get("model") or "?")
                    t["turns"] += 1
                    t["in"] += u.get("input_tokens", 0)
                    t["cw"] += u.get("cache_creation_input_tokens", 0)
                    t["cr"] += u.get("cache_read_input_tokens", 0)
                    t["out"] += u.get("output_tokens", 0)
            kind = "sub " if os.sep + "subagents" + os.sep in path or "/subagents/" in path else "main"
            rows.append((t["cr"] + t["cw"], kind, ",".join(sorted(models)), t, label))
    print("%-4s %-24s %5s %9s %9s %8s  %s" % ("kind", "model", "turns", "cacheRd", "cacheWr", "out", "first prompt"))
    for _, kind, model, t, label in sorted(rows, key=lambda r: -r[0]):
        print("%-4s %-24s %5d %8.2fM %8.2fM %7.1fk  %s" % (
            kind, model[:24], t["turns"], t["cr"] / 1e6, t["cw"] / 1e6, t["out"] / 1e3, label))


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "records"
    {"records": records, "nodes": nodes, "transcripts": transcripts}[mode]()
