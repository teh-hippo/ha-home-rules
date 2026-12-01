# fmt: off
# ruff: noqa: E501, E701, E702

import asyncio
from collections import deque
from contextlib import suppress
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import datetime, time, timedelta
from functools import partial
from math import ceil, isfinite
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_same_state,
    async_track_state_change_event,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import const as c
from .home_input import HomeInputReader
from .notification_controller import NotificationController
from .rules import (
    R_TIMER_EXPIRED,
    AirconMode,
    CachedState,
    HomeInput,
    HomeOutput,
    RuleParameters,
    adjust,
    apply_adjustment,
    current_state,
)
from .shade_controller import ShadeController
from .shade_rules import ShadePhase

_HOME_RECORD_FIELDS = ("generation", "grid_usage", "temperature", "temperature_available", "humidity", "humidity_available", "have_solar", "auto", "aircon_mode", "battery_discharge", "battery_charging", "battery_soc", "someone_home", "solar_forecast_recovery", "grid_available")
_SESSION_RECORD_FIELDS = ("tolerated", "reactivate_at", "solar_run_eligible", "solar_lost_at", "solar_recovered_at", "manual_seen_home", "pending_action", "pending_at", "pending_reason")
_CLEAR_ISSUES = (c.ISSUE_RUNTIME, c.ISSUE_ENTITY_MISSING, c.ISSUE_INVALID_UNIT, c.ISSUE_ENTITY_UNAVAILABLE)


@dataclass
class CoordinatorData:
    mode: HomeOutput = HomeOutput.OFF; adjustment: HomeOutput = HomeOutput.NO_CHANGE; decision: str = ""; solar_available: bool = False; auto_mode: bool = False; timer_finishes_at: datetime | None = None; last_evaluated: str | None = None; last_changed: str | None = None; shade_phase: ShadePhase = ShadePhase.DISABLED; shade_decision: str = "Automatic shading disabled"


class HomeRulesCoordinator(DataUpdateCoordinator[CoordinatorData]):
    config_entry: ConfigEntry
    _recent: deque[dict[str, Any]]
    _last_record: dict[str, Any]
    _last_changed: str | None
    _fallback_inputs: dict[str, str]

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        self.hass, self.config_entry = hass, config_entry; self._lock, self._session = asyncio.Lock(), CachedState(); self.control_mode, self.cooling_enabled, self.dry_mode_enabled = c.ControlMode.MONITOR, True, True
        self._inputs = HomeInputReader(self)
        self.only_cool_when_home = False
        self.power_policy = c.PowerPolicy.SOLAR_ONLY
        self.stop_at_comfort_temperature, self.automatic_target_notifications = False, True
        self._parameters: dict[str, float] = {}; self._auto_mode = self._initialized = self._first_refresh_done = False; self._recent, self._last_changed, self._last_record, self._fallback_inputs = deque(maxlen=c.MAX_RECENT_EVALUATIONS), None, {}, {}; self._aircon_timer_finishes_at: datetime | None = None
        self._aircon_run_started_at: datetime | None = None
        self._notifications = NotificationController(self)
        self._aircon_timer_aligned = False
        self.automatic_sun_shading = False
        self._shade = ShadeController(self)
        self._climate_unsub: CALLBACK_TYPE | None = None; self._climate_write_in_progress = False
        self._occupancy_unsub: CALLBACK_TYPE | None = None
        self._occupancy_confirmation_unsub: CALLBACK_TYPE | None = None
        self._pending_action_unsub: CALLBACK_TYPE | None = None
        self._mobile_action_unsub: CALLBACK_TYPE | None = None
        self._climate_tasks: set[asyncio.Task[Any]] = set()
        self._arrival_tasks: dict[str, asyncio.Task[None]] = {}
        self._automatic_setpoint: float | None = None; self._adjusted_setpoint: float | None = None; self._observed_setpoint: float | None = None
        self._store = Store[dict[str, Any]](hass, c.STORAGE_VERSION, f"{c.DOMAIN}_{config_entry.entry_id}")
        interval = timedelta(seconds=int(config_entry.options.get(c.CONF_EVAL_INTERVAL, c.DEFAULT_EVAL_INTERVAL))); name = f"{c.DOMAIN} ({config_entry.entry_id})"
        super().__init__(hass, c.LOGGER, name=name, update_interval=interval, always_update=True, config_entry=config_entry); self.data = CoordinatorData()

    def get_parameter(self, key: str, default: float) -> float: return float(self._parameters.get(key, self.config_entry.options.get(key, default)))
    @property
    def last_evaluation(self) -> dict[str, Any]: return deepcopy(self._last_record)
    @property
    def recent_evaluations(self) -> list[dict[str, Any]]: return deepcopy(list(self._recent))
    @property
    def occupancy_entity_id(self) -> str: return str(self.config_entry.options.get(c.CONF_OCCUPANCY_ENTITY_ID, c.HOME_ZONE_ENTITY_ID)).strip() or c.HOME_ZONE_ENTITY_ID
    @property
    def shade_phase(self) -> ShadePhase: return self._shade.phase
    @property
    def shade_overlap_minutes(self) -> float: return self._shade.overlap_minutes

    async def async_set_parameter(self, key: str, value: float) -> None:
        if key in (c.CONF_TEMPERATURE_THRESHOLD, c.CONF_TEMPERATURE_COOL):
            if not isfinite(value) or not c.MIN_TEMPERATURE <= value <= c.MAX_TEMPERATURE:
                raise ServiceValidationError(translation_domain=c.DOMAIN, translation_key="invalid_temperature_range")
            parameters = self.parameters
            if key == c.CONF_TEMPERATURE_THRESHOLD and value < parameters.temperature_cool:
                self._parameters[c.CONF_TEMPERATURE_COOL] = value
            elif key == c.CONF_TEMPERATURE_COOL and value > parameters.temperature_threshold:
                self._parameters[c.CONF_TEMPERATURE_THRESHOLD] = value
        self._parameters[key] = value; await self._save_state(); self.async_update_listeners()

    @property
    def parameters(self) -> RuleParameters:
        g, o = self.get_parameter, self.config_entry.options
        return RuleParameters(g(c.CONF_GENERATION_COOL_THRESHOLD, c.DEFAULT_GENERATION_COOL_THRESHOLD), g(c.CONF_GENERATION_DRY_THRESHOLD, c.DEFAULT_GENERATION_DRY_THRESHOLD), g(c.CONF_TEMPERATURE_THRESHOLD, c.DEFAULT_TEMPERATURE_THRESHOLD), c.DRY_MODE_HUMIDITY_CUTOFF, self.dry_mode_enabled, int(o.get(c.CONF_GRID_USAGE_DELAY, c.DEFAULT_GRID_USAGE_DELAY)), max(c.DEFAULT_REACTIVATE_DELAY_MINUTES, float(o.get(c.CONF_REACTIVATE_DELAY_MINUTES, c.DEFAULT_REACTIVATE_DELAY_MINUTES))), g(c.CONF_TEMPERATURE_COOL, c.DEFAULT_TEMPERATURE_COOL), self.stop_at_comfort_temperature, solar_run_on_minutes=float(o.get(c.CONF_SOLAR_RUN_ON_MINUTES, c.DEFAULT_SOLAR_RUN_ON_MINUTES)), evaluation_interval=float(o.get(c.CONF_EVAL_INTERVAL, c.DEFAULT_EVAL_INTERVAL)))

    async def async_set_mode(self, mode: c.ControlMode) -> None: self.control_mode = mode; await self._save_state()
    async def async_set_power_policy(self, policy: c.PowerPolicy) -> None: self.power_policy = policy; self._session.tolerated = 0; await self._save_state()

    async def async_initialize(self) -> None:
        stored = await self._store.async_load() or {}
        controls, session = stored.get("controls", {}), stored.get("session", {})
        mode = str(controls.get("mode", c.ControlMode.MONITOR))
        with suppress(ValueError): self.control_mode = c.ControlMode.AUTOMATIC if mode in {"solar_cooling", "boost_cooling"} else c.ControlMode(mode)
        with suppress(ValueError): self.power_policy = c.PowerPolicy(controls.get(c.CONF_POWER_POLICY, c.PowerPolicy.ALLOW_BATTERY_GRID if mode == "boost_cooling" else c.PowerPolicy.SOLAR_ONLY))
        self.cooling_enabled, self.dry_mode_enabled = bool(controls.get("cooling_enabled", True)), bool(controls.get(c.CONF_DRY_MODE_ENABLED, True))
        self.only_cool_when_home = bool(controls.get(c.CONF_ONLY_COOL_WHEN_HOME, False))
        self.stop_at_comfort_temperature = bool(controls.get(c.CONF_STOP_AT_COMFORT_TEMPERATURE, self.config_entry.options.get(c.CONF_MANUAL_COOLING_BEHAVIOUR) == "stop"))
        self.automatic_target_notifications = bool(controls.get(c.CONF_AUTOMATIC_TARGET_NOTIFICATIONS, True))
        self.automatic_sun_shading = bool(controls.get(c.CONF_SHADE_ENABLED, False))
        self._shade.restore(stored.get("shade", {}))
        last = session.get("last")
        legacy_delay = float(session.get("reactivate_delay", 0)) * float(self.config_entry.options.get(c.CONF_EVAL_INTERVAL, c.DEFAULT_EVAL_INTERVAL))
        pending_action: HomeOutput | None = None
        with suppress(TypeError, ValueError): pending_action = HomeOutput(session["pending_action"]) if session.get("pending_action") else None
        self._session = CachedState(reactivate_at=float(session.get("reactivate_at", dt_util.utcnow().timestamp() + legacy_delay if legacy_delay else 0)), tolerated=int(session.get("tolerated", 0)), last=HomeOutput(last) if last else None, failed_to_change=int(session.get("failed_to_change", 0)), solar_run_eligible=bool(session.get("solar_run_eligible", False)), solar_lost_at=session.get("solar_lost_at"), solar_recovered_at=session.get("solar_recovered_at"), manual_seen_home=bool(session.get("manual_seen_home", False)), pending_action=pending_action, pending_at=float(session.get("pending_at", 0)), pending_reason=session.get("pending_reason"))
        self._auto_mode, self._last_changed = bool(stored.get("auto_mode", False)), stored.get("last_changed")
        self._recent = deque(stored.get("recent_evaluations", []), maxlen=c.MAX_RECENT_EVALUATIONS)
        self._aircon_timer_finishes_at = dt_util.parse_datetime(str(v)) if (v := stored.get("aircon_timer_finishes_at")) else None
        self._aircon_timer_aligned = bool(stored.get("aircon_timer_aligned", False))
        if not self._aircon_timer_aligned and self._aircon_timer_finishes_at is not None and self._aircon_timer_finishes_at > dt_util.utcnow():
            self._aircon_timer_finishes_at = self._evaluation_aligned_deadline(self._aircon_timer_finishes_at)
            self._aircon_timer_aligned = True
        self._aircon_run_started_at = dt_util.parse_datetime(str(v)) if (v := stored.get("aircon_run_started_at")) else None
        legacy_notify = str(self.config_entry.options.get(c.CONF_NOTIFICATION_SERVICE, "")).strip()
        self._notifications.restore(stored, legacy_notify)
        last_target = self._recent[0].get("target_temperature") if self._recent and self._auto_mode else None
        self._automatic_setpoint = self._valid_setpoint(stored.get("automatic_setpoint", last_target))
        self._adjusted_setpoint = self._valid_setpoint(stored.get("adjusted_setpoint"))
        self._parameters = {}
        for k, v in stored.get("parameters", {}).items():
            if k not in c.PERSISTED_PARAMETER_KEYS: continue
            with suppress(TypeError, ValueError): self._parameters[str(k)] = float(v)
        if self._climate_unsub is None:
            self._climate_unsub = async_track_state_change_event(self.hass, [self._inputs.entity_id(c.CONF_CLIMATE_ENTITY_ID)], self._async_handle_climate_change)
            person_entities = [state.entity_id for state in self.hass.states.async_all("person")]
            self._occupancy_unsub = async_track_state_change_event(self.hass, list(dict.fromkeys([self.occupancy_entity_id, *person_entities])), self._async_handle_occupancy_change)
            self._mobile_action_unsub = self.hass.bus.async_listen(c.EVENT_MOBILE_APP_ACTION, self._async_handle_mobile_action)
            self._shade.subscribe()
            self.config_entry.async_on_unload(self._unsubscribe_climate)

    async def async_set_control(self, key: str, value: bool) -> None:
        setattr(self, key, value)
        await self._save_state()
        if key == c.CONF_SHADE_ENABLED: await self.async_run_shade_evaluation("switch")
    async def async_shutdown(self) -> None:
        self._unsubscribe_climate()
        tasks = tuple(self._climate_tasks)
        for task in tasks: task.cancel()
        if tasks: await asyncio.gather(*tasks, return_exceptions=True)
        self._climate_tasks.clear()
        arrival_tasks = tuple(self._arrival_tasks.values())
        for task in arrival_tasks: task.cancel()
        if arrival_tasks: await asyncio.gather(*arrival_tasks, return_exceptions=True)
        self._arrival_tasks.clear()
        await self._notifications.shutdown()
    def _unsubscribe_climate(self) -> None:
        if self._climate_unsub is not None: self._climate_unsub(); self._climate_unsub = None
        if self._occupancy_unsub is not None: self._occupancy_unsub(); self._occupancy_unsub = None
        if self._occupancy_confirmation_unsub is not None: self._occupancy_confirmation_unsub(); self._occupancy_confirmation_unsub = None
        if self._mobile_action_unsub is not None: self._mobile_action_unsub(); self._mobile_action_unsub = None
        if self._pending_action_unsub is not None: self._pending_action_unsub(); self._pending_action_unsub = None
        self._shade.unsubscribe()
    @staticmethod
    def _valid_setpoint(value: object) -> float | None:
        return float(value) if isinstance(value, (int, float)) and isfinite(value) else None

    def _reset_target_tracking(self) -> None:
        self._notifications.target_notified = False
        self._notifications.manual_target_armed = False
        self._automatic_setpoint = self._adjusted_setpoint = self._observed_setpoint = None

    def shade_arc_time(self, key: str) -> time: return self._shade.arc_time(key)

    def shade_arc_attributes(self, key: str) -> dict[str, float]:
        return self._shade.arc_attributes(key)

    async def async_set_shade_arc_time(self, key: str, value: time) -> None:
        await self._shade.set_arc_time(key, value)

    async def async_set_shade_overlap(self, value: float) -> None:
        await self._shade.set_overlap(value)

    async def async_run_shade_evaluation(self, trigger: str) -> None:
        await self._shade.run_evaluation(trigger)

    @callback
    def _async_handle_climate_change(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        if new is None: return
        state_changed = old is not None and old.state != new.state
        if state_changed and (old is None or old.state in (AirconMode.OFF, STATE_UNKNOWN, STATE_UNAVAILABLE)) and new.state not in (AirconMode.OFF, STATE_UNKNOWN, STATE_UNAVAILABLE):
            self._session.record_start(new.last_changed.timestamp(), self.parameters.reactivate_delay)
        if new.state == AirconMode.OFF:
            was_running = self._auto_mode or self._session.last in (HomeOutput.COOL, HomeOutput.DRY, HomeOutput.ON, HomeOutput.TIMER) or (old is not None and old.state not in (AirconMode.OFF, STATE_UNKNOWN, STATE_UNAVAILABLE))
            self._auto_mode = False; self._reset_target_tracking(); self._clear_aircon_timer(); self._aircon_run_started_at = None; self._session.last = HomeOutput.OFF
            self._session.clear_solar_run()
            if was_running:
                self._session.failed_to_change = 0
                self._session.record_stop(dt_util.utcnow().timestamp(), self.parameters.reactivate_delay)
        elif state_changed and self._session.last is HomeOutput.TIMER and old is not None and old.state in (AirconMode.OFF, STATE_UNKNOWN, STATE_UNAVAILABLE) and new.state not in (AirconMode.OFF, STATE_UNKNOWN, STATE_UNAVAILABLE):
            self._aircon_run_started_at = new.last_changed
            self._aircon_timer_finishes_at = self._evaluation_aligned_deadline(
                new.last_changed + self._aircon_timer_duration()
            )
            self._aircon_timer_aligned = True
            self._auto_mode = False
            self._notifications.comfort_action_pending = False
        elif self._notifications.comfort_action_pending and state_changed and old is not None and new.state not in (AirconMode.OFF, STATE_UNKNOWN, STATE_UNAVAILABLE):
            self._aircon_run_started_at = new.last_changed
            self._aircon_timer_finishes_at = self._evaluation_aligned_deadline(
                new.last_changed + self._aircon_timer_duration()
            )
            self._aircon_timer_aligned = True
            self._auto_mode = False
            self._session.last = HomeOutput.TIMER
            self._notifications.comfort_action_pending = False
        elif self._auto_mode and state_changed and new.state not in (AirconMode.OFF, STATE_UNKNOWN, STATE_UNAVAILABLE) and not self._climate_write_in_progress and old is not None and old.state not in (AirconMode.OFF, STATE_UNKNOWN, STATE_UNAVAILABLE):
            started_at = self._aircon_run_started_at or old.last_changed
            self._aircon_run_started_at = started_at
            self._aircon_timer_finishes_at = self._evaluation_aligned_deadline(started_at + self._aircon_timer_duration())
            self._aircon_timer_aligned = True
            self._auto_mode = False; self._reset_target_tracking()
        elif self._auto_mode and new.state in (AirconMode.COOL, AirconMode.DRY):
            target = self._valid_setpoint(new.attributes.get("temperature"))
            if not self._climate_write_in_progress and old is not None and old.attributes.get("temperature") != target and target is not None and target != self._automatic_setpoint: self._adjusted_setpoint = target
            if not self._climate_write_in_progress or target == self._automatic_setpoint: self._observed_setpoint = target
        elif new.state in (AirconMode.AUTO, AirconMode.HEAT, AirconMode.HEAT_COOL, AirconMode.FAN_ONLY):
            if self._auto_mode: self._auto_mode = False; self._reset_target_tracking()
        if state_changed and self._initialized and not self._climate_write_in_progress:
            task = self.hass.async_create_task(self._async_run_climate_evaluation(), "home_rules climate change")
            self._climate_tasks.add(task); task.add_done_callback(self._climate_tasks.discard)

    @callback
    def _async_handle_occupancy_change(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        entity_id = event.data["entity_id"]
        if entity_id.startswith("person.") and new is not None:
            if not self._first_refresh_done or old is None: return
            previous = str(old.state).lower() if old is not None else ""
            current = str(new.state).lower()
            if previous != "home" and current == "home":
                if task := self._arrival_tasks.pop(entity_id, None): task.cancel()
                task = self.hass.async_create_background_task(self._async_run_arrival_prompt(entity_id, new.last_changed), f"home_rules arrival {entity_id}")
                self._arrival_tasks[entity_id] = task; task.add_done_callback(partial(self._arrival_task_done, entity_id))
            elif previous == "home" and current != "home":
                if task := self._arrival_tasks.pop(entity_id, None): task.cancel()
            if self._initialized and entity_id == self.occupancy_entity_id:
                self._async_confirm_occupancy_change(new)
            return
        if self._initialized and old != new:
            self._async_confirm_occupancy_change(new)

    @callback
    def _async_confirm_occupancy_change(self, state: State | None) -> None:
        if self._occupancy_confirmation_unsub is not None: self._occupancy_confirmation_unsub()
        expected = state.state if state is not None else None
        self._occupancy_confirmation_unsub = async_track_same_state(
            self.hass,
            timedelta(minutes=c.DEFAULT_OCCUPANCY_CONFIRMATION_MINUTES),
            self._async_run_confirmed_occupancy_evaluation,
            lambda _entity_id, _old, new: (new.state if new is not None else None) == expected,
            self.occupancy_entity_id,
        )

    @callback
    def _async_handle_mobile_action(self, event: Event) -> None:
        action = event.data.get("action")
        if action in (c.ACTION_COMFORT_COOL, c.ACTION_COMFORT_DISMISS):
            task = self.hass.async_create_task(self._notifications.handle_comfort_action(str(action)), "home_rules mobile action")
        elif action == c.ACTION_TIMER_EXTEND:
            task = self.hass.async_create_task(self._async_extend_aircon_timer(), "home_rules timer extension")
        else: return
        self._climate_tasks.add(task); task.add_done_callback(self._climate_tasks.discard)

    async def _async_extend_aircon_timer(self) -> None:
        async with self._lock:
            timer = self._active_aircon_timer()
            if timer is None or self._session.last is not HomeOutput.TIMER: return
            self._aircon_timer_finishes_at = self._evaluation_aligned_deadline(timer + timedelta(minutes=c.TIMER_EXTENSION_MINUTES))
            self._aircon_timer_aligned = True
            self._notifications.live_activity_completed_at = None
            self._notifications.aircon_timer_completion_pending = False
            home, _ = self._inputs.build()
            await self._notifications.sync_live_activity(home, self._aircon_timer_finishes_at)
            await self._save_state()
            self._last_record = {
                **self._last_record,
                "trigger": "timer_extend",
                "mode": HomeOutput.TIMER.value,
                "adjustment": HomeOutput.NO_CHANGE.value,
                "reason": f"Timer extended by {c.TIMER_EXTENSION_MINUTES} minutes",
                "time": dt_util.utcnow().isoformat(),
            }
            self.async_set_updated_data(CoordinatorData(
                mode=HomeOutput.TIMER,
                adjustment=HomeOutput.NO_CHANGE,
                decision=f"{HomeOutput.TIMER.value} - {self._last_record['reason']}",
                solar_available=home.have_solar,
                auto_mode=self._auto_mode,
                timer_finishes_at=self._aircon_timer_finishes_at,
                last_evaluated=self._last_record["time"],
                last_changed=self._last_changed,
            ))

    async def _async_run_occupancy_evaluation(self) -> None:
        try: await self.async_run_evaluation("occupancy")
        except UpdateFailed as err: self.async_set_update_error(err)

    async def _async_run_confirmed_occupancy_evaluation(self) -> None:
        self._occupancy_confirmation_unsub = None
        await self._async_run_occupancy_evaluation()

    @callback
    def _arrival_task_done(self, person_entity_id: str, task: asyncio.Task[None]) -> None:
        if self._arrival_tasks.get(person_entity_id) is task: self._arrival_tasks.pop(person_entity_id, None)

    async def _async_run_arrival_prompt(self, person_entity_id: str, arrived_at: datetime) -> None:
        await asyncio.sleep(60)
        person = self.hass.states.get(person_entity_id)
        if person is None or str(person.state).lower() != "home" or person.last_changed != arrived_at: return
        service = self._notifications.comfort_service
        if not service: return
        try: await self.async_run_evaluation("arrival", prompt_service=service)
        except UpdateFailed as err: self.async_set_update_error(err)

    async def async_run_evaluation(self, trigger: str = "manual", prompt_service: str | None = None) -> None: self.async_set_updated_data(await self._evaluate_with_error_handling(trigger, prompt_service))

    async def _async_run_climate_evaluation(self) -> None:
        try: await self.async_run_evaluation("climate")
        except UpdateFailed as err: self.async_set_update_error(err)

    @callback
    def _async_handle_pending_action(self, _now: datetime) -> None:
        if self._pending_action_unsub is not None: self._pending_action_unsub()
        self._pending_action_unsub = None
        task = self.hass.async_create_task(self._async_run_pending_action_evaluation(), "home_rules pending action")
        self._climate_tasks.add(task); task.add_done_callback(self._climate_tasks.discard)

    async def _async_run_pending_action_evaluation(self) -> None:
        try: await self.async_run_evaluation("pending_action")
        except UpdateFailed as err: self.async_set_update_error(err)

    def _sync_pending_action_callback(self) -> None:
        if self._pending_action_unsub is not None: self._pending_action_unsub(); self._pending_action_unsub = None
        if self._session.pending_action is None or self._session.pending_at <= 0: return
        deadline = dt_util.utc_from_timestamp(max(dt_util.utcnow().timestamp(), self._session.pending_at))
        self._pending_action_unsub = async_track_point_in_utc_time(self.hass, self._async_handle_pending_action, deadline)

    async def _async_update_data(self) -> CoordinatorData:
        return await self._evaluate_with_error_handling("poll")

    async def _evaluate_with_error_handling(self, trigger: str, prompt_service: str | None = None) -> CoordinatorData:
        try: return await self._evaluate(trigger, prompt_service)
        except ConfigEntryNotReady as err: raise UpdateFailed(str(err)) from err
        except Exception as err:  # noqa: BLE001
            self._create_issue(c.ISSUE_RUNTIME, {"error": str(err)})
            raise UpdateFailed(translation_domain=c.DOMAIN, translation_key="update_failed", translation_placeholders={"error": str(err)}) from err

    async def _evaluate(self, trigger: str, prompt_service: str | None = None) -> CoordinatorData:
        async with self._lock:
            now = dt_util.utcnow().isoformat(); self._fallback_inputs = {}; self._clear_issue(c.ISSUE_ENTITY_UNAVAILABLE); home, _ = self._inputs.build(); params = self.parameters
            if home.aircon_mode not in (AirconMode.OFF, AirconMode.UNKNOWN) and self._aircon_run_started_at is None: self._remember_aircon_run_start()
            if not self._initialized and not home.auto and home.aircon_mode not in (AirconMode.OFF, AirconMode.UNKNOWN) and self._aircon_timer_finishes_at is None:
                self._ensure_aircon_timer()
                timer = self._active_aircon_timer()
                home = replace(home, timer=timer is not None and self._session.last is HomeOutput.TIMER, timer_expired=timer is None)
            recovery_check_at = self._session.solar_lost_at + max(1, params.grid_usage_delay) * params.evaluation_interval if self._session.solar_lost_at is not None else None
            if home.auto and home.aircon_mode in (AirconMode.COOL, AirconMode.DRY) and home.allow_paid_power and self._session.solar_run_eligible and recovery_check_at is not None and home.now >= recovery_check_at and (not home.have_solar or home.grid_usage > 0 or home.battery_discharge > 0):
                home = replace(home, solar_forecast_recovery=await self._inputs.solar_forecast_recovery(params, home.aircon_mode))
            if trigger == "climate": home = replace(home, count_power_tolerance=False)
            if home.aircon_mode is AirconMode.OFF: self._clear_aircon_timer(); self._aircon_run_started_at = None; home = replace(home, timer=False, timer_expired=False)
            current = current_state(home); smoothed_gen = self._inputs.smoothed_generation(home.generation); decision_home = replace(home, generation=smoothed_gen)
            if not self._initialized: self._initialized = True; self._sync_on_startup(current, home)
            elif self._session.last is None: self._session.last = current
            previous_reactivate_at = self._session.reactivate_at
            is_monitor = self.control_mode is c.ControlMode.MONITOR
            monitor_stop = is_monitor and decision_home.aircon_mode is not AirconMode.OFF
            if monitor_stop: self._session.reactivate_at = 0
            adjustment, reason = adjust(params, decision_home, self._session); target_temperature = self._adjusted_setpoint if home.auto and self._adjusted_setpoint is not None else params.temperature_cool
            if monitor_stop: self._session.reactivate_at = previous_reactivate_at
            if reason == R_TIMER_EXPIRED and self._aircon_timer_finishes_at is None: self._aircon_timer_finishes_at = dt_util.utcnow()
            previous = self._session.last; applied = apply_adjustment(self._session, current, adjustment)
            if is_monitor: self._session.failed_to_change, applied = 0, True
            if not applied: raise HomeAssistantError("failed to apply adjustment")
            completion_pending = reason == R_TIMER_EXPIRED and self.control_mode is c.ControlMode.AUTOMATIC
            if completion_pending: self._notifications.aircon_timer_completion_pending = True
            try: await self._execute_adjustment(adjustment, target_temperature)
            except Exception:
                if completion_pending: self._notifications.aircon_timer_completion_pending = False
                if adjustment is HomeOutput.OFF: self._session.reactivate_at = previous_reactivate_at
                raise
            if adjustment is HomeOutput.OFF and (climate_state := self.hass.states.get(self._inputs.entity_id(c.CONF_CLIMATE_ENTITY_ID))) is not None and climate_state.state != AirconMode.OFF:
                self._session.reactivate_at = previous_reactivate_at
            if adjustment is HomeOutput.NO_CHANGE and home.auto and home.enabled and home.temperature_available and home.aircon_mode in (AirconMode.COOL, AirconMode.DRY) and self.control_mode is c.ControlMode.AUTOMATIC:
                climate = self._inputs.state(c.CONF_CLIMATE_ENTITY_ID, "climate")
                if climate.attributes.get("temperature") is not None and climate.attributes["temperature"] != target_temperature: await self._set_climate_target(target_temperature)
            shade_result = await self._shade.evaluate(trigger)
            timer = self._active_aircon_timer() if adjustment is not HomeOutput.OFF else None
            if previous is not None and previous != self._session.last and adjustment is not HomeOutput.RESET and (self._first_refresh_done or adjustment is not HomeOutput.TIMER): self._last_changed = now
            activity_home = home
            if adjustment in (HomeOutput.COOL, HomeOutput.DRY, HomeOutput.OFF) and (state := self.hass.states.get(self._inputs.entity_id(c.CONF_CLIMATE_ENTITY_ID))) is not None:
                with suppress(ValueError): activity_home = replace(home, aircon_mode=AirconMode(str(state.state).lower().strip()))
            await self._notifications.sync_live_activity(activity_home, timer)
            await self._notifications.maybe_notify_target(home, adjustment, params)
            await self._notifications.maybe_prompt_for_comfort(home, adjustment, prompt_service)
            await self._notifications.sync_pending_action()
            mode = HomeOutput.TIMER if timer is not None and home.enabled else self._session.last or current
            record = {"time": now, "trigger": trigger, "current": current.value, "adjustment": adjustment.value, "mode": mode.value, "reason": reason, "dry_run": is_monitor, "control_mode": self.control_mode.value, "power_policy": self.power_policy.value, "target_temperature": target_temperature, "adjusted_setpoint": self._adjusted_setpoint, "stop_at_comfort_temperature": params.stop_at_comfort_temperature, "automatic_target_notifications": self.automatic_target_notifications, "raw_generation": home.generation, "smoothed_generation": round(smoothed_gen, 1), "fallback_inputs": dict(self._fallback_inputs), "reactivate_delay_remaining": max(0.0, self._session.reactivate_at - home.now), "solar_run_on_deadline": self._session.solar_run_on_deadline(params), "shade_phase": shade_result.phase.value, "shade_decision": shade_result.reason, "shade_manual_override": self._shade.manual_override_phase, "shade_room_in_use": self._shade.room_in_use(), "shade_owned_closed": self._shade.owned_closed_entities, "shade_restore_prompt": bool(self._shade.restore_prompt_transition), "shade_restore_prompt_expires_at": self._shade.restore_prompt_expires_at or None} | {k: getattr(home, k) for k in _HOME_RECORD_FIELDS} | {k: getattr(self._session, k) for k in _SESSION_RECORD_FIELDS}
            record["parameters"] = asdict(params)
            self._last_record = record; self._recent.appendleft(record); await self._save_state(); self.hass.bus.async_fire(c.EVENT_EVALUATION, record)
            self._sync_pending_action_callback()
            for issue in _CLEAR_ISSUES: self._clear_issue(issue)
            self._first_refresh_done = True
            return CoordinatorData(mode=mode, adjustment=adjustment, decision=f"{mode.value} - {reason}", solar_available=home.have_solar, auto_mode=self._auto_mode, timer_finishes_at=timer, last_evaluated=now, last_changed=self._last_changed, shade_phase=shade_result.phase, shade_decision=shade_result.reason)

    def _sync_on_startup(self, current: HomeOutput, home: HomeInput) -> None:
        if home.aircon_mode is AirconMode.OFF and self._session.last in (HomeOutput.COOL, HomeOutput.DRY, HomeOutput.ON, HomeOutput.TIMER) and self._session.reactivate_at <= home.now:
            self._session.record_stop(home.now, self.parameters.reactivate_delay)
        if self._session.last is None: self._session.last = current
        elif home.timer and self._session.last is HomeOutput.TIMER:         return
        elif self._session.last is HomeOutput.TIMER and home.aircon_mode is not AirconMode.OFF: return  # cap elapsed while down but aircon still on: keep TIMER so adjust() issues OFF, don't re-arm
        elif self._session.last != current: c.LOGGER.info("Startup sync: restoring from %s to live state %s", self._session.last.value, current.value); self._session.last = current

    async def _call_service(self, domain: str, service: str, data: dict[str, Any]) -> None:
        try: await self.hass.services.async_call(domain, service, data, blocking=True)
        except ServiceValidationError as err: raise HomeAssistantError(f"service call failed: {err}") from err

    async def _set_climate_target(self, target_temperature: float, mode: str | None = None) -> None:
        climate = self._inputs.entity_id(c.CONF_CLIMATE_ENTITY_ID); self._automatic_setpoint = target_temperature
        state = self.hass.states.get(climate)
        self._observed_setpoint = self._valid_setpoint(state.attributes.get("temperature")) if state is not None else None
        self._climate_write_in_progress = True
        try:
            if mode is not None: await self._call_service("climate", "set_hvac_mode", {"entity_id": climate, "hvac_mode": mode})
            await self._call_service("climate", "set_temperature", {"entity_id": climate, "temperature": target_temperature})
        finally:
            self._climate_write_in_progress = False
            state = self.hass.states.get(climate)
            if state is not None and self._valid_setpoint(state.attributes.get("temperature")) == target_temperature: self._observed_setpoint = target_temperature

    async def _execute_adjustment(self, adjustment: HomeOutput, target_temperature: float) -> None:
        if adjustment in (HomeOutput.NO_CHANGE, HomeOutput.RESET, HomeOutput.DISABLED): return
        if self.control_mode is c.ControlMode.MONITOR: c.LOGGER.info("MONITOR: would apply adjustment %s", adjustment.value)
        else:
            climate = str(self._inputs.entity_id(c.CONF_CLIMATE_ENTITY_ID))
            if adjustment in (HomeOutput.COOL, HomeOutput.DRY):
                await self._set_climate_target(target_temperature, adjustment.value.lower())
            elif adjustment is HomeOutput.OFF:
                self._climate_write_in_progress = True
                try: await self._call_service("climate", "turn_off", {"entity_id": climate})
                finally: self._climate_write_in_progress = False
        if adjustment is HomeOutput.TIMER:
            self._ensure_aircon_timer()
        if adjustment in (HomeOutput.COOL, HomeOutput.DRY):
            self._clear_aircon_timer()
            self._remember_aircon_run_start()
            if self._aircon_run_started_at is None: self._aircon_run_started_at = dt_util.utcnow()
            if not self._auto_mode: self._notifications.target_notified = False
            self._auto_mode = True
        elif adjustment is HomeOutput.OFF and self.control_mode is not c.ControlMode.MONITOR: self._auto_mode = False

    def _active_aircon_timer(self) -> datetime | None:
        deadline = self._aircon_timer_finishes_at
        return deadline if deadline is not None and deadline > dt_util.utcnow() else None

    def _aircon_timer_duration(self) -> timedelta:
        return timedelta(minutes=max(1, int(self.config_entry.options.get(c.CONF_AIRCON_TIMER_DURATION, c.DEFAULT_AIRCON_TIMER_DURATION))))

    def _evaluation_aligned_deadline(self, requested: datetime) -> datetime:
        interval = max(60, int(self.config_entry.options.get(c.CONF_EVAL_INTERVAL, c.DEFAULT_EVAL_INTERVAL)))
        for record in self._recent:
            if record.get("trigger") != "poll": continue
            anchor = dt_util.parse_datetime(str(record.get("time", "")))
            if anchor is not None:
                cycles = max(0, ceil((requested - anchor).total_seconds() / interval))
                return anchor + timedelta(seconds=cycles * interval)
        return requested

    def _remember_aircon_run_start(self) -> None:
        climate = self.hass.states.get(self._inputs.entity_id(c.CONF_CLIMATE_ENTITY_ID))
        if climate is not None and climate.state not in (AirconMode.OFF, STATE_UNKNOWN, STATE_UNAVAILABLE):
            self._aircon_run_started_at = self._aircon_run_started_at or climate.last_changed

    def _ensure_aircon_timer(self) -> None:
        self._remember_aircon_run_start()
        if self._aircon_timer_finishes_at is None and self._aircon_run_started_at is not None:
            self._aircon_timer_finishes_at = self._evaluation_aligned_deadline(
                self._aircon_run_started_at + self._aircon_timer_duration()
            )
            self._aircon_timer_aligned = True

    def _clear_aircon_timer(self) -> None:
        self._aircon_timer_finishes_at = None; self._aircon_timer_aligned = False; self._session.manual_seen_home = False

    async def _save_state(self) -> None:
        session = asdict(self._session); session["last"] = self._session.last.value if self._session.last else None
        history_size = max(1, int(self.config_entry.options.get(c.CONF_SMOOTHING_WINDOW, c.DEFAULT_SMOOTHING_WINDOW)))
        await self._store.async_save({"controls": {"mode": self.control_mode.value, c.CONF_POWER_POLICY: self.power_policy.value, "cooling_enabled": self.cooling_enabled, c.CONF_DRY_MODE_ENABLED: self.dry_mode_enabled, c.CONF_ONLY_COOL_WHEN_HOME: self.only_cool_when_home, c.CONF_STOP_AT_COMFORT_TEMPERATURE: self.stop_at_comfort_temperature, c.CONF_AUTOMATIC_TARGET_NOTIFICATIONS: self.automatic_target_notifications, c.CONF_SHADE_ENABLED: self.automatic_sun_shading}, "session": session, "auto_mode": self._auto_mode, "last_changed": self._last_changed, "recent_evaluations": list(self._recent)[:history_size], "aircon_run_started_at": self._aircon_run_started_at and self._aircon_run_started_at.isoformat(), "aircon_timer_finishes_at": self._aircon_timer_finishes_at and self._aircon_timer_finishes_at.isoformat(), "aircon_timer_aligned": self._aircon_timer_aligned, "automatic_setpoint": self._automatic_setpoint, "adjusted_setpoint": self._adjusted_setpoint, "parameters": dict(self._parameters), "shade": self._shade.stored_state(), **self._notifications.stored_state()})

    def _create_issue(self, issue: str, placeholders: dict[str, str]) -> None:
        ir.async_create_issue(self.hass, c.DOMAIN, f"{self.config_entry.entry_id}_{issue}", is_fixable=False, is_persistent=False, severity=ir.IssueSeverity.ERROR, translation_key=issue, translation_placeholders=placeholders)

    def _clear_issue(self, issue: str) -> None: ir.async_delete_issue(self.hass, c.DOMAIN, f"{self.config_entry.entry_id}_{issue}")


type HomeRulesConfigEntry = ConfigEntry[HomeRulesCoordinator]
