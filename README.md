<p align="center">
  <img src="https://raw.githubusercontent.com/teh-hippo/ha-home-rules/master/logo.png" alt="Home Rules" width="420" />
</p>

# Home Rules

[![HACS][hacs-badge]][hacs-url]
[![GitHub Release][release-badge]][release-url]
[![Validate][validate-badge]][validate-url]
[![Home Assistant][ha-badge]][ha-url]

Solar-aware aircon automation for Home Assistant.

## Features

- Separates **Control Mode** (**Disabled / Monitor / Automatic**) from **Automatic Power Use**.
- Exposes decision sensors so you can see why a mode/action was chosen.
- Adds optional, solar-arc-driven curtain shading before active cooling is needed.
- Can optionally send mode-change alerts to a `notify.*` target.
- Runtime integration code is intentionally compact to keep maintenance overhead low.

## Installation

Requires Home Assistant **2026.3.0** or newer.
Configuration forms support both Voluptuous and the Probatio schema backend introduced in Home Assistant 2026.10.

Install through HACS as a custom repository:
1. Add `https://github.com/teh-hippo/ha-home-rules` as an **Integration** repository.
2. Install **Home Rules**.
3. Restart Home Assistant.

## Configuration

Add **Home Rules** from Settings -> Devices & Services, select your entities, then tune options.
Home Rules manages its own aircon timer internally, so you do not need a separate `timer.*` helper entity.

`select.home_rules_control_mode` defaults to **Monitor** for safe setup.
Switch to **Automatic** once you are happy with decisions and want the integration to control your climate entity.

**Automatic Sun Shading** is a separate opt-in switch (`switch.home_rules_automatic_sun_shading`).
In options, the **Solar Shading** section selects the morning curtain, afternoon curtain, and optional in-use media player.
Choose the media player that remains active for the room's TV/output path, such as the soundbar or TV integration rather than an input device such as an Apple TV.
Home Rules handles the daylight shade cycle directly.
It closes the morning curtain when the configured Sun arc arrives, hands shading to the afternoon curtain after the configured overlap, then restores every curtain it closed when the Evening Sun Arc is crossed.
Neutral phases and the dawn/night boundaries leave curtain positions as-is; the separate curtain automation remains responsible for dawn opening and night closing.
Changing an arc schedules the next genuine boundary crossing but does not replay a boundary that is already in the past.

The **Morning Sun Arc** and **Afternoon Sun Arc** entities show the matching local time for today.
Setting either time recalibrates the stored Sun direction using today's `sun.sun` geometry, so the displayed time changes naturally through the year.
The advanced azimuth and elevation are retained in entity diagnostics rather than exposed as the primary controls.
**Afternoon Shade Overlap** controls how long both curtains stay closed during the hand-off.
**Evening Sun Arc** controls when Home Rules restores curtains it closed for daylight shading; it defaults to today's Sun geometry at approximately 17:00.

If the configured media player is not Off, an automatic curtain move is deferred.
Home Rules listens for the player turning Off and reapplies active closing states automatically.
TV shutdown scripts can call `home_rules.apply_shade` explicitly when no state transition listener is available.
Manual curtain changes, including remote-control changes while the room is active, are retained until the next Sun phase.
At the evening boundary, manually closed curtains and curtains blocked by room use remain as-is and are listed in one Home Comfort Live Activity recommendation for 15 minutes.
The evening restore is not retried by later polls or when the room becomes unused.

**Automatic Power Use** is a separate selector (`select.home_rules_power_policy`):

- **Solar only** (default): use generation thresholds to choose Cool or Dry; do not start while importing or discharging the battery beyond its tolerance.
  Existing automatic runs tolerate brief battery discharge or grid import, then stop after the configured **Paid-power tolerance**.
  Cool/Dry mode changes do not reset that tolerance.
- **Solar with battery/grid run-on**: starts require the same solar and temperature conditions as Solar only.
  An existing solar-started run can continue on battery/grid for the configurable **Solar run-on allowance**, default **60 minutes**, after the paid-power tolerance period.
  When a **Solar recovery forecast** is selected, the longer run-on is allowed only if Forecast.Solar predicts generation above the Cool threshold before the allowance expires.
  Missing or insufficient recovery forecast data stops the run after the normal paid-power tolerance.
  The allowance preserves the current Cool/Dry mode and cannot start a fresh run.
  Brief solar recoveries do not reset its deadline; sufficient free solar must recover for at least the tolerance period (or one evaluation interval when tolerance is zero).
  Setting the allowance to zero disables run-on.
  Home Rules does not enforce a battery charge reserve; inverter protections remain external.

**Minimum time between on/off changes** defaults to 15 minutes and applies in both directions after observed climate state changes, including manual changes and timer expiry.
An automatic start or stop that occurs inside the protected window is deferred until the deadline rather than discarded.
Home Rules re-evaluates at that deadline and cancels the pending action if the conditions no longer require it; the comfort notification service shows the pending action.
The deadline survives restarts, while user-initiated manual climate changes remain possible.

**Temperature control.** Normal automatic starts use **Comfort Temperature** (default 24°C) as the upper comfort boundary.
**Ideal Temperature** (default 22°C) is the target sent to the climate entity.
Both controls accept 16–32°C in 0.5°C steps and may have the same value.
If you move one past the other, Home Rules adjusts the paired value to the same temperature so the change is saved without an error.
The existing `number.home_rules_temperature_threshold` and `number.home_rules_cool_setpoint` entity IDs are retained.
An unavailable temperature sensor prevents automatic starts and cannot be treated as proof that the target has been reached.

Two independent device switches control what happens when the house reaches Ideal Temperature:

- **Stop at Ideal Temperature** (`switch.home_rules_stop_at_comfort_temperature`): stops automatic Cool/Dry runs at the target when on.
  When off, automatic cooling continues under the power rules.  The switch never shortens a manual timer.
- **Automatic Target Notifications** (`switch.home_rules_automatic_target_notifications`): enables information-only target-reached alerts for automatic runs, regardless of time.
  Manual Cool/Dry runs send a separate information-only alert after the temperature crosses Comfort Temperature, without shortening the timer.
  Manual runs also appear as a Home Assistant companion Live Activity or Live Update on the separate comfort notification service when supported.
  Manual activities use a countdown and timer bar, with room temperature and battery percentage in the compact view.
  Configured full-status recipients receive automatic activities that name the mode, show room temperature and battery, and state whether the run stops at the target or because the energy policy changes.
  Battery uses a normal glyph above 50% and a low-battery glyph below 50%.
  The running activity includes an **Extend 15 min** action that adds time to the current deadline without restarting or interrupting the aircon.
  When the timer turns the aircon off, the activity shows a grey **Off** state for five minutes and then clears without a progress bar; extension is unavailable while off.
  While off, Home Rules also re-clears only its own `home_rules_aircon_timer` tag every 15 minutes to reconcile stale companion-app state without affecting other Live Activities.
  The off message reports whether the room is **Cooled**, **Comfortable**, or **Warm**.

Automatic target notifications default on and target stopping defaults off.
Both require the temperature input to be available; notifications require a configured notification service.
Each run receives at most one successfully delivered target alert, including across HA restarts.
Changing the aircon setpoint does not change run ownership or Home Rules' saved temperature settings.
An automatic run respects the adjusted aircon setpoint until it ends, including across restarts.
The next automatic start uses the saved temperature settings; target-stop decisions still use Ideal Temperature.

Turning **Cooling Enabled** off stops existing automatic cooling and prevents new automatic starts, without blocking manual cooling.
Turning **Dry Mode Enabled** off during automatic Dry switches to Cool if eligible, otherwise stops the run.
Manual Dry remains allowed.

**Only Cool When Home** requires the optional **Comfort occupancy** entity to be home before an automatic cooling or drying start.
  It defaults to Home Assistant's `zone.home` aggregate, or it can be a person or device tracker so only a specific occupant authorises normal cooling.
  Arrivals and departures are confirmed after the occupancy state remains unchanged for one minute, using Home Assistant's native same-state trigger behaviour.
  A departure stops an automatic run.
  Manual cooling is not blocked.
The existing 100 W battery-power noise floor is fixed.
Presence alone does not authorise a fresh battery or grid start; ordinary home-present starts still follow Automatic Power Use and require its normal solar conditions.

Existing comfort and ideal temperatures are preserved.
Supported earlier releases migrate saved settings automatically during an upgrade.

Forecast.Solar is optional and advisory to the run-on policy.
It is queried only during an existing automatic run after live power falls below the free-solar condition.
It never starts cooling, schedules a cooling window, or changes GoodWe/inverter reserve settings.

**Battery power (optional).** Select a battery power sensor in options to detect discharge.
Battery discharge readings up to 100 W are treated as noise.
Battery power is expected positive when discharging (GoodWe); enable the invert option if yours is the opposite.

Turning the aircon on manually starts the configured timer, even below the battery reserve or with ample solar.
The timer uses the climate entity's Home Assistant on timestamp, so enabling or reloading Home Rules does not reset elapsed runtime.
Home Rules does not take over a manual run, change its target, or shorten its timer when the mode or setpoint changes.
Turning the aircon off cancels the timer; otherwise Home Rules turns it off on the first evaluation at or after expiry.
The deadline is persisted and survives Home Assistant restarts.  Reloading Home Rules does not send another start notification.
Manual mode changes keep the original deadline.
If saved ownership is missing, an active aircon is treated as a manual run rather than silently changing automatic policy.

A setpoint changed during an automatic run applies to that run only; saved temperature settings are unchanged.
A user-selected HVAC mode transfers an automatic run to manual ownership for the remainder of its one-hour runtime.

When the house is above Comfort Temperature, someone is home, and automatic rules cannot start cooling, Home Rules can send an actionable prompt.
Approving starts the best-fit mode for the configured manual timer; Dry is used when humidity is suitable, otherwise Cool.
Ignoring the prompt suppresses repeats until the house leaves and re-enters the eligible state.
Occupancy changes trigger an evaluation after one continuous minute in the new state, rather than waiting for the next poll.
The existing arrival prompt uses the same one-minute confirmation period and the configured comfort notification service.
Hot-house prompts without an attributable arrival and timer Live Activities use the configured family/comfort service.  Routine mode-change diagnostics are not sent as notifications.

With **Only Cool When Home** enabled, Home Rules may end a manual run early after a confirmed departure if there is live solar, no grid import, and the battery is measurably charging below the configured full threshold.
An already-away manual start is still honoured.  Missing readings do not trigger this early stop.

Monitor runs the internal timer for the configured duration and exposes its remaining seconds through `sensor.home_rules_timer_countdown`, without controlling the aircon.

## Development

```bash
bash scripts/check.sh
```

Requires [uv](https://docs.astral.sh/uv/). Uses [Conventional Commits](https://www.conventionalcommits.org/).

## Troubleshooting

- Verify all configured entities exist and are available.
- Keep Control Mode in **Monitor** until behaviour matches expectations.
- Check Home Assistant logs for `home_rules` issues.

## License

MIT

[hacs-badge]: https://img.shields.io/badge/HACS-Custom-41BDF5.svg
[hacs-url]: https://github.com/hacs/integration
[release-badge]: https://img.shields.io/github/v/release/teh-hippo/ha-home-rules
[release-url]: https://github.com/teh-hippo/ha-home-rules/releases
[validate-badge]: https://img.shields.io/github/actions/workflow/status/teh-hippo/ha-home-rules/validate.yml?branch=master&label=validate
[validate-url]: https://github.com/teh-hippo/ha-home-rules/actions/workflows/validate.yml
[ha-badge]: https://img.shields.io/badge/HA-2026.3%2B-blue.svg
[ha-url]: https://www.home-assistant.io
