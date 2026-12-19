from typing import Any, cast

import probatio as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlowWithReload
from homeassistant.const import UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import section
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector
from homeassistant.helpers.selector import SelectOptionDict
from homeassistant.util.unit_conversion import DurationConverter

from . import const as c
from .notification_controller import mobile_app_live_activity_support

_POWER_KEYS = {c.CONF_GENERATION_ENTITY_ID, c.CONF_GRID_ENTITY_ID, c.CONF_BATTERY_POWER_ENTITY_ID}
_OCCUPANCY_DOMAINS = ("zone", "binary_sensor", "person", "device_tracker")
_SHADE_HOLD_DOMAINS = ("light",)
_DOMAIN_RULES: dict[str, tuple[tuple[str, ...], str]] = {
    c.CONF_CLIMATE_ENTITY_ID: (("climate",), "invalid_climate_entity"),
    c.CONF_OCCUPANCY_ENTITY_ID: (_OCCUPANCY_DOMAINS, "invalid_occupancy_entity"),
    c.CONF_SHADE_MORNING_COVER_ENTITY_ID: (("cover",), "invalid_shade_entity"),
    c.CONF_SHADE_AFTERNOON_COVER_ENTITY_ID: (("cover",), "invalid_shade_entity"),
    c.CONF_SHADE_ROOM_IN_USE_ENTITY_ID: (_SHADE_HOLD_DOMAINS, "invalid_shade_entity"),
    c.CONF_SHADE_WEATHER_ENTITY_ID: (("weather",), "invalid_shade_entity"),
    c.CONF_BATTERY_FULL_TIME_ENTITY_ID: (("sensor",), "invalid_timestamp_entity"),
    c.CONF_BATTERY_RUNTIME_ENTITY_ID: (("sensor",), "invalid_duration_entity"),
}
_FORECAST_SELECTOR = selector.ConfigEntrySelector(selector.ConfigEntrySelectorConfig(integration="forecast_solar"))


def _entity_sel(domain: str | list[str], device_class: str | None = None, *, exclude_entities: list[str] | None = None) -> selector.EntitySelector:
    cfg = selector.EntitySelectorConfig(domain=domain)
    if device_class is not None:
        cfg["device_class"] = device_class
    if exclude_entities:
        cfg["exclude_entities"] = exclude_entities
    return selector.EntitySelector(cfg)


def _num_sel(min_v: float, max_v: float, step: float, unit: str | None = None) -> selector.NumberSelector:
    mode = selector.NumberSelectorMode.BOX
    cfg = (
        selector.NumberSelectorConfig(min=min_v, max=max_v, step=step, mode=mode)
        if unit is None
        else selector.NumberSelectorConfig(min=min_v, max=max_v, step=step, mode=mode, unit_of_measurement=unit)
    )
    return selector.NumberSelector(cfg)


_ENTITY_SPECS: dict[str, tuple[str | list[str], str | None]] = {
    c.CONF_CLIMATE_ENTITY_ID: ("climate", None),
    c.CONF_GENERATION_ENTITY_ID: ("sensor", "power"),
    c.CONF_GRID_ENTITY_ID: ("sensor", "power"),
    c.CONF_TEMPERATURE_ENTITY_ID: ("sensor", "temperature"),
    c.CONF_HUMIDITY_ENTITY_ID: ("sensor", "humidity"),
    c.CONF_BATTERY_POWER_ENTITY_ID: ("sensor", "power"),
    c.CONF_BATTERY_SOC_ENTITY_ID: ("sensor", "battery"),
    c.CONF_BATTERY_FULL_TIME_ENTITY_ID: ("sensor", "timestamp"),
    c.CONF_BATTERY_RUNTIME_ENTITY_ID: ("sensor", "duration"),
    c.CONF_OCCUPANCY_ENTITY_ID: (list(_OCCUPANCY_DOMAINS), None),
    c.CONF_SHADE_MORNING_COVER_ENTITY_ID: ("cover", None),
    c.CONF_SHADE_AFTERNOON_COVER_ENTITY_ID: ("cover", None),
    c.CONF_SHADE_ROOM_IN_USE_ENTITY_ID: (list(_SHADE_HOLD_DOMAINS), None),
    c.CONF_SHADE_WEATHER_ENTITY_ID: ("weather", None),
}
_NUMBER_FIELDS = (
    (c.CONF_AIRCON_TIMER_DURATION, c.DEFAULT_AIRCON_TIMER_DURATION, _num_sel(1, 180, 1, "min")),
    (c.CONF_EVAL_INTERVAL, c.DEFAULT_EVAL_INTERVAL, _num_sel(60, 3600, 60, "s")),
    (c.CONF_SMOOTHING_WINDOW, c.DEFAULT_SMOOTHING_WINDOW, _num_sel(0, 60, 1, "min")),
    (c.CONF_GENERATION_COOL_THRESHOLD, c.DEFAULT_GENERATION_COOL_THRESHOLD, _num_sel(0, 20000, 100, "W")),
    (c.CONF_GENERATION_DRY_THRESHOLD, c.DEFAULT_GENERATION_DRY_THRESHOLD, _num_sel(0, 20000, 100, "W")),
    (c.CONF_GRID_USAGE_DELAY, c.DEFAULT_GRID_USAGE_DELAY, _num_sel(0, 5, 1)),
    (c.CONF_REACTIVATE_DELAY_MINUTES, c.DEFAULT_REACTIVATE_DELAY_MINUTES, _num_sel(c.DEFAULT_REACTIVATE_DELAY_MINUTES, 300, 0.1, "min")),
    (c.CONF_SOLAR_RUN_ON_MINUTES, c.DEFAULT_SOLAR_RUN_ON_MINUTES, _num_sel(0, 240, 1, "min")),
)
_OPTIONS_ENTITY_FIELDS = (c.CONF_CLIMATE_ENTITY_ID, c.CONF_GENERATION_ENTITY_ID, c.CONF_GRID_ENTITY_ID, c.CONF_TEMPERATURE_ENTITY_ID, c.CONF_HUMIDITY_ENTITY_ID)


def _resolve_entity_id(ent_reg: er.EntityRegistry, raw: str) -> str:
    return raw if "." in raw else (er.async_resolve_entity_id(ent_reg, raw) or raw)


def _validate_entities(hass: HomeAssistant, user_input: dict[str, Any], required_keys: list[str], *, own_entry_id: str | None = None) -> dict[str, str]:
    ent_reg = er.async_get(hass)
    own_entities = {entry.entity_id for entry in er.async_entries_for_config_entry(ent_reg, own_entry_id)} if own_entry_id else set()
    for key in required_keys:
        raw = str(user_input[key])
        entity_id = _resolve_entity_id(ent_reg, raw)
        user_input[key] = entity_id
        reg_entry = ent_reg.async_get(entity_id)
        if entity_id in own_entities or (reg_entry is not None and reg_entry.platform == c.DOMAIN):
            return {"base": "invalid_entity_selection"}
        if not (state := hass.states.get(entity_id)):
            return {"base": "entity_not_found"}
        domain = entity_id.partition(".")[0]
        allowed_domains, err = _DOMAIN_RULES.get(key, (("sensor",), "invalid_sensor_entity"))
        if domain not in allowed_domains:
            return {"base": err}
        unit = str(state.attributes.get("unit_of_measurement", "")).strip()
        if key in _POWER_KEYS:
            try:
                UnitOfPower(unit)
            except ValueError:
                return {"base": "invalid_power_unit"}
        if key == c.CONF_BATTERY_SOC_ENTITY_ID and unit != "%":
            return {"base": "invalid_percentage_unit"}
        if key == c.CONF_BATTERY_FULL_TIME_ENTITY_ID and state.attributes.get("device_class") != "timestamp":
            return {"base": "invalid_timestamp_entity"}
        if key == c.CONF_BATTERY_RUNTIME_ENTITY_ID and unit not in DurationConverter.VALID_UNITS:
            return {"base": "invalid_duration_entity"}
    return {}


class HomeRulesConfigFlow(ConfigFlow, domain=c.DOMAIN):
    VERSION = 6

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    @staticmethod
    def async_get_options_flow(_config_entry: ConfigEntry) -> HomeRulesOptionsFlow:
        return HomeRulesOptionsFlow()

    async def _step(self, step_id: str, user_input: dict[str, Any] | None, required: tuple[str, ...], *, next_step: str | None = None) -> ConfigFlowResult:
        submitted = dict(user_input) if user_input else None
        errors = _validate_entities(self.hass, submitted, list(required)) if submitted else {}
        if not submitted or errors:
            return self.async_show_form(step_id=step_id, data_schema=vol.Schema({vol.Required(k): _entity_sel(*_ENTITY_SPECS[k]) for k in required}), errors=errors)
        self._data.update(submitted)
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


class HomeRulesOptionsFlow(OptionsFlowWithReload):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        submitted: dict[str, Any] | None = None
        shade_keys: list[str] = []
        if user_input:
            submitted = dict(user_input)
            if c.CONF_SHADE_SECTION in submitted:
                shade_values = dict(submitted.pop(c.CONF_SHADE_SECTION, {}))
            else:
                shade_values = {k: self.config_entry.options[k] for k in (*c.SHADE_ENTITY_KEYS, c.CONF_SHADE_OUTDOOR_THRESHOLD) if k in self.config_entry.options}
            shade_keys = [k for k in c.SHADE_ENTITY_KEYS if shade_values.get(k)]
            submitted.update(shade_values)
        errors = (
            _validate_entities(
                self.hass,
                submitted,
                [*_OPTIONS_ENTITY_FIELDS, *(k for k in c.OPTIONAL_ENTITY_KEYS if submitted.get(k)), *shade_keys],
                own_entry_id=self.config_entry.entry_id,
            )
            if submitted
            else {}
        )
        if (
            submitted
            and not errors
            and submitted.get(c.CONF_SHADE_MORNING_COVER_ENTITY_ID)
            and submitted.get(c.CONF_SHADE_MORNING_COVER_ENTITY_ID) == submitted.get(c.CONF_SHADE_AFTERNOON_COVER_ENTITY_ID)
        ):
            errors = {"base": "invalid_shade_entity"}
        if submitted and not errors:
            return self.async_create_entry(data=submitted)

        cur = self.config_entry.options
        own_entities = [entry.entity_id for entry in er.async_entries_for_config_entry(er.async_get(self.hass), self.config_entry.entry_id)]
        notify_services = {
            f"notify.{name}"
            for name in self.hass.services.async_services_for_domain("notify")
            if name.startswith("mobile_app_") and mobile_app_live_activity_support(self.hass, f"notify.{name}") is True
        }
        notify_services.update(str(s) for s in cur.get(c.CONF_FULL_STATUS_NOTIFICATION_SERVICES, []))
        notify_options = cast(list[SelectOptionDict], [{"label": svc, "value": svc} for svc in sorted(notify_services)])

        def _opt(key: str) -> Any:
            return vol.Optional(key, description={"suggested_value": cur[key]} if cur.get(key) else None)

        def _sel(key: str) -> selector.EntitySelector:
            return _entity_sel(*_ENTITY_SPECS[key], exclude_entities=own_entities)

        schema: dict[Any, Any] = {vol.Required(k, default=cur.get(k, self.config_entry.data.get(k, ""))): _sel(k) for k in _OPTIONS_ENTITY_FIELDS}
        schema.update({_opt(k): _sel(k) for k in c.OPTIONAL_ENTITY_KEYS})
        schema[_opt(c.CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID)] = _FORECAST_SELECTOR
        schema[vol.Optional(c.CONF_BATTERY_INVERT, default=bool(cur.get(c.CONF_BATTERY_INVERT, False)))] = selector.BooleanSelector()
        schema.update({vol.Required(k, default=cur.get(k, d)): sel for k, d, sel in _NUMBER_FIELDS})
        schema[vol.Optional(c.CONF_GRID_INVERT, default=bool(cur.get(c.CONF_GRID_INVERT, False)))] = selector.BooleanSelector()
        schema[vol.Optional(c.CONF_FULL_STATUS_NOTIFICATION_SERVICES, default=list(cur.get(c.CONF_FULL_STATUS_NOTIFICATION_SERVICES, [])))] = selector.SelectSelector(
            selector.SelectSelectorConfig(options=notify_options, multiple=True)
        )
        shade_schema: dict[Any, Any] = {_opt(k): _sel(k) for k in c.SHADE_ENTITY_KEYS}
        shade_schema[vol.Required(c.CONF_SHADE_OUTDOOR_THRESHOLD, default=cur.get(c.CONF_SHADE_OUTDOOR_THRESHOLD, c.DEFAULT_SHADE_OUTDOOR_THRESHOLD))] = _num_sel(
            -30, 60, 0.5, "°C"
        )
        schema[vol.Optional(c.CONF_SHADE_SECTION)] = section(vol.Schema(shade_schema))
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema), errors=errors)
