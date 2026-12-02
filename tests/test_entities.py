"""Entity registration, state, and number parameter tests."""

from __future__ import annotations

import json

import pytest


async def test_entities_register_on_setup(hass, loaded_entry) -> None:
    entity_ids = [
        "sensor.home_rules_mode",
        "sensor.home_rules_action",
        "sensor.home_rules_decision",
        "sensor.home_rules_last_evaluated",
        "sensor.home_rules_last_changed",
        "sensor.home_rules_timer_countdown",
        "sensor.home_rules_shade_phase",
        "sensor.home_rules_shade_decision",
        "binary_sensor.home_rules_solar_available",
        "binary_sensor.home_rules_auto_mode",
        "select.home_rules_control_mode",
        "select.home_rules_power_policy",
        "switch.home_rules_cooling_enabled",
        "switch.home_rules_dry_mode_enabled",
        "switch.home_rules_only_cool_when_home",
        "switch.home_rules_stop_at_comfort_temperature",
        "switch.home_rules_automatic_sun_shading",
        "button.home_rules_evaluate_now",
        "number.home_rules_afternoon_shade_overlap",
        "time.home_rules_morning_sun_arc",
        "time.home_rules_afternoon_sun_arc",
        "time.home_rules_evening_sun_arc",
    ]
    for entity_id in entity_ids:
        assert hass.states.get(entity_id) is not None
    assert hass.states.get("sensor.home_rules_current_state") is None
    assert hass.states.get("select.home_rules_control_mode").state == "monitor"
    assert hass.states.get("select.home_rules_power_policy").state == "solar_only"
    assert hass.states.get("switch.home_rules_cooling_enabled").state == "on"
    assert hass.states.get("switch.home_rules_dry_mode_enabled").state == "on"
    assert hass.states.get("switch.home_rules_only_cool_when_home").state == "off"
    assert hass.states.get("switch.home_rules_stop_at_comfort_temperature").state == "off"
    assert hass.states.get("switch.home_rules_automatic_sun_shading").state == "off"
    assert hass.states.get("sensor.home_rules_shade_phase").state == "inputs_unavailable"


async def test_all_entities_use_translation_key_not_name(hass, loaded_entry) -> None:
    from custom_components.home_rules.entities import BINARY_SENSORS, NUMBERS, SENSORS, SHADE_TIMES, SWITCHES

    for desc in (*SENSORS, *BINARY_SENSORS, *SWITCHES, *NUMBERS, *SHADE_TIMES):
        assert desc.translation_key, f"{desc.key} missing translation_key"
        assert not isinstance(desc.name, str), f"{desc.key} should not set name (use translation_key)"
        assert desc.icon is None, f"{desc.key} should not set icon (use icons.json)"


async def test_control_mode_selection_updates_state(hass, loaded_entry) -> None:
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    assert hass.states.get("select.home_rules_control_mode").state == "automatic"


async def test_decision_attributes_stay_below_recorder_limit(hass, loaded_entry) -> None:
    for _ in range(12):
        await loaded_entry.runtime_data.async_run_evaluation("test")
    attributes = hass.states.get("sensor.home_rules_decision").attributes
    assert len(attributes["recent"]) == 10
    assert "parameters" not in attributes["recent"][0]
    assert attributes["recent"][0]["time"] == loaded_entry.runtime_data.recent_evaluations[1]["time"]
    assert "parameters" in attributes
    assert len(json.dumps(attributes, separators=(",", ":")).encode()) < 16384


async def test_renamed_labels_preserve_registered_entity_ids(hass, mock_entry) -> None:
    from homeassistant.helpers import entity_registry as er

    from custom_components.home_rules.const import DOMAIN

    registry = er.async_get(hass)
    for domain, key, object_id in (("number", "temperature_cool", "my_cooling_target"),):
        registry.async_get_or_create(domain, DOMAIN, f"{mock_entry.entry_id}_{key}", config_entry=mock_entry, suggested_object_id=object_id)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("number.my_cooling_target") is not None


async def test_set_number_entity_updates_parameter(hass, loaded_entry) -> None:
    from homeassistant.const import ATTR_ENTITY_ID

    await hass.services.async_call("number", "set_value", {ATTR_ENTITY_ID: "number.home_rules_temperature_threshold", "value": 26.0}, blocking=True)
    await hass.async_block_till_done()
    assert float(hass.states.get("number.home_rules_temperature_threshold").state) == 26.0
    assert hass.states.get("sensor.home_rules_decision").attributes["parameters"]["temperature_threshold"] == 24.0
    await loaded_entry.runtime_data.async_run_evaluation("manual")
    assert hass.states.get("sensor.home_rules_decision").attributes["parameters"]["temperature_threshold"] == 26.0


async def test_parameter_override_affects_evaluation(coord_factory) -> None:
    from custom_components.home_rules.const import CONF_GENERATION_COOL_THRESHOLD, CONF_TEMPERATURE_THRESHOLD
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(temperature="25", generation="6000", options={CONF_GENERATION_COOL_THRESHOLD: 5800.0})
    await coordinator.async_run_evaluation("test")
    assert coordinator.data.adjustment is HomeOutput.COOL
    before = coordinator.last_evaluation["parameters"]
    assert before["generation_cool_threshold"] == 5800.0
    assert before["temperature_threshold"] == 24.0
    await coordinator.async_set_parameter(CONF_TEMPERATURE_THRESHOLD, 30.0)
    await coordinator.async_run_evaluation("poll")
    assert coordinator._last_record["reason"] == "Temperature below comfort temperature"
    assert coordinator.last_evaluation["parameters"]["temperature_threshold"] == 30.0
    assert before["temperature_threshold"] == 24.0
    assert coordinator.recent_evaluations[1]["parameters"]["temperature_threshold"] == 24.0


@pytest.mark.parametrize(
    ("entity_id", "value", "paired_id"),
    [
        ("number.home_rules_temperature_threshold", 22, "number.home_rules_cool_setpoint"),
        ("number.home_rules_temperature_threshold", 21, "number.home_rules_cool_setpoint"),
        ("number.home_rules_cool_setpoint", 24, "number.home_rules_temperature_threshold"),
        ("number.home_rules_cool_setpoint", 25, "number.home_rules_temperature_threshold"),
    ],
)
async def test_temperature_updates_adjust_paired_value_without_error(hass, loaded_entry, entity_id, value, paired_id) -> None:
    await hass.services.async_call("number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True)
    assert float(hass.states.get(entity_id).state) == value
    assert float(hass.states.get(paired_id).state) == value


@pytest.mark.parametrize(
    ("entity_id", "value"),
    [("number.home_rules_temperature_threshold", 15.5), ("number.home_rules_cool_setpoint", 32.5)],
)
async def test_temperature_updates_reject_outside_ui_range(hass, loaded_entry, entity_id, value) -> None:
    from homeassistant.exceptions import ServiceValidationError

    before = hass.states.get(entity_id).state
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call("number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True)
    assert hass.states.get(entity_id).state == before


@pytest.mark.parametrize("start", [20, 21])
async def test_legacy_invalid_temperature_pair_can_be_corrected(coord_factory, start) -> None:
    from custom_components.home_rules.const import CONF_TEMPERATURE_THRESHOLD
    from custom_components.home_rules.rules import R_INVALID_TEMPERATURE_RANGE, HomeOutput

    coordinator = await coord_factory(options={CONF_TEMPERATURE_THRESHOLD: start})
    await coordinator.async_run_evaluation("startup")
    assert coordinator.data.adjustment is HomeOutput.NO_CHANGE
    assert coordinator._last_record["reason"] == R_INVALID_TEMPERATURE_RANGE
    await coordinator.async_set_parameter(CONF_TEMPERATURE_THRESHOLD, 24)
    await coordinator.async_run_evaluation("poll")
    corrected = coordinator.data
    assert corrected.adjustment is HomeOutput.COOL
