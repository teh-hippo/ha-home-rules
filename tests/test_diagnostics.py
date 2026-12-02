"""HTTP diagnostics and redaction tests using pytest-homeassistant 2026.11."""

from __future__ import annotations

import pytest
from pytest_homeassistant.common import async_mock_service
from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry

from tests.conftest import FROZEN_TIME


@pytest.mark.freeze_time(FROZEN_TIME)
async def test_http_diagnostics_endpoint_redacts_and_matches_snapshot(hass, hass_client, mock_entry, register_mobile_app, snapshot) -> None:
    from custom_components.home_rules.const import CONF_CLIMATE_ENTITY_ID, CONF_FULL_STATUS_NOTIFICATION_SERVICES

    service = "notify.mobile_app_secret_phone"
    sample_key = "apns-live-sample-id"
    async_mock_service(hass, "notify", "mobile_app_secret_phone")
    register_mobile_app("mobile_app_secret_phone", webhook_id="wh-1", start_key="start-sample-id", active_key=sample_key, expires_at=9_999_999_999.0)
    hass.config_entries.async_update_entry(mock_entry, options={CONF_FULL_STATUS_NOTIFICATION_SERVICES: [service]})
    hass.states.async_set("climate.test", "cool")
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, mock_entry)
    assert set(diagnostics) == {"config", "options", "controls", "policy", "session", "recent_evaluations", "notifications", "shade"}
    assert diagnostics["config"][CONF_CLIMATE_ENTITY_ID] == "**REDACTED**"
    rendered = str(diagnostics)
    assert service not in rendered
    assert sample_key not in rendered
    assert "start-sample-id" not in rendered
    assert "recipient_1" in diagnostics["notifications"]["recipients"]
    assert diagnostics == snapshot


async def test_http_diagnostics_endpoint_when_entry_not_loaded(hass, hass_client, mock_entry) -> None:
    from homeassistant.config_entries import ConfigEntryState

    from custom_components.home_rules.const import CONF_CLIMATE_ENTITY_ID, CONF_FULL_STATUS_NOTIFICATION_SERVICES

    service = "notify.mobile_app_secret_phone"
    hass.config_entries.async_update_entry(mock_entry, options={CONF_FULL_STATUS_NOTIFICATION_SERVICES: [service]})
    hass.states.async_remove("climate.test")
    assert not await hass.config_entries.async_setup(mock_entry.entry_id)
    assert mock_entry.state is ConfigEntryState.SETUP_RETRY

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, mock_entry)
    assert diagnostics["state"] == ConfigEntryState.SETUP_RETRY.value
    assert diagnostics["config"][CONF_CLIMATE_ENTITY_ID] == "**REDACTED**"
    assert service not in str(diagnostics)
