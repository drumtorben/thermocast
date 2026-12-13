<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="custom_components/thermocast/brand/dark_logo@2x.png">
    <img alt="Thermocast" src="custom_components/thermocast/brand/logo@2x.png" width="420">
  </picture>
</p>

# Thermocast

[Deutsch](README.de.md) · **English**

Predictive heating release for Home Assistant – with **room models that learn online**,
**solar gain per window and roof surface** (Open-Meteo) and a **block planner** that lets an
oversized boiler run long and rarely instead of short and often.
Built for underfloor heating (slow screed) plus radiators; a heat pump is the next target.

> Status: v0.9 – 289 tests (synthetic test house + Home Assistant); running on a real system since October 2026
> (gas condensing boiler, Buderus RC310 via EMS-ESP, underfloor heating + radiators with Better Thermostat).
> Still young – feedback and issues welcome.
> **Starts in observe mode** and switches nothing until you turn on `Control active`.

![Now & plan: story, day cards, 72-hour timeline, block candidates](docs/images/now.png)

## Why

Many modern houses have a boiler whose *minimum* output is far above what the house needs in spring and
autumn (e.g. 7 kW vs. 1–2 kW). The boiler cycles – dozens of short burner starts a day, which costs gas
and wears the burner. Weather-compensated control alone can't fix that.

Thermocast predicts per room how warm it will be **without** heating – outdoor temperature, sun on each
window and roof surface, neighbouring rooms, internal gains, the inertia of the screed – and only releases
the boiler when a leading room would otherwise drop below its comfort band. It does so in **few long blocks**
that charge the thermal mass, then lets the house coast.

## How it works

```
every 15 min:  read sensors ──► hour finished? ──► RLS update per zone (online, no retraining)
               Open-Meteo (hourly, per surface orientation) ──► 24-h simulation without heating
               planner: no block | start 0..23 h × length 2..12 h ──► cost (comfort, too warm, starts per day,
                        energy, few consumers)
               actuator: min block, min pause, daily budget, anti-cycling lock, fail-safe ──► release entity
               optional per zone: Better Thermostat target (charge in a block, lower bound, quiet time, windows)
```

**Model per zone** (hourly, linear in its parameters):

```
ΔT = b0 + a·(T_out − T) + Σ b_s,l · I_s[t−l] + Σ c_k · Q[t−k] + Σ d_n · (T_n − T) + Σ e_g · G_g
```

| Term | Meaning | Lags |
|---|---|---|
| `I_s` window | irradiance on the window surface | 0–1 h |
| `I_s` roof | irradiance on the roof surface (delayed by the insulation) | 1–6 h |
| `Q` underfloor | heating proxy (flow − room while the heating pump runs), time-weighted over state changes | 0–6 h (screed) |
| `Q` radiator | proxy × valve share (thermostat `hvac_action`) | 0–1 h |
| `T_n` | neighbouring rooms | – |
| `G_g` | internal gains (power sensors, presence), learned relative to their largest value so far | – |

**Online learning:** recursive least squares with a forgetting factor (default 0.996/h ≈ 10 days of memory),
sign projection (sun/heating/losses ≥ 0), Huber clipping against outliers, a covariance cap against
"wind-up" in summer. Hours with an open window or missing data are not learned. The planner uses
`mean − z·σ`, so an uncertain model heats earlier. In the forecast an internal gain fades from its current value
into its typical value for that hour of day (time constant 3 h, profile from the 14-day hour log) – a dehumidifier
that runs now is not assumed to run for three days.

**Heating proxy:** `Q` is averaged over every state change of flow, pump, hot water and room sensor within the hour,
not from four samples – with a cycling burner those were off by up to 75 %. Hot-water charges don't count as space
heating (option). Neither does the controller's **frost protection**: below its frost limit the RC310 runs the pump
with the burner off; while the release is surely off and the flow stays below 28 °C, such hours are not heating.

**Weather:** every Open-Meteo request asks two weather models – `best_match` (ICON of the DWD in Germany) and
ECMWF IFS. The outdoor temperature is their mean, **moved onto your outdoor sensor**: a sensor on a wall reads
warmer than the models' 2 m air temperature (often 1–2 K, more at noon), and the zone models learned with the
sensor. The offset is learned per hour of day (about the last week; on setup from the recorder history). Where the
two models disagree, the forecast σ grows – for the outdoor temperature and for the sun on each surface (through
the learned coefficients, adding up over the hours). The tab *Model* shows the offset and the disagreement.

**Why not reinforcement learning?** A house yields a few hundred decisions per season; RL would need orders of
magnitude more and would have to "explore" (= be cold). Model-based control with online identification is
the data-efficient, safe option.

## Installation

**HACS (recommended):** HACS → ⋮ → *Custom repositories* → `https://github.com/drumtorben/thermocast`,
type *Integration* → download "Thermocast" → restart Home Assistant.
**Manual:** copy `custom_components/thermocast` to `config/custom_components/`, restart.
Requires Home Assistant ≥ 2026.9. Step by step (German): [`docs/INSTALLATION-CHECKLISTE.md`](docs/INSTALLATION-CHECKLISTE.md).

1. *Settings → Devices & services → Add integration → Thermocast*
2. House: outdoor temperature, flow temperature, "heating pump running" (recommended!), release entity.
3. Add zones via **"Add zone"** on the integration entry.

### Release entity – recommendation for Buderus RC310 via EMS-ESP

| Variant | Entity | "allowed" | "blocked" | If Home Assistant is down |
|---|---|---|---|---|
| **A (recommended)** | summer/winter mode (`select`), threshold fixed at 10 °C | `Winter` | `Auto` | keeps heating, or at the latest below 10 °C (damped) |
| B | summer/winter threshold (`number`) | `16` | `10` | like A, but a block only heats below 16 °C outside; the pump cycles in winter mode |
| C | summer/winter mode (`select`) | `Winter` | `Summer` | stays blocked until HA is back – only with a safeguard outside HA |

Variant A degrades gracefully and makes sure a planned block really heats on mild days. Writes are limited
(≤ 12 switches/day, ≤ 40 writes/day with confirmation and backoff), identical values are never rewritten (EEPROM).

### Charge and coast: few long burner runs

During a block, zones may warm up to their **upper bound** (default comfort + 1 K); afterwards they live off the
stored heat down to the lower bound (comfort − band during comfort time, otherwise the **base temperature**,
default comfort − 2 K). The **"Few burner starts ↔ little gas"** slider (options, default 80) weighs starts against
block hours – both per day, counted from now until heat is needed again: a longer charge that buys a long pause
pays off, and a block runs as late as it can (heat stored early is partly lost before it is needed). How much heat
a block hour brings is learned from real block hours only (pump running almost the whole hour). Hours in which the thermostat
rooms are closed (at their limit or in quiet time) count as extra starts, so blocks land where many rooms take
heat at once. Optionally Thermocast sets each zone's **Better Thermostat** target (upper bound in a block, lower
bound otherwise), with **quiet times** (fixed and/or a `schedule` helper) without valve noise, and it respects
manual changes.

- **Charge only when needed:** a thermostat zone charges up to its upper bound in a block only if it would
  otherwise drop below its lower bound within the next 24 h, and only during comfort time or within the
  **precharge** lead before it (option, default 12 h) – not in the last 3 h of comfort time. Otherwise it holds its
  lower bound. The valve closes within the hour once the target is reached (the plan counts that hour partly).
- **Quiet time:** 15 min before it starts, Thermocast switches Better Thermostat **off** (a target alone didn't stop
  the valve motor). Only a room more than 1 K below its base temperature is heated during quiet time.
  Zone option **valve open in quiet time when needed**: decided once before each quiet time – if the room would drop
  below its lower bound in it, the thermostat goes to its maximum instead and the valve stays fully open until the end
  (heat whenever a block runs, no motor moves; the planner sees the room as uncapped). Nothing is written in between.
  Optionally with a **valve opening in quiet time**: pick the TRV's own opening limit (e.g.
  `number.…_valve_opening_degree`) and a value – 15 min before the quiet time it goes to that value, it is left alone
  during the quiet time and goes back to 100 % afterwards (a smaller, constant opening all night).
- **Who pays for the night:** a room in quiet time can't be heated, so a drop below its lower bound at night is
  charged to the last block before the quiet time – that block charges the room up. Drops that no block could
  prevent (the room is closed until then) don't pull a block forward.

- **Open window** (window entities of the zone): the zone does not call for a block, takes no heat in the plan,
  and its thermostat holds the base temperature. Airing cools the air, not the walls: for an hour after closing
  the plan starts from the temperature before the window opened, so a short airing does not trigger a block.
  Window changes are followed live (an airing between two updates counts too); neither the airing nor the hour
  after it is learned.
- **New or reset zone model** (zone added, surfaces/sensors changed): the release stays as it was until the
  model has learned from the recorder history (a few seconds after the reload).
- **Anti-cycling lock** (option, needs a burner starts sensor): if the boiler's restart after its lock would only
  run a few minutes before the block ends, the block ends just before it – one start saved.
- **Cycling inside a block** (needs the burner starts sensor): an oversized boiler restarts within a block when few
  rooms take heat. Thermocast learns the starts per block hour from the counter – per share of thermostat rooms with
  their valve shut – and prices them in the plan (before anything is learned: one start per anti-cycling lock with
  all thermostat rooms shut). The panel's rules card shows the learned rate.
- **End the block when the burner stops** (option, needs the burner sensor): the first run of a block starts with a
  cool circuit and runs long; once it ends at the boiler's switch-off hysteresis, every restart into the still warm
  circuit runs only minutes. When a heating run of ≥ 30 min (no hot water in it) ends, Thermocast plans afresh as if
  the block were over – a restart then costs a start – and may end the block before the minimum block. After that
  long run every further heating run end counts too, however short (a short warm-up run before it does not); the
  panel logs each one, also when the planner keeps heating. If the house
  needs heat again within the minimum pause, the block is bridged and the boiler keeps cycling (cold days).
- **Radiator rooms take heat after the long run** (option, needs the burner sensor and thermostat control): after a
  block's long run the house is full and the boiler only holds it in short runs. The thermostat rooms then take heat
  up to their upper bound (in comfort time or within the pre-charge hours before it, never in quiet time or with an
  open window), so their valves stay open and the boiler runs longer and starts less often.
- **Minimum block** only limits how early a running block may end; blocks are planned from 2 h.
- **Check the heating curve:** a block only heats if the controller asks for enough flow temperature. With a
  weather-compensated curve the target flow on mild days is often barely above room temperature – then the burner
  doesn't fire at all. Fix: raise the curve's base point (e.g. ~30–35 °C at +20 °C outside). Between blocks the
  heating circuit is blocked anyway, so the higher base point practically only acts during a block.

### Vacation

Set **Vacation departure** and **Vacation return** (house device, `datetime`); it starts and ends by itself.

- **Away:** no comfort time, every zone only holds **Vacation lower bound** (default 15 °C – it lowers a zone's
  base temperature, never raises it); blocks don't charge above it + 1 K. Thermostats (Better Thermostat) follow.
- **Preheat lead** (default 12 h): from return − lead the normal base temperature applies again, from the return
  the comfort plan. The planner heats ahead so that the base holds from the start of the lead.
- Choose the lead by the weather: floor heating gains only a few tenths of a kelvin per hour. On the synthetic house
  12 h are enough at +5 °C but leave the return ~1 K short at −5 °C – take a longer lead or a higher lower bound
  when it is cold. The panel shows the forecast for the return.
- Fail-safes, minimum block/pause and EEPROM protection stay as they are; the models keep learning. One exception:
  if the weather forecast is lost while away and every zone is measured and ≥ 2 K above its floor, the release
  just holds instead of heating.
- Hot water is not part of it – use the controller's own holiday program (RC310: holiday mode).
- To cancel, set the return to now (or into the past); a past period is simply inactive.

### Example zones (surfaces as YAML in the "sunlit surfaces" field)

Bedroom – east window, south roof slope:
```yaml
- {kind: window, azimuth: 90, tilt: 90, name: East window}
- {kind: roof, azimuth: 180, tilt: 40, name: South roof}
```
Azimuth: 0 = N, 90 = E, 180 = S, 270 = W. Tilt: 90 = vertical. No size needed – the model learns the
effective area × g-value × shading.

Ground floor with underfloor heating and no actuators: **one zone** (`fbh`) with the living room + kitchen sensors,
`Leads the release` = on.

## Panel "Thermocast"

A sidebar panel answers: **why is Thermocast heating (or not) right now – and what will it do until tomorrow night?**

- **Story:** planner wish vs. release, next block, the reason in one sentence, robustness ("tight", "only because
  of the safety margin σ"), plan change since the last hour, and a note when an actuator rule overrides the planner.
- **Yesterday · today · tomorrow:** heating hours, blocks, burner starts per block, minimum of the leading zones.
- **Timeline** (yesterday 00:00 → tomorrow 24:00): weather (sun per surface), past and planned blocks, events,
  per zone measured / plan ± σ / without heating / comfort window / thermostat target / quiet time.
  **"Why?"** splits every hour exactly into sun per surface, heating, losses, neighbours, gains (the model is linear).
  The tooltip shows the heating time and burner starts per past hour; with the option *Burner on* (e.g. EMS-ESP gas)
  heating (bars, tooltip, day cards) is the burner time instead of the pump time – the pump keeps running through the boiler's
  anti-cycling pause.
- **Candidates** for the next block with their cost breakdown – hover draws the trajectory into the timeline.

![Why? – every hour split into its causes](docs/images/why.png)

Tab **"Model"** (per zone): hindcast of the last 7 days with the measured inputs (pure model error), forecast
quality per horizon with σ calibration, learned parameters read physically (time constant, sun per surface,
heating, neighbours) with a 30-day history, screed lag profile, and a **JSON export** of all model states and logs.

![Model tab](docs/images/model.png)

Tab **"KPIs"** (14/30/90 days, from the recorder's long-term statistics): burner starts/day, kWh per heating
degree day (a line kWh/day over degree days, base 16 °C), comfort – **before** and **since** control was enabled.

<p>
  <img src="docs/images/kpis.png" width="58%" alt="KPI tab">
  <img src="docs/images/phone.png" width="20%" alt="Phone width">
</p>

The plan until tomorrow comes from a **rollout of the real controller**: re-plan every hour, apply the actuator
rules, carry the state forward. The panel is view-only and runs apart from the control path – an error there never
changes the release. Panel texts: English and German.

## Safety

* Observe mode is the default.
* Turning heating on is always allowed; turning it off only after the minimum block and within the daily budget.
  If the planner wants the next block before the minimum pause would end, the heating stays on (no 2 h lock-out).
* Update error, forecast older than 2 h, missing sensor of a leading zone → release **on**.
  A temperature sensor that stays silent while the model expects the room to change by ≥ 0.6 K counts as **frozen**:
  its hours are not learned and the zone doesn't lead; if all leading zones are frozen → release **on**.
  A fail-safe lasting more than 1 h raises a repair issue.
* Unloading/removing the integration or switching control off → release **on** (a reload after a config change
  doesn't). After an HA start, missing sensors/forecast wait up to 5 min before the fail-safe (MQTT/Zigbee are often late).
* **EEPROM protection:** every write must be confirmed by the entity; unconfirmed → retry after 10 min with growing
  pauses (30 min … 6 h); never more than **40 writes per day**.

## Learning, calibration, diagnostics

* **Warm start:** new zones learn from the last **30 days** of recorder statistics (+ past irradiance from Open-Meteo).
  The button *"Re-learn models from history"* does that for all zones (and re-learns the outdoor sensor offset).
* **σ calibration** (option, on by default): forecast errors of the last 14 days widen the planner's uncertainty per
  horizon (never narrow it).
* **Comfort schedule:** per zone optionally a `schedule.*` helper, e.g. office on weekdays 8–17.
* **Download diagnostics** (⋮ on the integration): all models, logs, events, actuator state.

## Development

```bash
uv sync                        # .venv with Home Assistant + pytest-homeassistant-custom-component
uv run pytest                  # core and HA tests
./scripts/develop              # local HA with fake sensors → http://localhost:8123
uv run python scripts/sample_view.py      # demo data for the panel (synthetic house)
uv run python -m http.server -d custom_components/thermocast/frontend 8765
# → http://localhost:8765/dev/   (?tab=now|model|kpis, ?lang=en, ?dark=1, ?why=1)
```

`core/` is plain Python + numpy without Home Assistant imports (notebook-friendly):
`sys.path.insert(0, "custom_components/thermocast")`, then `from core import OnlineZoneModel`.
Project notes for contributors (German): [`CLAUDE.md`](CLAUDE.md).

## Roadmap

- [x] Panel: now & plan, model quality, KPIs
- [x] Warm start from recorder history, comfort and quiet times from `schedule` helpers, diagnostics, repairs
- [x] Charge and coast: upper/lower bound, coast time, Better Thermostat control, quiet times
- [x] Blocks preferably with many open consumers; window-aware; block end matched to the anti-cycling lock
- [x] Internal gains forecast by daily profile (current value fading into the typical one)
- [x] Two weather models, forecast corrected onto the outdoor sensor, weather σ from their spread
- [x] Vacation mode (lowered floor, preheat lead)
- [x] Thermostat zones charge only when needed; the block before a quiet time pays for the night
- [ ] House power as a gain signal; gain profile per weekday
- [ ] Neighbour temperatures forecast over the horizon (today: held constant)
- [ ] Presence (`zone.home`) in comfort
- [ ] Two-state model (air + thermal mass) or a smoothed solar signal
- [ ] Raise the curve during a block (charge the screed on purpose)
- [ ] Heat pump cost function: COP(T_out, flow), EPEX price, PV surplus

## License

MIT
