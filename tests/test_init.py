"""Setup, entities, fail-safe and actuation inside Home Assistant."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.thermocast.const import DOMAIN


async def _setup_states(hass: HomeAssistant, temp: float = 20.4, release: float = 16) -> None:
    assert await async_setup_component(
        hass,
        "input_number",
        {"input_number": {"summer_threshold": {"min": 5, "max": 30, "step": 1, "initial": release}}},
    )
    hass.states.async_set("sensor.outdoor", "-5.0", {"device_class": "temperature"})
    hass.states.async_set("sensor.flow", "35.0", {"device_class": "temperature"})
    hass.states.async_set("binary_sensor.heating_pump", "off")
    hass.states.async_set("sensor.living", str(temp), {"device_class": "temperature"})
    hass.states.async_set("sensor.kitchen", str(temp), {"device_class": "temperature"})


async def _setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)  # the panel view is built in the background
    assert entry.state is ConfigEntryState.LOADED


def _eid(hass: HomeAssistant, unique_id: str, platform: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)
    assert entity_id, f"{platform} {unique_id} not registered"
    return entity_id


async def test_setup_with_null_temperatures_in_stored_log(
    hass: HomeAssistant, mock_entry, mock_open_meteo, hass_storage
) -> None:
    """Regression: a warm-start log with gaps (temp = null) crashed the setup in the σ calibration."""
    from homeassistant.util import dt as dt_util

    from custom_components.thermocast.coordinator import STORAGE_VERSION

    hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)
    rec = {"t_out": 8.0, "temp": None, "irr": [], "q": 0.0, "neighbors": [], "gains": [], "valid": True}
    hass_storage[f"{DOMAIN}.{mock_entry.entry_id}.logs"] = {
        "version": STORAGE_VERSION,
        "key": f"{DOMAIN}.{mock_entry.entry_id}.logs",
        "data": {"zones": {"zone_eg": {
            "log": [{"t": hour.isoformat(), "rec": rec, "temp_next": None, "err": None}],
            "flog": {hour.isoformat(): {"1": [None, None]}},
            "params": [],
        }}},
    }
    await _setup_states(hass)
    await _setup_entry(hass, mock_entry)


async def test_setup_creates_entities(hass: HomeAssistant, mock_entry, mock_open_meteo) -> None:
    await _setup_states(hass)
    await _setup_entry(hass, mock_entry)
    eid = mock_entry.entry_id

    switch = hass.states.get(_eid(hass, f"{eid}_control_enabled", "switch"))
    assert switch.state == STATE_OFF  # observe mode by default

    release = hass.states.get(_eid(hass, f"{eid}_heating_release", "binary_sensor"))
    assert release.state in (STATE_ON, STATE_OFF)
    assert release.attributes["failsafe_reason"] is None

    hass.states.get(_eid(hass, f"{eid}_next_block", "sensor"))

    fc = hass.states.get(_eid(hass, "zone_eg_forecast_min", "sensor"))
    assert fc is not None
    assert len(fc.attributes["forecast"]) == 24
    assert hass.states.get(_eid(hass, "zone_eg_model_error", "sensor")) is not None
    assert hass.states.get(_eid(hass, "zone_eg_heat_demand", "binary_sensor")) is not None

    # zone entities live on their own device, linked to the subentry
    ent = er.async_get(hass).async_get(_eid(hass, "zone_eg_forecast_min", "sensor"))
    assert ent.config_subentry_id == "zone_eg"
    devices = dr.async_get(hass)
    device = devices.async_get(ent.device_id)
    assert device.name == "EG"
    house = devices.async_get_device_by_identifier((DOMAIN, eid), eid)
    assert device.via_device_id == house.id


async def test_next_block_sensor_follows_rollout(hass: HomeAssistant, mock_entry, mock_open_meteo) -> None:
    """The sensor shows the block the rollout expects; the planner's single-block choice can be a tie placeholder
    (several start times with exactly the same cost) and stays an attribute. Without a view: the planner."""
    await _setup_states(hass)
    await _setup_entry(hass, mock_entry)
    c = mock_entry.runtime_data
    eid = _eid(hass, f"{mock_entry.entry_id}_next_block", "sensor")
    vb = c.view_builder

    block = {"start": "2026-10-13T04:00:00+00:00", "end": "2026-10-13T08:00:00+00:00"}
    vb.view = {**vb.view, "explanation": {"code": "block_planned", "next_block": block}}
    vb._notify()
    st = hass.states.get(eid)
    assert st.state == block["start"]
    assert st.attributes["block_end"] == block["end"]
    assert st.attributes["source"] == "rollout"
    planner_start = c.data.block_start
    assert st.attributes["planner_block_start"] == (planner_start.isoformat() if planner_start else None)

    vb.view = {**vb.view, "explanation": {"code": "no_heating", "next_block": None}}  # rollout: nothing to do
    vb._notify()
    assert hass.states.get(eid).state == "unknown"

    vb.view = {"error": "boom"}
    vb._notify()
    st = hass.states.get(eid)
    assert st.attributes["source"] == "planner"
    assert st.state == (planner_start.isoformat() if planner_start else "unknown")


async def test_no_deprecation_warnings(hass: HomeAssistant, mock_entry, mock_open_meteo, caplog) -> None:
    await _setup_states(hass)
    await _setup_entry(hass, mock_entry)
    assert "deprecated" not in caplog.text


async def test_observe_mode_never_writes(hass: HomeAssistant, mock_entry, mock_open_meteo) -> None:
    mock_open_meteo(18.0)  # warm: planner does not want heat
    await _setup_states(hass, temp=22.0)
    await _setup_entry(hass, mock_entry)
    release = hass.states.get(_eid(hass, f"{mock_entry.entry_id}_heating_release", "binary_sensor"))
    assert release.state == STATE_OFF
    assert hass.states.get("input_number.summer_threshold").state == "16.0"
    assert mock_entry.runtime_data.data.override == "observe"


async def test_startup_waits_for_sensors_instead_of_releasing(
    hass: HomeAssistant, mock_entry, mock_open_meteo, freezer, hass_storage
) -> None:
    """HA restart: MQTT/Zigbee sensors come back a few minutes late – that is no reason to start the boiler."""
    from custom_components.thermocast.coordinator import STORAGE_VERSION

    freezer.move_to("2026-10-04 10:05:00+00:00")
    mock_open_meteo(18.0)
    hass_storage[f"{DOMAIN}.{mock_entry.entry_id}"] = {
        "version": STORAGE_VERSION, "key": f"{DOMAIN}.{mock_entry.entry_id}",
        "data": {"control_enabled": True, "actuator": {"commanded": False}, "zones": {}, "events": []},
    }
    await _setup_states(hass, temp=22.0, release=10)
    hass.states.async_set("sensor.living", "unavailable")
    hass.states.async_set("sensor.kitchen", "unavailable")
    await _setup_entry(hass, mock_entry)
    assert hass.states.get("input_number.summer_threshold").state == "10.0"  # held, not released
    assert mock_entry.runtime_data.data.override == "startup"

    hass.states.async_set("sensor.living", "22.0", {"device_class": "temperature"})  # back after 2 min
    freezer.tick(timedelta(minutes=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.runtime_data.data.failsafe_reason is None
    assert hass.states.get("input_number.summer_threshold").state == "10.0"
    # the panel must not keep the 'no plan yet' view from the first minute
    assert mock_entry.runtime_data.view["explanation"]["code"] != "no_forecast"
    assert mock_entry.runtime_data.view["zones"][0]["plan"]["mean"][mock_entry.runtime_data.view["window"]["now_index"]]


async def test_sensor_missing_after_startup_grace_releases(
    hass: HomeAssistant, mock_entry, mock_open_meteo, freezer, hass_storage
) -> None:
    from custom_components.thermocast.coordinator import STORAGE_VERSION

    freezer.move_to("2026-10-04 10:05:00+00:00")
    mock_open_meteo(18.0)
    hass_storage[f"{DOMAIN}.{mock_entry.entry_id}"] = {
        "version": STORAGE_VERSION, "key": f"{DOMAIN}.{mock_entry.entry_id}",
        "data": {"control_enabled": True, "actuator": {"commanded": False}, "zones": {}, "events": []},
    }
    await _setup_states(hass, temp=22.0, release=10)
    hass.states.async_set("sensor.living", "unavailable")
    hass.states.async_set("sensor.kitchen", "unavailable")
    await _setup_entry(hass, mock_entry)
    for _ in range(12):  # still missing after the grace period
        freezer.tick(timedelta(minutes=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.runtime_data.data.failsafe_reason == "no_temperature:EG"
    assert hass.states.get("input_number.summer_threshold").state == "16.0"


async def test_reload_does_not_flip_the_release(hass: HomeAssistant, mock_entry, mock_open_meteo, freezer) -> None:
    """Every config change reloads the entry – that must not switch the boiler on and off again."""
    mock_open_meteo(18.0)
    await _setup_states(hass, temp=22.0)
    await _setup_entry(hass, mock_entry)
    switch = _eid(hass, f"{mock_entry.entry_id}_control_enabled", "switch")
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("input_number.summer_threshold").state == "10.0"
    writes = []
    hass.bus.async_listen("state_changed", lambda e: e.data["entity_id"] == "input_number.summer_threshold"
                          and writes.append(e.data["new_state"].state))

    # an options change reloads the entry through the update listener
    hass.config_entries.async_update_entry(mock_entry, options={**mock_entry.options, "starts_weight": 60})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.runtime_data.config_entry.options["starts_weight"] == 60  # reloaded
    assert writes == [] and hass.states.get("input_number.summer_threshold").state == "10.0"


async def test_control_blocks_when_warm_and_unload_releases(
    hass: HomeAssistant, mock_entry, mock_open_meteo, freezer
) -> None:
    mock_open_meteo(18.0)
    await _setup_states(hass, temp=22.0)
    await _setup_entry(hass, mock_entry)
    switch = _eid(hass, f"{mock_entry.entry_id}_control_enabled", "switch")

    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(switch).state == STATE_ON
    assert hass.states.get("input_number.summer_threshold").state == "10.0"
    coordinator = mock_entry.runtime_data
    assert coordinator.data.override is None
    assert coordinator.data.planner_heat is False

    # fail-safe: unloading (disable / remove) hands the heating back
    assert await hass.config_entries.async_unload(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("input_number.summer_threshold").state == "16.0"


async def test_control_off_releases(hass: HomeAssistant, mock_entry, mock_open_meteo) -> None:
    mock_open_meteo(18.0)
    await _setup_states(hass, temp=22.0)
    await _setup_entry(hass, mock_entry)
    switch = _eid(hass, f"{mock_entry.entry_id}_control_enabled", "switch")
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("input_number.summer_threshold").state == "10.0"

    await hass.services.async_call("switch", "turn_off", {"entity_id": switch}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(switch).state == STATE_OFF
    assert hass.states.get("input_number.summer_threshold").state == "16.0"


async def test_missing_leading_sensor_failsafe(hass: HomeAssistant, mock_entry, mock_open_meteo) -> None:
    await _setup_states(hass)
    hass.states.async_set("sensor.living", "unavailable")
    hass.states.async_set("sensor.kitchen", "unavailable")
    await _setup_entry(hass, mock_entry)
    release = hass.states.get(_eid(hass, f"{mock_entry.entry_id}_heating_release", "binary_sensor"))
    assert release.state == STATE_ON
    assert release.attributes["failsafe_reason"] == "no_temperature:EG"


async def test_hour_close_survives_changed_sensor_layout(
    hass: HomeAssistant, mock_entry, mock_open_meteo, freezer
) -> None:
    """Regression: the running hour was collected before neighbours were added -> IndexError every 15 min."""
    from custom_components.thermocast.const import CONF_NEIGHBOR_SENSORS

    freezer.move_to("2026-10-04 10:05:00+00:00")
    mock_open_meteo(5.0)
    await _setup_states(hass)
    hass.states.async_set("sensor.hall", "19.0", {"device_class": "temperature"})
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_subentry(
        mock_entry, mock_entry.subentries["zone_eg"],
        data={**mock_entry.subentries["zone_eg"].data, CONF_NEIGHBOR_SENSORS: ["sensor.hall"]},
    )
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    z = mock_entry.runtime_data.zones["zone_eg"]
    z.acc["neighbors"] = [[]] * len(z.acc["neighbors"])  # samples from the old layout (no neighbour)

    freezer.move_to("2026-10-04 11:05:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.runtime_data.last_update_success
    assert z.model.n_updates == 1 and len(z.log) == 1
    assert z.log.to_list()[0]["rec"]["neighbors"] == [20.4]  # no sample -> falls back to the zone temperature


async def test_dhw_charging_is_not_space_heating(hass: HomeAssistant, mock_entry, mock_open_meteo, freezer) -> None:
    """Combi boiler: the pump runs with ~70 °C flow for hot water – that must not be learned as room heating."""
    from custom_components.thermocast.const import CONF_DHW_ENTITY

    freezer.move_to("2026-10-04 10:05:00+00:00")
    mock_open_meteo(5.0)
    await _setup_states(hass)
    hass.states.async_set("binary_sensor.heating_pump", "on")
    hass.states.async_set("binary_sensor.dhw_charging", "on")
    hass.states.async_set("sensor.flow", "70.0", {"device_class": "temperature"})
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, options={CONF_DHW_ENTITY: "binary_sensor.dhw_charging"})
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    freezer.move_to("2026-10-04 11:00:00+00:00")
    hass.states.async_set("binary_sensor.dhw_charging", "off")  # hour 11: space heating, the flow counts
    freezer.move_to("2026-10-04 11:05:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    z = mock_entry.runtime_data.zones["zone_eg"]
    assert z.log.to_list()[0]["rec"]["q"] == 0.0  # hour 10 was sampled during the charge

    freezer.move_to("2026-10-04 12:05:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert z.log.to_list()[-1]["rec"]["q"] > 40


async def test_frost_protection_pump_is_not_space_heating(hass: HomeAssistant, mock_entry, mock_open_meteo, freezer) -> None:
    """Release off, burner off, the pump circulates a cold flow (frost protection): no heat, no block hour."""
    freezer.move_to("2026-10-04 10:05:00+00:00")
    mock_open_meteo(5.0)
    await _setup_states(hass)
    hass.states.async_set("input_number.summer_threshold", "10.0")
    hass.states.async_set("binary_sensor.heating_pump", "on")
    hass.states.async_set("sensor.flow", "23.5", {"device_class": "temperature"})
    await _setup_entry(hass, mock_entry)
    z = mock_entry.runtime_data.zones["zone_eg"]
    q_on = z.q_on

    freezer.move_to("2026-10-04 11:05:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert z.log.to_list()[-1]["rec"]["q"] == 0.0
    assert z.q_on == q_on

    # the controller heats although blocked (release "Auto" below its threshold): a hot flow still counts
    hass.states.async_set("sensor.flow", "40.0", {"device_class": "temperature"})
    freezer.move_to("2026-10-04 12:05:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert z.log.to_list()[-1]["rec"]["q"] > 15


async def test_outdoor_sensor_offset_moves_the_forecast(
    hass: HomeAssistant, mock_entry, mock_open_meteo, freezer, hass_storage
) -> None:
    """The outdoor sensor reads 2 K above the forecast: each closed hour teaches the offset, the plan uses it."""
    from custom_components.thermocast.coordinator import build_plan_inputs
    from custom_components.thermocast.core.forecast import T_SD_FLOOR
    from custom_components.thermocast.core.weather import BIAS_ALPHA, BIAS_MIN_WEIGHT

    freezer.move_to("2026-10-04 10:05:00+00:00")
    mock_open_meteo(5.0)
    await _setup_states(hass)
    hass.states.async_set("sensor.outdoor", "7.0", {"device_class": "temperature"})
    await _setup_entry(hass, mock_entry)
    c = mock_entry.runtime_data
    assert c.outdoor_bias.empty and c.forecast.t_out[0] == 5.0

    freezer.move_to("2026-10-04 11:05:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    expect = 2.0 * BIAS_ALPHA / BIAS_MIN_WEIGHT  # one day of samples: shrunk towards 0
    assert c.outdoor_bias.weight[10] > 0 and c.outdoor_bias.offset(c.forecast.times[0]) == pytest.approx(expect)
    assert c.forecast.t_out[0] == pytest.approx(5.0 + expect) and c.forecast.t_out_raw[0] == 5.0
    from homeassistant.util import dt as dt_util

    idx0 = c.forecast.index_of(dt_util.utcnow())
    inputs = build_plan_inputs(hass, c.zones, c.forecast, idx0, 12)
    assert inputs[0].future[0].t_out == pytest.approx(5.0 + expect)
    assert 0 < inputs[0].future[0].t_out_sd < inputs[0].future[11].t_out_sd == pytest.approx(T_SD_FLOOR)

    await c.async_save()
    assert hass_storage[f"{DOMAIN}.{mock_entry.entry_id}"]["data"]["outdoor"]["bias"]["weight"][10] > 0


async def test_radiator_heats_only_while_its_thermostat_heats(
    hass: HomeAssistant, mock_entry, mock_open_meteo, freezer
) -> None:
    """TRVs report no valve position – the thermostat's hvac_action decides whether the radiator gets heat."""
    from custom_components.thermocast.const import CONF_HEAT_TYPE, CONF_VALVE_ENTITY

    freezer.move_to("2026-10-04 10:05:00+00:00")
    mock_open_meteo(5.0)
    await _setup_states(hass)
    hass.states.async_set("binary_sensor.heating_pump", "on")
    hass.states.async_set("sensor.flow", "45.0", {"device_class": "temperature"})
    hass.states.async_set("climate.trv", "heat", {"hvac_action": "idle"})
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_subentry(
        mock_entry, mock_entry.subentries["zone_eg"],
        data={**mock_entry.subentries["zone_eg"].data, CONF_HEAT_TYPE: "radiator", CONF_VALVE_ENTITY: "climate.trv"},
    )
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    freezer.move_to("2026-10-04 11:00:00+00:00")
    hass.states.async_set("climate.trv", "heat", {"hvac_action": "heating"})
    freezer.move_to("2026-10-04 11:05:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    z = mock_entry.runtime_data.zones["zone_eg"]
    assert z.log.to_list()[0]["rec"]["q"] == 0.0  # pump ran, but the valve stayed closed

    freezer.move_to("2026-10-04 12:05:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert z.log.to_list()[-1]["rec"]["q"] == pytest.approx(45.0 - 20.4)


async def test_cycling_burner_is_learned_time_weighted(
    hass: HomeAssistant, mock_entry, mock_open_meteo, freezer, hass_storage
) -> None:
    """A 6-min burner run between 15-min updates: the heating proxy follows the flow by state change."""
    freezer.move_to("2026-10-04 10:05:00+00:00")
    mock_open_meteo(5.0)
    await _setup_states(hass)
    hass.states.async_set("binary_sensor.heating_pump", "on")
    hass.states.async_set("sensor.flow", "25.0", {"device_class": "temperature"})
    await _setup_entry(hass, mock_entry)
    for at, flow in (("10:59", "25.2"), ("11:00", "25.0"), ("11:20", "47.4"), ("11:26", "25.0"), ("11:50", "25.1")):
        freezer.move_to(f"2026-10-04 {at}:00+00:00")
        hass.states.async_set("sensor.flow", flow, {"device_class": "temperature"})
        await hass.async_block_till_done()
    zr = mock_entry.runtime_data.zones["zone_eg"]
    await mock_entry.runtime_data.async_save()  # the running hour survives a restart
    pending = hass_storage[f"{DOMAIN}.{mock_entry.entry_id}"]["data"]["zones"]["zone_eg"]["pending"]
    assert pending["q_tw"]["2026-10-04T11:00:00+00:00"][1] == 50 * 60

    freezer.move_to("2026-10-04 12:05:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    q = zr.log.to_list()[-1]["rec"]["q"]
    assert zr.log.to_list()[-1]["t"] == "2026-10-04T11:00:00+00:00"
    assert q == pytest.approx((44 * (25.0 - 20.4) + 6 * (47.4 - 20.4) + 10 * (25.1 - 20.4)) / 60, abs=0.01)


async def test_hour_close_learns_and_persists(
    hass: HomeAssistant, mock_entry, mock_open_meteo, freezer, hass_storage
) -> None:
    freezer.move_to("2026-10-04 10:05:00+00:00")
    mock_open_meteo(5.0)
    await _setup_states(hass)
    await _setup_entry(hass, mock_entry)
    err_sensor = _eid(hass, "zone_eg_model_error", "sensor")
    assert hass.states.get(err_sensor).attributes["updates"] == 0

    for _ in range(5):  # 15-min ticks into the next hour
        freezer.tick(timedelta(minutes=15))
        hass.states.async_set("sensor.living", "20.2", {"device_class": "temperature"})
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get(err_sensor).attributes["updates"] == 1
    freezer.tick(timedelta(seconds=61))  # debounced saves
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    stored = hass_storage[f"{DOMAIN}.{mock_entry.entry_id}"]["data"]
    assert stored["zones"]["zone_eg"]["model"]
    assert stored["control_enabled"] is False
    pending = stored["zones"]["zone_eg"]["pending"]
    assert pending["hour"] == "2026-10-04T11:00:00+00:00" and pending["acc"]["q"]
    # hour log for the model-quality tab (separate, larger store)
    zone = hass_storage[f"{DOMAIN}.{mock_entry.entry_id}.logs"]["data"]["zones"]["zone_eg"]
    assert len(zone["log"]) == 1
    entry = zone["log"][0]
    assert entry["t"] == "2026-10-04T10:00:00+00:00"
    assert entry["rec"]["temp"] == 20.4 and entry["temp_next"] == pytest.approx(20.3)  # (20.2 + 20.4) / 2
    assert entry["err"] is not None
    assert zone["params"][0]["date"] == "2026-10-04" and "loss" in zone["params"][0]["theta"]
    # the operational forecast is logged by the view builder every hour
    assert zone["flog"]

    # the view shows the causes of the logged hour (hindcast)
    view = mock_entry.runtime_data.view
    i10 = view["hours"].index("2026-10-04T10:00:00+00:00")
    assert view["zones"][0]["contrib"][i10]
    assert view["zones"][0]["forecast6"][i10] is None  # nothing was predicted 6 h before

    # survives a reload – including the running hour, which then closes normally
    assert await hass.config_entries.async_reload(mock_entry.entry_id)
    await hass.async_block_till_done()
    zr = mock_entry.runtime_data.zones["zone_eg"]
    assert len(zr.log) == 1
    assert zr.pending_hour.isoformat() == "2026-10-04T11:00:00+00:00" and zr.acc["q"]
    freezer.move_to("2026-10-04 12:05:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(zr.log) == 2 and zr.log.to_list()[-1]["t"] == "2026-10-04T11:00:00+00:00"
    assert zr.model.n_updates == 2  # the hour across the reload was learned


async def test_control_since_is_set_once(hass: HomeAssistant, mock_entry, mock_open_meteo) -> None:
    await _setup_states(hass)
    await _setup_entry(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    assert coordinator.control_since is None
    await coordinator.async_set_control(True)
    first = coordinator.control_since
    await coordinator.async_set_control(False)
    await coordinator.async_set_control(True)
    assert first is not None and coordinator.control_since == first


async def test_no_forecast_failsafe(hass: HomeAssistant, mock_entry, aioclient_mock) -> None:
    aioclient_mock.get("https://api.open-meteo.com/v1/forecast", status=500)
    await _setup_states(hass)
    await _setup_entry(hass, mock_entry)
    release = hass.states.get(_eid(hass, f"{mock_entry.entry_id}_heating_release", "binary_sensor"))
    assert release.state == STATE_ON
    assert release.attributes["failsafe_reason"] == "no_forecast"


def test_missing_vs_zero():
    from custom_components.thermocast.coordinator import _or

    assert _or(0.0, 20.5) == 0.0  # a neighbour at 0 °C is a value, not "missing"
    assert _or(None, 20.5) == 20.5


async def test_block_hour_learns_burner_starts(
    hass: HomeAssistant, mock_entry, mock_open_meteo, freezer, hass_storage
) -> None:
    """The starts counter's increases in a block hour (not the block's first hour) teach the cycling rate."""
    from custom_components.thermocast.const import CONF_BURNER_STARTS

    freezer.move_to("2026-10-04 09:05:00+00:00")
    mock_open_meteo(-5.0)
    await _setup_states(hass)
    hass.states.async_set("binary_sensor.heating_pump", "on")
    hass.states.async_set("sensor.flow", "45.0", {"device_class": "temperature"})
    hass.states.async_set("sensor.burner_starts", "100")
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, options={CONF_BURNER_STARTS: "sensor.burner_starts"})
    await _setup_entry(hass, mock_entry)
    c = mock_entry.runtime_data
    assert c.cycle.n == 0

    counter = 100
    while dt_util.utcnow() < datetime(2026, 10, 4, 11, 20, tzinfo=UTC):
        freezer.tick(timedelta(minutes=10))
        if dt_util.utcnow().hour == 10 and dt_util.utcnow().minute in (25, 55):
            counter += 1  # two restarts inside the 10:00 hour
            hass.states.async_set("sensor.burner_starts", str(counter))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

    # 09:00 was seen only in part (the counter is followed since 09:05); 10:00 is a block hour with two starts
    assert c.cycle.n == 1 and c.cycle.last == {"closed": 0.0, "starts": 2.0}
    freezer.tick(timedelta(seconds=61))  # debounced saves
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass_storage[f"{DOMAIN}.{mock_entry.entry_id}"]["data"]["cycle"]["n"] == 1
    assert c.view["decision"]["rules"]["cycle"]["n"] == 1


@pytest.mark.parametrize("mode", ["end", "continue", "off"])
async def test_block_ends_with_the_long_burner_run(
    hass: HomeAssistant, mock_entry, mock_open_meteo, freezer, mode: str
) -> None:
    """Option on: the boiler ends its long run at the hysteresis -> the planner decides afresh (a restart costs a
    start) and the block may end before the minimum block; restarts into the warm circuit would only cycle.
    Planner still wants heat: the block goes on and the run is logged once as ``block_run_continue``."""
    from custom_components.thermocast.const import CONF_BURNER_ACTIVE, CONF_END_ON_BURNER_OFF, CONF_MIN_BLOCK_H

    enabled = mode != "off"

    freezer.move_to("2026-12-04 10:00:00+00:00")
    mock_open_meteo(-5.0)  # the payload follows the (frozen) clock – otherwise a forecast gap forces the release
    await _setup_states(hass)  # cold: the planner wants heat
    hass.states.async_set("binary_sensor.burner", "off")
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_entry,
        options={CONF_BURNER_ACTIVE: "binary_sensor.burner", CONF_END_ON_BURNER_OFF: enabled, CONF_MIN_BLOCK_H: 3},
    )
    await _setup_entry(hass, mock_entry)
    switch = _eid(hass, f"{mock_entry.entry_id}_control_enabled", "switch")
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("input_number.summer_threshold").state == "16.0"

    c = mock_entry.runtime_data
    assert not c.actuator.forced  # a planned block, not the fail-safe
    orig, seen = c._forecast_and_plan, []

    async def plan(now, running_block=True):
        result = await orig(now, running_block=running_block)
        seen.append(running_block)
        if not running_block and mode == "end":  # without the running block's free continuation the next block is in 3 h
            result.update(want_heat=False, block_start=now + timedelta(hours=3), block_end=now + timedelta(hours=5))
        return result

    c._forecast_and_plan = plan

    async def tick(minutes: int) -> None:
        freezer.tick(timedelta(minutes=minutes))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

    await tick(5)
    hass.states.async_set("binary_sensor.burner", "on")
    for _ in range(3):
        await tick(15)
    assert hass.states.get("input_number.summer_threshold").state == "16.0"  # the run is not over yet
    hass.states.async_set("binary_sensor.burner", "off")  # 45 min: switch-off hysteresis reached
    await tick(1)
    await tick(15)  # a further update before the next burner start: no second event

    events = [e for e in c.events.to_list() if e["type"] == "block_run_end"]
    kept = [e for e in c.events.to_list() if e["type"] == "block_run_continue"]
    if mode == "continue":
        assert False in seen and not events
        assert hass.states.get("input_number.summer_threshold").state == "16.0"
        assert len(kept) == 1 and kept[0]["detail"] == "45 min"
        # after the long run every restart is a decision point: a 6-min run in the warm circuit
        seen.clear()
        hass.states.async_set("binary_sensor.burner", "on")
        await tick(6)
        assert False not in seen  # burning: the block runs
        hass.states.async_set("binary_sensor.burner", "off")
        await tick(1)
        await tick(15)
        assert False in seen
        kept = [e for e in c.events.to_list() if e["type"] == "block_run_continue"]
        assert [e["detail"] for e in kept] == ["45 min", "6 min"]
    elif enabled:
        assert False in seen
        assert hass.states.get("input_number.summer_threshold").state == "10.0"  # before the 3 h minimum block
        assert events and events[0]["detail"] == "45 min"
    else:
        assert False not in seen and not events and not kept
        assert hass.states.get("input_number.summer_threshold").state == "16.0"


@pytest.mark.parametrize("enabled", [True, False])
async def test_soak_radiators_after_the_long_run(
    hass: HomeAssistant, mock_entry, mock_open_meteo, freezer, enabled: bool
) -> None:
    """Option on: once the block had its long burner run, the thermostat rooms are asked to take heat (``soak``) –
    also while the next run burns; before the long run and with the option off they are not."""
    from custom_components.thermocast.const import CONF_BURNER_ACTIVE, CONF_SOAK_RADIATORS

    freezer.move_to("2026-12-04 10:00:00+00:00")
    mock_open_meteo(-5.0)
    await _setup_states(hass)  # cold: the planner wants heat
    hass.states.async_set("binary_sensor.burner", "off")
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_entry, options={CONF_BURNER_ACTIVE: "binary_sensor.burner", CONF_SOAK_RADIATORS: enabled}
    )
    await _setup_entry(hass, mock_entry)
    switch = _eid(hass, f"{mock_entry.entry_id}_control_enabled", "switch")
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)

    c = mock_entry.runtime_data
    assert not c.actuator.forced and c.actuator.commanded
    orig, soaks = c.zone_actuator.async_apply, []

    async def apply(*args, **kwargs):
        soaks.append(kwargs.get("soak", False))
        return await orig(*args, **kwargs)

    c.zone_actuator.async_apply = apply

    async def tick(minutes: int) -> None:
        freezer.tick(timedelta(minutes=minutes))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

    await tick(5)
    hass.states.async_set("binary_sensor.burner", "on")
    await tick(15)
    assert soaks and not any(soaks)  # the long run is not over yet
    await tick(30)
    hass.states.async_set("binary_sensor.burner", "off")  # 45 min: the block's long run
    await tick(15)
    hass.states.async_set("binary_sensor.burner", "on")  # a short restart: still the holding phase
    await tick(15)
    assert soaks[-1] is enabled and soaks[-2] is enabled
