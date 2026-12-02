from collections.abc import Mapping
from contextlib import suppress
from datetime import datetime, timedelta
from math import isfinite
from typing import TYPE_CHECKING

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfPower, UnitOfTemperature
from homeassistant.core import State
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import PowerConverter, TemperatureConverter

from . import const as c
from .rules import AirconMode, HomeInput, RuleParameters

if TYPE_CHECKING:
    from .coordinator import HomeRulesCoordinator

_UNAVAILABLE = {STATE_UNKNOWN, STATE_UNAVAILABLE}


class HomeInputReader:
    _FALLBACK_DEFAULTS = {"generation": "0", "grid": "0"}

    def __init__(self, coordinator: HomeRulesCoordinator) -> None:
        self.coordinator = coordinator

    def entity_id(self, key: str) -> str:
        return self.optional_entity_id(key) or str(self.coordinator.config_entry.data[key])

    def optional_entity_id(self, key: str) -> str:
        entry = self.coordinator.config_entry
        return str(entry.options.get(key, entry.data.get(key, ""))).strip()

    def state(self, conf_key: str, label: str, *, allow_unavailable: bool = False) -> State:
        return self.get_state(self.entity_id(conf_key), label, allow_unavailable=allow_unavailable)

    def build(self) -> tuple[HomeInput, datetime | None]:
        coord = self.coordinator
        opts = coord.config_entry.options
        timer = coord._active_aircon_timer()
        climate = self.state(c.CONF_CLIMATE_ENTITY_ID, "climate")
        gen = self.state(c.CONF_GENERATION_ENTITY_ID, "generation", allow_unavailable=True)
        grid = self.state(c.CONF_GRID_ENTITY_ID, "grid", allow_unavailable=True)
        temp = self.state(c.CONF_TEMPERATURE_ENTITY_ID, "temperature", allow_unavailable=True)
        hum = self.state(c.CONF_HUMIDITY_ENTITY_ID, "humidity", allow_unavailable=True)
        battery = self.optional_state(c.CONF_BATTERY_POWER_ENTITY_ID, "battery_power")
        battery_power = self.normalized_power(battery, "battery_power", invert=bool(opts.get(c.CONF_BATTERY_INVERT, False))) if battery is not None else 0.0
        gen_live, grid_live = "generation" not in coord._fallback_inputs, "grid" not in coord._fallback_inputs
        generation = max(0.0, self.normalized_power(gen, "generation")) if gen_live else 0.0
        grid_usage = max(0.0, self.normalized_power(grid, "grid", invert=bool(opts.get(c.CONF_GRID_INVERT, False)))) if grid_live else 0.0

        someone_home: bool | None = None
        if coord.only_cool_when_home:
            occ = coord.hass.states.get(coord.occupancy_entity_id)
            if occ is None or str(occ.state).lower() in _UNAVAILABLE:
                coord._fallback_inputs["occupancy"] = "missing" if occ is None else str(occ.state).lower()
            elif coord.occupancy_entity_id.startswith("zone."):
                with suppress(TypeError, ValueError):
                    someone_home = float(occ.state) > 0
                if someone_home is None:
                    coord._fallback_inputs["occupancy"] = "invalid"
            else:
                someone_home = str(occ.state).lower() == "home"

        battery_soc: float | None = None
        if self.optional_entity_id(c.CONF_BATTERY_SOC_ENTITY_ID) and (soc := self.optional_state(c.CONF_BATTERY_SOC_ENTITY_ID, "battery_state_of_charge")) is not None:
            with suppress(TypeError, ValueError):
                candidate = self.state_to_float(soc, "battery state of charge")
                if isfinite(candidate) and 0 <= candidate <= 100:
                    battery_soc = candidate
            if battery_soc is None:
                coord._fallback_inputs["battery_state_of_charge"] = "invalid"

        mode = AirconMode.UNKNOWN
        with suppress(ValueError):
            mode = AirconMode(str(climate.state).lower().strip())
        if mode not in (AirconMode.COOL, AirconMode.DRY):
            if coord._auto_mode or mode is AirconMode.OFF:
                coord._auto_mode = False
                coord._reset_target_tracking()
        elif coord._auto_mode:
            target = coord._valid_setpoint(climate.attributes.get("temperature"))
            if (
                target is not None
                and coord._automatic_setpoint is not None
                and target != coord._automatic_setpoint
                and (not coord._initialized or (coord._observed_setpoint is not None and target != coord._observed_setpoint))
            ):
                coord._adjusted_setpoint = target
            coord._observed_setpoint = target

        raw_temp = self.normalized_temperature(temp) if "temperature" not in coord._fallback_inputs else None
        temp_ok = raw_temp is not None and isfinite(raw_temp)
        raw_hum = self.state_to_float(hum, "humidity") if "humidity" not in coord._fallback_inputs else None
        hum_ok = raw_hum is not None and isfinite(raw_hum)
        return (
            HomeInput(
                mode,
                gen_live and generation > 0.0,
                generation,
                grid_usage,
                timer is not None,
                raw_temp if temp_ok else None,
                raw_hum if hum_ok else None,
                coord._auto_mode,
                coord.power_policy is c.PowerPolicy.ALLOW_BATTERY_GRID,
                coord.control_mode is not c.ControlMode.DISABLED,
                coord.cooling_enabled,
                max(0.0, battery_power - c.BATTERY_DISCHARGE_TOLERANCE),
                temp_ok,
                hum_ok,
                now=dt_util.utcnow().timestamp(),
                someone_home=someone_home,
                only_cool_when_home=coord.only_cool_when_home,
                battery_soc=battery_soc,
                grid_available=grid_live,
                timer_expired=coord._aircon_timer_finishes_at is not None and timer is None,
                battery_charging=battery is not None and isfinite(battery_power) and battery_power < -c.BATTERY_DISCHARGE_TOLERANCE,
                automatic_target_temperature=coord._adjusted_setpoint if coord._auto_mode else None,
            ),
            timer,
        )

    def smoothed_generation(self, raw_generation: float) -> float:
        window = max(1, int(self.coordinator.config_entry.options.get(c.CONF_SMOOTHING_WINDOW, c.DEFAULT_SMOOTHING_WINDOW)))
        if window <= 1 or not self.coordinator._recent:
            return raw_generation
        values = [float(r.get("raw_generation", r.get("generation", 0.0))) for r in list(self.coordinator._recent)[: window - 1]] + [raw_generation]
        return sum(values) / len(values)

    async def solar_forecast_recovery(self, params: RuleParameters, mode: AirconMode) -> bool | None:
        config_entry_id = str(self.coordinator.config_entry.options.get(c.CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID, "")).strip()
        if not config_entry_id:
            return None
        start = dt_util.now()
        end = start + timedelta(seconds=params.grid_usage_delay * params.evaluation_interval + params.solar_run_on_minutes * 60)
        try:
            response = await self.coordinator.hass.services.async_call(
                "forecast_solar",
                "get_forecast",
                {"config_entry": config_entry_id, "start": start.isoformat(), "end": end.isoformat(), "resolution": "raw"},
                blocking=True,
                return_response=True,
            )
        except (HomeAssistantError, TimeoutError) as err:
            c.LOGGER.warning("Solar recovery forecast unavailable: %s", err)
            self.coordinator._fallback_inputs["solar_recovery_forecast"] = "service_error"
            return False
        if not (periods := self.forecast_periods(response)):
            self.coordinator._fallback_inputs["solar_recovery_forecast"] = "no_periods"
            return False
        threshold = params.generation_dry_threshold if mode is AirconMode.DRY else params.generation_cool_threshold
        return any(ps < end and pe > start and energy * 1000 / max(1 / 3600, (pe - ps).total_seconds() / 3600) >= threshold for ps, pe, energy in periods)

    @staticmethod
    def forecast_periods(response: object) -> list[tuple[datetime, datetime, float]]:
        if not isinstance(response, Mapping) or not isinstance(series := response.get("wh_period"), Mapping):
            return []
        raw = sorted(
            (parsed, float(val) / 1000)
            for ts, val in series.items()
            if (parsed := dt_util.parse_datetime(str(ts))) is not None and isinstance(val, (int, float)) and isfinite(float(val)) and val >= 0
        )
        if not raw:
            return []
        default_dur = raw[1][0] - raw[0][0] if len(raw) > 1 else timedelta(hours=1)
        return [
            (ps, pe, energy) for idx, (ps, energy) in enumerate(raw) if (pe := raw[idx + 1][0] if idx + 1 < len(raw) else ps + (ps - raw[idx - 1][0] if idx else default_dur)) > ps
        ]

    def get_state(self, entity_id: str, label: str, *, allow_unavailable: bool = False) -> State:
        coord = self.coordinator
        state = coord.hass.states.get(entity_id)
        if state is None:
            if not allow_unavailable and not coord._first_refresh_done:
                raise ConfigEntryNotReady(f"Required entity not yet available: {entity_id}")
            coord._create_issue(c.ISSUE_ENTITY_MISSING, {"entity_id": entity_id, "label": label})
            raise ValueError(f"missing entity: {entity_id}")
        raw = str(state.state).lower()
        if raw not in _UNAVAILABLE:
            return state
        if not allow_unavailable:
            if not coord._first_refresh_done:
                raise ConfigEntryNotReady(f"Required entity not yet available: {entity_id}")
            coord._create_issue(c.ISSUE_ENTITY_UNAVAILABLE, {"entity_id": entity_id, "label": label})
            raise ValueError(f"entity unavailable: {entity_id}")
        coord._fallback_inputs[label] = raw
        return State(entity_id, self._FALLBACK_DEFAULTS[label], state.attributes) if label in self._FALLBACK_DEFAULTS else state

    @staticmethod
    def state_to_float(state: State, label: str) -> float:
        try:
            return float(state.state)
        except ValueError as err:
            raise ValueError(f"invalid numeric {label}: {state.state}") from err

    def normalized_power(self, state: State, label: str, *, invert: bool = False) -> float:
        value = -self.state_to_float(state, label) if invert else self.state_to_float(state, label)
        unit = str(state.attributes.get(ATTR_UNIT_OF_MEASUREMENT, "")).strip()
        try:
            return PowerConverter.convert(value, UnitOfPower(unit), UnitOfPower.WATT)
        except ValueError:
            self.coordinator._create_issue(c.ISSUE_INVALID_UNIT, {"entity_id": state.entity_id, "unit": unit or "(none)"})
            raise ValueError(f"unsupported power unit for {state.entity_id}: {unit}") from None

    def optional_state(self, conf_key: str, label: str) -> State | None:
        if not (entity_id := self.optional_entity_id(conf_key)):
            return None
        state = self.coordinator.hass.states.get(entity_id)
        if state is None or str(state.state).lower() in _UNAVAILABLE:
            self.coordinator._fallback_inputs[label] = "missing" if state is None else str(state.state).lower()
            return None
        return state

    def normalized_temperature(self, state: State) -> float:
        value = self.state_to_float(state, "temperature")
        unit = str(state.attributes.get(ATTR_UNIT_OF_MEASUREMENT, "")).strip().upper()
        if unit in {"", "°C", "C"}:
            return value
        if unit in {"°F", "F"}:
            return TemperatureConverter.convert(value, UnitOfTemperature.FAHRENHEIT, UnitOfTemperature.CELSIUS)
        raise ValueError(f"unsupported temperature unit: {unit}")
