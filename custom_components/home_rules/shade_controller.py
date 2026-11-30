# fmt: off
# ruff: noqa: E501, E701, E702

from collections.abc import Mapping
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from math import isfinite
from typing import TYPE_CHECKING, Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.sun import get_astral_event_date, get_astral_observer
from homeassistant.util import dt as dt_util

from . import const as c
from .shade_rules import ShadeInput, ShadePhase, ShadeResult, shade

if TYPE_CHECKING:
    from .coordinator import HomeRulesCoordinator


class ShadeController:
    def __init__(self, coordinator: HomeRulesCoordinator) -> None:
        self.coordinator = coordinator
        self.morning_azimuth = c.DEFAULT_SHADE_MORNING_AZIMUTH
        self.minimum_morning_elevation = c.DEFAULT_SHADE_MORNING_ELEVATION
        self.afternoon_azimuth = c.DEFAULT_SHADE_AFTERNOON_AZIMUTH
        self.evening_azimuth = c.DEFAULT_SHADE_EVENING_AZIMUTH
        self.overlap_minutes = c.DEFAULT_SHADE_OVERLAP_MINUTES
        self.overlap_started_at: float | None = None
        self.manual_override_phase: str | None = None
        self.last_result = ShadeResult(ShadePhase.DISABLED, "Automatic shading disabled", None, None)
        self.recommended_result = self.last_result
        self.expected_positions: dict[str, tuple[int, float]] = {}
        self.write_in_progress = False
        self.room_was_in_use_at_startup = False
        self.initial_state_reconciled = False
        self.arc_time_cache: dict[date, dict[str, time]] = {}
        self._unsub: CALLBACK_TYPE | None = None

    @property
    def morning_cover_entity_id(self) -> str: return str(self.coordinator.config_entry.options.get(c.CONF_SHADE_MORNING_COVER_ENTITY_ID, "")).strip()

    @property
    def afternoon_cover_entity_id(self) -> str: return str(self.coordinator.config_entry.options.get(c.CONF_SHADE_AFTERNOON_COVER_ENTITY_ID, "")).strip()

    @property
    def room_in_use_entity_id(self) -> str: return str(self.coordinator.config_entry.options.get(c.CONF_SHADE_ROOM_IN_USE_ENTITY_ID, "")).strip()

    @property
    def phase(self) -> ShadePhase: return self.last_result.phase

    def restore(self, stored: Mapping[str, Any]) -> None:
        self.morning_azimuth = float(stored.get(c.CONF_SHADE_MORNING_AZIMUTH, c.DEFAULT_SHADE_MORNING_AZIMUTH))
        self.minimum_morning_elevation = float(stored.get("minimum_morning_elevation", c.DEFAULT_SHADE_MORNING_ELEVATION))
        self.afternoon_azimuth = float(stored.get(c.CONF_SHADE_AFTERNOON_AZIMUTH, c.DEFAULT_SHADE_AFTERNOON_AZIMUTH))
        self.evening_azimuth = float(stored.get(c.CONF_SHADE_EVENING_AZIMUTH, c.DEFAULT_SHADE_EVENING_AZIMUTH))
        self.overlap_minutes = float(stored.get(c.CONF_SHADE_OVERLAP_MINUTES, c.DEFAULT_SHADE_OVERLAP_MINUTES))
        self.overlap_started_at = stored.get("overlap_started_at")
        self.manual_override_phase = stored.get("manual_override_phase")

    def stored_state(self) -> dict[str, Any]:
        return {
            c.CONF_SHADE_MORNING_AZIMUTH: self.morning_azimuth,
            c.CONF_SHADE_AFTERNOON_AZIMUTH: self.afternoon_azimuth,
            c.CONF_SHADE_EVENING_AZIMUTH: self.evening_azimuth,
            c.CONF_SHADE_OVERLAP_MINUTES: self.overlap_minutes,
            "minimum_morning_elevation": self.minimum_morning_elevation,
            "overlap_started_at": self.overlap_started_at,
            "manual_override_phase": self.manual_override_phase,
        }

    def subscribe(self) -> None:
        self.room_was_in_use_at_startup = self.room_in_use()
        shade_entities = (
            [
                entity_id
                for entity_id in (
                    c.SUN_ENTITY_ID,
                    self.morning_cover_entity_id,
                    self.afternoon_cover_entity_id,
                    self.room_in_use_entity_id,
                )
                if entity_id
            ]
            if self.morning_cover_entity_id and self.afternoon_cover_entity_id
            else []
        )
        if shade_entities:
            self._unsub = async_track_state_change_event(
                self.coordinator.hass, list(dict.fromkeys(shade_entities)), self.handle_change
            )

    def unsubscribe(self) -> None:
        if self._unsub is not None: self._unsub(); self._unsub = None

    def room_in_use(self) -> bool:
        entity_id = self.room_in_use_entity_id
        if not entity_id: return False
        state = self.coordinator.hass.states.get(entity_id)
        if state is None or str(state.state).lower() in {STATE_UNKNOWN, STATE_UNAVAILABLE}: return True
        return str(state.state).lower() != "off"

    def cover_position(self, entity_id: str) -> int | None:
        state = self.coordinator.hass.states.get(entity_id)
        if state is None or str(state.state).lower() in {STATE_UNKNOWN, STATE_UNAVAILABLE}: return None
        position = state.attributes.get("current_position")
        return int(position) if isinstance(position, (int, float)) else 0 if state.state == "closed" else 100 if state.state == "open" else None

    def arc_times(self) -> dict[str, time]:
        from astral.sun import azimuth, elevation, noon  # type: ignore[import-untyped]  # noqa: PLC0415

        local_now = dt_util.now()
        today = local_now.date()
        if today in self.arc_time_cache: return self.arc_time_cache[today]
        observer = get_astral_observer(self.coordinator.hass)
        solar_noon = dt_util.as_local(noon(observer, today))
        results: dict[str, time] = {}
        for key, target, morning in (
            ("morning", self.morning_azimuth, True),
            ("afternoon", self.afternoon_azimuth, False),
            ("evening", self.evening_azimuth, False),
        ):
            candidates: list[tuple[float, datetime]] = []
            for minute in range(24 * 60):
                point = datetime.combine(today, time(), tzinfo=local_now.tzinfo) + timedelta(minutes=minute)
                point_elevation = elevation(observer, point)
                minimum_elevation = self.minimum_morning_elevation if morning else 0
                if (point <= solar_noon) is not morning or point_elevation < minimum_elevation: continue
                distance = abs((azimuth(observer, point) - target + 180) % 360 - 180)
                candidates.append((distance, point))
            if candidates: results[key] = min(candidates, key=lambda item: item[0])[1].time().replace(tzinfo=None)
            elif key == "morning": results[key] = time(9, 30)
            elif key == "afternoon": results[key] = time(14, 0)
            else: results[key] = time(17, 0)
        self.arc_time_cache[today] = results
        return results

    def arc_time(self, key: str) -> time: return self.arc_times()[key]

    def arc_attributes(self, key: str) -> dict[str, float]:
        from astral.sun import elevation  # noqa: PLC0415

        local_now = dt_util.now()
        point = datetime.combine(local_now.date(), self.arc_time(key), tzinfo=local_now.tzinfo)
        target = {"morning": self.morning_azimuth, "afternoon": self.afternoon_azimuth, "evening": self.evening_azimuth}[key]
        return {
            "sun_azimuth": round(target, 2),
            "sun_elevation": round(elevation(get_astral_observer(self.coordinator.hass), point), 2),
            "minimum_sun_elevation": self.minimum_morning_elevation if key == "morning" else 0.0,
        }

    async def set_arc_time(self, key: str, value: time) -> None:
        from astral.sun import azimuth, elevation, noon  # noqa: PLC0415

        now = dt_util.now()
        point = datetime.combine(now.date(), value, tzinfo=now.tzinfo)
        observer = get_astral_observer(self.coordinator.hass)
        solar_noon = dt_util.as_local(noon(observer, now.date()))
        if key not in {"morning", "afternoon", "evening"}:
            raise ValueError(f"unknown shade arc: {key}")
        if elevation(observer, point) <= 0 or (point <= solar_noon) is not (key == "morning"):
            raise ServiceValidationError(
                translation_domain=c.DOMAIN,
                translation_key="invalid_sun_arc",
            )
        target = float(azimuth(observer, point))
        if key == "morning": self.morning_azimuth = target
        elif key == "afternoon":
            if target <= self.evening_azimuth: raise ServiceValidationError(translation_domain=c.DOMAIN, translation_key="invalid_sun_arc")
            self.afternoon_azimuth = target
        else:
            if target >= self.afternoon_azimuth: raise ServiceValidationError(translation_domain=c.DOMAIN, translation_key="invalid_sun_arc")
            self.evening_azimuth = target
        self.arc_time_cache.clear()
        await self.coordinator._save_state()
        self.coordinator.async_update_listeners()
        await self.coordinator.async_run_shade_evaluation("sun_arc")

    async def set_overlap(self, value: float) -> None:
        if not isfinite(value) or not 0 <= value <= 120:
            raise ServiceValidationError(translation_domain=c.DOMAIN, translation_key="invalid_shade_overlap")
        self.overlap_minutes = value
        await self.coordinator._save_state()
        self.coordinator.async_update_listeners()
        await self.coordinator.async_run_shade_evaluation("overlap")

    async def run_evaluation(self, trigger: str) -> None:
        async with self.coordinator._lock:
            result = await self.evaluate()
            self.coordinator.data = replace(
                self.coordinator.data, shade_phase=result.phase, shade_decision=result.reason
            )
            home, _ = self.coordinator._inputs.build()
            await self.coordinator._notifications.sync_full_status_activity(home, self.coordinator._active_aircon_timer())
            self.coordinator.async_update_listeners()
            await self.coordinator._save_state()

    async def evaluate(self) -> ShadeResult:
        covers_configured = bool(self.morning_cover_entity_id and self.afternoon_cover_entity_id)
        sun = self.coordinator.hass.states.get(c.SUN_ENTITY_ID)
        if not covers_configured:
            result = ShadeResult(ShadePhase.UNAVAILABLE, "Shade covers not configured", None, None)
        else:
            above = None if sun is None else sun.state == "above_horizon"
            rising = sun.attributes.get("rising") if sun is not None else None
            raw_azimuth = sun.attributes.get("azimuth") if sun is not None else None
            raw_elevation = sun.attributes.get("elevation") if sun is not None else None
            azimuth_value = float(raw_azimuth) if isinstance(raw_azimuth, (int, float)) else None
            elevation_value = float(raw_elevation) if isinstance(raw_elevation, (int, float)) else None
            enabled = self.coordinator.automatic_sun_shading and self.coordinator.control_mode is not c.ControlMode.DISABLED
            civil_dawn = get_astral_event_date(self.coordinator.hass, "dawn")
            local_now = dt_util.now()
            civil_daylight = (
                None
                if sun is None
                else bool(
                    above is True
                    or (
                        civil_dawn is not None
                        and rising is True
                        and dt_util.as_local(civil_dawn) <= local_now
                    )
                )
            )
            room_in_use = self.room_in_use()
            result = shade(self._shade_input(civil_daylight, rising, azimuth_value, elevation_value, enabled))
            if self.manual_override_phase != result.phase.value:
                self.manual_override_phase = None
            if result.phase is ShadePhase.AFTERNOON_OVERLAP and self.overlap_started_at is None:
                self.overlap_started_at = dt_util.utcnow().timestamp()
                result = shade(
                    self._shade_input(
                        civil_daylight,
                        rising,
                        azimuth_value,
                        elevation_value,
                        enabled,
                        now=self.overlap_started_at,
                    )
                )
            elif result.phase not in (ShadePhase.AFTERNOON_OVERLAP, ShadePhase.AFTERNOON):
                self.overlap_started_at = None
            self.recommended_result = result
            has_targets = result.morning_position is not None or result.afternoon_position is not None
            if (
                enabled
                and not self.initial_state_reconciled
                and self.room_was_in_use_at_startup
                and self.close_target_mismatched(result)
            ):
                self.manual_override_phase = result.phase.value
            if enabled: self.initial_state_reconciled = True
            if self.manual_override_phase == result.phase.value:
                result = ShadeResult(ShadePhase.MANUAL, "Manual curtain choice retained", None, None)
            elif room_in_use and has_targets:
                result = ShadeResult(ShadePhase.DEFERRED, result.reason + "; room is in use", None, None)
        self.last_result = result
        if (result.morning_position is not None or result.afternoon_position is not None) and self.coordinator.control_mode is c.ControlMode.AUTOMATIC:
            await self.apply(result)
        elif (result.morning_position is not None or result.afternoon_position is not None) and self.coordinator.control_mode is c.ControlMode.MONITOR:
            c.LOGGER.info("MONITOR: would apply shade state %s", result.phase.value)
        self.last_result = result
        return result

    def close_target_mismatched(self, result: ShadeResult) -> bool:
        return any(
            target == 0
            and (current := self.cover_position(entity_id)) is not None
            and abs(current - target) >= 1
            for entity_id, target in (
                (self.morning_cover_entity_id, result.morning_position),
                (self.afternoon_cover_entity_id, result.afternoon_position),
            )
        )

    def _shade_input(
        self,
        sun_above_horizon: bool | None,
        sun_rising: object,
        sun_azimuth: float | None,
        sun_elevation: float | None,
        enabled: bool,
        *,
        now: float | None = None,
    ) -> ShadeInput:
        return ShadeInput(
            enabled=enabled,
            sun_above_horizon=sun_above_horizon,
            sun_rising=bool(sun_rising) if isinstance(sun_rising, bool) else None,
            sun_azimuth=sun_azimuth,
            sun_elevation=sun_elevation,
            morning_azimuth=self.morning_azimuth,
            afternoon_azimuth=self.afternoon_azimuth,
            evening_azimuth=self.evening_azimuth,
            minimum_morning_elevation=self.minimum_morning_elevation,
            now=dt_util.utcnow().timestamp() if now is None else now,
            overlap_minutes=self.overlap_minutes,
            afternoon_overlap_started_at=self.overlap_started_at,
        )

    async def apply(self, result: ShadeResult) -> None:
        self.write_in_progress = True
        try:
            for entity_id, target in (
                (self.morning_cover_entity_id, result.morning_position),
                (self.afternoon_cover_entity_id, result.afternoon_position),
            ):
                if target is None: continue
                current = self.cover_position(entity_id)
                if current is None or abs(current - target) < 1: continue
                self.expected_positions[entity_id] = (target, dt_util.utcnow().timestamp() + 120)
                await self.coordinator._call_service("cover", "set_cover_position", {"entity_id": entity_id, "position": target})
        finally: self.write_in_progress = False

    @callback
    def handle_change(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        if old is None or new is None or old == new: return
        entity_id = event.data["entity_id"]
        if entity_id in (self.morning_cover_entity_id, self.afternoon_cover_entity_id):
            expected = self.expected_positions.get(entity_id)
            if expected is not None and dt_util.utcnow().timestamp() < expected[1]:
                position = self.cover_position(entity_id)
                if position == expected[0]:
                    self.expected_positions.pop(entity_id, None)
                    return
                if self.write_in_progress or str(new.state).lower() in {"opening", "closing"}:
                    return
                self.expected_positions.pop(entity_id, None)
            elif expected is not None:
                self.expected_positions.pop(entity_id, None)
            if not self.write_in_progress:
                self.manual_override_phase = self.recommended_result.phase.value
        task = self.coordinator.hass.async_create_task(
            self.run_evaluation(f"state:{entity_id}"), f"home_rules shade {entity_id}"
        )
        self.coordinator._climate_tasks.add(task); task.add_done_callback(self.coordinator._climate_tasks.discard)

    def recommendation(self) -> str | None:
        if self.room_in_use() or self.last_result.phase not in (ShadePhase.MANUAL, ShadePhase.DEFERRED):
            return None
        result = self.recommended_result
        desired = (
            (self.morning_cover_entity_id, result.morning_position),
            (self.afternoon_cover_entity_id, result.afternoon_position),
        )
        if all(
            target != 0 or (current := self.cover_position(entity_id)) is not None and abs(current - target) < 1
            for entity_id, target in desired
        ):
            return None
        action = {
            ShadePhase.NIGHT: "Close both curtains",
            ShadePhase.MORNING: "Close the verandah curtain",
            ShadePhase.AFTERNOON_OVERLAP: "Close both curtains",
            ShadePhase.AFTERNOON: "Close the backyard curtain",
        }.get(result.phase)
        return f"Recommend: {action}" if action else None
