"""Pure decision engine for solar-aware aircon control."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from math import isfinite
from typing import NamedTuple

ALLOWED_FAILURES = 3
R_NO_SOLAR = "No solar available"
R_INSUFFICIENT_SOLAR = "Insufficient solar"
R_PAID_POWER = "Solar run-on allowance"
R_RUN_ON_EXPIRED = "Solar run-on allowance expired"
R_SOLAR_COOL = "Solar above cool threshold"
R_SOLAR_DRY = "Solar above dry threshold"
R_DRY_DISABLED = "Dry mode disabled"
R_HUMIDITY_TOO_LOW = "Humidity too low for dry mode"
R_GRID_TOLERATED = "Grid usage tolerated"
R_GRID_TOO_HIGH = "Grid usage too high"
R_REACTIVATE_WAIT = "Waiting reactivate delay"
R_STATE_CHANGE_WAIT = "Waiting minimum time between aircon changes"
R_DISABLED = "Disabled"
R_UNKNOWN_MODE = "Unknown aircon mode"
R_TIMER_EXPIRED = "Timer expired"
R_OVERRIDE = "Override"
R_MANUAL = "Manual"
R_MANUAL_SOLAR_CHARGING = "No one home; prioritising solar battery charging"
R_NO_CHANGE = "No change"
R_COOLING_DISABLED = "Cooling disabled"
R_BELOW_COOL_SETPOINT = "Temperature below cooling target"
R_BELOW_THRESHOLD = "Temperature below comfort temperature"
R_BATTERY_ENGAGED = "Battery engaged"
R_BATTERY_TOLERATED = "Battery discharge tolerated"
R_TARGET_REACHED = "Cooling target reached"
R_TEMPERATURE_UNAVAILABLE = "Temperature unavailable"
R_HUMIDITY_UNAVAILABLE = "Humidity unavailable"
R_INVALID_TEMPERATURE_RANGE = "Comfort temperature must be above cooling target"
R_NO_ONE_HOME = "No one home"
R_OCCUPANCY_UNAVAILABLE = "Home occupancy unavailable"
R_PRIORITISE_BATTERY = "Prioritising battery charging"
R_BATTERY_SOC_UNAVAILABLE = "Battery state of charge unavailable"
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
    OVERRIDE = "Override"
    DISABLED = "Disabled"
    RESET = "Reset"


class Comfort(StrEnum):
    COOL = "cool"
    COMFORTABLE = "comfortable"
    WARM = "warm"


def classify_comfort(temperature: float, ideal: float, threshold: float) -> Comfort:
    if temperature > threshold:
        return Comfort.WARM
    if temperature <= ideal:
        return Comfort.COOL
    return Comfort.COMFORTABLE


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
    battery_full_at: datetime | None = None
    battery_full_today: bool | None = None
    solar_forecast_recovery: bool | None = None
    grid_available: bool = True
    count_power_tolerance: bool = True
    timer_expired: bool = False
    battery_charging: bool = False
    prioritise_battery: bool = False
    automatic_target_temperature: float | None = None
    timed_run: HomeOutput | None = None
    battery_power: float | None = None
    battery_runtime: float | None = None

    @property
    def battery_flow(self) -> str:
        if self.battery_power is None:
            return "unknown"
        if self.battery_charging:
            return "charging"
        return "discharging" if self.battery_discharge > 0 else "idle"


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
    stop_at_comfort_temperature: bool = True
    solar_run_on_minutes: float = 60.0
    evaluation_interval: float = 180.0
    warm_temperature: float = 25.0

    @property
    def temperature_range_valid(self) -> bool:
        return isfinite(self.temperature_cool) and isfinite(self.temperature_threshold) and self.temperature_threshold >= self.temperature_cool

    def indoor_comfort(self, home: HomeInput) -> Comfort | None:
        if not home.temperature_available or home.temperature is None:
            return None
        return classify_comfort(home.temperature, self.temperature_cool, self.warm_temperature)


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
    pending_action: HomeOutput | None = None
    pending_at: float = 0.0
    pending_reason: str | None = None

    def clear_solar_run(self) -> None:
        self.solar_run_eligible = False
        self.solar_lost_at = self.solar_recovered_at = None

    def record_stop(self, now: float, delay_minutes: float) -> None:
        self.reactivate_at = max(self.reactivate_at, now + delay_minutes * 60)
        self.tolerated = 0
        self.clear_solar_run()
        self.clear_pending_action()

    def record_start(self, now: float, delay_minutes: float) -> None:
        self.reactivate_at = max(self.reactivate_at, now + delay_minutes * 60)
        self.clear_pending_action()

    def defer_action(self, action: HomeOutput, reason: str) -> None:
        self.pending_action, self.pending_at, self.pending_reason = action, self.reactivate_at, reason

    def clear_pending_action(self) -> None:
        self.pending_action = self.pending_reason = None
        self.pending_at = 0.0

    def solar_run_on_deadline(self, config: RuleParameters) -> float | None:
        if self.solar_lost_at is None:
            return None
        return self.solar_lost_at + config.grid_usage_delay * config.evaluation_interval + config.solar_run_on_minutes * 60


class AdjustResult(NamedTuple):
    output: HomeOutput
    reason: str


class TargetResult(NamedTuple):
    output: HomeOutput | None
    reason: str


def _evaluate_target_mode(config: RuleParameters, h: HomeInput) -> TargetResult:
    if not h.have_solar:
        return TargetResult(None, R_NO_SOLAR)
    if h.generation >= config.generation_cool_threshold:
        return TargetResult(None if h.aircon_mode is AirconMode.COOL else HomeOutput.COOL, R_SOLAR_COOL)
    if h.generation >= config.generation_dry_threshold:
        if not config.dry_mode_enabled:
            return TargetResult(None, R_DRY_DISABLED)
        if h.aircon_mode is AirconMode.DRY:
            return TargetResult(None, R_SOLAR_DRY)
        if not h.humidity_available or h.humidity is None:
            return TargetResult(None, R_HUMIDITY_UNAVAILABLE)
        if h.humidity < config.dry_mode_humidity_cutoff:
            return TargetResult(None, R_HUMIDITY_TOO_LOW)
        return TargetResult(HomeOutput.DRY, R_SOLAR_DRY)
    return TargetResult(None, R_INSUFFICIENT_SOLAR)


def current_state(home: HomeInput) -> HomeOutput:
    if not home.enabled:
        return HomeOutput.DISABLED
    if home.timer and home.aircon_mode != AirconMode.OFF:
        return home.timed_run or HomeOutput.TIMER
    return {AirconMode.COOL: HomeOutput.COOL, AirconMode.DRY: HomeOutput.DRY, AirconMode.OFF: HomeOutput.OFF, AirconMode.UNKNOWN: HomeOutput.OFF}.get(
        home.aircon_mode, HomeOutput.ON
    )


def _battery_priority_reason(h: HomeInput) -> str | None:
    if not h.prioritise_battery:
        return None
    if h.battery_soc is None:
        return R_BATTERY_SOC_UNAVAILABLE
    return R_PRIORITISE_BATTERY if h.battery_soc < 100 else None


def _idle_reason(config: RuleParameters, h: HomeInput, solar_reason: str) -> str:
    if not h.cooling_enabled:
        return R_COOLING_DISABLED
    if not config.temperature_range_valid:
        return R_INVALID_TEMPERATURE_RANGE
    if not h.temperature_available or h.temperature is None:
        return R_TEMPERATURE_UNAVAILABLE
    if h.only_cool_when_home and h.someone_home is None:
        return R_OCCUPANCY_UNAVAILABLE
    if h.only_cool_when_home and h.someone_home is False:
        return R_NO_ONE_HOME
    if h.battery_discharge > 0:
        return R_BATTERY_ENGAGED
    if h.grid_usage > 0:
        return R_GRID_TOO_HIGH
    if h.temperature <= config.temperature_cool:
        return R_BELOW_COOL_SETPOINT
    if h.temperature < config.temperature_threshold:
        return R_BELOW_THRESHOLD
    if h.have_solar and (battery_reason := _battery_priority_reason(h)) is not None:
        return battery_reason
    return solar_reason


def cooling_blocked_reason(config: RuleParameters, h: HomeInput) -> str | None:
    if (
        not h.enabled
        or not h.cooling_enabled
        or h.aircon_mode is not AirconMode.OFF
        or not config.temperature_range_valid
        or not h.temperature_available
        or h.temperature is None
        or config.indoor_comfort(h) is not Comfort.WARM
    ):
        return None
    target = _evaluate_target_mode(config, h)
    if h.temperature >= config.temperature_threshold and h.battery_discharge <= 0 and h.grid_usage <= 0 and target.output is not None and _battery_priority_reason(h) is None:
        return None
    return _idle_reason(config, h, target.reason)


def _stop(config: RuleParameters, home: HomeInput, state: CachedState, reason: str, *, immediate: bool = False) -> AdjustResult:
    if not immediate and home.now < state.reactivate_at:
        state.defer_action(HomeOutput.OFF, reason)
        return AdjustResult(HomeOutput.NO_CHANGE, R_STATE_CHANGE_WAIT)
    state.record_stop(home.now, config.reactivate_delay)
    return AdjustResult(HomeOutput.OFF, reason)


def _solar_run_on(config: RuleParameters, h: HomeInput, state: CachedState) -> AdjustResult | None:
    tolerance = max(1, config.grid_usage_delay) * config.evaluation_interval
    if h.have_solar and h.grid_usage <= 0 and h.battery_discharge <= 0:
        state.solar_run_eligible = True
        if state.solar_lost_at is not None:
            state.solar_recovered_at = state.solar_recovered_at or h.now
            if h.now - state.solar_recovered_at >= tolerance:
                state.solar_lost_at = state.solar_recovered_at = None
        return None
    state.solar_recovered_at = None
    if not h.allow_paid_power or not state.solar_run_eligible or config.solar_run_on_minutes <= 0:
        return None
    state.solar_lost_at = h.now if state.solar_lost_at is None else state.solar_lost_at
    if h.solar_forecast_recovery is False and h.now >= state.solar_lost_at + tolerance:
        return _stop(config, h, state, R_SOLAR_RECOVERY_UNLIKELY)
    if (deadline := state.solar_run_on_deadline(config)) is not None and h.now >= deadline:
        return _stop(config, h, state, R_RUN_ON_EXPIRED)
    state.tolerated = 0
    return AdjustResult(HomeOutput.NO_CHANGE, R_PAID_POWER)


def adjust(config: RuleParameters, h: HomeInput, state: CachedState) -> AdjustResult:
    state.clear_pending_action()
    if h.aircon_mode is AirconMode.OFF or not h.auto:
        state.clear_solar_run()
    if not h.enabled:
        state.tolerated = 0
        state.clear_solar_run()
        return AdjustResult(HomeOutput.NO_CHANGE if state.last is HomeOutput.DISABLED else HomeOutput.DISABLED, R_DISABLED)
    if h.aircon_mode is AirconMode.UNKNOWN:
        return AdjustResult(HomeOutput.NO_CHANGE, R_UNKNOWN_MODE)

    if h.timed_run is not None:
        override = h.timed_run is HomeOutput.OVERRIDE
        stop_reason = R_TIMER_EXPIRED if h.timer_expired else None
        if stop_reason is None and override and h.temperature_available and h.temperature is not None and h.temperature <= config.temperature_cool:
            stop_reason = R_TARGET_REACHED
        if stop_reason is not None:
            return AdjustResult(HomeOutput.OFF, stop_reason) if h.aircon_mode is AirconMode.OFF else _stop(config, h, state, stop_reason, immediate=h.timer_expired)
        reason = R_OVERRIDE if override else R_MANUAL
        if h.aircon_mode is AirconMode.OFF and h.now < state.reactivate_at:
            state.defer_action(HomeOutput.COOL, reason)
            return AdjustResult(HomeOutput.NO_CHANGE, R_REACTIVATE_WAIT)
        if h.aircon_mode is not AirconMode.COOL:
            return AdjustResult(HomeOutput.COOL, reason)
        if override:
            return AdjustResult(HomeOutput.NO_CHANGE, reason)

    auto_running = h.auto and h.aircon_mode in (AirconMode.COOL, AirconMode.DRY)
    if h.aircon_mode is not AirconMode.OFF and not auto_running:
        if h.timer_expired or (state.last is HomeOutput.TIMER and not h.timer):
            return _stop(config, h, state, R_TIMER_EXPIRED)
        state.tolerated = 0
        if not h.timer or state.last in (HomeOutput.COOL, HomeOutput.DRY, HomeOutput.ON):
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
        return AdjustResult(HomeOutput.NO_CHANGE, R_MANUAL)

    if auto_running:
        if not h.cooling_enabled:
            return _stop(config, h, state, R_COOLING_DISABLED, immediate=True)
        auto_target = h.automatic_target_temperature if h.automatic_target_temperature is not None else config.temperature_cool
        if config.stop_at_comfort_temperature and h.temperature_available and h.temperature is not None and h.temperature <= auto_target:
            return _stop(config, h, state, R_TARGET_REACHED)

    target = _evaluate_target_mode(config, h)
    start_ready = (
        h.aircon_mode is AirconMode.OFF
        and h.cooling_enabled
        and h.battery_discharge <= 0
        and h.grid_usage <= 0
        and config.temperature_range_valid
        and h.temperature_available
        and h.temperature is not None
        and h.temperature >= config.temperature_threshold
        and target.output is not None
        and (not h.only_cool_when_home or h.someone_home is True)
        and _battery_priority_reason(h) is None
    )
    if h.aircon_mode is AirconMode.OFF and h.now < state.reactivate_at:
        if start_ready and target.output is not None:
            state.defer_action(target.output, target.reason)
        return AdjustResult(HomeOutput.NO_CHANGE, R_REACTIVATE_WAIT)
    if start_ready and target.output is not None:
        state.tolerated = 0
        state.solar_run_eligible = True
        return AdjustResult(target.output, target.reason)

    if auto_running and h.aircon_mode is AirconMode.DRY and not config.dry_mode_enabled:
        if target.output is HomeOutput.COOL and h.temperature_available and h.grid_usage <= 0 and h.battery_discharge <= 0:
            state.tolerated = 0
            return AdjustResult(target.output, target.reason)
        return _stop(config, h, state, R_DRY_DISABLED)

    if auto_running and h.only_cool_when_home:
        if h.someone_home is None:
            return _stop(config, h, state, R_OCCUPANCY_UNAVAILABLE)
        if h.someone_home is False:
            return _stop(config, h, state, R_NO_ONE_HOME)

    if h.aircon_mode is AirconMode.OFF:
        state.tolerated = 0
        if not h.auto and state.last is HomeOutput.TIMER and not h.timer:
            return AdjustResult(HomeOutput.RESET, R_TIMER_EXPIRED)
        return AdjustResult(HomeOutput.OFF if h.auto else HomeOutput.NO_CHANGE, _idle_reason(config, h, target.reason))

    if (run_on := _solar_run_on(config, h, state)) is not None:
        return run_on
    if not h.have_solar or h.grid_usage > 0 or h.battery_discharge > 0:
        tol_reason = R_BATTERY_TOLERATED if h.battery_discharge > 0 else R_GRID_TOLERATED
        if not h.count_power_tolerance:
            return AdjustResult(HomeOutput.NO_CHANGE, tol_reason)
        state.tolerated += 1
        if state.tolerated < config.grid_usage_delay:
            if target.output is not None and h.temperature_available and h.battery_discharge <= 0:
                return AdjustResult(target.output, tol_reason)
            return AdjustResult(HomeOutput.NO_CHANGE, tol_reason)
        return _stop(config, h, state, R_BATTERY_ENGAGED if h.battery_discharge > 0 else R_GRID_TOO_HIGH)

    state.tolerated = 0
    if not h.temperature_available or h.temperature is None:
        return AdjustResult(HomeOutput.NO_CHANGE, R_TEMPERATURE_UNAVAILABLE)
    if target.output is not None:
        return AdjustResult(target.output, target.reason)
    return AdjustResult(HomeOutput.NO_CHANGE, R_NO_CHANGE if target.reason == R_INSUFFICIENT_SOLAR else target.reason)


def apply_adjustment(session: CachedState, current: HomeOutput, adjustment: HomeOutput) -> bool:
    if adjustment in (HomeOutput.NO_CHANGE, HomeOutput.RESET):
        if adjustment is HomeOutput.RESET:
            session.last = current
        session.failed_to_change = 0
        return True
    if session.last != adjustment:
        session.last = adjustment
        session.failed_to_change = 0
        return True
    session.failed_to_change += 1
    return session.failed_to_change <= ALLOWED_FAILURES
