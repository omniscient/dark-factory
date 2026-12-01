# Audit the `commands/*.md` line citations locked at seed by #662 — Implementation Plan

**Issue:** #666

**Goal:** Every `commands/*.md` line citation in `docs/configuration.md`, `docs/features.md`
and `docs/run-lifecycle.md` has been read against the sentence it supports, then accepted,
corrected or dropped. Every bare continuation span (`` `:N-M` ``) that continues a
`commands/*.md` file becomes a full citation the lock covers. `docs/.citation-lock.yaml`
ends with zero `seeded: true` entries.

**Architecture:** This is docs and lock only, with no code change. The audit itself was done
while writing this plan, against `origin/main` at **c7ebf5b**. Its result is the
[audit table](#audit-table): one row per citation part or bare span, giving the claimed
thing, the text actually at the cited lines, and the action. The implement phase:

1. confirms the baseline has not drifted (Task 0);
2. applies the table's doc edits in seven small batches, in the spec's fixed doc order
   (configuration → features → run-lifecycle). Each batch:
   - applies its doc edits through an idempotent helper;
   - runs `--accept` for every audited citation in the batch;
   - runs `--rederive` (no `--base`) once on the doc, to delete the orphaned entries of
     corrected and dropped citations;
   - runs the full checker, which must pass;
   - commits, then pushes best-effort;
3. runs the final gates (Task 8).

The parent session is the only writer of the docs and the lock (spec requirement 5). The
lock changes only through `--accept` and `--rederive` (requirement 7).

**Dry-run verified:** every bash block under [Tasks](#tasks) was executed end to end on a
scratch copy of c7ebf5b. The only substitutions were the ones a scratch repo forces: no
`origin`, so pushes warn, and its root commit stands in for the merge-base. Every
"Expected" output below is that run's actual output.

**Tech Stack:** `scripts/docs_refs_check.py` (`--accept DOC CITATION`, `--rederive DOC…`, plain check), git, Python 3 + PyYAML (already a CI dependency).

---

## Re-derived counts (spec: "re-derive rather than assume")

| | Issue (4e2b1bf) | This plan (c7ebf5b) |
|---|---|---|
| Seeded lock entries | 80 (30 / 28 / 22) | **80** (configuration 31 / features 28 / run-lifecycle 21) |
| Citation parts behind them | 84 | **84** (34 / 28 / 22). Comma chains and duplicate spans share entries |
| Bare spans continuing a `commands/*.md` file | 31 (features 8, run-lifecycle 23) | **72** (features **19**, run-lifecycle **53**) |

The issue's 31 were the obvious ones: the features pairs, plus the four §5 subsections of
run-lifecycle. The acceptance criterion is "no colon-prefixed bare span in the three docs
follows a `commands/*.md` citation", so every such span is in scope. The 41 extra spans are:

- features rows 103/104/108 (rubric lookup pairs), row 105 `:441`/`:482`, and row 130
  ("refine `:85`, plan `:80`, implement `:67` of the respective command");
- run-lifecycle §6 D2, D2.5, D3 and D4, plus findings 11 and 12 (30 spans).

For every span, the continued file was established with certainty. Either the subsection or
step names the command, or the other candidate (the nearest preceding backtick path) is
shorter than the cited line. For example, `scripts/dedupe_oos.py` has 140 lines,
`scripts/code_review_payload.py` 213, `scripts/quote_dialogue.py` 45, and the rubric prompts
96–107. **So no bare span is removed.** All other bare spans in the three docs continue
`scheduler.sh`, `entrypoint.sh`, `workflow:`/`workflows/archon-dark-factory.yaml` or a
script, and are untouched (spec requirement 2).

## Outcome summary

| Action | Count |
|---|---|
| Locked citation part accepted as-is | 66 |
| Locked citation part corrected | 15 (incl. 3 pair heads merged into their pair's corrected range) |
| Locked citation part widened (non-unique single line, requirement 3) | 1 (`configuration.md:501` → `conformance.md:78-79`) |
| Locked citation part **line dropped** (path-only) | **2** (`run-lifecycle.md:1355`, `:1366`, the pre-#551 asides; requirement 4) |
| Bare span rewritten as a full citation: content already correct | 41 |
| Bare span rewritten as a full citation: range corrected | 31 |
| Bare span removed | **0** |

Lock after the PR: 141 entries, 0 seeded (80 − 18 removed + 79 added). The 79 added keys
are listed in Task 8 step 3 (requirement 11).

Judgement calls (each recorded in its row; reviewers may want to look at these first):

- **B1/C1**: `features.md:56` "Its PR path **writes** `ABOVE_CEILING_KEYWORDS`". The write
  block is `ceiling-revisit.md:104-109`; the old pair `:88`-`:105` ended inside it.
- **C8**: step 5a is taken to run through its indented trailing note (`:313-341`, not `:337`).
- **F1/F16**: "`enabled` false → SKIPPED" points at the check (`:60-62` / `:53-55`), not the
  preceding "read the config block" step.
- **B21**: the plan command has two identical `render-prompt` lines (L233 Phase 3, L308
  Phase 3.5). Blame (6968a40) shows the architect call was meant, so the citation is widened
  to the unique `:233-234`.
- **F29/F30**: `run-lifecycle.md:1440` named `EXCISED_COUNT` then `SPILLOVER_TICKETS`, but
  cited them in the reverse order. The rewrite puts each citation after its name.
- Multi-line, non-unique ranges are kept unwidened: `configuration.md:148`
  `conformance.md:76-78` and `:610-612,699-701,762-764` are the same 3-line shadow-pin block
  at 4 deliberate sites, uniq=4. Requirement 3 covers single-line citations only. Each part
  holds its content, so the check still verifies it; only a future relocation of those parts
  needs `--rederive --base`.

## File Structure

| File | Change |
|---|---|
| `docs/configuration.md` | 4 citation edits (Task 1) |
| `docs/features.md` | 20 edits: 9 locked-citation corrections/merges, 11 bare-span rewrites (Tasks 2–3) |
| `docs/run-lifecycle.md` | 57 edits: 5 locked-citation corrections/drops, 52 bare-span rewrites (Tasks 4–7) |
| `docs/.citation-lock.yaml` | Written **only** by `--accept` / `--rederive` (every task) |

Nothing else changes: no file under `commands/`, `scripts/`, `workflows/` or `.github/`.
Scratch helpers live under `/tmp/df666/`, outside the repo.

## Rules for the implement phase (baked in from spec and memory)

- **Sequential, parent-only writer.** No subagent edits a doc or calls the CLI. A read-only
  subagent may re-check a row, but the audit table already holds the result.
- **Never hand-edit `docs/.citation-lock.yaml`.** If it gets damaged, restore it with
  `git checkout -- docs/.citation-lock.yaml` and re-run the task.
- **Never `--accept` a citation that has no audit-table row,** and never run `--seed`.
  `--rederive` is run **without** `--base`, and only after the batch's accepts. It must not
  add keys (Task 8 checks this).
- **Do not write `.archon/memory/` entries in this run.** Implement Phase 5 would commit
  outside the scope fence, and `git diff --stat` must show only the four files. Record any
  lesson in `implementation.md` instead.
- **Doc impact** (implement Phase 4): this change *is* the doc update. Write
  `doc-impact.md` with `UPDATED` for the three docs, and
  `OVERALL: UPDATED — citation audit only, no behavior change`.
- **The PR body is generated by the `push-and-pr` node,** which this ticket may not change
  (scope fence). So the issue's "PR body lists every dropped citation and every removed
  bare span" list is put in three places, ready to paste: the last commit's message body,
  `implementation.md` (top), and an issue comment (Task 8 step 7). Reservation: an operator
  copies it into the PR description at review.
- **Scope check excludes factory artifacts.** `setup-branch` copies this plan and the spec
  onto the feat branch (memory [PATTERN], #387), so the `git diff --stat` acceptance check
  excludes `docs/superpowers/` and `docs/archive/`.

---

## Audit table

Line numbers refer to c7ebf5b. The columns are:

- "Claimed thing": what the doc sentence says is at the cited lines.
- "Text found": the first meaningful line at the *originally* cited lines.
- "Final citation": the exact backtick text after the change.

Blame evidence for every correction uses the real repo:
`git blame -L N,N origin/main -- <doc>`, then `git show <sha>:<target>`.

### A. `docs/configuration.md` (34 parts, 31 seeded keys)

| # | Doc line | Citation (as written) | Claimed thing | Text found at cited lines | Action | Final citation |
|---|---|---|---|---|---|---|
| A1 | 128 | `commands/dark-factory-refine.md:242` | `SPEC_GRACE=` read of `direct_to_pr.spec_grace_minutes` | `SPEC_GRACE=$(python3 -c "import yaml; … .get('spec_grace_minutes',30))"` | accepted | `commands/dark-factory-refine.md:242` |
| A2 | 129 | `commands/dark-factory-plan.md:424` | `PLAN_GRACE=` read of `direct_to_pr.plan_grace_minutes` | `PLAN_GRACE=$(python3 -c "import yaml; … .get('plan_grace_minutes',30))"` | accepted | `commands/dark-factory-plan.md:424` |
| A3 | 131 | `commands/dark-factory-refine.md:241` | hardcoded `direct-to-pr` label check | `--json labels --jq '.labels[].name' \| grep -q "direct-to-pr" …` | accepted | `commands/dark-factory-refine.md:241` |
| A4 | 132 | `commands/dark-factory-plan.md:423` | hardcoded `direct-to-pr` label check | `--json labels --jq '.labels[].name' \| grep -q "direct-to-pr" …` | accepted | `commands/dark-factory-plan.md:423` |
| A5 | 142 | `commands/dark-factory-conformance.md:60` | `conformance.enabled` false-check | ``2. If `conformance.enabled` is `false`:`` | accepted | `commands/dark-factory-conformance.md:60` |
| A6 | 142 | `commands/dark-factory-plan.md:261` | Phase 3.5 `conformance.enabled` skip line | `3. Repeat until approved (max 3 cycles)` | corrected to `:277`: the only `conformance.enabled` skip line is L277. Blame 6968a40: L261 held it, so this is drift (+16 from d9f118a) | `commands/dark-factory-plan.md:277` |
| A7 | 143 | `commands/dark-factory-conformance.md:68` | `MAX_CYCLES` ← `conformance.max_reconcile_cycles` | ``6. Extract `MAX_CYCLES` from `conformance.max_reconcile_cycles` …`` | accepted | `commands/dark-factory-conformance.md:68` |
| A8 | 143 | `commands/dark-factory-plan.md:266` | `MAX_CYCLES` ← `conformance.max_reconcile_cycles` | ``(`$PLAN_FILE`, under `docs/superpowers/plan-drafts/`)`` | corrected to `:282`: found only at L282. Blame 6968a40: drift +16 | `commands/dark-factory-plan.md:282` |
| A9 | 144 | `commands/dark-factory-conformance.md:69` | `BLOCK_ON_MATERIAL` ← `conformance.block_on_material` | ``7. Extract `BLOCK_ON_MATERIAL` …`` | accepted | `commands/dark-factory-conformance.md:69` |
| A10 | 145 | `commands/dark-factory-conformance.md:70` | `SCOPE_ENFORCEMENT` ← `conformance.scope_enforcement` | ``8. Extract `SCOPE_ENFORCEMENT` …`` | accepted | `commands/dark-factory-conformance.md:70` |
| A11 | 146 | `commands/dark-factory-conformance.md:71` | `EXCISE_OOS` ← `conformance.excise_out_of_scope` | ``9. Extract `EXCISE_OOS` …`` | accepted | `commands/dark-factory-conformance.md:71` |
| A12 | 147 | `commands/dark-factory-conformance.md:72` | `BACKLOG_LABEL` ← `conformance.backlog_label` | ``10. Extract `BACKLOG_LABEL` …`` | accepted | `commands/dark-factory-conformance.md:72` |
| A13 | 148 | `commands/dark-factory-conformance.md:76-78` | Phase 1 shadow-pin block (`ROOT=` / `SHADOW_MODEL_DEFAULT=` / `SHADOW_MODEL_PIN=`) | `ROOT=$(git rev-parse --show-toplevel 2>/dev/null)` | accepted (multi-line, uniq=4: deliberate multi-site block, see summary) | `commands/dark-factory-conformance.md:76-78` |
| A14 | 148 | `commands/dark-factory-plan.md:274-276` | plan step 4a shadow-pin block | `## Phase 3.5: CONFORMANCE REVIEW` / blank / ``Read the `conformance` block…`` | corrected to `:290-292`: block found only at L290-292 (uniq=1). At 6968a40, L274-276 held it; d9f118a then added 16 lines above, so this is drift | `commands/dark-factory-plan.md:290-292` |
| A15 | 148 | `commands/dark-factory-conformance.md:610-612` (part 1 of chain) | shadow-pin re-resolution before PASS shadow post | `ROOT=$(git rev-parse --show-toplevel 2>/dev/null)` | accepted (uniq=4, multi-line) | `commands/dark-factory-conformance.md:610-612,699-701,762-764` |
| A16 | 148 | `…:699-701` (part 2) | re-resolution before BLOCKED shadow post | `ROOT=$(git rev-parse --show-toplevel 2>/dev/null)` | accepted (uniq=4, multi-line) | (same chain) |
| A17 | 148 | `…:762-764` (part 3) | re-resolution before the third shadow guard | `ROOT=$(git rev-parse --show-toplevel 2>/dev/null)` | accepted (uniq=4, multi-line) | (same chain) |
| A18 | 149 | `commands/dark-factory-code-review.md:53` | `code_review.enabled` false-check | ``2. If `code_review.enabled` is `false`:`` | accepted | `commands/dark-factory-code-review.md:53` |
| A19 | 150 | `commands/dark-factory-code-review.md:57` | `BLOCK_THRESHOLD` ← `code_review.block_threshold` | ``4. Extract `BLOCK_THRESHOLD` …`` | accepted | `commands/dark-factory-code-review.md:57` |
| A20 | 151 | `commands/dark-factory-code-review.md:58` | `FAIL_OPEN` ← `code_review.fail_open` | ``5. Extract `FAIL_OPEN` …`` | accepted | `commands/dark-factory-code-review.md:58` |
| A21 | 152 | `commands/dark-factory-code-review.md:59` | `MAX_FINDINGS` ← `code_review.max_findings` | ``6. Extract `MAX_FINDINGS` …`` | accepted | `commands/dark-factory-code-review.md:59` |
| A22 | 153 | `commands/dark-factory-code-review.md:60-64` | `SEVERITY_ORDER_CSV` step with its `yq` read | ``7. Extract `SEVERITY_ORDER_CSV` from `code_review.severity_order` …`` | accepted | `commands/dark-factory-code-review.md:60-64` |
| A23 | 164 | `commands/dark-factory-docs-conformance.md:68` (part 1) | `DOCS_ENABLED`/`DOCS_MODE` read | `read -r DOCS_ENABLED DOCS_MODE < <(python3 … docs-conformance-config …` | accepted | `commands/dark-factory-docs-conformance.md:68,72-75` |
| A24 | 164 | `…:72-75` (part 2) | step 1: `DOCS_ENABLED=false` → SKIPPED | ``1. If `DOCS_ENABLED` is `false`, write the SKIPPED verdict and exit `0` …`` | accepted | (same chain) |
| A25 | 165 | `commands/dark-factory-docs-conformance.md:68` (part 1) | `DOCS_MODE` read | `read -r DOCS_ENABLED DOCS_MODE < <(…` | accepted | `commands/dark-factory-docs-conformance.md:68,213` |
| A26 | 165 | `…:213` (part 2) | Phase 4 `DOCS_MODE` re-read | `read -r _EN DOCS_MODE < <(python3 … docs-conformance-config …` | accepted | (same chain) |
| A27 | 304 | `commands/dark-factory-conformance.md:209` | `token-opt-caps.env` source | `[ -f "$ARTIFACTS_DIR/token-opt-caps.env" ] && . "$ARTIFACTS_DIR/token-opt-caps.env"…` | accepted | `commands/dark-factory-conformance.md:209` |
| A28 | 305 | `commands/dark-factory-docs-conformance.md:97` | `token-opt-caps.env` source | `[ -f "$ARTIFACTS_DIR/token-opt-caps.env" ] && . …` | accepted | `commands/dark-factory-docs-conformance.md:97` |
| A29 | 305 | `commands/dark-factory-code-review.md:110` | `token-opt-caps.env` source | `[ -f "$ARTIFACTS_DIR/token-opt-caps.env" ] && . …` | accepted | `commands/dark-factory-code-review.md:110` |
| A30 | 501 | `commands/dark-factory-conformance.md:78` | `CONFORMANCE_SHADOW_MODEL` env read (`SHADOW_MODEL_PIN=` line) | `SHADOW_MODEL_PIN="${CONFORMANCE_SHADOW_MODEL-$SHADOW_MODEL_DEFAULT}"` | widened to `:78-79`: L78 holds it, but uniq=4 (the same line is at 612/701/764) and 77-78 is still uniq=4. 78-79 (with the closing fence) is uniq=1 | `commands/dark-factory-conformance.md:78-79` |
| A31 | 791 | `commands/dark-factory-refine.md:241` | `direct-to-pr` literal | `… grep -q "direct-to-pr" …` | accepted (same key as A3) | `commands/dark-factory-refine.md:241` |
| A32 | 791 | `commands/dark-factory-plan.md:423` | `direct-to-pr` literal | `… grep -q "direct-to-pr" …` | accepted (same key as A4) | `commands/dark-factory-plan.md:423` |
| A33 | 803 | `commands/ceiling-revisit.md:95` | hardcoded keyword fallback | `CURRENT="migration\|migrate\|performance\|perf\|architectur\|refactor"` | accepted | `commands/ceiling-revisit.md:95` |
| A34 | 843 | `commands/ceiling-revisit.md:88-108` | read and write of `ABOVE_CEILING_KEYWORDS` in `.archon/.env` | `# Read effective ABOVE_CEILING_KEYWORDS from .archon/.env when the target` | accepted (L88 read … L108 write; the closing `fi` at L109 is omitted, which the range rule tolerates) | `commands/ceiling-revisit.md:88-108` |

### B. `docs/features.md`, locked citations (28 parts, 28 seeded keys)

| # | Doc line | Citation (as written) | Claimed thing | Text found at cited lines | Action | Final citation |
|---|---|---|---|---|---|---|
| B1 | 56 | `commands/ceiling-revisit.md:88` (head of `` `…:88`-`:105` ``) | PR path that **writes** `ABOVE_CEILING_KEYWORDS` into `.archon/.env` | `# Read effective ABOVE_CEILING_KEYWORDS from .archon/.env…` | corrected to `:104-109`, merged with C1: the write block (`# Write .archon/.env` … `fi`) appears only at L104-109; the pair never reached the `sed -i`/`echo >>` writes. Blame 65d0ea8: same lines, so the pair never covered the write | `commands/ceiling-revisit.md:104-109` |
| B2 | 88 | `commands/dark-factory-validate.md:141` (head of `` `…:141`-`:153` ``) | the `backend/` + `frontend/` check sections | `### Backend validation (always run)` | corrected to `:141-151`, merged with C2: the head is right, but the end `:153` is the next (Endpoint) heading | `commands/dark-factory-validate.md:141-151` |
| B3 | 105 | `dark-factory-refine.md:171` | `oos_excise.sh` call | `OOS_FILES=$(bash "${REPO_ROOT}/dark-factory/scripts/oos_excise.sh" … refine)` | accepted | `dark-factory-refine.md:171` |
| B4 | 105 | `dark-factory-plan.md:466` | `oos_excise.sh` call | `OOS_FILES=$(bash "${REPO_ROOT}/dark-factory/scripts/oos_excise.sh" … plan)` | accepted | `dark-factory-plan.md:466` |
| B5 | 106 | `commands/dark-factory-conformance.md:181` | `fmt_hunk_filter.py` call | `# Run the hunk filter; on script error fall back to raw diff (fail-open)` | corrected to `:182`: the call appears only at L182 (L185 is an echo). Blame f8a9c67: L181 held the call, so this is drift | `commands/dark-factory-conformance.md:182` |
| B6 | 107 | `commands/dark-factory-conformance.md:313` (head of `` `…:313`-`:336` ``) | step 5a, the non-gating shadow spawn | `5a. If $SHADOW_MODEL_PIN is non-empty, spawn a second, non-gating subagent` | corrected to `:313-341`, merged with C8 (head correct, pair end short) | `commands/dark-factory-conformance.md:313-341` |
| B7 | 111 | `dark-factory-conformance.md:602` | `emit_verdict` call (PASS) | `emit_verdict "conformance" "PASS" "${MATERIAL_COUNT:-0}" "none"` | accepted | `dark-factory-conformance.md:602` |
| B8 | 111 | `dark-factory-docs-conformance.md:237` | `emit_verdict` call | `emit_verdict "docs-conformance" "$STATUS" "$COUNT" "$SEV"` | accepted | `dark-factory-docs-conformance.md:237` |
| B9 | 127 | `dark-factory-conformance.md:208` | caps consumer: sources `token-opt-caps.env` | `RANK_IN=$(mktemp /tmp/rank_in_XXXXXX.txt)` | corrected to `:209`: the only caps source is L209. Blame dc0cb39: L208 held it, so this is drift | `dark-factory-conformance.md:209` |
| B10 | 127 | `dark-factory-docs-conformance.md:97` | caps consumer | `[ -f "$ARTIFACTS_DIR/token-opt-caps.env" ] && . …` | accepted | `dark-factory-docs-conformance.md:97` |
| B11 | 127 | `dark-factory-code-review.md:110` | caps consumer | `[ -f "$ARTIFACTS_DIR/token-opt-caps.env" ] && . …` | accepted | `dark-factory-code-review.md:110` |
| B12 | 129 | `dark-factory-code-review.md:116` | `diff_rank.py` ranking call | `python3 dark-factory/scripts/diff_rank.py \  # TARGET-PATH` | accepted | `dark-factory-code-review.md:116` |
| B13 | 129 | `dark-factory-conformance.md:210` | `diff_rank.py` ranking call | `printf '%s' "$TRIAGED_DIFF" > "$RANK_IN"` | corrected to `:211`: the only `diff_rank.py` call is L211. Blame f8a9c67: L210 held it, so this is drift | `dark-factory-conformance.md:211` |
| B14 | 129 | `dark-factory-docs-conformance.md:116` | `diff_rank.py` ranking call | `python3 dark-factory/scripts/diff_rank.py \` | accepted | `dark-factory-docs-conformance.md:116` |
| B15 | 130 | `dark-factory-validate.md:101` | direct `memory_retrieve.py` call | `MEMORY_CONTEXT=$(python3 "${REPO_ROOT}/dark-factory/scripts/memory_retrieve.py" \` | accepted | `dark-factory-validate.md:101` |
| B16 | 132 | `dark-factory-refine.md:69` | "no DAG node produces the context pack" | `No DAG node currently produces context-pack.md for the refine scenario…` | accepted | `dark-factory-refine.md:69` |
| B17 | 132 | `dark-factory-plan.md:62` | "no DAG node produces the context pack" | `via steps 5-6. No DAG node currently produces context-pack.md for the plan scenario` | accepted | `dark-factory-plan.md:62` |
| B18 | 134 | `dark-factory-refine.md:204` | memory write (`memory_write.py` call) | `python3 "$MEMORY_WRITE" \` | accepted | `dark-factory-refine.md:204` |
| B19 | 134 | `dark-factory-conformance.md:669` | `write_memory_entry` call | `write_memory_entry "$TARGET" "$PATH_PREFIX" "$VIOLATION_TEXT" conformance …` | accepted | `dark-factory-conformance.md:669` |
| B20 | 134 | `dark-factory-code-review.md:288` | `write_memory_entry` call | `# Memory write: only when STATUS=BLOCKED (blocking findings confirmed)` | corrected to `:306`: the only call is L306 (L289 is a comment). Blame 6808f28: L288 never held the call | `dark-factory-code-review.md:306` |
| B21 | 144 | `dark-factory-plan.md:217` | `cli.py render-prompt` call (architect, Phase 3) | ``already populated by `load_memory_context.sh plan` and scoped to the changed file set).`` | corrected+widened to `:233-234`: blame 6968a40 shows L217 held the architect call, so this is drift. L233 alone is uniq=2 (identical to L308); 233-234 adds the `architect-prompt.md` template line and is uniq=1 | `dark-factory-plan.md:233-234` |
| B22 | 144 | `dark-factory-conformance.md:284` | `cli.py render-prompt` call | `# TARGET-PATH` | corrected to `:285`: the only call is L285. Blame 6968a40: L284 was the comment then too, so the citation never held the call | `dark-factory-conformance.md:285` |
| B23 | 144 | `dark-factory-code-review.md:181` | `cli.py render-prompt` call | `python3 dark-factory/scripts/factory_core/cli.py render-prompt \` | accepted | `dark-factory-code-review.md:181` |
| B24 | 144 | `dark-factory-refine.md:132` | `cli.py render-prompt` call | `python3 dark-factory/scripts/factory_core/cli.py render-prompt \` | accepted | `dark-factory-refine.md:132` |
| B25 | 144 | `dark-factory-docs-conformance.md:182` | `cli.py render-prompt` call | `python3 dark-factory/scripts/factory_core/cli.py render-prompt \` | accepted | `dark-factory-docs-conformance.md:182` |
| B26 | 160 | `dark-factory-docs-conformance.md:174` | clone-live RUBRIC.md lookup | `if [ -f ".claude/skills/docs-conformance/RUBRIC.md" ]; then` | accepted | `dark-factory-docs-conformance.md:174` |
| B27 | 160 | `dark-factory-conformance.md:278` | clone-live RUBRIC.md lookup | `if [ -f ".claude/skills/conformance/RUBRIC.md" ]; then` | accepted | `dark-factory-conformance.md:278` |
| B28 | 160 | `dark-factory-code-review.md:174` | clone-live RUBRIC.md lookup | `if [ -f ".claude/skills/code-review/RUBRIC.md" ]; then` | accepted | `dark-factory-code-review.md:174` |

### C. `docs/features.md`, bare continuation spans (19 spans, 14 rewrites)

| # | Doc line | Span (as written) | Continued file (certain because) | Claimed thing | Text found at cited lines | Action | Final citation |
|---|---|---|---|---|---|---|---|
| C1 | 56 | `:105` (pair end of B1) | `commands/ceiling-revisit.md`: the pair head names it | the `.archon/.env` write | L105 `if [ -f "$ENV_FILE" ] && grep -q …` (inside the write `if`) | rewritten as one span with B1 (corrected) | `commands/ceiling-revisit.md:104-109` |
| C2 | 88 | `:153` (pair end of B2) | `commands/dark-factory-validate.md`: the pair head names it | end of the frontend checks | L153 `### Endpoint validation against preview…` | rewritten with B2 (corrected: frontend section ends L151) | `commands/dark-factory-validate.md:141-151` |
| C3 | 103 | `:290`-`:293` | `commands/dark-factory-conformance.md`: both rubric files are 96 lines, so they cannot hold L290 | the `RUBRIC_FILE` clone-live/fallback `if` block | L290 `--out "$ARTIFACTS_DIR/conformance_prompt.md" \` | rewritten (corrected): the block appears only at L278-282. Blame 1237644: block at L277-281, so this is drift | `commands/dark-factory-conformance.md:278-282` |
| C4 | 104 | `:174`-`:178` | `commands/dark-factory-docs-conformance.md`: the rubric prompt is 96 lines | clone-live RUBRIC.md / fallback `if` block | `if [ -f ".claude/skills/docs-conformance/RUBRIC.md" ]; then` | rewritten (accepted) | `commands/dark-factory-docs-conformance.md:174-178` |
| C5 | 105 | `:351`-`:521` | `commands/dark-factory-conformance.md`: "Phase 3.6 of `commands/dark-factory-conformance.md`" | Phase 3.6, heading to end of phase | L351 `- If NO_SPEC=true OR BLOCK_ON_MATERIAL=false → treat as advisory…` | rewritten (corrected): `## Phase 3.6` at L360, last line L534. Blame 1237644: heading was L351, so this is drift +9 | `commands/dark-factory-conformance.md:360-534` |
| C6 | 105 | `:441` | conformance (`scripts/dedupe_oos.py` is 140 lines) | the `dedupe_oos.py` call | L441 (inside Step A, not the call) | rewritten (corrected): `DEDUPE_OUT=$(python3 …/dedupe_oos.py` is only at L450. Drift +9 since 1237644 | `commands/dark-factory-conformance.md:450` |
| C7 | 105 | `:482` | conformance (`cli.py` L482 is an unrelated argparse line) | the `cli.py board-add` call | L482 (inside the spillover loop) | rewritten (corrected): `python3 …/cli.py board-add \` is only at L491. Drift +9 | `commands/dark-factory-conformance.md:491` |
| C8 | 107 | `:336` (pair end of B6) | conformance: the pair head names it | step 5a through its end | L336 `` `$ARTIFACTS_DIR/shadow_dialogue.md` (same rule as step 5).`` | rewritten with B6 (corrected): 5a continues to L337 and its indented note at L339-341; step 6 starts at L343 | `commands/dark-factory-conformance.md:313-341` |
| C9 | 107 | `:609`-`:624` | conformance: the same-file head is in the same cell | Phase 4 shadow record/post block (non-gating, `\|\| true`) | L609 blank; L610 `ROOT=$(git rev-parse …)` | rewritten (corrected): block runs from L610 `ROOT=` to L633 `fi`, with the non-gating post at L631-632. Written at 0dbdaf5 against the same file, so it never covered the block | `commands/dark-factory-conformance.md:610-633` |
| C10 | 108 | `:174`-`:177` | `commands/dark-factory-code-review.md`: RUBRIC.md is 107 lines; `code_review_payload.py` L174-177 is unrelated | RUBRIC.md / baked-fallback `RUBRIC_FILE` block | `if [ -f ".claude/skills/code-review/RUBRIC.md" ]; then` | rewritten (accepted: both branches; the closing `fi` is omitted, which is tolerated) | `commands/dark-factory-code-review.md:174-177` |
| C11 | 111 | `:756` | conformance: the head `dark-factory-conformance.md:602` is the same file | `emit_verdict` (BLOCKED) | `emit_verdict "conformance" "BLOCKED" "${MATERIAL_COUNT:-0}" "critical"` | rewritten (accepted, uniq=1) | `dark-factory-conformance.md:756` |
| C12 | 130 | `:85` ("refine") | `commands/dark-factory-refine.md`: "of the respective command"; `load_memory_context.sh` is 35 lines | `load_memory_context.sh refine` call | `MEMORY_CONTEXT=$(bash "…/load_memory_context.sh" refine)` | rewritten (accepted, uniq=1) | `dark-factory-refine.md:85` |
| C13 | 130 | `:80` ("plan") | `commands/dark-factory-plan.md` (same reason) | `load_memory_context.sh plan` call | `ISSUE_NUM=$(jq -r '.resolved_number' "$ARTIFACTS_DIR/issue.json")` | rewritten (corrected): the call is only at L82. Blame f8a9c67: it was at L80, so this is drift | `dark-factory-plan.md:82` |
| C14 | 130 | `:67` ("implement") | `commands/dark-factory-implement.md` (same reason) | `load_memory_context.sh implement` call | `MEMORY_CONTEXT=$(bash "…/load_memory_context.sh" implement)` | rewritten (accepted, uniq=1) | `dark-factory-implement.md:67` |

### D. `docs/run-lifecycle.md`, locked citations (22 parts, 21 seeded keys)

| # | Doc line | Citation (as written) | Claimed thing | Text found at cited lines | Action | Final citation |
|---|---|---|---|---|---|---|
| D1 | 511 | `commands/ceiling-revisit.md:31-36` | Purpose: comment, optional PR, next revisit issue | `## Purpose` | accepted | `commands/ceiling-revisit.md:31-36` |
| D2 | 515 | `commands/dark-factory-refine.md:33-49` | headless execution contract | `<!-- headless-contract:begin -->` | accepted | `commands/dark-factory-refine.md:33-49` |
| D3 | 521 | `commands/dark-factory-refine.md:24-29` | skip guard | `## CRITICAL: Skip Guard` | accepted | `commands/dark-factory-refine.md:24-29` |
| D4 | 547 | `commands/dark-factory-plan.md:44-52` | SCOPE BOUNDARY (plans/ + plan-drafts/) | `## SCOPE BOUNDARY` | accepted | `commands/dark-factory-plan.md:44-52` |
| D5 | 584 | `commands/dark-factory-implement.md:44-52` | epic guard | `## CRITICAL: Epic Guard` | accepted | `commands/dark-factory-implement.md:44-52` |
| D6 | 607 | `commands/dark-factory-validate.md:44-83` | Phase 0 blast-radius gate | `## Phase 0: BLAST-RADIUS HARD GATE` | accepted | `commands/dark-factory-validate.md:44-83` |
| D7 | 680 | `commands/dark-factory-conformance.md:208` | caps-file source in the diff-ranking step | `RANK_IN=$(mktemp /tmp/rank_in_XXXXXX.txt)` | corrected to `:209` (only caps source; drift +1 since f8a9c67) | `commands/dark-factory-conformance.md:209` |
| D8 | 680 | `commands/dark-factory-code-review.md:110` | caps-file source | `[ -f "$ARTIFACTS_DIR/token-opt-caps.env" ] && . …` | accepted | `commands/dark-factory-code-review.md:110` |
| D9 | 728 | `commands/dark-factory-refine.md:100-105` | pre-flight stop: body under 20 chars | `## Phase 2: PRE-FLIGHT` | accepted | `commands/dark-factory-refine.md:100-105` |
| D10 | 729 | `commands/dark-factory-refine.md:143-147` | product owner `UNCERTAIN:` stop | ``3. If the subagent returns a response starting with `UNCERTAIN:`:`` | accepted | `commands/dark-factory-refine.md:143-147` |
| D11 | 730 | `commands/dark-factory-plan.md:238-252` | "If architect returns Issues Found" (3 cycles, then needs-discussion) | `\|\| { echo "render-prompt failed — aborting plan phase…"; exit 1; }` | corrected to `:254-268`: heading at L254, "Exit cleanly" at L268. Blame 6968a40: section was 238-252, so this is drift +16 | `commands/dark-factory-plan.md:254-268` |
| D12 | 731 | `commands/dark-factory-plan.md:352-389` | reconcile-loop stop after `MAX_CYCLES` | `8. **Reconcile loop** (only if MATERIAL):` | accepted (step 8 heading through end of the 8b stop branch) | `commands/dark-factory-plan.md:352-389` |
| D13 | 840 | `commands/dark-factory-conformance.md:775-779` | command `exit 1` not relied on; the gate node enforces | ``5. Exit non-zero (`exit 1`) — kept for forward-compatibility, but…`` | accepted | `commands/dark-factory-conformance.md:775-779` |
| D14 | 1355 | `commands/dark-factory-validate.md:91-118` + aside ", pre-#551 line numbers" | validate itself writes `blast.md` and `exit 1` on `HUMAN_REQUIRED` (pre-#551 behaviour) | `Read the implementation context:` (Phase 1 LOAD) | **line dropped**, aside removed: 804eaf9 (#551) removed the in-command `HUMAN_REQUIRED` block (at 804eaf9^, L91-118 held it). Today's Phase 0 delegates to `blast_gate_check.sh`, which is not what the sentence describes, so there is no correct current location | `commands/dark-factory-validate.md` |
| D15 | 1358 | `commands/dark-factory-conformance.md:775-779` | "does not reliably surface as node failure" | ``5. Exit non-zero (`exit 1`) …`` | accepted (same key as D13) | `commands/dark-factory-conformance.md:775-779` |
| D16 | 1366 | `commands/dark-factory-validate.md:104-107` + aside ", pre-#551" | comment telling the human to re-run "Validate issue #N" | memory-retrieve args (Phase 1) | **line dropped**, aside removed: `git log -S 'Validate issue'` shows the text was added in ff242f3 (#334) and removed in 804eaf9 (#551). Zero hits today | `commands/dark-factory-validate.md` |
| D17 | 1434 | `commands/dark-factory-code-review.md:278-280` | `review.md` written from `${BLOCKER_COUNT}`/`${ADVISORY_COUNT}` | `emit_verdict "code-review" "BLOCKED" "${BLOCKER_COUNT:-0}" "high"` | accepted (both vars on L280) | `commands/dark-factory-code-review.md:278-280` |
| D18 | 1439 | `commands/dark-factory-conformance.md:602-604` | `conformance.md` written from `${OOS_EXCISED}`/`${OOS_TICKETS}` | `emit_verdict "conformance" "PASS" "${MATERIAL_COUNT:-0}" "none"` | corrected to `:602-605`: the vars are only on L605, the end of the `printf` (L603-605). Blame 0dbdaf5: same layout, so the range was cut short | `commands/dark-factory-conformance.md:602-605` |
| D19 | 1445 | `commands/dark-factory-conformance.md:151-220` | first-pass raw → fmt-filtered → risk-ranked diff | `RAW_DIFF=$(git diff main...HEAD \` block | accepted | `commands/dark-factory-conformance.md:151-220` |
| D20 | 1451 | `commands/dark-factory-validate.md:141-149` | `cd backend && pytest`; `cd frontend && npx tsc` | `### Backend validation (always run)` | accepted (pytest L143, tsc L148) | `commands/dark-factory-validate.md:141-149` |
| D21 | 1483 | `commands/dark-factory-refine.md:102` | literal 20 threshold | `Check the issue body length. If fewer than 20 characters:` | accepted (uniq=1) | `commands/dark-factory-refine.md:102` |
| D22 | 1487 | `commands/dark-factory-refine.md:65-72` | `context-pack.md` input that no node produces | ``1. Check for a pre-assembled context pack: if `$ARTIFACTS_DIR/context-pack.md` …`` | accepted | `commands/dark-factory-refine.md:65-72` |

### E. `docs/run-lifecycle.md` §5, bare spans (23)

Each `###` subsection documents one command file, which is the continued file (certain).
The claimed thing is the named phase or section. The range runs from its heading to its
last non-blank line, found with a heading scan that skips `#` lines inside code fences.

| # | Doc line | Span | Claimed thing | Text found at cited lines | Action | Final citation |
|---|---|---|---|---|---|---|
| E1 | 522 | `:53-59` | refine SCOPE BOUNDARY | `## SCOPE BOUNDARY` | rewritten (accepted) | `commands/dark-factory-refine.md:53-59` |
| E2 | 523 | `:63-94` | refine Load list | `## Phase 1: LOAD` | rewritten (accepted; the re-run note at 96-98 is not described) | `commands/dark-factory-refine.md:63-94` |
| E3 | 527 | `:100-105` | refine pre-flight | `## Phase 2: PRE-FLIGHT` | rewritten (accepted; same key as D9) | `commands/dark-factory-refine.md:100-105` |
| E4 | 529 | `:114-150` | refine brainstorming loop | `## Phase 4: BRAINSTORMING LOOP` | rewritten (accepted) | `commands/dark-factory-refine.md:114-150` |
| E5 | 533 | `:152-174` | refine spec writing, steps 1-6 | `## Phase 5: SPEC WRITING` | rewritten (accepted) | `commands/dark-factory-refine.md:152-174` |
| E6 | 536 | `:176-230` | refine Phase 5 step 7 (memory) | `7. Append memory entries to .archon/memory/:` | rewritten (accepted) | `commands/dark-factory-refine.md:176-230` |
| E7 | 537 | `:232-298` | refine Phase 6 PUBLISH | `## Phase 6: PUBLISH` | rewritten (accepted) | `commands/dark-factory-refine.md:232-298` |
| E8 | 548 | `:56-133` | plan Phase 1 LOAD incl. draft resume and the "not a resume signal" note | `## Phase 1: LOAD` | rewritten (corrected): next heading at L139, so the phase is 56-137. Blame 6968a40: Phase 2 then started at L135, so this is drift +4 | `commands/dark-factory-plan.md:56-137` |
| E9 | 555 | `:135-196` | plan Phase 2 PLAN WRITING incl. draft checkpoint | ``A finished plan already under `docs/superpowers/plans/` …`` (still Phase 1) | rewritten (corrected): heading L139, next `##` at L214, so 139-212. Blame 6968a40: there, Phase 2 was L135–196 (heading L135, Phase 3 at L198), so this is drift (+4 at the start; Phase 2 has since grown) | `commands/dark-factory-plan.md:139-212` |
| E10 | 561 | `:198-255` | plan Phase 3 ARCHITECT REVIEW | `Re-run this block unchanged immediately before each needs-discussion exit` (Phase 2) | rewritten (corrected): heading L214, next `##` at L273, so 214-271. Drift +16 | `commands/dark-factory-plan.md:214-271` |
| E11 | 564 | `:257-378` | plan Phase 3.5 CONFORMANCE REVIEW | `it picks up the revision from step 1 automatically …` (Phase 3) | rewritten (corrected): heading L273, next heading L413, so 273-411. Blame 6968a40: there, Phase 3.5 ran from L257 to L378 (`g. Parse verdict again`), with Phase 4 at L380, so this is drift (+16 at the start, +33 at the end) | `commands/dark-factory-plan.md:273-411` |
| E12 | 570 | `:380-502` | plan Phase 4 PUBLISH | `SHADOW_SEVERITY: <value>` (Phase 3.5 body) | rewritten (corrected): heading L413 to EOF L545. Blame 6968a40: `## Phase 4: PUBLISH` was at L380 and the file had 502 lines, so this is drift +33 | `commands/dark-factory-plan.md:413-545` |
| E13 | 585 | `:54-99` | implement Phase 1 LOAD | `## Phase 1: LOAD` | rewritten (accepted) | `commands/dark-factory-implement.md:54-99` |
| E14 | 588 | `:101-110` | implement Phase 2 checklist into `plan.md` | `## Phase 2: PLAN` | rewritten (accepted) | `commands/dark-factory-implement.md:101-110` |
| E15 | 590 | `:112-130` | implement Scope Discipline | `### Scope Discipline` | rewritten (accepted) | `commands/dark-factory-implement.md:112-130` |
| E16 | 592 | `:145-216` | implement Phase 3 IMPLEMENT (TDD) | `## Phase 3: IMPLEMENT (TDD)` | rewritten (accepted) | `commands/dark-factory-implement.md:145-216` |
| E17 | 595 | `:218-291` | implement Phase 4 DOCUMENT | `## Phase 4: DOCUMENT` | rewritten (accepted) | `commands/dark-factory-implement.md:218-291` |
| E18 | 602 | `:293-480` | implement Phase 5 MEMORY UPDATE | `## Phase 5: MEMORY UPDATE` | rewritten (accepted) | `commands/dark-factory-implement.md:293-480` |
| E19 | 603 | `:482-499` | implement Phase 6 REPORT | `## Phase 6: REPORT` | rewritten (accepted) | `commands/dark-factory-implement.md:482-499` |
| E20 | 609 | `:85-113` | validate Phase 1 LOAD | `## Phase 1: LOAD` | rewritten (accepted) | `commands/dark-factory-validate.md:85-113` |
| E21 | 611 | `:175-218` | validate Phase 2 VALIDATE | ``Record all results — passes and failures.`` (end of Phase 2) | rewritten (corrected): heading L139, next heading L184, so 139-182. Blame 19393ed: drift −36 after #551 shrank Phase 0 | `commands/dark-factory-validate.md:139-182` |
| E22 | 615 | `:220-228` | validate Phase 3 FIX | (past EOF: the file has 211 lines) | rewritten (corrected): heading L184, next L194, so 184-192 (drift −36) | `commands/dark-factory-validate.md:184-192` |
| E23 | 617 | `:230-247` | validate Phase 4 CLEANUP AND REPORT | (past EOF) | rewritten (corrected): heading L194 to EOF L211 (drift −36) | `commands/dark-factory-validate.md:194-211` |

### F. `docs/run-lifecycle.md` §6 and findings 11–12, bare spans (30 spans, 31 parts)

| # | Doc line | Span | Continued file (certain because) | Claimed thing | Text found at cited lines | Action | Final citation |
|---|---|---|---|---|---|---|---|
| F1 | 785 | `:59-62` | conformance: D2 head at L782; `conformance.md` in between is an artifact | step 1: `conformance.enabled` false → SKIPPED, stop | L59 ``1. Read `.claude/skills/refinement/config.yaml` …`` (separate step) | rewritten (corrected): the check is L60-62. Blame b366b43: L59 already held the read-config step there, so this is not drift; the range always included that separate step | `commands/dark-factory-conformance.md:60-62` |
| F2 | 788 | `:80-140` | conformance (`refinement-status.md` is an artifact) | Phase 2 LOCATE SPEC | L80 blank; L81 `## Phase 2: LOCATE SPEC` | rewritten (corrected): L81 to the closing fence at L141. Drift +1 since b366b43 | `commands/dark-factory-conformance.md:81-141` |
| F3 | 791 | `:144-220` | conformance (`diff_rank.py` L144-220 is unrelated) | Step 3.0 diff build + fmt filter + ranking | L144 blank; L145 `### Step 3.0 — Pre-triage…` | rewritten (corrected): L145-221. Drift +1 | `commands/dark-factory-conformance.md:145-221` |
| F4 | 795 | `:293-340` | conformance (the only other path is under `/opt/`) | step 4 opus reviewer + step 5a shadow | L293 blank; L294 `4. Spawn a conformance reviewer subagent…` | rewritten (corrected): L294-341. Written one line early at 0dbdaf5 | `commands/dark-factory-conformance.md:294-341` |
| F5 | 798 | `:359-533` | conformance | Phase 3.6 SCOPE REMEDIATION | L359 blank; L360 `## Phase 3.6: SCOPE REMEDIATION…` | rewritten (corrected): L360-534 | `commands/dark-factory-conformance.md:360-534` |
| F6 | 806 | `:347-357` | conformance (`dedupe_oos.py` is 140 lines) | step 7 verdict parse | L347 blank; L348 `7. Parse the **Verdict** line…` | rewritten (corrected): L348-358 | `commands/dark-factory-conformance.md:348-358` |
| F7 | 810 | `:535-590` | conformance (`dedupe_oos.py` is 140 lines) | Phase 3.5 RECONCILE LOOP | L535 blank; L536 `## Phase 3.5: RECONCILE LOOP…` | rewritten (corrected): L536-591 | `commands/dark-factory-conformance.md:536-591` |
| F8 | 815 | `:781-821` | conformance (`dedupe_oos.py` is 140 lines) | Phase 6 ARTIFACT GUARD | `## Phase 6: ARTIFACT GUARD` | rewritten (accepted) | `commands/dark-factory-conformance.md:781-821` |
| F9 | 835 | `:593-688` | conformance (`quote_dialogue.py` is 45 lines; `diff_rank.py` L593 is mid-function) | Phase 4 PASS | `## Phase 4: PASS — Write attestation` | rewritten (accepted) | `commands/dark-factory-conformance.md:593-688` |
| F10 | 836 | `:689-780` | conformance (`diff_rank.py` is 729 lines, less than 780) | Phase 5 BLOCKED | `## Phase 5: BLOCKED — Material divergence unresolved` | rewritten (accepted) | `commands/dark-factory-conformance.md:689-780` |
| F11 | 857 | `:72-75` | docs-conformance: D2.5 head at L851 | `DOCS_ENABLED` false → SKIPPED | ``1. If `DOCS_ENABLED` is `false`, write the SKIPPED verdict…`` | rewritten (accepted) | `commands/dark-factory-docs-conformance.md:72-75` |
| F12 | 858 | `:83-168` | docs-conformance | Phase 2 BUILD THE EVIDENCE | `## Phase 2: BUILD THE EVIDENCE` | rewritten (accepted) | `commands/dark-factory-docs-conformance.md:83-168` |
| F13 | 871 | `:170-200` | docs-conformance (`doc-impact.md` is an artifact) | Phase 3 REVIEW | `## Phase 3: REVIEW` | rewritten (accepted) | `commands/dark-factory-docs-conformance.md:170-200` |
| F14 | 872 | `:202-246` | docs-conformance | Phase 4–5 verdict | `## Phase 4–5: PARSE THE VERDICT AND WRITE IT` | rewritten (accepted) | `commands/dark-factory-docs-conformance.md:202-246` |
| F15 | 881 | `:248-308` | docs-conformance | Phase 6 ON BLOCKED | ``## Phase 6: ON BLOCKED — branch on `docs_conformance.mode` `` | rewritten (accepted) | `commands/dark-factory-docs-conformance.md:248-308` |
| F16 | 936 | `:52-55` | code-review: D3 head at L933 | `code_review.enabled` false → SKIPPED | L52 ``1. Read the `code_review` block …`` (separate step) | rewritten (corrected): the check is L53-55. Blame 19393ed: L52 held the read-config step there too, so this is not drift; the range always included that separate step | `commands/dark-factory-code-review.md:53-55` |
| F17 | 937 | `:67-72` | code-review | step 9 `PR_NUM`; empty → ERROR, exit 0 | ``9. Determine `PR_NUM`:`` | rewritten (accepted) | `commands/dark-factory-code-review.md:67-72` |
| F18 | 938 | `:104-128` | code-review | Phase 2 DIFF | `## Phase 2: DIFF` | rewritten (accepted) | `commands/dark-factory-code-review.md:104-128` |
| F19 | 940 | `:135-156` (part 1) | code-review | empty-diff PASS / zero-content guards | `if [ ! -s "$ARTIFACTS_DIR/review_diff.txt" ]; then` | rewritten (accepted) | `commands/dark-factory-code-review.md:135-156,325-374` |
| F20 | 940 | `325-374` (part 2) | code-review | Phase 6 ZERO_CONTENT branch | ``### If `ZERO_CONTENT=true` (zero-content abort, R5)`` | rewritten (accepted) | (same chain) |
| F21 | 944 | `:188-195` | code-review (`review_findings.md` is an artifact) | reviewer spawn, save, fail_open | `3. Spawn a code-reviewer subagent using the Agent tool:` | rewritten (accepted) | `commands/dark-factory-code-review.md:188-195` |
| F22 | 952 | `:217-230` | code-review (`code_review_payload.py` is 213 lines) | no-findings PASS + POST (failed POST is a warning) | ``If `BLOCKERS == 0` and `ADVISORY == 0` (no findings), write…`` | rewritten (accepted) | `commands/dark-factory-code-review.md:217-230` |
| F23 | 956 | `:234-246` | code-review (payload is 213 lines) | PASS branch | ``### If `STATUS` is `PASS` (no blockers)`` | rewritten (accepted) | `commands/dark-factory-code-review.md:234-246` |
| F24 | 957 | `:248-323` | code-review | BLOCKED branch | ``### If `STATUS` is `BLOCKED` `` | rewritten (accepted) | `commands/dark-factory-code-review.md:248-323` |
| F25 | 958 | `:325-374` | code-review | zero-content branch | ``### If `ZERO_CONTENT=true` …`` | rewritten (accepted; same key as F20) | `commands/dark-factory-code-review.md:325-374` |
| F26 | 966 | `:37-56` | revise-advisory: D4 head at L964 | no-op preconditions | ``1. Check whether `$ARTIFACTS_DIR/review_result.json` exists…`` | rewritten (accepted) | `commands/dark-factory-revise-advisory.md:37-56` |
| F27 | 970 | `:60-202` | revise-advisory | Phases 2–5 (announce, fix, commit/push, report) | ``1. Build a human-readable findings list from `.advisory[]`…`` | rewritten (accepted) | `commands/dark-factory-revise-advisory.md:60-202` |
| F28 | 1435 | `:213-214` | code-review: full citation earlier in the same sentence | Phase 4 names `BLOCKERS`/`ADVISORY` | ``- `BLOCKERS = (.blockers \| length)` `` | rewritten (accepted) | `commands/dark-factory-code-review.md:213-214` |
| F29 | 1440 | `:456` | conformance: full citation in the same sentence | `SPILLOVER_TICKETS` named | ``"import json,sys; print(json.dumps([{'entry':e,'action':'create'…`` | rewritten (corrected): `SPILLOVER_TICKETS=""` is only at L465 (drift +9 since 1237644), moved after its name (2nd) | `commands/dark-factory-conformance.md:465` |
| F30 | 1440 | `:514` | conformance | `EXCISED_COUNT` named | `` ``` `` | rewritten (corrected): `EXCISED_COUNT=` is only at L523 (drift +9), moved after its name (1st) | `commands/dark-factory-conformance.md:523` |
| F31 | 1447 | `:546-550` | conformance: full citation at L1445 | reconcile re-diff `git diff … \| head -1000` | `     - Run the test to confirm it fails: …` | rewritten (corrected): step 5 "Re-get the diff" at L555-559. Blame 1237644: drift +9 | `commands/dark-factory-conformance.md:555-559` |

Every final single-line citation was checked for uniqueness in its target with the
checker's own hash (stripped lines). All are uniq=1, apart from the A30 widening.

---

## Tasks

Every command runs from the repo root of the `feat/issue-666-*` checkout.

### Task 0: Baseline guard and scratch helper

**Files:** none in the repo. Creates `/tmp/df666/apply.py`.

- [ ] **Step 1: Confirm the audit baseline is still valid.**

```bash
git merge-base --is-ancestor c7ebf5b HEAD && echo "baseline reachable"
git diff --stat c7ebf5b "$(git merge-base origin/main HEAD)" -- commands/ scripts/docs_refs_check.py docs/configuration.md docs/features.md docs/run-lifecycle.md docs/.citation-lock.yaml
```

Expected: `baseline reachable`, and **no diff output**. The diff runs against the
merge-base, so this run's own commits on a resume never count as drift. If the diff is not
empty, main moved after this plan was written:

- for every changed `commands/<file>.md`, re-audit each table row that targets that file
  with the issue's four steps, and update the row's edit or accept before applying it;
- for a changed doc, `apply.py` re-anchors by text (it prints `MOVED`). Re-read the sentence
  for any `MOVED` row;
- record every re-audited row in `implementation.md`.

- [ ] **Step 2: Confirm the starting inventory.**

```bash
python3 - <<'EOF'
import yaml, collections
e = yaml.safe_load(open("docs/.citation-lock.yaml"))["entries"]
print(collections.Counter(x["doc"] for x in e if x.get("seeded")))
EOF
python3 scripts/docs_refs_check.py docs/run-lifecycle.md docs/scheduler.md docs/features.md docs/configuration.md
```

Expected (a resume after a partial run shows lower counts, consistent with the tasks already
committed):

```
Counter({'docs/configuration.md': 31, 'docs/features.md': 28, 'docs/run-lifecycle.md': 21})
80 citation(s) were locked at seed and have not been read against their target
Docs reference check passed for 4 doc(s).
```

- [ ] **Step 3: Create the idempotent edit helper** (scratch, outside the repo).

```bash
mkdir -p /tmp/df666
cat > /tmp/df666/apply.py <<'EOF'
"""Apply (doc, line, old, new) citation edits read as Python tuples from stdin.

Per edit: replace `old` on the hinted line; if `new` is already there (and `old` is not),
skip it (resume); if the line moved, re-anchor on the single doc line holding `old`
(prints MOVED -- re-read that sentence); anything else fails and nothing is written.
"""
import ast
import sys

edits = ast.literal_eval("[" + sys.stdin.read() + "]")
docs, bad = {}, 0
for doc, ln, old, new in edits:
    if doc not in docs:
        with open(doc, encoding="utf-8", newline="") as f:
            docs[doc] = f.read().split("\n")
    lines = docs[doc]
    i = ln - 1
    if 0 <= i < len(lines) and lines[i].count(old) == 1:
        lines[i] = lines[i].replace(old, new)
        print(f"applied  {doc}:{ln}: {old} -> {new}")
        continue
    if 0 <= i < len(lines) and new in lines[i] and old not in lines[i]:
        print(f"already  {doc}:{ln}: {new}")
        continue
    hits = [j for j, line in enumerate(lines) if old in line]
    if len(hits) == 1 and lines[hits[0]].count(old) == 1:
        j = hits[0]
        lines[j] = lines[j].replace(old, new)
        print(f"MOVED    {doc}:{ln}->{j + 1}: {old} -> {new}  (re-read this sentence)")
        continue
    print(f"FAIL     {doc}:{ln}: {old!r} found on {len(hits)} line(s)")
    bad += 1
if bad:
    sys.exit(f"{bad} edit(s) failed; nothing written")
for doc, lines in docs.items():
    with open(doc, "w", encoding="utf-8", newline="") as f:
        f.write("\n".join(lines))
EOF
python3 -c "import ast; ast.parse(open('/tmp/df666/apply.py').read())" && echo helper-ok
```

Expected: `helper-ok`.

Every later task follows the same shape:

1. **Verify fail**: the batch's citations are still seeded or bare.
2. **Implement**: apply the edits, then `--accept`.
3. **Rederive**: run `--rederive`.
4. **Verify pass**: the full check passes, with the expected seeded count.
5. **Commit and push.**

The "failing test" is the checker's seeded-count note together with the absence of the
rewritten text. No new test file is added (spec: Verification).

### Task 1: `docs/configuration.md` (rows A1–A34)

**Files:** `docs/configuration.md`, `docs/.citation-lock.yaml`

- [ ] **Step 1: Verify fail.**

```bash
grep -c 'commands/dark-factory-plan.md:261`' docs/configuration.md
python3 scripts/docs_refs_check.py docs/configuration.md | head -1
```

Expected: `1`, then a seeded note (`80 citation(s) were locked at seed…` on a fresh run).

- [ ] **Step 2: Apply the edits (A6, A8, A14, A30).**

```bash
python3 /tmp/df666/apply.py <<'EOF'
('docs/configuration.md', 142, '`commands/dark-factory-plan.md:261`', '`commands/dark-factory-plan.md:277`'),
('docs/configuration.md', 143, '`commands/dark-factory-plan.md:266`', '`commands/dark-factory-plan.md:282`'),
('docs/configuration.md', 148, '`commands/dark-factory-plan.md:274-276`', '`commands/dark-factory-plan.md:290-292`'),
('docs/configuration.md', 501, '`commands/dark-factory-conformance.md:78`', '`commands/dark-factory-conformance.md:78-79`'),
EOF
```

Expected: four `applied` lines (or `already` on a resume).

- [ ] **Step 3: Accept every audited citation in the doc (28 unique spans = rows A1–A34).**

```bash
while IFS= read -r c; do
  python3 scripts/docs_refs_check.py --accept docs/configuration.md "$c" || exit 1
done <<'EOF'
commands/dark-factory-refine.md:242
commands/dark-factory-plan.md:424
commands/dark-factory-refine.md:241
commands/dark-factory-plan.md:423
commands/dark-factory-conformance.md:60
commands/dark-factory-plan.md:277
commands/dark-factory-conformance.md:68
commands/dark-factory-plan.md:282
commands/dark-factory-conformance.md:69
commands/dark-factory-conformance.md:70
commands/dark-factory-conformance.md:71
commands/dark-factory-conformance.md:72
commands/dark-factory-conformance.md:76-78
commands/dark-factory-plan.md:290-292
commands/dark-factory-conformance.md:610-612,699-701,762-764
commands/dark-factory-code-review.md:53
commands/dark-factory-code-review.md:57
commands/dark-factory-code-review.md:58
commands/dark-factory-code-review.md:59
commands/dark-factory-code-review.md:60-64
commands/dark-factory-docs-conformance.md:68,72-75
commands/dark-factory-docs-conformance.md:68,213
commands/dark-factory-conformance.md:209
commands/dark-factory-docs-conformance.md:97
commands/dark-factory-code-review.md:110
commands/dark-factory-conformance.md:78-79
commands/ceiling-revisit.md:95
commands/ceiling-revisit.md:88-108
EOF
```

Expected: one `accepted docs/configuration.md:<line> <citation>: <old excerpt> -> <new excerpt>`
line per part. A corrected or widened citation shows `(no entry) -> …`. No error lines.

- [ ] **Step 4: Remove the 4 orphans, then verify pass.**

```bash
python3 scripts/docs_refs_check.py --rederive docs/configuration.md
python3 scripts/docs_refs_check.py docs/run-lifecycle.md docs/scheduler.md docs/features.md docs/configuration.md
grep -c 'seeded: true' docs/.citation-lock.yaml; grep -c '^  - doc' docs/.citation-lock.yaml
```

Expected:

```
docs/.citation-lock.yaml: updated
49 citation(s) were locked at seed and have not been read against their target
Docs reference check passed for 1 doc(s).
49 citation(s) were locked at seed and have not been read against their target
Docs reference check passed for 4 doc(s).
49
80
```

- [ ] **Step 5: Commit and push.**

```bash
git diff --stat   # only docs/configuration.md and docs/.citation-lock.yaml
git add docs/configuration.md docs/.citation-lock.yaml
git commit -m "docs(#666): audit configuration.md commands/*.md citations

3 corrected (plan.md :277, :282, :290-292), 1 widened (conformance.md:78-79),
the rest accepted; seeded flag cleared for all configuration.md entries."
timeout 30 git push -u origin HEAD || echo "WARN: push failed; continuing on the local commit"
```

### Task 2: `docs/features.md` rows on doc lines 56–111 (B1–B8, C1–C11)

**Files:** `docs/features.md`, `docs/.citation-lock.yaml`

- [ ] **Step 1: Verify fail.**

```bash
grep -c '`:290`-`:293`' docs/features.md
```

Expected: `1`.

- [ ] **Step 2: Apply the edits.**

```bash
python3 /tmp/df666/apply.py <<'EOF'
('docs/features.md', 56, '`commands/ceiling-revisit.md:88`-`:105`', '`commands/ceiling-revisit.md:104-109`'),
('docs/features.md', 88, '`commands/dark-factory-validate.md:141`-`:153`', '`commands/dark-factory-validate.md:141-151`'),
('docs/features.md', 103, '(`:290`-`:293`)', '(`commands/dark-factory-conformance.md:278-282`)'),
('docs/features.md', 104, '`:174`-`:178`', '`commands/dark-factory-docs-conformance.md:174-178`'),
('docs/features.md', 105, '(`:351`-`:521`)', '(`commands/dark-factory-conformance.md:360-534`)'),
('docs/features.md', 105, '(`:441`)', '(`commands/dark-factory-conformance.md:450`)'),
('docs/features.md', 105, '(`:482`)', '(`commands/dark-factory-conformance.md:491`)'),
('docs/features.md', 106, '`commands/dark-factory-conformance.md:181`', '`commands/dark-factory-conformance.md:182`'),
('docs/features.md', 107, '`commands/dark-factory-conformance.md:313`-`:336`', '`commands/dark-factory-conformance.md:313-341`'),
('docs/features.md', 107, '`:609`-`:624`', '`commands/dark-factory-conformance.md:610-633`'),
('docs/features.md', 108, '(`:174`-`:177`)', '(`commands/dark-factory-code-review.md:174-177`)'),
('docs/features.md', 111, 'and `:756`', 'and `dark-factory-conformance.md:756`'),
EOF
```

Expected: 12 `applied` (or `already`) lines.

- [ ] **Step 3: Accept (16 spans).**

```bash
while IFS= read -r c; do
  python3 scripts/docs_refs_check.py --accept docs/features.md "$c" || exit 1
done <<'EOF'
commands/ceiling-revisit.md:104-109
commands/dark-factory-validate.md:141-151
commands/dark-factory-conformance.md:278-282
commands/dark-factory-docs-conformance.md:174-178
commands/dark-factory-conformance.md:360-534
commands/dark-factory-conformance.md:450
commands/dark-factory-conformance.md:491
dark-factory-refine.md:171
dark-factory-plan.md:466
commands/dark-factory-conformance.md:182
commands/dark-factory-conformance.md:313-341
commands/dark-factory-conformance.md:610-633
commands/dark-factory-code-review.md:174-177
dark-factory-conformance.md:602
dark-factory-conformance.md:756
dark-factory-docs-conformance.md:237
EOF
```

- [ ] **Step 4: Rederive and verify pass.**

```bash
python3 scripts/docs_refs_check.py --rederive docs/features.md
python3 scripts/docs_refs_check.py docs/run-lifecycle.md docs/scheduler.md docs/features.md docs/configuration.md
grep -c 'seeded: true' docs/.citation-lock.yaml; grep -c '^  - doc' docs/.citation-lock.yaml
```

Expected: `docs/.citation-lock.yaml: updated`, both runs pass with `41 citation(s) were
locked at seed…`, then `41` and `88`.

- [ ] **Step 5: Commit and push.**

```bash
git add docs/features.md docs/.citation-lock.yaml
git commit -m "docs(#666): audit features.md citations, rows 56-111

Pairs merged into single corrected ranges (ceiling-revisit.md:104-109,
validate.md:141-151, conformance.md:313-341); bare spans C3-C11 rewritten as
full citations; conformance.md:181 -> :182."
timeout 30 git push -u origin HEAD || echo "WARN: push failed; continuing on the local commit"
```

### Task 3: `docs/features.md` rows on doc lines 127–160 (B9–B28, C12–C14)

**Files:** `docs/features.md`, `docs/.citation-lock.yaml`

- [ ] **Step 1: Verify fail.**

```bash
grep -c 'refine `:85`' docs/features.md
```

Expected: `1`.

- [ ] **Step 2: Apply the edits.**

```bash
python3 /tmp/df666/apply.py <<'EOF'
('docs/features.md', 127, '`dark-factory-conformance.md:208`', '`dark-factory-conformance.md:209`'),
('docs/features.md', 129, '`dark-factory-conformance.md:210`', '`dark-factory-conformance.md:211`'),
('docs/features.md', 130, 'refine `:85`', 'refine `dark-factory-refine.md:85`'),
('docs/features.md', 130, 'plan `:80`', 'plan `dark-factory-plan.md:82`'),
('docs/features.md', 130, 'implement `:67`', 'implement `dark-factory-implement.md:67`'),
('docs/features.md', 134, '`dark-factory-code-review.md:288`', '`dark-factory-code-review.md:306`'),
('docs/features.md', 144, '`dark-factory-plan.md:217`', '`dark-factory-plan.md:233-234`'),
('docs/features.md', 144, '`dark-factory-conformance.md:284`', '`dark-factory-conformance.md:285`'),
EOF
```

- [ ] **Step 3: Accept (23 spans).**

```bash
while IFS= read -r c; do
  python3 scripts/docs_refs_check.py --accept docs/features.md "$c" || exit 1
done <<'EOF'
dark-factory-conformance.md:209
dark-factory-docs-conformance.md:97
dark-factory-code-review.md:110
dark-factory-code-review.md:116
dark-factory-conformance.md:211
dark-factory-docs-conformance.md:116
dark-factory-refine.md:85
dark-factory-plan.md:82
dark-factory-implement.md:67
dark-factory-validate.md:101
dark-factory-refine.md:69
dark-factory-plan.md:62
dark-factory-refine.md:204
dark-factory-conformance.md:669
dark-factory-code-review.md:306
dark-factory-plan.md:233-234
dark-factory-conformance.md:285
dark-factory-code-review.md:181
dark-factory-refine.md:132
dark-factory-docs-conformance.md:182
dark-factory-docs-conformance.md:174
dark-factory-conformance.md:278
dark-factory-code-review.md:174
EOF
```

- [ ] **Step 4: Rederive and verify pass.**

```bash
python3 scripts/docs_refs_check.py --rederive docs/features.md
python3 scripts/docs_refs_check.py docs/run-lifecycle.md docs/scheduler.md docs/features.md docs/configuration.md
grep -c 'seeded: true' docs/.citation-lock.yaml; grep -c '^  - doc' docs/.citation-lock.yaml
```

Expected: `docs/.citation-lock.yaml: updated`, both runs pass with `21 citation(s) were
locked at seed…`, then `21` and `91`. All 21 remaining seeded entries belong to
`docs/run-lifecycle.md`.

- [ ] **Step 5: Commit and push.**

```bash
git add docs/features.md docs/.citation-lock.yaml
git commit -m "docs(#666): audit features.md citations, rows 127-160

conformance.md :208->:209, :210->:211, :284->:285; code-review.md :288->:306;
plan.md :217 -> :233-234 (widened, unique); row 130 bare spans rewritten."
timeout 30 git push -u origin HEAD || echo "WARN: push failed; continuing on the local commit"
```

### Task 4: `docs/run-lifecycle.md` locked citations (D1–D22)

**Files:** `docs/run-lifecycle.md`, `docs/.citation-lock.yaml`

- [ ] **Step 1: Verify fail.**

```bash
grep -c 'pre-#551' docs/run-lifecycle.md
```

Expected: `2`.

- [ ] **Step 2: Apply the edits (D7, D11, D14 drop, D16 drop, D18).** D14 and D16 remove the
  pre-#551 asides together with the line numbers (requirement 4).

```bash
python3 /tmp/df666/apply.py <<'EOF'
('docs/run-lifecycle.md', 680, '`commands/dark-factory-conformance.md:208`', '`commands/dark-factory-conformance.md:209`'),
('docs/run-lifecycle.md', 730, '`commands/dark-factory-plan.md:238-252`', '`commands/dark-factory-plan.md:254-268`'),
('docs/run-lifecycle.md', 1355, '(`commands/dark-factory-validate.md:91-118`, pre-#551 line numbers)', '(`commands/dark-factory-validate.md`)'),
('docs/run-lifecycle.md', 1366, '(`commands/dark-factory-validate.md:104-107`, pre-#551)', '(`commands/dark-factory-validate.md`)'),
('docs/run-lifecycle.md', 1439, '`commands/dark-factory-conformance.md:602-604`', '`commands/dark-factory-conformance.md:602-605`'),
EOF
grep -c 'pre-#551' docs/run-lifecycle.md
```

Expected: five `applied` lines, then `0`.

- [ ] **Step 3: Accept (19 spans; the two dropped citations have none).**

```bash
while IFS= read -r c; do
  python3 scripts/docs_refs_check.py --accept docs/run-lifecycle.md "$c" || exit 1
done <<'EOF'
commands/ceiling-revisit.md:31-36
commands/dark-factory-refine.md:33-49
commands/dark-factory-refine.md:24-29
commands/dark-factory-plan.md:44-52
commands/dark-factory-implement.md:44-52
commands/dark-factory-validate.md:44-83
commands/dark-factory-conformance.md:209
commands/dark-factory-code-review.md:110
commands/dark-factory-refine.md:100-105
commands/dark-factory-refine.md:143-147
commands/dark-factory-plan.md:254-268
commands/dark-factory-plan.md:352-389
commands/dark-factory-conformance.md:775-779
commands/dark-factory-code-review.md:278-280
commands/dark-factory-conformance.md:602-605
commands/dark-factory-conformance.md:151-220
commands/dark-factory-validate.md:141-149
commands/dark-factory-refine.md:102
commands/dark-factory-refine.md:65-72
EOF
```

- [ ] **Step 4: Rederive and verify pass, with zero seeded entries.**

```bash
python3 scripts/docs_refs_check.py --rederive docs/run-lifecycle.md
python3 scripts/docs_refs_check.py docs/run-lifecycle.md docs/scheduler.md docs/features.md docs/configuration.md
grep -c 'seeded: true' docs/.citation-lock.yaml; grep -c '^  - doc' docs/.citation-lock.yaml
```

Expected: `docs/.citation-lock.yaml: updated` and `Docs reference check passed for 1 doc(s).`,
then `Docs reference check passed for 4 doc(s).` with **no** "locked at seed" line, then `0`
and `89`.

- [ ] **Step 5: Commit and push.**

```bash
git add docs/run-lifecycle.md docs/.citation-lock.yaml
git commit -m "docs(#666): audit run-lifecycle.md locked citations

plan.md :238-252 -> :254-268; conformance.md :208 -> :209, :602-604 -> :602-605.
Line numbers dropped (content removed by #551), pre-#551 asides removed:
run-lifecycle.md:1355 validate.md:91-118, run-lifecycle.md:1366 validate.md:104-107."
timeout 30 git push -u origin HEAD || echo "WARN: push failed; continuing on the local commit"
```

### Task 5: `docs/run-lifecycle.md` §5 bare spans (E1–E23)

**Files:** `docs/run-lifecycle.md`, `docs/.citation-lock.yaml`

- [ ] **Step 1: Verify fail.**

```bash
sed -n '505,630p' docs/run-lifecycle.md | grep -c '(`:[0-9]'
```

Expected: `23`.

- [ ] **Step 2: Apply the edits.**

```bash
python3 /tmp/df666/apply.py <<'EOF'
('docs/run-lifecycle.md', 522, '`:53-59`', '`commands/dark-factory-refine.md:53-59`'),
('docs/run-lifecycle.md', 523, '`:63-94`', '`commands/dark-factory-refine.md:63-94`'),
('docs/run-lifecycle.md', 527, '`:100-105`', '`commands/dark-factory-refine.md:100-105`'),
('docs/run-lifecycle.md', 529, '`:114-150`', '`commands/dark-factory-refine.md:114-150`'),
('docs/run-lifecycle.md', 533, '`:152-174`', '`commands/dark-factory-refine.md:152-174`'),
('docs/run-lifecycle.md', 536, '`:176-230`', '`commands/dark-factory-refine.md:176-230`'),
('docs/run-lifecycle.md', 537, '`:232-298`', '`commands/dark-factory-refine.md:232-298`'),
('docs/run-lifecycle.md', 548, '`:56-133`', '`commands/dark-factory-plan.md:56-137`'),
('docs/run-lifecycle.md', 555, '`:135-196`', '`commands/dark-factory-plan.md:139-212`'),
('docs/run-lifecycle.md', 561, '`:198-255`', '`commands/dark-factory-plan.md:214-271`'),
('docs/run-lifecycle.md', 564, '`:257-378`', '`commands/dark-factory-plan.md:273-411`'),
('docs/run-lifecycle.md', 570, '`:380-502`', '`commands/dark-factory-plan.md:413-545`'),
('docs/run-lifecycle.md', 585, '`:54-99`', '`commands/dark-factory-implement.md:54-99`'),
('docs/run-lifecycle.md', 588, '`:101-110`', '`commands/dark-factory-implement.md:101-110`'),
('docs/run-lifecycle.md', 590, '`:112-130`', '`commands/dark-factory-implement.md:112-130`'),
('docs/run-lifecycle.md', 592, '`:145-216`', '`commands/dark-factory-implement.md:145-216`'),
('docs/run-lifecycle.md', 595, '`:218-291`', '`commands/dark-factory-implement.md:218-291`'),
('docs/run-lifecycle.md', 602, '`:293-480`', '`commands/dark-factory-implement.md:293-480`'),
('docs/run-lifecycle.md', 603, '`:482-499`', '`commands/dark-factory-implement.md:482-499`'),
('docs/run-lifecycle.md', 609, '`:85-113`', '`commands/dark-factory-validate.md:85-113`'),
('docs/run-lifecycle.md', 611, '`:175-218`', '`commands/dark-factory-validate.md:139-182`'),
('docs/run-lifecycle.md', 615, '`:220-228`', '`commands/dark-factory-validate.md:184-192`'),
('docs/run-lifecycle.md', 617, '`:230-247`', '`commands/dark-factory-validate.md:194-211`'),
EOF
```

- [ ] **Step 3: Accept (23 spans).**

```bash
while IFS= read -r c; do
  python3 scripts/docs_refs_check.py --accept docs/run-lifecycle.md "$c" || exit 1
done <<'EOF'
commands/dark-factory-refine.md:53-59
commands/dark-factory-refine.md:63-94
commands/dark-factory-refine.md:100-105
commands/dark-factory-refine.md:114-150
commands/dark-factory-refine.md:152-174
commands/dark-factory-refine.md:176-230
commands/dark-factory-refine.md:232-298
commands/dark-factory-plan.md:56-137
commands/dark-factory-plan.md:139-212
commands/dark-factory-plan.md:214-271
commands/dark-factory-plan.md:273-411
commands/dark-factory-plan.md:413-545
commands/dark-factory-implement.md:54-99
commands/dark-factory-implement.md:101-110
commands/dark-factory-implement.md:112-130
commands/dark-factory-implement.md:145-216
commands/dark-factory-implement.md:218-291
commands/dark-factory-implement.md:293-480
commands/dark-factory-implement.md:482-499
commands/dark-factory-validate.md:85-113
commands/dark-factory-validate.md:139-182
commands/dark-factory-validate.md:184-192
commands/dark-factory-validate.md:194-211
EOF
```

- [ ] **Step 4: Rederive (expect no change) and verify pass.**

```bash
python3 scripts/docs_refs_check.py --rederive docs/run-lifecycle.md
python3 scripts/docs_refs_check.py docs/run-lifecycle.md docs/scheduler.md docs/features.md docs/configuration.md
grep -c '^  - doc' docs/.citation-lock.yaml
sed -n '505,630p' docs/run-lifecycle.md | grep -c '(`:[0-9]'
```

Expected: the rederive prints only `Docs reference check passed for 1 doc(s).` (there are no
orphans, so no `updated` line). Then `Docs reference check passed for 4 doc(s).`, `111` and `0`.

- [ ] **Step 5: Commit and push.**

```bash
git add docs/run-lifecycle.md docs/.citation-lock.yaml
git commit -m "docs(#666): rewrite run-lifecycle.md section 5 bare spans as full citations

23 spans; plan.md phase ranges and validate.md phases 2-4 corrected (drift)."
timeout 30 git push -u origin HEAD || echo "WARN: push failed; continuing on the local commit"
```

### Task 6: `docs/run-lifecycle.md` D2 / D2.5 bare spans (F1–F15)

**Files:** `docs/run-lifecycle.md`, `docs/.citation-lock.yaml`

- [ ] **Step 1: Verify fail.**

```bash
sed -n '780,885p' docs/run-lifecycle.md | grep -c '`:[0-9]'
```

Expected: `15`.

- [ ] **Step 2: Apply the edits.**

```bash
python3 /tmp/df666/apply.py <<'EOF'
('docs/run-lifecycle.md', 785, '`:59-62`', '`commands/dark-factory-conformance.md:60-62`'),
('docs/run-lifecycle.md', 788, '`:80-140`', '`commands/dark-factory-conformance.md:81-141`'),
('docs/run-lifecycle.md', 791, '`:144-220`', '`commands/dark-factory-conformance.md:145-221`'),
('docs/run-lifecycle.md', 795, '`:293-340`', '`commands/dark-factory-conformance.md:294-341`'),
('docs/run-lifecycle.md', 798, '`:359-533`', '`commands/dark-factory-conformance.md:360-534`'),
('docs/run-lifecycle.md', 806, '`:347-357`', '`commands/dark-factory-conformance.md:348-358`'),
('docs/run-lifecycle.md', 810, '`:535-590`', '`commands/dark-factory-conformance.md:536-591`'),
('docs/run-lifecycle.md', 815, '`:781-821`', '`commands/dark-factory-conformance.md:781-821`'),
('docs/run-lifecycle.md', 835, '`:593-688`', '`commands/dark-factory-conformance.md:593-688`'),
('docs/run-lifecycle.md', 836, '`:689-780`', '`commands/dark-factory-conformance.md:689-780`'),
('docs/run-lifecycle.md', 857, '`:72-75`', '`commands/dark-factory-docs-conformance.md:72-75`'),
('docs/run-lifecycle.md', 858, '`:83-168`', '`commands/dark-factory-docs-conformance.md:83-168`'),
('docs/run-lifecycle.md', 871, '`:170-200`', '`commands/dark-factory-docs-conformance.md:170-200`'),
('docs/run-lifecycle.md', 872, '`:202-246`', '`commands/dark-factory-docs-conformance.md:202-246`'),
('docs/run-lifecycle.md', 881, '`:248-308`', '`commands/dark-factory-docs-conformance.md:248-308`'),
EOF
```

- [ ] **Step 3: Accept (15 spans).**

```bash
while IFS= read -r c; do
  python3 scripts/docs_refs_check.py --accept docs/run-lifecycle.md "$c" || exit 1
done <<'EOF'
commands/dark-factory-conformance.md:60-62
commands/dark-factory-conformance.md:81-141
commands/dark-factory-conformance.md:145-221
commands/dark-factory-conformance.md:294-341
commands/dark-factory-conformance.md:360-534
commands/dark-factory-conformance.md:348-358
commands/dark-factory-conformance.md:536-591
commands/dark-factory-conformance.md:781-821
commands/dark-factory-conformance.md:593-688
commands/dark-factory-conformance.md:689-780
commands/dark-factory-docs-conformance.md:72-75
commands/dark-factory-docs-conformance.md:83-168
commands/dark-factory-docs-conformance.md:170-200
commands/dark-factory-docs-conformance.md:202-246
commands/dark-factory-docs-conformance.md:248-308
EOF
```

- [ ] **Step 4: Rederive and verify pass.**

```bash
python3 scripts/docs_refs_check.py --rederive docs/run-lifecycle.md
python3 scripts/docs_refs_check.py docs/run-lifecycle.md docs/scheduler.md docs/features.md docs/configuration.md
grep -c '^  - doc' docs/.citation-lock.yaml
```

Expected: both runs pass and nothing is updated; then `126`.

- [ ] **Step 5: Commit and push.**

```bash
git add docs/run-lifecycle.md docs/.citation-lock.yaml
git commit -m "docs(#666): rewrite run-lifecycle.md D2/D2.5 bare spans as full citations"
timeout 30 git push -u origin HEAD || echo "WARN: push failed; continuing on the local commit"
```

### Task 7: `docs/run-lifecycle.md` D3 / D4 / findings 11–12 bare spans (F16–F31)

**Files:** `docs/run-lifecycle.md`, `docs/.citation-lock.yaml`

- [ ] **Step 1: Verify fail.**

```bash
grep -c '(`:456`, `:514`)' docs/run-lifecycle.md
```

Expected: `1`.

- [ ] **Step 2: Apply the edits.** F29 and F30 also reorder the two citations so each
  follows the name it supports.

```bash
python3 /tmp/df666/apply.py <<'EOF'
('docs/run-lifecycle.md', 936, '`:52-55`', '`commands/dark-factory-code-review.md:53-55`'),
('docs/run-lifecycle.md', 937, '`:67-72`', '`commands/dark-factory-code-review.md:67-72`'),
('docs/run-lifecycle.md', 938, '`:104-128`', '`commands/dark-factory-code-review.md:104-128`'),
('docs/run-lifecycle.md', 940, '`:135-156,325-374`', '`commands/dark-factory-code-review.md:135-156,325-374`'),
('docs/run-lifecycle.md', 944, '`:188-195`', '`commands/dark-factory-code-review.md:188-195`'),
('docs/run-lifecycle.md', 952, '`:217-230`', '`commands/dark-factory-code-review.md:217-230`'),
('docs/run-lifecycle.md', 956, '`:234-246`', '`commands/dark-factory-code-review.md:234-246`'),
('docs/run-lifecycle.md', 957, '`:248-323`', '`commands/dark-factory-code-review.md:248-323`'),
('docs/run-lifecycle.md', 958, '`:325-374`', '`commands/dark-factory-code-review.md:325-374`'),
('docs/run-lifecycle.md', 966, '`:37-56`', '`commands/dark-factory-revise-advisory.md:37-56`'),
('docs/run-lifecycle.md', 970, '`:60-202`', '`commands/dark-factory-revise-advisory.md:60-202`'),
('docs/run-lifecycle.md', 1435, '`:213-214`', '`commands/dark-factory-code-review.md:213-214`'),
('docs/run-lifecycle.md', 1447, '`:546-550`', '`commands/dark-factory-conformance.md:555-559`'),
('docs/run-lifecycle.md', 1440, '(`:456`, `:514`)', '(`commands/dark-factory-conformance.md:523`, `commands/dark-factory-conformance.md:465`)'),
EOF
```

- [ ] **Step 3: Accept (15 spans).**

```bash
while IFS= read -r c; do
  python3 scripts/docs_refs_check.py --accept docs/run-lifecycle.md "$c" || exit 1
done <<'EOF'
commands/dark-factory-code-review.md:53-55
commands/dark-factory-code-review.md:67-72
commands/dark-factory-code-review.md:104-128
commands/dark-factory-code-review.md:135-156,325-374
commands/dark-factory-code-review.md:188-195
commands/dark-factory-code-review.md:217-230
commands/dark-factory-code-review.md:234-246
commands/dark-factory-code-review.md:248-323
commands/dark-factory-code-review.md:325-374
commands/dark-factory-revise-advisory.md:37-56
commands/dark-factory-revise-advisory.md:60-202
commands/dark-factory-code-review.md:213-214
commands/dark-factory-conformance.md:523
commands/dark-factory-conformance.md:465
commands/dark-factory-conformance.md:555-559
EOF
```

- [ ] **Step 4: Rederive and verify pass.**

```bash
python3 scripts/docs_refs_check.py --rederive docs/run-lifecycle.md
python3 scripts/docs_refs_check.py docs/run-lifecycle.md docs/scheduler.md docs/features.md docs/configuration.md
grep -c '^  - doc' docs/.citation-lock.yaml
```

Expected: both runs pass and nothing is updated; then `141`.

- [ ] **Step 5: Commit and push.**

```bash
git add docs/run-lifecycle.md docs/.citation-lock.yaml
git commit -m "docs(#666): rewrite run-lifecycle.md D3/D4 and findings 11-12 bare spans"
timeout 30 git push -u origin HEAD || echo "WARN: push failed; continuing on the local commit"
```

### Task 8: Final gates, report and push

**Files:** none changed. Verification and reporting only.

- [ ] **Step 1: The exit condition (requirement 10).**

```bash
python3 scripts/docs_refs_check.py docs/run-lifecycle.md docs/scheduler.md docs/features.md docs/configuration.md; echo "rc=$?"
grep -c 'seeded: true' docs/.citation-lock.yaml
```

Expected: `Docs reference check passed for 4 doc(s).` with no "locked at seed" line, `rc=0`,
and `0`.

- [ ] **Step 2: No bare span follows a `commands/*.md` citation.** The span's continued file
  is taken to be the most recent resolvable path on the same line, or earlier in the same
  `#` section.

```bash
python3 - <<'EOF'
import re, sys
sys.path.insert(0, "scripts")
import docs_refs_check as d
from pathlib import Path
idx = d._index(d._repo_files(Path(".")))
bare = re.compile(r"^:\d")
bad = 0
for doc in ("docs/configuration.md", "docs/features.md", "docs/run-lifecycle.md"):
    last = None
    for ln, line in enumerate(open(doc, encoding="utf-8").read().splitlines(), 1):
        if line.startswith("#"):
            last = None
        for span in d._SPAN.findall(line):
            if bare.match(span):
                if last and d._COVERED.fullmatch(last):
                    print(f"{doc}:{ln}: `{span}` follows {last}"); bad += 1
                continue
            r = d._resolve(span, idx)
            if r and not r[3]:
                last = r[2]
print("bare spans after a commands/*.md citation:", bad)
EOF
```

Expected: `bare spans after a commands/*.md citation: 0`. (At c7ebf5b the same scan reports
25. The other 47 audited spans hide behind an intervening path such as `dedupe_oos.py`,
which is why the audit table, not this heuristic, is the authoritative list.)

- [ ] **Step 3: `--rederive` added nothing, and the lock is exactly the audited set
  (requirement 11).**

  First write the expected list (79 keys: every corrected, widened or rewritten final
  citation from the audit table that was not already a key at the baseline):

```bash
cat > /tmp/df666/expected-added.txt <<'EOF'
docs/configuration.md|commands/dark-factory-conformance.md|78-79
docs/configuration.md|commands/dark-factory-plan.md|277-277
docs/configuration.md|commands/dark-factory-plan.md|282-282
docs/configuration.md|commands/dark-factory-plan.md|290-292
docs/features.md|commands/ceiling-revisit.md|104-109
docs/features.md|commands/dark-factory-code-review.md|174-177
docs/features.md|commands/dark-factory-code-review.md|306-306
docs/features.md|commands/dark-factory-conformance.md|182-182
docs/features.md|commands/dark-factory-conformance.md|209-209
docs/features.md|commands/dark-factory-conformance.md|211-211
docs/features.md|commands/dark-factory-conformance.md|278-282
docs/features.md|commands/dark-factory-conformance.md|285-285
docs/features.md|commands/dark-factory-conformance.md|313-341
docs/features.md|commands/dark-factory-conformance.md|360-534
docs/features.md|commands/dark-factory-conformance.md|450-450
docs/features.md|commands/dark-factory-conformance.md|491-491
docs/features.md|commands/dark-factory-conformance.md|610-633
docs/features.md|commands/dark-factory-conformance.md|756-756
docs/features.md|commands/dark-factory-docs-conformance.md|174-178
docs/features.md|commands/dark-factory-implement.md|67-67
docs/features.md|commands/dark-factory-plan.md|233-234
docs/features.md|commands/dark-factory-plan.md|82-82
docs/features.md|commands/dark-factory-refine.md|85-85
docs/features.md|commands/dark-factory-validate.md|141-151
docs/run-lifecycle.md|commands/dark-factory-code-review.md|104-128
docs/run-lifecycle.md|commands/dark-factory-code-review.md|135-156
docs/run-lifecycle.md|commands/dark-factory-code-review.md|188-195
docs/run-lifecycle.md|commands/dark-factory-code-review.md|213-214
docs/run-lifecycle.md|commands/dark-factory-code-review.md|217-230
docs/run-lifecycle.md|commands/dark-factory-code-review.md|234-246
docs/run-lifecycle.md|commands/dark-factory-code-review.md|248-323
docs/run-lifecycle.md|commands/dark-factory-code-review.md|325-374
docs/run-lifecycle.md|commands/dark-factory-code-review.md|53-55
docs/run-lifecycle.md|commands/dark-factory-code-review.md|67-72
docs/run-lifecycle.md|commands/dark-factory-conformance.md|145-221
docs/run-lifecycle.md|commands/dark-factory-conformance.md|209-209
docs/run-lifecycle.md|commands/dark-factory-conformance.md|294-341
docs/run-lifecycle.md|commands/dark-factory-conformance.md|348-358
docs/run-lifecycle.md|commands/dark-factory-conformance.md|360-534
docs/run-lifecycle.md|commands/dark-factory-conformance.md|465-465
docs/run-lifecycle.md|commands/dark-factory-conformance.md|523-523
docs/run-lifecycle.md|commands/dark-factory-conformance.md|536-591
docs/run-lifecycle.md|commands/dark-factory-conformance.md|555-559
docs/run-lifecycle.md|commands/dark-factory-conformance.md|593-688
docs/run-lifecycle.md|commands/dark-factory-conformance.md|60-62
docs/run-lifecycle.md|commands/dark-factory-conformance.md|602-605
docs/run-lifecycle.md|commands/dark-factory-conformance.md|689-780
docs/run-lifecycle.md|commands/dark-factory-conformance.md|781-821
docs/run-lifecycle.md|commands/dark-factory-conformance.md|81-141
docs/run-lifecycle.md|commands/dark-factory-docs-conformance.md|170-200
docs/run-lifecycle.md|commands/dark-factory-docs-conformance.md|202-246
docs/run-lifecycle.md|commands/dark-factory-docs-conformance.md|248-308
docs/run-lifecycle.md|commands/dark-factory-docs-conformance.md|72-75
docs/run-lifecycle.md|commands/dark-factory-docs-conformance.md|83-168
docs/run-lifecycle.md|commands/dark-factory-implement.md|101-110
docs/run-lifecycle.md|commands/dark-factory-implement.md|112-130
docs/run-lifecycle.md|commands/dark-factory-implement.md|145-216
docs/run-lifecycle.md|commands/dark-factory-implement.md|218-291
docs/run-lifecycle.md|commands/dark-factory-implement.md|293-480
docs/run-lifecycle.md|commands/dark-factory-implement.md|482-499
docs/run-lifecycle.md|commands/dark-factory-implement.md|54-99
docs/run-lifecycle.md|commands/dark-factory-plan.md|139-212
docs/run-lifecycle.md|commands/dark-factory-plan.md|214-271
docs/run-lifecycle.md|commands/dark-factory-plan.md|254-268
docs/run-lifecycle.md|commands/dark-factory-plan.md|273-411
docs/run-lifecycle.md|commands/dark-factory-plan.md|413-545
docs/run-lifecycle.md|commands/dark-factory-plan.md|56-137
docs/run-lifecycle.md|commands/dark-factory-refine.md|114-150
docs/run-lifecycle.md|commands/dark-factory-refine.md|152-174
docs/run-lifecycle.md|commands/dark-factory-refine.md|176-230
docs/run-lifecycle.md|commands/dark-factory-refine.md|232-298
docs/run-lifecycle.md|commands/dark-factory-refine.md|53-59
docs/run-lifecycle.md|commands/dark-factory-refine.md|63-94
docs/run-lifecycle.md|commands/dark-factory-revise-advisory.md|37-56
docs/run-lifecycle.md|commands/dark-factory-revise-advisory.md|60-202
docs/run-lifecycle.md|commands/dark-factory-validate.md|139-182
docs/run-lifecycle.md|commands/dark-factory-validate.md|184-192
docs/run-lifecycle.md|commands/dark-factory-validate.md|194-211
docs/run-lifecycle.md|commands/dark-factory-validate.md|85-113
EOF
wc -l < /tmp/df666/expected-added.txt
```

  Then diff the lock keys against the merge-base:

```bash
git show "$(git merge-base origin/main HEAD)":docs/.citation-lock.yaml > /tmp/df666/base-lock.yaml
python3 - <<'EOF'
import sys
sys.path.insert(0, "scripts")
import docs_refs_check as d
from pathlib import Path
new = d._load_lock(Path("docs/.citation-lock.yaml"))
old = d._load_lock(Path("/tmp/df666/base-lock.yaml"))
fmt = lambda k: f"{k[0]}|{k[1]}|{k[2]}-{k[3]}"
added = {fmt(k) for k in set(new) - set(old)}
expected = set(open("/tmp/df666/expected-added.txt").read().split())
print("added", len(added), "removed", len(set(old) - set(new)), "seeded", sum(e.seeded for e in new.values()))
print("unexpected:", sorted(added - expected) or "none")
print("missing:", sorted(expected - added) or "none")
EOF
```

Expected: `79`, then from the Python block: `added 79 removed 18 seeded 0`,
`unexpected: none` and `missing: none`. (If Task 0 found drift and rows were re-audited,
adjust this list to match those rows first, and say so in `implementation.md`.)

- [ ] **Step 4: Scope fence.**

```bash
git diff --stat "$(git merge-base origin/main HEAD)" HEAD -- . ':!docs/superpowers' ':!docs/archive'
```

Expected: exactly four files, `docs/.citation-lock.yaml`, `docs/configuration.md`,
`docs/features.md` and `docs/run-lifecycle.md`, and nothing under `commands/`, `scripts/`,
`workflows/`, `.github/` or `.archon/memory/`.

- [ ] **Step 5: Sanity tests of the checker (no behavior change expected).**

```bash
PYTHONPATH=scripts python -m pytest tests/test_docs_refs_check.py -q
```

Expected: all pass.

- [ ] **Step 6: Push.**

```bash
timeout 30 git push -u origin HEAD || echo "WARN: push failed; push-and-pr will push the branch"
```

- [ ] **Step 7: Publish the "dropped / removed" list** (acceptance criterion; the PR body
  itself is generated by `push-and-pr`). Write it to an artifact, post it on the issue, and
  paste the same text at the very top of `$ARTIFACTS_DIR/implementation.md` (Phase 6):

```bash
cat > "$ARTIFACTS_DIR/citation-audit-dropped.md" <<'MD'
## Citation audit (#666): citations whose line number was dropped (step 1.4)

- `docs/run-lifecycle.md:1355`: `commands/dark-factory-validate.md:91-118` (pre-#551 line
  numbers) → `commands/dark-factory-validate.md`. The in-command `blast.md` /
  `HUMAN_REQUIRED` `exit 1` block was removed by #551 (804eaf9); no current equivalent.
  Aside removed.
- `docs/run-lifecycle.md:1366`: `commands/dark-factory-validate.md:104-107` (pre-#551) →
  `commands/dark-factory-validate.md`. The "Validate issue #N" text was removed by #551;
  zero occurrences today. Aside removed.

## Bare spans removed (step 2)

None. All 72 bare spans continuing a `commands/*.md` file were rewritten as full,
accepted citations (the issue counted 31; see the plan's re-derived counts).

Please copy these two sections into the PR description (`push-and-pr` generates the body).
MD
python3 dark-factory/scripts/factory_core/providers/cli.py tracker add-comment --id 666 \
  --body-file "$ARTIFACTS_DIR/citation-audit-dropped.md" \
  || echo "WARN: issue comment failed; the list is still in implementation.md and the Task 4 commit message"
```

Expected: the comment posts (or a warning prints). The same two sections head
`implementation.md`.
