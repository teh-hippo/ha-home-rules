from collections import deque
from collections.abc import Mapping
from contextlib import suppress
from datetime import date, datetime, time, timedelta
from functools import partial
from math import isfinite
from typing import TYPE_CHECKING, Any

from homeassistant.const import STATE_BUFFERING, STATE_ON, STATE_PAUSED, STATE_PLAYING, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.sun import get_astral_observer
from homeassistant.util import dt as dt_util

from . import const as c
from .shade_rules import ShadeInput, ShadePhase, ShadeResult, shade

if TYPE_CHECKING:
    from .coordinator import HomeRulesCoordinator

_FLOAT_FIELDS = (
    ("morning_azimuth", c.CONF_SHADE_MORNING_AZIMUTH, c.DEFAULT_SHADE_MORNING_AZIMUTH),
    ("minimum_morning_elevation", "minimum_morning_elevation", c.DEFAULT_SHADE_MORNING_ELEVATION),
    ("afternoon_azimuth", c.CONF_SHADE_AFTERNOON_AZIMUTH, c.DEFAULT_SHADE_AFTERNOON_AZIMUTH),
    ("evening_azimuth", c.CONF_SHADE_EVENING_AZIMUTH, c.DEFAULT_SHADE_EVENING_AZIMUTH),
    ("overlap_minutes", c.CONF_SHADE_OVERLAP_MINUTES, c.DEFAULT_SHADE_OVERLAP_MINUTES),
)
_SCALAR_FIELDS = ("overlap_started_at", "manual_override_phase", "handled_evening_transition", "restore_prompt_transition")
_FALLBACK_ARC_TIMES = {"morning": time(9, 30), "afternoon": time(14, 0), "evening": time(17, 0)}
_ARC_ACTIONS = {ShadePhase.MORNING: "Close the verandah curtain", ShadePhase.AFTERNOON_OVERLAP: "Close both curtains", ShadePhase.AFTERNOON: "Close the backyard curtain"}
_VALID_PHASES = {phase.value for phase in ShadePhase}
_UNAVAILABLE = {STATE_UNKNOWN, STATE_UNAVAILABLE}
_MOVING = {"opening", "closing"}


_ACTIVE_MEDIA_STATES = {STATE_PLAYING, STATE_PAUSED, STATE_BUFFERING}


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
    def room_in_use_entity_id(self) -> str:
        return self._opt(c.CONF_SHADE_ROOM_IN_USE_ENTITY_ID)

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
        self.observed_phase_at = self.restore_prompt_expires_at = 0.0
        for attr, key, default in _FLOAT_FIELDS:
            setattr(self, attr, float(stored.get(key, default)))
        for attr in _SCALAR_FIELDS:
            setattr(self, attr, stored.get(attr))
        raw_phase = stored.get("observed_phase")
        self.observed_phase = raw_phase if raw_phase in _VALID_PHASES else None
        with suppress(TypeError, ValueError):
            self.observed_phase_at = float(stored.get("observed_phase_at", 0))
        with suppress(TypeError, ValueError):
            self.restore_prompt_expires_at = float(stored.get("restore_prompt_expires_at", 0))
        configured = self.configured_cover_entity_ids
        if isinstance(owned := stored.get("owned_closed_covers"), Mapping):
            for eid, details in owned.items():
                if isinstance(details, Mapping) and str(eid) in configured:
                    with suppress(TypeError, ValueError):
                        self.owned_closed_covers[str(eid)] = {"phase": str(details.get("phase", "")), "closed_at": float(details.get("closed_at", 0))}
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
            **{attr: getattr(self, attr) for attr in _SCALAR_FIELDS},
            "observed_phase": self.observed_phase,
            "observed_phase_at": self.observed_phase_at,
            "owned_closed_covers": self.owned_closed_covers,
            "expected_positions": {eid: list(pending) for eid, pending in self.expected_positions.items()},
            "restore_prompt_covers": self.restore_prompt_covers,
            "restore_prompt_expires_at": self.restore_prompt_expires_at,
        }

    def subscribe(self) -> None:
        if self.morning_cover_entity_id and self.afternoon_cover_entity_id:
            entities = [eid for eid in (c.SUN_ENTITY_ID, self.morning_cover_entity_id, self.afternoon_cover_entity_id, self.room_in_use_entity_id) if eid]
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

    def room_in_use(self) -> bool:
        if not (entity_id := self.room_in_use_entity_id):
            return False
        state = self.coordinator.hass.states.get(entity_id)
        if state is None:
            return False
        raw = str(state.state).lower()
        return raw in _ACTIVE_MEDIA_STATES if entity_id.startswith("media_player.") else raw == STATE_ON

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

    async def evaluate(self, trigger: str = "poll") -> ShadeResult:
        self._reconcile_persisted_writes()
        pure_result: ShadeResult | None = None
        transition: str | None = None
        if not (self.morning_cover_entity_id and self.afternoon_cover_entity_id):
            result = ShadeResult(ShadePhase.UNAVAILABLE, "Shade covers not configured", None, None)
        else:
            sun = self.coordinator.hass.states.get(c.SUN_ENTITY_ID)
            rising = sun.attributes.get("rising") if sun is not None else None
            az = float(raw) if sun is not None and isinstance(raw := sun.attributes.get("azimuth"), (int, float)) else None
            el = float(raw) if sun is not None and isinstance(raw := sun.attributes.get("elevation"), (int, float)) else None
            enabled = self.coordinator.automatic_sun_shading and self.coordinator.control_mode is not c.ControlMode.DISABLED
            daylight = None if sun is None else sun.state == "above_horizon"
            room_in_use = self.room_in_use()
            result = shade(self._shade_input(daylight, rising, az, el, enabled))
            pure_result = result
            if self.manual_override_phase != result.phase.value:
                self.manual_override_phase = None
            if result.phase is ShadePhase.AFTERNOON_OVERLAP and self.overlap_started_at is None:
                self.overlap_started_at = dt_util.utcnow().timestamp()
                result = shade(self._shade_input(daylight, rising, az, el, enabled, now=self.overlap_started_at))
            elif result.phase not in (ShadePhase.AFTERNOON_OVERLAP, ShadePhase.AFTERNOON):
                self.overlap_started_at = None
            self.recommended_result = result
            has_targets = result.morning_position is not None or result.afternoon_position is not None
            result, transition = self._evening_transition_result(result, room_in_use, enabled)
            self._refresh_restore_prompt(pure_result.phase, room_in_use)
            if self.manual_override_phase == result.phase.value:
                result = ShadeResult(ShadePhase.MANUAL, "Manual curtain choice retained", None, None)
            elif room_in_use and has_targets:
                result = ShadeResult(ShadePhase.DEFERRED, f"{result.reason}; room is in use", None, None)
            elif self.restore_prompt_transition:
                msg = "Evening curtain restore deferred; room is in use" if room_in_use else "Evening curtain restore requires attention"
                result = ShadeResult(ShadePhase.DEFERRED, msg, result.morning_position, result.afternoon_position)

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

    def _evening_transition_result(self, result: ShadeResult, room_in_use: bool, enabled: bool) -> tuple[ShadeResult, str | None]:
        now = dt_util.now()
        transition = f"{now.date().isoformat()}:evening"
        prev_day = dt_util.as_local(dt_util.utc_from_timestamp(self.observed_phase_at)).date() if self.observed_phase_at else None
        crossing = (
            result.phase is ShadePhase.EVENING
            and self.observed_phase in {ShadePhase.AFTERNOON.value, ShadePhase.AFTERNOON_OVERLAP.value}
            and prev_day == now.date()
            and self.handled_evening_transition != transition
            and enabled
            and self.coordinator.control_mode is c.ControlMode.AUTOMATIC
        )
        if not crossing:
            return result, None
        owned: list[str] = []
        manual: list[str] = []
        now_ts = dt_util.utcnow().timestamp()
        for eid in self.configured_cover_entity_ids:
            if (exp := self.expected_positions.get(eid)) is not None and exp[0] == 0 and exp[1] > now_ts:
                owned.append(eid)
            elif (pos := self.cover_position(eid)) is not None and pos < 1:
                (owned if eid in self.owned_closed_covers else manual).append(eid)
        blocked = sorted(set(manual + owned if room_in_use else manual))
        if blocked:
            self.restore_prompt_transition, self.restore_prompt_covers = transition, blocked
            self.restore_prompt_expires_at = 0.0 if room_in_use else now_ts + c.SHADE_RESTORE_PROMPT_MINUTES * 60
        else:
            self._clear_restore_prompt()
        targets = [] if room_in_use else owned
        morning = 100 if self.morning_cover_entity_id in targets else None
        afternoon = 100 if self.afternoon_cover_entity_id in targets else None
        if blocked:
            return ShadeResult(ShadePhase.DEFERRED, f"Evening restore blocked: {', '.join(self.cover_name(e) for e in blocked)}", morning, afternoon), transition
        if targets:
            return ShadeResult(ShadePhase.EVENING, result.reason, morning, afternoon), transition
        return result, transition

    def _clear_restore_prompt(self) -> None:
        self.restore_prompt_transition = None
        self.restore_prompt_covers = []
        self.restore_prompt_expires_at = 0.0
        self.coordinator.cancel_utc_callback("shade-prompt")
        self._scheduled_prompt_at = None

    def _refresh_restore_prompt(self, phase: ShadePhase, room_in_use: bool) -> None:
        if not self.restore_prompt_transition:
            return
        if phase is not ShadePhase.EVENING:
            self._clear_restore_prompt()
            return
        self.restore_prompt_covers = [eid for eid in self.restore_prompt_covers if self.cover_position(eid) != 100]
        if not self.restore_prompt_covers:
            self._clear_restore_prompt()
            return
        if room_in_use:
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
        if target == 0 and phase:
            self.owned_closed_covers[entity_id] = {"phase": phase, "closed_at": dt_util.utcnow().timestamp()}
        elif target == 100:
            self.owned_closed_covers.pop(entity_id, None)

    def _shade_input(self, above: bool | None, rising: object, az: float | None, el: float | None, enabled: bool, *, now: float | None = None) -> ShadeInput:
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
        )

    async def apply(self, result: ShadeResult) -> None:
        for eid, target in ((self.morning_cover_entity_id, result.morning_position), (self.afternoon_cover_entity_id, result.afternoon_position)):
            if target is None or (cur := self.cover_position(eid)) is None:
                continue
            pending = self.expected_positions.get(eid)
            if pending is not None and pending[0] == target and f"shade-settle:{eid}" in self.coordinator._tracked_unsubs:
                continue
            reversing = target == 100 and pending is not None and pending[0] == 0
            if abs(cur - target) < 1 and not reversing:
                continue
            self.expected_positions[eid] = (target, dt_util.utcnow().timestamp() + 120, result.phase.value)
            await self.coordinator._call_service("cover", "set_cover_position", {"entity_id": eid, "position": target})

    @callback
    def handle_change(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        if old is None or new is None or old == new:
            return
        eid = event.data["entity_id"]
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
                if self.recommended_result.phase in (ShadePhase.MORNING, ShadePhase.AFTERNOON_OVERLAP, ShadePhase.AFTERNOON):
                    self.manual_override_phase = self.recommended_result.phase.value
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
        if self.recommended_result.phase in (ShadePhase.MORNING, ShadePhase.AFTERNOON_OVERLAP, ShadePhase.AFTERNOON):
            self.manual_override_phase = self.recommended_result.phase.value
        await self.coordinator.async_run_shade_evaluation(f"settle:{eid}")

    def recommendation(self) -> str | None:
        if self.room_in_use():
            return None
        if self.restore_prompt_transition and dt_util.utcnow().timestamp() < self.restore_prompt_expires_at:
            names = ", ".join(self.cover_name(eid) for eid in self.restore_prompt_covers)
            return f"Recommend: Open {names}" if names else None
        if self.last_result.phase not in (ShadePhase.MANUAL, ShadePhase.DEFERRED):
            return None
        result = self.recommended_result
        desired = ((self.morning_cover_entity_id, result.morning_position), (self.afternoon_cover_entity_id, result.afternoon_position))
        if all(target != 0 or ((cur := self.cover_position(eid)) is not None and abs(cur - target) < 1) for eid, target in desired):
            return None
        return f"Recommend: {action}" if (action := _ARC_ACTIONS.get(result.phase)) else None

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
