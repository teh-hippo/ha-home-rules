"""End-to-end scenario tests for the coordinator pipeline.

These tests trace full scenarios through the coordinator public API:
  HA entity state → input gateway (normalization) → decision engine → coordinator.data

They complement the decision-engine unit tests in test_rules.py by verifying
that the coordinator correctly normalises inputs before passing them to rules.

No private methods are called.
"""

from __future__ import annotations

import pytest


async def test_no_solar_generation_yields_no_change(coord_factory) -> None:
    """Zero generation → solar unavailable → no action taken."""
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(generation="0")
    await coordinator.async_run_evaluation("test")

    assert coordinator.data.adjustment is HomeOutput.NO_CHANGE
    assert coordinator.data.solar_available is False


async def test_high_humidity_still_yields_cool_when_solar_allows(coord_factory) -> None:
    """Humidity above the DRY cutoff should not block COOL at the cool threshold."""
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(humidity="70")  # above 65% threshold
    await coordinator.async_run_evaluation("test")

    assert coordinator.data.adjustment is HomeOutput.COOL
    assert coordinator._last_record["humidity"] == pytest.approx(70.0)


async def test_dry_band_with_high_humidity_yields_dry(coord_factory) -> None:
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(generation="3500", humidity="70")
    await coordinator.async_run_evaluation("test")

    assert coordinator.data.adjustment is HomeOutput.DRY


async def test_kw_generation_normalised_to_watts(hass, coord_factory) -> None:
    """Generation sensor reporting in kW is normalised to W before decisioning."""
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory()
    # Override unit to kW: 6 kW = 6000 W → still above the 5500 W cool threshold
    hass.states.async_set("sensor.generation", "6", {"unit_of_measurement": "kW"})
    await coordinator.async_run_evaluation("test")

    assert coordinator.data.adjustment is HomeOutput.COOL
    assert coordinator._last_record["generation"] == pytest.approx(6000.0)


async def test_fahrenheit_temperature_normalised_to_celsius(hass, coord_factory) -> None:
    """Temperature sensor reporting in °F is normalised to °C before decisioning."""
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory()
    # 77°F = 25°C, which is above the 24°C threshold → hot enough to activate
    hass.states.async_set("sensor.temperature", "77", {"unit_of_measurement": "°F"})
    await coordinator.async_run_evaluation("test")

    # 25°C, 40% humidity, 6000W → COOL
    assert coordinator.data.adjustment is HomeOutput.COOL
    assert coordinator._last_record["temperature"] == pytest.approx(25.0, abs=0.1)


async def test_cool_threshold_boundary_activates_cooling(coord_factory) -> None:
    """Generation exactly at cool threshold (5500W) activates COOL."""
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(generation="5500")
    await coordinator.async_run_evaluation("test")

    assert coordinator.data.adjustment is HomeOutput.COOL


async def test_below_dry_threshold_no_change(coord_factory) -> None:
    """Generation below dry threshold (3500W) → no action, even when hot."""
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(generation="3499", temperature="28")
    await coordinator.async_run_evaluation("test")

    assert coordinator.data.adjustment is HomeOutput.NO_CHANGE


async def test_restart_timer_still_active_preserves_timer_state(coord_factory) -> None:
    """After restart with timer still running, session state is preserved as TIMER."""
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    from custom_components.home_rules.rules import HomeOutput

    # Simulate session that was in TIMER state, with integration-owned timer still active.
    coordinator = await coord_factory(
        climate="cool",
        generation="0",  # No solar — reason the timer was running
    )
    coordinator._aircon_timer_finishes_at = dt_util.utcnow() + timedelta(minutes=2)
    # Bootstrap stored state as if we had previously been in TIMER mode.
    coordinator._session.last = HomeOutput.TIMER
    coordinator._initialized = False  # Reset so startup sync runs again.

    await coordinator.async_run_evaluation("restart")

    # Timer is still active → session.last should remain TIMER.
    assert coordinator.data.adjustment is HomeOutput.NO_CHANGE
    assert coordinator._session.last is HomeOutput.TIMER


async def test_restart_with_stale_timer_state_syncs_to_live(hass, coord_factory) -> None:
    """After restart, if stored state was TIMER but timer has expired, sync to live."""
    from custom_components.home_rules.rules import R_REACTIVATE_WAIT, HomeOutput

    # Timer has expired, aircon is off — timer finished while HA was down.
    coordinator = await coord_factory(
        climate="off",
        generation="6000",
    )
    # Simulate stale stored state: session said TIMER but reality is now OFF.
    coordinator._session.last = HomeOutput.TIMER
    coordinator._initialized = False  # Reset so startup sync runs again.

    await coordinator.async_run_evaluation("restart")

    # Startup sync should have resolved TIMER → OFF (live state).
    assert coordinator._session.last is HomeOutput.OFF
    assert coordinator._last_record["reason"] == R_REACTIVATE_WAIT


async def test_timer_expiry_waits_for_next_evaluation(coord_factory) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(climate="cool", grid="100")
    coordinator._initialized = True
    coordinator._session.last = HomeOutput.TIMER
    coordinator._aircon_timer_finishes_at = dt_util.utcnow() - timedelta(milliseconds=20)
    assert coordinator._last_record == {}
    await coordinator.async_run_evaluation("poll")
    assert coordinator._last_record["trigger"] == "poll"
    assert coordinator.data.adjustment is HomeOutput.OFF
    await coordinator.async_shutdown()


async def test_external_climate_start_evaluates_immediately(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_BATTERY_POWER_ENTITY_ID, CONF_BATTERY_SOC_ENTITY_ID, ControlMode
    from custom_components.home_rules.rules import HomeOutput

    turned_off = async_mock_service(hass, "climate", "turn_off")
    hass.states.async_set("sensor.battery_power", "5000", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.battery_soc", "13", {"unit_of_measurement": "%"})
    coordinator = await coord_factory(
        generation="0",
        grid="0",
        options={
            CONF_BATTERY_POWER_ENTITY_ID: "sensor.battery_power",
            CONF_BATTERY_SOC_ENTITY_ID: "sensor.battery_soc",
        },
    )
    coordinator.only_cool_when_home = True
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("initial")

    hass.states.async_set("climate.test", "cool")
    await hass.async_block_till_done()

    assert coordinator._last_record["trigger"] == "climate"
    assert coordinator.data.adjustment is HomeOutput.TIMER
    assert coordinator.data.timer_finishes_at is not None
    assert not turned_off
    await coordinator.async_shutdown()


async def test_restart_first_eval_uses_live_state_when_no_stored_session(coord_factory) -> None:
    """First eval with no stored session initialises session.last from live entity state."""
    # High solar, hot, aircon is already cooling.
    coordinator = await coord_factory(climate="cool", generation="6000", temperature="27")
    # session.last starts as None (no stored state).
    coordinator._session.last = None
    coordinator._initialized = False

    await coordinator.async_run_evaluation("startup")

    # Session must be initialised from live state, not left as None.
    assert coordinator._session.last is not None


@pytest.mark.parametrize(("runtime_minutes", "expected_adjustment"), [(20, "Timer"), (61, "Off")])
async def test_first_manual_run_uses_climate_runtime(
    hass, coord_factory, freezer, runtime_minutes, expected_adjustment
) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_AIRCON_TIMER_DURATION, ControlMode
    from custom_components.home_rules.rules import HomeOutput

    turned_off = async_mock_service(hass, "climate", "turn_off")
    started_at = dt_util.utcnow()
    hass.states.async_set("climate.test", "cool")
    freezer.tick(timedelta(minutes=runtime_minutes))
    coordinator = await coord_factory(options={CONF_AIRCON_TIMER_DURATION: 60})
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)

    await coordinator.async_run_evaluation("startup")

    assert coordinator._aircon_timer_finishes_at == started_at + timedelta(minutes=60)
    assert coordinator.data.adjustment is HomeOutput(expected_adjustment)
    assert len(turned_off) == (expected_adjustment == "Off")


async def test_manual_runtime_deadline_survives_reload(hass, coord_factory, freezer) -> None:
    from datetime import timedelta

    from custom_components.home_rules.const import CONF_AIRCON_TIMER_DURATION, ControlMode
    from custom_components.home_rules.coordinator import HomeRulesCoordinator
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(climate="cool", options={CONF_AIRCON_TIMER_DURATION: 60})
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    deadline = coordinator._aircon_timer_finishes_at
    await coordinator.async_shutdown()
    freezer.tick(timedelta(minutes=20))

    restored = HomeRulesCoordinator(hass, coordinator.config_entry)
    try:
        await restored.async_initialize()
        await restored.async_run_evaluation("restart")
        assert restored._aircon_timer_finishes_at == deadline
        assert restored.data.adjustment is HomeOutput.NO_CHANGE
    finally:
        await restored.async_shutdown()


async def test_active_timer_migrates_to_evaluation_grid_without_shortening(hass, coord_factory) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    from custom_components.home_rules.const import CONF_AIRCON_TIMER_DURATION
    from custom_components.home_rules.coordinator import HomeRulesCoordinator
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(climate="cool", options={CONF_AIRCON_TIMER_DURATION: 60})
    coordinator._session.last = HomeOutput.TIMER
    poll_at = dt_util.utcnow() - timedelta(minutes=10)
    coordinator._recent.append({"trigger": "poll", "time": poll_at.isoformat(), "raw_generation": 0, "generation": 0})
    legacy_deadline = dt_util.utcnow() + timedelta(minutes=41, seconds=30)
    coordinator._aircon_timer_finishes_at = legacy_deadline
    await coordinator._save_state()
    await coordinator.async_shutdown()

    restored = HomeRulesCoordinator(hass, coordinator.config_entry)
    try:
        await restored.async_initialize()
        assert restored._aircon_timer_finishes_at == poll_at + timedelta(minutes=54)
        assert restored._aircon_timer_finishes_at > legacy_deadline
    finally:
        await restored.async_shutdown()


async def test_observed_off_state_discards_stale_run_start(hass, coord_factory, freezer) -> None:
    from datetime import timedelta

    from custom_components.home_rules.const import CONF_AIRCON_TIMER_DURATION, ControlMode
    from custom_components.home_rules.coordinator import HomeRulesCoordinator

    coordinator = await coord_factory(climate="cool", options={CONF_AIRCON_TIMER_DURATION: 60})
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    await coordinator.async_shutdown()
    freezer.tick(timedelta(minutes=10))
    hass.states.async_set("climate.test", "off")

    restored = HomeRulesCoordinator(hass, coordinator.config_entry)
    try:
        await restored.async_initialize()
        await restored.async_run_evaluation("restart")
        assert restored._aircon_run_started_at is None

        freezer.tick(timedelta(minutes=5))
        hass.states.async_set("climate.test", "cool")
        state = hass.states.get("climate.test")
        assert state is not None
        await hass.async_block_till_done()
        assert restored._aircon_timer_finishes_at == state.last_changed + timedelta(minutes=60)
    finally:
        await restored.async_shutdown()


async def test_missing_generation_telemetry_arms_overnight_timer(coord_factory) -> None:
    """With no live solar telemetry, a manually run aircon is capped by the overnight timer."""
    from custom_components.home_rules.const import ControlMode
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(generation="unknown", grid="unknown", climate="heat")
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("poll")

    assert coordinator._last_record["have_solar"] is False
    assert coordinator.data.solar_available is False
    assert coordinator.data.adjustment is HomeOutput.TIMER
    assert coordinator._aircon_timer_finishes_at is not None
    await coordinator.async_shutdown()


async def test_live_zero_generation_caps_manual_run(coord_factory) -> None:
    """A live 0 W reading (not 'unknown') is confirmed no-solar and caps a manual run."""
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(generation="0", grid="0", climate="heat")
    await coordinator.async_run_evaluation("poll")

    assert coordinator._last_record["have_solar"] is False
    assert coordinator.data.adjustment is HomeOutput.TIMER


async def test_restart_with_expired_timer_and_aircon_on_turns_off(hass, coord_factory, freezer) -> None:
    """M1: HA down when the cap elapsed, aircon still heating -> restart issues OFF, not a re-arm."""
    from datetime import timedelta

    from custom_components.home_rules.rules import HomeOutput

    hass.states.async_set("climate.test", "heat")
    freezer.tick(timedelta(minutes=61))
    coordinator = await coord_factory(climate="heat", generation="unknown", grid="unknown")
    coordinator._session.last = HomeOutput.TIMER
    coordinator._aircon_timer_finishes_at = None
    coordinator._initialized = False  # startup sync runs

    await coordinator.async_run_evaluation("restart")

    assert coordinator.data.adjustment is HomeOutput.OFF  # cap issues OFF instead of re-arming a fresh timer
    assert coordinator._last_record["reason"] == "Timer expired"


async def test_free_solar_cannot_override_timer_expiry(coord_factory) -> None:
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(generation="6000", grid="0", climate="cool")
    coordinator._session.last = HomeOutput.TIMER
    coordinator._aircon_timer_finishes_at = None  # cap elapsed
    coordinator._initialized = True
    coordinator._last_changed = "sentinel"

    await coordinator.async_run_evaluation("poll")

    assert coordinator.data.adjustment is HomeOutput.OFF
    assert coordinator._session.last is HomeOutput.OFF
    assert coordinator._last_changed != "sentinel"


async def test_restart_with_stored_elapsed_timer_issues_off_without_rescheduling(coord_factory) -> None:
    """M1/hardening: a cap that elapsed while HA was down issues OFF via the first eval and does not
    schedule a second, racing expiry callback that could re-arm."""
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(climate="heat", generation="unknown", grid="unknown")
    coordinator._session.last = HomeOutput.TIMER
    coordinator._aircon_timer_finishes_at = dt_util.utcnow() - timedelta(minutes=5)  # elapsed while HA was down

    coordinator._initialized = False  # startup sync runs on the first evaluation
    await coordinator.async_run_evaluation("restart")

    assert coordinator.data.adjustment is HomeOutput.OFF
    assert coordinator.data.timer_finishes_at is None


async def test_solar_only_cooling_stops_at_target_and_restarts_at_threshold(hass, coord_factory, freezer) -> None:
    from datetime import timedelta

    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import ControlMode
    from custom_components.home_rules.rules import R_BELOW_THRESHOLD, R_TARGET_REACHED, HomeOutput

    starts = async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    stops = async_mock_service(hass, "climate", "turn_off")
    coordinator = await coord_factory(generation="6000", temperature="24")
    coordinator.stop_at_comfort_temperature = True
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("poll")
    assert len(starts) == 1
    assert coordinator.data.auto_mode

    hass.states.async_set("climate.test", "cool")
    hass.states.async_set("sensor.temperature", "23", {"unit_of_measurement": "°C"})
    await coordinator.async_run_evaluation("poll")
    assert coordinator.data.adjustment is HomeOutput.NO_CHANGE
    assert not stops

    freezer.tick(timedelta(minutes=coordinator.parameters.reactivate_delay))
    hass.states.async_set("sensor.temperature", "22", {"unit_of_measurement": "°C"})
    await coordinator.async_run_evaluation("manual")
    assert len(stops) == 1
    assert coordinator._last_record["reason"] == R_TARGET_REACHED
    assert not coordinator.data.auto_mode
    assert coordinator.data.timer_finishes_at is None
    hass.states.async_set("climate.test", "off")
    await hass.async_block_till_done()
    hass.states.async_set("sensor.generation", "6000", {"unit_of_measurement": "W"})
    freezer.tick(timedelta(minutes=coordinator.parameters.reactivate_delay))
    hass.states.async_set("sensor.temperature", "23", {"unit_of_measurement": "°C"})
    await coordinator.async_run_evaluation("poll")
    assert coordinator._last_record["reason"] == R_BELOW_THRESHOLD
    assert len(starts) == 1

    hass.states.async_set("sensor.temperature", "24", {"unit_of_measurement": "°C"})
    await coordinator.async_run_evaluation("poll")
    assert len(starts) == 2
    assert coordinator.data.auto_mode


async def test_monitor_off_recommendation_does_not_create_manual_timer(coord_factory) -> None:
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(climate="dry", generation="0", temperature="22")
    coordinator.stop_at_comfort_temperature = True
    coordinator._auto_mode = True
    coordinator._session.last = HomeOutput.DRY
    protection_deadline = 9999999999.0
    coordinator._session.reactivate_at = protection_deadline

    await coordinator.async_run_evaluation("poll")
    await coordinator.async_run_evaluation("poll")

    assert coordinator.data.adjustment is HomeOutput.OFF
    assert coordinator.data.auto_mode
    assert coordinator.data.timer_finishes_at is None
    assert coordinator._session.reactivate_at == protection_deadline


async def test_solar_recovery_does_not_take_over_manual_cooling(hass, coord_factory, freezer) -> None:
    from datetime import timedelta

    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_SMOOTHING_WINDOW, ControlMode
    from custom_components.home_rules.rules import HomeOutput

    async_mock_service(hass, "climate", "set_hvac_mode")
    targets = async_mock_service(hass, "climate", "set_temperature")
    coordinator = await coord_factory(climate="dry", generation="0", options={CONF_SMOOTHING_WINDOW: 1})
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("poll")
    assert coordinator.data.adjustment is HomeOutput.TIMER
    deadline = coordinator.data.timer_finishes_at
    assert deadline is not None

    hass.states.async_set("sensor.generation", "6000", {"unit_of_measurement": "W"})
    await coordinator.async_run_evaluation("poll")
    assert coordinator.data.timer_finishes_at == deadline
    assert not coordinator.data.auto_mode
    assert not targets

    hass.states.async_set("climate.test", "off")
    await hass.async_block_till_done()
    assert coordinator.data.timer_finishes_at is None
    freezer.tick(timedelta(minutes=coordinator.parameters.reactivate_delay))
    await coordinator.async_run_evaluation("poll")
    automatic = coordinator.data
    assert automatic.adjustment is HomeOutput.COOL
    assert automatic.auto_mode
    assert automatic.timer_finishes_at is None
    assert targets[-1].data["temperature"] == coordinator.parameters.temperature_cool
    assert coordinator._session.solar_run_eligible
    stored = await coordinator._store.async_load()
    assert stored["auto_mode"]
    assert stored["aircon_timer_finishes_at"] is None


@pytest.mark.parametrize("unavailable_before_off", [False, True])
async def test_manual_off_cooldown_survives_extra_evaluations_and_reload(
    hass, coord_factory, freezer, unavailable_before_off
) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import ControlMode
    from custom_components.home_rules.coordinator import HomeRulesCoordinator
    from custom_components.home_rules.rules import R_REACTIVATE_WAIT

    starts = async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    coordinator = await coord_factory()
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("poll")
    hass.states.async_set("climate.test", "cool")
    await hass.async_block_till_done()
    if unavailable_before_off:
        hass.states.async_set("climate.test", "unavailable")
        await hass.async_block_till_done()
    hass.states.async_set("climate.test", "off")
    await hass.async_block_till_done()
    deadline = dt_util.utcnow().timestamp() + coordinator.parameters.reactivate_delay * 60

    hass.states.async_set("climate.test", "off", {"temperature": 22})
    for _ in range(10):
        await coordinator.async_run_evaluation("manual")
    assert coordinator._last_record["reason"] == R_REACTIVATE_WAIT
    assert coordinator._session.reactivate_at == deadline
    assert len(starts) == 1
    await coordinator.async_shutdown()

    hass.states.async_set("climate.test", "off")
    await hass.async_block_till_done()
    restored = HomeRulesCoordinator(hass, coordinator.config_entry)
    try:
        await restored.async_initialize()
        freezer.tick(timedelta(minutes=coordinator.parameters.reactivate_delay, seconds=-1))
        await restored.async_run_evaluation("restart")
        assert restored._last_record["reason"] == R_REACTIVATE_WAIT
        assert restored._session.reactivate_at == deadline
        assert len(starts) == 1
        freezer.tick(1)
        await restored.async_run_evaluation("poll")
        assert len(starts) == 2
    finally:
        await restored.async_shutdown()


async def test_solar_run_on_deadline_survives_reload_and_stops_at_expiry(hass, coord_factory, freezer) -> None:
    from datetime import timedelta

    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import (
        CONF_SMOOTHING_WINDOW,
        CONF_SOLAR_RUN_ON_MINUTES,
        ControlMode,
        PowerPolicy,
    )
    from custom_components.home_rules.coordinator import HomeRulesCoordinator
    from custom_components.home_rules.rules import R_PAID_POWER, R_RUN_ON_EXPIRED, HomeOutput

    async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    stops = async_mock_service(hass, "climate", "turn_off")
    coordinator = await coord_factory(options={CONF_SMOOTHING_WINDOW: 1, CONF_SOLAR_RUN_ON_MINUTES: 60})
    coordinator.power_policy = PowerPolicy.ALLOW_BATTERY_GRID
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("poll")
    hass.states.async_set("climate.test", "cool")
    await hass.async_block_till_done()
    hass.states.async_set("sensor.generation", "0", {"unit_of_measurement": "W"})
    await coordinator.async_run_evaluation("poll")
    lost_at = coordinator._session.solar_lost_at
    deadline = coordinator._session.solar_run_on_deadline(coordinator.parameters)
    assert coordinator._last_record["reason"] == R_PAID_POWER
    await coordinator.async_shutdown()

    freezer.tick(timedelta(minutes=20))
    restored = HomeRulesCoordinator(hass, coordinator.config_entry)
    try:
        await restored.async_initialize()
        for _ in range(5):
            await restored.async_run_evaluation("manual")
        assert restored._session.solar_lost_at == lost_at
        assert restored._session.solar_run_on_deadline(restored.parameters) == deadline
        assert not stops
        freezer.tick(
            timedelta(
                minutes=40, seconds=restored.parameters.grid_usage_delay * restored.parameters.evaluation_interval
            )
        )
        await restored.async_run_evaluation("poll")
        assert restored._last_record["reason"] == R_RUN_ON_EXPIRED
        assert restored.data.adjustment is HomeOutput.OFF
        assert len(stops) == 1
    finally:
        await restored.async_shutdown()


async def test_solar_run_on_expiry_waits_for_next_poll(hass, coord_factory) -> None:
    import asyncio

    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import (
        CONF_GRID_USAGE_DELAY,
        CONF_SMOOTHING_WINDOW,
        CONF_SOLAR_RUN_ON_MINUTES,
        ControlMode,
        PowerPolicy,
    )
    from custom_components.home_rules.rules import R_PAID_POWER, R_RUN_ON_EXPIRED

    async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    stops = async_mock_service(hass, "climate", "turn_off")
    coordinator = await coord_factory(
        options={CONF_GRID_USAGE_DELAY: 0, CONF_SMOOTHING_WINDOW: 1, CONF_SOLAR_RUN_ON_MINUTES: 0.001}
    )
    coordinator.power_policy = PowerPolicy.ALLOW_BATTERY_GRID
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("poll")
    hass.states.async_set("climate.test", "cool")
    await hass.async_block_till_done()
    coordinator._session.reactivate_at = 0
    hass.states.async_set("sensor.generation", "0", {"unit_of_measurement": "W"})
    await coordinator.async_run_evaluation("poll")
    await asyncio.sleep(0.15)
    assert coordinator._last_record["reason"] == R_PAID_POWER
    await coordinator.async_run_evaluation("poll")
    assert coordinator._last_record["trigger"] == "poll"
    assert coordinator._last_record["reason"] == R_RUN_ON_EXPIRED
    assert len(stops) == 1
