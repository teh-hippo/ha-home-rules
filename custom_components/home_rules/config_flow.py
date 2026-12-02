from typing import Any, cast

import probatio as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import section
from homeassistant.helpers import selector
from homeassistant.helpers.selector import SelectOptionDict

from . import const as c
from .notification_controller import mobile_app_live_activity_support

_HOME_RULES_PREFIXES = tuple(f"{p}.{c.DOMAIN}_" for p in ("switch", "select", "sensor", "binary_sensor", "button", "number"))
_POWER_KEYS = {c.CONF_GENERATION_ENTITY_ID, c.CONF_GRID_ENTITY_ID, c.CONF_BATTERY_POWER_ENTITY_ID}
_OCCUPANCY_DOMAINS = ("person", "device_tracker", "zone")
_DOMAIN_RULES: dict[str, tuple[tuple[str, ...], str]] = {
    c.CONF_CLIMATE_ENTITY_ID: (("climate.",), "invalid_climate_entity"),
    c.CONF_OCCUPANCY_ENTITY_ID: (tuple(f"{d}." for d in _OCCUPANCY_DOMAINS), "invalid_occupancy_entity"),
    c.CONF_SHADE_MORNING_COVER_ENTITY_ID: (("cover.",), "invalid_shade_entity"),
    c.CONF_SHADE_AFTERNOON_COVER_ENTITY_ID: (("cover.",), "invalid_shade_entity"),
    c.CONF_SHADE_ROOM_IN_USE_ENTITY_ID: (("media_player.",), "invalid_shade_entity"),
}
_FORECAST_SELECTOR = selector.ConfigEntrySelector(selector.ConfigEntrySelectorConfig(integration="forecast_solar"))


def _entity_sel(domain: str | list[str], device_class: str | None = None) -> selector.EntitySelector:
    cfg = selector.EntitySelectorConfig(domain=domain) if device_class is None else selector.EntitySelectorConfig(domain=domain, device_class=device_class)
    return selector.EntitySelector(cfg)


def _num_sel(min_v: float, max_v: float, step: float, unit: str | None = None) -> selector.NumberSelector:
    mode = selector.NumberSelectorMode.BOX
    cfg = (
        selector.NumberSelectorConfig(min=min_v, max=max_v, step=step, mode=mode)
        if unit is None
        else selector.NumberSelectorConfig(min=min_v, max=max_v, step=step, mode=mode, unit_of_measurement=unit)
    )
    return selector.NumberSelector(cfg)


_ENTITY_SELECTORS = {
    c.CONF_CLIMATE_ENTITY_ID: _entity_sel("climate"),
    c.CONF_GENERATION_ENTITY_ID: _entity_sel("sensor", "power"),
    c.CONF_GRID_ENTITY_ID: _entity_sel("sensor", "power"),
    c.CONF_TEMPERATURE_ENTITY_ID: _entity_sel("sensor", "temperature"),
    c.CONF_HUMIDITY_ENTITY_ID: _entity_sel("sensor", "humidity"),
    c.CONF_BATTERY_POWER_ENTITY_ID: _entity_sel("sensor", "power"),
    c.CONF_BATTERY_SOC_ENTITY_ID: _entity_sel("sensor", "battery"),
    c.CONF_OCCUPANCY_ENTITY_ID: _entity_sel(list(_OCCUPANCY_DOMAINS)),
}
_SHADE_SELECTORS = {
    c.CONF_SHADE_MORNING_COVER_ENTITY_ID: _entity_sel("cover"),
    c.CONF_SHADE_AFTERNOON_COVER_ENTITY_ID: _entity_sel("cover"),
    c.CONF_SHADE_ROOM_IN_USE_ENTITY_ID: _entity_sel("media_player"),
}
_NUMBER_FIELDS = (
    (c.CONF_AIRCON_TIMER_DURATION, c.DEFAULT_AIRCON_TIMER_DURATION, _num_sel(1, 180, 1, "min")),
    (c.CONF_EVAL_INTERVAL, c.DEFAULT_EVAL_INTERVAL, _num_sel(60, 3600, 60, "s")),
    (c.CONF_SMOOTHING_WINDOW, c.DEFAULT_SMOOTHING_WINDOW, _num_sel(1, 10, 1)),
    (c.CONF_GENERATION_COOL_THRESHOLD, c.DEFAULT_GENERATION_COOL_THRESHOLD, _num_sel(0, 20000, 100, "W")),
    (c.CONF_GENERATION_DRY_THRESHOLD, c.DEFAULT_GENERATION_DRY_THRESHOLD, _num_sel(0, 20000, 100, "W")),
    (c.CONF_GRID_USAGE_DELAY, c.DEFAULT_GRID_USAGE_DELAY, _num_sel(0, 5, 1)),
    (c.CONF_REACTIVATE_DELAY_MINUTES, c.DEFAULT_REACTIVATE_DELAY_MINUTES, _num_sel(c.DEFAULT_REACTIVATE_DELAY_MINUTES, 300, 0.1, "min")),
    (c.CONF_SOLAR_RUN_ON_MINUTES, c.DEFAULT_SOLAR_RUN_ON_MINUTES, _num_sel(0, 240, 1, "min")),
)
_OPTIONS_ENTITY_FIELDS = (c.CONF_CLIMATE_ENTITY_ID, c.CONF_GENERATION_ENTITY_ID, c.CONF_GRID_ENTITY_ID, c.CONF_TEMPERATURE_ENTITY_ID, c.CONF_HUMIDITY_ENTITY_ID)


def _validate_entities(hass: HomeAssistant, user_input: dict[str, Any], required_keys: list[str], check_domains: bool = True) -> dict[str, str]:
    for key in required_keys:
        entity_id = str(user_input[key])
        if not (state := hass.states.get(entity_id)):
            return {"base": "entity_not_found"}
        if entity_id.startswith(_HOME_RULES_PREFIXES):
            return {"base": "invalid_entity_selection"}
        unit = str(state.attributes.get("unit_of_measurement", "")).strip()
        if key in _POWER_KEYS:
            try:
                UnitOfPower(unit)
            except ValueError:
                return {"base": "invalid_power_unit"}
        if key == c.CONF_BATTERY_SOC_ENTITY_ID and unit != "%":
            return {"base": "invalid_percentage_unit"}
        if check_domains:
            prefixes, err = _DOMAIN_RULES.get(key, (("sensor.",), "invalid_sensor_entity"))
            if not entity_id.startswith(prefixes):
                return {"base": err}
    return {}


class HomeRulesConfigFlow(ConfigFlow, domain=c.DOMAIN):
    VERSION = 6

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    @staticmethod
    def async_get_options_flow(_config_entry: ConfigEntry) -> HomeRulesOptionsFlow:
        return HomeRulesOptionsFlow()

    async def _step(self, step_id: str, user_input: dict[str, Any] | None, required: tuple[str, ...], *, next_step: str | None = None) -> ConfigFlowResult:
        errors = _validate_entities(self.hass, user_input, list(required)) if user_input else {}
        if not user_input or errors:
            return self.async_show_form(step_id=step_id, data_schema=vol.Schema({vol.Required(k): _ENTITY_SELECTORS[k] for k in required}), errors=errors)
        self._data.update(user_input)
        if next_step:
            return cast(ConfigFlowResult, await getattr(self, f"async_step_{next_step}")())
        return self.async_create_entry(title="Home Rules", data=self._data, options={k: d for k, d, _ in _NUMBER_FIELDS})

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.async_set_unique_id(c.DOMAIN)
        self._abort_if_unique_id_configured()
        return await self._step("user", user_input, (c.CONF_CLIMATE_ENTITY_ID,), next_step="solar")

    async def async_step_solar(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._step("solar", user_input, (c.CONF_GENERATION_ENTITY_ID, c.CONF_GRID_ENTITY_ID), next_step="comfort")

    async def async_step_comfort(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._step("comfort", user_input, (c.CONF_TEMPERATURE_ENTITY_ID, c.CONF_HUMIDITY_ENTITY_ID))


class HomeRulesOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        submitted: dict[str, Any] | None = None
        shade_keys: list[str] = []
        if user_input:
            submitted = dict(user_input)
            if c.CONF_SHADE_SECTION in submitted:
                shade_values = dict(submitted.pop(c.CONF_SHADE_SECTION, {}))
                shade_keys = [k for k in c.SHADE_ENTITY_KEYS if shade_values.get(k)]
            else:
                shade_values = {k: self.config_entry.options[k] for k in c.SHADE_ENTITY_KEYS if k in self.config_entry.options}
            submitted.update(shade_values)
        errors = _validate_entities(self.hass, submitted, [*_OPTIONS_ENTITY_FIELDS, *(k for k in c.OPTIONAL_ENTITY_KEYS if submitted.get(k)), *shade_keys]) if submitted else {}
        if submitted and not errors:
            return self.async_create_entry(data=submitted)

        cur = self.config_entry.options
        notify_services = {
            f"notify.{name}"
            for name in self.hass.services.async_services_for_domain("notify")
            if name.startswith("mobile_app_") and mobile_app_live_activity_support(self.hass, f"notify.{name}") is True
        }
        notify_services.update(str(s) for s in cur.get(c.CONF_FULL_STATUS_NOTIFICATION_SERVICES, []))
        notify_options = cast(list[SelectOptionDict], [{"label": svc, "value": svc} for svc in sorted(notify_services)])

        def _opt(key: str) -> Any:
            return vol.Optional(key, description={"suggested_value": cur[key]} if cur.get(key) else None)

        schema: dict[Any, Any] = {vol.Required(k, default=cur.get(k, self.config_entry.data.get(k, ""))): _ENTITY_SELECTORS[k] for k in _OPTIONS_ENTITY_FIELDS}
        schema.update({_opt(k): _ENTITY_SELECTORS[k] for k in c.OPTIONAL_ENTITY_KEYS})
        schema[_opt(c.CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID)] = _FORECAST_SELECTOR
        schema[vol.Optional(c.CONF_BATTERY_INVERT, default=bool(cur.get(c.CONF_BATTERY_INVERT, False)))] = selector.BooleanSelector()
        schema.update({vol.Required(k, default=cur.get(k, d)): sel for k, d, sel in _NUMBER_FIELDS})
        schema[vol.Optional(c.CONF_GRID_INVERT, default=bool(cur.get(c.CONF_GRID_INVERT, False)))] = selector.BooleanSelector()
        schema[vol.Optional(c.CONF_FULL_STATUS_NOTIFICATION_SERVICES, default=list(cur.get(c.CONF_FULL_STATUS_NOTIFICATION_SERVICES, [])))] = selector.SelectSelector(
            selector.SelectSelectorConfig(options=notify_options, multiple=True)
        )
        schema[vol.Optional(c.CONF_SHADE_SECTION)] = section(vol.Schema({_opt(k): sel for k, sel in _SHADE_SELECTORS.items()}))
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema), errors=errors)
