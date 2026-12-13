"""Pure actuator rules shared by the live actuator and the rollout."""
# ruff: noqa: I001
from __future__ import annotations

import math

from . import core_helpers  # noqa: F401  (sets sys.path for `core`)
from datetime import UTC, datetime, timedelta

from core.rules import (
    BurnerRuns,
    Rules,
    apply_rules,
    binary_value,
    hold_until,
    next_on_hours,
    release_state,
    silent_drift,
    trim_tail_restart,
    window_recovering,
    window_recovery_temp,
)

R = Rules(min_block_h=3, min_pause_h=2, max_switches=4)


def test_turn_on_allowed_after_pause():
    assert apply_rules(True, False, math.inf, 0, R) == (True, None)
    assert apply_rules(True, False, 1.0, 0, R) == (False, "min_pause")


def test_turn_off_respects_min_block_and_budget():
    assert apply_rules(False, True, 1.0, 0, R) == (True, "min_block")
    assert apply_rules(False, True, 5.0, 4, R) == (True, "budget")
    assert apply_rules(False, True, 5.0, 3, R) == (False, None)


def test_short_pause_is_bridged():
    # the next block would start before the 2 h pause is over: ending the block only delays it
    assert apply_rules(False, True, 5.0, 0, R, next_on_h=1.8) == (True, "bridge")
    assert apply_rules(False, True, 5.0, 0, R, next_on_h=2.5) == (False, None)
    assert apply_rules(False, True, 5.0, 0, R, next_on_h=None) == (False, None)
    assert apply_rules(False, True, 1.0, 0, R, next_on_h=1.0) == (True, "min_block")  # owed block first
    assert apply_rules(False, False, 5.0, 0, R, next_on_h=1.0) == (False, None)  # already off: nothing to bridge


def test_next_on_hours():
    now = datetime(2026, 10, 9, 7, 12, 40, tzinfo=UTC)
    assert next_on_hours(datetime(2026, 10, 9, 9, tzinfo=UTC), now) == (timedelta(hours=1, minutes=47, seconds=20)
                                                                        .total_seconds() / 3600)
    assert next_on_hours(datetime(2026, 10, 9, 7, tzinfo=UTC), now) is None  # running block (e.g. trimmed)
    assert next_on_hours(None, now) is None


def test_hold_until():
    t = datetime(2026, 10, 9, 7, 12, 40, tzinfo=UTC)
    assert hold_until("min_pause", t, R) == t + timedelta(hours=2)
    assert hold_until("min_block", t, R) == t + timedelta(hours=3)
    assert hold_until("budget", t, R) is None
    assert hold_until("min_pause", None, R) is None


def test_turn_on_ignores_budget():
    assert apply_rules(True, False, 5.0, 99, R) == (True, None)


def test_trim_tail_restart_ends_the_block_before_a_short_last_burner_run():
    t0 = datetime(2026, 10, 7, 0, 42, tzinfo=UTC)  # last burner start 02:42 in local terms -> here: t0
    lock = timedelta(minutes=45)
    end = t0 + timedelta(minutes=46)  # restart would come 1 min before the block ends
    tick = timedelta(minutes=15)
    assert trim_tail_restart(t0 + timedelta(minutes=31), end, t0, lock, tick)  # restart within the next tick
    assert not trim_tail_restart(t0 + timedelta(minutes=20), end, t0, lock, tick)  # next tick decides
    assert not trim_tail_restart(t0 + timedelta(minutes=31), t0 + timedelta(minutes=75), t0, lock, tick)  # long run
    assert not trim_tail_restart(t0 + timedelta(minutes=50), end, t0, lock, tick)  # lock over: burner may be running
    assert not trim_tail_restart(t0 + timedelta(minutes=31), None, t0, lock, tick)  # no block end known
    assert not trim_tail_restart(t0 + timedelta(minutes=31), end, None, lock, tick)  # no burner start known


def test_release_state():
    assert release_state("16.0", "number", "16", "10") is True
    assert release_state("10", "input_number", "16", "10") is False
    assert release_state("12", "number", "16", "10") is None
    assert release_state("winter", "select", "winter", "summer") is True
    assert release_state("auto", "select", "winter", "summer") is None
    assert release_state("on", "switch", None, None) is True
    assert release_state("unavailable", "switch", None, None) is None
    assert release_state(None, "switch", None, None) is None


def test_binary_value():
    assert binary_value("on") == 1.0
    assert binary_value("off") == 0.0
    assert binary_value("42") == 1.0
    assert binary_value("0") == 0.0
    assert binary_value("unknown") is None


def test_window_recovery_plans_from_the_temperature_before_airing():
    closed = datetime(2026, 10, 8, 5, 50, tzinfo=UTC)
    # real case: 21.9 °C before airing, 20.9 °C after, back to 21.4 °C after 40 min
    assert window_recovery_temp(20.9, 21.9, closed, closed + timedelta(minutes=7)) == 21.9
    assert window_recovery_temp(22.3, 21.9, closed, closed + timedelta(minutes=30)) == 22.3  # never below the room
    assert window_recovery_temp(20.9, 21.9, closed, closed + timedelta(minutes=60)) == 20.9  # recovery over
    assert window_recovery_temp(20.9, None, closed, closed + timedelta(minutes=7)) == 20.9  # nothing known before
    assert window_recovery_temp(20.9, 21.9, None, closed) == 20.9  # never aired
    assert window_recovering(closed, closed) and not window_recovering(closed, closed - timedelta(minutes=1))


def test_silent_drift_sums_the_expected_change_while_the_sensor_is_silent():
    hour = datetime(2026, 11, 8, 20, tzinfo=UTC)
    assert silent_drift(0.0, 0.35, hour, hour + timedelta(minutes=15)) == 0.35 * 0.75  # silent from 20:15
    assert silent_drift(0.26, 0.35, hour + timedelta(hours=1), hour + timedelta(minutes=15)) == 0.26 + 0.35
    assert math.isclose(silent_drift(0.6, -0.1, hour, hour - timedelta(hours=3)), 0.5)  # signed: cooling counts against
    assert silent_drift(0.6, 0.35, hour, hour + timedelta(minutes=61)) == 0.0  # reported after the hour
    assert silent_drift(0.6, 0.35, hour, None) == 0.0  # nothing known: not frozen


def test_run_end_skips_the_minimum_block():
    # the boiler ended its long run at its hysteresis: the block delivered its charge, the minimum block is moot
    assert apply_rules(False, True, 1.0, 0, R, run_done=True) == (False, None)
    assert apply_rules(False, True, 1.0, 4, R, run_done=True) == (True, "budget")
    assert apply_rules(False, True, 1.0, 0, R, next_on_h=1.0, run_done=True) == (True, "bridge")


T0 = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)


def test_burner_runs_detect_a_long_heating_run_ending():
    runs = BurnerRuns()
    assert not runs.feed(T0, True, False)
    assert not runs.ended(T0 - timedelta(minutes=5))  # still burning
    assert runs.feed(T0 + timedelta(minutes=64), False, False)  # off at the hysteresis after 64 min
    assert runs.ended(T0 - timedelta(minutes=5))
    assert not runs.ended(T0 + timedelta(minutes=10))  # the run began before this block
    assert runs.ended(None)  # block start unknown (already on at a restart)
    # while the follow-up run burns, the block is not over; its end is a decision point again
    assert not runs.feed(T0 + timedelta(minutes=80), True, False)
    assert not runs.ended(T0 - timedelta(minutes=5))
    assert runs.feed(T0 + timedelta(minutes=95), False, False)
    assert runs.ended(T0 - timedelta(minutes=5))


def test_burner_runs_after_long_run_every_end_counts():
    """With a small off-hysteresis the long run is followed by a chain of short runs (6 min every 45 min after the
    anti-cycling lock): each restart is a start, so each run end is a decision point – the long run stays."""
    since = T0 - timedelta(minutes=5)
    runs = BurnerRuns()
    runs.feed(T0, True, False)
    assert runs.feed(T0 + timedelta(minutes=64), False, False)
    long_run = (T0, T0 + timedelta(minutes=64))
    assert runs.last == long_run
    runs.feed(T0 + timedelta(minutes=109), True, False)
    assert runs.feed(T0 + timedelta(minutes=115), False, False)  # 6 min
    assert runs.done == long_run and runs.last == (T0 + timedelta(minutes=109), T0 + timedelta(minutes=115))
    assert runs.ended(since)
    # a hot-water charge is no heating run: no decision, the last heating run stays
    runs.feed(T0 + timedelta(minutes=130), True, True)
    assert not runs.feed(T0 + timedelta(minutes=150), False, False)
    assert runs.last == (T0 + timedelta(minutes=109), T0 + timedelta(minutes=115))


def test_burner_runs_short_run_before_long_does_not_count():
    """A short warm-up run right after the release is no charge: ending the block there would cost a restart."""
    runs = BurnerRuns()
    runs.feed(T0, True, False)
    assert not runs.feed(T0 + timedelta(minutes=6), False, False)
    assert not runs.ended(T0 - timedelta(minutes=5))
    # the previous block's long run does not count for a new block's short runs
    runs.feed(T0 + timedelta(minutes=20), True, False)
    runs.feed(T0 + timedelta(minutes=80), False, False)
    new_block = T0 + timedelta(minutes=200)
    runs.feed(new_block + timedelta(minutes=1), True, False)
    runs.feed(new_block + timedelta(minutes=7), False, False)
    assert not runs.ended(new_block)


def test_burner_runs_ignore_hot_water_and_unknown():
    runs = BurnerRuns()
    runs.feed(T0, True, False)
    runs.feed(T0 + timedelta(minutes=20), True, True)  # a DHW charge inside the run
    assert not runs.feed(T0 + timedelta(minutes=60), False, False)
    runs.feed(T0 + timedelta(minutes=70), True, None)
    assert not runs.feed(T0 + timedelta(minutes=110), None, None)  # unknown burner state: no decision
    assert runs.feed(T0 + timedelta(minutes=111), False, False)  # the run is still followed
    assert not runs.feed(T0 + timedelta(minutes=112), False, False)  # repeated off: no new end


def test_burner_runs_charged():
    """The holding phase of a block: it had its long run, whether the burner burns right now or not."""
    since = T0 - timedelta(minutes=5)
    runs = BurnerRuns()
    assert not runs.charged(since)
    runs.feed(T0, True, False)
    runs.feed(T0 + timedelta(minutes=6), False, False)  # a short warm-up run is no charge
    assert not runs.charged(since)
    runs.feed(T0 + timedelta(minutes=20), True, False)
    runs.feed(T0 + timedelta(minutes=84), False, False)  # 64 min
    assert runs.charged(since) and runs.charged(None)
    runs.feed(T0 + timedelta(minutes=130), True, False)  # the next short run burns: still the holding phase
    assert runs.charged(since)
    assert not runs.charged(T0 + timedelta(minutes=120))  # a later block has not had its long run yet
