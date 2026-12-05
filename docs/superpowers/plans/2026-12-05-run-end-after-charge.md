# Run end after charge Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** After a block's first long burner run, every later heating-run end is a decision point.

**Architecture:** `BurnerRuns` keeps the long run (`done`) across restarts and records the last heating run (`last`);
the coordinator logs one event per heating-run end, keyed by `last`.

**Tech Stack:** Python, Home Assistant custom component, pytest.

**Spec:** `docs/superpowers/specs/2026-12-05-run-end-after-charge-design.md`

## Global Constraints

- `RUN_DONE_MIN` stays 30 min; DHW runs never count; budget/min pause/bridge/fail-safe unchanged.
- `core/` stays HA-free; event texts only in `frontend/i18n.js`.

## Review Focus

- Short run before the block's first long run → no decision (Task 1 test `test_burner_runs_short_run_before_long_does_not_count`).
- Long run from the previous block, short run in the new block → `ended(new_block_since)` False (Task 1 same test).
- DHW run after the long run → `last` unchanged, no extra event (Task 1 `test_burner_runs_after_long_run_every_end_counts`).
- Repeated 15-min updates in one pause → one event only (Task 2 HA test).

---

### Task 1: `BurnerRuns` keeps the long run, tracks every heating run

**Files:** Modify `custom_components/thermocast/core/rules.py` (`BurnerRuns`); Test `tests/test_rules.py`

**Interfaces:** Produces `BurnerRuns.last: tuple[datetime, datetime] | None`; `feed()` returns True at every heating-run
end (no DHW) once `done` is set; `done` is no longer cleared on start; `ended()` unchanged.

- [ ] Step 1: tests – `test_burner_runs_after_long_run_every_end_counts` (64-min run, then 6-min run: `feed` True, `last`
  is the 6-min run, `done` still the 64-min run, `ended(block_since)` True; a DHW run after it: `feed` False, `last`
  unchanged); `test_burner_runs_short_run_before_long_does_not_count` (6-min run first: `feed` False, `ended` False;
  old block's long run + short run in a new block: `ended(new_since)` False). Adjust the existing test that expected
  the follow-up start to clear `done`.
- [ ] Step 2: run `uv run pytest tests/test_rules.py -q` → new tests FAIL.
- [ ] Step 3: implement.
- [ ] Step 4: run again → PASS.

### Task 2: coordinator – one event per heating-run end

**Files:** Modify `custom_components/thermocast/coordinator.py` (`_run_noted` keyed by `burner_runs.last`, detail = length
of `last`); Test `tests/test_init.py::test_block_ends_with_the_long_burner_run`

- [ ] Step 1: extend the HA test (mode `continue`): after the long run, a 6-min run → second `block_run_continue`
  with detail "6 min"; a further update in the same pause adds none.
- [ ] Step 2: implement; Step 3: `uv run pytest -q` and `uv run ruff check custom_components tests` → all pass.
- [ ] Step 4: CLAUDE.md line on the option updated.
