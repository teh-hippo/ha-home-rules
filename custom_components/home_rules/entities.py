# fmt: off
# ruff: noqa: E501, E701, E702

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity, BinarySensorEntityDescription
from homeassistant.components.button import ButtonEntity
from homeassistant.components.number import NumberEntity, NumberEntityDescription, NumberMode
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription
from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import const as c
from .coordinator import HomeRulesConfigEntry, HomeRulesCoordinator

_DIAG, _CONF, _TS, _DUR = EntityCategory.DIAGNOSTIC, EntityCategory.CONFIG, SensorDeviceClass.TIMESTAMP, SensorDeviceClass.DURATION
type Entry = HomeRulesConfigEntry
type Coord = HomeRulesCoordinator
_ENTITY_IDS = {"mode": f"sensor.{c.DOMAIN}_mode", "adjustment": f"sensor.{c.DOMAIN}_action", "timer_finishes_at": f"sensor.{c.DOMAIN}_timer_countdown", "temperature_cool": f"number.{c.DOMAIN}_cool_setpoint", "temperature_threshold": f"number.{c.DOMAIN}_temperature_threshold", c.CONF_STOP_AT_COMFORT_TEMPERATURE: f"switch.{c.DOMAIN}_{c.CONF_STOP_AT_COMFORT_TEMPERATURE}", "power_policy": f"select.{c.DOMAIN}_power_policy", c.CONF_ALLOW_AWAY_BATTERY_COOLING: f"switch.{c.DOMAIN}_{c.CONF_ALLOW_AWAY_BATTERY_COOLING}", c.CONF_BATTERY_RESERVE_THRESHOLD: f"number.{c.DOMAIN}_{c.CONF_BATTERY_RESERVE_THRESHOLD}", c.CONF_AFTERNOON_COOLING_ENABLED: f"switch.{c.DOMAIN}_{c.CONF_AFTERNOON_COOLING_ENABLED}", c.CONF_AFTERNOON_ENERGY_BUDGET: f"number.{c.DOMAIN}_{c.CONF_AFTERNOON_ENERGY_BUDGET}", c.CONF_AFTERNOON_BATTERY_RESERVE: f"number.{c.DOMAIN}_{c.CONF_AFTERNOON_BATTERY_RESERVE}"}


def _sensor(key: str, **kwargs: Any) -> SensorEntityDescription: return SensorEntityDescription(key=key, translation_key=key, **kwargs)


SENSORS = (
    _sensor("mode"),
    _sensor("adjustment"),
    _sensor("decision", entity_category=_DIAG),
    _sensor("last_evaluated", device_class=_TS, entity_category=_DIAG),
    _sensor("last_changed", device_class=_TS, entity_category=_DIAG),
    _sensor("timer_finishes_at", device_class=_DUR, native_unit_of_measurement=UnitOfTime.SECONDS, entity_category=_DIAG),
)
BINARY_SENSORS = (
    BinarySensorEntityDescription(key="solar_available", translation_key="solar_available", entity_category=_DIAG),
    BinarySensorEntityDescription(key="auto_mode", translation_key="auto_mode", entity_category=_DIAG),
)
SWITCHES = tuple(SwitchEntityDescription(key=k, translation_key=k, entity_category=_CONF) for k in ("cooling_enabled", "dry_mode_enabled", c.CONF_ONLY_COOL_WHEN_HOME, c.CONF_ALLOW_AWAY_BATTERY_COOLING, c.CONF_AFTERNOON_COOLING_ENABLED, c.CONF_STOP_AT_COMFORT_TEMPERATURE, c.CONF_AUTOMATIC_TARGET_NOTIFICATIONS))


class HomeRulesEntity(CoordinatorEntity[HomeRulesCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, entry: Entry, coordinator: Coord, key: str) -> None:
        super().__init__(coordinator); self._attr_unique_id = f"{entry.entry_id}_{key}"; self._attr_device_info = DeviceInfo(identifiers={(c.DOMAIN, entry.entry_id)}, name="Home Rules")
        if key in _ENTITY_IDS: self.entity_id = _ENTITY_IDS[key]


class HomeRulesSensor(HomeRulesEntity, SensorEntity):
    def __init__(self, entry: Entry, coordinator: Coord, description: SensorEntityDescription) -> None:
        super().__init__(entry, coordinator, description.key); self.entity_description = description

    @property
    def native_value(self) -> str | int | datetime | None:
        key = self.entity_description.key
        value: object = getattr(self.coordinator.data, key)
        if key == "timer_finishes_at":
            if not isinstance(value, datetime): return 0
            return max(0, int((value - dt_util.utcnow()).total_seconds()))
        if self.entity_description.device_class == _TS:
            return None if value is None else value if isinstance(value, datetime) else dt_util.parse_datetime(str(value))
        return str(value.value if hasattr(value, "value") else value)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        key = self.entity_description.key
        if key == "decision": return {**self.coordinator.last_evaluation, "recent": self.coordinator.recent_evaluations[:10]}
        return None


class HomeRulesBinarySensor(HomeRulesEntity, BinarySensorEntity):
    def __init__(self, entry: Entry, coordinator: Coord, description: BinarySensorEntityDescription) -> None:
        super().__init__(entry, coordinator, description.key); self.entity_description = description

    @property
    def is_on(self) -> bool: return bool(getattr(self.coordinator.data, self.entity_description.key))


class HomeRulesModeSelect(HomeRulesEntity, SelectEntity):
    _attr_translation_key = "control_mode"
    _attr_options = [mode.value for mode in c.ControlMode]
    _attr_entity_category = _CONF

    def __init__(self, entry: Entry, coordinator: Coord) -> None: super().__init__(entry, coordinator, "control_mode")
    @property
    def current_option(self) -> str: return self.coordinator.control_mode.value
    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_mode(c.ControlMode(option)); self.async_write_ha_state()


class HomeRulesSwitch(HomeRulesEntity, SwitchEntity):
    def __init__(self, entry: Entry, coordinator: Coord, description: SwitchEntityDescription) -> None:
        super().__init__(entry, coordinator, description.key); self.entity_description = description

    @property
    def is_on(self) -> bool: return bool(getattr(self.coordinator, self.entity_description.key))
    async def async_turn_on(self, **kwargs: object) -> None:
        await self.coordinator.async_set_control(self.entity_description.key, True); self.async_write_ha_state()
    async def async_turn_off(self, **kwargs: object) -> None:
        await self.coordinator.async_set_control(self.entity_description.key, False); self.async_write_ha_state()


class HomeRulesPowerPolicySelect(HomeRulesEntity, SelectEntity):
    _attr_translation_key = c.CONF_POWER_POLICY
    _attr_options = [policy.value for policy in c.PowerPolicy]
    _attr_entity_category = _CONF

    def __init__(self, entry: Entry, coordinator: Coord) -> None: super().__init__(entry, coordinator, c.CONF_POWER_POLICY)
    @property
    def current_option(self) -> str: return self.coordinator.power_policy.value
    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_power_policy(c.PowerPolicy(option)); self.async_write_ha_state()


class HomeRulesEvaluateButton(HomeRulesEntity, ButtonEntity):
    _attr_translation_key = "evaluate_now"

    def __init__(self, entry: Entry, coordinator: Coord) -> None: super().__init__(entry, coordinator, "evaluate")
    async def async_press(self) -> None: await self.coordinator.async_run_evaluation("manual")


@dataclass(frozen=True)
class NumberDescription(NumberEntityDescription):
    conf_key: str = ""
    default: float = 0.0


def _num(key: str, min_v: float, max_v: float, step: float, unit: str, conf: str, default: float) -> NumberDescription:
    return NumberDescription(key=key, translation_key=key, native_min_value=min_v, native_max_value=max_v, native_step=step, native_unit_of_measurement=unit, entity_category=_CONF, conf_key=conf, default=default)


NUMBERS = tuple(
    _num(*spec)
    for spec in (
        ("temperature_threshold", c.MIN_TEMPERATURE, c.MAX_TEMPERATURE, 0.5, "°C", c.CONF_TEMPERATURE_THRESHOLD, c.DEFAULT_TEMPERATURE_THRESHOLD),
        ("temperature_cool", c.MIN_TEMPERATURE, c.MAX_TEMPERATURE, 0.5, "°C", c.CONF_TEMPERATURE_COOL, c.DEFAULT_TEMPERATURE_COOL),
        ("battery_full_threshold", 0, 100, 1, "%", c.CONF_BATTERY_FULL_THRESHOLD, c.DEFAULT_BATTERY_FULL_THRESHOLD),
        ("battery_reserve_threshold", 0, 100, 1, "%", c.CONF_BATTERY_RESERVE_THRESHOLD, c.DEFAULT_BATTERY_RESERVE_THRESHOLD),
        ("afternoon_energy_budget", 0.1, 20, 0.1, "kWh", c.CONF_AFTERNOON_ENERGY_BUDGET, c.DEFAULT_AFTERNOON_ENERGY_BUDGET),
        ("afternoon_battery_reserve", 0, 100, 1, "%", c.CONF_AFTERNOON_BATTERY_RESERVE, c.DEFAULT_AFTERNOON_BATTERY_RESERVE),
    )
)


class HomeRulesNumberEntity(HomeRulesEntity, NumberEntity):
    entity_description: NumberDescription
    _attr_mode = NumberMode.BOX

    def __init__(self, entry: Entry, coordinator: Coord, description: NumberDescription) -> None:
        super().__init__(entry, coordinator, description.key); self.entity_description = description

    @property
    def native_value(self) -> float: return self.coordinator.get_parameter(self.entity_description.conf_key, self.entity_description.default)
    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_parameter(self.entity_description.conf_key, value); self.async_write_ha_state()


async def async_setup_sensor_entry(hass: HomeAssistant, entry: Entry, add: AddEntitiesCallback) -> None: add(HomeRulesSensor(entry, entry.runtime_data, description) for description in SENSORS)
async def async_setup_binary_sensor_entry(hass: HomeAssistant, entry: Entry, add: AddEntitiesCallback) -> None: add(HomeRulesBinarySensor(entry, entry.runtime_data, description) for description in BINARY_SENSORS)
async def async_setup_select_entry(hass: HomeAssistant, entry: Entry, add: AddEntitiesCallback) -> None: add([HomeRulesModeSelect(entry, entry.runtime_data), HomeRulesPowerPolicySelect(entry, entry.runtime_data)])
async def async_setup_switch_entry(hass: HomeAssistant, entry: Entry, add: AddEntitiesCallback) -> None: add(HomeRulesSwitch(entry, entry.runtime_data, description) for description in SWITCHES)
async def async_setup_button_entry(hass: HomeAssistant, entry: Entry, add: AddEntitiesCallback) -> None: add([HomeRulesEvaluateButton(entry, entry.runtime_data)])
async def async_setup_number_entry(hass: HomeAssistant, entry: Entry, add: AddEntitiesCallback) -> None: add(HomeRulesNumberEntity(entry, entry.runtime_data, description) for description in NUMBERS)
