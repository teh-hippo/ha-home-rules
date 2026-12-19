<p align="center">
  <img src="https://raw.githubusercontent.com/teh-hippo/ha-home-rules/master/logo.png" alt="Home Rules" width="420" />
</p>

# Home Rules

[![HACS][hacs-badge]][hacs-url]
[![GitHub Release][release-badge]][release-url]
[![Validate][validate-badge]][validate-url]
[![Home Assistant][ha-badge]][ha-url]

Solar-aware aircon and shade automation for Home Assistant.

## Features

- Separates **Control Mode** (`Disabled`, `Monitor`, `Automatic`) from the automatic power policy.
- Uses solar, battery, grid, temperature, humidity, and occupancy inputs to explain every decision.
- Runs an internal aircon timer without a separate `timer.*` helper.
- Projects aircon, pending action, warm-house prompt, and shade status into one Home Assistant Live Activity.
- Recovers Live Activities, timers, observed run ownership, and stop intent across Home Assistant restarts.
- Optionally manages solar-arc-driven curtains without taking ownership of unrelated manual changes.

## Installation

Requires Home Assistant **2026.10.0** or newer.

1. Add `https://github.com/teh-hippo/ha-home-rules` as a **Custom Repository** in HACS.
2. Install **Home Rules**.
3. Restart Home Assistant.

## Configuration

Add **Home Rules** from **Settings > Devices & services** and select the required entities.
The integration starts in **Monitor** mode so decisions can be checked before Home Rules controls devices.

### Aircon

`select.home_rules_control_mode` chooses whether Home Rules is disabled, observes decisions, or applies them automatically.
`select.home_rules_automatic_power_use` chooses:

- **Solar only**: starts require sufficient solar and no paid-power import above tolerance.
- **Solar with battery/grid run-on**: a solar-started run can continue for the configured run-on allowance after solar falls away.

**Paid-power tolerance** controls how many evaluations of grid import or battery discharge are tolerated before stopping.
**Minimum time between on/off changes** protects repeated changes and exposes deferred Cool, Dry, or Off actions as Live Activity countdowns.

**Comfort Temperature** is the start threshold and **Cooling Target** is the climate target and cool-comfort boundary.
**Warm Temperature** independently sets the warm-comfort boundary, defaulting to 25°C; temperatures above it are warm even if the cooling target is higher.
All three are configurable from 16-32°C in 0.5°C steps.
`select.home_rules_at_cooling_target` chooses what **Automatic** does at the target:
**Switch off** (default) ends the run; **Maintain** keeps the aircon on while the usual power and occupancy rules allow.
Neither choice shortens a manual timer.

Turning the aircon on manually starts the configured internal timer from the climate entity's observed on time.
Manual mode and setpoint changes preserve the deadline.
The timer expiry is persisted, so a restart cannot silently reset elapsed runtime.
In **Automatic** control mode, `button.home_rules_timer` starts the same timed cooling (one hour by default).
`button.home_rules_override` starts or takes over cooling for up to four hours, allowing battery or grid power and ending early at the cooling target.
Either button honours the restart delay when the aircon is off.
Pressing the active button again does not reset its timer.
Timed, Override, and pending countdowns show an anchored draining progress bar, countdown, and temperature in the existing Live Activity.

Turning **Cooling Enabled** off stops automatic cooling and blocks new automatic starts.
Turning **Dry Mode Enabled** off changes automatic Dry to Cool when possible, otherwise stops it.

### Occupancy

**Only Cool When Home** blocks automatic starts until the configured comfort occupancy entity is home.
Arrivals and departures use Home Assistant's same-state tracking and are confirmed after one minute.
A manual run is honoured, except for the configured live-solar charging exception after a confirmed departure.

When someone is home and indoor temperature exceeds **Comfort Temperature** while rules prevent automatic cooling, Home Rules displays **Warm inside** prompting to turn on the aircon for the configured timer duration (with the exact decision reason and tapping opening `/dashboard-aircon`).
It stays visible while the house remains warm and occupied, clears once cooled, started, or empty, and stays suppressed if dismissed until the next warm episode.
Live Activity action buttons are not used.

### Live Activity

Select direct `notify.mobile_app_*` recipients in **Home Comfort Live Activity recipients**.
Home Rules does not use notify groups, separate comfort/pending banners, or custom packages.

One tag, `home_rules_aircon_timer`, represents the current highest-priority state:

1. Running or pending aircon
2. Recent observed stop
3. Active shade recommendation
4. Warm inside prompt (while home and cooling is blocked)

Titles and colours match the active action (`Cooling`, `Drying`, `Timer`, `Override`, or pending countdown).
Countdown transitions replace the complete payload so stale chronometers are removed.
Updates are silent after the initial start, with metric-only changes rate-limited to the evaluation interval.

Home Assistant's `mobile_app` Live Activity token store is used for START/UPDATE/END recovery.
If a start token has not arrived, updates coalesce and retry with a bounded handshake.
Dismissed activities stay suppressed for their episode; orphans and failed clears are retried without duplicating starts.
Live Activity dispatch is an attempt, not a delivery guarantee, and diagnostics expose outcome state without recipient names or tokens.

### Solar shading

Enable **Automatic Sun Shading** and select the morning curtain, afternoon curtain, and optional shade hold light (`light`).
Home Rules reads `sun.sun`, closes the relevant curtain, hands over during the overlap, and reopens only curtains it closed when confirmed home occupancy allows.

**Temperature Shade Curtains** (`None`, `Morning`, `Afternoon`, `Both`) optionally gates closing and mid-arc reopening per curtain using **Comfort Temperature** and **Curtain Re-open Offset** (`Comfort Temperature - offset`).
Unselected curtains follow the sun arc directly.
Select an optional **Outdoor weather entity** in Solar Shading options to require the outdoor temperature to be above the configured cutoff (default **25 °C**) before starting a new temperature-driven close.
Missing or unavailable outdoor readings block new temperature-driven closes but do not affect reopening or cancel a close already underway.
Automatic closing still runs when no one is home; automatic reopening waits for confirmed home occupancy while the sun remains above the horizon, and clears pending reopens at sunset so arriving after dark never opens curtains.

Manual cover changes override automatic shading for that curtain's active sun window.
When room use or manual ownership blocks an automatic evening restore, the condition appears in the same Live Activity for 15 minutes while someone is home.
The `home_rules.apply_shade` action can be used after a TV shutdown script when no state transition is available.

### Forecast and battery

Forecast.Solar is optional and only advises an existing run-on decision.
It never starts cooling or controls an inverter reserve.

Battery discharge up to 100 W is treated as noise.
Battery power should be positive when discharging; use the invert option if the selected sensor reports the opposite sign.
Optionally select a **Battery runtime remaining sensor** (any duration unit) for discharge estimates.
During untimed cooling and drying, the Live Activity shows battery power and a direction-specific estimate, such as `1.9 kW in · ~25m to full` or `1.6 kW out · ~13h 50m left`.
The estimate is omitted when the forecast is stale, the battery won't fill today, or runtime is zero, and battery-only changes are rate-limited to the evaluation interval.
`sensor.home_rules_decision` exposes the same battery state for displays such as ESPHome, so they don't need to recalculate it:

| Attribute | Value |
| --- | --- |
| `battery_status` | Ready-made text, as shown in the Live Activity |
| `battery_flow` | `charging`, `discharging`, `idle` (within ±100 W), or `unknown` (no usable reading) |
| `battery_power_kw` | Battery power in kW, always positive; `battery_flow` gives the direction |
| `battery_estimate_minutes` | Minutes until full while charging, or until empty while discharging; `null` without a usable estimate |

Import text attributes with a [Home Assistant text sensor](https://esphome.io/components/text_sensor/homeassistant/) and numeric attributes with a [Home Assistant sensor](https://esphome.io/components/sensor/homeassistant/).
Enabling **Prioritise Battery** holds automatic cooling starts until the battery reaches 100% once per day (resetting the next day or when toggled), while still showing the warm-house Live Activity prompt if indoor temperature exceeds **Comfort Temperature**.
Optionally select a timestamp **Battery expected full-time sensor** to show a rounded ETA in the Live Activity and decision status; stale or unavailable forecasts fall back to the current charge percentage.

## Diagnostics

`sensor.home_rules_decision` shows the current decision and excludes its diagnostic attributes from Recorder history.
`sensor.home_rules_mode` shows the current mode (`Timer`, `Override`, `Cool`, `Dry`, `Off`, or `Disabled`).
`sensor.home_rules_comfort` shows **Cool**, **Comfortable**, or **Warm** using the same indoor readings and thresholds as the Live Activity.
`sensor.home_rules_next_action` shows a queued **Cool**, **Dry**, or **Off** plan, with `scheduled_at` and `reason` attributes, or **None** when nothing is queued.
The plan can change if conditions change before the scheduled time.
Integration diagnostics include controls, policy, recent aircon and shade evaluations, Live Activity recipient state aliases, token expiry, and bounded dispatch outcomes.
Recipient identifiers and raw tokens are redacted.

## Development

```bash
bash scripts/check.sh
```

Requires [uv](https://docs.astral.sh/uv/).  Uses [Conventional Commits](https://www.conventionalcommits.org/).

## Troubleshooting

- Keep Control Mode in **Monitor** until decisions match expectations.
- Verify configured entities exist and remain available.
- Check Home Assistant logs and Repairs for `home_rules` issues.

## License

MIT

[hacs-badge]: https://img.shields.io/badge/HACS-Custom-41BDF5.svg
[hacs-url]: https://github.com/hacs/integration
[release-badge]: https://img.shields.io/github/v/release/teh-hippo/ha-home-rules
[release-url]: https://github.com/teh-hippo/ha-home-rules/releases
[validate-badge]: https://img.shields.io/github/actions/workflow/status/teh-hippo/ha-home-rules/validate.yml?branch=master&label=validate
[validate-url]: https://github.com/teh-hippo/ha-home-rules/actions/workflows/validate.yml
[ha-badge]: https://img.shields.io/badge/HA-2026.10%2B-blue.svg
[ha-url]: https://www.home-assistant.io
