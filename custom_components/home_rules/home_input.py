# fmt: off
# ruff: noqa: E501, E701, E702

from collections.abc import Mapping
from contextlib import suppress
from datetime import datetime, timedelta
from math import isfinite
from typing import TYPE_CHECKING

from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import State
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import PowerConverter, TemperatureConverter

from . import const as c
from .rules import AirconMode, HomeInput, RuleParameters

if TYPE_CHECKING:
    from .coordinator import HomeRulesCoordinator


class HomeInputReader:
    _FALLBACK_DEFAULTS = {"generation": "0", "grid": "0"}

    def __init__(self, coordinator: HomeRulesCoordinator) -> None:
        self.coordinator = coordinator

    def entity_id(self, key: str) -> str:
        coordinator = self.coordinator
        return str(coordinator.config_entry.options.get(key, coordinator.config_entry.data.get(key, ""))).strip() or str(coordinator.config_entry.data[key])

    def optional_entity_id(self, key: str) -> str:
        coordinator = self.coordinator
        return str(coordinator.config_entry.options.get(key, coordinator.config_entry.data.get(key, ""))).strip()

    def state(self, conf_key: str, label: str, *, allow_unavailable: bool = False) -> State:
        return self.get_state(self.entity_id(conf_key), label, allow_unavailable=allow_unavailable)

    def build(self) -> tuple[HomeInput, datetime | None]:
        coordinator = self.coordinator
        timer = coordinator._active_aircon_timer(); climate = self.state(c.CONF_CLIMATE_ENTITY_ID, "climate")
        gen = self.state(c.CONF_GENERATION_ENTITY_ID, "generation", allow_unavailable=True); grid = self.state(c.CONF_GRID_ENTITY_ID, "grid", allow_unavailable=True); temp = self.state(c.CONF_TEMPERATURE_ENTITY_ID, "temperature", allow_unavailable=True); hum = self.state(c.CONF_HUMIDITY_ENTITY_ID, "humidity", allow_unavailable=True)
        battery = self.optional_state(c.CONF_BATTERY_POWER_ENTITY_ID, "battery_power")
        battery_power = self.normalized_power(battery, "battery_power", invert=bool(coordinator.config_entry.options.get(c.CONF_BATTERY_INVERT, False))) if battery is not None else 0.0
        gen_live = "generation" not in coordinator._fallback_inputs; grid_live = "grid" not in coordinator._fallback_inputs
        battery_power_live = battery is not None and isfinite(battery_power)
        generation = max(0.0, self.normalized_power(gen, "generation")) if gen_live else 0.0; grid_usage = max(0.0, self.normalized_power(grid, "grid", invert=bool(coordinator.config_entry.options.get(c.CONF_GRID_INVERT, False)))) if grid_live else 0.0
        have_solar = gen_live and generation > 0.0
        battery_discharge = max(0.0, battery_power - c.BATTERY_DISCHARGE_TOLERANCE)
        someone_home: bool | None = None
        if coordinator.only_cool_when_home or coordinator.config_entry.options.get(c.CONF_NOTIFICATION_SERVICE):
            occupancy = coordinator.hass.states.get(coordinator.occupancy_entity_id)
            if occupancy is None or str(occupancy.state).lower() in {STATE_UNKNOWN, STATE_UNAVAILABLE}:
                coordinator._fallback_inputs["occupancy"] = "missing" if occupancy is None else str(occupancy.state).lower()
            else:
                raw = str(occupancy.state).lower()
                if coordinator.occupancy_entity_id.startswith("zone."):
                    with suppress(TypeError, ValueError): someone_home = float(raw) > 0
                    if someone_home is None: coordinator._fallback_inputs["occupancy"] = "invalid"
                else:
                    someone_home = raw == "home"
        battery_soc: float | None = None
        if self.optional_entity_id(c.CONF_BATTERY_SOC_ENTITY_ID):
            soc = self.optional_state(c.CONF_BATTERY_SOC_ENTITY_ID, "battery_state_of_charge")
            if soc is not None:
                with suppress(TypeError, ValueError):
                    candidate = self.state_to_float(soc, "battery state of charge")
                    if isfinite(candidate) and 0 <= candidate <= 100: battery_soc = candidate
                if battery_soc is None: coordinator._fallback_inputs["battery_state_of_charge"] = "invalid"
        mode = AirconMode.UNKNOWN
        with suppress(ValueError): mode = AirconMode(str(climate.state).lower().strip())
        if mode not in (AirconMode.COOL, AirconMode.DRY):
            if coordinator._auto_mode or mode is AirconMode.OFF: coordinator._auto_mode = False; coordinator._reset_target_tracking()
        elif coordinator._auto_mode:
            target = coordinator._valid_setpoint(climate.attributes.get("temperature"))
            if target is not None and coordinator._automatic_setpoint is not None and target != coordinator._automatic_setpoint and (not coordinator._initialized or (coordinator._observed_setpoint is not None and target != coordinator._observed_setpoint)): coordinator._adjusted_setpoint = target
            coordinator._observed_setpoint = target
        aggressive = coordinator.power_policy is c.PowerPolicy.ALLOW_BATTERY_GRID; enabled = coordinator.control_mode is not c.ControlMode.DISABLED
        raw_temperature = self.normalized_temperature(temp) if "temperature" not in coordinator._fallback_inputs else None; temperature_available = raw_temperature is not None and isfinite(raw_temperature)
        raw_humidity = self.state_to_float(hum, "humidity") if "humidity" not in coordinator._fallback_inputs else None; humidity_available = raw_humidity is not None and isfinite(raw_humidity)
        return HomeInput(mode, have_solar, generation, grid_usage, timer is not None, raw_temperature if temperature_available else None, raw_humidity if humidity_available else None, coordinator._auto_mode, aggressive, enabled, coordinator.cooling_enabled, battery_discharge, temperature_available, humidity_available, now=dt_util.utcnow().timestamp(), someone_home=someone_home, only_cool_when_home=coordinator.only_cool_when_home, battery_soc=battery_soc, grid_available=grid_live, timer_expired=coordinator._aircon_timer_finishes_at is not None and timer is None, battery_charging=battery_power_live and battery_power < -c.BATTERY_DISCHARGE_TOLERANCE, automatic_target_temperature=coordinator._adjusted_setpoint if coordinator._auto_mode else None), timer

    def smoothed_generation(self, raw_generation: float) -> float:
        coordinator = self.coordinator
        window = max(1, int(coordinator.config_entry.options.get(c.CONF_SMOOTHING_WINDOW, c.DEFAULT_SMOOTHING_WINDOW)))
        if window <= 1 or not coordinator._recent: return raw_generation
        values: list[float] = [
            float(record.get("raw_generation", record.get("generation", 0.0)))
            for record in list(coordinator._recent)[:window - 1]
        ] + [raw_generation]
        return sum(values) / len(values)

    async def solar_forecast_recovery(self, params: RuleParameters, mode: AirconMode) -> bool | None:
        coordinator = self.coordinator
        config_entry_id = str(coordinator.config_entry.options.get(c.CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID, "")).strip()
        if not config_entry_id: return None
        start = dt_util.now()
        end = start + timedelta(seconds=params.grid_usage_delay * params.evaluation_interval + params.solar_run_on_minutes * 60)
        try:
            response = await coordinator.hass.services.async_call(
                "forecast_solar",
                "get_forecast",
                {"config_entry": config_entry_id, "start": start.isoformat(), "end": end.isoformat(), "resolution": "raw"},
                blocking=True,
                return_response=True,
            )
        except (HomeAssistantError, TimeoutError) as err:
            c.LOGGER.warning("Solar recovery forecast unavailable: %s", err)
            coordinator._fallback_inputs["solar_recovery_forecast"] = "service_error"
            return False
        periods = self.forecast_periods(response)
        if not periods:
            coordinator._fallback_inputs["solar_recovery_forecast"] = "no_periods"
            return False
        threshold = params.generation_dry_threshold if mode is AirconMode.DRY else params.generation_cool_threshold
        return any(
            period_start < end
            and period_end > start
            and energy * 1000 / max(1 / 3600, (period_end - period_start).total_seconds() / 3600) >= threshold
            for period_start, period_end, energy in periods
        )

    @staticmethod
    def forecast_periods(response: object) -> list[tuple[datetime, datetime, float]]:
        if not isinstance(response, Mapping) or not isinstance(series := response.get("wh_period"), Mapping): return []
        raw: list[tuple[datetime, float]] = []
        for timestamp, value in series.items():
            parsed = dt_util.parse_datetime(str(timestamp))
            if parsed is None or not isinstance(value, (int, float)): continue
            energy = float(value) / 1000
            if isfinite(energy) and energy >= 0: raw.append((parsed, energy))
        raw.sort(key=lambda item: item[0])
        if not raw: return []
        periods: list[tuple[datetime, datetime, float]] = []
        default_duration = raw[1][0] - raw[0][0] if len(raw) > 1 else timedelta(hours=1)
        for index, (period_start, energy) in enumerate(raw):
            period_end = raw[index + 1][0] if index + 1 < len(raw) else period_start + (raw[index][0] - raw[index - 1][0] if index else default_duration)
            if period_end > period_start: periods.append((period_start, period_end, energy))
        return periods

    def get_state(self, entity_id: str, label: str, *, allow_unavailable: bool = False) -> State:
        coordinator = self.coordinator
        state = coordinator.hass.states.get(entity_id)
        if state is None:
            if not allow_unavailable and not coordinator._first_refresh_done:
                raise ConfigEntryNotReady(f"Required entity not yet available: {entity_id}")
            coordinator._create_issue(c.ISSUE_ENTITY_MISSING, {"entity_id": entity_id, "label": label})
            raise ValueError(f"missing entity: {entity_id}")
        raw = str(state.state).lower()
        if raw not in {STATE_UNKNOWN, STATE_UNAVAILABLE}: return state
        if not allow_unavailable:
            if not coordinator._first_refresh_done:
                raise ConfigEntryNotReady(f"Required entity not yet available: {entity_id}")
            coordinator._create_issue(c.ISSUE_ENTITY_UNAVAILABLE, {"entity_id": entity_id, "label": label})
            raise ValueError(f"entity unavailable: {entity_id}")
        coordinator._fallback_inputs[label] = raw
        if label in self._FALLBACK_DEFAULTS:
            return State(entity_id, self._FALLBACK_DEFAULTS[label], state.attributes)
        return state

    @staticmethod
    def state_to_float(state: State, label: str) -> float:
        try: return float(state.state)
        except ValueError as err: raise ValueError(f"invalid numeric {label}: {state.state}") from err

    def normalized_power(self, state: State, label: str, *, invert: bool = False) -> float:
        value = -self.state_to_float(state, label) if invert else self.state_to_float(state, label); unit = str(state.attributes.get(ATTR_UNIT_OF_MEASUREMENT, "")).strip()
        try: return PowerConverter.convert(value, UnitOfPower(unit), UnitOfPower.WATT)
        except ValueError:
            self.coordinator._create_issue(c.ISSUE_INVALID_UNIT, {"entity_id": state.entity_id, "unit": unit or "(none)"})
            raise ValueError(f"unsupported power unit for {state.entity_id}: {unit}") from None

    def optional_state(self, conf_key: str, label: str) -> State | None:
        entity_id = self.optional_entity_id(conf_key)
        if not entity_id: return None
        state = self.coordinator.hass.states.get(entity_id)
        if state is None or str(state.state).lower() in {STATE_UNKNOWN, STATE_UNAVAILABLE}:
            self.coordinator._fallback_inputs[label] = "missing" if state is None else str(state.state).lower()
            return None
        return state

    def normalized_temperature(self, state: State) -> float:
        value = self.state_to_float(state, "temperature"); unit = str(state.attributes.get(ATTR_UNIT_OF_MEASUREMENT, "")).strip().upper()
        if unit in {"", "°C", "C"}: return value
        if unit in {"°F", "F"}: return TemperatureConverter.convert(value, UnitOfTemperature.FAHRENHEIT, UnitOfTemperature.CELSIUS)
        raise ValueError(f"unsupported temperature unit: {unit}")
