"""Pure rules-engine branch and lifecycle coverage."""

from __future__ import annotations

from dataclasses import replace

import pytest

from custom_components.home_rules.rules import (
    ALLOWED_FAILURES,
    R_BATTERY_ENGAGED,
    R_BATTERY_SOC_UNAVAILABLE,
    R_BELOW_COOL_SETPOINT,
    R_BELOW_THRESHOLD,
    R_COOLING_DISABLED,
    R_DISABLED,
    R_DRY_DISABLED,
    R_GRID_TOLERATED,
    R_GRID_TOO_HIGH,
    R_HUMIDITY_TOO_LOW,
    R_HUMIDITY_UNAVAILABLE,
    R_INSUFFICIENT_SOLAR,
    R_INVALID_TEMPERATURE_RANGE,
    R_MANUAL,
    R_NO_CHANGE,
    R_NO_ONE_HOME,
    R_NO_SOLAR,
    R_OCCUPANCY_UNAVAILABLE,
    R_PAID_POWER,
    R_PRIORITISE_BATTERY,
    R_REACTIVATE_WAIT,
    R_RUN_ON_EXPIRED,
    R_SOLAR_COOL,
    R_SOLAR_DRY,
    R_STATE_CHANGE_WAIT,
    R_TARGET_REACHED,
    R_TEMPERATURE_UNAVAILABLE,
    R_TIMER_EXPIRED,
    R_UNKNOWN_MODE,
    AdjustResult,
    AirconMode,
    CachedState,
    Comfort,
    HomeInput,
    HomeOutput,
    RuleParameters,
    TargetResult,
    _evaluate_target_mode,
    _idle_reason,
    adjust,
    apply_adjustment,
    cooling_blocked_reason,
    current_state,
)

OUT = HomeOutput
PARAMS = RuleParameters(5500, 3500, 24, 65, True, 2, 2, 22)


def home(**overrides: object) -> HomeInput:
    values = {
        "aircon_mode": AirconMode.OFF,
        "have_solar": True,
        "generation": 0.0,
        "grid_usage": 0.0,
        "timer": False,
        "temperature": 24.0,
        "humidity": 65.0,
        "auto": False,
        "allow_paid_power": False,
        "enabled": True,
        "cooling_enabled": True,
    }
    values.update(overrides)
    return HomeInput(**values)


@pytest.mark.parametrize(
    ("params", "overrides", "expected"),
    [
        (PARAMS, {"have_solar": False}, TargetResult(None, R_NO_SOLAR)),
        (PARAMS, {"generation": 5500}, TargetResult(OUT.COOL, R_SOLAR_COOL)),
        (PARAMS, {"generation": 5500, "aircon_mode": AirconMode.COOL}, TargetResult(None, R_SOLAR_COOL)),
        (PARAMS, {"generation": 3500, "humidity": 66}, TargetResult(OUT.DRY, R_SOLAR_DRY)),
        (PARAMS, {"generation": 3500, "humidity": 66, "aircon_mode": AirconMode.DRY}, TargetResult(None, R_SOLAR_DRY)),
        (replace(PARAMS, dry_mode_enabled=False), {"generation": 3500, "humidity": 66}, TargetResult(None, R_DRY_DISABLED)),
        (PARAMS, {"generation": 3500, "humidity": 64}, TargetResult(None, R_HUMIDITY_TOO_LOW)),
        (PARAMS, {"generation": 3499}, TargetResult(None, R_INSUFFICIENT_SOLAR)),
        (PARAMS, {"generation": 3500, "humidity": None, "humidity_available": False}, TargetResult(None, R_HUMIDITY_UNAVAILABLE)),
    ],
)
def test_target_mode(params: RuleParameters, overrides: dict[str, object], expected: TargetResult) -> None:
    assert _evaluate_target_mode(params, home(**overrides)) == expected


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"enabled": False}, OUT.DISABLED),
        ({"timer": True, "aircon_mode": AirconMode.COOL}, OUT.TIMER),
        ({"timer": True}, OUT.OFF),
        ({"aircon_mode": AirconMode.COOL}, OUT.COOL),
        ({"aircon_mode": AirconMode.DRY}, OUT.DRY),
        ({}, OUT.OFF),
        ({"aircon_mode": AirconMode.UNKNOWN}, OUT.OFF),
        ({"aircon_mode": AirconMode.FAN_ONLY}, OUT.ON),
        ({"aircon_mode": AirconMode.HEAT}, OUT.ON),
        ({"aircon_mode": AirconMode.HEAT_COOL}, OUT.ON),
        ({"aircon_mode": AirconMode.AUTO}, OUT.ON),
    ],
)
def test_current_state(overrides: dict[str, object], expected: HomeOutput) -> None:
    assert current_state(home(**overrides)) is expected


@pytest.mark.parametrize(
    ("overrides", "solar_reason", "expected"),
    [
        ({"cooling_enabled": False, "temperature": 20}, R_SOLAR_COOL, R_COOLING_DISABLED),
        ({"temperature": 22}, R_SOLAR_COOL, R_BELOW_COOL_SETPOINT),
        ({"temperature": 23.9}, R_SOLAR_COOL, R_BELOW_THRESHOLD),
        ({"temperature": 24}, R_SOLAR_COOL, R_SOLAR_COOL),
        ({"temperature": 24}, R_INSUFFICIENT_SOLAR, R_INSUFFICIENT_SOLAR),
        ({"temperature": 24, "temperature_available": False}, R_SOLAR_COOL, R_TEMPERATURE_UNAVAILABLE),
        ({"temperature": 24, "only_cool_when_home": True, "someone_home": None}, R_SOLAR_COOL, R_OCCUPANCY_UNAVAILABLE),
        ({"temperature": 24, "only_cool_when_home": True, "someone_home": False}, R_SOLAR_COOL, R_NO_ONE_HOME),
        ({"temperature": 24, "battery_discharge": 1}, R_SOLAR_COOL, R_BATTERY_ENGAGED),
        ({"temperature": 24, "grid_usage": 1}, R_SOLAR_COOL, R_GRID_TOO_HIGH),
    ],
)
def test_idle_reason(overrides: dict[str, object], solar_reason: str, expected: str) -> None:
    assert _idle_reason(PARAMS, home(**overrides), solar_reason) == expected


def test_blocked_reason_uses_separate_warm_threshold() -> None:
    assert cooling_blocked_reason(PARAMS, home(temperature=25, generation=0)) is None
    assert cooling_blocked_reason(PARAMS, home(temperature=25.1, generation=0)) == R_INSUFFICIENT_SOLAR
    params = replace(PARAMS, warm_temperature=23)
    assert cooling_blocked_reason(params, home(temperature=23.5, generation=6000)) == R_BELOW_THRESHOLD
    assert replace(PARAMS, temperature_cool=26).indoor_comfort(home(temperature=25.5)) is Comfort.WARM


@pytest.mark.parametrize(
    ("state", "overrides", "expected"),
    [
        (CachedState(), {"enabled": False}, AdjustResult(OUT.DISABLED, R_DISABLED)),
        (CachedState(last=OUT.DISABLED), {"enabled": False}, AdjustResult(OUT.NO_CHANGE, R_DISABLED)),
        (CachedState(last=OUT.COOL), {"enabled": False}, AdjustResult(OUT.DISABLED, R_DISABLED)),
        (CachedState(), {"aircon_mode": AirconMode.UNKNOWN}, AdjustResult(OUT.NO_CHANGE, R_UNKNOWN_MODE)),
        (CachedState(last=OUT.TIMER), {}, AdjustResult(OUT.RESET, R_TIMER_EXPIRED)),
        (CachedState(last=OUT.TIMER), {"timer": True}, AdjustResult(OUT.NO_CHANGE, R_INSUFFICIENT_SOLAR)),
        (CachedState(), {"generation": 2000}, AdjustResult(OUT.NO_CHANGE, R_INSUFFICIENT_SOLAR)),
        (CachedState(), {"have_solar": False}, AdjustResult(OUT.NO_CHANGE, R_NO_SOLAR)),
    ],
)
def test_basic_adjustments(state: CachedState, overrides: dict[str, object], expected: AdjustResult) -> None:
    assert adjust(PARAMS, home(**overrides), state) == expected


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"generation": 5500, "temperature": 24, "auto": True}, OUT.COOL),
        ({"generation": 6000, "temperature": 21, "auto": True}, OUT.OFF),
        ({"generation": 3500, "humidity": 66, "temperature": 24, "auto": True}, OUT.DRY),
        ({"generation": 3500, "humidity": 64, "temperature": 24, "auto": True}, OUT.OFF),
        ({"generation": 1000, "temperature": 24, "auto": True}, OUT.OFF),
        ({"generation": 6000, "temperature": 24, "cooling_enabled": False, "auto": True}, OUT.OFF),
        ({"generation": 6000, "temperature": 24, "only_cool_when_home": True, "someone_home": None, "auto": True}, OUT.OFF),
        ({"generation": 6000, "temperature": 24, "only_cool_when_home": True, "someone_home": True, "auto": True}, OUT.COOL),
    ],
)
def test_automatic_starts(overrides: dict[str, object], expected: HomeOutput) -> None:
    assert adjust(PARAMS, home(**overrides), CachedState()).output is expected


@pytest.mark.parametrize("temperature", [21, 23.9, 24])
@pytest.mark.parametrize(("generation", "mode"), [(6000, OUT.COOL), (3500, OUT.DRY)])
def test_start_temperature_boundary(temperature: float, generation: float, mode: HomeOutput) -> None:
    result = adjust(PARAMS, home(generation=generation, humidity=65, temperature=temperature, auto=True), CachedState())
    expected = mode if temperature >= PARAMS.temperature_threshold else OUT.OFF
    assert result.output is expected


def test_reactivation_delay_preserves_deadline_and_pending_action() -> None:
    state = CachedState(reactivate_at=120)
    for now in (0, 0, 1, 10, 119.9):
        assert adjust(PARAMS, home(generation=6000, now=now, auto=True), state) == AdjustResult(OUT.NO_CHANGE, R_REACTIVATE_WAIT)
        assert (state.reactivate_at, state.pending_action, state.pending_at) == (120, OUT.COOL, 120)
    assert adjust(PARAMS, home(generation=6000, now=120, auto=True), state).output is OUT.COOL
    assert state.pending_action is None
    state = CachedState(reactivate_at=120, last=OUT.TIMER)
    running = home(aircon_mode=AirconMode.COOL, timer=True)
    assert adjust(PARAMS, running, state).output is OUT.NO_CHANGE
    assert adjust(PARAMS, replace(running, timer=False), state) == AdjustResult(OUT.NO_CHANGE, R_STATE_CHANGE_WAIT)
    assert state.pending_action is OUT.OFF


@pytest.mark.parametrize(
    ("overrides", "initial_tolerance", "expected", "reason"),
    [
        ({"aircon_mode": AirconMode.COOL, "auto": True, "generation": 5500, "grid_usage": 100}, 0, OUT.NO_CHANGE, R_GRID_TOLERATED),
        ({"aircon_mode": AirconMode.COOL, "auto": True, "generation": 2000, "grid_usage": 100}, 1, OUT.OFF, R_GRID_TOO_HIGH),
        ({"aircon_mode": AirconMode.DRY, "auto": True, "generation": 6000, "humidity": 60, "grid_usage": 100}, 0, OUT.COOL, R_GRID_TOLERATED),
        ({"aircon_mode": AirconMode.COOL, "auto": True, "generation": 6000}, 5, OUT.NO_CHANGE, R_SOLAR_COOL),
        ({"aircon_mode": AirconMode.DRY, "auto": True, "generation": 3500, "humidity_available": False}, 5, OUT.NO_CHANGE, R_SOLAR_DRY),
        ({"aircon_mode": AirconMode.COOL, "auto": True, "generation": 2000}, 5, OUT.NO_CHANGE, R_NO_CHANGE),
    ],
)
def test_running_policy(overrides: dict[str, object], initial_tolerance: int, expected: HomeOutput, reason: str) -> None:
    state = CachedState(tolerated=initial_tolerance)
    result = adjust(PARAMS, home(**overrides), state)
    assert result == AdjustResult(expected, reason)


def test_grid_tolerance_stops_after_configured_delay() -> None:
    state = CachedState()
    running = home(aircon_mode=AirconMode.COOL, generation=2000, grid_usage=100, auto=True)
    assert adjust(PARAMS, running, state).reason == R_GRID_TOLERATED
    assert state.tolerated == 1
    assert adjust(PARAMS, running, state) == AdjustResult(OUT.OFF, R_GRID_TOO_HIGH)
    assert state.reactivate_at == PARAMS.reactivate_delay * 60


@pytest.mark.parametrize(("mode", "generation"), [(AirconMode.COOL, 6000), (AirconMode.DRY, 4000)])
def test_solar_run_on_deadline(mode: AirconMode, generation: float) -> None:
    params = replace(PARAMS, solar_run_on_minutes=15)
    state = CachedState()
    start = home(allow_paid_power=True, generation=generation, now=100, auto=True)
    assert adjust(params, start, state).output is (OUT.COOL if mode is AirconMode.COOL else OUT.DRY)
    running = replace(start, aircon_mode=mode, have_solar=False, generation=0, grid_usage=500, now=200)
    deadline = 200 + params.grid_usage_delay * params.evaluation_interval + 15 * 60
    for now in (200, 201, deadline - 0.1):
        assert adjust(params, replace(running, now=now), state) == AdjustResult(OUT.NO_CHANGE, R_PAID_POWER)
    assert adjust(params, replace(running, now=deadline), state) == AdjustResult(OUT.OFF, R_RUN_ON_EXPIRED)


@pytest.mark.parametrize(("generation", "grid", "discharge"), [(0, 0, 0), (1, 0, 0), (500, 0, 0), (6000, 500, 0), (6000, 0, 300)])
def test_paid_power_never_starts(generation: float, grid: float, discharge: float) -> None:
    state = CachedState(solar_run_eligible=True, solar_lost_at=0)
    result = adjust(PARAMS, home(generation=generation, have_solar=generation > 0, grid_usage=grid, battery_discharge=discharge, allow_paid_power=True), state)
    assert result.output is OUT.NO_CHANGE
    assert (state.solar_run_eligible, state.solar_lost_at) == (False, None)


def test_solar_recovery_requires_sustained_free_power() -> None:
    state = CachedState(solar_run_eligible=True)
    running = home(aircon_mode=AirconMode.COOL, auto=True, allow_paid_power=True, generation=100, grid_usage=500)
    adjust(PARAMS, running, state)
    recovered = replace(running, generation=6000, grid_usage=0, now=100)
    adjust(PARAMS, recovered, state)
    adjust(PARAMS, replace(running, now=101), state)
    assert state.solar_recovered_at is None
    adjust(PARAMS, replace(recovered, now=200), state)
    adjust(PARAMS, replace(recovered, now=200 + PARAMS.grid_usage_delay * PARAMS.evaluation_interval), state)
    assert state.solar_lost_at is None


@pytest.mark.parametrize(
    ("overrides", "state", "expected"),
    [
        ({"aircon_mode": AirconMode.COOL, "timer": True}, CachedState(), AdjustResult(OUT.NO_CHANGE, R_MANUAL)),
        ({"aircon_mode": AirconMode.COOL, "timer": False}, CachedState(last=OUT.TIMER), AdjustResult(OUT.OFF, R_TIMER_EXPIRED)),
        ({"aircon_mode": AirconMode.COOL, "timer": False}, CachedState(), AdjustResult(OUT.TIMER, R_MANUAL)),
        ({"aircon_mode": AirconMode.FAN_ONLY, "grid_usage": 100}, CachedState(), AdjustResult(OUT.TIMER, R_MANUAL)),
        ({"aircon_mode": AirconMode.HEAT, "have_solar": True, "generation": 2016}, CachedState(last=OUT.OFF), AdjustResult(OUT.TIMER, R_MANUAL)),
        ({"aircon_mode": AirconMode.HEAT, "timer": False}, CachedState(last=OUT.TIMER), AdjustResult(OUT.OFF, R_TIMER_EXPIRED)),
    ],
)
def test_manual_runs(overrides: dict[str, object], state: CachedState, expected: AdjustResult) -> None:
    assert adjust(PARAMS, home(**overrides), state) == expected


@pytest.mark.parametrize(
    ("initial", "current", "adjustment", "failures", "expected", "last", "remaining"),
    [
        (OUT.COOL, OUT.COOL, OUT.NO_CHANGE, 5, True, OUT.COOL, 0),
        (OUT.OFF, OUT.COOL, OUT.RESET, 3, True, OUT.COOL, 0),
        (OUT.OFF, OUT.OFF, OUT.COOL, 0, True, OUT.COOL, 0),
        (OUT.COOL, OUT.OFF, OUT.COOL, 0, True, OUT.COOL, 1),
        (OUT.COOL, OUT.OFF, OUT.COOL, ALLOWED_FAILURES - 1, True, OUT.COOL, ALLOWED_FAILURES),
        (OUT.COOL, OUT.OFF, OUT.COOL, ALLOWED_FAILURES, False, OUT.COOL, ALLOWED_FAILURES + 1),
        (OUT.COOL, OUT.OFF, OUT.DRY, 5, True, OUT.DRY, 0),
    ],
)
def test_apply_adjustment(initial: HomeOutput, current: HomeOutput, adjustment: HomeOutput, failures: int, expected: bool, last: HomeOutput, remaining: int) -> None:
    session = CachedState(last=initial, failed_to_change=failures)
    assert apply_adjustment(session, current, adjustment) is expected
    assert session.last is last
    assert session.failed_to_change == remaining


@pytest.mark.parametrize(
    ("auto", "mode", "expected"), [(False, AirconMode.COOL, OUT.TIMER), (True, AirconMode.COOL, OUT.OFF), (False, AirconMode.DRY, OUT.TIMER), (True, AirconMode.DRY, OUT.OFF)]
)
def test_disabling_cooling_only_stops_owned_runs(auto: bool, mode: AirconMode, expected: HomeOutput) -> None:
    assert adjust(PARAMS, home(aircon_mode=mode, auto=auto, cooling_enabled=False, generation=6000), CachedState()).output is expected


@pytest.mark.parametrize(
    ("auto", "generation", "paid", "grid", "temperature_available", "expected"),
    [
        (True, 6000, False, 0, True, OUT.COOL),
        (True, 4000, False, 0, True, OUT.OFF),
        (True, 0, True, 500, True, OUT.OFF),
        (True, 6000, False, 500, True, OUT.OFF),
        (True, 6000, False, 0, False, OUT.OFF),
        (False, 4000, False, 0, True, OUT.TIMER),
    ],
)
def test_disabling_dry_rechecks_cool(auto: bool, generation: float, paid: bool, grid: float, temperature_available: bool, expected: HomeOutput) -> None:
    result = adjust(
        replace(PARAMS, dry_mode_enabled=False),
        home(
            aircon_mode=AirconMode.DRY,
            auto=auto,
            generation=generation,
            have_solar=generation > 0,
            allow_paid_power=paid,
            grid_usage=grid,
            temperature_available=temperature_available,
        ),
        CachedState(),
    )
    assert result.output is expected


@pytest.mark.parametrize("start", [21, float("nan"), float("inf")])
def test_invalid_temperature_range_blocks_start(start: float) -> None:
    assert adjust(replace(PARAMS, temperature_threshold=start), home(generation=6000, temperature=26), CachedState()) == AdjustResult(OUT.NO_CHANGE, R_INVALID_TEMPERATURE_RANGE)


@pytest.mark.parametrize(
    ("overrides", "expected_adjust", "expected_blocked"),
    [
        ({"prioritise_battery": True, "battery_soc": 80, "generation": 6000, "temperature": 26}, AdjustResult(OUT.NO_CHANGE, R_PRIORITISE_BATTERY), R_PRIORITISE_BATTERY),
        (
            {"prioritise_battery": True, "battery_soc": None, "generation": 6000, "temperature": 26},
            AdjustResult(OUT.NO_CHANGE, R_BATTERY_SOC_UNAVAILABLE),
            R_BATTERY_SOC_UNAVAILABLE,
        ),
        ({"prioritise_battery": True, "battery_soc": 100, "generation": 6000, "temperature": 25}, AdjustResult(OUT.COOL, R_SOLAR_COOL), None),
        ({"prioritise_battery": True, "battery_soc": 50, "have_solar": False, "generation": 0, "temperature": 26}, AdjustResult(OUT.NO_CHANGE, R_NO_SOLAR), R_NO_SOLAR),
        (
            {"prioritise_battery": True, "battery_soc": 80, "aircon_mode": AirconMode.COOL, "auto": True, "generation": 6000, "temperature": 25},
            AdjustResult(OUT.NO_CHANGE, R_SOLAR_COOL),
            None,
        ),
    ],
)
def test_prioritise_battery_gates_start_only(overrides: dict[str, object], expected_adjust: AdjustResult, expected_blocked: str | None) -> None:
    inp = home(**overrides)
    assert adjust(PARAMS, inp, CachedState()) == expected_adjust
    assert cooling_blocked_reason(PARAMS, inp) == expected_blocked


@pytest.mark.parametrize("mode", [AirconMode.COOL, AirconMode.DRY])
def test_target_stop_precedes_power_and_mode(mode: AirconMode) -> None:
    state = CachedState(tolerated=1)
    result = adjust(replace(PARAMS, stop_at_comfort_temperature=True), home(aircon_mode=mode, auto=True, generation=6000, temperature=22), state)
    assert result == AdjustResult(OUT.OFF, R_TARGET_REACHED)
    assert (state.tolerated, state.reactivate_at) == (0, PARAMS.reactivate_delay * 60)


def test_occupancy_and_temperature_guard_stop_only_owned_runs() -> None:
    running = home(aircon_mode=AirconMode.COOL, auto=True, generation=6000, only_cool_when_home=True, someone_home=False)
    assert adjust(PARAMS, running, CachedState(last=OUT.COOL)) == AdjustResult(OUT.OFF, R_NO_ONE_HOME)
    unavailable = replace(running, temperature_available=False, someone_home=True)
    assert adjust(PARAMS, unavailable, CachedState()).reason == R_TEMPERATURE_UNAVAILABLE


def test_full_solar_transition_and_tolerance_lifecycle() -> None:
    state = CachedState()
    assert adjust(PARAMS, home(generation=2000, temperature=24, auto=True), state).output is OUT.OFF
    assert adjust(PARAMS, home(generation=3500, temperature=24, auto=True, humidity=66), state) == AdjustResult(OUT.DRY, R_SOLAR_DRY)
    assert adjust(PARAMS, home(aircon_mode=AirconMode.DRY, generation=5500, temperature=24, humidity=60, auto=True), state) == AdjustResult(OUT.COOL, R_SOLAR_COOL)
    running = home(aircon_mode=AirconMode.COOL, generation=2000, grid_usage=500, auto=True)
    assert adjust(PARAMS, running, state).reason == R_GRID_TOLERATED
    assert adjust(PARAMS, home(aircon_mode=AirconMode.COOL, generation=6000, grid_usage=0, auto=True), state).output is OUT.NO_CHANGE
    assert state.tolerated == 0


def test_manual_heat_timer_arm_hold_expire_rearm() -> None:
    state = CachedState(last=OUT.OFF)
    heat = home(aircon_mode=AirconMode.HEAT, have_solar=True, generation=2016)
    assert adjust(PARAMS, heat, state) == AdjustResult(OUT.TIMER, R_MANUAL)
    apply_adjustment(state, OUT.ON, OUT.TIMER)
    assert adjust(PARAMS, replace(heat, timer=True), state) == AdjustResult(OUT.NO_CHANGE, R_MANUAL)
    assert adjust(PARAMS, heat, state) == AdjustResult(OUT.OFF, R_TIMER_EXPIRED)
    apply_adjustment(state, OUT.ON, OUT.OFF)
    assert adjust(PARAMS, heat, state) == AdjustResult(OUT.TIMER, R_MANUAL)


@pytest.mark.parametrize("generation", [1210.0, 2016.0, 5596.0])
def test_recorded_free_solar_expiries_turn_off(generation: float) -> None:
    result = adjust(PARAMS, home(aircon_mode=AirconMode.HEAT, generation=generation), CachedState(last=OUT.TIMER))
    assert result == AdjustResult(OUT.OFF, R_TIMER_EXPIRED)


def test_stale_auto_heat_never_switches_to_cool() -> None:
    heat = home(aircon_mode=AirconMode.HEAT, auto=True, generation=6000)
    assert adjust(PARAMS, heat, CachedState(last=OUT.OFF)).output is OUT.TIMER
    assert adjust(PARAMS, heat, CachedState(last=OUT.TIMER)).output is OUT.OFF
