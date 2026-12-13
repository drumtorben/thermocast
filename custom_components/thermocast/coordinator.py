"""Coordinator: read sensors, learn online, forecast, plan, actuate."""
from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, time, timedelta
from functools import partial
from statistics import fmean
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_point_in_utc_time, async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .actuator import Actuator
from .const import (
    CALIBRATION_DAYS,
    CHARGE_MIN_COMFORT_H,
    CHARGE_NEED_H,
    CONF_ACTIVE_FROM,
    CONF_ACTIVE_TO,
    CONF_ANTI_CYCLE_MIN,
    CONF_BASE_TEMP,
    CONF_BT_CONTROL,
    CONF_BT_ENTITY,
    CONF_BURNER_ACTIVE,
    CONF_BURNER_STARTS,
    CONF_CALIBRATE_SIGMA,
    CONF_COMFORT_BAND,
    CONF_COMFORT_HIGH,
    CONF_COMFORT_SCHEDULE,
    CONF_COMFORT_TEMP,
    CONF_CONFIDENCE_Z,
    CONF_DHW_ENTITY,
    CONF_END_ON_BURNER_OFF,
    CONF_FLOW_TEMP_SENSOR,
    CONF_FORGETTING,
    CONF_GAIN_ENTITIES,
    CONF_HEAT_TYPE,
    CONF_HEATING_ACTIVE,
    CONF_LEADS_RELEASE,
    CONF_MIN_BLOCK_H,
    CONF_NEIGHBOR_SENSORS,
    CONF_OUTDOOR_SENSOR,
    CONF_PRECHARGE_H,
    CONF_QUIET_FROM,
    CONF_QUIET_OPEN,
    CONF_QUIET_SCHEDULE,
    CONF_QUIET_TO,
    CONF_RELEASE_ENTITY,
    CONF_RELEASE_OFF,
    CONF_RELEASE_ON,
    CONF_SOAK_RADIATORS,
    CONF_STARTS_WEIGHT,
    CONF_SURFACES,
    CONF_TEMP_SENSORS,
    CONF_VALVE_ENTITY,
    CONF_WINDOW_ENTITIES,
    DEFAULT_ANTI_CYCLE_MIN,
    DEFAULT_BASE_OFFSET,
    DEFAULT_CALIBRATE_SIGMA,
    DEFAULT_CONFIDENCE_Z,
    DEFAULT_END_ON_BURNER_OFF,
    DEFAULT_FORGETTING,
    DEFAULT_HIGH_OFFSET,
    DEFAULT_MIN_BLOCK_H,
    DEFAULT_PRECHARGE_H,
    DEFAULT_Q_ON,
    DEFAULT_SOAK_RADIATORS,
    DEFAULT_STARTS_WEIGHT,
    DOMAIN,
    FORECAST_MAX_AGE,
    FORECAST_STALE_FAILSAFE,
    HORIZON_HOURS,
    STORAGE_VERSION,
    SUBENTRY_ZONE,
    UPDATE_INTERVAL,
    VACATION_NO_FORECAST_MARGIN,
)
from .core.cycling import CycleRate, closed_share, cycle_sample
from .core.forecast import Forecast, fetch_forecast
from .core.model import HourRecord, OnlineZoneModel, SurfaceSpec, ZoneSpec, gain_path, typical_gains, update_q_on
from .core.planner import PlanResult, ZonePlanInput, charge_cost, plan, violations
from .core.quality import ForecastLog, RingLog, calibration, measured_by_hour, param_snapshot, std_scale_profile
from .core.rollout import block_lengths_for
from .core.rules import (
    STALE_DRIFT_K,
    BurnerRuns,
    binary_value,
    hvac_heating,
    next_on_hours,
    release_value,
    silent_drift,
    trim_tail_restart,
    window_recovering,
    window_recovery_temp,
)
from .core.series import IDLE_FLOW_MAX, HourlyIntegral
from .core.vacation import AWAY, Vacation
from .core.weather import OutdoorBias
from .events import EventLog
from .view_builder import ViewBuilder
from .zone_actuator import ZoneActuator

_LOGGER = logging.getLogger(__name__)
PARAM_HISTORY_DAYS = 30
SAVE_DELAY_S = 60
ISSUE_FAILSAFE = "failsafe"
FAILSAFE_ISSUE_AFTER = timedelta(hours=1)
STARTUP_GRACE = timedelta(minutes=5)  # after a start: missing sensors/forecast hold the state for this long
STARTUP_RECHECK = timedelta(minutes=1)  # … and are checked again every minute
STALE_MIN_UPDATES = 72  # learned hours before the model's expected change may call a silent sensor frozen
STARTUP_HOLD_REASONS = ("no_temperature", "no_forecast", "forecast_gap", "no_zones")
WARMSTART_HOLD_MAX = timedelta(minutes=10)  # a zone model on its prior holds the release until the warm start
RELOADING = "reloading"  # set by the update listener: the next unload is a self-reload, not a removal
FORECAST_CACHE = "forecast"  # entry id -> Forecast: a reload reuses a fresh forecast instead of fetching again
TW_MIN_COVERED = timedelta(minutes=15)  # less of the hour followed by state change: the samples decide


# --------------------------------------------------------------------- helpers
def _num(hass: HomeAssistant, entity_id: str | None) -> float | None:
    if not entity_id:
        return None
    st = hass.states.get(entity_id)
    if st is None:
        return None
    try:
        v = float(st.state)
    except (TypeError, ValueError):
        return binary_value(st.state)  # on/off, true/false, an/aus … -> 1.0 / 0.0
    return v if math.isfinite(v) else None


def _is_on(hass: HomeAssistant, entity_id: str | None) -> bool | None:
    st = hass.states.get(entity_id) if entity_id else None
    v = binary_value(st.state) if st is not None else None
    return None if v is None else v > 0


def _valve_share(hass: HomeAssistant, entity_id: str) -> float | None:
    """Radiator valve 0..1: a thermostat's ``hvac_action`` (heating/idle) or an opening in %."""
    if entity_id.startswith("climate."):
        st = hass.states.get(entity_id)
        return hvac_heating(st.attributes.get("hvac_action")) if st is not None else None
    v = _num(hass, entity_id)
    return None if v is None else min(1.0, max(0.0, v / 100.0))


def _cycle_valve_entity(z: ZoneRuntime) -> str | None:
    """Valve signal of a thermostat-controlled room for the burner cycling: its valve entity, else the thermostat."""
    if not z.cfg.get(CONF_BT_CONTROL):
        return None
    return z.cfg.get(CONF_VALVE_ENTITY) or z.cfg.get(CONF_BT_ENTITY) or None


def _or(value: float | None, default: float | None) -> float | None:
    """``value`` unless it is missing – unlike ``value or default`` this keeps 0.0."""
    return default if value is None else value


def _mean(values: list[float]) -> float | None:
    vals = [v for v in values if v is not None and math.isfinite(v)]
    return fmean(vals) if vals else None


def _column(rows: list[list[float | None]], i: int) -> list[float | None]:
    """Column ``i`` of the per-sample rows; rows from another sensor layout simply lack it."""
    return [row[i] if i < len(row) else None for row in rows]


def _parse_time(value: str) -> time:
    return time.fromisoformat(value)


def _in_window(local: datetime, start: time, end: time) -> bool:
    t = local.time()
    return start <= t < end if start <= end else (t >= start or t < end)


# ------------------------------------------------------------------- runtime
@dataclass
class ZoneRuntime:
    subentry_id: str
    title: str
    cfg: dict[str, Any]
    model: OnlineZoneModel
    pending_hour: datetime | None = None
    pending_temp: float | None = None
    acc: dict[str, list] = field(default_factory=dict)
    q_on: float = DEFAULT_Q_ON
    log: RingLog = field(default_factory=RingLog)  # closed hours: inputs, measurement, a-priori error
    flog: ForecastLog = field(default_factory=ForecastLog)  # operational predictions (rollout)
    params: list[dict[str, Any]] = field(default_factory=list)  # daily parameter snapshots
    std_scale: tuple[float, ...] = ()  # calibrated σ factor per hour ahead (from the forecast log)
    schedule_plan: dict[str, list[dict[str, Any]]] | None = None  # weekly plan of the comfort schedule
    quiet_plan: dict[str, list[dict[str, Any]]] | None = None  # weekly plan of the quiet-time schedule
    precharge_h: int = DEFAULT_PRECHARGE_H  # house option: charge in a block when comfort starts within this
    # per planned hour (UTC start): would the zone fall below its lower bound soon without heating? (unknown = yes)
    charge_need: dict[datetime, bool] = field(default_factory=dict)
    # "valve open" in quiet time: per planned quiet hour (UTC start) open or shut, and the running quiet time's decision
    quiet_open: dict[datetime, bool] = field(default_factory=dict)
    quiet_decided: bool | None = None  # set by the zone actuator, kept to the end of the quiet time
    vacation: Vacation = field(default_factory=Vacation)  # house-wide, set by the coordinator
    # airing (window entities, tracked by state change – a short airing often falls between two updates)
    window_open: bool = False
    window_seen: bool = False  # opened since the last sample
    window_before: float | None = None  # zone temperature when the window opened
    window_closed: datetime | None = None  # last close: the air recovers from the walls for a while
    # heating proxy and pump share, time-weighted from state changes (a cycling burner's short runs fall
    # between the 15-min samples); the samples in ``acc`` remain the fallback for hours not covered
    q_tw: HourlyIntegral = field(default_factory=HourlyIntegral)
    pump_tw: HourlyIntegral = field(default_factory=HourlyIntegral)
    valve_tw: HourlyIntegral = field(default_factory=HourlyIntegral)  # burner cycling: is the room taking heat?
    # frozen sensor: change the model expects since the sensor last reported, and since when it counts as frozen
    silent_drift: float = 0.0
    stale_since: datetime | None = None

    def reset_acc(self) -> None:
        self.acc = {"t_out": [], "q": [], "neighbors": [], "gains": [], "window": [], "pump": []}


@dataclass
class ZoneResult:
    temp: float | None
    times: list[datetime] = field(default_factory=list)
    mean: list[float] = field(default_factory=list)
    lower: list[float] = field(default_factory=list)
    comfort_low: list[float | None] = field(default_factory=list)
    min_lower: float | None = None
    demand: bool = False
    mae: float = 0.0
    n_updates: int = 0
    solar: dict[str, float] = field(default_factory=dict)
    params: dict[str, float] = field(default_factory=dict)


@dataclass
class ThermocastData:
    zones: dict[str, ZoneResult]
    want_heat: bool
    release_on: bool
    control_enabled: bool
    block_start: datetime | None
    block_end: datetime | None
    failsafe_reason: str | None
    forecast_age_min: float | None
    override: str | None = None  # observe | failsafe | min_block | min_pause | budget | bridge | startup | warmstart
    planner_heat: bool | None = None  # raw planner wish (before fail-safe)
    bt: dict[str, dict[str, Any]] = field(default_factory=dict)  # Better Thermostat target per controlled zone


WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def _as_time(value: Any) -> time:
    return value if isinstance(value, time) else time.fromisoformat(str(value))


def _in_schedule(local: datetime, plan: dict[str, list[dict[str, Any]]]) -> bool:
    t = local.time()
    for block in plan.get(WEEKDAYS[local.weekday()], []):
        start, end = _as_time(block["from"]), _as_time(block["to"])
        if start <= t and (t < end or end == time.max or end == time(0)):
            return True
    return False


def zone_comfort(z: ZoneRuntime, when: datetime) -> float | None:
    """Lower comfort bound at ``when`` (None outside comfort). A schedule helper, if configured and
    readable, replaces the fixed from/until window. No comfort during a vacation (incl. its preheat lead)."""
    if z.vacation.phase(when):
        return None
    local = dt_util.as_local(when)
    if z.schedule_plan is not None:
        active = _in_schedule(local, z.schedule_plan)
    else:
        active = _in_window(local, _parse_time(z.cfg[CONF_ACTIVE_FROM]), _parse_time(z.cfg[CONF_ACTIVE_TO]))
    if not active:
        return None
    return float(z.cfg[CONF_COMFORT_TEMP]) - float(z.cfg[CONF_COMFORT_BAND])


def _away(z: ZoneRuntime, when: datetime | None) -> bool:
    return when is not None and z.vacation.phase(when) == AWAY


def zone_high(z: ZoneRuntime, when: datetime | None = None) -> float:
    """Upper bound: a block may charge the zone up to here (default comfort + 1 K); away on vacation the
    lowered base + 1 K (never above the normal bound)."""
    value = z.cfg.get(CONF_COMFORT_HIGH)
    high = float(value) if value is not None else float(z.cfg[CONF_COMFORT_TEMP]) + DEFAULT_HIGH_OFFSET
    return min(high, zone_base(z, when) + DEFAULT_HIGH_OFFSET) if _away(z, when) else high


def zone_base(z: ZoneRuntime, when: datetime | None = None) -> float:
    """Lower bound outside comfort time (default comfort − 2 K); away on vacation at most the vacation floor.
    Without ``when`` the configured base (no vacation)."""
    value = z.cfg.get(CONF_BASE_TEMP)
    base = float(value) if value is not None else float(z.cfg[CONF_COMFORT_TEMP]) - DEFAULT_BASE_OFFSET
    return min(base, z.vacation.floor) if _away(z, when) else base


def zone_floor(z: ZoneRuntime, when: datetime) -> float:
    """Effective lower bound for the planner: comfort − band in comfort time, otherwise the base temperature."""
    low = zone_comfort(z, when)
    return low if low is not None else zone_base(z, when)


def zone_quiet(z: ZoneRuntime, when: datetime, lead: timedelta = timedelta(0)) -> bool:
    """Inside the zone's quiet time (no thermostat writes): the from/until window or the quiet schedule
    (e.g. nap + night); ``lead`` looks ahead (set the floor in time)."""
    local = dt_util.as_local(when + lead)
    start, end = z.cfg.get(CONF_QUIET_FROM), z.cfg.get(CONF_QUIET_TO)
    if start and end and _in_window(local, _parse_time(start), _parse_time(end)):
        return True
    return z.quiet_plan is not None and _in_schedule(local, z.quiet_plan)


def zone_charge_target(z: ZoneRuntime, when: datetime, soak: bool = False) -> float:
    """How far a block charges the zone: the upper bound in comfort time or when comfort starts within
    ``z.precharge_h`` hours, otherwise the current lower bound (a room nobody uses before next week stays cool).
    In comfort time it charges only if there is comfort CHARGE_MIN_COMFORT_H hours ahead or later – near the end of
    comfort the charge would outlast its use, so it holds comfort − band. Before a short comfort window (e.g. one
    hour at bedtime) it still charges: that charge is what the window needs. A zone that would not fall below its
    lower bound without heating (``z.charge_need``, set when planning) holds it too.
    ``soak``: the block's holding phase (it had its long burner run) – the zone takes heat up to its upper bound in or
    shortly before comfort time, also without a need and near the end of comfort: an open valve keeps the boiler's
    runs long instead of cycling into closed circuits."""

    def comfort_in(first: int, last: int) -> bool:
        return any(zone_comfort(z, when + timedelta(hours=h)) is not None for h in range(first, last + 1))

    if soak:
        return zone_high(z, when) if comfort_in(0, z.precharge_h) else zone_floor(z, when)
    if not z.charge_need.get(when.replace(minute=0, second=0, microsecond=0), True):
        return zone_floor(z, when)
    if zone_comfort(z, when) is not None:
        ending = not comfort_in(CHARGE_MIN_COMFORT_H, max(CHARGE_MIN_COMFORT_H, z.precharge_h))
        return zone_floor(z, when) if ending else zone_high(z, when)
    return zone_high(z, when) if comfort_in(0, z.precharge_h) else zone_floor(z, when)


def zone_charge_cap(z: ZoneRuntime, when: datetime) -> float | None:
    """Where the zone's thermostat closes during a block: the charge target, in quiet time the base temperature.
    None = no thermostat control (the zone takes what it gets)."""
    if not z.cfg.get(CONF_BT_CONTROL):
        return None
    if not zone_quiet(z, when):
        return zone_charge_target(z, when)
    if zone_quiet_valve_open(z, when):
        return None  # the valve stays open all quiet time: the zone takes what a block gives
    return zone_base(z, when)


def zone_quiet_valve_open(z: ZoneRuntime, when: datetime) -> bool:
    """A "valve open" zone keeps its valve open in this (planned) quiet hour."""
    return bool(z.cfg.get(CONF_QUIET_OPEN)) and z.quiet_open.get(when.replace(minute=0, second=0, microsecond=0), False)


def _quiet_open_plan(z: ZoneRuntime, starts: list[datetime], low: set[int]) -> dict[datetime, bool]:
    """Per planned quiet hour: is the valve open? One decision per quiet time – open if the zone falls below its lower
    bound in it without heating (``low``: hours whose end is too cold); a quiet time running or starting within the hour
    keeps the actuator's decision once made (``z.quiet_decided``)."""
    out: dict[datetime, bool] = {}
    quiet = [zone_quiet(z, t) for t in starts]
    for h in range(len(starts)):
        if not quiet[h] or (h and quiet[h - 1]):
            continue
        end = next((k for k in range(h, len(starts)) if not quiet[k]), len(starts))
        is_open = any(k in low for k in range(h, end))
        if h <= 1 and z.quiet_decided is not None:
            is_open = z.quiet_decided
        out.update({starts[k]: is_open for k in range(h, end)})
    return out


def zone_window_open(hass: HomeAssistant, z: ZoneRuntime) -> bool:
    """A window of the zone is open right now."""
    return any(_is_on(hass, e) for e in z.cfg.get(CONF_WINDOW_ENTITIES, []))


def zone_temp(hass: HomeAssistant, z: ZoneRuntime) -> float | None:
    return _mean([_num(hass, e) for e in z.cfg.get(CONF_TEMP_SENSORS, [])])


def zone_last_report(hass: HomeAssistant, z: ZoneRuntime) -> datetime | None:
    """Latest report of any of the zone's temperature sensors (a report with an unchanged value counts too)."""
    times = [
        st.last_reported for e in z.cfg.get(CONF_TEMP_SENSORS, [])
        if (st := hass.states.get(e)) is not None and _num(hass, e) is not None
    ]
    return max(times) if times else None


def expected_change(model: OnlineZoneModel, rec: HourRecord) -> float:
    """Change of the zone the model expects over the hour ``rec`` (K, 0 if it cannot say)."""
    if not math.isfinite(rec.t_out) or model.n_updates < STALE_MIN_UPDATES:  # an untrained model cannot judge
        return 0.0
    pred = model.predict(rec.temp, [rec], with_contrib=False).mean[0]
    return pred - rec.temp if math.isfinite(pred) else 0.0


def heating_inputs(
    hass: HomeAssistant, data: Mapping[str, Any], options: Mapping[str, Any]
) -> tuple[bool | None, float | None]:
    """(space heating running, flow temperature) right now."""
    flow = _num(hass, data.get(CONF_FLOW_TEMP_SENSOR))
    heating = _is_on(hass, data.get(CONF_HEATING_ACTIVE)) if data.get(CONF_HEATING_ACTIVE) else None
    if heating is None and flow is not None and not data.get(CONF_HEATING_ACTIVE):
        # no 'heating active' entity configured: rely on flow temperature only
        # (less accurate – DHW charging also raises the boiler flow temperature)
        heating = True
    if _is_on(hass, options.get(CONF_DHW_ENTITY)):
        heating = False  # combi boiler: hot water charging runs the same pump with a hot flow
    if heating and flow is not None and flow < IDLE_FLOW_MAX and not _release_allowed(hass, data):
        heating = False  # frost protection: the pump circulates, the burner stays off
    return heating, flow


def _release_allowed(hass: HomeAssistant, data: Mapping[str, Any]) -> bool:
    """False only if the release entity says blocked (unknown or not configured: allowed)."""
    eid = data.get(CONF_RELEASE_ENTITY)
    state = hass.states.get(eid) if eid else None
    if state is None:
        return True
    return release_value(state.state, eid, data.get(CONF_RELEASE_ON), data.get(CONF_RELEASE_OFF)) != 0.0


def zone_q(hass: HomeAssistant, z: ZoneRuntime, temp: float, heating: bool | None, flow: float | None) -> float:
    """Heating proxy of the zone right now: flow above the room while the pump heats (× valve share)."""
    if not heating or flow is None:
        return 0.0
    q = max(0.0, flow - temp)
    if z.cfg.get(CONF_HEAT_TYPE) == "radiator" and z.cfg.get(CONF_VALVE_ENTITY):
        valve = _valve_share(hass, z.cfg[CONF_VALVE_ENTITY])
        q *= valve if valve is not None else 0.0
    return q


def zone_airing(hass: HomeAssistant, z: ZoneRuntime, now: datetime) -> bool:
    """A window is open or closed only recently: the air temperature says little about the stored heat."""
    return zone_window_open(hass, z) or window_recovering(z.window_closed, now)


def zone_typical_gains(z: ZoneRuntime) -> dict[int, tuple[float, ...]]:
    """Mean gains per local hour of day from the zone's hour log (14 days)."""
    n = len(z.cfg.get(CONF_GAIN_ENTITIES, []))
    if not n:
        return {}
    return typical_gains(
        ((dt_util.as_local(datetime.fromisoformat(e["t"])).hour, e["rec"].get("gains", ())) for e in z.log.to_list()),
        n,
    )


def build_plan_inputs(
    hass: HomeAssistant, zones: dict[str, ZoneRuntime], fc: Forecast, idx0: int, horizon: int,
    z_sigma: float = DEFAULT_CONFIDENCE_Z,
) -> list[ZonePlanInput]:
    """Plan inputs from forecast index ``idx0`` for ``horizon`` hours (zones without temperature are left out).

    Prediction i refers to the end of hour i, i.e. ``fc.times[idx0 + 1 + i]`` (comfort is evaluated there).
    """
    horizon = max(0, min(horizon, len(fc.times) - idx0 - 1))
    now = dt_util.utcnow()
    inputs: list[ZonePlanInput] = []
    for sid, z in zones.items():
        temp = zone_temp(hass, z)
        if temp is None:
            z.charge_need, z.quiet_open = {}, {}
            continue
        # just aired: the drop is the air, not the stored heat – plan from the temperature before the airing
        temp = window_recovery_temp(temp, z.window_before, z.window_closed, now)
        neighbors = tuple(
            (v if (v := _num(hass, e)) is not None else temp) for e in z.cfg.get(CONF_NEIGHBOR_SENSORS, [])
        )
        ends = [fc.times[idx0 + 1 + h] for h in range(horizon)]  # prediction h = end of hour h
        starts = [fc.times[idx0 + h] for h in range(horizon)]  # heat input of hour h
        gains = gain_path(
            tuple(_or(_num(hass, e), 0.0) for e in z.cfg.get(CONF_GAIN_ENTITIES, [])),
            zone_typical_gains(z),
            [dt_util.as_local(t).hour for t in starts],
        )
        future = [
            HourRecord(
                temp=temp, t_out=fc.t_out[idx0 + h], irr=fc.irr_at(idx0 + h), q=0.0, neighbors=neighbors,
                gains=gains[h], t_out_sd=fc.t_out_sd(idx0 + h), irr_sd=fc.irr_sd_at(idx0 + h),
            )
            for h in range(horizon)
        ]
        # an open window: the room cools by airing, not for lack of heat – it neither calls for a block nor
        # takes heat (its thermostat holds the base); after closing, it plans from the temperature before
        window = zone_window_open(hass, z)
        zi = ZonePlanInput(
            name=sid, model=z.model, temp_now=temp, future=future,
            comfort_low=[zone_floor(z, t) for t in ends],
            comfort_high=[zone_high(z, t) for t in ends],
            # a frozen sensor neither calls for a block nor keeps one running (it would heat for a stuck value)
            q_on=z.q_on, leads_release=bool(z.cfg.get(CONF_LEADS_RELEASE, True)) and not window and z.stale_since is None,
            std_scale=z.std_scale,
        )
        if z.cfg.get(CONF_BT_CONTROL):
            # a block charges the zone only if it would fall below its lower bound soon without heating – else the
            # charge serves nobody (real case: a room at 20.6 °C, never below 20.0, charged to 21 for another room)
            low = {i for i, _ in violations(zi.predict(future), zi.comfort_low, z_sigma)}
            z.charge_need = {
                t: any(k in low for k in range(h, h + CHARGE_NEED_H)) for h, t in enumerate(starts)
            }
            if z.cfg.get(CONF_QUIET_OPEN):
                z.quiet_open = _quiet_open_plan(z, starts, low)
        caps = [zone_charge_cap(z, t) for t in starts]
        zi.charge_cap = [zone_base(z, t) if window and c is not None else c for c, t in zip(caps, starts)]
        inputs.append(zi)
    return inputs


def starts_weight(options: dict[str, Any]) -> float:
    """The starts-vs-gas option (0…100) as planner weight 0…1."""
    return float(options.get(CONF_STARTS_WEIGHT, DEFAULT_STARTS_WEIGHT)) / 100.0


class ThermocastCoordinator(DataUpdateCoordinator[ThermocastData]):
    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=UPDATE_INTERVAL)
        self.store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self.logs_store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.logs")
        self.actuator = Actuator(hass, entry)
        self.zones: dict[str, ZoneRuntime] = {}
        self.events = EventLog()
        self.zone_actuator = ZoneActuator(hass, self.events)
        self.forecast: Forecast | None = None
        self.outdoor_bias = OutdoorBias()  # forecast -> outdoor sensor, learned per hour of day
        self._outdoor_hour: datetime | None = None  # running hour of the outdoor sensor samples
        self._outdoor_acc: list[float] = []
        self.control_enabled = False  # observe mode by default
        self.vacation = Vacation()
        self._vacation_phase: str | None = None  # phase at the last update (events on change)
        self._vacation_unsub: CALLBACK_TYPE | None = None  # refresh at the next phase boundary
        self.house_device_id: str | None = None  # set in async_setup_entry
        self._failsafe_active = False
        self.view_builder = ViewBuilder(self)
        self.control_since: datetime | None = None
        self._started = dt_util.utcnow()  # startup grace: sensors may come back a little later
        self._warmstart_running = False
        self.q_on_repaired = False
        # burner starts per block hour (cycling inside a block), learned from the starts counter
        self.cycle = CycleRate()
        self.burner_runs = BurnerRuns()  # not stored: after a restart the next long run is followed afresh
        self._run_noted: tuple[datetime, datetime] | None = None  # heating run end already logged as an event
        self._cyc_heat = HourlyIntegral()  # space-heating share of the house
        self._cyc_dhw = HourlyIntegral()
        self._cyc_hour: datetime | None = None
        self._cyc_heat_before: float | None = None  # share of the hour before (a block's first hour is not learned)
        self._starts_by_hour: dict[datetime, float] = {}
        self._starts_since: datetime | None = None  # counter followed since (an hour seen only in part is skipped)
        self.warmstart_pending = False  # a zone starts from its prior: hold the release until the warm start
        self._failsafe_since: datetime | None = None
        self._failsafe_issue = False
        self._schedules_hour: datetime | None = None
        self.actuator.on_write = lambda on: self.events.add(
            dt_util.utcnow(), "release_written", detail="on" if on else "off"
        )
        self.actuator.on_event = lambda type_, detail: self.events.add(dt_util.utcnow(), type_, detail=detail)

    # ------------------------------------------------------------- lifecycle
    async def async_load(self) -> None:
        stored = await self.store.async_load() or {}
        logs = (await self.logs_store.async_load() or {}).get("zones", {})
        self.control_enabled = bool(stored.get("control_enabled", False))
        vac = stored.get("vacation") or {}
        self.vacation = Vacation.from_dict(vac)
        self._vacation_phase = vac.get("phase")
        self.actuator.load(stored.get("actuator", {}))
        self.zone_actuator.load(stored.get("bt", {}))
        self.events.load(stored.get("events", []))
        # an open fail-safe from before the restart/reload is closed by the next good update
        last = next((e for e in reversed(self.events.to_list()) if e["type"].startswith("failsafe_")), None)
        self._failsafe_active = bool(last and last["type"] == "failsafe_start")
        forgetting = float(self.config_entry.options.get(CONF_FORGETTING, DEFAULT_FORGETTING))
        models = stored.get("zones", {})
        for subentry in self.config_entry.subentries.values():
            if subentry.subentry_type != SUBENTRY_ZONE:
                continue
            zr = self._build_zone(subentry, forgetting)
            saved = models.get(subentry.subentry_id)
            if saved:
                same_layout = zr.model.load_dict(saved.get("model", {}))
                if not same_layout:
                    _LOGGER.info("Zone %s: configuration changed, model restarts from prior", subentry.title)
                    self.events.add(dt_util.utcnow(), "model_reset", zone=subentry.subentry_id)
                zr.q_on = float(saved.get("q_on", DEFAULT_Q_ON))
                pending = saved.get("pending") or {}
                # the running hour was collected with the old sensor layout -> only keep it if nothing changed
                if pending.get("hour") and same_layout:
                    # the running hour survives a restart; _update decides whether it can still be learned
                    zr.pending_hour = datetime.fromisoformat(pending["hour"])
                    zr.pending_temp = pending.get("temp")
                    zr.acc = {k: list(v) for k, v in pending.get("acc", {}).items()} or zr.acc
                    zr.q_tw.load(pending.get("q_tw"))
                    zr.pump_tw.load(pending.get("pump_tw"))
                window = saved.get("window") or {}  # a reload within the recovery hour keeps it
                zr.window_before = window.get("before")
                zr.window_closed = datetime.fromisoformat(window["closed"]) if window.get("closed") else None
            zlog = logs.get(subentry.subentry_id) or saved or {}  # logs lived in the main store in 0.3.0
            zr.log.load(zlog.get("log", []))
            zr.flog.load(zlog.get("flog", {}))
            zr.params = list(zlog.get("params", []))[-PARAM_HISTORY_DAYS:]
            self._recalibrate(zr)
            zr.vacation = self.vacation
            self.zones[subentry.subentry_id] = zr
        self.q_on_repaired = bool(stored.get("q_on_repaired"))
        self.cycle = CycleRate.from_dict(stored.get("cycle"))
        cs = stored.get("control_since")
        self.control_since = datetime.fromisoformat(cs) if cs else None
        outdoor = stored.get("outdoor") or {}
        self.outdoor_bias = OutdoorBias.from_dict(outdoor.get("bias"))
        if outdoor.get("hour"):
            self._outdoor_hour = datetime.fromisoformat(outdoor["hour"])
            self._outdoor_acc = [float(v) for v in outdoor.get("acc", []) if v is not None]
        # a new or reset zone would plan with its prior until the warm start (setup runs it in the background)
        self.warmstart_pending = any(z.model.n_updates == 0 for z in self.zones.values())
        # _ensure_forecast still checks its age and whether it covers every surface
        self.forecast = self.hass.data.get(DOMAIN, {}).get(FORECAST_CACHE, {}).pop(self.config_entry.entry_id, None)

    def _update_failsafe_issue(self, now: datetime, failsafe: str | None) -> None:
        """Repair issue only for a fail-safe that lasts (a single failed forecast fetch is not news)."""
        if not failsafe:
            if self._failsafe_issue:
                ir.async_delete_issue(self.hass, DOMAIN, ISSUE_FAILSAFE)
                self._failsafe_issue = False
            self._failsafe_since = None
            return
        since = self._failsafe_since or now
        self._failsafe_since = since
        if not self._failsafe_issue and now - since >= FAILSAFE_ISSUE_AFTER:
            ir.async_create_issue(
                self.hass, DOMAIN, ISSUE_FAILSAFE, is_fixable=False, severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_FAILSAFE, translation_placeholders={"reason": failsafe},
            )
            self._failsafe_issue = True

    def _recalibrate(self, z: ZoneRuntime) -> None:
        """σ factors from the last two weeks of forecast checks (option, on by default)."""
        if not self.config_entry.options.get(CONF_CALIBRATE_SIGMA, DEFAULT_CALIBRATE_SIGMA):
            z.std_scale = ()
            return
        since = dt_util.utcnow() - timedelta(days=CALIBRATION_DAYS)
        try:
            factors = calibration(z.flog, measured_by_hour(z.log.to_list()), since)
        except Exception:  # diagnostics must never keep the integration from starting
            _LOGGER.exception("Thermocast: σ calibration failed for zone %s, using the raw σ", z.title)
            factors = {}
        z.std_scale = std_scale_profile(factors)

    def _build_zone(self, sub: ConfigSubentry, forgetting: float) -> ZoneRuntime:
        cfg = dict(sub.data)
        spec = ZoneSpec(
            heat_type=cfg.get(CONF_HEAT_TYPE, "fbh"),
            surfaces=tuple(SurfaceSpec.from_dict(s) for s in cfg.get(CONF_SURFACES, [])),
            n_neighbors=len(cfg.get(CONF_NEIGHBOR_SENSORS, [])),
            n_gains=len(cfg.get(CONF_GAIN_ENTITIES, [])),
        )
        zr = ZoneRuntime(sub.subentry_id, sub.title, cfg, OnlineZoneModel(spec, forgetting=forgetting))
        zr.precharge_h = int(self.config_entry.options.get(CONF_PRECHARGE_H, DEFAULT_PRECHARGE_H))
        zr.reset_acc()
        return zr

    # Two stores: the small state (models, actuator, events, running hour) is saved after every update
    # (debounced); the large logs (hour log, forecast log, parameter history) only when an hour closes.
    def _state_data(self) -> dict[str, Any]:
        return {
            "control_enabled": self.control_enabled,
            "vacation": {**self.vacation.to_dict(), "phase": self._vacation_phase},
            "actuator": self.actuator.to_dict(),
            "bt": self.zone_actuator.to_dict(),
            "events": self.events.to_list(),
            "control_since": self.control_since.isoformat() if self.control_since else None,
            "q_on_repaired": self.q_on_repaired,
            "cycle": self.cycle.to_dict(),
            "outdoor": {
                "bias": self.outdoor_bias.to_dict(),
                "hour": self._outdoor_hour.isoformat() if self._outdoor_hour else None,
                "acc": self._outdoor_acc,
            },
            "zones": {
                sid: {
                    "model": z.model.to_dict(),
                    "q_on": z.q_on,
                    "pending": {
                        "hour": z.pending_hour.isoformat() if z.pending_hour else None,
                        "temp": z.pending_temp,
                        "acc": z.acc,
                        "q_tw": z.q_tw.to_dict(),
                        "pump_tw": z.pump_tw.to_dict(),
                    },
                    "window": {
                        "before": z.window_before,
                        "closed": z.window_closed.isoformat() if z.window_closed else None,
                    },
                }
                for sid, z in self.zones.items()
            },
        }

    def _logs_data(self) -> dict[str, Any]:
        return {
            "zones": {
                sid: {"log": z.log.to_list(), "flog": z.flog.to_dict(), "params": z.params}
                for sid, z in self.zones.items()
            }
        }

    async def async_save(self) -> None:
        """Save both stores now (control changes, unload)."""
        await self.store.async_save(self._state_data())
        await self.logs_store.async_save(self._logs_data())
        self.events.dirty = False

    def _schedule_save(self, logs: bool) -> None:
        self.store.async_delay_save(self._state_data, SAVE_DELAY_S)
        if logs:
            self.logs_store.async_delay_save(self._logs_data, SAVE_DELAY_S)
        self.events.dirty = False

    async def async_set_control(self, enabled: bool) -> None:
        self.control_enabled = enabled
        self.events.add(dt_util.utcnow(), "control_on" if enabled else "control_off")
        if enabled and self.control_since is None:
            self.control_since = dt_util.utcnow()  # KPI before/after split
        if enabled:
            self.zone_actuator.forget_writes()  # changes made while observing are no manual override
        if not enabled:
            await self.actuator.async_force_on()  # hand control back: heating allowed
            await self.zone_actuator.async_failsafe(self.zones, self.zone_temps())  # rooms at their lower bound
        await self.async_save()
        await self.async_request_refresh()

    async def async_set_vacation(self, **changes: Any) -> None:
        """Change the vacation (start, end, floor, lead_h): every zone follows, the plan is redone now."""
        self.vacation = replace(self.vacation, **changes)
        if (self.vacation.start or self.vacation.end) and not self.vacation.valid():
            _LOGGER.info("Thermocast: vacation inactive – the return must be after the departure")
        for z in self.zones.values():
            z.vacation = self.vacation
        self._schedule_vacation_tick()
        await self.async_save()
        self.async_update_listeners()  # the vacation entities show it now; the refresh below is debounced
        await self.async_request_refresh()

    @callback
    def _schedule_vacation_tick(self) -> None:
        """Refresh at the next phase boundary (departure, preheat, return) – not up to 15 min late."""
        self._stop_vacation_tick()
        now = dt_util.utcnow()
        v = self.vacation
        upcoming = [t for t in (v.start, v.preheat_from(), v.end) if v.valid() and t is not None and t > now]
        if upcoming:
            self._vacation_unsub = async_track_point_in_utc_time(self.hass, self._vacation_tick, min(upcoming))

    @callback
    def _vacation_tick(self, _now: datetime) -> None:
        self._vacation_unsub = None
        self._schedule_vacation_tick()
        self.config_entry.async_create_background_task(
            self.hass, self.async_request_refresh(), "thermocast_vacation_phase"
        )

    @callback
    def async_track_vacation(self) -> CALLBACK_TYPE:
        """Refresh at each vacation phase boundary; returns the unsubscribe."""
        self._schedule_vacation_tick()
        return self._stop_vacation_tick

    @callback
    def _stop_vacation_tick(self) -> None:
        if self._vacation_unsub:
            self._vacation_unsub()
            self._vacation_unsub = None

    def _track_vacation(self, now: datetime) -> None:
        """Events when the vacation phase changes."""
        phase = self.vacation.phase(now)
        if phase == self._vacation_phase:
            return
        if phase is None:
            self.events.add(now, "vacation_end")
        elif phase == AWAY:
            self.events.add(now, "vacation_start", detail=f"{self.vacation.floor:.1f} °C")
        else:
            if self._vacation_phase is None:  # the lead covers the whole trip: start and preheat at once
                self.events.add(now, "vacation_start", detail=f"{self.vacation.floor:.1f} °C")
            self.events.add(now, "vacation_preheat")
        self._vacation_phase = phase

    def zone_temps(self) -> dict[str, float | None]:
        return {sid: zone_temp(self.hass, z) for sid, z in self.zones.items()}

    @callback
    def async_track_windows(self) -> CALLBACK_TYPE:
        """Follow the window entities by state change: a short airing often falls between two updates."""
        for z in self.zones.values():
            z.window_open = zone_window_open(self.hass, z)
        ids = sorted({e for z in self.zones.values() for e in z.cfg.get(CONF_WINDOW_ENTITIES, [])})
        if not ids:
            return lambda: None
        return async_track_state_change_event(self.hass, ids, self._window_changed)

    @callback
    def _window_changed(self, event: Event[EventStateChangedData]) -> None:
        now = dt_util.utcnow()
        for z in self.zones.values():
            if event.data["entity_id"] not in z.cfg.get(CONF_WINDOW_ENTITIES, []):
                continue
            is_open = zone_window_open(self.hass, z)
            if is_open and not z.window_open:
                z.window_seen = True
                # aired again within the recovery hour: the temperature from before the first airing still counts
                if z.window_before is None or not window_recovering(z.window_closed, now):
                    z.window_before = zone_temp(self.hass, z)
                self.events.add(now, "window_open", zone=z.subentry_id)
            elif not is_open and z.window_open:
                z.window_closed = now
                detail = f"{z.window_before:.1f} °C" if z.window_before is not None else None
                self.events.add(now, "window_recovery", zone=z.subentry_id, detail=detail)
            z.window_open = is_open

    @callback
    def async_track_heat(self) -> CALLBACK_TYPE:
        """Follow the heating inputs by state change: the heating proxy is time-weighted per hour."""
        data, options = self.config_entry.data, self.config_entry.options
        ids = {
            data.get(CONF_FLOW_TEMP_SENSOR), data.get(CONF_HEATING_ACTIVE), data.get(CONF_RELEASE_ENTITY),
            options.get(CONF_DHW_ENTITY), options.get(CONF_BURNER_STARTS), options.get(CONF_BURNER_ACTIVE),
        }
        for z in self.zones.values():
            ids.add(z.cfg.get(CONF_VALVE_ENTITY))
            ids.add(_cycle_valve_entity(z))
            ids.update(z.cfg.get(CONF_TEMP_SENSORS, []))
        ids.discard(None)
        ids.discard("")
        if not ids:
            return lambda: None
        return async_track_state_change_event(self.hass, sorted(ids), self._heat_changed)

    @callback
    def _heat_changed(self, event: Event[EventStateChangedData]) -> None:
        if event.data["entity_id"] == self.config_entry.options.get(CONF_BURNER_STARTS):
            self._count_start(event)
            return
        heating, flow = heating_inputs(self.hass, self.config_entry.data, self.config_entry.options)
        now = dt_util.utcnow()
        self._feed_heat(now, heating, flow)
        self._follow_burner(now)

    def _follow_burner(self, now: datetime) -> None:
        """Burner off after the block's long run (option): decide right away whether the block ends."""
        options = self.config_entry.options
        burner = _is_on(self.hass, options.get(CONF_BURNER_ACTIVE))
        dhw = _is_on(self.hass, options.get(CONF_DHW_ENTITY))
        if self.burner_runs.feed(now, burner, dhw) and self._run_ended():
            self.config_entry.async_create_background_task(
                self.hass, self.async_request_refresh(), "thermocast_burner_run_end"
            )

    def _run_ended(self) -> bool:
        """Option on, a planned block runs and the boiler has ended its long run in it (see ``BurnerRuns``)."""
        if not self.config_entry.options.get(CONF_END_ON_BURNER_OFF, DEFAULT_END_ON_BURNER_OFF):
            return False
        a = self.actuator
        return self.control_enabled and bool(a.commanded) and not a.forced and self.burner_runs.ended(a.last_change)

    def _pump_value(self, heating: bool | None) -> float | None:
        """Pump running (space heating): which hours are block hours for q_on; None = no pump entity."""
        return None if heating is None or not self.config_entry.data.get(CONF_HEATING_ACTIVE) else float(heating)

    def _feed_heat(self, now: datetime, heating: bool | None, flow: float | None) -> None:
        pump = self._pump_value(heating)
        for z in self.zones.values():
            temp = zone_temp(self.hass, z)
            z.q_tw.set(now, None if temp is None else zone_q(self.hass, z, temp, heating, flow))
            z.pump_tw.set(now, pump)
            if (eid := _cycle_valve_entity(z)) is not None:
                z.valve_tw.set(now, _valve_share(self.hass, eid))
        self._cyc_heat.set(now, None if heating is None else float(heating))
        dhw = _is_on(self.hass, self.config_entry.options.get(CONF_DHW_ENTITY))
        self._cyc_dhw.set(now, None if dhw is None else float(dhw))

    def _count_start(self, event: Event[EventStateChangedData]) -> None:
        """Burner starts per hour from the counter's increases (a reset or a jump is no start)."""
        old, new = event.data["old_state"], event.data["new_state"]
        now = dt_util.utcnow()
        if self._starts_since is None:
            self._starts_since = now
        try:
            delta = float(new.state) - float(old.state)  # type: ignore[union-attr]
        except (AttributeError, TypeError, ValueError):
            return
        if 0 < delta <= 10:
            hour = now.replace(minute=0, second=0, microsecond=0)
            self._starts_by_hour[hour] = self._starts_by_hour.get(hour, 0.0) + delta
            self._starts_by_hour = {h: v for h, v in self._starts_by_hour.items() if h >= hour - timedelta(hours=3)}

    def _track_cycling(self, hour: datetime) -> None:
        """A closed block hour is one more sample of the burner starts per block hour."""
        options = self.config_entry.options
        if self._starts_since is None and options.get(CONF_BURNER_STARTS):
            self._starts_since = dt_util.utcnow()  # followed from now on: the running hour is only seen in part
        prev = self._cyc_hour
        if prev is not None and hour > prev:
            heat = self._cyc_heat.mean(prev, TW_MIN_COVERED) if hour - prev == timedelta(hours=1) else None
            dhw = self._cyc_dhw.mean(prev, TW_MIN_COVERED) if options.get(CONF_DHW_ENTITY) else None
            bt = [z for z in self.zones.values() if z.cfg.get(CONF_BT_CONTROL)]
            closed = closed_share([z.valve_tw.mean(prev, TW_MIN_COVERED) for z in bt])
            followed = options.get(CONF_BURNER_STARTS) and self._starts_since is not None and self._starts_since <= prev
            starts = self._starts_by_hour.get(prev, 0.0) if followed else None
            sample = cycle_sample(heat, self._cyc_heat_before, dhw, closed, starts)
            if sample is not None:
                self.cycle.update(*sample, float(options.get(CONF_ANTI_CYCLE_MIN, DEFAULT_ANTI_CYCLE_MIN)))
            self._cyc_heat_before = heat
        if prev is None or hour > prev:
            self._cyc_hour = hour

    def cost_fn(self):
        """The planner's cost function: the starts-vs-gas option and the burner starts per block hour."""
        options = self.config_entry.options
        lock = float(options.get(CONF_ANTI_CYCLE_MIN, DEFAULT_ANTI_CYCLE_MIN))
        return charge_cost(starts_weight(options), cycle=self.cycle.rates(lock))

    async def async_warmstart(self, only_fresh: bool) -> dict[str, int]:
        """Learn zone models from recorder history (see warmstart.py). Never raises."""
        from .warmstart import async_warm_cycle, async_warmstart

        if self._warmstart_running:
            return {}
        self._warmstart_running = True
        result: dict[str, int] = {}
        bias = self.outdoor_bias
        cycle = self.cycle
        try:
            result = await async_warmstart(self, only_fresh)
        except Exception:
            _LOGGER.exception("Thermocast warm start failed")
        try:
            if not only_fresh or self.cycle.n == 0:
                await async_warm_cycle(self)
        except Exception:
            _LOGGER.exception("Thermocast warm start of the burner cycling failed")
        finally:
            self._warmstart_running = False
            held, self.warmstart_pending = self.warmstart_pending, False
        learned = any(result.values()) or self.outdoor_bias is not bias or self.cycle is not cycle
        if learned:
            await self.async_save()
        if learned or held:
            # plan with the learned model (and end the hold) – directly: a debounced request would delay
            # the next requested refresh (e.g. switching control on right after the setup)
            await self.async_refresh()
        return result

    async def async_repair_q_on(self) -> None:
        """Once: rebuild q_on, dragged down by frost protection hours before 0.9.7 (see warmstart.py). Never raises."""
        from .warmstart import async_repair_q_on

        if self.q_on_repaired:
            return
        try:
            self.q_on_repaired = await async_repair_q_on(self)
        except Exception:
            _LOGGER.exception("Thermocast: repairing q_on failed")
            return
        if self.q_on_repaired:
            await self.async_save()
            await self.async_refresh()

    @property
    def view(self) -> dict[str, Any] | None:
        """Panel view (contract v1, see core/view.py) – read by the websocket API."""
        return self.view_builder.view

    async def async_shutdown_failsafe(self) -> None:
        """Unload: hand the heating back – except when Thermocast reloads itself after a config change
        (the new instance carries on from the stored state; switching the boiler on and off would cost
        EEPROM writes and a burner start)."""
        reloading = self.hass.data.get(DOMAIN, {}).pop(RELOADING, False)
        if self.control_enabled and not reloading:
            await self._release_everything()
        await self.async_save()
        if self.forecast:
            self.hass.data.setdefault(DOMAIN, {}).setdefault(FORECAST_CACHE, {})[self.config_entry.entry_id] = self.forecast
        self.view_builder.mark_unloaded()  # open panels re-subscribe
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_FAILSAFE)  # a removed integration has nothing to repair

    def _startup_hold(self, now: datetime, failsafe: str | None) -> bool:
        """Right after a start, missing sensors or forecast are expected (MQTT/Zigbee reconnecting) –
        hold the stored release instead of starting the boiler. Only with a known stored state."""
        return (
            failsafe is not None
            and failsafe.split(":", 1)[0] in STARTUP_HOLD_REASONS
            and now - self._started < STARTUP_GRACE
            and self.actuator.commanded is not None
        )

    def _warmstart_hold(self, now: datetime) -> bool:
        """A new or reset zone model is still on its prior (the warm start runs right after the setup) –
        its plan means nothing yet: hold the stored release instead of switching on it."""
        return (
            self.warmstart_pending
            and now - self._started < WARMSTART_HOLD_MAX
            and self.actuator.commanded is not None
        )

    async def _release_everything(self) -> None:
        await self.actuator.async_force_on()
        try:
            await self.zone_actuator.async_failsafe(self.zones, self.zone_temps())
        except Exception:
            _LOGGER.exception("Thermocast: thermostat fail-safe failed")

    # ---------------------------------------------------------------- update
    async def _async_update_data(self) -> ThermocastData:
        try:
            return await self._update()
        except Exception as err:
            _LOGGER.exception("Thermocast update failed – releasing heating")
            if not self._failsafe_active:
                self.events.add(dt_util.utcnow(), "failsafe_start", detail="update_error")
                self._failsafe_active = True
            self._update_failsafe_issue(dt_util.utcnow(), "update_error")
            if self.control_enabled:
                await self.actuator.async_force_on()
                try:  # thermostats back to their lower bound – no charging while blind
                    await self.zone_actuator.async_failsafe(self.zones, self.zone_temps())
                except Exception:
                    _LOGGER.exception("Thermocast: thermostat fail-safe failed")
            raise UpdateFailed(str(err)) from err

    async def _update(self) -> ThermocastData:
        hass = self.hass
        now = dt_util.utcnow()
        hour = now.replace(minute=0, second=0, microsecond=0)
        data = self.config_entry.data

        await self._ensure_forecast(now)
        await self._ensure_schedules(hour)
        self._track_vacation(now)

        t_out = _num(hass, data.get(CONF_OUTDOOR_SENSOR))
        self._track_outdoor(hour, t_out)
        if self.forecast:  # the models learned with the sensor: the forecast speaks its language
            self.forecast.correct(self.outdoor_bias.offset_fn())
        if t_out is None and self.forecast:
            idx = self.forecast.index_of(now)
            t_out = self.forecast.t_out[idx] if idx is not None else None
        heating, flow = heating_inputs(hass, data, self.config_entry.options)
        self._feed_heat(now, heating, flow)  # integrates up to now – before an hour closes
        self._track_cycling(hour)

        hour_closed = False
        for z in self.zones.values():
            temp = zone_temp(hass, z)
            if temp is None:
                continue
            if z.stale_since is not None and (rep := zone_last_report(hass, z)) is not None and rep > z.stale_since:
                z.stale_since, z.silent_drift = None, 0.0  # the sensor reports again
                self.events.add(now, "sensor_back", zone=z.subentry_id)
            # 1) close the previous hour -> one RLS step
            if z.pending_hour is not None and hour > z.pending_hour:
                try:
                    self._close_hour(z, temp, now, consecutive=(hour - z.pending_hour) == timedelta(hours=1))
                except Exception:  # lose this hour, never get stuck on it (it would fail again every 15 min)
                    _LOGGER.exception("Thermocast: closing the hour failed for zone %s, skipping it", z.title)
                hour_closed = True
            if z.pending_hour is None or hour > z.pending_hour:
                z.pending_hour, z.pending_temp = hour, temp
                z.reset_acc()
            # 2) accumulate inputs of the running hour
            z.acc["t_out"].append(t_out)
            z.acc["q"].append(zone_q(hass, z, temp, heating, flow))
            z.acc.setdefault("pump", []).append(self._pump_value(heating))
            z.acc["neighbors"].append([_num(hass, e) for e in z.cfg.get(CONF_NEIGHBOR_SENSORS, [])])
            z.acc["gains"].append([_or(_num(hass, e), 0.0) for e in z.cfg.get(CONF_GAIN_ENTITIES, [])])
            # aired since the last sample, open now or still recovering: the hour is not learned
            z.acc["window"].append(z.window_seen or zone_airing(hass, z, now))
            z.window_seen = False

        # the block's long burner run is over: plan as if the block had ended (a restart costs a start)
        run_done = self._run_ended()
        result = await self._forecast_and_plan(now, running_block=not run_done)
        failsafe = result.pop("failsafe")
        holding = self._startup_hold(now, failsafe)
        learning = not failsafe and not holding and self._warmstart_hold(now)
        if holding or learning:
            # sensors/forecast not back yet after a start, or a zone model not learned yet: keep the stored
            # state (the former is checked again in a minute, the warm start refreshes when it is done)
            failsafe = None
            result["want_heat"] = bool(self.actuator.commanded)
        if failsafe and not self._failsafe_active:
            self.events.add(now, "failsafe_start", detail=failsafe)
            self._failsafe_since = now
        elif not failsafe and self._failsafe_active:
            self.events.add(now, "failsafe_end")
        self._failsafe_active = bool(failsafe)
        self._update_failsafe_issue(now, failsafe)
        want_heat = True if failsafe else result["want_heat"]
        if want_heat and not failsafe and not holding and not learning and self._trim_tail(now, result["block_end"]):
            want_heat = False
            self.events.add(now, "block_trimmed", dedupe=timedelta(hours=1))
        # the planner pauses only briefly: its next block would fall into the minimum pause -> bridge it
        next_on = None if result["want_heat"] else next_on_hours(result["block_start"], now)
        run_done = run_done and not failsafe and not holding and not learning
        was_on = bool(self.actuator.commanded)
        release, override = await self.actuator.async_apply(
            want_heat, self.control_enabled, now, forced=bool(failsafe), next_on_h=next_on, run_done=run_done
        )
        last = self.burner_runs.last
        if run_done and was_on and last and last != self._run_noted:
            # once per heating run end: the block ended with it, or the planner keeps heating (visible either way)
            self._run_noted = last
            kind = "block_run_continue" if release else "block_run_end"
            self.events.add(now, kind, detail=f"{round((last[1] - last[0]).total_seconds() / 60)} min")
        if failsafe:
            override = "failsafe"
        elif holding:
            override = "startup"
        elif learning:
            override = "warmstart"
        # holding phase (option): the block had its long run – thermostat rooms take heat, the boiler runs longer
        soak = (
            bool(self.config_entry.options.get(CONF_SOAK_RADIATORS, DEFAULT_SOAK_RADIATORS))
            and release and not failsafe and not self.actuator.forced
            and self.burner_runs.charged(self.actuator.last_change)
        )
        bt = await self.zone_actuator.async_apply(
            self.zones, self.zone_temps(), block_on=release, failsafe=bool(failsafe), enabled=self.control_enabled,
            now=now, block_end=result["block_end"], soak=soak,
        )
        # a thermostat still missing right after a start (Better Thermostat loads late): look again in a minute
        waiting = any(b.get("reason") == "unavailable" for b in bt.values()) and now - self._started < STARTUP_GRACE
        self.update_interval = STARTUP_RECHECK if holding or waiting else UPDATE_INTERVAL
        age = (now - self.forecast.fetched_at).total_seconds() / 60 if self.forecast and self.forecast.fetched_at else None
        self._schedule_save(logs=hour_closed)  # debounced; also keeps the running hour across restarts
        data_out = ThermocastData(
            zones=result["zones"],
            want_heat=want_heat,
            release_on=release,
            control_enabled=self.control_enabled,
            block_start=result["block_start"],
            block_end=result["block_end"],
            failsafe_reason=failsafe,
            forecast_age_min=age,
            override=override,
            planner_heat=result["want_heat"],
            bt=bt,
        )
        self.view_builder.async_schedule_refresh(now, data_out)  # never raises; a rebuild runs in the background
        return data_out

    def _trim_tail(self, now: datetime, block_end: datetime | None) -> bool:
        """End the block before a burner restart that would only run a few minutes (option: anti-cycling lock
        + burner starts counter; the counter's last change is the last start)."""
        options = self.config_entry.options
        lock = timedelta(minutes=float(options.get(CONF_ANTI_CYCLE_MIN, DEFAULT_ANTI_CYCLE_MIN)))
        state = self.hass.states.get(options.get(CONF_BURNER_STARTS) or "")
        if lock <= timedelta(0) or state is None:
            return False
        last_start = state.last_changed
        if last_start <= self._started + timedelta(minutes=1):  # restored at startup, not a real start
            return False
        return trim_tail_restart(now, block_end, last_start, lock, UPDATE_INTERVAL)

    def _track_outdoor(self, hour: datetime, value: float | None) -> None:
        """Collect the outdoor sensor per hour; a closed hour is one more sample of its offset to the forecast."""
        if self._outdoor_hour is not None and hour > self._outdoor_hour:
            fc = self.forecast
            idx = fc.index_of(self._outdoor_hour) if fc else None
            if fc and idx is not None and self._outdoor_acc:
                raw = fc.t_out_raw or fc.t_out
                self.outdoor_bias.update(self._outdoor_hour, fmean(self._outdoor_acc), raw[idx])
            self._outdoor_acc = []
        if self._outdoor_hour is None or hour > self._outdoor_hour:
            self._outdoor_hour = hour
        if value is not None:
            self._outdoor_acc.append(value)

    def _close_hour(self, z: ZoneRuntime, temp_now: float, now: datetime, consecutive: bool) -> None:
        acc = z.acc
        n_nb = len(z.cfg.get(CONF_NEIGHBOR_SENSORS, []))
        n_g = len(z.cfg.get(CONF_GAIN_ENTITIES, []))
        neighbors = tuple(_or(_mean(_column(acc["neighbors"], i)), z.pending_temp) for i in range(n_nb))
        gains = tuple(_or(_mean(_column(acc["gains"], i)), 0.0) for i in range(n_g))
        irr: dict[str, float] = {}
        if self.forecast and z.pending_hour is not None:
            idx = self.forecast.index_of(z.pending_hour)
            if idx is not None:
                irr = self.forecast.irr_at(idx)
        t_out = _mean(acc["t_out"])
        hour = z.pending_hour
        q = _or(z.q_tw.mean(hour, TW_MIN_COVERED) if hour else None, _or(_mean(acc["q"]), 0.0))
        # the end temperature is disturbed too while a window is open or the air still recovers
        aired = any(acc["window"]) or z.window_seen or zone_airing(self.hass, z, now)
        valid = consecutive and t_out is not None and not aired and bool(irr or not z.model.spec.surfaces)
        rec = HourRecord(
            temp=z.pending_temp if z.pending_temp is not None else temp_now,
            t_out=t_out if t_out is not None else float("nan"),
            irr=irr,
            q=q,
            neighbors=neighbors,
            gains=gains,
            valid=valid,
        )
        if hour is not None:
            self._track_stale(z, rec, hour, now)
        if z.stale_since is not None:
            rec.valid = False  # a stuck value: "heated for an hour, nothing happened" must not be learned
        err = z.model.update(rec, temp_now)
        pumps = acc.get("pump", [])
        pump_share = _mean(pumps) if pumps and all(p is not None for p in pumps) else None
        if pump_share is not None and hour:
            pump_share = _or(z.pump_tw.mean(hour, TW_MIN_COVERED), pump_share)
        z.q_on = update_q_on(z.q_on, q, pump_share)  # the typical heating proxy of a block hour
        if z.pending_hour is not None:
            z.log.append(
                {"t": z.pending_hour.isoformat(), "rec": rec.to_dict(), "temp_next": temp_now, "err": err}
            )
        today = dt_util.as_local(dt_util.utcnow()).date().isoformat()
        if not z.params or z.params[-1]["date"] != today:
            z.params = [*z.params, {"date": today, **param_snapshot(z.model)}][-PARAM_HISTORY_DAYS:]
        self._recalibrate(z)

    def _track_stale(self, z: ZoneRuntime, rec: HourRecord, hour: datetime, now: datetime) -> None:
        """Sum the change the model expects while the zone's sensor stays silent; past ``STALE_DRIFT_K`` the
        sensor counts as frozen until it reports again."""
        z.silent_drift = silent_drift(z.silent_drift, expected_change(z.model, rec), hour, zone_last_report(self.hass, z))
        if z.stale_since is None and abs(z.silent_drift) >= STALE_DRIFT_K:
            z.stale_since = now
            self.events.add(now, "sensor_stale", zone=z.subentry_id, detail=f"{z.silent_drift:+.1f} K")
            _LOGGER.warning(
                "Thermocast: temperature of zone %s unchanged although the model expects %+.1f K – treated as frozen",
                z.title, z.silent_drift,
            )

    async def _ensure_schedules(self, hour: datetime) -> None:
        """Read the weekly plans of the comfort and quiet schedules once per hour (they rarely change)."""
        ids = sorted({
            z.cfg[key] for z in self.zones.values() for key in (CONF_COMFORT_SCHEDULE, CONF_QUIET_SCHEDULE)
            if z.cfg.get(key)
        })
        if not ids or self._schedules_hour == hour:
            return
        self._schedules_hour = hour
        plans: dict[str, Any] = {}
        try:
            plans = await self.hass.services.async_call(
                "schedule", "get_schedule", {"entity_id": ids}, blocking=True, return_response=True
            ) or {}
        except Exception as err:  # noqa: BLE001 - fall back to the fixed window
            _LOGGER.warning("Thermocast: comfort schedules unavailable (%s) – using the fixed comfort window", err)
        for z in self.zones.values():
            eid = z.cfg.get(CONF_COMFORT_SCHEDULE)
            z.schedule_plan = plans.get(eid) if eid else None
            quiet = z.cfg.get(CONF_QUIET_SCHEDULE)
            z.quiet_plan = plans.get(quiet) if quiet else None

    async def _ensure_forecast(self, now: datetime) -> None:
        orientations: dict[str, tuple[str, float, float]] = {}
        for z in self.zones.values():
            for s in z.model.spec.surfaces:
                orientations[s.key] = (s.key, s.tilt, s.azimuth)
        fc = self.forecast
        # a new surface (zone added/changed) needs its own irradiance series – the model would read 0 W/m²
        if fc and fc.fetched_at and now - fc.fetched_at < FORECAST_MAX_AGE and orientations.keys() <= fc.irr.keys():
            return
        try:
            self.forecast = await fetch_forecast(
                async_get_clientsession(self.hass),
                self.hass.config.latitude,
                self.hass.config.longitude,
                orientations.values(),
            )
        except Exception as err:  # noqa: BLE001 - keep old forecast, fail-safe handles staleness
            _LOGGER.warning("Open-Meteo forecast failed: %s", err)
            self.events.add(dt_util.utcnow(), "forecast_failed", detail=str(err)[:120], dedupe=timedelta(hours=1))

    def _away_without_need(self, now: datetime) -> bool:
        """Away on vacation, every zone measured and ≥ ``VACATION_NO_FORECAST_MARGIN`` above its floor: a lost
        forecast does not force heating (rooms cool ~1 K/day); a missing sensor or a cold room still does."""
        if not self.zones:
            return False
        for z in self.zones.values():
            temp = zone_temp(self.hass, z)
            if temp is None or not _away(z, now) or temp < zone_base(z, now) + VACATION_NO_FORECAST_MARGIN:
                return False
        return True

    async def _forecast_and_plan(self, now: datetime, running_block: bool = True) -> dict[str, Any]:
        hass = self.hass
        zones_out: dict[str, ZoneResult] = {}
        fc = self.forecast
        if fc is None or fc.fetched_at is None or now - fc.fetched_at > FORECAST_STALE_FAILSAFE:
            for sid, z in self.zones.items():
                zones_out[sid] = ZoneResult(temp=z.pending_temp, mae=z.model.mae, n_updates=z.model.n_updates)
            if self._away_without_need(now):  # nothing to plan: every room is far above the vacation floor
                return {"zones": zones_out, "want_heat": False, "failsafe": None, "block_start": None, "block_end": None}
            return {"zones": zones_out, "want_heat": True, "failsafe": "no_forecast", "block_start": None, "block_end": None}

        idx0 = fc.index_of(now)
        if idx0 is None:
            return {"zones": zones_out, "want_heat": True, "failsafe": "forecast_gap", "block_start": None, "block_end": None}
        horizon = min(HORIZON_HOURS, len(fc.times) - idx0 - 1)
        times = [fc.times[idx0 + 1 + h] for h in range(horizon)]
        zval = float(self.config_entry.options.get(CONF_CONFIDENCE_Z, DEFAULT_CONFIDENCE_Z))
        inputs = build_plan_inputs(hass, self.zones, fc, idx0, horizon, zval)
        failsafe = None
        planned_ids = {zi.name for zi in inputs}
        for sid, z in self.zones.items():
            if sid not in planned_ids and z.cfg.get(CONF_LEADS_RELEASE, True):
                failsafe = f"no_temperature:{z.title}"
        leading = [z for z in self.zones.values() if z.cfg.get(CONF_LEADS_RELEASE, True)]
        if failsafe is None and leading and all(z.stale_since is not None for z in leading):
            failsafe = "stale_temperature"  # no leading zone measures any more: heating allowed, as without sensors
        for zi in inputs:
            z = self.zones[zi.name]
            zones_out[zi.name] = ZoneResult(
                temp=zi.temp_now, times=times, comfort_low=zi.comfort_low, mae=z.model.mae,
                n_updates=z.model.n_updates, solar=z.model.solar_response(), params=z.model.params(),
            )

        if not inputs:
            return {
                "zones": zones_out, "want_heat": True, "failsafe": failsafe or "no_zones",
                "block_start": None, "block_end": None,
            }

        lengths = block_lengths_for(float(self.config_entry.options.get(CONF_MIN_BLOCK_H, DEFAULT_MIN_BLOCK_H)))
        # numpy work off the event loop
        running = self.actuator.commanded if self.control_enabled else self.view_builder.shadow_on
        running = running and running_block
        result: PlanResult = await self.hass.async_add_executor_job(
            partial(
                plan, inputs, block_lengths=lengths, z=zval, cost_fn=self.cost_fn(),
                running=bool(running),
            )
        )
        for zi in inputs:
            pred = result.free_run[zi.name]
            zr = zones_out[zi.name]
            zr.mean = [round(v, 2) for v in pred.mean]
            zr.lower = [round(v, 2) for v in pred.lower(zval)]
            relevant = [lb for lb, c in zip(zr.lower, zr.comfort_low) if c is not None]
            zr.min_lower = min(relevant) if relevant else (min(zr.lower) if zr.lower else None)
            zr.demand = result.violation_free.get(zi.name, 0.0) > 0

        block_start = block_end = None
        if result.best.start is not None:
            block_start = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=result.best.start)
            block_end = block_start + timedelta(hours=result.best.length)
        return {
            "zones": zones_out,
            "want_heat": result.heat_now,
            "failsafe": failsafe,
            "block_start": block_start,
            "block_end": block_end,
        }
