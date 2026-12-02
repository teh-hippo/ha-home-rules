"""Integration lifecycle, reload, storage, repairs, and v5 upgrade tests."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_capture_events, async_fire_time_changed_exact, async_mock_service
from pytest_homeassistant.components.repairs import get_repairs


async def test_setup_and_unload_quiesces_and_flushes_storage(hass, mock_entry, hass_storage) -> None:
    from custom_components.home_rules.const import DOMAIN

    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_entry.state == ConfigEntryState.LOADED
    coordinator = mock_entry.runtime_data
    coordinator.schedule_utc_callback("test-timer", dt_util.utcnow() + timedelta(minutes=5), lambda: coordinator.async_run_evaluation("manual"))
    assert "test-timer" in coordinator._tracked_unsubs
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    # Delayed save has not fired yet, unload must flush before returning.
    assert await hass.config_entries.async_unload(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_entry.state == ConfigEntryState.NOT_LOADED
    assert coordinator._tracked_unsubs == {}
    saved = hass_storage[f"{DOMAIN}_{mock_entry.entry_id}"]["data"]
    assert saved["controls"]["mode"] == "automatic"


async def test_delayed_save_flushes_on_ha_final_write(hass, loaded_entry, hass_storage) -> None:
    from custom_components.home_rules.const import DOMAIN

    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.home_rules_only_cool_when_home"}, blocking=True)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    saved = hass_storage[f"{DOMAIN}_{loaded_entry.entry_id}"]["data"]
    assert saved["controls"]["only_cool_when_home"] is True


async def test_options_flow_with_reload_reloads_only_on_change(hass, loaded_entry) -> None:
    with patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=True)) as mock_reload:
        result = await hass.config_entries.options.async_init(loaded_entry.entry_id)
        submitted = {
            "climate_entity_id": "climate.test",
            "generation_entity_id": "sensor.generation",
            "grid_entity_id": "sensor.grid",
            "temperature_entity_id": "sensor.temperature",
            "humidity_entity_id": "sensor.humidity",
            "aircon_timer_duration": 60,
            "eval_interval": 120,
            "smoothing_window": 10,
            "generation_cool_threshold": 5500,
            "generation_dry_threshold": 3500,
            "grid_usage_delay": 2,
            "reactivate_delay_minutes": 15,
            "solar_run_on_minutes": 60,
            "battery_invert": False,
            "grid_invert": False,
            "full_status_notification_services": [],
        }
        result = await hass.config_entries.options.async_configure(result["flow_id"], submitted)
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        mock_reload.assert_awaited_once_with(loaded_entry.entry_id)

        mock_reload.reset_mock()
        result = await hass.config_entries.options.async_init(loaded_entry.entry_id)
        result = await hass.config_entries.options.async_configure(result["flow_id"], submitted)
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        mock_reload.assert_not_awaited()


async def test_v5_stored_state_loads_cleanly_on_upgrade_and_reload(hass, mock_entry, hass_storage) -> None:
    from custom_components.home_rules.const import CONF_POWER_POLICY, DOMAIN, STORAGE_VERSION, ControlMode, PowerPolicy
    from custom_components.home_rules.rules import R_PAID_POWER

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
            "session": {"last": "Cool", "pending_action": "Dry", "solar_run_eligible": True, "solar_lost_at": dt_util.utcnow().timestamp()},
        },
    }
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.home_rules_mode").state == "cool"
    assert hass.states.get("sensor.home_rules_decision").attributes["reason"] == R_PAID_POWER
    assert not stops
    assert await hass.config_entries.async_reload(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.home_rules_mode").state == "cool"
    assert hass.states.get("sensor.home_rules_action").state == "no_change"
    assert not stops


async def test_setup_retry_for_unavailable_climate_does_not_create_runtime_issue(hass, mock_entry) -> None:
    from custom_components.home_rules.const import DOMAIN, ISSUE_RUNTIME

    hass.states.async_set("climate.test", "unavailable")
    assert await hass.config_entries.async_setup(mock_entry.entry_id) is False
    await hass.async_block_till_done()
    assert mock_entry.state == ConfigEntryState.SETUP_RETRY
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"{mock_entry.entry_id}_{ISSUE_RUNTIME}") is None


async def test_repair_issues_do_not_churn_and_expose_via_repairs_ws(hass, hass_ws_client, loaded_entry, freezer) -> None:
    from custom_components.home_rules.const import DOMAIN, ISSUE_ENTITY_UNAVAILABLE, ISSUE_RUNTIME

    issue_events = async_capture_events(hass, ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED)
    hass.states.async_set("climate.test", "unavailable")
    freezer.tick(timedelta(minutes=3))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=3))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()

    # Created once, never churned (deleted + recreated) on repeated polls, and no duplicate runtime_error.
    created = [ev for ev in issue_events if ev.data.get("action") == "create" and ev.data.get("issue_id") == f"{loaded_entry.entry_id}_{ISSUE_ENTITY_UNAVAILABLE}"]
    assert len(created) == 1
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"{loaded_entry.entry_id}_{ISSUE_RUNTIME}") is None

    repairs = await get_repairs(hass, hass_ws_client)
    assert any(item["issue_id"] == f"{loaded_entry.entry_id}_{ISSUE_ENTITY_UNAVAILABLE}" for item in repairs)

    hass.states.async_set("climate.test", "off")
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"{loaded_entry.entry_id}_{ISSUE_ENTITY_UNAVAILABLE}") is None
