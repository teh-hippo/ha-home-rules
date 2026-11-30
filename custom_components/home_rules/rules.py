"""Pure decision engine for solar-aware aircon control.

No Home Assistant dependencies — all I/O is handled by the coordinator.
The engine evaluates environmental inputs and produces adjustment decisions.

Decision tree (high-level):
  1. Disabled → report DISABLED
  2. Unknown aircon mode → NO_CHANGE
  3. Manual runs → arm or hold the timer; stop on expiry or to protect solar charging after departure
  4. Automatic cooling disabled, or target-stop enabled at target → OFF
  5. Start automatic cooling when temperature and power qualify
  6. Battery/grid permitted → finish a solar-started run within its allowance
  7. Solar only → tolerate brief paid-power use, then stop
"""

from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from typing import NamedTuple

ALLOWED_FAILURES = 3

# Reason constants — every decision path has a named reason.
R_NO_SOLAR = "No solar available"
R_INSUFFICIENT_SOLAR = "Insufficient solar"
R_PAID_POWER = "Solar run-on allowance"
R_RUN_ON_EXPIRED = "Solar run-on allowance expired"
R_SOLAR_COOL = "Solar above cool threshold"
R_SOLAR_DRY = "Solar above dry threshold"
R_DRY_DISABLED = "Dry mode disabled"
R_HUMIDITY_TOO_LOW = "Humidity too low for dry mode"
R_ALREADY_COOLING = "Already cooling on solar"
R_ALREADY_DRYING = "Already drying on solar"
R_GRID_TOLERATED = "Grid usage tolerated"
R_GRID_TOO_HIGH = "Grid usage too high"
R_REACTIVATE_WAIT = "Waiting reactivate delay"
R_DISABLED = "Disabled"
R_UNKNOWN_MODE = "Unknown aircon mode"
R_TIMER_EXPIRED = "Timer expired"
R_MANUAL = "Manual"
R_MANUAL_SOLAR_CHARGING = "No one home; prioritising solar battery charging"
R_AUTO_IDLE = "Auto idle"
R_NO_CHANGE = "No change"
R_COOLING_DISABLED = "Cooling disabled"
R_BELOW_COOL_SETPOINT = "Temperature below ideal temperature"
R_BELOW_THRESHOLD = "Temperature below comfort temperature"
R_BATTERY_ENGAGED = "Battery engaged"
R_BATTERY_TOLERATED = "Battery discharge tolerated"
R_TARGET_REACHED = "Cooling target reached"
R_TEMPERATURE_UNAVAILABLE = "Temperature unavailable"
R_HUMIDITY_UNAVAILABLE = "Humidity unavailable"
R_INVALID_TEMPERATURE_RANGE = "Comfort temperature must be above ideal temperature"
R_NO_ONE_HOME = "No one home"
R_OCCUPANCY_UNAVAILABLE = "Home occupancy unavailable"
R_SOLAR_RECOVERY_UNLIKELY = "Solar recovery not forecast"


class AirconMode(StrEnum):
    DRY = "dry"
    COOL = "cool"
    AUTO = "auto"
    HEAT = "heat"
    HEAT_COOL = "heat_cool"
    FAN_ONLY = "fan_only"
    OFF = "off"
    UNKNOWN = "unknown"


class HomeOutput(StrEnum):
    NO_CHANGE = "No Change"
    OFF = "Off"
    ON = "On"
    COOL = "Cool"
    DRY = "Dry"
    TIMER = "Timer"
    DISABLED = "Disabled"
    RESET = "Reset"


class ShadePhase(StrEnum):
    DISABLED = "disabled"
    UNAVAILABLE = "inputs_unavailable"
    OPEN = "open"
    MORNING = "morning"
    AFTERNOON_OVERLAP = "afternoon_overlap"
    AFTERNOON = "afternoon"
    NIGHT = "night"
    DEFERRED = "deferred"
    MANUAL = "manual"


OUT = HomeOutput


@dataclass
class HomeInput:
    aircon_mode: AirconMode
    have_solar: bool
    generation: float
    grid_usage: float
    timer: bool
    temperature: float | None
    humidity: float | None
    auto: bool
    allow_paid_power: bool
    enabled: bool
    cooling_enabled: bool
    battery_discharge: float = 0.0
    temperature_available: bool = True
    humidity_available: bool = True
    now: float = 0.0
    someone_home: bool | None = None
    only_cool_when_home: bool = False
    battery_soc: float | None = None
    solar_forecast_recovery: bool | None = None
    grid_available: bool = True
    count_power_tolerance: bool = True
    timer_expired: bool = False
    battery_charging: bool = False
    automatic_target_temperature: float | None = None


@dataclass
class RuleParameters:
    generation_cool_threshold: float
    generation_dry_threshold: float
    temperature_threshold: float
    dry_mode_humidity_cutoff: float
    dry_mode_enabled: bool
    grid_usage_delay: int
    reactivate_delay: float
    temperature_cool: float
    stop_at_comfort_temperature: bool = False
    solar_run_on_minutes: float = 60.0
    evaluation_interval: float = 180.0

    @property
    def temperature_range_valid(self) -> bool:
        return (
            isfinite(self.temperature_cool)
            and isfinite(self.temperature_threshold)
            and self.temperature_threshold >= self.temperature_cool
        )


@dataclass
class CachedState:
    reactivate_at: float = 0.0
    tolerated: int = 0
    last: HomeOutput | None = None
    failed_to_change: int = 0
    solar_run_eligible: bool = False
    solar_lost_at: float | None = None
    solar_recovered_at: float | None = None
    manual_seen_home: bool = False

    def clear_solar_run(self) -> None:
        self.solar_run_eligible = False
        self.solar_lost_at = self.solar_recovered_at = None

    def record_stop(self, now: float, delay_minutes: float) -> None:
        self.reactivate_at = max(self.reactivate_at, now + delay_minutes * 60)
        self.tolerated = 0
        self.clear_solar_run()

    def solar_run_on_deadline(self, config: RuleParameters) -> float | None:
        if self.solar_lost_at is None:
            return None
        return (
            self.solar_lost_at + config.grid_usage_delay * config.evaluation_interval + config.solar_run_on_minutes * 60
        )


class AdjustResult(NamedTuple):
    output: HomeOutput
    reason: str


@dataclass(frozen=True)
class ShadeInput:
    enabled: bool
    sun_above_horizon: bool | None
    sun_rising: bool | None
    sun_azimuth: float | None
    sun_elevation: float | None
    morning_azimuth: float
    afternoon_azimuth: float
    minimum_morning_elevation: float
    now: float
    overlap_minutes: float
    afternoon_overlap_started_at: float | None = None
    room_in_use: bool = False
    manual_override_phase: str | None = None


@dataclass(frozen=True)
class ShadeResult:
    phase: ShadePhase
    reason: str
    morning_position: int | None
    afternoon_position: int | None


class TargetResult(NamedTuple):
    """Result from _evaluate_target_mode.

    output: the mode to switch to, or None if no action needed.
    reason: human-readable explanation.
    is_actionable: True if this represents a real activation reason
        (not just a status like "Insufficient solar"). Used by
        _idle_reason to decide whether to surface the reason.
    """

    output: HomeOutput | None
    reason: str
    is_actionable: bool


def _evaluate_target_mode(config: RuleParameters, home: HomeInput) -> TargetResult:
    """Determine what mode the aircon should be in based on current conditions.

    Returns a TargetResult with the suggested mode (or None for no change),
    a reason string, and whether the reason is actionable (suitable for
    display as an idle reason when the aircon is off).
    """
    h = home
    if not h.have_solar:
        return TargetResult(None, R_NO_SOLAR, True)

    # Solar COOL: generation above cool threshold
    if h.generation >= config.generation_cool_threshold:
        if h.aircon_mode != AirconMode.COOL:
            return TargetResult(HomeOutput.COOL, R_SOLAR_COOL, True)
        return TargetResult(None, R_ALREADY_COOLING, False)

    # Solar DRY: generation above dry threshold, if dry mode is allowed and useful.
    if h.generation >= config.generation_dry_threshold:
        if not config.dry_mode_enabled:
            return TargetResult(None, R_DRY_DISABLED, True)
        if h.aircon_mode == AirconMode.DRY:
            return TargetResult(None, R_ALREADY_DRYING, False)
        if not h.humidity_available or h.humidity is None:
            return TargetResult(None, R_HUMIDITY_UNAVAILABLE, True)
        if h.humidity < config.dry_mode_humidity_cutoff:
            return TargetResult(None, R_HUMIDITY_TOO_LOW, True)
        return TargetResult(HomeOutput.DRY, R_SOLAR_DRY, True)

    return TargetResult(None, R_INSUFFICIENT_SOLAR, False)


def shade(params: ShadeInput) -> ShadeResult:
    """Choose the desired curtain state without changing any devices."""
    if not params.enabled:
        return ShadeResult(ShadePhase.DISABLED, "Automatic shading disabled", None, None)
    if (
        params.sun_above_horizon is None
        or params.sun_rising is None
        or params.sun_azimuth is None
        or params.sun_elevation is None
        or not isfinite(params.sun_azimuth)
        or not isfinite(params.sun_elevation)
    ):
        return ShadeResult(ShadePhase.UNAVAILABLE, "Sun position unavailable", None, None)
    if not params.sun_above_horizon:
        return ShadeResult(ShadePhase.NIGHT, "Sun below horizon", 0, 0)

    if params.sun_rising:
        phase = (
            ShadePhase.MORNING
            if params.sun_azimuth <= params.morning_azimuth and params.sun_elevation >= params.minimum_morning_elevation
            else ShadePhase.OPEN
        )
    elif params.sun_azimuth > params.afternoon_azimuth:
        phase = ShadePhase.MORNING
    elif (
        params.afternoon_overlap_started_at is None
        or params.now - params.afternoon_overlap_started_at < params.overlap_minutes * 60
    ):
        phase = ShadePhase.AFTERNOON_OVERLAP
    else:
        phase = ShadePhase.AFTERNOON

    positions = {
        ShadePhase.OPEN: (100, 100, "Sun outside shade arc"),
        ShadePhase.MORNING: (0, 100, "Morning sun on verandah glazing"),
        ShadePhase.AFTERNOON_OVERLAP: (0, 0, "Afternoon hand-off overlap"),
        ShadePhase.AFTERNOON: (100, 0, "Afternoon sun on backyard glazing"),
    }
    morning, afternoon, reason = positions[phase]
    if params.manual_override_phase == phase.value:
        return ShadeResult(ShadePhase.MANUAL, "Manual curtain choice retained", None, None)
    if params.room_in_use:
        return ShadeResult(
            ShadePhase.DEFERRED,
            f"{phase.value.replace('_', ' ').title()} shade deferred while room is in use",
            None,
            None,
        )
    return ShadeResult(phase, reason, morning, afternoon)


def current_state(home: HomeInput) -> HomeOutput:
    """Map the current aircon mode to a HomeOutput value."""
    if not home.enabled:
        return HomeOutput.DISABLED
    if home.timer and home.aircon_mode != AirconMode.OFF:
        return HomeOutput.TIMER
    return {AirconMode.COOL: HomeOutput.COOL, AirconMode.DRY: HomeOutput.DRY}.get(
        home.aircon_mode,
        HomeOutput.OFF if home.aircon_mode in (AirconMode.OFF, AirconMode.UNKNOWN) else HomeOutput.ON,
    )


def _idle_reason(config: RuleParameters, home: HomeInput, activation: str | None, default: str) -> str:
    """Explain why the aircon is idle (off and not activating).

    Checks are in priority order — first match wins.
    """
    if not home.cooling_enabled:
        return R_COOLING_DISABLED
    if not config.temperature_range_valid:
        return R_INVALID_TEMPERATURE_RANGE
    if not home.temperature_available or home.temperature is None:
        return R_TEMPERATURE_UNAVAILABLE
    if home.only_cool_when_home and home.someone_home is None:
        return R_OCCUPANCY_UNAVAILABLE
    if home.only_cool_when_home and home.someone_home is False:
        return R_NO_ONE_HOME
    if home.battery_discharge > 0:
        return R_BATTERY_ENGAGED
    if home.grid_usage > 0:
        return R_GRID_TOO_HIGH
    if home.temperature <= config.temperature_cool:
        return R_BELOW_COOL_SETPOINT
    if home.temperature < config.temperature_threshold:
        return R_BELOW_THRESHOLD
    return activation or default


def _stop(config: RuleParameters, home: HomeInput, state: CachedState, reason: str) -> AdjustResult:
    state.record_stop(home.now, config.reactivate_delay)
    return AdjustResult(HomeOutput.OFF, reason)


def _automatic_target(config: RuleParameters, home: HomeInput, fallback: float | None = None) -> float:
    if home.automatic_target_temperature is not None:
        return home.automatic_target_temperature
    return fallback if fallback is not None else config.temperature_cool


def _solar_run_on(config: RuleParameters, home: HomeInput, state: CachedState) -> AdjustResult | None:
    sufficient = home.have_solar and home.grid_usage <= 0 and home.battery_discharge <= 0
    tolerance = max(1, config.grid_usage_delay) * config.evaluation_interval
    if sufficient:
        state.solar_run_eligible = True
        if state.solar_lost_at is not None:
            if state.solar_recovered_at is None:
                state.solar_recovered_at = home.now
            if home.now - state.solar_recovered_at >= tolerance:
                state.solar_lost_at = state.solar_recovered_at = None
        return None
    state.solar_recovered_at = None
    if not home.allow_paid_power or not state.solar_run_eligible or config.solar_run_on_minutes <= 0:
        return None
    if state.solar_lost_at is None:
        state.solar_lost_at = home.now
    deadline = state.solar_run_on_deadline(config)
    tolerance_deadline = state.solar_lost_at + max(1, config.grid_usage_delay) * config.evaluation_interval
    if home.solar_forecast_recovery is False and home.now >= tolerance_deadline:
        return _stop(config, home, state, R_SOLAR_RECOVERY_UNLIKELY)
    if deadline is not None and home.now >= deadline:
        return _stop(config, home, state, R_RUN_ON_EXPIRED)
    state.tolerated = 0
    return AdjustResult(HomeOutput.NO_CHANGE, R_PAID_POWER)


def adjust(config: RuleParameters, home: HomeInput, state: CachedState) -> AdjustResult:
    """Core decision function. Evaluates inputs and returns the adjustment to make.

    Mutates `state` (tolerance counters, reactivation delay, last output).
    """
    h = home
    if h.aircon_mode is AirconMode.OFF or not h.auto:
        state.clear_solar_run()
    if not h.enabled:
        state.tolerated = 0
        state.clear_solar_run()
        out = HomeOutput.NO_CHANGE if state.last is HomeOutput.DISABLED else HomeOutput.DISABLED
        return AdjustResult(out, R_DISABLED)
    if h.aircon_mode == AirconMode.UNKNOWN:
        return AdjustResult(HomeOutput.NO_CHANGE, R_UNKNOWN_MODE)
    if h.aircon_mode is not AirconMode.OFF and (not h.auto or h.aircon_mode not in (AirconMode.COOL, AirconMode.DRY)):
        if h.timer_expired or (state.last is HomeOutput.TIMER and not h.timer):
            return _stop(config, h, state, R_TIMER_EXPIRED)
        state.tolerated = 0
        if not h.timer:
            state.manual_seen_home = h.someone_home is True
            return AdjustResult(HomeOutput.TIMER, R_MANUAL)
        if state.last in (HomeOutput.COOL, HomeOutput.DRY, HomeOutput.ON):
            state.manual_seen_home = h.someone_home is True
            return AdjustResult(HomeOutput.TIMER, R_MANUAL)
        if h.someone_home is True:
            state.manual_seen_home = True
        if (
            h.only_cool_when_home
            and state.manual_seen_home
            and h.someone_home is False
            and h.have_solar
            and h.grid_available
            and h.grid_usage <= 0
            and h.battery_charging
            and h.battery_soc is not None
            and h.battery_soc < 100
        ):
            return _stop(config, h, state, R_MANUAL_SOLAR_CHARGING)
        return AdjustResult(HomeOutput.NO_CHANGE, R_NO_CHANGE)

    if h.auto and not h.cooling_enabled and h.aircon_mode in (AirconMode.COOL, AirconMode.DRY):
        return _stop(config, h, state, R_COOLING_DISABLED)
    if (
        h.auto
        and h.aircon_mode in (AirconMode.COOL, AirconMode.DRY)
        and config.stop_at_comfort_temperature
        and h.temperature_available
        and h.temperature is not None
        and h.temperature <= _automatic_target(config, h)
    ):
        return _stop(config, h, state, R_TARGET_REACHED)
    if h.aircon_mode is AirconMode.OFF and h.now < state.reactivate_at:
        return AdjustResult(HomeOutput.NO_CHANGE, R_REACTIVATE_WAIT)

    target = _evaluate_target_mode(config, h)
    occupancy_allows_start = not h.only_cool_when_home or h.someone_home is True
    if (
        h.aircon_mode is AirconMode.OFF
        and h.cooling_enabled
        and h.battery_discharge <= 0
        and h.grid_usage <= 0
        and config.temperature_range_valid
        and h.temperature_available
        and h.temperature is not None
        and h.temperature >= config.temperature_threshold
        and target.output is not None
        and occupancy_allows_start
    ):
        state.tolerated = 0
        state.solar_run_eligible = True
        return AdjustResult(target.output, target.reason)

    if h.auto and h.aircon_mode is AirconMode.DRY and not config.dry_mode_enabled:
        if (
            target.output is HomeOutput.COOL
            and h.temperature_available
            and h.grid_usage <= 0
            and h.battery_discharge <= 0
        ):
            state.tolerated = 0
            return AdjustResult(target.output, target.reason)
        return _stop(config, h, state, R_DRY_DISABLED)
    activation = target.reason if target.is_actionable else None

    if h.auto and h.aircon_mode in (AirconMode.COOL, AirconMode.DRY) and h.only_cool_when_home:
        if h.someone_home is None:
            return _stop(config, h, state, R_OCCUPANCY_UNAVAILABLE)
        if h.someone_home is False:
            return _stop(config, h, state, R_NO_ONE_HOME)

    # --- Aircon is OFF ---
    if h.aircon_mode == AirconMode.OFF:
        state.tolerated = 0
        if h.auto:
            return AdjustResult(HomeOutput.OFF, _idle_reason(config, h, activation, R_AUTO_IDLE))
        if state.last is HomeOutput.TIMER and not h.timer:
            return AdjustResult(HomeOutput.RESET, R_TIMER_EXPIRED)
        return AdjustResult(HomeOutput.NO_CHANGE, _idle_reason(config, h, activation, R_NO_CHANGE))

    if h.auto and (run_on := _solar_run_on(config, h, state)) is not None:
        return run_on

    # --- Cooling run + grid draw (or no solar) ---
    if h.auto and (not h.have_solar or h.grid_usage > 0 or h.battery_discharge > 0):
        if not h.count_power_tolerance:
            reason = R_BATTERY_TOLERATED if h.battery_discharge > 0 else R_GRID_TOLERATED
            return AdjustResult(HomeOutput.NO_CHANGE, reason)
        state.tolerated += 1
        if state.tolerated < config.grid_usage_delay:
            if target.output is not None and h.temperature_available and h.battery_discharge <= 0:
                return AdjustResult(target.output, target.reason)
            return AdjustResult(
                HomeOutput.NO_CHANGE, R_BATTERY_TOLERATED if h.battery_discharge > 0 else R_GRID_TOLERATED
            )
        return _stop(config, h, state, R_BATTERY_ENGAGED if h.battery_discharge > 0 else R_GRID_TOO_HIGH)
    # --- Cooling run + free solar ---
    if h.auto:
        state.tolerated = 0
        if not h.temperature_available or h.temperature is None:
            return AdjustResult(HomeOutput.NO_CHANGE, R_TEMPERATURE_UNAVAILABLE)
        if target.output is not None:
            return AdjustResult(target.output, target.reason)
        return AdjustResult(HomeOutput.NO_CHANGE, activation or R_NO_CHANGE)

    return AdjustResult(HomeOutput.NO_CHANGE, R_NO_CHANGE)


def apply_adjustment(session: CachedState, current: HomeOutput, adjustment: HomeOutput) -> bool:
    """Track whether an adjustment was successfully applied.

    Returns True if the adjustment should proceed, False if too many
    consecutive failures to change to the same state.
    """
    if adjustment in (HomeOutput.NO_CHANGE, HomeOutput.RESET):
        if adjustment is HomeOutput.RESET:
            session.last = current
        session.failed_to_change = 0
        return True

    if session.last is None or session.last != adjustment:
        session.last = adjustment
        session.failed_to_change = 0
        return True

    session.failed_to_change += 1
    return session.failed_to_change <= ALLOWED_FAILURES
