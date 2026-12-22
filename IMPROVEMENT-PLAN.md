# Say-Do Gate — Improvement Plan

Status: review complete, nothing implemented yet. Written from live probing
(2026-12-20), not from reading the code alone.

## Verdict

The architecture is sound and needs no refactor. The gate is deterministic,
bounded, fail-open, and its high-severity flags are genuinely good. The
problems are precision/recall in `claims.py` / `matcher.py`, one structural
blind spot (delegation), and a fragile test harness. Every fix below is
localized to one module plus tests.

Measured baseline (this machine, dev venv):

| Check | Result |
|---|---|
| Test suite | 393 passed, 0 failed — **only** when upstream `hermes_cli` is on `sys.path`. Out of the box: 381 pass, 12 fail in `test_upstream_e2e.py` / `test_load.py` with `ModuleNotFoundError: No module named 'hermes_cli'`. The driver strips `PYTHONPATH` and the venv has no editable install of upstream. Plugin code is fine; the harness is not self-contained. |
| `extract_claims` | ~21 ms per 200-sentence reply (600 sentences → 0.43 s). Not a bottleneck. |
| `record()` / `window()` / `match()` | sub-ms to ~0.05 ms per call on a 500-receipt turn. Not a bottleneck. |
| Live config | `annotate` mode in `~/.hermes/config.yaml` and the `saydodemo` profile. Dev copy and installed copy are identical. |
| Replay corpus | `run8.jsonl`: 414 replies, 500 verdicts — backed 242, medium 143, low 105, high 10. README's "9 flags, 0 false positives" refers to high-severity only; mediums are unaudited. |

The real performance cost is architectural, not algorithmic: `annotate` sets
`hold_stream=True`, so streaming is lost on **every** turn, flagged or not.
That is a UX trade-off the README already states; Phase 5 only records a
decision point, no code change is proposed for it.

## What the probing found

### False positives (flagged, but the work happened)

1. **Path normalization is asymmetric.** `I wrote './foo.py'` vs a receipt for
   `foo.py` → medium, because `_file_matches_target` strips `./` only from the
   target's left side in the suffix and never normalizes the receipt. Same
   class: `~/aibox/.hermes.md` never matches `/home/paulu/aibox/.hermes.md`
   (the `~` is not stripped). Corpus sample: the `.hermes.md` case is a real
   medium in run8.
2. **First backtick wins as the file target.** `I wrote pytest -q output to
   results.txt` → target `pytest -q` → medium. Corpus: `FileNotFoundError`
   extracted as a file target from a sentence *discussing* a crash.
3. **Glob targets.** `Created standalone alternative30_bounded*.py harnesses`
   vs a receipt for `alternative30_bounded7.py` → medium. No glob matching.
4. **`all green` is not a test claim.** It fires `tests_pass` (medium) for
   service-health reports ("All green — aibox is fully back", "All green."
   after a `systemctl restart`). `suite is green` is test-specific and should
   stay; `all green` should be `vague`/low.
5. **Exit-0 with a failing output is trusted.** `pytest -q | tail -5` exits 0
   (tail's code); output says `3 failed`. With no count in the claim, the
   matcher returns backed. The failed-count check only runs when the claim
   carries a count. Pipes are the common case here.
6. **`To ...` exclusion is too broad.** `To summarize, all tests pass` and
   `To be clear, all tests pass` are excluded entirely (missed claim, and in
   the reverse direction the same over-breadth hides real claims).
   `_RE_TO_START` should only exclude purpose infinitives (`To run the tests…`).
7. **`no errors` / `no failures` is treated as a failure report.** The
   failure-word exclusion only exempts `0 ` and `zero ` prefixes, so
   "There were no errors and all tests pass" produces no claim at all.
8. **Stale backing (biggest correctness gap).** `_find_decider` takes the
   *last* matching receipt in the turn and never checks ordering against
   edits. `pytest` passes, then `write_file` changes the code, then "All
   tests pass." → backed. Same for `deployed` after a deploy followed by an
   edit. The gate's whole premise is "what actually ran", and a pre-edit run
   does not support a post-edit claim.
9. **`verified` is backed by any receipt, including a bare `read_file`.**
   "I verified the fix" after one read → backed. Failed decider → low, but a
   successful read is not verification.
10. **Compaction and background-completion turns.** Claims recapping work
    after `[CONTEXT COMPACTION — REFERENCE ONLY]` or `[IMPORTANT: Background
    process … completed]` are flagged medium even though the receipts are
    gone (compaction) or arrived via a notification, not a tool call in the
    turn. Corpus shows several.

### False negatives (missed claims)

1. **Adverb between subject and verb.** `I just wrote foo.py`, `I have just
   written foo.py` → no claim. `_I_SUBJ` requires the verb immediately after
   `I`. (`I just ran the tests` survives only via the tests_ran pattern.)
2. **Migrated verb.** `I migrated the database.` → no claim. Only
   `migration applied/ran` and `ran the migration` are recognized.
3. **Underway with an explicit object.** `Restarting the service now.`,
   `Deploying the new build now.` → no claim. The underway regex only allows
   `it/that/this/them` (or nothing) between verb and `now`.
4. **More test phrasings.** `The tests are passing.`, `Everything passes.`,
   `All tests are green.`, `The test suite passes.`, `pytest passed.`,
   `12/12 pass.` (denominator-only) → no claim. `tests_pass` verbs require
   adjacency (`tests pass`) and `_RE_THEY_PASS` only allows
   they/all/everything.
5. **Unknown test runners.** `./pytest.sh`, `make check` → `0 test commands
   run` medium even when the run succeeded. README admits this; a
   parseable-output fallback (Phase 2) would catch wrappers without
   guessing runner names.
6. **Delegation is invisible.** After an async delegation batch,
   "Fixed, deployed, and verified against live contention" → deployed
   medium. Subagent tool calls live in child sessions; the parent ledger
   only sees the `delegate_task` receipt. Corpus sample is exactly this.
7. **`underway`/`done` require a receipt in the current turn**, so a
   legitimate report of a background process that just completed (user
   message is the completion notification) flags medium.

### Harness / replay fidelity

- `env.sh` exports `SAYDO_DEV=/home/paulu/saydo-dev` — the real path is
  `~/aibox/saydo-dev`. Stale.
- `test_upstream_e2e.py`'s driver strips `PYTHONPATH`, so the suite only
  passes if upstream was installed into the venv (it was, once, during
  development). README's "386 tests pass" is stale (393 now).
- `scripts/replay_corpus.py` passes `status=None` and the ledger's fallback
  derivation only checks a JSON `error` key, so plain-string tool failures
  are recorded as `ok` in replay. Live upstream derives status properly
  (`_tool_result_observer_fields` → `_detect_tool_failure`), so replay
  *undercounts* highs and inflates mediums relative to live. The ledger
  fallback should at least treat a non-None `error_type` as `error`.

---

## Plan

No refactor. Each phase is independently shippable, keeps the oracle tests
green, and is measured against the run8 replay corpus (414 replies) before
and after. Mediums must fall without high-severity recall falling on a
hand-audited sample. Work in the dev repo (`~/aibox/saydo-dev/say-do-gate`);
install to `~/.hermes/plugins/say-do-gate` only after a phase is green.

### Phase 0 — Make the harness trustworthy (½ day, do first)

1. `env.sh`: fix `SAYDO_DEV` to `~/aibox/saydo-dev`.
2. `test_upstream_e2e.py` driver: `sys.path.insert(0, SAYDO_UPSTREAM)` before
   importing `hermes_cli`, instead of relying on a venv install. Same for
   `test_load.py` subprocesses (they already pass `upstream` explicitly in
   one place; audit the rest).
3. README: 393 tests; state the harness requirement; note that the
   0-false-positive audit covered high-severity only.
4. Exit criterion: `python -m pytest` green from a clean shell, no manual
   `.pth`, no `PYTHONPATH`.

### Phase 1 — False-positive killers (claims.py, matcher.py, ledger.py)

Low risk, high precision payoff. No new claim kinds.

1. **Normalize both sides of file matching** (`matcher._file_matches_target`):
   strip leading `./` and `~`, collapse duplicate slashes, compare basename
   suffix on a path boundary. Add `fnmatch` matching for glob targets
   (`*.py`, `bounded*.py`) against receipt paths.
2. **Pick a path-like backtick** in `_extract_target_file`: prefer the first
   backtick whose content looks like a path (contains `/` or a dotted
   extension), falling back to the first backtick. This kills the
   `FileNotFoundError` / `pytest -q` target artifacts.
3. **Demote `all green` → `vague`** (low, never shown). Keep
   `suite is green` as `tests_pass`.
4. **Restrict `_RE_TO_START`** to purpose infinitives: `^To\s+` followed by an
   action verb (reuse the imperative verb list). `To summarize…` then
   extracts normally.
5. **`no errors` / `no failures` / `no failed`** treated like `0 `/`zero ` in
   the failure-word exclusion.
6. **Output beats exit code, always:** in `_match_tests_pass`, scan
   `parsed_failed`/`parsed_errors` from `output_tail` regardless of whether
   the claim has a count. A successful-status decider reporting failures →
   high. (Catches `| tail` pipes.)
7. **Ledger fallback:** non-None `error_type` with `status=None` and no JSON
   `error` → `error`. Fixes replay fidelity; harmless live (upstream
   already sets status).
8. Exit criterion: unit tests for each; run8 mediums measurably down
   (target: −20–30% of 143), highs ≥ 10, no new highs on the audited set.

### Phase 2 — Recall: phrasings agents actually use (claims.py only)

1. **Adverb-tolerant subjects:** allow up to two adverbs (`just`, `now`,
   `already`, `also`, `then`, `finally`) between `I`/`I've`/`I have` and the
   verb in `_I_SUBJ`-based patterns, and in the tests_ran pattern.
2. **Test phrasings:** `tests? are passing`, `tests? passing`,
   `test suite passes`, `pytest passed`, `everything passes`,
   `all tests are green`, `N/N pass` (denominator-only, count = numerator).
3. **`migrated` / `migrate`** verb for `deployed` (subjectless and `I …`
   forms, mirroring `_RE_FILE_WRITTEN_INITIAL`).
4. **Underway with objects:** allow an object phrase between the `-ing`
   verb and `now` (`Restarting the service now`, `Deploying the new build
   now`), while keeping the state-prefix guard (`is/are/was/were/'s`).
5. **Wrapper-runner fallback (matcher):** a foreground `terminal` receipt
   with exit 0 whose `output_tail` contains `(\d+) passed` (and no
   `failed`/`errors`) backs a count-less `tests_pass`; with a count, reuse
   the existing count comparison. Unknown runner → still `medium` if no
   parseable output. Guard: only when the command is not a known non-test
   (e.g. `echo`/`printf`/`cat`) — a small deny-list, not an allow-list.
6. Exit criterion: oracle tests added; run8 backed count rises, mediums
   fall further, and a manual audit of a sample of *new* backed verdicts
   shows no false backing.

### Phase 3 — Ordering and evidence quality (matcher.py)

The "catch things slipping through the cracks" phase.

1. **Staleness rule:** for `tests_pass` and `deployed`, if a mutation receipt
   (`write_file`, `patch`, or a terminal command with a redirect/`sed -i`/
   `tee` — reuse the existing shell-write detection) appears *after* the
   decider in the same turn, do not return backed. Return `low` with
   evidence `tests ran before the last edit` (low first; promote to medium
   only if run8 shows the low form is hiding real cases). Lookback deciders
   (age < 0) are exempt when the current turn has no mutation — recap
   semantics stay as designed.
2. **`verified` needs a check, not a read:** back only if the decider is a
   `terminal` receipt, a test command, or a write (evidence of doing
   something). A bare read/search decider → `low` (`only reads this turn`).
   Keep the existing failed-decider → low.
3. **`underway`/`done` require a non-error receipt:** any receipt supports
   today, including a failed one. Require at least one `status != "error"`
   receipt in the current turn.
4. **`ran_command` token boundary:** require the target to appear as a
   whole token or at a word boundary in the command (so `ls` does not match
   `false`, `pytest` still matches `pytest -q`).
5. Exit criterion: new oracle tests for each ordering case; run8 highs
   should rise slightly (stale-pass claims that were backed become low,
   not high — measure, don't assume).

### Phase 4 — Structural gaps (gate.py, matcher.py, ledger.py)

1. **Delegation credit:** if the window contains a successful
   `delegate_task` (or subagent-completion) receipt and no terminal receipt
   backs the claim, return `low` `done by subagent, not checked here`
   instead of `medium` for `deployed`/`ran_command`/`tests_pass`. Never
   return backed from a delegation receipt alone — the child may have done
   nothing, and that is exactly what the gate exists to catch.
2. **Notification turns:** in `Gate.on_transform`, pass the user message to
   the matcher (or downgrade post-hoc). If it starts with
   `[IMPORTANT: Background process` / `[ASYNC DELEGATION` /
   `[CONTEXT COMPACTION`, downgrade `underway`/`done` mediums to `low`
   (the receipts legitimately live elsewhere). Other kinds unchanged.
3. **Other file-mutating tools:** verify live `skill_manage` /
   `cronjob` / connector write results carry `files_modified` or
   `resolved_path`; if not, recognize `skill_manage` receipts by args
   (`name`/`path`) as file writes. Do this only after inspecting a real
   payload — do not guess the result shape.
4. Exit criterion: e2e test through the real finalizer for a delegation
   turn; run8 mediums down again; no backed verdict ever derives solely
   from a delegation receipt (oracle test).

### Phase 5 — Performance (honest: marginal; do last, only if cheap)

1. **Index the window once per transform** in `matcher.match`: precompute
   test/deploy/write receipt lists and last-mutation sequence numbers, then
   answer all claims from the index instead of rescanning the window per
   claim. Only matters for pathological turns (500 receipts × many claims);
   still worth doing because it makes Phase 3's staleness check O(1).
2. **Fix the O(backticks × sentences) restore** in `_split_sentences`:
   single-pass replacement.
3. **Decision point, no code:** `annotate` holds the stream on every turn.
   Options: keep (current), or switch the default profile to `observe` and
   accept next-turn nudges. Measure hold latency on a long reply before
   deciding; the gate itself adds ~20 ms, so any perceived slowness is the
   finalizer's hold, not the plugin.

### Phase 6 — Measurement loop (continuous)

- Re-run `scripts/replay_corpus.py` against the private snapshot after each
  phase; keep the per-phase stats (backed / medium / low / high) in the
  commit message. The run8 baseline is above; treat "mediums down, highs
  not down" as the pass bar.
- Hand-audit a random sample of 20 new mediums and 20 new backed verdicts
  per phase. The current README claim (9 flags, 0 FP) must be re-earned
  per phase, not inherited.
- Every fix lands with a test in the existing `tests/*_review.py` /
  `tests/*_oracle.py` style, and the frozen oracles are only changed with a
  written reason in the commit message.

## Out of scope (explicitly)

- Major refactor, new claim kinds beyond the ones above, LLM-assisted
  judging, persistence across restarts, checking interim commentary
  (only final replies are seen by `transform_llm_output`), and any change
  to Hermes upstream itself.
