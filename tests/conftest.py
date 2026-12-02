"""Test fixtures for Home Rules using pytest-homeassistant 2026.11."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

FROZEN_TIME = datetime.fromisoformat("2026-12-02T03:00:00+00:00")


@pytest.fixture
def register_mobile_app(hass):
    from custom_components.home_rules.const import NOTIFICATION_TAG_TIMER

    def _register(
        slug: str = "mobile_app_test",
        *,
        webhook_id: str = "wh-1",
        start_key: str | None = "start-id",
        active_key: str | None = None,
        expires_at: float = 0.0,
    ) -> dict[str, Any]:
        app_data: dict[str, Any] = {}
        if start_key:
            app_data["start_live_activity_token"] = start_key
        entry = SimpleNamespace(data={"webhook_id": webhook_id, "manufacturer": "Apple", "app_data": app_data})
        data = hass.data.setdefault(
            "mobile_app",
            {
                "notify": SimpleNamespace(registered_targets={}),
                "config_entries": {},
                "live_activity_tokens": {},
                "live_activity_cleanup_cancel": None,
                "store": SimpleNamespace(async_delay_save=lambda *_args, **_kw: None),
            },
        )
        data["notify"].registered_targets[slug] = webhook_id
        data["config_entries"][webhook_id] = entry
        if active_key:
            data["live_activity_tokens"].setdefault(webhook_id, {})[NOTIFICATION_TAG_TIMER] = {"token": active_key, "expires_at": expires_at}
        return entry.data

    return _register


@pytest.fixture
async def virtual_climates(hass):
    from homeassistant.components.climate import ATTR_HVAC_MODE, ATTR_TEMPERATURE, ClimateEntity, ClimateEntityFeature, HVACMode
    from homeassistant.components.climate import DOMAIN as CLIMATE_DOMAIN
    from homeassistant.const import UnitOfTemperature
    from homeassistant.setup import async_setup_component
    from homeassistant.util import slugify
    from pytest_homeassistant.common import setup_test_component_platform

    class VirtualClimate(ClimateEntity):
        _attr_should_poll = False
        _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
        _attr_supported_features = ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.TURN_OFF | ClimateEntityFeature.TURN_ON
        _attr_hvac_modes = [HVACMode.OFF, HVACMode.COOL, HVACMode.DRY]

        def __init__(self, name: str, hvac_mode: HVACMode, target_temperature: float) -> None:
            self._attr_name = name
            self._attr_unique_id = f"virtual_{slugify(name)}"
            self.entity_id = f"{CLIMATE_DOMAIN}.{slugify(name)}"
            self._attr_hvac_mode = hvac_mode
            self._attr_native_current_temperature = 25.0
            self._attr_native_target_temperature = target_temperature

        async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
            self._attr_hvac_mode = hvac_mode
            self.async_write_ha_state()

        async def async_set_temperature(self, **kwargs: Any) -> None:
            if (temperature := kwargs.get(ATTR_TEMPERATURE)) is not None:
                self._attr_native_target_temperature = float(temperature)
            if (hvac_mode := kwargs.get(ATTR_HVAC_MODE)) is not None:
                self._attr_hvac_mode = HVACMode(hvac_mode)
            self.async_write_ha_state()

    async def _create(*names: str, hvac_mode: HVACMode = HVACMode.OFF, target_temperature: float = 22.0) -> list[VirtualClimate]:
        entities = [VirtualClimate(name, hvac_mode, target_temperature) for name in names or ("Virtual AC",)]
        setup_test_component_platform(hass, CLIMATE_DOMAIN, entities)
        assert await async_setup_component(hass, CLIMATE_DOMAIN, {CLIMATE_DOMAIN: {"platform": "test"}})
        await hass.async_block_till_done()
        return entities

    return _create


@pytest.fixture
async def virtual_covers(hass):
    from homeassistant.components.cover import ATTR_POSITION, CoverEntity, CoverEntityFeature
    from homeassistant.components.cover import DOMAIN as COVER_DOMAIN
    from homeassistant.setup import async_setup_component
    from homeassistant.util import slugify
    from pytest_homeassistant.common import setup_test_component_platform

    class VirtualCover(CoverEntity):
        _attr_should_poll = False
        _attr_supported_features = CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE | CoverEntityFeature.SET_POSITION

        def __init__(self, name: str, position: int = 100) -> None:
            self._attr_name = name
            self._attr_unique_id = f"virtual_cover_{slugify(name)}"
            self.entity_id = f"{COVER_DOMAIN}.{slugify(name)}"
            self._attr_current_cover_position = position
            self._attr_is_closed = position == 0

        async def async_set_cover_position(self, **kwargs: Any) -> None:
            pos = int(kwargs[ATTR_POSITION])
            self._attr_current_cover_position = pos
            self._attr_is_closed = pos == 0
            self.async_write_ha_state()

    async def _create(*names: str, position: int = 100) -> list[VirtualCover]:
        entities = [VirtualCover(name, position) for name in names or ("Verandah", "Backyard")]
        setup_test_component_platform(hass, COVER_DOMAIN, entities)
        assert await async_setup_component(hass, COVER_DOMAIN, {COVER_DOMAIN: {"platform": "test"}})
        await hass.async_block_till_done()
        return entities

    return _create


@pytest.fixture
async def init_integration(hass):
    from pytest_homeassistant.common import MockConfigEntry

    from custom_components.home_rules.config_flow import HomeRulesConfigFlow
    from custom_components.home_rules.const import (
        CONF_CLIMATE_ENTITY_ID,
        CONF_GENERATION_ENTITY_ID,
        CONF_GRID_ENTITY_ID,
        CONF_HUMIDITY_ENTITY_ID,
        CONF_TEMPERATURE_ENTITY_ID,
        DOMAIN,
    )

    async def _init(
        *,
        generation: str = "6000",
        grid: str = "0",
        temperature: str = "25",
        humidity: str = "40",
        climate: str = "off",
        climate_entity: str = "climate.test",
        options: dict[str, Any] | None = None,
        extra_data: dict[str, Any] | None = None,
    ) -> MockConfigEntry:
        if hass.states.get(climate_entity) is None:
            hass.states.async_set(climate_entity, climate)
        hass.states.async_set("sensor.generation", generation, {"unit_of_measurement": "W"})
        hass.states.async_set("sensor.grid", grid, {"unit_of_measurement": "W"})
        hass.states.async_set("sensor.temperature", temperature, {"unit_of_measurement": "°C"})
        hass.states.async_set("sensor.humidity", humidity, {"unit_of_measurement": "%"})
        data: dict[str, Any] = {
            CONF_CLIMATE_ENTITY_ID: climate_entity,
            CONF_GENERATION_ENTITY_ID: "sensor.generation",
            CONF_GRID_ENTITY_ID: "sensor.grid",
            CONF_TEMPERATURE_ENTITY_ID: "sensor.temperature",
            CONF_HUMIDITY_ENTITY_ID: "sensor.humidity",
        }
        data.update(extra_data or {})
        entry = MockConfigEntry(domain=DOMAIN, version=HomeRulesConfigFlow.VERSION, data=data, options=options or {})
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        return entry

    return _init


@pytest.fixture
async def coord_factory(hass):
    from pytest_homeassistant.common import MockConfigEntry

    from custom_components.home_rules.config_flow import HomeRulesConfigFlow
    from custom_components.home_rules.const import (
        CONF_CLIMATE_ENTITY_ID,
        CONF_GENERATION_ENTITY_ID,
        CONF_GRID_ENTITY_ID,
        CONF_HUMIDITY_ENTITY_ID,
        CONF_TEMPERATURE_ENTITY_ID,
        DOMAIN,
    )
    from custom_components.home_rules.coordinator import HomeRulesCoordinator

    created: list[HomeRulesCoordinator] = []

    async def _make(
        *,
        generation: str = "6000",
        grid: str = "0",
        temperature: str = "25",
        humidity: str = "40",
        climate: str = "off",
        climate_entity: str = "climate.test",
        options: dict[str, Any] | None = None,
        extra_data: dict[str, Any] | None = None,
    ) -> HomeRulesCoordinator:
        if hass.states.get(climate_entity) is None:
            hass.states.async_set(climate_entity, climate)
        hass.states.async_set("sensor.generation", generation, {"unit_of_measurement": "W"})
        hass.states.async_set("sensor.grid", grid, {"unit_of_measurement": "W"})
        hass.states.async_set("sensor.temperature", temperature, {"unit_of_measurement": "°C"})
        hass.states.async_set("sensor.humidity", humidity, {"unit_of_measurement": "%"})
        data: dict[str, Any] = {
            CONF_CLIMATE_ENTITY_ID: climate_entity,
            CONF_GENERATION_ENTITY_ID: "sensor.generation",
            CONF_GRID_ENTITY_ID: "sensor.grid",
            CONF_TEMPERATURE_ENTITY_ID: "sensor.temperature",
            CONF_HUMIDITY_ENTITY_ID: "sensor.humidity",
        }
        data.update(extra_data or {})
        entry = MockConfigEntry(domain=DOMAIN, version=HomeRulesConfigFlow.VERSION, data=data, options=options or {})
        entry.add_to_hass(hass)
        coordinator = HomeRulesCoordinator(hass, entry)
        await coordinator._async_setup()
        coordinator.async_subscribe()
        created.append(coordinator)
        return coordinator

    yield _make
    for coordinator in created:
        await coordinator.async_quiesce_and_flush()


@pytest.fixture
def mock_entry(hass):
    from pytest_homeassistant.common import MockConfigEntry

    from custom_components.home_rules.config_flow import HomeRulesConfigFlow
    from custom_components.home_rules.const import (
        CONF_CLIMATE_ENTITY_ID,
        CONF_GENERATION_ENTITY_ID,
        CONF_GRID_ENTITY_ID,
        CONF_HUMIDITY_ENTITY_ID,
        CONF_TEMPERATURE_ENTITY_ID,
        DOMAIN,
    )

    hass.states.async_set("climate.test", "off")
    hass.states.async_set("sensor.generation", "6000", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.grid", "0", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.temperature", "25", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.humidity", "40", {"unit_of_measurement": "%"})
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="home_rules_test_entry",
        version=HomeRulesConfigFlow.VERSION,
        data={
            CONF_CLIMATE_ENTITY_ID: "climate.test",
            CONF_GENERATION_ENTITY_ID: "sensor.generation",
            CONF_GRID_ENTITY_ID: "sensor.grid",
            CONF_TEMPERATURE_ENTITY_ID: "sensor.temperature",
            CONF_HUMIDITY_ENTITY_ID: "sensor.humidity",
        },
        options={},
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
async def loaded_entry(hass, mock_entry):
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    return mock_entry
