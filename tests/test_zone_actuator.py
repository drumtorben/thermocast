"""Better Thermostat control inside Home Assistant: writes, manual override, observe mode, fail-safe."""
from __future__ import annotations

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed, async_mock_service

from custom_components.thermocast.const import (
    CONF_BASE_TEMP,
    CONF_BT_CONTROL,
    CONF_BT_ENTITY,
    CONF_COMFORT_HIGH,
    CONF_HEAT_TYPE,
)

from .test_init import _setup_states

BT = "climate.bt_office"


async def _setup(hass: HomeAssistant, entry: MockConfigEntry, freezer, target: float = 19.0, temp: float = 20.4):
    freezer.move_to("2026-10-04 10:05:00+00:00")  # 12:05 local, comfort time
    await _setup_states(hass, temp=temp)
    hass.states.async_set(BT, "heat", {"temperature": target, "current_temperature": temp})
    calls = async_mock_service(hass, "climate", "set_temperature")
    entry.add_to_hass(hass)
    hass.config_entries.async_update_subentry(
        entry, entry.subentries["zone_eg"],
        data={**entry.subentries["zone_eg"].data, CONF_HEAT_TYPE: "radiator", CONF_BT_CONTROL: True,
              CONF_BT_ENTITY: BT, CONF_COMFORT_HIGH: 21.5, CONF_BASE_TEMP: 18.0},
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return calls


async def _tick(hass: HomeAssistant, freezer, minutes: int = 15) -> None:
    from datetime import timedelta

    freezer.tick(timedelta(minutes=minutes))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_observe_mode_shows_but_never_writes(hass: HomeAssistant, mock_entry, mock_open_meteo, freezer) -> None:
    calls = await _setup(hass, mock_entry, freezer)
    bt = mock_entry.runtime_data.data.bt["zone_eg"]
    assert calls == []
    assert bt["reason"] in ("observe", "unchanged") and bt["target"] in (20.0, 21.5)
    hass.states.async_set(BT, "heat", {"temperature": 23.0})  # someone turns the knob – not our business yet
    await _tick(hass, freezer)
    assert mock_entry.runtime_data.data.bt["zone_eg"]["reason"] != "override" and calls == []


async def test_control_writes_once_and_detects_a_manual_change(
    hass: HomeAssistant, mock_entry, mock_open_meteo, freezer
) -> None:
    calls = await _setup(hass, mock_entry, freezer)
    coordinator = mock_entry.runtime_data
    await coordinator.async_set_control(True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(calls) == 1
    written = calls[0].data["temperature"]
    assert written in (20.0, 21.5)  # lower bound (20.5 − 0.3 → 20.0) or charge target
    hass.states.async_set(BT, "heat", {"temperature": written, "current_temperature": 20.4})

    await _tick(hass, freezer)
    assert len(calls) == 1  # unchanged: nothing written again

    hass.states.async_set(BT, "heat", {"temperature": 23.0, "current_temperature": 20.4})  # by hand
    await _tick(hass, freezer)
    bt = coordinator.data.bt["zone_eg"]
    assert bt["reason"] == "override" and bt["override_until"]
    assert len(calls) == 1
    assert "bt_override" in [e["type"] for e in coordinator.events.to_list()]

    await _tick(hass, freezer, minutes=4 * 60)  # override over: Thermocast takes the room back
    assert len(calls) == 2


async def test_changes_made_in_observe_mode_are_no_override(
    hass: HomeAssistant, mock_entry, mock_open_meteo, freezer
) -> None:
    calls = await _setup(hass, mock_entry, freezer)
    coordinator = mock_entry.runtime_data
    await coordinator.async_set_control(True)
    await hass.async_block_till_done(wait_background_tasks=True)
    await coordinator.async_set_control(False)  # writes the lower bound
    await hass.async_block_till_done(wait_background_tasks=True)
    hass.states.async_set(BT, "heat", {"temperature": 22.5})  # adjusted by hand while observing
    await coordinator.async_set_control(True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.data.bt["zone_eg"]["reason"] != "override"
    assert "bt_override" not in [e["type"] for e in coordinator.events.to_list()]
    assert calls[-1].data["temperature"] in (20.0, 21.5)  # Thermocast takes the room over again


async def test_update_error_holds_the_lower_bound(hass: HomeAssistant, mock_entry, mock_open_meteo, freezer) -> None:
    from unittest.mock import patch

    calls = await _setup(hass, mock_entry, freezer)
    coordinator = mock_entry.runtime_data
    await coordinator.async_set_control(True)
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator.zone_actuator.state["zone_eg"].last_written = 21.5  # as if a block were charging
    hass.states.async_set(BT, "heat", {"temperature": 21.5})
    n = len(calls)
    with patch.object(coordinator, "_forecast_and_plan", side_effect=RuntimeError("boom")):
        await _tick(hass, freezer)
    assert len(calls) == n + 1 and calls[-1].data["temperature"] == 20.0


async def test_thermostat_late_after_start_is_picked_up_within_a_minute(
    hass: HomeAssistant, mock_entry, mock_open_meteo, freezer
) -> None:
    """Better Thermostat loads after Thermocast on an HA start – check again soon, not after 15 min."""
    calls = await _setup(hass, mock_entry, freezer)
    hass.states.async_set(BT, "unavailable", {})
    coordinator = mock_entry.runtime_data
    await coordinator.async_set_control(True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.data.bt["zone_eg"]["reason"] == "unavailable"
    hass.states.async_set(BT, "heat", {"temperature": 19.0})
    await _tick(hass, freezer, minutes=1)
    assert coordinator.data.bt["zone_eg"]["reason"] != "unavailable" and calls


async def test_unavailable_thermostat_is_left_alone(hass: HomeAssistant, mock_entry, mock_open_meteo, freezer) -> None:
    calls = await _setup(hass, mock_entry, freezer)
    hass.states.async_set(BT, "unavailable", {})
    await mock_entry.runtime_data.async_set_control(True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert calls == [] and mock_entry.runtime_data.data.bt["zone_eg"]["reason"] == "unavailable"


async def test_control_off_holds_the_lower_bound(hass: HomeAssistant, mock_entry, mock_open_meteo, freezer) -> None:
    calls = await _setup(hass, mock_entry, freezer, target=21.5)
    coordinator = mock_entry.runtime_data
    await coordinator.async_set_control(True)
    await hass.async_block_till_done(wait_background_tasks=True)
    hass.states.async_set(BT, "heat", {"temperature": calls[-1].data["temperature"] if calls else 21.5})
    n = len(calls)
    await coordinator.async_set_control(False)
    await hass.async_block_till_done(wait_background_tasks=True)
    floor_writes = [c for c in calls[n:] if c.data["temperature"] == 20.0]
    assert floor_writes or (calls and calls[-1].data["temperature"] == 20.0)
    assert coordinator.zone_actuator.to_dict()["zone_eg"]["last_written"] == 20.0


async def test_block_far_from_comfort_holds_the_base(hass: HomeAssistant) -> None:
    """A block runs for another zone, this room has no comfort for days: it stays at the base, not the upper bound."""
    from datetime import datetime

    from homeassistant.util import dt as dt_util

    from custom_components.thermocast.coordinator import ZoneRuntime
    from custom_components.thermocast.core.model import OnlineZoneModel, ZoneSpec
    from custom_components.thermocast.events import EventLog
    from custom_components.thermocast.zone_actuator import ZoneActuator

    from .conftest import ZONE_DATA

    data = {**ZONE_DATA, CONF_BT_CONTROL: True, CONF_BT_ENTITY: BT, CONF_COMFORT_HIGH: 22.5, CONF_BASE_TEMP: 17.0}
    z = ZoneRuntime("office", "Büro", data, OnlineZoneModel(ZoneSpec()))
    hass.states.async_set(BT, "heat", {"temperature": 17.0})
    calls = async_mock_service(hass, "climate", "set_temperature")
    act = ZoneActuator(hass, EventLog())
    act.load({"office": {"last_written": 17.0}})
    tz = dt_util.get_time_zone(hass.config.time_zone)
    kw = {"block_on": True, "failsafe": False, "enabled": True}
    z.schedule_plan = {"monday": [{"from": "08:00:00", "to": "15:00:00"}]}
    saturday = datetime(2026, 10, 10, 10, tzinfo=tz)
    out = await act.async_apply({"office": z}, {"office": 19.5}, now=saturday, **kw)
    assert out["office"]["reason"] == "unchanged" and calls == []  # stays at 17, no write
    sunday_evening = datetime(2026, 10, 11, 21, tzinfo=tz)  # comfort Monday 08:00 is < 12 h away
    out = await act.async_apply({"office": z}, {"office": 19.5}, now=sunday_evening, **kw)
    assert calls[-1].data["temperature"] == 22.5


async def test_quiet_time_switches_off_and_back_on(hass: HomeAssistant) -> None:
    """Off 15 min before the quiet time, nothing during it, on again at its end; a cold room breaks it."""
    from datetime import datetime

    from homeassistant.util import dt as dt_util

    from custom_components.thermocast.const import CONF_QUIET_FROM, CONF_QUIET_TO
    from custom_components.thermocast.coordinator import ZoneRuntime
    from custom_components.thermocast.core.model import OnlineZoneModel, ZoneSpec
    from custom_components.thermocast.events import EventLog
    from custom_components.thermocast.zone_actuator import ZoneActuator

    from .conftest import ZONE_DATA

    data = {**ZONE_DATA, CONF_BT_CONTROL: True, CONF_BT_ENTITY: BT, CONF_BASE_TEMP: 17.0,
            CONF_QUIET_FROM: "12:00:00", CONF_QUIET_TO: "14:00:00"}
    z = ZoneRuntime("kid", "Kind", data, OnlineZoneModel(ZoneSpec()))
    hass.states.async_set(BT, "heat", {"temperature": 19.5})
    temps = async_mock_service(hass, "climate", "set_temperature")
    modes = async_mock_service(hass, "climate", "set_hvac_mode")
    act = ZoneActuator(hass, EventLog())
    act.load({"kid": {"last_written": 19.5}})
    tz = dt_util.get_time_zone(hass.config.time_zone)
    kw = {"block_on": False, "failsafe": False, "enabled": True}

    out = await act.async_apply({"kid": z}, {"kid": 20.8}, now=datetime(2026, 10, 12, 11, 50, tzinfo=tz), **kw)
    assert out["kid"]["reason"] == "off" and [c.data["hvac_mode"] for c in modes] == ["off"] and temps == []
    hass.states.async_set(BT, "off", {})
    for minute in (0, 30):  # quiet: not touched
        out = await act.async_apply({"kid": z}, {"kid": 20.5}, now=datetime(2026, 10, 12, 12, minute, tzinfo=tz), **kw)
        assert out["kid"]["reason"] == "quiet" and len(modes) == 1 and temps == []
    out = await act.async_apply({"kid": z}, {"kid": 15.9}, now=datetime(2026, 10, 12, 13, tzinfo=tz), **kw)
    assert [c.data["hvac_mode"] for c in modes] == ["off", "heat"] and temps[-1].data["temperature"] == 17.0
    hass.states.async_set(BT, "heat", {"temperature": 17.0})
    out = await act.async_apply({"kid": z}, {"kid": 16.5}, now=datetime(2026, 10, 12, 13, 30, tzinfo=tz), **kw)
    assert out["kid"]["reason"] == "unchanged" and len(modes) == 2  # below the base: stays on
    out = await act.async_apply({"kid": z}, {"kid": 17.2}, now=datetime(2026, 10, 12, 13, 45, tzinfo=tz), **kw)
    assert out["kid"]["reason"] == "off" and len(modes) == 3
    hass.states.async_set(BT, "off", {})
    out = await act.async_apply({"kid": z}, {"kid": 17.2}, now=datetime(2026, 10, 12, 14, 5, tzinfo=tz), **kw)
    assert modes[-1].data["hvac_mode"] == "heat" and out["kid"]["reason"] == "write"
    assert "bt_override" not in [e["type"] for e in act.events.to_list()]


async def test_switched_on_by_hand_in_quiet_time_is_an_override(hass: HomeAssistant) -> None:
    from datetime import datetime

    from homeassistant.util import dt as dt_util

    from custom_components.thermocast.const import CONF_QUIET_FROM, CONF_QUIET_TO
    from custom_components.thermocast.coordinator import ZoneRuntime
    from custom_components.thermocast.core.model import OnlineZoneModel, ZoneSpec
    from custom_components.thermocast.events import EventLog
    from custom_components.thermocast.zone_actuator import ZoneActuator

    from .conftest import ZONE_DATA

    data = {**ZONE_DATA, CONF_BT_CONTROL: True, CONF_BT_ENTITY: BT, CONF_BASE_TEMP: 17.0,
            CONF_QUIET_FROM: "12:00:00", CONF_QUIET_TO: "14:00:00"}
    z = ZoneRuntime("kid", "Kind", data, OnlineZoneModel(ZoneSpec()))
    hass.states.async_set(BT, "heat", {"temperature": 21.0})  # switched on by hand
    async_mock_service(hass, "climate", "set_temperature")
    modes = async_mock_service(hass, "climate", "set_hvac_mode")
    act = ZoneActuator(hass, EventLog())
    act.load({"kid": {"off": True}})
    tz = dt_util.get_time_zone(hass.config.time_zone)
    out = await act.async_apply(
        {"kid": z}, {"kid": 20.0}, now=datetime(2026, 10, 12, 12, 30, tzinfo=tz),
        block_on=False, failsafe=False, enabled=True,
    )
    assert out["kid"]["reason"] == "override" and modes == []


async def test_quiet_open_decides_once_and_stays_silent(hass: HomeAssistant) -> None:
    """Valve open in quiet time: the decision 15 min before holds the whole quiet time – open (maximum, written once)
    or shut (off); a shut room colder than base − 1 K opens once and stays open; morning: normal control again."""
    from datetime import UTC, datetime

    from homeassistant.util import dt as dt_util

    from custom_components.thermocast.const import CONF_QUIET_FROM, CONF_QUIET_OPEN, CONF_QUIET_TO
    from custom_components.thermocast.coordinator import ZoneRuntime
    from custom_components.thermocast.core.model import OnlineZoneModel, ZoneSpec
    from custom_components.thermocast.events import EventLog
    from custom_components.thermocast.zone_actuator import ZoneActuator

    from .conftest import ZONE_DATA

    data = {**ZONE_DATA, CONF_BT_CONTROL: True, CONF_BT_ENTITY: BT, CONF_BASE_TEMP: 17.0, CONF_QUIET_OPEN: True,
            CONF_QUIET_FROM: "19:00:00", CONF_QUIET_TO: "07:00:00"}
    z = ZoneRuntime("kid", "Kind", data, OnlineZoneModel(ZoneSpec()))
    hass.states.async_set(BT, "heat", {"temperature": 20.0})
    temps = async_mock_service(hass, "climate", "set_temperature")
    modes = async_mock_service(hass, "climate", "set_hvac_mode")
    act = ZoneActuator(hass, EventLog())
    act.load({"kid": {"last_written": 20.0}})
    tz = dt_util.get_time_zone(hass.config.time_zone)

    def at(day: int, hour: int, minute: int = 0) -> datetime:
        return datetime(2026, 10, day, hour, minute, tzinfo=tz)

    async def run(now: datetime, temp: float | None = 20.3, block: bool = False) -> str:
        out = await act.async_apply({"kid": z}, {"kid": temp}, now=now, block_on=block, failsafe=False, enabled=True)
        return out["kid"]["reason"]

    z.quiet_open = {at(12, 19).astimezone(UTC): True}
    assert await run(at(12, 18, 45)) == "open" and temps[-1].data["temperature"] == 24.0 and z.quiet_decided is True
    hass.states.async_set(BT, "heat", {"temperature": 24.0})
    z.quiet_open = {}  # a later forecast without need does not change tonight's decision
    for when, temp, block in ((at(12, 22), 20.0, True), (at(13, 2), None, False), (at(13, 6, 45), 21.5, True)):
        assert await run(when, temp, block) == "quiet_open"
    assert len(temps) == 1 and modes == []
    assert await run(at(13, 7)) == "write" and temps[-1].data["temperature"] != 24.0  # morning: normal again
    assert z.quiet_decided is None
    hass.states.async_set(BT, "heat", {"temperature": temps[-1].data["temperature"]})

    z.quiet_open = {at(13, 19).astimezone(UTC): False}
    assert await run(at(13, 18, 45)) == "off" and [c.data["hvac_mode"] for c in modes] == ["off"]
    hass.states.async_set(BT, "off", {})
    assert await run(at(13, 23), 16.5) == "quiet"  # base − 1 K not reached: shut and silent
    n = len(temps)
    assert await run(at(14, 1), 15.9) == "open" and temps[-1].data["temperature"] == 24.0  # colder: open once
    hass.states.async_set(BT, "heat", {"temperature": 24.0})
    assert await run(at(14, 3), 17.5) == "quiet_open" and len(temps) == n + 1
    assert "bt_override" not in [e["type"] for e in act.events.to_list()]


async def test_valve_limit_goes_down_before_quiet_time_and_back_after(hass: HomeAssistant) -> None:
    """The TRV's opening limit: down 15 min before the quiet time, untouched in it (also after a change by hand),
    100 % once it is over; observe mode and a missing entity write nothing, handing back restores 100 %."""
    from datetime import datetime

    from homeassistant.util import dt as dt_util

    from custom_components.thermocast.const import (
        CONF_QUIET_FROM,
        CONF_QUIET_TO,
        CONF_QUIET_VALVE_ENTITY,
        CONF_QUIET_VALVE_OPENING,
    )
    from custom_components.thermocast.coordinator import ZoneRuntime
    from custom_components.thermocast.core.model import OnlineZoneModel, ZoneSpec
    from custom_components.thermocast.events import EventLog
    from custom_components.thermocast.zone_actuator import ZoneActuator

    from .conftest import ZONE_DATA

    valve = "number.trv_kid_valve_opening_degree"
    data = {**ZONE_DATA, CONF_BT_CONTROL: True, CONF_BT_ENTITY: BT, CONF_BASE_TEMP: 17.0,
            CONF_QUIET_FROM: "19:00:00", CONF_QUIET_TO: "07:00:00",
            CONF_QUIET_VALVE_ENTITY: valve, CONF_QUIET_VALVE_OPENING: 25}
    z = ZoneRuntime("kid", "Kind", data, OnlineZoneModel(ZoneSpec()))
    hass.states.async_set(BT, "heat", {"temperature": 20.0})
    hass.states.async_set(valve, "100")
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    sets = async_mock_service(hass, "number", "set_value")
    act = ZoneActuator(hass, EventLog())
    tz = dt_util.get_time_zone(hass.config.time_zone)

    def at(day: int, hour: int, minute: int = 0) -> datetime:
        return datetime(2026, 10, day, hour, minute, tzinfo=tz)

    async def run(now: datetime, enabled: bool = True, hand_back: bool = False) -> list[float]:
        await act.async_apply({"kid": z}, {"kid": 20.3}, now=now, block_on=False, failsafe=hand_back,
                              enabled=enabled, hand_back=hand_back)
        return [c.data["value"] for c in sets]

    assert await run(at(12, 18, 30)) == []  # not yet
    assert await run(at(12, 18, 50), enabled=False) == []  # observe mode
    assert await run(at(12, 18, 50)) == [25.0] and sets[-1].data["entity_id"] == valve
    hass.states.async_set(valve, "40")  # by hand in the night: left alone
    for when in (at(12, 19), at(12, 23), at(13, 6, 50)):
        assert await run(when) == [25.0]
    assert await run(at(13, 7)) == [25.0, 100.0]  # morning: full again
    hass.states.async_set(valve, "100")
    assert await run(at(13, 12)) == [25.0, 100.0]
    assert [e["detail"] for e in act.events.to_list() if e["type"] == "valve_limit"] == ["25 %", "100 %"]

    assert await run(at(13, 18, 50)) == [25.0, 100.0, 25.0]
    hass.states.async_set(valve, "25")
    assert await run(at(13, 22), hand_back=True) == [25.0, 100.0, 25.0, 100.0]  # control off: valve back to full
    assert act.to_dict()["kid"]["valve_limited"] is False


async def test_soak_takes_heat_in_the_holding_phase(hass: HomeAssistant) -> None:
    """Holding phase: a room without a need (it would stay above its floor) still takes heat up to its upper bound;
    in quiet time and with an open window nothing changes."""
    from datetime import datetime

    from homeassistant.util import dt as dt_util

    from custom_components.thermocast.const import CONF_QUIET_FROM, CONF_QUIET_TO
    from custom_components.thermocast.coordinator import ZoneRuntime
    from custom_components.thermocast.core.model import OnlineZoneModel, ZoneSpec
    from custom_components.thermocast.events import EventLog
    from custom_components.thermocast.zone_actuator import ZoneActuator

    from .conftest import ZONE_DATA

    data = {**ZONE_DATA, CONF_BT_CONTROL: True, CONF_BT_ENTITY: BT, CONF_COMFORT_HIGH: 21.0, CONF_BASE_TEMP: 17.0,
            CONF_QUIET_FROM: "19:00:00", CONF_QUIET_TO: "07:00:00", "window_entities": ["binary_sensor.win"]}
    z = ZoneRuntime("kid", "Kind", data, OnlineZoneModel(ZoneSpec()))
    tz = dt_util.get_time_zone(hass.config.time_zone)
    noon = datetime(2026, 10, 12, 12, tzinfo=tz)
    z.charge_need = {dt_util.as_utc(noon): False}  # no need: the block alone holds comfort − band
    hass.states.async_set(BT, "heat", {"temperature": 20.2})
    hass.states.async_set("binary_sensor.win", "off")
    calls = async_mock_service(hass, "climate", "set_temperature")
    act = ZoneActuator(hass, EventLog())
    act.load({"kid": {"last_written": 20.2}})  # comfort 20.5 − band 0.3
    kw = {"block_on": True, "failsafe": False, "enabled": True, "detect_override": False}  # the mock does not apply

    out = await act.async_apply({"kid": z}, {"kid": 20.4}, now=noon, **kw)
    assert out["kid"]["reason"] == "unchanged" and not out["kid"]["soak"] and calls == []
    out = await act.async_apply({"kid": z}, {"kid": 20.4}, now=noon, soak=True, **kw)
    assert calls[-1].data["temperature"] == 21.0 and out["kid"]["soak"]
    hass.states.async_set("binary_sensor.win", "on")  # aired: hold the base, no soak
    out = await act.async_apply({"kid": z}, {"kid": 20.4}, now=noon, soak=True, **kw)
    assert calls[-1].data["temperature"] == 17.0 and not out["kid"]["soak"]
    hass.states.async_set("binary_sensor.win", "off")
    evening = datetime(2026, 10, 12, 18, 50, tzinfo=tz)  # quiet time in 10 min: switched off, not soaked
    out = await act.async_apply({"kid": z}, {"kid": 20.4}, now=evening, soak=True, **kw)
    assert out["kid"]["reason"] == "off" and not out["kid"]["soak"]
