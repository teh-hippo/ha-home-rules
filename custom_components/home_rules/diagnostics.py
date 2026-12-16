from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from . import const as c

_REDACT_KEYS = {
    c.CONF_BATTERY_POWER_ENTITY_ID,
    c.CONF_BATTERY_FULL_TIME_ENTITY_ID,
    c.CONF_BATTERY_RUNTIME_ENTITY_ID,
    c.CONF_BATTERY_SOC_ENTITY_ID,
    c.CONF_CLIMATE_ENTITY_ID,
    c.CONF_GENERATION_ENTITY_ID,
    c.CONF_GRID_ENTITY_ID,
    c.CONF_HUMIDITY_ENTITY_ID,
    c.CONF_FULL_STATUS_NOTIFICATION_SERVICES,
    c.CONF_OCCUPANCY_ENTITY_ID,
    c.CONF_TEMPERATURE_ENTITY_ID,
    c.CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID,
}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    base: dict[str, Any] = {
        "config": async_redact_data(dict(entry.data), _REDACT_KEYS),
        "options": async_redact_data(dict(entry.options), _REDACT_KEYS),
    }
    if (coordinator := getattr(entry, "runtime_data", None)) is None:
        return {**base, "state": entry.state.value}
    return {
        **base,
        "controls": {
            "mode": coordinator.control_mode.value,
            "enabled": coordinator.control_mode is not c.ControlMode.DISABLED,
            "cooling_enabled": coordinator.cooling_enabled,
            "dry_mode_enabled": coordinator.dry_mode_enabled,
            "only_cool_when_home": coordinator.only_cool_when_home,
            "prioritise_battery": coordinator.prioritise_battery,
            "stop_at_comfort_temperature": coordinator.stop_at_comfort_temperature,
            "power_policy": coordinator.power_policy.value,
            "dry_run": coordinator.control_mode is c.ControlMode.MONITOR,
        },
        "policy": {
            "dry_mode_humidity_cutoff": c.DRY_MODE_HUMIDITY_CUTOFF,
            "temperature_cool": coordinator.parameters.temperature_cool,
            "reactivate_delay_minutes": coordinator.parameters.reactivate_delay,
            "solar_run_on_minutes": coordinator.parameters.solar_run_on_minutes,
        },
        "session": coordinator.last_evaluation,
        "recent_evaluations": coordinator.recent_evaluations,
        "notifications": coordinator._notifications.diagnostics(),
        "shade": {
            "phase": coordinator._shade.phase.value,
            "decision": coordinator._shade.last_result.reason,
            "owned_closed": coordinator._shade.owned_closed_entities,
            "recent_evaluations": coordinator._shade.recent_evaluations,
        },
    }
