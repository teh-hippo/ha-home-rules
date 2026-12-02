"""Coordinator lifecycle, power policy, smoothing, battery, and forecast tests."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import SupportsResponse

from custom_components.home_rules.const import CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID, ControlMode, PowerPolicy
from custom_components.home_rules.rules import (
    R_BATTERY_ENGAGED,
    R_BATTERY_TOLERATED,
    R_PAID_POWER,
    R_SOLAR_RECOVERY_UNLIKELY,
    AirconMode,
    CachedState,
    HomeInput,
    HomeOutput,
    RuleParameters,
    adjust,
)


async def test_kw_generation_normalised_to_watts(hass, coord_factory) -> None:
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory()
    hass.states.async_set("sensor.generation", "6", {"unit_of_measurement": "kW"})
    await coordinator.async_run_evaluation("test")
    assert coordinator.data.adjustment is HomeOutput.COOL
    assert coordinator._last_record["generation"] == pytest.approx(6000.0)


async def test_fahrenheit_temperature_normalised_to_celsius(hass, coord_factory) -> None:
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory()
    hass.states.async_set("sensor.temperature", "77", {"unit_of_measurement": "°F"})
    await coordinator.async_run_evaluation("test")
    assert coordinator.data.adjustment is HomeOutput.COOL
    assert coordinator._last_record["temperature"] == pytest.approx(25.0, abs=0.1)


async def test_restart_timer_still_active_preserves_timer_state(coord_factory) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(climate="cool", generation="0")
    coordinator._aircon_timer_finishes_at = dt_util.utcnow() + timedelta(minutes=2)
    coordinator._session.last = HomeOutput.TIMER
    coordinator._initialized = False
    await coordinator.async_run_evaluation("restart")
    assert coordinator.data.adjustment is HomeOutput.NO_CHANGE
    assert coordinator._session.last is HomeOutput.TIMER


async def test_restart_with_stale_timer_state_syncs_to_live(hass, coord_factory) -> None:
    from custom_components.home_rules.rules import R_REACTIVATE_WAIT, HomeOutput

    coordinator = await coord_factory(climate="off", generation="6000")
    coordinator._session.last = HomeOutput.TIMER
    coordinator._initialized = False
    await coordinator.async_run_evaluation("restart")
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


async def test_restart_first_eval_uses_live_state_when_no_stored_session(coord_factory) -> None:
    coordinator = await coord_factory(climate="cool", generation="6000", temperature="27")
    coordinator._session.last = None
    coordinator._initialized = False
    await coordinator.async_run_evaluation("startup")
    assert coordinator._session.last is not None


@pytest.mark.parametrize(("runtime_minutes", "expected_adjustment"), [(20, "Timer"), (61, "Off")])
async def test_first_manual_run_uses_climate_runtime(hass, coord_factory, freezer, runtime_minutes, expected_adjustment) -> None:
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
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(generation="0", grid="0", climate="heat")
    await coordinator.async_run_evaluation("poll")
    assert coordinator._last_record["have_solar"] is False
    assert coordinator.data.adjustment is HomeOutput.TIMER


async def test_restart_with_expired_timer_and_aircon_on_turns_off(hass, coord_factory, freezer) -> None:
    from datetime import timedelta

    from custom_components.home_rules.rules import HomeOutput

    hass.states.async_set("climate.test", "heat")
    freezer.tick(timedelta(minutes=61))
    coordinator = await coord_factory(climate="heat", generation="unknown", grid="unknown")
    coordinator._session.last = HomeOutput.TIMER
    coordinator._aircon_timer_finishes_at = None
    coordinator._initialized = False
    await coordinator.async_run_evaluation("restart")
    assert coordinator.data.adjustment is HomeOutput.OFF
    assert coordinator._last_record["reason"] == "Timer expired"


async def test_free_solar_cannot_override_timer_expiry(coord_factory) -> None:
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(generation="6000", grid="0", climate="cool")
    coordinator._session.last = HomeOutput.TIMER
    coordinator._aircon_timer_finishes_at = None
    coordinator._initialized = True
    coordinator._last_changed = "sentinel"
    await coordinator.async_run_evaluation("poll")
    assert coordinator.data.adjustment is HomeOutput.OFF
    assert coordinator._session.last is HomeOutput.OFF
    assert coordinator._last_changed != "sentinel"


async def test_restart_with_stored_elapsed_timer_issues_off_without_rescheduling(coord_factory) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(climate="heat", generation="unknown", grid="unknown")
    coordinator._session.last = HomeOutput.TIMER
    coordinator._aircon_timer_finishes_at = dt_util.utcnow() - timedelta(minutes=5)
    coordinator._initialized = False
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
    assert coordinator.data.auto_mode
    assert coordinator.data.timer_finishes_at is None
    hass.states.async_set("climate.test", "off")
    await hass.async_block_till_done()
    assert not coordinator.data.auto_mode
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
async def test_manual_off_cooldown_survives_extra_evaluations_and_reload(hass, coord_factory, freezer, unavailable_before_off) -> None:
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

    from custom_components.home_rules.const import CONF_SMOOTHING_WINDOW, CONF_SOLAR_RUN_ON_MINUTES, ControlMode, PowerPolicy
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
        freezer.tick(timedelta(minutes=40, seconds=restored.parameters.grid_usage_delay * restored.parameters.evaluation_interval))
        await restored.async_run_evaluation("poll")
        assert restored._last_record["reason"] == R_RUN_ON_EXPIRED
        assert restored.data.adjustment is HomeOutput.OFF
        assert len(stops) == 1
    finally:
        await restored.async_shutdown()


async def test_solar_run_on_expiry_waits_for_next_poll(hass, coord_factory) -> None:
    import asyncio

    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_GRID_USAGE_DELAY, CONF_SMOOTHING_WINDOW, CONF_SOLAR_RUN_ON_MINUTES, ControlMode, PowerPolicy
    from custom_components.home_rules.rules import R_PAID_POWER, R_RUN_ON_EXPIRED

    async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    stops = async_mock_service(hass, "climate", "turn_off")
    coordinator = await coord_factory(options={CONF_GRID_USAGE_DELAY: 0, CONF_SMOOTHING_WINDOW: 1, CONF_SOLAR_RUN_ON_MINUTES: 0.001})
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


async def test_execute_adjustment_updates_virtual_climate(hass, coord_factory, virtual_climates) -> None:
    from custom_components.home_rules.const import ControlMode

    climate, other_climate = await virtual_climates("Integration Test AC", "Other Test AC", target_temperature=26)
    coordinator = await coord_factory(climate_entity=climate.entity_id)
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("manual")
    state = hass.states.get(climate.entity_id)
    assert state is not None
    assert state.state == "cool"
    assert state.attributes["temperature"] == coordinator.parameters.temperature_cool
    other_state = hass.states.get(other_climate.entity_id)
    assert other_state is not None
    assert other_state.state == "off"
    assert other_state.attributes["temperature"] == 26


async def test_stale_auto_mode_self_heals_for_heat(hass, coord_factory) -> None:
    from custom_components.home_rules.const import ControlMode
    from custom_components.home_rules.rules import HomeOutput

    commanded: list[str] = []

    async def record(call) -> None:
        commanded.append(call.data.get("hvac_mode", call.service))

    hass.services.async_register("climate", "set_hvac_mode", record)
    hass.services.async_register("climate", "set_temperature", record)
    hass.services.async_register("climate", "turn_off", record)
    coordinator = await coord_factory(climate="heat", generation="6000", grid="0")
    coordinator._auto_mode = True
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("manual")
    assert coordinator._auto_mode is False
    assert coordinator.data.adjustment is HomeOutput.TIMER
    assert "cool" not in commanded


async def test_manual_timer_expires_after_mode_change_and_can_start_again(hass, coord_factory, virtual_climates, freezer) -> None:
    from datetime import timedelta

    from homeassistant.components.climate import HVACMode
    from homeassistant.util import dt as dt_util

    from custom_components.home_rules.const import CONF_AIRCON_TIMER_DURATION, ControlMode
    from custom_components.home_rules.rules import R_TIMER_EXPIRED

    (climate,) = await virtual_climates()
    coordinator = await coord_factory(climate_entity=climate.entity_id, generation="0", options={CONF_AIRCON_TIMER_DURATION: 2})
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    for _ in range(5):
        started = dt_util.utcnow()
        await hass.services.async_call("climate", "set_hvac_mode", {"entity_id": climate.entity_id, "hvac_mode": HVACMode.COOL}, blocking=True)
        await hass.async_block_till_done()
        deadline = coordinator.data.timer_finishes_at
        assert deadline is not None
        assert deadline >= started + timedelta(minutes=2)
        assert deadline < started + timedelta(minutes=5)
        freezer.tick(timedelta(minutes=1))
        await hass.services.async_call("climate", "set_temperature", {"entity_id": climate.entity_id, "hvac_mode": HVACMode.DRY, "temperature": 25}, blocking=True)
        await hass.async_block_till_done()
        assert coordinator.data.timer_finishes_at == deadline
        remaining = max(0.0, coordinator._session.reactivate_at - dt_util.utcnow().timestamp(), (deadline - dt_util.utcnow()).total_seconds())
        freezer.tick(timedelta(seconds=remaining))
        await coordinator.async_run_evaluation("poll")
        await hass.async_block_till_done()
        assert coordinator.last_evaluation["reason"] == R_TIMER_EXPIRED
        assert coordinator.data.timer_finishes_at is None
        assert hass.states.get(climate.entity_id).state == HVACMode.OFF


@pytest.mark.parametrize("fail", [False, True])
async def test_expired_timer_retries_if_off_not_observed(hass, hass_storage, coord_factory, freezer, fail) -> None:
    from datetime import timedelta

    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers.update_coordinator import UpdateFailed
    from homeassistant.util import dt as dt_util

    from custom_components.home_rules.const import CONF_AIRCON_TIMER_DURATION, DOMAIN, ControlMode
    from custom_components.home_rules.rules import R_TIMER_EXPIRED

    attempts = 0

    async def turn_off(call) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            hass.states.async_set(call.data["entity_id"], "off")
        elif fail:
            raise HomeAssistantError("Turn-off failed")

    hass.services.async_register("climate", "turn_off", turn_off)
    coordinator = await coord_factory(climate="cool", options={CONF_AIRCON_TIMER_DURATION: 2})
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    freezer.tick(timedelta(minutes=2))
    freezer.tick(timedelta(seconds=max(0.0, coordinator._session.reactivate_at - dt_util.utcnow().timestamp())))
    previous_reactivate_at = coordinator._session.reactivate_at
    if fail:
        with pytest.raises(UpdateFailed) as err:
            await coordinator.async_run_evaluation("poll")
        assert str(err.value.__cause__) == "Turn-off failed"
        stored = hass_storage[f"{DOMAIN}_{coordinator.config_entry.entry_id}"]["data"]
        assert stored["session"]["reactivate_at"] == previous_reactivate_at
        assert stored["stop_intent"] is None
    else:
        await coordinator.async_run_evaluation("poll")
    await coordinator.async_run_evaluation("poll")
    await hass.async_block_till_done()
    assert attempts == 2
    assert coordinator.last_evaluation["reason"] == R_TIMER_EXPIRED
    assert coordinator.data.timer_finishes_at is None
    assert hass.states.get("climate.test").state == "off"


async def test_automatic_mode_change_becomes_manual_without_restarting_timer(hass, coord_factory, virtual_climates, freezer) -> None:
    from datetime import timedelta

    from homeassistant.components.climate import HVACMode
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_AIRCON_TIMER_DURATION, CONF_FULL_STATUS_NOTIFICATION_SERVICES, NOTIFICATION_TAG_TIMER, ControlMode
    from custom_components.home_rules.rules import HomeOutput

    notifications = async_mock_service(hass, "notify", "mobile_app_test")
    (climate,) = await virtual_climates()
    coordinator = await coord_factory(
        climate_entity=climate.entity_id, options={CONF_AIRCON_TIMER_DURATION: 60, CONF_FULL_STATUS_NOTIFICATION_SERVICES: ["notify.mobile_app_test"]}
    )
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    started_at = coordinator._aircon_run_started_at
    assert started_at is not None
    freezer.tick(timedelta(minutes=40))
    await hass.services.async_call("climate", "set_hvac_mode", {"entity_id": climate.entity_id, "hvac_mode": HVACMode.DRY}, blocking=True)
    await hass.async_block_till_done()
    assert not coordinator.data.auto_mode
    assert coordinator.data.mode is HomeOutput.TIMER
    assert coordinator.data.timer_finishes_at == started_at + timedelta(minutes=60)
    assert len([call for call in notifications if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER and call.data.get("data", {}).get("live_update") is True]) == 2


async def test_temporary_automatic_setpoint_changes_current_run_only(hass, coord_factory, virtual_climates, freezer) -> None:
    from datetime import timedelta

    from homeassistant.components.climate import HVACMode

    from custom_components.home_rules.const import ControlMode
    from custom_components.home_rules.rules import R_TARGET_REACHED

    (climate,) = await virtual_climates()
    coordinator = await coord_factory(climate_entity=climate.entity_id)
    coordinator.stop_at_comfort_temperature = True
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    freezer.tick(timedelta(minutes=coordinator.parameters.reactivate_delay))
    await hass.services.async_call("climate", "set_temperature", {"entity_id": climate.entity_id, "hvac_mode": HVACMode.COOL, "temperature": 23}, blocking=True)
    await hass.async_block_till_done()
    hass.states.async_set("sensor.temperature", "23", {"unit_of_measurement": "°C"})
    await coordinator.async_run_evaluation("poll")
    await hass.async_block_till_done()
    assert coordinator.last_evaluation["reason"] == R_TARGET_REACHED
    assert coordinator.parameters.temperature_cool == 22
    assert hass.states.get(climate.entity_id).state == HVACMode.OFF


async def test_manual_evaluation_reports_runtime_issue(hass, coord_factory) -> None:
    from homeassistant.helpers import issue_registry as ir
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.home_rules.const import DOMAIN, ISSUE_RUNTIME

    coordinator = await coord_factory()
    with patch.object(coordinator, "_evaluate", AsyncMock(side_effect=ValueError("broken input"))):
        with pytest.raises(UpdateFailed):
            await coordinator.async_run_evaluation("manual")
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"{coordinator.config_entry.entry_id}_{ISSUE_RUNTIME}")


async def test_climate_mode_change_evaluates_immediately(hass, coord_factory) -> None:
    coordinator = await coord_factory()
    await coordinator.async_run_evaluation("initial")
    hass.states.async_set("climate.test", "cool", {"temperature": 22})
    await hass.async_block_till_done()
    assert coordinator._last_record["trigger"] == "climate"


async def test_adjustment_failure_budget_prevents_extra_service_calls(hass, coord_factory) -> None:
    from homeassistant.helpers.update_coordinator import UpdateFailed
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import ControlMode
    from custom_components.home_rules.rules import ALLOWED_FAILURES

    hvac_modes = async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    coordinator = await coord_factory()
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("poll")
    for _ in range(ALLOWED_FAILURES):
        await coordinator.async_run_evaluation("poll")
    with pytest.raises(UpdateFailed):
        await coordinator.async_run_evaluation("poll")
    assert len(hvac_modes) == ALLOWED_FAILURES + 1


async def test_evaluation_fires_ha_event(hass, coord_factory) -> None:
    from custom_components.home_rules.const import EVENT_EVALUATION

    events: list[Any] = []
    hass.bus.async_listen(EVENT_EVALUATION, lambda e: events.append(e))
    coordinator = await coord_factory()
    await coordinator.async_run_evaluation("characterization")
    await hass.async_block_till_done()
    assert len(events) == 1
    assert events[0].data["trigger"] == "characterization"


async def test_user_setpoint_stays_automatic_across_reload(hass, coord_factory, monkeypatch) -> None:
    from datetime import datetime, timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import ControlMode, PowerPolicy
    from custom_components.home_rules.coordinator import HomeRulesCoordinator

    async_mock_service(hass, "climate", "set_hvac_mode")
    targets = async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "turn_off")
    now = datetime.fromisoformat("2026-11-13T15:00:00+11:00")
    monkeypatch.setattr(dt_util, "now", lambda *a, **kw: now)
    coordinator = await coord_factory(temperature="25")
    coordinator.power_policy = PowerPolicy.ALLOW_BATTERY_GRID
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("poll")
    hass.states.async_set("climate.test", "cool", {"temperature": 20})
    await hass.async_block_till_done()
    hass.states.async_set("climate.test", "cool", {"temperature": 19})
    await coordinator.async_run_evaluation("poll")
    assert len(targets) == 1
    assert coordinator.data.auto_mode
    assert coordinator.data.timer_finishes_at is None
    assert coordinator.parameters.temperature_cool == 22
    await coordinator.async_shutdown()
    restored = HomeRulesCoordinator(hass, coordinator.config_entry)
    try:
        await restored.async_initialize()
        await restored.async_run_evaluation("restart")
        assert len(targets) == 1
        assert restored.data.auto_mode
        assert restored._last_record["target_temperature"] == 19
        hass.states.async_set("climate.test", "off")
        await hass.async_block_till_done()
        utc_now = dt_util.utcnow() + timedelta(minutes=restored.parameters.reactivate_delay)
        monkeypatch.setattr(dt_util, "utcnow", lambda: utc_now)
        await restored.async_run_evaluation("poll")
        assert targets[-1].data["temperature"] == 22
        assert restored._adjusted_setpoint is None
    finally:
        await restored.async_shutdown()


async def test_dry_run_does_not_fail_on_repeated_adjustments(hass, coord_factory) -> None:
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory()
    for _ in range(10):
        await coordinator.async_run_evaluation("poll")
        assert coordinator.data.adjustment is HomeOutput.COOL


async def test_monitor_timer_runs_for_configured_duration_without_climate_calls(coord_factory) -> None:
    from datetime import timedelta
    from unittest.mock import AsyncMock, patch

    from homeassistant.util import dt as dt_util

    from custom_components.home_rules.const import CONF_AIRCON_TIMER_DURATION
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(climate="cool", grid="100", options={CONF_AIRCON_TIMER_DURATION: 90})
    now = dt_util.utcnow()
    climate_state = coordinator.hass.states.get("climate.test")
    assert climate_state is not None
    started_at = climate_state.last_changed
    with (
        patch.object(coordinator, "_call_service", new_callable=AsyncMock) as call_service,
        patch("custom_components.home_rules.coordinator.dt_util.utcnow", return_value=now) as utcnow,
    ):
        await coordinator.async_run_evaluation("poll")
        initial = coordinator.data
        deadline = initial.timer_finishes_at
        assert initial.adjustment is HomeOutput.TIMER
        assert deadline == started_at + timedelta(minutes=90)
        for minutes in (5, 60, 89):
            utcnow.return_value = now + timedelta(minutes=minutes)
            await coordinator.async_run_evaluation("poll")
            current = coordinator.data
            assert current.adjustment is HomeOutput.NO_CHANGE
            assert current.mode is HomeOutput.TIMER
            assert current.timer_finishes_at == deadline
        utcnow.return_value = now + timedelta(minutes=90)
        await coordinator.async_run_evaluation("timer_expired")
        expired = coordinator.data
        assert expired.adjustment is HomeOutput.OFF
        assert coordinator._last_record["reason"] == "Timer expired"
        assert expired.timer_finishes_at is None
        call_service.assert_not_awaited()


async def test_monitor_timer_preserves_deadline_when_enabling_solar_cooling(coord_factory) -> None:
    from unittest.mock import AsyncMock, patch

    from custom_components.home_rules.const import ControlMode
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(climate="cool", grid="100")
    with patch.object(coordinator, "_call_service", new_callable=AsyncMock) as call_service:
        await coordinator.async_run_evaluation("poll")
        deadline = coordinator.data.timer_finishes_at
        assert deadline is not None
        await coordinator.async_set_mode(ControlMode.AUTOMATIC)
        await coordinator.async_run_evaluation("poll")
        assert coordinator.data.mode is HomeOutput.TIMER
        assert coordinator.data.adjustment is HomeOutput.NO_CHANGE
        assert coordinator.data.timer_finishes_at == deadline
        call_service.assert_not_awaited()


_BATTERY_PARAMS = RuleParameters(5500, 3500, 24, 65, True, 2, 2, 22)


def _battery_home(mode: AirconMode, **kw) -> HomeInput:
    base = dict(
        aircon_mode=mode,
        have_solar=True,
        generation=6000,
        grid_usage=0,
        timer=False,
        temperature=26,
        humidity=50,
        auto=mode is not AirconMode.OFF,
        allow_paid_power=False,
        enabled=True,
        cooling_enabled=True,
    )
    return HomeInput(**{**base, **kw})


async def test_battery_discharge_reported_separately_from_grid(coord_factory, hass) -> None:
    pytest.importorskip("pytest_homeassistant")
    from custom_components.home_rules.const import CONF_BATTERY_POWER_ENTITY_ID

    hass.states.async_set("sensor.batt", "1100", {"unit_of_measurement": "W"})
    coordinator = await coord_factory(options={CONF_BATTERY_POWER_ENTITY_ID: "sensor.batt", "battery_discharge_tolerance": 50})
    home, _ = coordinator._inputs.build()
    assert home.grid_usage == 0.0 and home.battery_discharge == 1000.0


@pytest.mark.parametrize("mode", [AirconMode.COOL, AirconMode.DRY])
def test_solar_cooling_stops_when_battery_engaged(mode: AirconMode) -> None:
    state = CachedState()
    result = adjust(_BATTERY_PARAMS, _battery_home(mode, battery_discharge=300), state)
    assert result.output is HomeOutput.NO_CHANGE and result.reason == R_BATTERY_TOLERATED
    result = adjust(_BATTERY_PARAMS, _battery_home(mode, battery_discharge=300), state)
    assert result.output is HomeOutput.OFF and result.reason == R_BATTERY_ENGAGED and (state.reactivate_at == 120)


async def test_manual_battery_run_preserves_active_timer(coord_factory, hass) -> None:
    pytest.importorskip("pytest_homeassistant")
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    from custom_components.home_rules.const import CONF_BATTERY_POWER_ENTITY_ID, ControlMode

    turned_off: list[str] = []

    async def record(call) -> None:
        turned_off.append(call.data["entity_id"])

    hass.services.async_register("climate", "turn_off", record)
    hass.states.async_set("sensor.batt", "1627", {"unit_of_measurement": "W"})
    coordinator = await coord_factory(climate="cool", generation="4317", temperature="22.1", humidity="56", options={CONF_BATTERY_POWER_ENTITY_ID: "sensor.batt"})
    coordinator._session.last = HomeOutput.TIMER
    deadline = dt_util.utcnow() + timedelta(minutes=2)
    coordinator._aircon_timer_finishes_at = deadline
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("poll")
    assert coordinator.data.adjustment is HomeOutput.NO_CHANGE
    assert coordinator._auto_mode is False
    assert not turned_off
    assert coordinator.data.timer_finishes_at == deadline


@pytest.mark.parametrize(
    ("initial_occupancy", "battery_power", "soc", "grid", "stops"),
    [
        ("1", "-0.5", "47", "0", True),
        ("0", "-0.5", "47", "0", False),
        ("1", "0.5", "47", "0", False),
        ("1", "-0.05", "47", "0", False),
        ("1", "-0.5", "100", "0", False),
        ("1", "-0.5", "47", "unavailable", False),
    ],
)
async def test_manual_run_yields_to_solar_charging_only_after_departure(hass, coord_factory, initial_occupancy, battery_power, soc, grid, stops) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_BATTERY_POWER_ENTITY_ID, CONF_BATTERY_SOC_ENTITY_ID, ControlMode
    from custom_components.home_rules.rules import R_MANUAL_SOLAR_CHARGING

    off_calls = async_mock_service(hass, "climate", "turn_off")
    hass.states.async_set("zone.home", initial_occupancy)
    hass.states.async_set("sensor.battery_power", battery_power, {"unit_of_measurement": "kW"})
    hass.states.async_set("sensor.battery_soc", soc, {"unit_of_measurement": "%"})
    coordinator = await coord_factory(climate="cool", grid=grid, options={CONF_BATTERY_POWER_ENTITY_ID: "sensor.battery_power", CONF_BATTERY_SOC_ENTITY_ID: "sensor.battery_soc"})
    await coordinator.async_set_control("only_cool_when_home", True)
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("poll")
    deadline = coordinator.data.timer_finishes_at
    assert deadline is not None
    assert not off_calls
    hass.states.async_set("zone.home", "0")
    await coordinator.async_run_evaluation("poll")
    assert bool(off_calls) is stops
    if stops:
        assert coordinator.last_evaluation["reason"] == R_MANUAL_SOLAR_CHARGING
    else:
        assert coordinator.data.timer_finishes_at == deadline


async def test_configured_person_departure_waits_for_confirmation(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import (
        CONF_BATTERY_POWER_ENTITY_ID,
        CONF_BATTERY_SOC_ENTITY_ID,
        CONF_OCCUPANCY_ENTITY_ID,
        ControlMode,
    )

    off_calls = async_mock_service(hass, "climate", "turn_off")
    hass.states.async_set("person.camille", "home")
    hass.states.async_set("sensor.battery_power", "-0.5", {"unit_of_measurement": "kW"})
    hass.states.async_set("sensor.battery_soc", "47", {"unit_of_measurement": "%"})
    coordinator = await coord_factory(
        climate="cool",
        options={
            CONF_OCCUPANCY_ENTITY_ID: "person.camille",
            CONF_BATTERY_POWER_ENTITY_ID: "sensor.battery_power",
            CONF_BATTERY_SOC_ENTITY_ID: "sensor.battery_soc",
        },
    )
    await coordinator.async_set_control("only_cool_when_home", True)
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    hass.states.async_set("person.camille", "not_home")
    await hass.async_block_till_done()
    assert off_calls == []


@pytest.mark.parametrize(("grid", "invert", "expected"), [("-500", True, 500.0), ("500", True, 0.0), ("500", False, 500.0)])
async def test_grid_invert(coord_factory, grid: str, invert: bool, expected: float) -> None:
    from custom_components.home_rules.const import CONF_GRID_INVERT

    coordinator = await coord_factory(generation="6000", grid=grid, options={CONF_GRID_INVERT: invert})
    await coordinator.async_run_evaluation("manual")
    assert coordinator._last_record["grid_usage"] == expected


async def test_unavailable_generation_does_not_fail_evaluation(hass, coord_factory) -> None:
    from homeassistant.helpers import issue_registry as ir

    coordinator = await coord_factory(generation="unavailable")
    await coordinator.async_run_evaluation("poll")
    registry = ir.async_get(hass)
    assert registry.async_get_issue("home_rules", f"{coordinator.config_entry.entry_id}_entity_unavailable") is None


async def test_unknown_power_sensors_do_not_raise_repairs_issue(hass, coord_factory) -> None:
    from homeassistant.helpers import issue_registry as ir

    coordinator = await coord_factory(generation="unknown", grid="unknown")
    await coordinator.async_run_evaluation("poll")
    registry = ir.async_get(hass)
    assert registry.async_get_issue("home_rules", f"{coordinator.config_entry.entry_id}_entity_unavailable") is None


async def test_required_entity_unavailable_during_startup_is_wrapped_without_runtime_issue(hass, coord_factory) -> None:
    from homeassistant.helpers import issue_registry as ir
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.home_rules.const import DOMAIN, ISSUE_RUNTIME

    coordinator = await coord_factory(climate="unavailable")
    with pytest.raises(UpdateFailed, match="Required entity not yet available: climate.test"):
        await coordinator._async_update_data()
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, f"{coordinator.config_entry.entry_id}_{ISSUE_RUNTIME}") is None


async def test_unavailable_temperature_is_not_synthesised(coord_factory) -> None:
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(temperature="unavailable")
    await coordinator.async_run_evaluation("poll")
    assert coordinator.data.adjustment is HomeOutput.NO_CHANGE
    assert coordinator._last_record["temperature"] is None
    assert coordinator._last_record["temperature_available"] is False


async def test_unavailable_humidity_is_not_synthesised(coord_factory) -> None:
    from custom_components.home_rules.rules import R_HUMIDITY_UNAVAILABLE, HomeOutput

    coordinator = await coord_factory(humidity="unavailable")
    await coordinator.async_run_evaluation("poll")
    assert coordinator.data.adjustment is HomeOutput.COOL
    assert coordinator._last_record["humidity"] is None
    coordinator = await coord_factory(generation="3500", humidity="unavailable")
    await coordinator.async_run_evaluation("poll")
    assert coordinator.data.adjustment is HomeOutput.NO_CHANGE
    assert coordinator._last_record["reason"] == R_HUMIDITY_UNAVAILABLE


@pytest.mark.parametrize("temperature", ["unknown", "unavailable", "nan"])
async def test_missing_temperature_does_not_stop_boost_at_synthetic_target(hass, coord_factory, freezer, temperature) -> None:
    from datetime import timedelta

    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_TEMPERATURE_COOL, CONF_TEMPERATURE_THRESHOLD, ControlMode
    from custom_components.home_rules.rules import R_TEMPERATURE_UNAVAILABLE, HomeOutput

    async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    stops = async_mock_service(hass, "climate", "turn_off")
    coordinator = await coord_factory(temperature="25", options={CONF_TEMPERATURE_THRESHOLD: 24, CONF_TEMPERATURE_COOL: 23.95})
    from custom_components.home_rules.const import PowerPolicy

    coordinator.power_policy = PowerPolicy.ALLOW_BATTERY_GRID
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("initial")
    hass.states.async_set("climate.test", "cool")
    hass.states.async_set("sensor.temperature", temperature, {"unit_of_measurement": "°C"})
    await coordinator.async_run_evaluation("poll")
    assert coordinator.data.adjustment is HomeOutput.NO_CHANGE
    assert coordinator._last_record["reason"] == R_TEMPERATURE_UNAVAILABLE
    assert not stops
    hass.states.async_set("climate.test", "off")
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=coordinator.parameters.reactivate_delay))
    await coordinator.async_run_evaluation("poll")
    assert coordinator.data.adjustment is HomeOutput.NO_CHANGE
    assert coordinator._last_record["reason"] == R_TEMPERATURE_UNAVAILABLE


async def test_smoothed_gen_prevents_transient_activation(hass, coord_factory) -> None:
    from custom_components.home_rules.const import CONF_SMOOTHING_WINDOW
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(generation="1000", grid="0", humidity="70", options={CONF_SMOOTHING_WINDOW: 3})
    await coordinator.async_run_evaluation("poll")
    hass.states.async_set("sensor.generation", "1000", {"unit_of_measurement": "W"})
    await coordinator.async_run_evaluation("poll")
    hass.states.async_set("sensor.generation", "4000", {"unit_of_measurement": "W"})
    await coordinator.async_run_evaluation("poll")
    assert coordinator.data.adjustment is HomeOutput.NO_CHANGE
    assert coordinator._last_record["raw_generation"] == 4000.0
    assert coordinator._last_record["smoothed_generation"] < 3500


async def test_sustained_generation_activates_normally(hass, coord_factory) -> None:
    from custom_components.home_rules.const import CONF_SMOOTHING_WINDOW
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(generation="4000", grid="0", humidity="70", options={CONF_SMOOTHING_WINDOW: 3})
    await coordinator.async_run_evaluation("poll")
    assert coordinator.data.adjustment is HomeOutput.DRY


async def test_oscillation_dampened_at_cool_threshold(hass, coord_factory) -> None:
    from custom_components.home_rules.const import CONF_SMOOTHING_WINDOW

    coordinator = await coord_factory(generation="6000", grid="0", humidity="40", options={CONF_SMOOTHING_WINDOW: 3})
    await coordinator.async_run_evaluation("poll")
    assert coordinator._last_record["adjustment"] == "Cool"
    hass.states.async_set("climate.test", "cool")
    hass.states.async_set("sensor.generation", "6000", {"unit_of_measurement": "W"})
    await coordinator.async_run_evaluation("poll")
    hass.states.async_set("sensor.generation", "5000", {"unit_of_measurement": "W"})
    await coordinator.async_run_evaluation("poll")
    assert coordinator._last_record["adjustment"] == "No Change"
    assert coordinator._last_record["smoothed_generation"] > 5500


async def test_only_smoothing_window_is_persisted(hass_storage, coord_factory) -> None:
    from custom_components.home_rules.const import CONF_SMOOTHING_WINDOW, DOMAIN

    coordinator = await coord_factory(options={CONF_SMOOTHING_WINDOW: 3})
    for _ in range(5):
        await coordinator.async_run_evaluation("poll")
    stored = hass_storage[f"{DOMAIN}_{coordinator.config_entry.entry_id}"]["data"]
    assert len(stored["recent_evaluations"]) == 3
    assert len(coordinator.recent_evaluations) == 5


def _recovery_params() -> RuleParameters:
    return RuleParameters(5500, 3500, 24, 65, True, 2, 6, 22, solar_run_on_minutes=60, evaluation_interval=180)


def _recovery_running(**changes: object) -> HomeInput:
    values = {
        "aircon_mode": AirconMode.COOL,
        "have_solar": False,
        "generation": 0,
        "grid_usage": 500,
        "timer": False,
        "temperature": 23,
        "humidity": 50,
        "auto": True,
        "allow_paid_power": True,
        "enabled": True,
        "cooling_enabled": True,
        "now": 500,
    }
    return HomeInput(**values | changes)


def test_run_on_stops_after_tolerance_when_recovery_is_not_forecast() -> None:
    params = _recovery_params()
    state = CachedState(last=HomeOutput.COOL, solar_run_eligible=True, solar_lost_at=0)
    result = adjust(params, _recovery_running(solar_forecast_recovery=False), state)
    assert result.output is HomeOutput.OFF
    assert result.reason == R_SOLAR_RECOVERY_UNLIKELY


def test_run_on_continues_when_recovery_is_forecast() -> None:
    params = _recovery_params()
    state = CachedState(last=HomeOutput.COOL, solar_run_eligible=True, solar_lost_at=0)
    result = adjust(params, _recovery_running(solar_forecast_recovery=True), state)
    assert result.output is HomeOutput.NO_CHANGE
    assert result.reason == R_PAID_POWER


def test_run_on_without_forecast_keeps_fixed_allowance() -> None:
    params = _recovery_params()
    state = CachedState(last=HomeOutput.COOL, solar_run_eligible=True, solar_lost_at=0)
    result = adjust(params, _recovery_running(solar_forecast_recovery=None), state)
    assert result.output is HomeOutput.NO_CHANGE
    assert result.reason == R_PAID_POWER


async def test_forecast_is_checked_only_after_short_power_blip_tolerance(hass, coord_factory, freezer) -> None:
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_mock_service

    calls: list[str] = []

    async def get_forecast(call) -> dict[str, dict[str, float]]:
        calls.append(call.data["config_entry"])
        return {"wh_period": {dt_util.now().isoformat(): 6500}}

    hass.services.async_register("forecast_solar", "get_forecast", get_forecast, supports_response=SupportsResponse.ONLY)
    async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    coordinator = await coord_factory(options={CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID: "forecast-entry"})
    coordinator.power_policy = PowerPolicy.ALLOW_BATTERY_GRID
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("poll")
    hass.states.async_set("climate.test", "cool", {"temperature": 22})
    coordinator._auto_mode = True
    hass.states.async_set("sensor.generation", "0", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.grid", "500", {"unit_of_measurement": "W"})
    await coordinator.async_run_evaluation("poll")
    assert not calls
    assert coordinator.last_evaluation["reason"] == R_PAID_POWER
    tolerance = coordinator.parameters.grid_usage_delay * coordinator.parameters.evaluation_interval
    freezer.tick(timedelta(seconds=tolerance))
    await coordinator.async_run_evaluation("poll")
    assert calls == ["forecast-entry"]
    assert coordinator.last_evaluation["reason"] == R_PAID_POWER


@pytest.mark.parametrize(
    ("mode", "power", "expected"),
    [
        (AirconMode.COOL, 6500, True),
        (AirconMode.COOL, 4000, False),
        (AirconMode.DRY, 4000, True),
    ],
)
async def test_forecast_checks_sufficient_recovery_within_run_on_allowance(hass, coord_factory, freezer, mode, power, expected) -> None:
    from homeassistant.util import dt as dt_util

    calls: list[dict[str, str]] = []

    async def get_forecast(call) -> dict[str, dict[str, float]]:
        calls.append(call.data)
        return {"wh_period": {"2026-11-27T16:00:00+00:00": power, "2026-11-27T17:00:00+00:00": 0}}

    hass.services.async_register("forecast_solar", "get_forecast", get_forecast, supports_response=SupportsResponse.ONLY)
    dt_util.set_default_time_zone(ZoneInfo("UTC"))
    freezer.move_to("2026-11-27 16:00:00+00:00")
    coordinator = await coord_factory(options={CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID: "forecast-entry"})
    result = await coordinator._inputs.solar_forecast_recovery(coordinator.parameters, mode)
    assert result is expected
    assert calls == [
        {
            "config_entry": "forecast-entry",
            "start": "2026-11-27T16:00:00+00:00",
            "end": (
                dt_util.now()
                + timedelta(seconds=coordinator.parameters.grid_usage_delay * coordinator.parameters.evaluation_interval + coordinator.parameters.solar_run_on_minutes * 60)
            ).isoformat(),
            "resolution": "raw",
        }
    ]


async def test_power_and_target_controls_persist_across_reload(hass, loaded_entry) -> None:
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_power_policy", "option": "allow_battery_grid"}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.home_rules_stop_at_comfort_temperature"}, blocking=True)
    assert await hass.config_entries.async_reload(loaded_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("select.home_rules_power_policy").state == "allow_battery_grid"
    assert hass.states.get("switch.home_rules_stop_at_comfort_temperature").state == "on"
