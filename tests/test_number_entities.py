"""Tests for number entity registration and coordinator parameter overrides."""

from __future__ import annotations

import pytest


async def test_number_entities_register_on_setup(hass, loaded_entry) -> None:
    for entity_id in (
        "number.home_rules_temperature_threshold",
        "number.home_rules_cool_setpoint",
        "number.home_rules_battery_full_threshold",
        "number.home_rules_battery_reserve_threshold",
        "number.home_rules_afternoon_energy_budget",
        "number.home_rules_afternoon_battery_reserve",
    ):
        assert hass.states.get(entity_id) is not None, f"{entity_id} not found"

    assert hass.states.get("number.home_rules_humidity_threshold") is None

    # Generation thresholds are options-only, not number entities
    assert hass.states.get("number.home_rules_cool_generation_threshold") is None
    assert hass.states.get("number.home_rules_dry_generation_threshold") is None


async def test_number_entities_show_default_values(hass, loaded_entry) -> None:
    from custom_components.home_rules.const import (
        DEFAULT_AFTERNOON_BATTERY_RESERVE,
        DEFAULT_AFTERNOON_ENERGY_BUDGET,
        DEFAULT_BATTERY_FULL_THRESHOLD,
        DEFAULT_BATTERY_RESERVE_THRESHOLD,
        DEFAULT_TEMPERATURE_COOL,
        DEFAULT_TEMPERATURE_THRESHOLD,
    )

    assert float(hass.states.get("number.home_rules_temperature_threshold").state) == DEFAULT_TEMPERATURE_THRESHOLD
    assert float(hass.states.get("number.home_rules_cool_setpoint").state) == DEFAULT_TEMPERATURE_COOL
    assert float(hass.states.get("number.home_rules_battery_full_threshold").state) == DEFAULT_BATTERY_FULL_THRESHOLD
    assert (
        float(hass.states.get("number.home_rules_battery_reserve_threshold").state) == DEFAULT_BATTERY_RESERVE_THRESHOLD
    )
    assert float(hass.states.get("number.home_rules_afternoon_energy_budget").state) == DEFAULT_AFTERNOON_ENERGY_BUDGET
    assert (
        float(hass.states.get("number.home_rules_afternoon_battery_reserve").state) == DEFAULT_AFTERNOON_BATTERY_RESERVE
    )
    for entity_id in ("number.home_rules_temperature_threshold", "number.home_rules_cool_setpoint"):
        attributes = hass.states.get(entity_id).attributes
        assert attributes["min"] == 16
        assert attributes["max"] == 32
        assert attributes["step"] == 0.5


async def test_set_number_entity_updates_parameter(hass, loaded_entry) -> None:
    from homeassistant.const import ATTR_ENTITY_ID

    await hass.services.async_call(
        "number",
        "set_value",
        {ATTR_ENTITY_ID: "number.home_rules_temperature_threshold", "value": 26.0},
        blocking=True,
    )
    await hass.async_block_till_done()

    assert float(hass.states.get("number.home_rules_temperature_threshold").state) == 26.0
    assert hass.states.get("sensor.home_rules_decision").attributes["parameters"]["temperature_threshold"] == 24.0
    await loaded_entry.runtime_data.async_run_evaluation("manual")
    assert hass.states.get("sensor.home_rules_decision").attributes["parameters"]["temperature_threshold"] == 26.0


async def test_get_parameter_falls_back_to_options(coord_factory) -> None:
    from custom_components.home_rules.const import CONF_TEMPERATURE_THRESHOLD, DEFAULT_TEMPERATURE_THRESHOLD

    coordinator = await coord_factory(options={CONF_TEMPERATURE_THRESHOLD: 27.0})
    assert coordinator.get_parameter(CONF_TEMPERATURE_THRESHOLD, DEFAULT_TEMPERATURE_THRESHOLD) == 27.0


async def test_invalid_afternoon_parameter_preserves_value(hass, loaded_entry) -> None:
    from homeassistant.exceptions import ServiceValidationError

    before = hass.states.get("number.home_rules_afternoon_energy_budget").state
    with pytest.raises(ServiceValidationError) as error:
        await loaded_entry.runtime_data.async_set_parameter("afternoon_energy_budget", 0)

    assert error.value.translation_key == "invalid_afternoon_range"
    assert hass.states.get("number.home_rules_afternoon_energy_budget").state == before


async def test_invalid_battery_threshold_order_preserves_values(hass, loaded_entry) -> None:
    from homeassistant.exceptions import ServiceValidationError

    before = hass.states.get("number.home_rules_battery_full_threshold").state
    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": "number.home_rules_battery_full_threshold", "value": 70},
            blocking=True,
        )

    assert error.value.translation_key == "invalid_battery_range"
    assert hass.states.get("number.home_rules_battery_full_threshold").state == before


async def test_get_parameter_override_takes_precedence(coord_factory) -> None:
    from custom_components.home_rules.const import CONF_TEMPERATURE_THRESHOLD, DEFAULT_TEMPERATURE_THRESHOLD

    coordinator = await coord_factory(options={CONF_TEMPERATURE_THRESHOLD: 27.0})
    await coordinator.async_set_parameter(CONF_TEMPERATURE_THRESHOLD, 30.0)

    assert coordinator.get_parameter(CONF_TEMPERATURE_THRESHOLD, DEFAULT_TEMPERATURE_THRESHOLD) == 30.0


async def test_parameter_override_affects_evaluation(coord_factory) -> None:
    from custom_components.home_rules.const import CONF_GENERATION_COOL_THRESHOLD, CONF_TEMPERATURE_THRESHOLD
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(
        temperature="25", generation="6000", options={CONF_GENERATION_COOL_THRESHOLD: 5800.0}
    )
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
async def test_temperature_updates_adjust_paired_value_without_error(
    hass, loaded_entry, entity_id, value, paired_id
) -> None:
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
