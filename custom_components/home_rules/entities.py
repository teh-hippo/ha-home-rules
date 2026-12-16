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
from homeassistant.const import MATCH_ALL, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_utc_time_change
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import const as c
from .coordinator import HomeRulesConfigEntry, HomeRulesCoordinator
from .decision_text import overview_heading, overview_text
from .rules import Comfort, HomeOutput
from .shade_rules import ShadePhase

_DIAG, _CONF, _TS, _ENUM = EntityCategory.DIAGNOSTIC, EntityCategory.CONFIG, SensorDeviceClass.TIMESTAMP, SensorDeviceClass.ENUM
_OUTPUT_OPTIONS = [o.value.lower().replace(" ", "_") for o in HomeOutput]
_SHADE_OPTIONS = [p.value for p in ShadePhase]
_DECISION_ATTRS = ("reason", "control_mode", "power_policy", "target_temperature", "fallback_inputs")
type Entry = HomeRulesConfigEntry
type Coord = HomeRulesCoordinator


def _to_enum_slug(value: object) -> str:
    raw = str(value.value if hasattr(value, "value") else value)
    return raw.lower().replace(" ", "_")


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
    SensorEntityDescription(key="mode", translation_key="mode", device_class=_ENUM, options=_OUTPUT_OPTIONS),
    SensorEntityDescription(key="adjustment", translation_key="adjustment", device_class=_ENUM, options=_OUTPUT_OPTIONS),
    SensorEntityDescription(key="decision", translation_key="decision", entity_category=_DIAG),
    SensorEntityDescription(key="comfort", translation_key="comfort", entity_category=_DIAG, device_class=_ENUM, options=[level.value for level in Comfort]),
    SensorEntityDescription(key="next_action", translation_key="next_action", entity_category=_DIAG, device_class=_ENUM, options=["none", "cool", "dry", "off"]),
    SensorEntityDescription(key="last_changed", translation_key="last_changed", device_class=_TS, entity_category=_DIAG),
    SensorEntityDescription(key="timer_finishes_at", translation_key="timer_finishes_at", device_class=_TS, entity_category=_DIAG),
    SensorEntityDescription(key="shade_phase", translation_key="shade_phase", device_class=_ENUM, options=_SHADE_OPTIONS, entity_category=_DIAG),
    SensorEntityDescription(key="shade_decision", translation_key="shade_decision", entity_category=_DIAG),
)
BINARY_SENSORS = tuple(BinarySensorEntityDescription(key=k, translation_key=k, entity_category=_DIAG) for k in ("solar_available", "auto_mode"))
SWITCHES = tuple(
    SwitchEntityDescription(key=k, translation_key=k, entity_category=_CONF)
    for k in ("cooling_enabled", "dry_mode_enabled", c.CONF_ONLY_COOL_WHEN_HOME, c.CONF_PRIORITISE_BATTERY, c.CONF_SHADE_ENABLED)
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
    SelectDescription(
        key=c.CONF_STOP_AT_COMFORT_TEMPERATURE,
        translation_key="at_ideal_temperature",
        entity_category=_CONF,
        options=["switch_off", "maintain"],
        current=lambda co: "switch_off" if co.stop_at_comfort_temperature else "maintain",
        select=lambda co, opt: co.async_set_control(c.CONF_STOP_AT_COMFORT_TEMPERATURE, opt == "switch_off"),
    ),
    SelectDescription(
        key=c.CONF_SHADE_TEMPERATURE_TARGET,
        translation_key=c.CONF_SHADE_TEMPERATURE_TARGET,
        entity_category=_CONF,
        options=[t.value for t in c.ShadeTemperatureTarget],
        current=lambda co: co._shade.temperature_target.value,
        select=lambda co, opt: co._shade.set_temperature_target(c.ShadeTemperatureTarget(opt)),
    ),
)
NUMBERS = tuple(
    NumberDescription(
        key=k, translation_key=k, native_min_value=mn, native_max_value=mx, native_step=st, native_unit_of_measurement=u, entity_category=_CONF, conf_key=ck, default=d
    )
    for k, mn, mx, st, u, ck, d in (
        ("temperature_threshold", c.MIN_TEMPERATURE, c.MAX_TEMPERATURE, 0.5, "°C", c.CONF_TEMPERATURE_THRESHOLD, c.DEFAULT_TEMPERATURE_THRESHOLD),
        ("temperature_cool", c.MIN_TEMPERATURE, c.MAX_TEMPERATURE, 0.5, "°C", c.CONF_TEMPERATURE_COOL, c.DEFAULT_TEMPERATURE_COOL),
        (c.CONF_WARM_TEMPERATURE, c.MIN_TEMPERATURE, c.MAX_TEMPERATURE, 0.5, "°C", c.CONF_WARM_TEMPERATURE, c.DEFAULT_WARM_TEMPERATURE),
        (c.CONF_SHADE_OVERLAP_MINUTES, 0, 120, 1, "min", c.CONF_SHADE_OVERLAP_MINUTES, c.DEFAULT_SHADE_OVERLAP_MINUTES),
        (
            c.CONF_SHADE_REOPEN_OFFSET,
            c.MIN_SHADE_REOPEN_OFFSET,
            c.MAX_SHADE_REOPEN_OFFSET,
            0.5,
            "°C",
            c.CONF_SHADE_REOPEN_OFFSET,
            c.DEFAULT_SHADE_REOPEN_OFFSET,
        ),
    )
)
SHADE_TIMES = tuple(ShadeTimeDescription(key=f"{arc}_sun_arc", translation_key=f"{arc}_sun_arc", entity_category=_CONF, arc_key=arc) for arc in ("morning", "afternoon", "evening"))


class HomeRulesEntity(CoordinatorEntity[HomeRulesCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, entry: Entry, coordinator: Coord, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(c.DOMAIN, entry.entry_id)}, name="Home Rules")


class HomeRulesSensor(HomeRulesEntity, SensorEntity):
    def __init__(self, entry: Entry, coordinator: Coord, description: SensorEntityDescription) -> None:
        super().__init__(entry, coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> str | datetime | None:
        value: object = getattr(self.coordinator.data, self.entity_description.key)
        if self.entity_description.device_class == _TS:
            return None if value is None else (value if isinstance(value, datetime) else dt_util.parse_datetime(str(value)))
        if self.entity_description.device_class == _ENUM:
            return None if value is None else _to_enum_slug(value)
        return str(value.value if hasattr(value, "value") else value)


class HomeRulesDecisionSensor(HomeRulesSensor):
    _unrecorded_attributes = frozenset({MATCH_ALL})

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_track_utc_time_change(self.hass, self._refresh_timer_text, second=0))

    @callback
    def _refresh_timer_text(self, _: datetime) -> None:
        if self.coordinator.data.mode is HomeOutput.TIMER and self.coordinator.data.timer_finishes_at is not None:
            self.async_write_ha_state()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        last = self.coordinator.last_evaluation
        data = self.coordinator.data
        control = self.coordinator.control_mode
        heading, tone = overview_heading(control, data.aircon_mode, data.comfort)
        timer_seconds = (data.timer_finishes_at - dt_util.utcnow()).total_seconds() if data.timer_finishes_at is not None else None
        return {
            **{k: last[k] for k in _DECISION_ATTRS if k in last},
            "overview_heading": heading,
            "overview_heading_tone": tone,
            "battery_flow": data.battery_flow,
            "battery_status": data.battery_status,
            "battery_power_kw": data.battery_power_kw,
            "battery_estimate_minutes": data.battery_estimate_minutes,
            "overview_text": overview_text(control, data.mode, data.aircon_mode, data.overview_reason, data.comfort, timer_seconds, data.battery_wait),
        }


class HomeRulesNextActionSensor(HomeRulesSensor):
    @property
    def native_value(self) -> str:
        return _to_enum_slug(action) if (action := self.coordinator.data.next_action) is not None else "none"

    @property
    def extra_state_attributes(self) -> dict[str, str | None]:
        data = self.coordinator.data
        if data.next_action_at is None:
            return {}
        return {"scheduled_at": data.next_action_at.isoformat(), "reason": data.next_action_reason}


class HomeRulesBinarySensor(HomeRulesEntity, BinarySensorEntity):
    def __init__(self, entry: Entry, coordinator: Coord, description: BinarySensorEntityDescription) -> None:
        super().__init__(entry, coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool:
        return bool(getattr(self.coordinator.data, self.entity_description.key))


class _ControlEntity(HomeRulesEntity):
    """Config/action entities stay available even if an input sensor blips unavailable."""

    @property
    def available(self) -> bool:
        return True


class HomeRulesSelect(_ControlEntity, SelectEntity):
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


class HomeRulesSwitch(_ControlEntity, SwitchEntity):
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


class HomeRulesEvaluateButton(_ControlEntity, ButtonEntity):
    _attr_translation_key = "evaluate_now"

    def __init__(self, entry: Entry, coordinator: Coord) -> None:
        super().__init__(entry, coordinator, "evaluate")

    async def async_press(self) -> None:
        await self.coordinator.async_run_evaluation("manual")


class HomeRulesTimedRunButton(_ControlEntity, ButtonEntity):
    def __init__(self, entry: Entry, coordinator: Coord, key: str, run: HomeOutput) -> None:
        super().__init__(entry, coordinator, key)
        self._attr_translation_key = key
        self._run = run

    async def async_press(self) -> None:
        await self.coordinator.async_start_timed_run(self._run)


class HomeRulesNumberEntity(_ControlEntity, NumberEntity):
    entity_description: NumberDescription
    _attr_mode = NumberMode.BOX

    def __init__(self, entry: Entry, coordinator: Coord, description: NumberDescription) -> None:
        super().__init__(entry, coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> float:
        if self.entity_description.conf_key == c.CONF_SHADE_OVERLAP_MINUTES:
            return self.coordinator._shade.overlap_minutes
        if self.entity_description.conf_key == c.CONF_SHADE_REOPEN_OFFSET:
            return self.coordinator._shade.reopen_offset
        return self.coordinator.get_parameter(self.entity_description.conf_key, self.entity_description.default)

    async def async_set_native_value(self, value: float) -> None:
        if self.entity_description.conf_key == c.CONF_SHADE_OVERLAP_MINUTES:
            await self.coordinator._shade.set_overlap(value)
        elif self.entity_description.conf_key == c.CONF_SHADE_REOPEN_OFFSET:
            await self.coordinator._shade.set_reopen_offset(value)
        else:
            await self.coordinator.async_set_parameter(self.entity_description.conf_key, value)
        self.async_write_ha_state()


class HomeRulesShadeTimeEntity(_ControlEntity, TimeEntity):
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
    coord = entry.runtime_data
    specialised = {"decision": HomeRulesDecisionSensor, "next_action": HomeRulesNextActionSensor}
    add(specialised.get(d.key, HomeRulesSensor)(entry, coord, d) for d in SENSORS)


async def async_setup_binary_sensor_entry(hass: HomeAssistant, entry: Entry, add: AddEntitiesCallback) -> None:
    add(HomeRulesBinarySensor(entry, entry.runtime_data, d) for d in BINARY_SENSORS)


async def async_setup_select_entry(hass: HomeAssistant, entry: Entry, add: AddEntitiesCallback) -> None:
    add(HomeRulesSelect(entry, entry.runtime_data, d) for d in SELECTS)


async def async_setup_switch_entry(hass: HomeAssistant, entry: Entry, add: AddEntitiesCallback) -> None:
    add(HomeRulesSwitch(entry, entry.runtime_data, d) for d in SWITCHES)


async def async_setup_button_entry(hass: HomeAssistant, entry: Entry, add: AddEntitiesCallback) -> None:
    coord = entry.runtime_data
    add(
        [
            HomeRulesEvaluateButton(entry, coord),
            HomeRulesTimedRunButton(entry, coord, "manual", HomeOutput.TIMER),
            HomeRulesTimedRunButton(entry, coord, "override", HomeOutput.OVERRIDE),
        ]
    )


async def async_setup_number_entry(hass: HomeAssistant, entry: Entry, add: AddEntitiesCallback) -> None:
    add(HomeRulesNumberEntity(entry, entry.runtime_data, d) for d in NUMBERS)


async def async_setup_time_entry(hass: HomeAssistant, entry: Entry, add: AddEntitiesCallback) -> None:
    add(HomeRulesShadeTimeEntity(entry, entry.runtime_data, d) for d in SHADE_TIMES)
