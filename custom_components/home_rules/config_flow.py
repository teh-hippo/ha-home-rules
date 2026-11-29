# fmt: off
# ruff: noqa: E501, E701, E702

from typing import TYPE_CHECKING, Any, cast

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers import selector
from homeassistant.helpers.selector import SelectOptionDict

from . import const as c

if TYPE_CHECKING or (MAJOR_VERSION, MINOR_VERSION) >= (2026, 10):
    import probatio as vol
else:
    import voluptuous as vol

_PLATFORMS = ("switch", "select", "sensor", "binary_sensor", "button", "number")
_HOME_RULES_PREFIXES = tuple(f"{platform}.{c.DOMAIN}_" for platform in _PLATFORMS)
_POWER_KEYS = {c.CONF_GENERATION_ENTITY_ID, c.CONF_GRID_ENTITY_ID, c.CONF_BATTERY_POWER_ENTITY_ID}
_OCCUPANCY_DOMAINS = ("person", "device_tracker", "zone")
_FORECAST_ENTRY_SELECTOR = selector.ConfigEntrySelector(selector.ConfigEntrySelectorConfig(integration="forecast_solar"))


def _entity_selector(domain: str | list[str], device_class: str | None = None) -> selector.EntitySelector: return selector.EntitySelector(selector.EntitySelectorConfig(domain=domain) if device_class is None else selector.EntitySelectorConfig(domain=domain, device_class=device_class))
def _number_selector(min_val: float, max_val: float, step: float, unit: str | None = None) -> selector.NumberSelector:
    return selector.NumberSelector(selector.NumberSelectorConfig(min=min_val, max=max_val, step=step, mode=selector.NumberSelectorMode.BOX) if unit is None else selector.NumberSelectorConfig(min=min_val, max=max_val, step=step, mode=selector.NumberSelectorMode.BOX, unit_of_measurement=unit))


_ENTITY_SELECTORS = {c.CONF_CLIMATE_ENTITY_ID: _entity_selector("climate"), c.CONF_GENERATION_ENTITY_ID: _entity_selector("sensor", "power"), c.CONF_GRID_ENTITY_ID: _entity_selector("sensor", "power"), c.CONF_TEMPERATURE_ENTITY_ID: _entity_selector("sensor", "temperature"), c.CONF_HUMIDITY_ENTITY_ID: _entity_selector("sensor", "humidity"), c.CONF_BATTERY_POWER_ENTITY_ID: _entity_selector("sensor", "power"), c.CONF_BATTERY_SOC_ENTITY_ID: _entity_selector("sensor", "battery"), c.CONF_OCCUPANCY_ENTITY_ID: _entity_selector(list(_OCCUPANCY_DOMAINS))}
_NUMBER_FIELDS = ((c.CONF_AIRCON_TIMER_DURATION, c.DEFAULT_AIRCON_TIMER_DURATION, _number_selector(1, 180, 1, "min")), (c.CONF_EVAL_INTERVAL, c.DEFAULT_EVAL_INTERVAL, _number_selector(60, 3600, 60, "s")), (c.CONF_SMOOTHING_WINDOW, c.DEFAULT_SMOOTHING_WINDOW, _number_selector(1, 10, 1)), (c.CONF_GENERATION_COOL_THRESHOLD, c.DEFAULT_GENERATION_COOL_THRESHOLD, _number_selector(0, 20000, 100, "W")), (c.CONF_GENERATION_DRY_THRESHOLD, c.DEFAULT_GENERATION_DRY_THRESHOLD, _number_selector(0, 20000, 100, "W")), (c.CONF_GRID_USAGE_DELAY, c.DEFAULT_GRID_USAGE_DELAY, _number_selector(0, 5, 1)), (c.CONF_REACTIVATE_DELAY_MINUTES, c.DEFAULT_REACTIVATE_DELAY_MINUTES, _number_selector(0, 300, 0.1, "min")), (c.CONF_SOLAR_RUN_ON_MINUTES, c.DEFAULT_SOLAR_RUN_ON_MINUTES, _number_selector(0, 240, 1, "min")), (c.CONF_AFTERNOON_ENERGY_BUDGET, c.DEFAULT_AFTERNOON_ENERGY_BUDGET, _number_selector(0.1, 20, 0.1, "kWh")), (c.CONF_AFTERNOON_BATTERY_RESERVE, c.DEFAULT_AFTERNOON_BATTERY_RESERVE, _number_selector(0, 100, 1, "%")))
_OPTIONS_ENTITY_FIELDS: tuple[str, ...] = (c.CONF_CLIMATE_ENTITY_ID, c.CONF_GENERATION_ENTITY_ID, c.CONF_GRID_ENTITY_ID, c.CONF_TEMPERATURE_ENTITY_ID, c.CONF_HUMIDITY_ENTITY_ID)
_OPTIONAL_OPTIONS_KEYS = (*c.OPTIONAL_ENTITY_KEYS, c.CONF_AFTERNOON_FORECAST_CONFIG_ENTRY_ID)


def _initial_options() -> dict[str, int | float | str]: return {key: default for key, default, _selector in _NUMBER_FIELDS}


def _schema(required: tuple[str, ...]) -> vol.Schema:
    return vol.Schema({vol.Required(key): _ENTITY_SELECTORS[key] for key in required})


def _validate_entities(
    hass: HomeAssistant,
    user_input: dict[str, Any],
    required_keys: list[str],
    check_domains: bool = True,
) -> dict[str, str]:
    for key in required_keys:
        entity_id = str(user_input[key])
        if not (state := hass.states.get(entity_id)): return {"base": "entity_not_found"}
        if entity_id.startswith(_HOME_RULES_PREFIXES): return {"base": "invalid_entity_selection"}
        if key in _POWER_KEYS:
            try: UnitOfPower(str(state.attributes.get("unit_of_measurement", "")).strip())
            except ValueError: return {"base": "invalid_power_unit"}
        if key == c.CONF_BATTERY_SOC_ENTITY_ID and str(state.attributes.get("unit_of_measurement", "")).strip() != "%": return {"base": "invalid_percentage_unit"}
        if check_domains and key == c.CONF_CLIMATE_ENTITY_ID and not entity_id.startswith("climate."): return {"base": "invalid_climate_entity"}
        if check_domains and key == c.CONF_OCCUPANCY_ENTITY_ID and not entity_id.startswith(tuple(f"{domain}." for domain in _OCCUPANCY_DOMAINS)): return {"base": "invalid_occupancy_entity"}
        if check_domains and key not in (c.CONF_CLIMATE_ENTITY_ID, c.CONF_OCCUPANCY_ENTITY_ID) and not entity_id.startswith("sensor."): return {"base": "invalid_sensor_entity"}
    return {}


class HomeRulesConfigFlow(ConfigFlow, domain=c.DOMAIN):
    VERSION = 3

    def __init__(self) -> None: self._data: dict[str, Any] = {}
    @staticmethod
    def async_get_options_flow(_config_entry: ConfigEntry) -> HomeRulesOptionsFlow: return HomeRulesOptionsFlow()

    async def _step(
        self,
        step_id: str,
        user_input: dict[str, Any] | None,
        required: tuple[str, ...],
        *,
        next_step: str | None = None,
    ) -> ConfigFlowResult:
        errors = _validate_entities(self.hass, user_input, list(required)) if user_input else {}
        if not user_input or errors: return self.async_show_form(step_id=step_id, data_schema=_schema(required), errors=errors)
        self._data.update(user_input)
        return await getattr(self, f"async_step_{next_step}")() if next_step else self.async_create_entry(title="Home Rules", data=self._data, options=_initial_options())

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.async_set_unique_id(c.DOMAIN); self._abort_if_unique_id_configured(); return await self._step("user", user_input, (c.CONF_CLIMATE_ENTITY_ID,), next_step="solar")

    async def async_step_solar(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._step("solar", user_input, (c.CONF_GENERATION_ENTITY_ID, c.CONF_GRID_ENTITY_ID), next_step="comfort")

    async def async_step_comfort(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._step("comfort", user_input, (c.CONF_TEMPERATURE_ENTITY_ID, c.CONF_HUMIDITY_ENTITY_ID))


class HomeRulesOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors = _validate_entities(self.hass, user_input, [*_OPTIONS_ENTITY_FIELDS, *(k for k in c.OPTIONAL_ENTITY_KEYS if user_input.get(k))]) if user_input else {}
        if user_input and not errors: return self.async_create_entry(data={**{k: v for k, v in self.config_entry.options.items() if k not in _OPTIONAL_OPTIONS_KEYS and k != c.CONF_MANUAL_COOLING_BEHAVIOUR}, **user_input})  # optional inputs are cleared by omission
        cur = self.config_entry.options
        notify_services = {f"notify.{name}" for name in self.hass.services.async_services_for_domain("notify")}
        if current_notify := str(cur.get(c.CONF_NOTIFICATION_SERVICE, "")).strip(): notify_services.add(current_notify)
        if current_comfort_notify := str(cur.get(c.CONF_COMFORT_NOTIFICATION_SERVICE, "")).strip(): notify_services.add(current_comfort_notify)
        for service in cur.get(c.CONF_FULL_STATUS_NOTIFICATION_SERVICES, []): notify_services.add(str(service))
        notify_options = cast(list[SelectOptionDict], [{"label": "Disabled", "value": ""}] + [{"label": service, "value": service} for service in sorted(notify_services)])
        schema: dict[Any, Any] = {vol.Required(key, default=cur.get(key, self.config_entry.data.get(key, ""))): _ENTITY_SELECTORS[key] for key in _OPTIONS_ENTITY_FIELDS}
        schema.update({vol.Optional(key, description={"suggested_value": cur[key]} if cur.get(key) else None): _ENTITY_SELECTORS[key] for key in c.OPTIONAL_ENTITY_KEYS})
        schema[vol.Optional(c.CONF_AFTERNOON_FORECAST_CONFIG_ENTRY_ID, description={"suggested_value": cur[c.CONF_AFTERNOON_FORECAST_CONFIG_ENTRY_ID]} if cur.get(c.CONF_AFTERNOON_FORECAST_CONFIG_ENTRY_ID) else None)] = _FORECAST_ENTRY_SELECTOR
        schema[vol.Required(c.CONF_AFTERNOON_READY_BY, default=cur.get(c.CONF_AFTERNOON_READY_BY, c.DEFAULT_AFTERNOON_READY_BY))] = selector.TimeSelector()
        schema[vol.Optional(c.CONF_BATTERY_INVERT, default=bool(cur.get(c.CONF_BATTERY_INVERT, False)))] = selector.BooleanSelector()
        schema.update({vol.Required(key, default=cur.get(key, default)): sel for key, default, sel in _NUMBER_FIELDS})
        schema[vol.Optional(c.CONF_GRID_INVERT, default=bool(cur.get(c.CONF_GRID_INVERT, False)))] = selector.BooleanSelector()
        schema[vol.Optional(c.CONF_NOTIFICATION_SERVICE, default=cur.get(c.CONF_NOTIFICATION_SERVICE, ""))] = selector.SelectSelector(selector.SelectSelectorConfig(options=notify_options))
        comfort_default = str(cur.get(c.CONF_COMFORT_NOTIFICATION_SERVICE, "notify.family" if "notify.family" in notify_services else cur.get(c.CONF_NOTIFICATION_SERVICE, "")))
        schema[vol.Optional(c.CONF_COMFORT_NOTIFICATION_SERVICE, default=comfort_default)] = selector.SelectSelector(selector.SelectSelectorConfig(options=notify_options))
        schema[vol.Optional(c.CONF_FULL_STATUS_NOTIFICATION_SERVICES, default=list(cur.get(c.CONF_FULL_STATUS_NOTIFICATION_SERVICES, [])))] = selector.SelectSelector(selector.SelectSelectorConfig(options=notify_options, multiple=True))
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema), errors=errors)
