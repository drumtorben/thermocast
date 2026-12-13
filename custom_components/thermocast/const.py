"""Constants for Thermocast."""
from __future__ import annotations

from datetime import timedelta

DOMAIN = "thermocast"
PLATFORMS = ["sensor", "binary_sensor", "switch", "button", "datetime", "number"]

SUBENTRY_ZONE = "zone"

# vacation inputs (defaults in core/vacation.py)
VACATION_FLOOR_MIN = 10.0
VACATION_FLOOR_MAX = 20.0
VACATION_LEAD_MAX_H = 48

UPDATE_INTERVAL = timedelta(minutes=15)
FORECAST_MAX_AGE = timedelta(minutes=60)
FORECAST_STALE_FAILSAFE = timedelta(hours=2)
VACATION_NO_FORECAST_MARGIN = 2.0  # K above the vacation floor: without forecast, away rooms may cool freely
HORIZON_HOURS = 24
STORAGE_VERSION = 1

# --- house (main entry) ---
CONF_OUTDOOR_SENSOR = "outdoor_sensor"
CONF_FLOW_TEMP_SENSOR = "flow_temp_sensor"
CONF_HEATING_ACTIVE = "heating_active_entity"
CONF_RELEASE_ENTITY = "release_entity"
CONF_RELEASE_ON = "release_on_value"
CONF_RELEASE_OFF = "release_off_value"

# --- options ---
CONF_MIN_BLOCK_H = "min_block_hours"
CONF_MIN_PAUSE_H = "min_pause_hours"
CONF_MAX_SWITCHES = "max_switches_per_day"
CONF_FORGETTING = "forgetting_factor"
CONF_CONFIDENCE_Z = "confidence_z"
CONF_CALIBRATE_SIGMA = "calibrate_sigma"  # widen σ from the observed forecast errors
CONF_STARTS_WEIGHT = "starts_weight"  # 0 = little gas … 100 = few burner starts
DEFAULT_STARTS_WEIGHT = 80
CONF_ANTI_CYCLE_MIN = "anti_cycle_minutes"  # boiler anti-cycling lock; 0 = don't trim block ends to it
DEFAULT_ANTI_CYCLE_MIN = 0
CONF_END_ON_BURNER_OFF = "end_block_on_burner_off"  # a block ends when the boiler ends its long run (hysteresis)
DEFAULT_END_ON_BURNER_OFF = False
CONF_SOAK_RADIATORS = "soak_radiators"  # holding phase of a block: thermostat rooms take heat up to their upper bound
DEFAULT_SOAK_RADIATORS = False
CONF_PRECHARGE_H = "precharge_hours"  # outside comfort time a block charges a BT zone only if comfort starts
DEFAULT_PRECHARGE_H = 12  # within this many hours (0 = only in comfort time)
CHARGE_MIN_COMFORT_H = 3  # … and only if there is comfort this many hours ahead or later (not near its end)
CHARGE_NEED_H = 24  # … and only if the zone would fall below its lower bound within this many hours without heating

DEFAULT_MIN_BLOCK_H = 3
DEFAULT_MIN_PAUSE_H = 2
DEFAULT_MAX_SWITCHES = 12
DEFAULT_FORGETTING = 0.996
DEFAULT_CONFIDENCE_Z = 1.0
DEFAULT_CALIBRATE_SIGMA = True
CALIBRATION_DAYS = 14

# --- zone (subentry) ---
CONF_HEAT_TYPE = "heat_type"  # fbh | radiator
CONF_TEMP_SENSORS = "temp_sensors"
CONF_VALVE_ENTITY = "valve_entity"
CONF_COMFORT_TEMP = "comfort_temp"
CONF_COMFORT_BAND = "comfort_band"
CONF_ACTIVE_FROM = "active_from"
CONF_ACTIVE_TO = "active_to"
CONF_COMFORT_SCHEDULE = "comfort_schedule"  # optional schedule.* entity, replaces from/to
CONF_LEADS_RELEASE = "leads_release"
CONF_SURFACES = "surfaces"
CONF_NEIGHBOR_SENSORS = "neighbor_sensors"
CONF_GAIN_ENTITIES = "gain_entities"
CONF_WINDOW_ENTITIES = "window_entities"

# charge and coast (see docs/superpowers/specs/2026-10-06-charge-and-coast-design.md)
CONF_COMFORT_HIGH = "comfort_high"  # upper bound: a block may charge the zone up to here
CONF_BASE_TEMP = "base_temp"  # lower bound outside comfort time (night/away)
CONF_BT_CONTROL = "bt_control"  # Thermocast sets the Better Thermostat target of this zone
CONF_BT_ENTITY = "bt_entity"  # the Better Thermostat climate entity
CONF_QUIET_FROM = "quiet_from"  # no thermostat writes (valve noise) from …
CONF_QUIET_TO = "quiet_to"  # … until
CONF_QUIET_SCHEDULE = "quiet_schedule"  # optional schedule.* entity: more quiet windows (nap + night, weekdays)
CONF_QUIET_OPEN = "quiet_open"  # quiet time with need: the valve stays fully open instead of shut (no motor moves)
CONF_QUIET_VALVE_ENTITY = "quiet_valve_entity"  # the TRV's opening limit (number, e.g. valve_opening_degree) …
CONF_QUIET_VALVE_OPENING = "quiet_valve_opening"  # … set to this % for the quiet time, back to 100 % after it
VALVE_FULL = 100.0
DEFAULT_HIGH_OFFSET = 1.0  # K above comfort
DEFAULT_BASE_OFFSET = 2.0  # K below comfort
QUIET_LEAD = timedelta(minutes=15)  # set the floor this long before the quiet time starts

HEAT_TYPES = ["fbh", "radiator"]
DEFAULT_Q_ON = 10.0  # K, initial guess of the heating proxy while heating

# --- optional panel sources (options) ---
CONF_DHW_ENTITY = "dhw_active_entity"  # DHW charging active (hatching in the timeline)
CONF_BURNER_STARTS = "burner_starts_entity"  # total_increasing counter (KPIs)
CONF_BURNER_ACTIVE = "burner_active_entity"  # burner/flame on (panel: burner minutes per hour)
CONF_HEAT_ENERGY = "heat_energy_entity"  # kWh, total_increasing (KPIs)
HDD_BASE = 16.0  # °C heating limit for heating degree days
