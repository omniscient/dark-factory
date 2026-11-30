# Cover Rotation Edge Cases Left Open by #652

**Issue:** #680

---

## Overview / problem statement

#652 ("keep factory stats forever": non-deleting, numbered rotation for the model-proxy
request ledger and the GraphQL cost log) merged via PR #679 (commit `3fabf07`). Its code
review and the operator's independent review raised five low-severity findings, none of
which blocked that merge. #680 is the follow-up to close them. Per the issue, **scope is
tests and doc/comment fixes only** — no gate, breaker or budget surface changes, and (per
this phase's own scope boundary) no code or test file is edited during refinement; this spec
describes what the plan/implement phases should do.

One of the five findings (reader-bound documentation) turns out to already be satisfied on
`main`. One production fix most of the findings worried about (`_gz_matches`, closing the
"planted/truncated `.gz` costs real rows" risk) already landed in commit `419227b`, also
already on `main` via PR #679. What's left is genuinely test-and-comment work, confirmed by
reading the current code and git history rather than assumed from the issue text alone.

## Requirements (from Q&A)

Five findings, each resolved below with the product owner during brainstorming:

1. **Duplicate rows after a killed rotation** (test-only, no production change). The crash
   window is `_compress()`'s W4 swap in `scripts/factory_core/rotation.py`: after
   `os.link(temporary, gz)` succeeds (`linked = True`) but before `_unlink_quietly(plain)`
   runs, a kill leaves both the plain generation and its matching `.gz` on disk. Reading the
   code shows this is already safe:
   - **Write side:** the next `_recover()` pass, or a later `_compress()` call for the same
     generation number, removes the stale plain file once `_gz_matches(gz, plain.st_size)`
     is true — which it always is for a `.gz` the real `_compress()` produced.
   - **Read side:** `run_record._iter_ledger_paths` (`run_record.py:943`,
     `found[number].get("plain") or found[number]["gz"]`) yields exactly one path per
     generation number, preferring plain. Every ledger reader goes through it; nothing reads
     both forms of one generation number and sums their rows. The cost log has no generation
     reader at all.
   Requirement: add tests that interrupt a *real* `_compress()` call (not hand-planted
   files) right after the link, and prove (a) no reader double-counts while both forms
   exist, and (b) the state converges to just the `.gz` on the next pass. If either test
   fails, fixing the window becomes in-scope for the implement phase (see "Fallback" under
   Architecture), but reading the code predicts this will not be needed.

2. **The regular-file guard is untested.** `open_regular()` and `locked()` in `rotation.py`
   have no *direct* test — only indirect coverage through `cost_log.log_call()` and
   `model_proxy.append_ledger()`'s wrappers. Requirement: a new test module,
   `tests/test_factory_core_rotation.py` (matching the repo's `test_factory_core_<module>.py`
   convention used for `board.py`, `breaker.py`, `cli.py`, `deconflict.py`,
   `error_signature.py`, `identity.py`, `rescue.py`, `session_window.py` — `cost_log.py` and
   `run_record.py` predate that convention and are the exceptions, not the rule to follow),
   with direct, parametrized unit tests of both primitives.

3. **The `_gz_matches` commit message overclaims.** Commit `419227b`'s message states the
   ISIZE-plus-magic-byte check in positive terms that read as stronger than they are. The
   commit message itself is immutable; the fix is to make the integrity-vs-authenticity
   distinction explicit in the code's own docstring/comments, consistent with
   `rotation.py`'s module docstring, which already names a planted file as an in-scope
   threat ("any of these names can be planted").

4. **The since_epoch wiring is untested.** `_run_start_epoch()` is unit-tested in isolation
   (`test_ledger_scan_window_is_anchored_to_the_run_start`), and `record_outcome()`'s
   since_epoch bound is tested in isolation (`test_record_outcome_bounds_the_ledger_scan`,
   where no `current-run.json`/`input.json` exists, so the anchor falls back to
   `time.time()`) — but no test connects them end to end. Requirement: a new test in
   `tests/test_preview_helper.py` that ages `current-run.json` and proves `record_outcome`'s
   actual bound is anchored to it, including a row-count assertion (not just a mocked-kwarg
   assertion) so a correct-looking spy can't mask a wrong window.

5. **Reader-bound documentation.** Already satisfied. `docs/configuration.md:559` (the
   "Ledger and cost-log generations (#652)" section): "A generation over twice
   `MODEL_PROXY_MAX_BYTES`, or over 200 MiB when the variable is set lower, is skipped with
   one log line, so lowering the variable does not hide generations rotated before." This
   states exactly the floor `run_record._generation_bound()` implements
   (`run_record.py:963-967`, `2 * max(MAX_LEDGER_BYTES, DEFAULT_MAX_LEDGER_BYTES)`) and why.
   No doc change. (Naming the private `_generation_bound()` function in an operator-facing
   doc was considered and rejected — see Alternatives.)

## Architecture / approach

### Finding 1 — interrupted-swap test (rotation.py + run_record.py)

In `tests/test_factory_core_rotation.py`:
- Build a small ledger-shaped plain generation file.
- Monkeypatch `rotation._unlink_quietly` to raise a sentinel exception only when called with
  the plain generation's path (the temporary file's own `_unlink_quietly` call, which runs
  first inside the same `with lock():` block, must still succeed normally).
- Call `rotation._compress(path, number, threshold, lock)` directly — not
  `compress_and_recover()`, which wraps the whole call in `except Exception`, swallowing the
  interruption. Wrap the call in `pytest.raises(<sentinel>)`.
- Assert afterward: both `<name>.<N>` and `<name>.<N>.gz` exist; `rotation._gz_matches(gz,
  plain_size)` is `True`; no `<name>.<N>.gz.tmp.*` remains.
- Remove the monkeypatch. Run a recovery pass (`rotation._recover(...)` with a `created`
  value that is not `number`, or a later `compress_and_recover()` call). Assert only
  `<name>.<N>.gz` remains and its decompressed bytes equal the original plain file's bytes.

In `tests/test_run_record.py` (additive; `test_plain_preferred_when_both_forms_exist` stays
unchanged as the hand-planted-files variant of this same guarantee):
- Produce the same both-forms state with that real interrupted `_compress()` call, not
  hand-planted files.
- Assert `run_record._read_ledger_rows(...)` returns each row exactly once, both with no
  `since_epoch` and with a `since_epoch` older than the generation — the swap's `os.utime`
  call puts the plain file's mtime onto the `.gz`, so the window filter must not drop it.

**Fallback.** If either test shows a double count or a failure to converge, the implement
phase fixes that window in `rotation.py`, scoped to the swap/recovery code only, touching no
`gate_*`, breaker, budget or `deploy/**` surface — the issue's "Otherwise fix the window"
clause. Reading the code predicts this branch will not be taken.

### Finding 2 — direct primitive tests (new test module)

New file `tests/test_factory_core_rotation.py`. Parametrize over `{fifo, symlink, directory}`
x `{a generation name (e.g. "<ledger>.1"), the lock name (rotation.lock_path(<ledger>))}`:
- `open_regular(path)` returns `None`, does not block, does not raise, and (for the symlink
  case) does not follow the link to read the link target. Use the `deadline` fixture pattern
  from `test_cost_log.py`/`test_factory_model_proxy.py` (a `SIGALRM`-based guard) so a
  regression that reintroduces a blocking open fails fast instead of hanging CI.
- `with rotation.locked(lock_file, timeout=<small value>, create=True) as held:` yields
  `held is False`, well under `timeout`, and raises nothing; the planted name is neither
  replaced nor followed.
- A positive control in the same module: a real regular file is accepted by `open_regular()`
  and is lockable by `locked()` — so the refusal assertions can't pass trivially (e.g. from a
  typo that makes every case "pass" by returning `None`/`False` unconditionally).

Finding 1's interrupted-swap test (above) lives in this same new module, next to these tests,
since both call `rotation.py`'s primitives directly rather than through a wrapper.

### Finding 3 — docstring/comment fix (rotation.py, comment-only)

Amend `_gz_matches()`'s docstring in `scripts/factory_core/rotation.py` to state the
integrity/authenticity distinction explicitly. Current text:

```python
def _gz_matches(gz, size: int) -> bool:
    """True when gz is a regular gzip file whose trailer records `size` uncompressed bytes
    (ISIZE, mod 2**32): the check before a plain generation is removed in favour of a .gz this
    call did not create. A planted, truncated or foreign .gz fails it and the plain file stays."""
```

New text (the implement phase may adjust wording, but must preserve this distinction):

```python
def _gz_matches(gz, size: int) -> bool:
    """True when gz is a regular gzip file whose trailer records `size` uncompressed bytes
    (ISIZE, mod 2**32): the check before a plain generation is removed in favour of a .gz this
    call did not create. This proves integrity — the trailer is consistent with the plain
    file's size — not authenticity: a forged .gz crafted with a matching magic number and
    trailer, but unrelated content, still passes. A planted, truncated or foreign .gz that
    fails the check leaves the plain file in place."""
```

No behavior change; `_recover()`'s docstring and the W4 inline comment in `_compress()`
already just point at `_gz_matches` by name and don't independently overclaim, so they need
no edit unless the implement phase judges the new wording reads better echoed there too.

### Finding 4 — since_epoch wiring test (preview_helper.py, test-only)

New test in `tests/test_preview_helper.py`, using the existing `_record`/`_ledger`/
`_ok_result_file` helpers already in that file:
- Write `_ok_result_file(tmp_path)` (as today), then write `current-run.json` into the same
  `tmp_path` (the directory `_run_start_epoch` reads — `preview_helper.py:491-497`), with
  `os.utime` set to `run_start = time.time() - 3 * 3600`.
- Plant one ledger generation at mtime `run_start - 0.5 * 3600` (i.e. `now - 3.5h` — inside
  the anchored window, outside a "now"-anchored one: must be counted) and one at mtime
  `run_start - 2 * 3600` (i.e. `now - 5h` — older than the anchored cutoff: must be
  skipped).
- Spy on `run_record._read_ledger_rows`'s `since_epoch` kwarg, same pattern as the existing
  `test_record_outcome_bounds_the_ledger_scan`, and assert it equals `pytest.approx(run_start
  - ph.LEDGER_SCAN_WINDOW_SECONDS)` — not a `time.time()`-anchored value.
- Assert the resulting row count (e.g. via the same `cli_preflight_rows`-style detail field
  the existing bound test reads) reflects exactly the planted split: the `now - 3.5h`
  generation counted, the `now - 5h` one not. This row-count assertion is required in
  addition to the spied kwarg, so a spy that happens to return the right-looking value can't
  mask a window that is actually still "now"-anchored underneath.

Leave `test_ledger_scan_window_is_anchored_to_the_run_start` and
`test_record_outcome_bounds_the_ledger_scan` unchanged; this is additive. `current-run.json`
vs `input.json` precedence is already covered by the former, so this test only needs
`current-run.json`.

### Finding 5 — no change

Verified against `main`: `docs/configuration.md:559` already documents the bound. No file
is touched for this finding.

## Files touched

| File | Change |
|---|---|
| `tests/test_factory_core_rotation.py` | **New.** Direct unit tests for `rotation.open_regular()` and `rotation.locked()` refusing a FIFO/symlink/directory at a generation name and at the lock name, plus a positive control (finding 2); the interrupted-`_compress()` swap test (finding 1, write side) |
| `tests/test_run_record.py` | Additive: a new test asserting no double-counted row when a real interrupted `_compress()` leaves both forms of one generation on disk (finding 1, read side) |
| `tests/test_preview_helper.py` | Additive: a new test anchoring `record_outcome`'s `since_epoch` bound to an aged `current-run.json`, with a row-count assertion (finding 4) |
| `scripts/factory_core/rotation.py` | `_gz_matches()`'s docstring: integrity vs. authenticity, made explicit (finding 3) |

Not touched: `docs/configuration.md` (finding 5, already correct), every `gate_*`, the
breaker, budgets, `deploy/**`, `.github/workflows/**`, `scheduler.sh`, `entrypoint.sh`, and
any production code path other than the one docstring in `rotation.py`.

## Test plan

| Finding | Test | Asserts |
|---|---|---|
| 1 (write side) | `tests/test_factory_core_rotation.py::test_compress_interrupted_after_the_link_leaves_a_matching_pair` | both forms exist after the interrupted `_compress()`; `_gz_matches` true; no stray temporary |
| 1 (convergence) | same module, continued (or a second test) | a later recovery/compress pass leaves only the `.gz`, bytes-identical to the original plain file |
| 1 (read side) | `tests/test_run_record.py::test_reader_does_not_double_count_after_an_interrupted_swap` | `_read_ledger_rows` returns each row exactly once, with and without a `since_epoch` older than the generation |
| 2 | `tests/test_factory_core_rotation.py::test_open_regular_refuses_a_planted_non_regular_file` (parametrized fifo/symlink/directory x generation-name/lock-name) | `open_regular()` returns `None`, never blocks, never raises, never follows a symlink |
| 2 | `tests/test_factory_core_rotation.py::test_locked_refuses_a_planted_non_regular_lock_file` (parametrized fifo/symlink/directory) | `locked()` yields `False` well under its timeout, never raises, never replaces or follows the planted name |
| 2 (control) | same module | a real regular file is accepted by `open_regular()` and is lockable by `locked()` |
| 3 | n/a (doc/comment fix; `grep`-checked by the plan/conformance review that the new sentence is present) | — |
| 4 | `tests/test_preview_helper.py::test_record_outcome_anchors_the_scan_to_the_run_start_not_now` | the `since_epoch` kwarg passed to `_read_ledger_rows` equals `run_start - LEDGER_SCAN_WINDOW_SECONDS`; the row count reflects a generation inside that window being counted and one outside it being skipped |
| 5 | none (already covered) | — |

Guards (existing tests that must keep passing unmodified):
`test_rotation_killed_between_link_and_unlink_duplicates_no_row` (W1/W2, a different window
from finding 1's W3/W4), `test_plain_preferred_when_both_forms_exist` (the hand-planted
variant of finding 1's read-side guarantee, kept as-is),
`test_ledger_scan_window_is_anchored_to_the_run_start`,
`test_record_outcome_bounds_the_ledger_scan`.

## Alternatives considered

- **Add the finding-1 and finding-2 tests to the existing `tests/test_cost_log.py` /
  `tests/test_factory_model_proxy.py` files instead of a new module.** Rejected: those files'
  existing coverage of `rotation.py` is deliberately at the wrapper level
  (`log_call`/`append_ledger`); finding 2 is specifically about testing `open_regular`/
  `locked` directly, and mixing direct-primitive tests into a wrapper's test file would blur
  that distinction for future readers.
- **Name the new module `tests/test_rotation.py`** (mirroring `rotation.py`'s own name, the
  simplest reading of finding 2's wording). Rejected: the repo's actual convention for
  `scripts/factory_core/*.py` modules without a long-established exception is
  `test_factory_core_<module>.py` (eight existing examples); `cost_log.py`/`run_record.py`
  predate that convention and are exceptions, not a second rule to extend.
  `tests/test_factory_core_rotation.py` matches the live majority pattern.
- **Name `_generation_bound()` explicitly in `docs/configuration.md`** (finding 5). Rejected:
  the existing sentence already states the behaviour and its reason without naming the
  private function; naming it would add an internal implementation detail to an
  operator-facing doc and would go stale if the function is renamed or moved.
- **Treat finding 1 as requiring a production fix up front**, given the issue's "Otherwise
  fix the window" wording. Rejected for the initial approach: reading the code (write-side
  `_gz_matches` convergence, read-side `_iter_ledger_paths`'s plain-preference) shows the
  window is already closed by commit `419227b`. The spec keeps the fallback explicit so the
  implement phase still fixes it if the new tests disagree with this reading.

## Open questions (non-blocking)

- Whether the finding-1 convergence assertion (recovery pass after the interrupted swap)
  belongs in the same test function as the interruption assertion, or as a separate test —
  left to the implement phase's judgment; both are specified above as one scenario.

## Assumptions (flagged)

- `scripts/factory_core/rotation.py`'s `_compress()`/`_recover()`/`open_regular()`/`locked()`
  signatures, and `run_record._iter_ledger_paths`'s plain-preference, are as read on this
  branch at commit `c7ebf5b` (this branch's base) and are not expected to change before this
  ticket's plan/implement phases run.
- `LEDGER_SCAN_WINDOW_SECONDS == 3600 + 60` and `MAX_LEDGER_FILE_BYTES == 128 * 1024 * 1024`
  (`scripts/factory_core/preview_helper.py:50,58`) are read as current constants; the new
  finding-4 test should reference the named constants, not re-derive their literal values, so
  it does not need updating if they change.
- No `tests/test_*.sh` script or `.github/workflows/ci.yml` change is needed: all new tests
  are pytest in files CI already collects via `pytest tests/ -v`.
