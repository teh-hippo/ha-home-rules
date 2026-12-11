"""Entity snapshot, Recorder hygiene, ENUM/TIMESTAMP, and control tests."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed_exact, snapshot_platform

from custom_components.home_rules.const import PLATFORMS
from tests.conftest import FROZEN_TIME


@pytest.mark.parametrize("platform", PLATFORMS)
async def test_platform_entities_snapshot(hass, entity_registry, mock_entry, freezer, snapshot, platform: Platform) -> None:
    freezer.move_to(FROZEN_TIME)
    with patch("custom_components.home_rules.const.PLATFORMS", [platform]):
        assert await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
        await snapshot_platform(hass, entity_registry, snapshot, mock_entry.entry_id)
        assert await hass.config_entries.async_unload(mock_entry.entry_id)
        await hass.async_block_till_done()


async def test_all_entities_use_translation_key_not_hardcoded_name_or_icon(hass, loaded_entry) -> None:
    from custom_components.home_rules.entities import BINARY_SENSORS, NUMBERS, SELECTS, SENSORS, SHADE_TIMES, SWITCHES

    for desc in (*SENSORS, *BINARY_SENSORS, *SELECTS, *SWITCHES, *NUMBERS, *SHADE_TIMES):
        assert desc.translation_key
        assert not isinstance(desc.name, str)
        assert desc.icon is None


async def test_removed_last_evaluated_and_decision_attributes_excluded_from_recorder(hass, mock_entry, freezer) -> None:
    import homeassistant.components.recorder as rec_mod
    from homeassistant.components.recorder import history as rec_history
    from homeassistant.helpers.recorder import async_initialize_recorder
    from homeassistant.setup import async_setup_component
    from pytest_homeassistant.components.recorder.common import async_wait_recording_done

    freezer.move_to(FROZEN_TIME)
    with patch.object(rec_mod, "ALLOW_IN_MEMORY_DB", True):
        async_initialize_recorder(hass)
        assert await async_setup_component(hass, "recorder", {"recorder": {"db_url": "sqlite://", "commit_interval": 0}})
        await hass.async_block_till_done()
        assert await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
        assert hass.states.get("sensor.home_rules_last_evaluated") is None

        hass.states.async_set("sensor.temperature", "20", {"unit_of_measurement": "°C"})
        await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
        await async_wait_recording_done(hass)

        live_state = hass.states.get("sensor.home_rules_decision")
        assert live_state is not None
        assert "reason" in live_state.attributes
        assert "overview_heading" in live_state.attributes
        assert "overview_text" in live_state.attributes
        assert "recent" not in live_state.attributes

        recorded = await hass.async_add_executor_job(
            rec_history.get_significant_states,
            hass,
            FROZEN_TIME - timedelta(minutes=1),
            None,
            ["sensor.home_rules_decision"],
        )
        states = recorded.get("sensor.home_rules_decision", [])
        assert len(states) >= 2
        for rec_state in states:
            assert "reason" not in rec_state.attributes
            assert "overview_heading" not in rec_state.attributes
            assert "overview_text" not in rec_state.attributes
            assert "control_mode" not in rec_state.attributes
            assert "recent" not in rec_state.attributes


async def test_timer_sensor_exposes_native_timestamp(hass, init_integration, freezer) -> None:
    freezer.move_to(FROZEN_TIME)
    await init_integration(climate="cool", generation="0", temperature="25", options={"aircon_timer_duration": 45})
    state = hass.states.get("sensor.home_rules_timer_countdown")
    assert state is not None
    assert state.attributes["device_class"] == "timestamp"
    parsed = dt_util.parse_datetime(state.state)
    assert parsed == FROZEN_TIME + timedelta(minutes=45)

    hass.states.async_set("climate.test", "off")
    await hass.async_block_till_done()
    assert hass.states.get("sensor.home_rules_timer_countdown").state == "unknown"


async def test_dry_heading_reflects_the_observed_aircon_mode(hass, init_integration) -> None:
    await init_integration(climate="dry")
    decision = hass.states.get("sensor.home_rules_decision").attributes
    assert (decision["overview_heading"], decision["overview_heading_tone"]) == ("Dry", "dry")


async def test_comfort_sensor_uses_indoor_temperature_thresholds(hass, init_integration) -> None:
    entry = await init_integration(generation="1000", temperature="25.1")
    sensor = "sensor.home_rules_comfort"
    assert hass.states.get(sensor).state == "warm"
    await hass.services.async_call("select", "select_option", {ATTR_ENTITY_ID: "select.home_rules_control_mode", "option": "automatic"}, blocking=True)

    for temperature, expected, heading in (
        ("25.1", "warm", "Too warm"),
        ("25", "comfortable", "Comfy"),
        ("24", "comfortable", "Comfy"),
        ("22", "cool", "Cool"),
        ("unavailable", "unknown", "Off"),
    ):
        hass.states.async_set("sensor.temperature", temperature, {"unit_of_measurement": "°C"})
        await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: "button.home_rules_evaluate_now"}, blocking=True)
        assert hass.states.get(sensor).state == expected
        decision = hass.states.get("sensor.home_rules_decision").attributes
        assert decision["overview_heading"] == heading
        if expected in ("cool", "comfortable"):
            assert decision["overview_text"] == ""

    await hass.services.async_call("number", "set_value", {ATTR_ENTITY_ID: "number.home_rules_warm_temperature", "value": 26}, blocking=True)
    assert float(hass.states.get("number.home_rules_comfort_temperature").state) == 24
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert float(hass.states.get("number.home_rules_warm_temperature").state) == 26
    hass.states.async_set("sensor.temperature", "25.5", {"unit_of_measurement": "°C"})
    await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: "button.home_rules_evaluate_now"}, blocking=True)
    assert hass.states.get(sensor).state == "comfortable"
    assert hass.states.get("sensor.home_rules_decision").attributes["overview_heading"] == "Comfy"


@pytest.mark.parametrize(("button", "mode", "hours"), [("timer", "timer", 1), ("override", "override", 4)])
async def test_timed_cooling_buttons_use_restart_delay_and_preserve_deadline(hass, init_integration, virtual_climates, freezer, button: str, mode: str, hours: int) -> None:
    freezer.move_to(FROZEN_TIME)
    (climate,) = await virtual_climates()
    entry = await init_integration(climate_entity=climate.entity_id, grid="500", generation="0")
    control = "select.home_rules_control_mode"
    mode_sensor = "sensor.home_rules_mode"
    timer = "sensor.home_rules_timer_countdown"
    press = {ATTR_ENTITY_ID: f"button.home_rules_{button}"}
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call("button", "press", press, blocking=True)
    await hass.services.async_call("select", "select_option", {ATTR_ENTITY_ID: control, "option": "automatic"}, blocking=True)

    entry.runtime_data._session.reactivate_at = (FROZEN_TIME + timedelta(minutes=5)).timestamp()
    await hass.services.async_call("button", "press", press, blocking=True)
    assert hass.states.get(climate.entity_id).state == "off"
    assert hass.states.get("sensor.home_rules_next_action").state == "cool"

    freezer.tick(timedelta(minutes=5))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get(climate.entity_id).state == "cool"
    assert hass.states.get(mode_sensor).state == mode
    decision = hass.states.get("sensor.home_rules_decision").attributes
    assert decision["overview_heading"] == "Cooling"
    assert decision["overview_text"] == ("55m left" if mode == "timer" else "Override")
    deadline = FROZEN_TIME + timedelta(hours=hours)
    assert dt_util.parse_datetime(hass.states.get(timer).state) == deadline

    if mode == "timer":
        freezer.tick(timedelta(minutes=1, seconds=1))
        async_fire_time_changed_exact(hass, dt_util.utcnow())
        await hass.async_block_till_done()
        assert hass.states.get("sensor.home_rules_decision").attributes["overview_text"] == "54m left"

    await hass.services.async_call("button", "press", press, blocking=True)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(mode_sensor).state == mode
    assert dt_util.parse_datetime(hass.states.get(timer).state) == deadline

    if button == "override":
        hass.states.async_set("sensor.temperature", "not-a-number", {"unit_of_measurement": "°C"})
    freezer.move_to(deadline)
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get(climate.entity_id).state == "off"
    assert hass.states.get(mode_sensor).state == "off"
    assert hass.states.get(timer).state == "unknown"


async def test_renamed_entity_ids_preserved_by_unique_id(hass, mock_entry) -> None:
    from custom_components.home_rules.const import DOMAIN

    registry = er.async_get(hass)
    registry.async_get_or_create("number", DOMAIN, f"{mock_entry.entry_id}_temperature_cool", config_entry=mock_entry, suggested_object_id="my_cooling_target")
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("number.my_cooling_target") is not None


async def test_controls_and_paired_temperature_numbers(hass, loaded_entry) -> None:
    await hass.services.async_call("select", "select_option", {ATTR_ENTITY_ID: "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    assert hass.states.get("select.home_rules_control_mode").state == "automatic"
    await hass.services.async_call("select", "select_option", {ATTR_ENTITY_ID: "select.home_rules_automatic_power_use", "option": "allow_battery_grid"}, blocking=True)
    assert hass.states.get("select.home_rules_automatic_power_use").state == "allow_battery_grid"

    await hass.services.async_call("number", "set_value", {ATTR_ENTITY_ID: "number.home_rules_comfort_temperature", "value": 26.0}, blocking=True)
    assert float(hass.states.get("number.home_rules_comfort_temperature").state) == 26.0
    await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: "button.home_rules_evaluate_now"}, blocking=True)
    assert hass.states.get("sensor.home_rules_decision").attributes["reason"] == "Temperature below comfort temperature"


@pytest.mark.parametrize(("option", "expected"), [("switch_off", "off"), ("maintain", "cool")])
async def test_at_cooling_target_controls_automatic_stop(hass, init_integration, virtual_climates, freezer, option: str, expected: str) -> None:
    freezer.move_to(FROZEN_TIME)
    (climate,) = await virtual_climates()
    entry = await init_integration(climate_entity=climate.entity_id)
    setting = "select.home_rules_at_cooling_target"
    evaluate = "button.home_rules_evaluate_now"
    assert hass.states.get(setting).state == "switch_off"

    await hass.services.async_call("select", "select_option", {ATTR_ENTITY_ID: setting, "option": option}, blocking=True)
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert hass.states.get(setting).state == option

    freezer.tick(timedelta(minutes=16))
    await hass.services.async_call("select", "select_option", {ATTR_ENTITY_ID: "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: evaluate}, blocking=True)
    assert hass.states.get(climate.entity_id).state == "cool"

    freezer.tick(timedelta(minutes=16))
    hass.states.async_set("sensor.temperature", "22", {"unit_of_measurement": "°C"})
    await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: evaluate}, blocking=True)
    assert hass.states.get(climate.entity_id).state == expected


@pytest.mark.parametrize(
    ("entity_id", "value", "paired_id"),
    [
        ("number.home_rules_comfort_temperature", 21.0, "number.home_rules_cooling_target"),
        ("number.home_rules_cooling_target", 25.0, "number.home_rules_comfort_temperature"),
    ],
)
async def test_temperature_updates_adjust_paired_value(hass, loaded_entry, entity_id: str, value: float, paired_id: str) -> None:
    await hass.services.async_call("number", "set_value", {ATTR_ENTITY_ID: entity_id, "value": value}, blocking=True)
    assert float(hass.states.get(entity_id).state) == value
    assert float(hass.states.get(paired_id).state) == value


@pytest.mark.parametrize(
    ("entity_id", "value"),
    [("number.home_rules_comfort_temperature", 15.5), ("number.home_rules_cooling_target", 32.5), ("number.home_rules_warm_temperature", 32.5)],
)
async def test_temperature_updates_reject_outside_range(hass, loaded_entry, entity_id: str, value: float) -> None:
    before = hass.states.get(entity_id).state
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call("number", "set_value", {ATTR_ENTITY_ID: entity_id, "value": value}, blocking=True)
    assert hass.states.get(entity_id).state == before
