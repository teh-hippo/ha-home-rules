from collections import deque
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from functools import partial
from math import isfinite
from typing import TYPE_CHECKING, Any

from homeassistant.components.weather.const import ATTR_WEATHER_TEMPERATURE, ATTR_WEATHER_TEMPERATURE_UNIT
from homeassistant.const import STATE_OFF, STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfTemperature
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.sun import get_astral_observer
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from . import const as c
from .shade_rules import ShadeInput, ShadePhase, ShadeResult, ShadeTarget, shade

if TYPE_CHECKING:
    from .coordinator import HomeRulesCoordinator

_FLOAT_FIELDS = (
    ("morning_azimuth", c.CONF_SHADE_MORNING_AZIMUTH, c.DEFAULT_SHADE_MORNING_AZIMUTH),
    ("minimum_morning_elevation", "minimum_morning_elevation", c.DEFAULT_SHADE_MORNING_ELEVATION),
    ("afternoon_azimuth", c.CONF_SHADE_AFTERNOON_AZIMUTH, c.DEFAULT_SHADE_AFTERNOON_AZIMUTH),
    ("evening_azimuth", c.CONF_SHADE_EVENING_AZIMUTH, c.DEFAULT_SHADE_EVENING_AZIMUTH),
    ("overlap_minutes", c.CONF_SHADE_OVERLAP_MINUTES, c.DEFAULT_SHADE_OVERLAP_MINUTES),
    ("reopen_offset", c.CONF_SHADE_REOPEN_OFFSET, c.DEFAULT_SHADE_REOPEN_OFFSET),
)
_SCALAR_FIELDS = ("overlap_started_at", "handled_evening_transition", "restore_prompt_transition")
_FALLBACK_ARC_TIMES = {"morning": time(9, 30), "afternoon": time(14, 0), "evening": time(17, 0)}
_VALID_PHASES = {phase.value for phase in ShadePhase}
_UNAVAILABLE = {STATE_UNKNOWN, STATE_UNAVAILABLE}
_MOVING = {"opening", "closing"}


class ShadeController:
    def __init__(self, coordinator: HomeRulesCoordinator) -> None:
        self.coordinator = coordinator
        self.morning_azimuth = c.DEFAULT_SHADE_MORNING_AZIMUTH
        self.minimum_morning_elevation = c.DEFAULT_SHADE_MORNING_ELEVATION
        self.afternoon_azimuth = c.DEFAULT_SHADE_AFTERNOON_AZIMUTH
        self.evening_azimuth = c.DEFAULT_SHADE_EVENING_AZIMUTH
        self.overlap_minutes = c.DEFAULT_SHADE_OVERLAP_MINUTES
        self.reopen_offset = c.DEFAULT_SHADE_REOPEN_OFFSET
        self.temperature_target = c.ShadeTemperatureTarget.NONE
        self.overlap_started_at: float | None = None
        self.heat_demand: dict[str, bool] = {}
        self.manual_overrides: dict[str, str] = {}
        self.observed_phase: str | None = None
        self.observed_phase_at = 0.0
        self.owned_closed_covers: dict[str, dict[str, Any]] = {}
        self.last_result = ShadeResult(ShadePhase.DISABLED, "Automatic shading disabled", None, None)
        self.recommended_result = self.last_result
        self._recent: deque[dict[str, Any]] = deque(maxlen=10)
        self.expected_positions: dict[str, tuple[int, float, str | None]] = {}
        self.handled_evening_transition: str | None = None
        self.restore_prompt_transition: str | None = None
        self.restore_prompt_covers: list[str] = []
        self.restore_prompt_expires_at = 0.0
        self.arc_time_cache: dict[date, dict[str, time]] = {}
        self._unsub: CALLBACK_TYPE | None = None
        self._scheduled_evening_at: datetime | None = None
        self._scheduled_prompt_at: datetime | None = None

    def _opt(self, key: str) -> str:
        return str(self.coordinator.config_entry.options.get(key, "")).strip()

    @property
    def morning_cover_entity_id(self) -> str:
        return self._opt(c.CONF_SHADE_MORNING_COVER_ENTITY_ID)

    @property
    def afternoon_cover_entity_id(self) -> str:
        return self._opt(c.CONF_SHADE_AFTERNOON_COVER_ENTITY_ID)

    @property
    def shade_hold_entity_id(self) -> str:
        return self._opt(c.CONF_SHADE_ROOM_IN_USE_ENTITY_ID)

    @property
    def weather_entity_id(self) -> str:
        return self._opt(c.CONF_SHADE_WEATHER_ENTITY_ID)

    @property
    def phase(self) -> ShadePhase:
        return self.last_result.phase

    @property
    def recent_evaluations(self) -> list[dict[str, Any]]:
        return list(self._recent)

    @property
    def configured_cover_entity_ids(self) -> tuple[str, ...]:
        return tuple(eid for eid in (self.morning_cover_entity_id, self.afternoon_cover_entity_id) if eid)

    @property
    def owned_closed_entities(self) -> list[str]:
        return sorted(self.owned_closed_covers)

    def restore(self, stored: Mapping[str, Any]) -> None:
        self.owned_closed_covers, self.expected_positions, self.restore_prompt_covers = {}, {}, []
        self.heat_demand, self.manual_overrides = {}, {}
        self.observed_phase_at = self.restore_prompt_expires_at = 0.0
        for attr, key, default in _FLOAT_FIELDS:
            setattr(self, attr, float(stored.get(key, default)))
        self.temperature_target = c.ShadeTemperatureTarget.NONE
        with suppress(ValueError):
            self.temperature_target = c.ShadeTemperatureTarget(str(stored.get(c.CONF_SHADE_TEMPERATURE_TARGET, c.ShadeTemperatureTarget.NONE.value)))
        for attr in _SCALAR_FIELDS:
            setattr(self, attr, stored.get(attr))
        raw_phase = stored.get("observed_phase")
        self.observed_phase = raw_phase if raw_phase in _VALID_PHASES else None
        with suppress(TypeError, ValueError):
            self.observed_phase_at = float(stored.get("observed_phase_at", 0))
        with suppress(TypeError, ValueError):
            self.restore_prompt_expires_at = float(stored.get("restore_prompt_expires_at", 0))
        configured = self.configured_cover_entity_ids
        today_iso = dt_util.now().date().isoformat()
        same_day = stored.get("state_date") in (None, today_iso)
        if same_day and isinstance(hd := stored.get("heat_demand"), Mapping):
            self.heat_demand = {str(eid): bool(v) for eid, v in hd.items() if str(eid) in configured}
        if same_day and isinstance(mo := stored.get("manual_overrides"), Mapping):
            self.manual_overrides = {str(eid): str(v) for eid, v in mo.items() if str(eid) in configured and v in ("morning", "afternoon")}
        if isinstance(owned := stored.get("owned_closed_covers"), Mapping):
            for eid, details in owned.items():
                if isinstance(details, Mapping) and str(eid) in configured:
                    saved_date = details.get("date")
                    if isinstance(saved_date, str) and saved_date and saved_date != today_iso:
                        continue
                    with suppress(TypeError, ValueError):
                        self.owned_closed_covers[str(eid)] = {
                            "phase": str(details.get("phase", "")),
                            "closed_at": float(details.get("closed_at", 0)),
                            "date": str(saved_date) if isinstance(saved_date, str) and saved_date else today_iso,
                            "reopen_due": bool(details.get("reopen_due", False)),
                        }
        if isinstance(expected := stored.get("expected_positions"), Mapping):
            now = dt_util.utcnow().timestamp()
            for eid, pending in expected.items():
                if isinstance(pending, (list, tuple)) and len(pending) == 3 and str(eid) in configured:
                    with suppress(TypeError, ValueError):
                        target, exp, phase = int(pending[0]), float(pending[1]), pending[2]
                        if target in {0, 100} and now < exp:
                            self.expected_positions[str(eid)] = (target, exp, str(phase) if phase else None)
        if isinstance(covers := stored.get("restore_prompt_covers"), list):
            self.restore_prompt_covers = [str(eid) for eid in covers if str(eid) in configured]

    def stored_state(self) -> dict[str, Any]:
        return {
            **{key: getattr(self, attr) for attr, key, _ in _FLOAT_FIELDS},
            c.CONF_SHADE_TEMPERATURE_TARGET: self.temperature_target.value,
            **{attr: getattr(self, attr) for attr in _SCALAR_FIELDS},
            "state_date": dt_util.now().date().isoformat(),
            "heat_demand": dict(self.heat_demand),
            "manual_overrides": dict(self.manual_overrides),
            "observed_phase": self.observed_phase,
            "observed_phase_at": self.observed_phase_at,
            "owned_closed_covers": self.owned_closed_covers,
            "expected_positions": {eid: list(pending) for eid, pending in self.expected_positions.items()},
            "restore_prompt_covers": self.restore_prompt_covers,
            "restore_prompt_expires_at": self.restore_prompt_expires_at,
        }

    def subscribe(self) -> None:
        if self.morning_cover_entity_id and self.afternoon_cover_entity_id:
            temp_eid = self.coordinator._inputs.optional_entity_id(c.CONF_TEMPERATURE_ENTITY_ID)
            entities = [
                eid for eid in (c.SUN_ENTITY_ID, self.morning_cover_entity_id, self.afternoon_cover_entity_id, self.shade_hold_entity_id, temp_eid, self.weather_entity_id) if eid
            ]
            self._unsub = async_track_state_change_event(self.coordinator.hass, list(dict.fromkeys(entities)), self.handle_change)
        self._schedule_evening_boundary()
        self._schedule_prompt_expiry()

    def unsubscribe(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        self.coordinator.cancel_utc_callback("shade-evening")
        self.coordinator.cancel_utc_callback("shade-prompt")
        self._scheduled_evening_at = self._scheduled_prompt_at = None

    def shade_hold_active(self) -> bool:
        if not (entity_id := self.shade_hold_entity_id):
            return False
        state = self.coordinator.hass.states.get(entity_id)
        return state is None or str(state.state).lower() != STATE_OFF

    def cover_position(self, entity_id: str) -> int | None:
        state = self.coordinator.hass.states.get(entity_id)
        if state is None or str(state.state).lower() in _UNAVAILABLE:
            return None
        pos = state.attributes.get("current_position")
        return int(pos) if isinstance(pos, (int, float)) else (0 if state.state == "closed" else 100 if state.state == "open" else None)

    def cover_name(self, entity_id: str) -> str:
        state = self.coordinator.hass.states.get(entity_id)
        return str(state.name) if state is not None else entity_id

    def _astral(self, day: date) -> tuple[Any, datetime, Any, Any]:
        from astral.sun import azimuth, elevation, noon  # type: ignore[import-untyped]

        observer = get_astral_observer(self.coordinator.hass)
        return observer, dt_util.as_local(noon(observer, day)), azimuth, elevation

    def arc_times(self) -> dict[str, time]:
        return self.arc_times_for_date(dt_util.now().date())

    def arc_times_for_date(self, today: date) -> dict[str, time]:
        if today in self.arc_time_cache:
            return self.arc_time_cache[today]
        observer, solar_noon, azimuth, elevation = self._astral(today)
        start = datetime.combine(today, time(), tzinfo=dt_util.now().tzinfo)
        coarse = [(m, azimuth(observer, pt), elevation(observer, pt)) for m in range(0, 24 * 60, 10) for pt in (start + timedelta(minutes=m),)]
        results: dict[str, time] = {}
        for key, target, morning in (("morning", self.morning_azimuth, True), ("afternoon", self.afternoon_azimuth, False), ("evening", self.evening_azimuth, False)):
            min_el = self.minimum_morning_elevation if morning else 0
            coarse_hits = [(abs((az - target + 180) % 360 - 180), m) for m, az, el in coarse if ((start + timedelta(minutes=m)) <= solar_noon) is morning and el >= min_el]
            if coarse_hits:
                best_m = min(coarse_hits, key=lambda item: item[0])[1]
                lo, hi = max(0, best_m - 10), min(24 * 60 - 1, best_m + 10)
            else:
                lo, hi = 0, 24 * 60 - 1
            fine = [
                (abs((azimuth(observer, pt) - target + 180) % 360 - 180), pt)
                for m in range(lo, hi + 1)
                for pt in (start + timedelta(minutes=m),)
                if (pt <= solar_noon) is morning and elevation(observer, pt) >= min_el
            ]
            results[key] = min(fine, key=lambda item: item[0])[1].time().replace(tzinfo=None) if fine else _FALLBACK_ARC_TIMES[key]
        self.arc_time_cache[today] = results
        return results

    def arc_time(self, key: str) -> time:
        return self.arc_times()[key]

    def arc_attributes(self, key: str) -> dict[str, float]:
        local_now = dt_util.now()
        observer, _noon, _az, elevation = self._astral(local_now.date())
        point = datetime.combine(local_now.date(), self.arc_time(key), tzinfo=local_now.tzinfo)
        target = {"morning": self.morning_azimuth, "afternoon": self.afternoon_azimuth, "evening": self.evening_azimuth}[key]
        return {
            "sun_azimuth": round(target, 2),
            "sun_elevation": round(elevation(observer, point), 2),
            "minimum_sun_elevation": self.minimum_morning_elevation if key == "morning" else 0.0,
        }

    async def set_arc_time(self, key: str, value: time) -> None:
        if key not in _FALLBACK_ARC_TIMES:
            raise ValueError(f"unknown shade arc: {key}")
        now = dt_util.now()
        observer, solar_noon, azimuth, elevation = self._astral(now.date())
        point = datetime.combine(now.date(), value, tzinfo=now.tzinfo)
        if elevation(observer, point) <= 0 or (point <= solar_noon) is not (key == "morning"):
            raise ServiceValidationError(translation_domain=c.DOMAIN, translation_key="invalid_sun_arc")
        target = float(azimuth(observer, point))
        if (key == "afternoon" and target <= self.evening_azimuth) or (key == "evening" and target >= self.afternoon_azimuth):
            raise ServiceValidationError(translation_domain=c.DOMAIN, translation_key="invalid_sun_arc")
        setattr(self, f"{key}_azimuth", target)
        self.arc_time_cache.clear()
        # Reset crossing baseline so editing an arc time never synthesizes an evening restore.
        self.observed_phase = None
        self._schedule_evening_boundary()
        self.coordinator._schedule_save()
        self.coordinator.async_update_listeners()
        await self.coordinator.async_run_shade_evaluation("sun_arc")

    async def set_overlap(self, value: float) -> None:
        if not isfinite(value) or not 0 <= value <= 120:
            raise ServiceValidationError(translation_domain=c.DOMAIN, translation_key="invalid_shade_overlap")
        self.overlap_minutes = value
        self.coordinator._schedule_save()
        self.coordinator.async_update_listeners()
        await self.coordinator.async_run_shade_evaluation("overlap")

    async def set_reopen_offset(self, value: float) -> None:
        if not isfinite(value) or not c.MIN_SHADE_REOPEN_OFFSET <= value <= c.MAX_SHADE_REOPEN_OFFSET:
            raise ServiceValidationError(translation_domain=c.DOMAIN, translation_key="invalid_shade_reopen_offset")
        self.reopen_offset = value
        self.coordinator._schedule_save()
        self.coordinator.async_update_listeners()
        await self.coordinator.async_run_shade_evaluation("reopen_offset")

    async def set_temperature_target(self, target: c.ShadeTemperatureTarget) -> None:
        self.temperature_target = target
        self.coordinator._schedule_save()
        self.coordinator.async_update_listeners()
        await self.coordinator.async_run_shade_evaluation("temperature_target")

    def _daylight_confirmed(self) -> bool:
        sun = self.coordinator.hass.states.get(c.SUN_ENTITY_ID)
        return sun is not None and sun.state == "above_horizon"

    def _read_temperature(self) -> float | None:
        if not (temp_eid := self.coordinator._inputs.optional_entity_id(c.CONF_TEMPERATURE_ENTITY_ID)):
            return None
        state = self.coordinator.hass.states.get(temp_eid)
        if state is None or str(state.state).lower() in _UNAVAILABLE:
            return None
        with suppress(TypeError, ValueError):
            val = self.coordinator._inputs.normalized_temperature(state)
            return val if isfinite(val) else None
        return None

    def _outdoor_close_block(self) -> str | None:
        if not (entity_id := self.weather_entity_id):
            return None
        state = self.coordinator.hass.states.get(entity_id)
        if state is not None and state.state not in _UNAVAILABLE:
            with suppress(TypeError, ValueError):
                value = TemperatureConverter.convert(
                    float(state.attributes.get(ATTR_WEATHER_TEMPERATURE, "nan")),
                    state.attributes.get(ATTR_WEATHER_TEMPERATURE_UNIT, self.coordinator.hass.config.units.temperature_unit),
                    UnitOfTemperature.CELSIUS,
                )
                if isfinite(value):
                    threshold = float(self.coordinator.config_entry.options.get(c.CONF_SHADE_OUTDOOR_THRESHOLD, c.DEFAULT_SHADE_OUTDOOR_THRESHOLD))
                    return None if value > threshold else f"outdoor temperature not above {threshold:g} °C"
        return "outdoor temperature unavailable"

    def _cover_window(self, eid: str, phase: ShadePhase) -> str | None:
        if eid == self.morning_cover_entity_id and phase in (ShadePhase.MORNING, ShadePhase.AFTERNOON_OVERLAP):
            return "morning"
        if eid == self.afternoon_cover_entity_id and phase in (ShadePhase.AFTERNOON_OVERLAP, ShadePhase.AFTERNOON):
            return "afternoon"
        return None

    def _clear_night_state(self) -> None:
        for eid in set(self.expected_positions) | set(self.configured_cover_entity_ids):
            self.coordinator.cancel_utc_callback(f"shade-settle:{eid}")
        self.owned_closed_covers.clear()
        self.expected_positions.clear()
        self.heat_demand.clear()
        self.manual_overrides.clear()
        self.overlap_started_at = None
        self._clear_restore_prompt()

    async def evaluate(self, trigger: str = "poll") -> ShadeResult:
        sun = self.coordinator.hass.states.get(c.SUN_ENTITY_ID)
        daylight = True if sun is not None and sun.state == "above_horizon" else (False if sun is not None and sun.state == "below_horizon" else None)
        today_iso = dt_util.now().date().isoformat()
        if daylight is False:
            self._clear_night_state()
        else:
            for eid, details in list(self.owned_closed_covers.items()):
                if isinstance(saved_date := details.get("date"), str) and saved_date and saved_date != today_iso:
                    self.owned_closed_covers.pop(eid, None)
            self._reconcile_persisted_writes()

        pure_result: ShadeResult | None = None
        transition: str | None = None
        m_eid, a_eid = self.morning_cover_entity_id, self.afternoon_cover_entity_id
        if not (m_eid and a_eid):
            result = ShadeResult(ShadePhase.UNAVAILABLE, "Shade covers not configured", None, None)
        else:
            rising = sun.attributes.get("rising") if sun is not None else None
            az = float(raw) if sun is not None and isinstance(raw := sun.attributes.get("azimuth"), (int, float)) else None
            el = float(raw) if sun is not None and isinstance(raw := sun.attributes.get("elevation"), (int, float)) else None
            enabled = self.coordinator.automatic_sun_shading and self.coordinator.control_mode is not c.ControlMode.DISABLED
            shade_hold_active = self.shade_hold_active()
            confirmed_home = self.coordinator.confirmed_home
            temp = self._read_temperature()
            threshold = self.coordinator.parameters.temperature_threshold
            result = shade(self._shade_input(daylight, rising, az, el, enabled, temp, threshold))
            pure_result = result
            if result.phase is ShadePhase.AFTERNOON_OVERLAP and self.overlap_started_at is None:
                self.overlap_started_at = dt_util.utcnow().timestamp()
                result = shade(self._shade_input(daylight, rising, az, el, enabled, temp, threshold, now=self.overlap_started_at))
                pure_result = result
            elif result.phase not in (ShadePhase.AFTERNOON_OVERLAP, ShadePhase.AFTERNOON):
                self.overlap_started_at = None
            self.recommended_result = result

            if pure_result.phase in (ShadePhase.MORNING, ShadePhase.AFTERNOON_OVERLAP, ShadePhase.AFTERNOON):
                self.heat_demand[m_eid] = pure_result.morning_heat_demand
                self.heat_demand[a_eid] = pure_result.afternoon_heat_demand
                for eid in list(self.manual_overrides):
                    if self._cover_window(eid, pure_result.phase) is None:
                        self.manual_overrides.pop(eid, None)
            elif pure_result.phase in (ShadePhase.OPEN, ShadePhase.EVENING, ShadePhase.NIGHT, ShadePhase.DISABLED):
                self.heat_demand.clear()
                self.manual_overrides.clear()

            evening_blocked_msg, transition = self._handle_evening_crossing(pure_result.phase, shade_hold_active, confirmed_home, enabled)
            self._refresh_restore_prompt(pure_result.phase, shade_hold_active, confirmed_home)

            if pure_result.phase not in (ShadePhase.DISABLED, ShadePhase.UNAVAILABLE, ShadePhase.NIGHT):
                now_ts = dt_util.utcnow().timestamp()
                if pure_result.phase in (ShadePhase.MORNING, ShadePhase.AFTERNOON_OVERLAP, ShadePhase.AFTERNOON):
                    for eid, wants in ((m_eid, pure_result.morning_wants_shade), (a_eid, pure_result.afternoon_wants_shade)):
                        in_win = self._cover_window(eid, pure_result.phase) is not None
                        if wants:
                            if eid in self.owned_closed_covers:
                                self.owned_closed_covers[eid]["reopen_due"] = False
                        elif in_win or (eid == m_eid and pure_result.phase is ShadePhase.AFTERNOON):
                            if eid in self.owned_closed_covers:
                                self.owned_closed_covers[eid]["reopen_due"] = True
                            elif (exp := self.expected_positions.get(eid)) is not None and exp[0] == 0 and exp[1] > now_ts:
                                self.owned_closed_covers[eid] = {"phase": exp[2] or "", "closed_at": now_ts, "date": today_iso, "reopen_due": True}

                targets: dict[str, int | None] = {m_eid: None, a_eid: None}
                hold_blocked: list[str] = []
                home_blocked: list[str] = []
                manual_blocked: list[str] = []
                outdoor_block = self._outdoor_close_block() if self.temperature_target is not c.ShadeTemperatureTarget.NONE else None
                outdoor_blocked: set[str] = set()
                for eid, wants, gated in (
                    (m_eid, pure_result.morning_wants_shade, self.temperature_target in (c.ShadeTemperatureTarget.MORNING, c.ShadeTemperatureTarget.BOTH)),
                    (a_eid, pure_result.afternoon_wants_shade, self.temperature_target in (c.ShadeTemperatureTarget.AFTERNOON, c.ShadeTemperatureTarget.BOTH)),
                ):
                    if wants:
                        pending = self.expected_positions.get(eid)
                        if outdoor_block and gated:
                            if not (pending and pending[0] == 0 and pending[1] > now_ts) and (self.cover_position(eid) != 0 or (pending and pending[0] == 100)):
                                outdoor_blocked.add(eid)
                            continue
                        if eid in self.manual_overrides:
                            manual_blocked.append(eid)
                        elif shade_hold_active:
                            hold_blocked.append(eid)
                        else:
                            targets[eid] = 0
                    elif self.owned_closed_covers.get(eid, {}).get("reopen_due"):
                        if eid in self.manual_overrides:
                            continue
                        if shade_hold_active:
                            hold_blocked.append(eid)
                        elif not confirmed_home:
                            home_blocked.append(eid)
                        else:
                            targets[eid] = 100

                if hold_blocked:
                    final_phase, final_reason = ShadePhase.DEFERRED, f"{pure_result.reason}; shade hold light is on"
                elif evening_blocked_msg:
                    final_phase, final_reason = ShadePhase.DEFERRED, evening_blocked_msg
                elif self.restore_prompt_transition:
                    if shade_hold_active:
                        msg = "Evening curtain restore deferred; shade hold light is on"
                    elif not confirmed_home:
                        msg = "Evening curtain restore waiting for home occupancy"
                    else:
                        msg = "Evening curtain restore requires attention"
                    final_phase, final_reason = ShadePhase.DEFERRED, msg
                elif home_blocked:
                    names = ", ".join(self.cover_name(e) for e in home_blocked)
                    final_phase, final_reason = ShadePhase.DEFERRED, f"Waiting for home occupancy to reopen {names}"
                elif manual_blocked:
                    final_phase, final_reason = ShadePhase.MANUAL, "Manual curtain choice retained"
                else:
                    final_phase, final_reason = pure_result.phase, pure_result.reason
                if outdoor_blocked:
                    final_reason = f"{final_reason}; {outdoor_block}"
                    self.recommended_result = replace(
                        pure_result,
                        morning_wants_shade=pure_result.morning_wants_shade and m_eid not in outdoor_blocked,
                        afternoon_wants_shade=pure_result.afternoon_wants_shade and a_eid not in outdoor_blocked,
                    )
                result = ShadeResult(
                    final_phase,
                    final_reason,
                    targets[m_eid],
                    targets[a_eid],
                    pure_result.morning_heat_demand,
                    pure_result.afternoon_heat_demand,
                    pure_result.morning_wants_shade,
                    pure_result.afternoon_wants_shade,
                )

        self.last_result = result
        if result.morning_position is not None or result.afternoon_position is not None:
            if self.coordinator.control_mode is c.ControlMode.AUTOMATIC:
                await self.apply(result)
            elif self.coordinator.control_mode is c.ControlMode.MONITOR:
                c.LOGGER.info("MONITOR: would apply shade state %s", result.phase.value)
        if transition is not None:
            self.handled_evening_transition = transition
        if pure_result is not None:
            self.observed_phase = pure_result.phase.value
            self.observed_phase_at = dt_util.utcnow().timestamp()
        self._schedule_evening_boundary()
        self._schedule_prompt_expiry()
        self._recent.appendleft({"time": dt_util.utcnow().isoformat(), "trigger": trigger, "phase": result.phase.value, "reason": result.reason})
        return result

    def _handle_evening_crossing(self, phase: ShadePhase, shade_hold_active: bool, confirmed_home: bool, enabled: bool) -> tuple[str | None, str | None]:
        now = dt_util.now()
        transition = f"{now.date().isoformat()}:evening"
        prev_day = dt_util.as_local(dt_util.utc_from_timestamp(self.observed_phase_at)).date() if self.observed_phase_at else None
        crossing = (
            phase is ShadePhase.EVENING
            and self.observed_phase in {ShadePhase.MORNING.value, ShadePhase.AFTERNOON.value, ShadePhase.AFTERNOON_OVERLAP.value}
            and prev_day == now.date()
            and self.handled_evening_transition != transition
            and enabled
            and self.coordinator.control_mode is c.ControlMode.AUTOMATIC
        )
        if not crossing:
            return None, None
        owned: list[str] = []
        manual: list[str] = []
        now_ts = dt_util.utcnow().timestamp()
        today_iso = now.date().isoformat()
        for eid in self.configured_cover_entity_ids:
            if (exp := self.expected_positions.get(eid)) is not None and exp[0] == 0 and exp[1] > now_ts:
                self.owned_closed_covers.setdefault(eid, {"phase": exp[2] or "", "closed_at": now_ts, "date": today_iso, "reopen_due": False})
                owned.append(eid)
            elif (pos := self.cover_position(eid)) is not None and pos < 1:
                (owned if eid in self.owned_closed_covers else manual).append(eid)
        blocked = sorted(set(manual + owned if shade_hold_active else manual))
        if blocked:
            self.restore_prompt_transition, self.restore_prompt_covers = transition, blocked
            self.restore_prompt_expires_at = 0.0 if (shade_hold_active or not confirmed_home) else now_ts + c.SHADE_RESTORE_PROMPT_MINUTES * 60
        else:
            self._clear_restore_prompt()
        if not shade_hold_active:
            for eid in owned:
                self.owned_closed_covers[eid]["reopen_due"] = True
        if blocked and not shade_hold_active and confirmed_home:
            return f"Evening restore blocked: {', '.join(self.cover_name(e) for e in blocked)}", transition
        return None, transition

    def _clear_restore_prompt(self) -> None:
        self.restore_prompt_transition = None
        self.restore_prompt_covers = []
        self.restore_prompt_expires_at = 0.0
        self.coordinator.cancel_utc_callback("shade-prompt")
        self._scheduled_prompt_at = None

    def _refresh_restore_prompt(self, phase: ShadePhase, shade_hold_active: bool, confirmed_home: bool) -> None:
        if not self.restore_prompt_transition:
            return
        if phase is not ShadePhase.EVENING:
            self._clear_restore_prompt()
            return
        self.restore_prompt_covers = [eid for eid in self.restore_prompt_covers if self.cover_position(eid) != 100]
        if not self.restore_prompt_covers:
            self._clear_restore_prompt()
            return
        if shade_hold_active or not confirmed_home:
            self.restore_prompt_expires_at = 0.0
            self.coordinator.cancel_utc_callback("shade-prompt")
            self._scheduled_prompt_at = None
            return
        now_ts = dt_util.utcnow().timestamp()
        if self.restore_prompt_expires_at <= 0:
            self.restore_prompt_expires_at = now_ts + c.SHADE_RESTORE_PROMPT_MINUTES * 60
        elif now_ts >= self.restore_prompt_expires_at:
            self._clear_restore_prompt()

    def _reconcile_persisted_writes(self) -> None:
        now = dt_util.utcnow().timestamp()
        for eid, (target, expires_at, phase) in list(self.expected_positions.items()):
            state = self.coordinator.hass.states.get(eid)
            if state is not None and str(state.state).lower() in _MOVING:
                continue
            if self.cover_position(eid) == target:
                self.expected_positions.pop(eid, None)
                self._record_home_rules_position(eid, target, phase)
            elif expires_at <= now:
                self.expected_positions.pop(eid, None)
        for eid in list(self.owned_closed_covers):
            state = self.coordinator.hass.states.get(eid)
            if eid not in self.expected_positions and state is not None and str(state.state).lower() not in (_UNAVAILABLE | _MOVING) and self.cover_position(eid) != 0:
                self.owned_closed_covers.pop(eid, None)

    def _record_home_rules_position(self, entity_id: str, target: int, phase: str | None) -> None:
        if target == 0 and phase and self._daylight_confirmed():
            prev_due = bool(self.owned_closed_covers.get(entity_id, {}).get("reopen_due", False))
            self.owned_closed_covers[entity_id] = {
                "phase": phase,
                "closed_at": dt_util.utcnow().timestamp(),
                "date": dt_util.now().date().isoformat(),
                "reopen_due": prev_due,
            }
        elif target == 100:
            self.owned_closed_covers.pop(entity_id, None)

    def _shade_input(
        self,
        above: bool | None,
        rising: object,
        az: float | None,
        el: float | None,
        enabled: bool,
        temp: float | None,
        threshold: float,
        *,
        now: float | None = None,
    ) -> ShadeInput:
        return ShadeInput(
            enabled=enabled,
            sun_above_horizon=above,
            sun_rising=rising if isinstance(rising, bool) else None,
            sun_azimuth=az,
            sun_elevation=el,
            morning_azimuth=self.morning_azimuth,
            afternoon_azimuth=self.afternoon_azimuth,
            evening_azimuth=self.evening_azimuth,
            minimum_morning_elevation=self.minimum_morning_elevation,
            now=dt_util.utcnow().timestamp() if now is None else now,
            overlap_minutes=self.overlap_minutes,
            afternoon_overlap_started_at=self.overlap_started_at,
            temperature_target=ShadeTarget(self.temperature_target.value),
            temperature=temp,
            temperature_threshold=threshold,
            reopen_offset=self.reopen_offset,
            morning_heat_demand=self.heat_demand.get(self.morning_cover_entity_id, False),
            afternoon_heat_demand=self.heat_demand.get(self.afternoon_cover_entity_id, False),
        )

    async def apply(self, result: ShadeResult) -> None:
        for eid, target in ((self.morning_cover_entity_id, result.morning_position), (self.afternoon_cover_entity_id, result.afternoon_position)):
            if target is None or (cur := self.cover_position(eid)) is None:
                continue
            if target == 100 and (not self._daylight_confirmed() or self.shade_hold_active() or not self.coordinator.confirmed_home):
                continue
            pending = self.expected_positions.get(eid)
            if pending is not None and pending[0] == target and f"shade-settle:{eid}" in self.coordinator._tracked_unsubs:
                continue
            reversing = pending is not None and pending[0] != target
            if abs(cur - target) < 1 and not reversing:
                if target == 100:
                    self.owned_closed_covers.pop(eid, None)
                continue
            self.expected_positions[eid] = (target, dt_util.utcnow().timestamp() + 120, result.phase.value)
            await self.coordinator._call_service("cover", "set_cover_position", {"entity_id": eid, "position": target})

    @callback
    def handle_change(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        eid = event.data["entity_id"]
        if eid == self.weather_entity_id:
            if self.temperature_target is not c.ShadeTemperatureTarget.NONE:
                self.coordinator._spawn_task(self.coordinator.async_run_shade_evaluation(f"state:{eid}"), f"home_rules shade {eid}")
            return
        if old is None or new is None or old == new:
            return
        temp_eid = self.coordinator._inputs.optional_entity_id(c.CONF_TEMPERATURE_ENTITY_ID)
        if eid == temp_eid and eid not in (self.morning_cover_entity_id, self.afternoon_cover_entity_id, self.shade_hold_entity_id):
            if self.temperature_target is c.ShadeTemperatureTarget.NONE:
                return
            self.coordinator._spawn_task(self.coordinator.async_run_shade_evaluation(f"state:{eid}"), f"home_rules shade {eid}")
            return
        if eid in (self.morning_cover_entity_id, self.afternoon_cover_entity_id):
            old_state, new_state = str(old.state).lower(), str(new.state).lower()
            if new_state in (_UNAVAILABLE | _MOVING) or old_state in _UNAVAILABLE:
                return
            is_own_ctx = self.coordinator._is_own_context(new.context.id)
            external_cmd = not is_own_ctx and (new.context.user_id is not None or new.context.parent_id is not None)
            expected = self.expected_positions.get(eid)
            now = dt_util.utcnow().timestamp()
            pos = self.cover_position(eid)
            if expected is not None and now < expected[1]:
                if pos == expected[0]:
                    self.coordinator.cancel_utc_callback(f"shade-settle:{eid}")
                    self.expected_positions.pop(eid, None)
                    self._record_home_rules_position(eid, expected[0], expected[2])
                    if self.owned_closed_covers.get(eid, {}).get("reopen_due"):
                        self.coordinator._spawn_task(self.coordinator.async_run_shade_evaluation(f"state:{eid}"), f"home_rules shade {eid}")
                    return
                if not external_cmd:
                    # Matter motors can emit a transient opposite state during travel; settle after 5s.
                    self.coordinator.schedule_utc_callback(f"shade-settle:{eid}", dt_util.utcnow() + timedelta(seconds=5), partial(self._confirm_settled_mismatch, eid))
                    return
                self.coordinator.cancel_utc_callback(f"shade-settle:{eid}")
                self.expected_positions.pop(eid, None)
            elif expected is not None:
                self.expected_positions.pop(eid, None)
            if not is_own_ctx:
                self.owned_closed_covers.pop(eid, None)
                if self._daylight_confirmed() and (win := self._cover_window(eid, self.recommended_result.phase)):
                    self.manual_overrides[eid] = win
        self.coordinator._spawn_task(self.coordinator.async_run_shade_evaluation(f"state:{eid}"), f"home_rules shade {eid}")

    async def _confirm_settled_mismatch(self, eid: str) -> None:
        expected = self.expected_positions.get(eid)
        state = self.coordinator.hass.states.get(eid)
        if expected is None or state is None or str(state.state).lower() in (_UNAVAILABLE | _MOVING):
            return
        if self.cover_position(eid) == expected[0]:
            self.expected_positions.pop(eid, None)
            self._record_home_rules_position(eid, expected[0], expected[2])
            return
        self.expected_positions.pop(eid, None)
        self.owned_closed_covers.pop(eid, None)
        if self._daylight_confirmed() and (win := self._cover_window(eid, self.recommended_result.phase)):
            self.manual_overrides[eid] = win
        await self.coordinator.async_run_shade_evaluation(f"settle:{eid}")

    def _curtains_to_close(self) -> tuple[bool, bool]:
        if self.last_result.phase not in (ShadePhase.MANUAL, ShadePhase.DEFERRED):
            return False, False
        result = self.recommended_result
        m_need = result.morning_wants_shade and (m_cur := self.cover_position(self.morning_cover_entity_id)) is not None and m_cur >= 1
        a_need = result.afternoon_wants_shade and (a_cur := self.cover_position(self.afternoon_cover_entity_id)) is not None and a_cur >= 1
        return m_need, a_need

    def curtains_should_close(self) -> bool:
        return not self.shade_hold_active() and self.coordinator.confirmed_home and any(self._curtains_to_close())

    def recommendation(self) -> str | None:
        if self.shade_hold_active() or not self.coordinator.confirmed_home:
            return None
        if self.restore_prompt_transition and dt_util.utcnow().timestamp() < self.restore_prompt_expires_at:
            names = ", ".join(self.cover_name(eid) for eid in self.restore_prompt_covers)
            return f"Recommend: Open {names}" if names else None
        m_need, a_need = self._curtains_to_close()
        if m_need and a_need:
            return "Recommend: Close both curtains"
        if m_need:
            return "Recommend: Close the verandah curtain"
        if a_need:
            return "Recommend: Close the backyard curtain"
        return None

    def _schedule_evening_boundary(self) -> None:
        if not (self.coordinator.automatic_sun_shading and self.morning_cover_entity_id and self.afternoon_cover_entity_id):
            self.coordinator.cancel_utc_callback("shade-evening")
            self._scheduled_evening_at = None
            return
        local_now = dt_util.now()
        deadline = next(
            (
                dt_util.as_utc(cand)
                for day in (local_now.date(), local_now.date() + timedelta(days=1))
                if (cand := datetime.combine(day, self.arc_times_for_date(day)["evening"], tzinfo=local_now.tzinfo)) > local_now
            ),
            None,
        )
        if deadline is None or deadline == self._scheduled_evening_at:
            return
        self._scheduled_evening_at = deadline
        self.coordinator.schedule_utc_callback("shade-evening", deadline, self._handle_evening_boundary)

    async def _handle_evening_boundary(self) -> None:
        self._scheduled_evening_at = None
        await self.coordinator.async_run_shade_evaluation("sun_arc_boundary")

    def _schedule_prompt_expiry(self) -> None:
        if self.restore_prompt_transition is None or self.restore_prompt_expires_at <= 0:
            return
        deadline = dt_util.utc_from_timestamp(max(dt_util.utcnow().timestamp(), self.restore_prompt_expires_at))
        if deadline == self._scheduled_prompt_at:
            return
        self._scheduled_prompt_at = deadline
        self.coordinator.schedule_utc_callback("shade-prompt", deadline, self._handle_prompt_expiry)

    async def _handle_prompt_expiry(self) -> None:
        self._scheduled_prompt_at = None
        await self.coordinator.async_run_shade_evaluation("shade_prompt_expiry")
