"""Integration lifecycle tests for Home Rules."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState


async def test_setup_and_unload_entry(hass, mock_entry) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_entry.state == ConfigEntryState.LOADED
    coordinator = mock_entry.runtime_data
    coordinator.schedule_utc_callback("test-timer", dt_util.utcnow() + timedelta(minutes=5), lambda: coordinator.async_run_evaluation("manual"))
    assert "test-timer" in coordinator._scheduled_unsubs
    assert await hass.config_entries.async_unload(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_entry.state == ConfigEntryState.NOT_LOADED
    assert coordinator._scheduled_unsubs == {}


async def test_setup_preserves_battery_state_of_charge_option(hass, mock_entry) -> None:
    from custom_components.home_rules.const import CONF_BATTERY_SOC_ENTITY_ID

    hass.states.async_set("sensor.battery_soc", "100", {"unit_of_measurement": "%"})
    hass.config_entries.async_update_entry(mock_entry, options={CONF_BATTERY_SOC_ENTITY_ID: "sensor.battery_soc"})
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_entry.options[CONF_BATTERY_SOC_ENTITY_ID] == "sensor.battery_soc"


async def test_options_update_triggers_reload(hass, loaded_entry) -> None:
    with patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=True)) as mock_reload:
        hass.config_entries.async_update_entry(loaded_entry, options={"eval_interval": 120})
        await hass.async_block_till_done()
    mock_reload.assert_awaited_once_with(loaded_entry.entry_id)


async def test_allow_battery_grid_restores_automatic_run_without_solar(hass, mock_entry, hass_storage) -> None:
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_POWER_POLICY, DOMAIN, STORAGE_VERSION, ControlMode, PowerPolicy
    from custom_components.home_rules.rules import R_PAID_POWER, HomeOutput

    stops = async_mock_service(hass, "climate", "turn_off")
    hass.states.async_set("climate.test", "cool")
    hass.states.async_set("sensor.generation", "0", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.grid", "1200", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.temperature", "23", {"unit_of_measurement": "°C"})
    hass_storage[f"{DOMAIN}_{mock_entry.entry_id}"] = {
        "version": STORAGE_VERSION,
        "data": {
            "controls": {"mode": ControlMode.AUTOMATIC.value, CONF_POWER_POLICY: PowerPolicy.ALLOW_BATTERY_GRID.value},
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
    from homeassistant.helpers import issue_registry as ir

    from custom_components.home_rules.const import DOMAIN, ISSUE_RUNTIME

    hass.states.async_set("climate.test", "unavailable")
    assert await hass.config_entries.async_setup(mock_entry.entry_id) is False
    await hass.async_block_till_done()
    assert mock_entry.state == ConfigEntryState.SETUP_RETRY
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, f"{mock_entry.entry_id}_{ISSUE_RUNTIME}") is None
