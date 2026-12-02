"""Diagnostics tests for Home Rules."""

from __future__ import annotations


async def test_diagnostics_contains_expected_sections(hass, loaded_entry) -> None:
    from types import SimpleNamespace

    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_CLIMATE_ENTITY_ID, CONF_FULL_STATUS_NOTIFICATION_SERVICES, NOTIFICATION_TAG_TIMER
    from custom_components.home_rules.diagnostics import async_get_config_entry_diagnostics

    service = "notify.mobile_app_secret_phone"
    sample_key = "apns-live-sample-id"
    async_mock_service(hass, "notify", "mobile_app_secret_phone")
    hass.data["mobile_app"] = {
        "notify": SimpleNamespace(registered_targets={"mobile_app_secret_phone": "wh-1"}),
        "config_entries": {"wh-1": SimpleNamespace(data={"app_data": {"start_live_activity_token": "start-sample-id"}})},
        "live_activity_tokens": {"wh-1": {NOTIFICATION_TAG_TIMER: {"token": sample_key, "expires_at": 9_999_999_999.0}}},
    }
    hass.config_entries.async_update_entry(loaded_entry, options={CONF_FULL_STATUS_NOTIFICATION_SERVICES: [service]})
    await hass.async_block_till_done()
    hass.states.async_set("climate.test", "cool")
    await loaded_entry.runtime_data.async_run_evaluation("manual")

    diagnostics = await async_get_config_entry_diagnostics(hass, loaded_entry)
    assert set(diagnostics) == {"config", "options", "controls", "policy", "session", "recent_evaluations", "notifications", "shade"}
    assert diagnostics["controls"]["mode"] == "monitor"
    assert diagnostics["controls"]["dry_mode_enabled"] is True
    assert diagnostics["controls"]["only_cool_when_home"] is False
    assert diagnostics["controls"]["stop_at_comfort_temperature"] is False
    assert diagnostics["policy"]["dry_mode_humidity_cutoff"] == 65.0
    assert isinstance(diagnostics["recent_evaluations"], list)
    assert diagnostics["config"][CONF_CLIMATE_ENTITY_ID] != loaded_entry.data[CONF_CLIMATE_ENTITY_ID]
    rendered = str(diagnostics)
    assert service not in rendered
    assert sample_key not in rendered
    assert "start-sample-id" not in rendered
    assert "recipient_1" in diagnostics["notifications"]["recipients"]
    assert diagnostics["notifications"]["recipients"]["recipient_1"]["token_active"] is True
