from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime, time
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity, BinarySensorEntityDescription
from homeassistant.components.button import ButtonEntity
from homeassistant.components.number import NumberEntity, NumberEntityDescription, NumberMode
from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription
from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.components.time import TimeEntity, TimeEntityDescription
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import const as c
from .coordinator import HomeRulesConfigEntry, HomeRulesCoordinator

_DIAG, _CONF, _TS, _DUR = EntityCategory.DIAGNOSTIC, EntityCategory.CONFIG, SensorDeviceClass.TIMESTAMP, SensorDeviceClass.DURATION
_RECENT_DECISION_FIELDS = (
    "time",
    "trigger",
    "current",
    "adjustment",
    "mode",
    "reason",
    "raw_generation",
    "smoothed_generation",
    "grid_usage",
    "temperature",
    "humidity",
    "battery_discharge",
    "battery_soc",
    "someone_home",
    "solar_forecast_recovery",
    "shade_phase",
    "shade_decision",
    "shade_manual_override",
    "shade_room_in_use",
    "shade_owned_closed",
    "shade_restore_prompt",
    "shade_restore_prompt_expires_at",
)
_ENTITY_IDS = {
    "mode": f"sensor.{c.DOMAIN}_mode",
    "adjustment": f"sensor.{c.DOMAIN}_action",
    "timer_finishes_at": f"sensor.{c.DOMAIN}_timer_countdown",
    "temperature_cool": f"number.{c.DOMAIN}_cool_setpoint",
    "temperature_threshold": f"number.{c.DOMAIN}_temperature_threshold",
    c.CONF_STOP_AT_COMFORT_TEMPERATURE: f"switch.{c.DOMAIN}_{c.CONF_STOP_AT_COMFORT_TEMPERATURE}",
    c.CONF_SHADE_ENABLED: f"switch.{c.DOMAIN}_{c.CONF_SHADE_ENABLED}",
    "power_policy": f"select.{c.DOMAIN}_power_policy",
}
type Entry = HomeRulesConfigEntry
type Coord = HomeRulesCoordinator


@dataclass(frozen=True, kw_only=True)
class NumberDescription(NumberEntityDescription):
    conf_key: str
    default: float


@dataclass(frozen=True, kw_only=True)
class ShadeTimeDescription(TimeEntityDescription):
    arc_key: str


@dataclass(frozen=True, kw_only=True)
class SelectDescription(SelectEntityDescription):
    current: Callable[[Coord], str]
    select: Callable[[Coord, str], Coroutine[Any, Any, None]]


SENSORS = (
    SensorEntityDescription(key="mode", translation_key="mode"),
    SensorEntityDescription(key="adjustment", translation_key="adjustment"),
    SensorEntityDescription(key="decision", translation_key="decision", entity_category=_DIAG),
    SensorEntityDescription(key="last_evaluated", translation_key="last_evaluated", device_class=_TS, entity_category=_DIAG),
    SensorEntityDescription(key="last_changed", translation_key="last_changed", device_class=_TS, entity_category=_DIAG),
    SensorEntityDescription(key="timer_finishes_at", translation_key="timer_finishes_at", device_class=_DUR, native_unit_of_measurement=UnitOfTime.SECONDS, entity_category=_DIAG),
    SensorEntityDescription(key="shade_phase", translation_key="shade_phase", entity_category=_DIAG),
    SensorEntityDescription(key="shade_decision", translation_key="shade_decision", entity_category=_DIAG),
)
BINARY_SENSORS = tuple(BinarySensorEntityDescription(key=k, translation_key=k, entity_category=_DIAG) for k in ("solar_available", "auto_mode"))
SWITCHES = tuple(
    SwitchEntityDescription(key=k, translation_key=k, entity_category=_CONF)
    for k in ("cooling_enabled", "dry_mode_enabled", c.CONF_ONLY_COOL_WHEN_HOME, c.CONF_STOP_AT_COMFORT_TEMPERATURE, c.CONF_SHADE_ENABLED)
)
SELECTS = (
    SelectDescription(
        key="control_mode",
        translation_key="control_mode",
        entity_category=_CONF,
        options=[m.value for m in c.ControlMode],
        current=lambda co: co.control_mode.value,
        select=lambda co, opt: co.async_set_mode(c.ControlMode(opt)),
    ),
    SelectDescription(
        key=c.CONF_POWER_POLICY,
        translation_key=c.CONF_POWER_POLICY,
        entity_category=_CONF,
        options=[p.value for p in c.PowerPolicy],
        current=lambda co: co.power_policy.value,
        select=lambda co, opt: co.async_set_power_policy(c.PowerPolicy(opt)),
    ),
)
NUMBERS = tuple(
    NumberDescription(
        key=k, translation_key=k, native_min_value=mn, native_max_value=mx, native_step=st, native_unit_of_measurement=u, entity_category=_CONF, conf_key=ck, default=d
    )
    for k, mn, mx, st, u, ck, d in (
        ("temperature_threshold", c.MIN_TEMPERATURE, c.MAX_TEMPERATURE, 0.5, "°C", c.CONF_TEMPERATURE_THRESHOLD, c.DEFAULT_TEMPERATURE_THRESHOLD),
        ("temperature_cool", c.MIN_TEMPERATURE, c.MAX_TEMPERATURE, 0.5, "°C", c.CONF_TEMPERATURE_COOL, c.DEFAULT_TEMPERATURE_COOL),
        (c.CONF_SHADE_OVERLAP_MINUTES, 0, 120, 1, "min", c.CONF_SHADE_OVERLAP_MINUTES, c.DEFAULT_SHADE_OVERLAP_MINUTES),
    )
)
SHADE_TIMES = tuple(ShadeTimeDescription(key=f"{arc}_sun_arc", translation_key=f"{arc}_sun_arc", entity_category=_CONF, arc_key=arc) for arc in ("morning", "afternoon", "evening"))


class HomeRulesEntity(CoordinatorEntity[HomeRulesCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, entry: Entry, coordinator: Coord, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(c.DOMAIN, entry.entry_id)}, name="Home Rules")
        if key in _ENTITY_IDS:
            self.entity_id = _ENTITY_IDS[key]


class HomeRulesSensor(HomeRulesEntity, SensorEntity):
    def __init__(self, entry: Entry, coordinator: Coord, description: SensorEntityDescription) -> None:
        super().__init__(entry, coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> str | int | datetime | None:
        key = self.entity_description.key
        value: object = getattr(self.coordinator.data, key)
        if key == "timer_finishes_at":
            return max(0, int((value - dt_util.utcnow()).total_seconds())) if isinstance(value, datetime) else 0
        if self.entity_description.device_class == _TS:
            return None if value is None else (value if isinstance(value, datetime) else dt_util.parse_datetime(str(value)))
        return str(value.value if hasattr(value, "value") else value)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.key != "decision":
            return None
        recent = [{k: r[k] for k in _RECENT_DECISION_FIELDS if k in r} for r in self.coordinator.recent_evaluations[1:11]]
        return {**self.coordinator.last_evaluation, "recent": recent}


class HomeRulesBinarySensor(HomeRulesEntity, BinarySensorEntity):
    def __init__(self, entry: Entry, coordinator: Coord, description: BinarySensorEntityDescription) -> None:
        super().__init__(entry, coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool:
        return bool(getattr(self.coordinator.data, self.entity_description.key))


class HomeRulesSelect(HomeRulesEntity, SelectEntity):
    entity_description: SelectDescription

    def __init__(self, entry: Entry, coordinator: Coord, description: SelectDescription) -> None:
        super().__init__(entry, coordinator, description.key)
        self.entity_description = description

    @property
    def current_option(self) -> str:
        return self.entity_description.current(self.coordinator)

    async def async_select_option(self, option: str) -> None:
        await self.entity_description.select(self.coordinator, option)
        self.async_write_ha_state()


class HomeRulesSwitch(HomeRulesEntity, SwitchEntity):
    def __init__(self, entry: Entry, coordinator: Coord, description: SwitchEntityDescription) -> None:
        super().__init__(entry, coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool:
        return bool(getattr(self.coordinator, self.entity_description.key))

    async def async_turn_on(self, **kwargs: object) -> None:
        await self.coordinator.async_set_control(self.entity_description.key, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: object) -> None:
        await self.coordinator.async_set_control(self.entity_description.key, False)
        self.async_write_ha_state()


class HomeRulesEvaluateButton(HomeRulesEntity, ButtonEntity):
    _attr_translation_key = "evaluate_now"

    def __init__(self, entry: Entry, coordinator: Coord) -> None:
        super().__init__(entry, coordinator, "evaluate")

    async def async_press(self) -> None:
        await self.coordinator.async_run_evaluation("manual")


class HomeRulesNumberEntity(HomeRulesEntity, NumberEntity):
    entity_description: NumberDescription
    _attr_mode = NumberMode.BOX

    def __init__(self, entry: Entry, coordinator: Coord, description: NumberDescription) -> None:
        super().__init__(entry, coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> float:
        if self.entity_description.conf_key == c.CONF_SHADE_OVERLAP_MINUTES:
            return self.coordinator.shade_overlap_minutes
        return self.coordinator.get_parameter(self.entity_description.conf_key, self.entity_description.default)

    async def async_set_native_value(self, value: float) -> None:
        if self.entity_description.conf_key == c.CONF_SHADE_OVERLAP_MINUTES:
            await self.coordinator._shade.set_overlap(value)
        else:
            await self.coordinator.async_set_parameter(self.entity_description.conf_key, value)
        self.async_write_ha_state()


class HomeRulesShadeTimeEntity(HomeRulesEntity, TimeEntity):
    entity_description: ShadeTimeDescription

    def __init__(self, entry: Entry, coordinator: Coord, description: ShadeTimeDescription) -> None:
        super().__init__(entry, coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> time:
        return self.coordinator._shade.arc_time(self.entity_description.arc_key)

    @property
    def extra_state_attributes(self) -> dict[str, float]:
        return self.coordinator._shade.arc_attributes(self.entity_description.arc_key)

    async def async_set_value(self, value: time) -> None:
        await self.coordinator._shade.set_arc_time(self.entity_description.arc_key, value)
        self.async_write_ha_state()


async def async_setup_sensor_entry(hass: HomeAssistant, entry: Entry, add: AddEntitiesCallback) -> None:
    add(HomeRulesSensor(entry, entry.runtime_data, d) for d in SENSORS)


async def async_setup_binary_sensor_entry(hass: HomeAssistant, entry: Entry, add: AddEntitiesCallback) -> None:
    add(HomeRulesBinarySensor(entry, entry.runtime_data, d) for d in BINARY_SENSORS)


async def async_setup_select_entry(hass: HomeAssistant, entry: Entry, add: AddEntitiesCallback) -> None:
    add(HomeRulesSelect(entry, entry.runtime_data, d) for d in SELECTS)


async def async_setup_switch_entry(hass: HomeAssistant, entry: Entry, add: AddEntitiesCallback) -> None:
    add(HomeRulesSwitch(entry, entry.runtime_data, d) for d in SWITCHES)


async def async_setup_button_entry(hass: HomeAssistant, entry: Entry, add: AddEntitiesCallback) -> None:
    add([HomeRulesEvaluateButton(entry, entry.runtime_data)])


async def async_setup_number_entry(hass: HomeAssistant, entry: Entry, add: AddEntitiesCallback) -> None:
    add(HomeRulesNumberEntity(entry, entry.runtime_data, d) for d in NUMBERS)


async def async_setup_time_entry(hass: HomeAssistant, entry: Entry, add: AddEntitiesCallback) -> None:
    add(HomeRulesShadeTimeEntity(entry, entry.runtime_data, d) for d in SHADE_TIMES)
