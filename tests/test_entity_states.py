"""Entity registration and basic state assertions for Home Rules."""

from __future__ import annotations

import json


async def test_entities_register_on_setup(hass, loaded_entry) -> None:
    """All platform entities should be created when the config entry is set up."""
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
        "switch.home_rules_automatic_target_notifications",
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
    assert hass.states.get("switch.home_rules_automatic_target_notifications").state == "on"
    assert hass.states.get("switch.home_rules_automatic_sun_shading").state == "off"
    assert hass.states.get("sensor.home_rules_shade_phase").state == "inputs_unavailable"


async def test_all_entities_use_translation_key_not_name(hass, loaded_entry) -> None:
    """All entity descriptions must use translation_key and not hardcoded name/icon."""
    from custom_components.home_rules.entities import BINARY_SENSORS, NUMBERS, SENSORS, SHADE_TIMES, SWITCHES

    for desc in (*SENSORS, *BINARY_SENSORS, *SWITCHES, *NUMBERS, *SHADE_TIMES):
        assert desc.translation_key, f"{desc.key} missing translation_key"
        assert not isinstance(desc.name, str), f"{desc.key} should not set name (use translation_key)"
        assert desc.icon is None, f"{desc.key} should not set icon (use icons.json)"


async def test_control_mode_selection_updates_state(hass, loaded_entry) -> None:
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": "select.home_rules_control_mode", "option": "automatic"},
        blocking=True,
    )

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
        registry.async_get_or_create(
            domain,
            DOMAIN,
            f"{mock_entry.entry_id}_{key}",
            config_entry=mock_entry,
            suggested_object_id=object_id,
        )

    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("number.my_cooling_target") is not None
