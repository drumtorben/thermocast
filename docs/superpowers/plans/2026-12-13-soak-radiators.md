# Soak radiators Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** In a block's holding phase (after its long burner run) BT rooms charge to their upper bound, so the boiler runs longer.

**Architecture:** `BurnerRuns.charged(block_since)` marks the holding phase; the coordinator passes `soak` to the zone
actuator, which uses `zone_charge_target(z, now, soak=True)` as the block target. New house option, default off.

**Tech Stack:** Python, Home Assistant custom component, Lit panel (plain JS), pytest.

**Spec:** `docs/superpowers/specs/2026-12-13-soak-radiators-design.md`

## Global Constraints

- Option key `soak_radiators`, default `False`; needs `burner_active_entity`; independent of `end_block_on_burner_off`.
- Quiet time, window open, manual override, fail-safe, 0.5-K steps, ≤ 24 writes/day: unchanged (`bt_decide` untouched).
- Planner/rollout unchanged. Texts: options en/de in `strings.json` + `translations/{en,de}.json`; panel in `i18n.js`.

## Review Focus

- Holding phase from the previous block (long run before this block's release) → no soak (Task 1 test).
- Fail-safe forced release with a long run → no soak (Task 2 HA test asserts with option on but `forced`).
- Zone without comfort now or within `precharge_h` → stays at its lower bound with soak (Task 1 test).
- Zone in quiet time during soak → quiet handling unchanged (Task 2 HA test).

---

### Task 1: core – holding phase and soak target

**Files:** Modify `custom_components/thermocast/core/rules.py` (`BurnerRuns`), `custom_components/thermocast/coordinator.py`
(`zone_charge_target`); Test `tests/test_rules.py`, `tests/test_init.py` (zone_charge_target tests live beside existing ones –
`grep -n zone_charge_target tests/`).

**Interfaces:** Produces `BurnerRuns.charged(block_since: datetime | None) -> bool` (long run with
`done[0] >= block_since`, burner on or off; `None` = any) and `zone_charge_target(z, when, soak: bool = False) -> float`.

- [ ] Tests: `test_burner_runs_charged` (no run → False; 6-min run → False; 64-min run → True also while the next run
  burns; `charged(later_block_since)` False). `zone_charge_target` with `soak=True`: comfort now + `charge_need` False →
  `zone_high`; comfort ending within `CHARGE_MIN_COMFORT_H` → `zone_high`; no comfort now and none within `precharge_h` →
  `zone_floor`; `soak=False` unchanged.
- [ ] Run → FAIL; implement; run → PASS.

### Task 2: option, coordinator, zone actuator, panel

**Files:** `const.py` (`CONF_SOAK_RADIATORS`, `DEFAULT_SOAK_RADIATORS = False`), `config_flow.py` (options, next to
`CONF_END_ON_BURNER_OFF`), `strings.json` + `translations/{en,de}.json` (name + description), `coordinator.py`
(`soak = option and release and not failsafe and burner_runs.charged(actuator.last_change)` → `zone_actuator.async_apply(...,
soak=soak)`), `zone_actuator.py` (`soak: bool = False` kw; `high=zone_charge_target(z, now, soak=soak)`; out adds
`"soak": soak and reason in ("write", "unchanged")`), `frontend/tc-summary.js` + `i18n.js` (note `bt_soak_note`
de „{zone}: nimmt Wärme ab (Halte-Phase)“, en „{zone}: taking heat (holding phase)“). Tests `tests/test_config_flow.py`
(options dict gains `"soak_radiators": False`), `tests/test_init.py`.

- [ ] HA test `test_soak_radiators_after_long_run` (param on/off): BT zone in comfort with `charge_need` False, block on,
  burner on 45 min then off → option on: BT written `zone_high`, decision bt `soak` True; option off: floor unchanged.
- [ ] Run → FAIL; implement; `uv run pytest -q` + `uv run ruff check custom_components tests` → all pass.
- [ ] Docs: CLAUDE.md (BT-Aktor section + status line), README en/de (option list).
