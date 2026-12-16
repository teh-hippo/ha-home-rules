"""Behavioural coordinator, smoothing, Context attribution, timer, occupancy, and forecast tests."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed, async_fire_time_changed_exact, async_mock_service

from tests.conftest import FROZEN_TIME


async def test_unit_normalization_and_invert_options(hass, init_integration) -> None:
    from custom_components.home_rules.const import (
        CONF_BATTERY_INVERT,
        CONF_BATTERY_POWER_ENTITY_ID,
        CONF_BATTERY_SOC_ENTITY_ID,
        CONF_GRID_INVERT,
        CONF_SMOOTHING_WINDOW,
    )

    hass.states.async_set("sensor.generation", "6.2", {"unit_of_measurement": "kW"})
    hass.states.async_set("sensor.grid", "-0.5", {"unit_of_measurement": "kW"})
    hass.states.async_set("sensor.temperature", "77", {"unit_of_measurement": "°F"})
    hass.states.async_set("sensor.battery_power", "-500", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.battery_soc", "82", {"unit_of_measurement": "%"})
    entry = await init_integration(
        generation="6.2",
        grid="-0.5",
        temperature="77",
        options={
            CONF_GRID_INVERT: True,
            CONF_BATTERY_POWER_ENTITY_ID: "sensor.battery_power",
            CONF_BATTERY_SOC_ENTITY_ID: "sensor.battery_soc",
            CONF_BATTERY_INVERT: True,
            CONF_SMOOTHING_WINDOW: 0,
        },
    )
    # Restore kW/°F units because init_integration defaults to W/°C.
    hass.states.async_set("sensor.generation", "6.2", {"unit_of_measurement": "kW"})
    hass.states.async_set("sensor.grid", "-0.5", {"unit_of_measurement": "kW"})
    hass.states.async_set("sensor.temperature", "77", {"unit_of_measurement": "°F"})
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    rec = entry.runtime_data.last_evaluation
    assert rec["raw_generation"] == pytest.approx(6200.0)
    assert rec["grid_usage"] == pytest.approx(500.0)
    assert rec["temperature"] == pytest.approx(25.0)
    assert rec["battery_discharge"] == pytest.approx(400.0)  # 500W - 100W noise tolerance
    assert rec["battery_soc"] == pytest.approx(82.0)


@pytest.mark.parametrize("bad_temp", [STATE_UNKNOWN, STATE_UNAVAILABLE, "nan"])
async def test_unavailable_sensors_fall_back_safely_without_synthesising_values(hass, init_integration, bad_temp: str) -> None:
    entry = await init_integration(climate="off", generation="6000", temperature="25", humidity="50")
    hass.states.async_set("sensor.generation", STATE_UNAVAILABLE, {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.grid", STATE_UNKNOWN, {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.temperature", bad_temp, {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.humidity", STATE_UNAVAILABLE, {"unit_of_measurement": "%"})
    if bad_temp == "nan":
        await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    else:
        await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    rec = entry.runtime_data.last_evaluation
    assert rec["have_solar"] is False
    assert rec["grid_available"] is False
    assert rec["temperature_available"] is False
    assert rec["humidity_available"] is False
    assert rec["temperature"] is None
    assert rec["humidity"] is None


async def test_invalid_power_unit_creates_repair_and_raises_update_failed(hass, loaded_entry) -> None:
    from custom_components.home_rules.const import DOMAIN, ISSUE_INVALID_UNIT

    hass.states.async_set("sensor.generation", "6000", {"unit_of_measurement": "Wh"})
    with pytest.raises(UpdateFailed):
        await loaded_entry.runtime_data.async_run_evaluation("poll")
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"{loaded_entry.entry_id}_{ISSUE_INVALID_UNIT}") is not None


async def test_time_weighted_solar_smoothing_dampens_spikes_and_keeps_raw_have_solar(hass, init_integration, freezer) -> None:
    from custom_components.home_rules.const import CONF_SMOOTHING_WINDOW

    freezer.move_to(FROZEN_TIME)
    entry = await init_integration(climate="off", generation="2000", temperature="25", options={CONF_SMOOTHING_WINDOW: 10})
    assert hass.states.get("sensor.home_rules_action").state == "no_change"

    # Brief 1-minute spike to 7000W should NOT push 10-minute time-weighted average above 5500W, even across multiple non-poll triggers.
    freezer.tick(timedelta(minutes=9))
    hass.states.async_set("sensor.generation", "7000", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=1))
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert entry.runtime_data.last_evaluation["smoothed_generation"] < 5500.0
    assert hass.states.get("sensor.home_rules_action").state == "no_change"

    # Sustained 7000W over the full 10-minute window activates Cool.
    freezer.tick(timedelta(minutes=10))
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert entry.runtime_data.last_evaluation["smoothed_generation"] >= 6900.0
    assert hass.states.get("sensor.home_rules_action").state == "cool"

    # Step to 0W immediately sets have_solar=False even while smoothed_generation is still positive.
    freezer.tick(timedelta(minutes=1))
    hass.states.async_set("sensor.generation", "0", {"unit_of_measurement": "W"})
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert entry.runtime_data.last_evaluation["have_solar"] is False
    assert hass.states.get("binary_sensor.home_rules_solar_available").state == "off"
    assert entry.runtime_data.last_evaluation["smoothed_generation"] > 0.0


async def test_exact_aircon_timer_expiry_turns_off_without_poll_alignment_drift(hass, init_integration, virtual_climates, freezer) -> None:
    freezer.move_to(FROZEN_TIME)
    await virtual_climates("Living AC", hvac_mode=HVACMode.OFF)
    await init_integration(climate_entity="climate.living_ac", generation="0", temperature="25", options={"aircon_timer_duration": 30, "eval_interval": 300})
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)

    # Turn AC on manually at +73s (off-grid from the 300s poll interval).
    freezer.tick(timedelta(seconds=73))
    await hass.services.async_call("climate", "set_hvac_mode", {"entity_id": "climate.living_ac", "hvac_mode": "cool"}, blocking=True)
    await hass.async_block_till_done()
    expected_end = dt_util.utcnow() + timedelta(minutes=30)
    assert dt_util.parse_datetime(hass.states.get("sensor.home_rules_timer_countdown").state) == expected_end

    # Just before deadline -> still running.
    freezer.tick(timedelta(minutes=29, seconds=59))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get("climate.living_ac").state == "cool"

    # Exactly at deadline -> timer_expiry callback fires and turns off immediately (not waiting for next 5-min poll).
    freezer.tick(timedelta(seconds=1))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get("climate.living_ac").state == "off"


async def test_automatic_run_context_attribution_setpoint_override_and_delayed_cloud_echo(hass, init_integration, virtual_climates, freezer) -> None:
    from custom_components.home_rules.const import CONF_SMOOTHING_WINDOW

    freezer.move_to(FROZEN_TIME)
    await virtual_climates("Living AC", hvac_mode=HVACMode.OFF)
    entry = await init_integration(climate_entity="climate.living_ac", generation="6000", temperature="26", options={CONF_SMOOTHING_WINDOW: 0})
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)

    # Home Rules started cooling with its own Context -> stays auto_mode=True, target=22°C.
    assert hass.states.get("climate.living_ac").state == "cool"
    assert hass.states.get("climate.living_ac").attributes["temperature"] == 22.0
    assert hass.states.get("binary_sensor.home_rules_auto_mode").state == "on"

    # External user changes setpoint to 24°C -> Home Rules adopts adjusted setpoint instead of fighting it.
    hass.states.async_set("climate.living_ac", "cool", {"temperature": 24.0}, context=Context(user_id="human-1"))
    await hass.async_block_till_done()
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert entry.runtime_data.last_evaluation["adjusted_setpoint"] == 24.0
    assert hass.states.get("climate.living_ac").attributes["temperature"] == 24.0

    # Manual switch from cool -> dry by user (external context) converts automatic run to a manual timer.
    hass.states.async_set("climate.living_ac", "dry", {"temperature": 24.0}, context=Context(user_id="human-1"))
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.home_rules_auto_mode").state == "off"
    assert hass.states.get("sensor.home_rules_mode").state == "timer"


async def test_paid_power_tolerance_counts_only_on_poll_cadence(hass, init_integration, virtual_climates, freezer) -> None:
    from custom_components.home_rules.const import CONF_GRID_USAGE_DELAY, CONF_SMOOTHING_WINDOW

    freezer.move_to(FROZEN_TIME)
    await virtual_climates("Living AC", hvac_mode=HVACMode.OFF)
    entry = await init_integration(
        climate_entity="climate.living_ac", generation="6000", temperature="26", options={CONF_GRID_USAGE_DELAY: 2, CONF_SMOOTHING_WINDOW: 0, "eval_interval": 180}
    )
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert hass.states.get("climate.living_ac").state == "cool"

    # Past reactivate delay, grid import starts; repeated manual button presses must NOT exhaust poll tolerance.
    freezer.tick(timedelta(minutes=20))
    hass.states.async_set("sensor.grid", "500", {"unit_of_measurement": "W"})
    for _ in range(3):
        await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert hass.states.get("climate.living_ac").state == "cool"
    assert entry.runtime_data.last_evaluation["tolerated"] == 0

    # Two poll ticks exhaust tolerance=2 and stop the aircon.
    freezer.tick(timedelta(minutes=3))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get("climate.living_ac").state == "cool"
    assert entry.runtime_data.last_evaluation["tolerated"] == 1

    freezer.tick(timedelta(minutes=3))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get("climate.living_ac").state == "off"


@pytest.mark.parametrize(("mode", "wh_period", "expected_recovery"), [("cool", 6500, True), ("cool", 4000, False), ("dry", 4000, True)])
async def test_solar_forecast_recovery_checks_run_on_window(hass, init_integration, freezer, mode: str, wh_period: int, expected_recovery: bool) -> None:
    from custom_components.home_rules.const import CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID
    from custom_components.home_rules.rules import AirconMode

    freezer.move_to(FROZEN_TIME)
    forecast_mock = AsyncMock(
        return_value={
            "wh_period": {
                (FROZEN_TIME + timedelta(minutes=10)).isoformat(): wh_period,
                (FROZEN_TIME + timedelta(minutes=70)).isoformat(): wh_period,
            }
        }
    )
    hass.services.async_register("forecast_solar", "get_forecast", forecast_mock, supports_response="only")
    entry = await init_integration(climate="off", generation="6000", temperature="26", options={CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID: "fs-entry"})
    result = await entry.runtime_data._inputs.solar_forecast_recovery(entry.runtime_data.parameters, AirconMode(mode))
    assert result is expected_recovery
    forecast_mock.assert_awaited_once()


async def test_only_cool_when_home_occupancy_confirmation_and_binary_sensor(hass, init_integration, virtual_climates, freezer) -> None:
    from custom_components.home_rules.const import CONF_OCCUPANCY_ENTITY_ID, CONF_SMOOTHING_WINDOW

    freezer.move_to(FROZEN_TIME)
    await virtual_climates("Living AC", hvac_mode=HVACMode.OFF)
    hass.states.async_set("binary_sensor.someone_home", "off")
    await init_integration(
        climate_entity="climate.living_ac",
        generation="6000",
        temperature="26",
        options={CONF_OCCUPANCY_ENTITY_ID: "binary_sensor.someone_home", CONF_SMOOTHING_WINDOW: 0},
    )
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.home_rules_only_cool_when_home"}, blocking=True)
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert hass.states.get("climate.living_ac").state == "off"

    # binary_sensor turns on -> confirmed after 1 minute -> starts cooling.
    hass.states.async_set("binary_sensor.someone_home", "on")
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get("climate.living_ac").state == "cool"


async def test_stop_intent_rollback_on_turn_off_failure_and_interrupted_stop_cooldown(hass, init_integration, hass_storage, freezer) -> None:
    from custom_components.home_rules.const import DOMAIN

    freezer.move_to(FROZEN_TIME)
    fail_stop = True

    async def _turn_off(call) -> None:
        if fail_stop:
            raise HomeAssistantError("daikin timeout")
        hass.states.async_set("climate.test", "off")

    async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    hass.services.async_register("climate", "turn_off", _turn_off)
    entry = await init_integration(climate="cool", generation="0", grid="1000", temperature="26", options={"grid_usage_delay": 1, "smoothing_window": 0})
    coord = entry.runtime_data
    coord._auto_mode = True
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    freezer.tick(timedelta(minutes=20))

    # Failed turn_off rolls back stop_intent immediately in Store.
    with pytest.raises(UpdateFailed):
        await coord.async_run_evaluation("poll")
    saved = hass_storage[f"{DOMAIN}_{entry.entry_id}"]["data"]
    assert saved["stop_intent"] is None

    # Successful turn_off persists stop_intent, records observed stop, and enforces cooldown.
    fail_stop = False
    await coord.async_run_evaluation("poll")
    assert hass.states.get("climate.test").state == "off"
    assert coord._session.reactivate_at > dt_util.utcnow().timestamp()


async def test_shade_updates_do_not_starve_aircon_poll_and_monitor_timer_does_not_spin(hass, init_integration, freezer) -> None:
    from custom_components.home_rules.const import CONF_SHADE_AFTERNOON_COVER_ENTITY_ID, CONF_SHADE_MORNING_COVER_ENTITY_ID

    freezer.move_to(FROZEN_TIME)
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 80, "elevation": 50, "rising": True})
    hass.states.async_set("cover.verandah", "open", {"current_position": 100})
    hass.states.async_set("cover.backyard", "open", {"current_position": 100})
    entry = await init_integration(
        climate="cool",
        generation="0",
        temperature="25",
        options={
            "eval_interval": 300,
            "aircon_timer_duration": 10,
            CONF_SHADE_MORNING_COVER_ENTITY_ID: "cover.verandah",
            CONF_SHADE_AFTERNOON_COVER_ENTITY_ID: "cover.backyard",
        },
    )
    # Daytime sun updates at +4m do NOT reset the 5-minute aircon poll timer.
    freezer.tick(timedelta(minutes=4))
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 79, "elevation": 51, "rising": True})
    await hass.async_block_till_done()
    evals_before_poll = len(entry.runtime_data.recent_evaluations)
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert len(entry.runtime_data.recent_evaluations) == evals_before_poll + 1

    # Expired timer in Monitor mode does not spin infinitely.
    freezer.tick(timedelta(minutes=6))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert len(entry.runtime_data.recent_evaluations) < 10


async def test_high_frequency_generation_updates_keep_full_smoothing_window_and_user_context_wins(hass, init_integration, freezer) -> None:
    from custom_components.home_rules.const import CONF_SMOOTHING_WINDOW

    freezer.move_to(FROZEN_TIME)
    entry = await init_integration(climate="cool", generation="0", temperature="25", options={CONF_SMOOTHING_WINDOW: 10})
    coord = entry.runtime_data
    # 6 minutes at 0W, then 4 minutes of 1 Hz updates at 7000W -> 10-min mean should be ~2800W (not ~7000W).
    freezer.tick(timedelta(minutes=6))
    for _ in range(240):
        freezer.tick(timedelta(seconds=1))
        hass.states.async_set("sensor.generation", "7000", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert 2600.0 <= coord.last_evaluation["smoothed_generation"] <= 3000.0

    # Continuing 1 Hz updates for 10 more minutes must reach ~7000W (bucket coalescing must not freeze history).
    for _ in range(600):
        freezer.tick(timedelta(seconds=1))
        hass.states.async_set("sensor.generation", "7000", {"unit_of_measurement": "W"})
    await hass.async_block_till_done()
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert coord.last_evaluation["smoothed_generation"] >= 6900.0

    # Explicit user_id context overrides matching expected climate echo.
    coord._auto_mode = True
    coord._expected_climate = ("dry", 22.0, dt_util.utcnow().timestamp() + 15.0)
    hass.states.async_set("climate.test", "dry", {"temperature": 22.0}, context=Context(user_id="human-2"))
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.home_rules_auto_mode").state == "off"


async def test_overview_shows_solar_blocker_before_restart_delay(hass, init_integration, freezer) -> None:
    from custom_components.home_rules.const import CONF_SMOOTHING_WINDOW
    from custom_components.home_rules.rules import R_REACTIVATE_WAIT

    freezer.move_to(FROZEN_TIME)
    entry = await init_integration(climate="off", generation="1000", temperature="27", options={CONF_SMOOTHING_WINDOW: 0})
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    entry.runtime_data._session.reactivate_at = (FROZEN_TIME + timedelta(minutes=5)).timestamp()
    evaluate = {"entity_id": "button.home_rules_evaluate_now"}
    await hass.services.async_call("button", "press", evaluate, blocking=True)
    attrs = hass.states.get("sensor.home_rules_decision").attributes
    assert attrs["reason"] == R_REACTIVATE_WAIT
    assert (attrs["overview_heading"], attrs["overview_text"]) == ("Too warm", "Waiting for solar.")
    assert attrs["overview_heading_tone"] == "warm"

    hass.states.async_set("sensor.generation", "6000", {"unit_of_measurement": "W"})
    await hass.services.async_call("button", "press", evaluate, blocking=True)
    attrs = hass.states.get("sensor.home_rules_decision").attributes
    assert attrs["overview_text"] == "Restart delay."


async def test_prioritise_battery_latches_for_day_and_resets_on_toggle_or_next_day(hass, init_integration, register_mobile_app, freezer) -> None:
    from custom_components.home_rules.const import (
        CONF_BATTERY_FULL_TIME_ENTITY_ID,
        CONF_BATTERY_SOC_ENTITY_ID,
        CONF_FULL_STATUS_NOTIFICATION_SERVICES,
        CONF_SMOOTHING_WINDOW,
    )

    freezer.move_to(FROZEN_TIME)
    register_mobile_app(
        "mobile_app_test",
        webhook_id="wh-1",
        start_key="start-tok",
        active_key="activity-tok",
        expires_at=(FROZEN_TIME + timedelta(hours=8)).timestamp(),
    )
    notify_calls = async_mock_service(hass, "notify", "mobile_app_test")
    set_mode_calls = async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    hass.states.async_set("sensor.battery_soc", "80", {"unit_of_measurement": "%"})
    full_at = dt_util.utcnow() + timedelta(minutes=22)
    hass.states.async_set(
        "sensor.battery_full_time",
        full_at.isoformat(),
        {"device_class": "timestamp", "forecast_date": dt_util.now().date().isoformat(), "reaches_full": True},
    )
    hass.states.async_set("zone.home", "1", {"persons": ["person.sena"]})

    entry = await init_integration(
        climate="off",
        generation="6000",
        temperature="26",
        options={
            CONF_BATTERY_SOC_ENTITY_ID: "sensor.battery_soc",
            CONF_BATTERY_FULL_TIME_ENTITY_ID: "sensor.battery_full_time",
            CONF_SMOOTHING_WINDOW: 0,
            CONF_FULL_STATUS_NOTIFICATION_SERVICES: ["notify.mobile_app_test"],
        },
    )
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.home_rules_prioritise_battery"}, blocking=True)
    await hass.async_block_till_done()

    assert not set_mode_calls
    assert hass.states.get("sensor.home_rules_decision").attributes["reason"] == "Prioritising battery charging"
    assert hass.states.get("sensor.home_rules_decision").attributes["overview_text"] == "Battery charging.\nfull in ~25 min"
    assert hass.states.get("sensor.home_rules_decision").attributes["overview_heading"] == "Too warm"
    assert notify_calls[-1].data["message"] == "Waiting for battery · full in ~25 min"

    hass.states.async_set(
        "sensor.battery_full_time",
        full_at.isoformat(),
        {"device_class": "timestamp", "forecast_date": dt_util.now().date().isoformat(), "reaches_full": False},
    )
    assert hass.states.get("sensor.battery_full_time").attributes["reaches_full"] is False
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert notify_calls[-1].data["message"] == "Waiting for battery · won't be full today · 80% charged"
    assert hass.states.get("sensor.home_rules_decision").attributes["overview_text"] == "Battery charging.\nwon't be full today · 80% charged"

    freezer.tick(timedelta(minutes=31))
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert notify_calls[-1].data["message"] == "Waiting for battery · 80% charged"
    assert hass.states.get("sensor.home_rules_decision").attributes["overview_text"] == "Battery charging.\n80% charged"

    hass.states.async_set("sensor.battery_full_time", "2026-99-31T12:30:00+00:00", {"device_class": "timestamp"})
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert hass.states.get("sensor.home_rules_decision").attributes["overview_text"] == "Battery charging.\n80% charged"
    assert entry.runtime_data.last_evaluation["fallback_inputs"]["battery_full_time"] == "invalid"

    # Hitting 100% latches today and triggers cooling immediately via the SoC listener.
    hass.states.async_set("sensor.battery_soc", "100", {"unit_of_measurement": "%"})
    await hass.async_block_till_done()
    assert [c.data["hvac_mode"] for c in set_mode_calls] == ["cool"]
    assert "Cooling on hold." not in hass.states.get("sensor.home_rules_decision").attributes["overview_text"]

    # After dipping below 100% and reloading later the same day (past cooldown), cooling stays unlocked.
    set_mode_calls.clear()
    hass.states.async_set("sensor.battery_soc", "85", {"unit_of_measurement": "%"})
    assert await hass.config_entries.async_reload(entry.entry_id)
    freezer.tick(timedelta(minutes=20))
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert [c.data["hvac_mode"] for c in set_mode_calls] == ["cool"]

    # Toggling the switch resets the latch and holds cooling again at 85%.
    set_mode_calls.clear()
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.home_rules_prioritise_battery"}, blocking=True)
    set_mode_calls.clear()
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.home_rules_prioritise_battery"}, blocking=True)
    await hass.async_block_till_done()
    assert not set_mode_calls
    assert hass.states.get("sensor.home_rules_decision").attributes["reason"] == "Prioritising battery charging"

    # Re-latch today, then advance to the following local day and confirm battery priority re-arms.
    hass.states.async_set("sensor.battery_soc", "100", {"unit_of_measurement": "%"})
    await hass.async_block_till_done()
    assert [c.data["hvac_mode"] for c in set_mode_calls] == ["cool"]

    set_mode_calls.clear()
    hass.states.async_set("sensor.battery_soc", "85", {"unit_of_measurement": "%"})
    freezer.tick(timedelta(days=1))
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert not set_mode_calls
    assert hass.states.get("sensor.home_rules_decision").attributes["reason"] == "Prioritising battery charging"
