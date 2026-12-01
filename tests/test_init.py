"""Integration lifecycle tests for Home Rules."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState


async def test_setup_and_unload_entry(hass, mock_entry) -> None:
    """Config entry should set up and unload cleanly through HA lifecycle APIs."""
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_entry.state == ConfigEntryState.LOADED

    assert await hass.config_entries.async_unload(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_entry.state == ConfigEntryState.NOT_LOADED


async def test_migration_enforces_minimum_aircon_change_gap(hass, mock_entry) -> None:
    from custom_components.home_rules.const import CONF_REACTIVATE_DELAY_MINUTES, DEFAULT_REACTIVATE_DELAY_MINUTES

    hass.config_entries.async_update_entry(
        mock_entry,
        options={CONF_REACTIVATE_DELAY_MINUTES: 10},
    )

    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_entry.options[CONF_REACTIVATE_DELAY_MINUTES] == DEFAULT_REACTIVATE_DELAY_MINUTES


async def test_dehumidifier_tank_full_repair_follows_sensor(hass, mock_entry) -> None:
    from homeassistant.helpers import issue_registry as ir

    from custom_components.home_rules.const import (
        DEHUMIDIFIER_TANK_ENTITY_ID,
        DOMAIN,
        ISSUE_DEHUMIDIFIER_TANK_FULL,
    )

    hass.states.async_set(DEHUMIDIFIER_TANK_ENTITY_ID, "on")
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    registry = ir.async_get(hass)
    issue = registry.async_get_issue(DOMAIN, ISSUE_DEHUMIDIFIER_TANK_FULL)
    assert issue is not None
    assert issue.is_persistent
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.config_entry_id == mock_entry.entry_id

    hass.states.async_set(DEHUMIDIFIER_TANK_ENTITY_ID, "unavailable")
    await hass.async_block_till_done()
    assert registry.async_get_issue(DOMAIN, ISSUE_DEHUMIDIFIER_TANK_FULL) is issue

    hass.states.async_set(DEHUMIDIFIER_TANK_ENTITY_ID, "off")
    await hass.async_block_till_done()
    assert registry.async_get_issue(DOMAIN, ISSUE_DEHUMIDIFIER_TANK_FULL) is None


@pytest.mark.parametrize("forecast", ["0", "invalid"])
async def test_setup_removes_retired_controls(hass, mock_entry, hass_storage, forecast) -> None:
    from homeassistant.helpers import entity_registry as er

    from custom_components.home_rules.const import (
        CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID,
        CONF_TEMPERATURE_COOL,
        DOMAIN,
        STORAGE_VERSION,
    )
    from custom_components.home_rules.rules import HomeOutput

    hass.states.async_set("sensor.forecast", forecast, {"unit_of_measurement": "kWh"})
    hass.config_entries.async_update_entry(
        mock_entry,
        data={**mock_entry.data, "forecast_entity_id": "sensor.forecast"},
        options={
            "forecast_entity_id": "sensor.forecast",
            "forecast_min_kwh": 10,
            "battery_min_soc": 99,
            "generation_boost_threshold": 500,
            "afternoon_cooling": True,
            "afternoon_cooling_hour": 16,
            "afternoon_cooling_enabled": True,
            "afternoon_energy_budget": 6.5,
            "afternoon_forecast_config_entry_id": "forecast-entry",
            "afternoon_ready_by": "17:00:00",
            "afternoon_battery_reserve": 40,
            "battery_full_threshold": 95,
            "battery_reserve_threshold": 80,
            "allow_away_battery_cooling": True,
            "pre_cooling_start": "16:00:00",
            "pre_cooling_finish": "17:00:00",
            "temperature_precool": 20,
            "tariff_entity_id": "select.tariff",
            "peak_tariff": "peak",
            "battery_discharge_tolerance": 50,
            CONF_TEMPERATURE_COOL: 20,
        },
    )
    storage_key = f"{DOMAIN}_{mock_entry.entry_id}"
    hass_storage[storage_key] = {
        "version": STORAGE_VERSION,
        "data": {
            "parameters": {
                "forecast_min_kwh": 20,
                "battery_min_soc": 99,
                "temperature_precool": 20,
                "battery_discharge_tolerance": 50,
                "generation_cool_threshold": 12345,
                CONF_TEMPERATURE_COOL: 21,
            }
        },
    }
    registry = er.async_get(hass)
    retired = [
        registry.async_get_or_create(
            platform,
            DOMAIN,
            f"{mock_entry.entry_id}_{key}",
            config_entry=mock_entry,
            suggested_object_id=f"hallway_home_rules_{name}",
        )
        for platform, key, name in (
            ("number", "forecast_min_kwh", "forecast_minimum_remaining"),
            ("number", "battery_min_soc", "battery_minimum_charge"),
            ("number", "temperature_precool", "temperature_precool"),
            ("number", "battery_discharge_tolerance", "battery_discharge_tolerance"),
            ("number", "battery_full_threshold", "battery_full_threshold"),
            ("number", "battery_reserve_threshold", "battery_reserve_threshold"),
            ("number", "afternoon_battery_reserve", "afternoon_battery_reserve"),
            ("number", "afternoon_energy_budget", "afternoon_energy_budget"),
            ("switch", "afternoon_cooling", "afternoon_cooling"),
            ("switch", "afternoon_cooling_enabled", "afternoon_cooling_enabled"),
            ("switch", "allow_away_battery_cooling", "allow_away_battery_cooling"),
            ("time", "pre_cooling_start", "pre_cooling_start"),
            ("time", "pre_cooling_finish", "pre_cooling_finish"),
        )
    ]

    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    for entity in retired:
        assert registry.async_get(entity.entity_id) is None
        assert hass.states.get(entity.entity_id) is None
    assert mock_entry.data.keys().isdisjoint(
        {
            "forecast_entity_id",
            "forecast_min_kwh",
            "battery_min_soc",
            "generation_boost_threshold",
            "afternoon_cooling",
            "afternoon_cooling_hour",
            "afternoon_cooling_enabled",
            "afternoon_energy_budget",
            "afternoon_forecast_config_entry_id",
            "afternoon_ready_by",
            "afternoon_battery_reserve",
            "battery_full_threshold",
            "battery_reserve_threshold",
            "allow_away_battery_cooling",
            "pre_cooling_start",
            "pre_cooling_finish",
            "temperature_precool",
            "tariff_entity_id",
            "peak_tariff",
            "battery_discharge_tolerance",
        }
    )
    assert mock_entry.options == {
        CONF_TEMPERATURE_COOL: 20,
        CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID: "forecast-entry",
    }
    assert hass_storage[storage_key]["data"]["parameters"] == {CONF_TEMPERATURE_COOL: 21}
    assert hass.states.get("number.home_rules_cool_setpoint").state == "21.0"
    coordinator = mock_entry.runtime_data
    assert coordinator.data.adjustment is HomeOutput.COOL
    assert not {"forecast_low", "forecast_kwh", "battery_low"}.intersection(coordinator._last_record)

    assert await hass.config_entries.async_unload(mock_entry.entry_id)
    recreated = registry.async_get_or_create(
        "number",
        DOMAIN,
        f"{mock_entry.entry_id}_forecast_min_kwh",
        config_entry=mock_entry,
        suggested_object_id="hallway_home_rules_forecast_minimum_remaining",
    )
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get(recreated.entity_id) is not None


async def test_setup_preserves_battery_state_of_charge_option(hass, mock_entry) -> None:
    from custom_components.home_rules.const import CONF_BATTERY_SOC_ENTITY_ID

    hass.states.async_set("sensor.battery_soc", "100", {"unit_of_measurement": "%"})
    hass.config_entries.async_update_entry(
        mock_entry,
        options={CONF_BATTERY_SOC_ENTITY_ID: "sensor.battery_soc"},
    )

    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    assert mock_entry.options[CONF_BATTERY_SOC_ENTITY_ID] == "sensor.battery_soc"


async def test_options_update_triggers_reload(hass, loaded_entry) -> None:
    """Updating options should invoke the registered config entry reload listener."""
    with patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=True)) as mock_reload:
        hass.config_entries.async_update_entry(loaded_entry, options={"eval_interval": 120})
        await hass.async_block_till_done()

    mock_reload.assert_awaited_once_with(loaded_entry.entry_id)


async def test_boost_restores_automatic_run_without_solar(hass, mock_entry, hass_storage) -> None:
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import DOMAIN, STORAGE_VERSION, ControlMode, PowerPolicy
    from custom_components.home_rules.rules import R_PAID_POWER, HomeOutput

    stops = async_mock_service(hass, "climate", "turn_off")
    hass.states.async_set("climate.test", "cool")
    hass.states.async_set("sensor.generation", "0", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.grid", "1200", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.temperature", "23", {"unit_of_measurement": "°C"})
    hass_storage[f"{DOMAIN}_{mock_entry.entry_id}"] = {
        "version": STORAGE_VERSION,
        "data": {
            "controls": {"mode": "boost_cooling"},
            "auto_mode": True,
            "session": {"last": "Cool", "solar_run_eligible": True, "solar_lost_at": dt_util.utcnow().timestamp()},
        },
    }

    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = mock_entry.runtime_data
    assert coordinator._last_record["reason"] == R_PAID_POWER
    assert coordinator.control_mode is ControlMode.AUTOMATIC
    assert coordinator.power_policy is PowerPolicy.ALLOW_BATTERY_GRID
    assert coordinator.data.auto_mode
    assert not stops

    assert await hass.config_entries.async_unload(mock_entry.entry_id)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = mock_entry.runtime_data
    hass.states.async_set("sensor.temperature", "22", {"unit_of_measurement": "°C"})
    await coordinator.async_run_evaluation("poll")
    assert coordinator.data.adjustment is HomeOutput.NO_CHANGE
    assert coordinator._last_record["reason"] == R_PAID_POWER
    assert not stops


async def test_setup_retry_for_unavailable_required_entity_does_not_create_runtime_issue(hass, mock_entry) -> None:
    """Unavailable required entities during startup should retry setup without runtime repair issues."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.home_rules.const import DOMAIN, ISSUE_RUNTIME

    hass.states.async_set("climate.test", "unavailable")
    assert await hass.config_entries.async_setup(mock_entry.entry_id) is False
    await hass.async_block_till_done()
    assert mock_entry.state == ConfigEntryState.SETUP_RETRY

    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, f"{mock_entry.entry_id}_{ISSUE_RUNTIME}") is None


async def test_legacy_reactivation_counts_migrate_to_elapsed_time(hass, mock_entry, hass_storage, freezer) -> None:
    from homeassistant.util import dt as dt_util

    from custom_components.home_rules.const import (
        CONF_EVAL_INTERVAL,
        CONF_REACTIVATE_DELAY_MINUTES,
        DOMAIN,
        STORAGE_VERSION,
    )
    from custom_components.home_rules.rules import R_REACTIVATE_WAIT

    hass.config_entries.async_update_entry(mock_entry, options={CONF_EVAL_INTERVAL: 300, "reactivate_delay": 3})
    storage_key = f"{DOMAIN}_{mock_entry.entry_id}"
    hass_storage[storage_key] = {
        "version": STORAGE_VERSION,
        "data": {"session": {"last": "Off", "reactivate_delay": 2}},
    }
    expected_deadline = dt_util.utcnow().timestamp() + 600
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert "reactivate_delay" not in mock_entry.options
    assert mock_entry.options[CONF_REACTIVATE_DELAY_MINUTES] == 15
    assert mock_entry.runtime_data._last_record["reason"] == R_REACTIVATE_WAIT
    assert mock_entry.runtime_data._session.reactivate_at == pytest.approx(expected_deadline, abs=0.1)
    assert "reactivate_delay" not in hass_storage[storage_key]["data"]["session"]
