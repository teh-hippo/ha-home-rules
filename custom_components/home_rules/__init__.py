from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from . import const as c
from .coordinator import HomeRulesCoordinator

CONFIG_SCHEMA = cv.config_entry_only_config_schema(c.DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async def apply_shade(_: ServiceCall) -> None:
        entries = hass.config_entries.async_loaded_entries(c.DOMAIN)
        if len(entries) != 1 or not isinstance((coordinator := getattr(entries[0], "runtime_data", None)), HomeRulesCoordinator):
            raise HomeAssistantError("Home Rules is not loaded")
        await coordinator.async_run_shade_evaluation("service")

    hass.services.async_register(c.DOMAIN, c.SERVICE_APPLY_SHADE, apply_shade)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coordinator = HomeRulesCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    coordinator.async_subscribe()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, c.PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, c.PLATFORMS)
    if unload_ok and isinstance((coordinator := getattr(entry, "runtime_data", None)), HomeRulesCoordinator):
        await coordinator.async_quiesce_and_flush()
    return unload_ok
