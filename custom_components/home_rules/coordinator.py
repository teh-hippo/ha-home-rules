import asyncio
from collections import deque
from collections.abc import Callable, Coroutine
from contextlib import suppress
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from math import isfinite
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Context, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_point_in_utc_time, async_track_same_state, async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import const as c
from .home_input import HomeInputReader, _InputIssueError, parse_occupancy_state
from .notification_controller import NotificationController
from .rules import (
    R_REACTIVATE_WAIT,
    R_TIMER_EXPIRED,
    AirconMode,
    CachedState,
    Comfort,
    HomeInput,
    HomeOutput,
    RuleParameters,
    adjust,
    apply_adjustment,
    cooling_blocked_reason,
    current_state,
)
from .shade_controller import ShadeController
from .shade_rules import ShadePhase

_HOME_RECORD_FIELDS = (
    "generation",
    "grid_usage",
    "temperature",
    "temperature_available",
    "humidity",
    "humidity_available",
    "have_solar",
    "auto",
    "aircon_mode",
    "battery_discharge",
    "battery_charging",
    "battery_soc",
    "prioritise_battery",
    "someone_home",
    "solar_forecast_recovery",
    "grid_available",
)
_SESSION_RECORD_FIELDS = (
    "tolerated",
    "reactivate_at",
    "solar_run_eligible",
    "solar_lost_at",
    "solar_recovered_at",
    "manual_seen_home",
    "pending_action",
    "pending_at",
    "pending_reason",
)
_BOOL_CONTROLS = (
    ("cooling_enabled", "cooling_enabled", True),
    ("dry_mode_enabled", c.CONF_DRY_MODE_ENABLED, True),
    ("only_cool_when_home", c.CONF_ONLY_COOL_WHEN_HOME, False),
    ("prioritise_battery", c.CONF_PRIORITISE_BATTERY, False),
    ("stop_at_comfort_temperature", c.CONF_STOP_AT_COMFORT_TEMPERATURE, True),
    ("automatic_sun_shading", c.CONF_SHADE_ENABLED, False),
)
_DT_STATE_FIELDS = (
    ("_aircon_run_started_at", "aircon_run_started_at"),
    ("_aircon_timer_finishes_at", "aircon_timer_finishes_at"),
    ("_completed_at", "completed_at"),
)
_CLEAR_ISSUES = (c.ISSUE_RUNTIME, c.ISSUE_ENTITY_MISSING, c.ISSUE_INVALID_UNIT, c.ISSUE_ENTITY_UNAVAILABLE)
_INACTIVE_STATES = (AirconMode.OFF, STATE_UNKNOWN, STATE_UNAVAILABLE)
_UNAVAILABLE = {STATE_UNKNOWN, STATE_UNAVAILABLE}
_CLIMATE_WRITE_EXPECT_SECONDS = 15.0


def _parse_dt(value: object) -> datetime | None:
    return dt_util.parse_datetime(str(value)) if value else None


@dataclass
class CoordinatorData:
    mode: HomeOutput = HomeOutput.OFF
    aircon_mode: AirconMode = AirconMode.UNKNOWN
    adjustment: HomeOutput = HomeOutput.NO_CHANGE
    decision: str = ""
    overview_reason: str = ""
    comfort: Comfort | None = None
    next_action: HomeOutput | None = None
    next_action_at: datetime | None = None
    next_action_reason: str | None = None
    solar_available: bool = False
    auto_mode: bool = False
    timer_finishes_at: datetime | None = None
    last_changed: str | None = None
    shade_phase: ShadePhase = ShadePhase.DISABLED
    shade_decision: str = "Automatic shading disabled"


class HomeRulesCoordinator(DataUpdateCoordinator[CoordinatorData]):
    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        self.hass, self.config_entry = hass, config_entry
        self._lock, self._session = asyncio.Lock(), CachedState()
        self.control_mode, self.power_policy = c.ControlMode.MONITOR, c.PowerPolicy.SOLAR_ONLY
        self.cooling_enabled = self.dry_mode_enabled = self.stop_at_comfort_temperature = True
        self.only_cool_when_home = self.prioritise_battery = self.automatic_sun_shading = False
        self._confirmed_home = False
        self._battery_full_date: str | None = None
        self._inputs = HomeInputReader(self)
        self._notifications = NotificationController(self)
        self._shade = ShadeController(self)
        self._parameters: dict[str, float] = {}
        self._auto_mode = self._initialized = self._first_refresh_done = False
        self._recent: deque[dict[str, Any]] = deque(maxlen=c.MAX_RECENT_EVALUATIONS)
        self._last_changed: str | None = None
        self._last_record: dict[str, Any] = {}
        self._fallback_inputs: dict[str, str] = {}
        self._aircon_timer_finishes_at: datetime | None = None
        self._timed_run: HomeOutput | None = None
        self._aircon_run_started_at: datetime | None = None
        self._observed_aircon_running = False
        self._stop_intent: dict[str, Any] | None = None
        self._completed_at: datetime | None = None
        self._completed_run_id: str | None = None
        self._completion_stop_reason = "Turned off manually"
        self._manual_comfort_armed = self._manual_comfort_reached = False
        self._automatic_setpoint: float | None = None
        self._adjusted_setpoint: float | None = None
        self._observed_setpoint: float | None = None
        self._own_contexts: deque[str] = deque(maxlen=20)
        self._expected_climate: tuple[str | None, float | None, float] | None = None
        self._active_issues: dict[str, dict[str, str]] = {}
        self._unsubs: list[CALLBACK_TYPE] = []
        self._tracked_unsubs: dict[str, CALLBACK_TYPE] = {}
        self._fired_deadlines: dict[str, datetime] = {}
        self._quiescing = False
        self._store = Store[dict[str, Any]](hass, c.STORAGE_VERSION, f"{c.DOMAIN}_{config_entry.entry_id}")
        interval = timedelta(seconds=int(config_entry.options.get(c.CONF_EVAL_INTERVAL, c.DEFAULT_EVAL_INTERVAL)))
        super().__init__(hass, c.LOGGER, name=f"{c.DOMAIN} ({config_entry.entry_id})", update_interval=interval, always_update=True, config_entry=config_entry)
        self.data = CoordinatorData()

    def get_parameter(self, key: str, default: float) -> float:
        return float(self._parameters.get(key, self.config_entry.options.get(key, default)))

    @property
    def last_evaluation(self) -> dict[str, Any]:
        return deepcopy(self._last_record)

    @property
    def recent_evaluations(self) -> list[dict[str, Any]]:
        return deepcopy(list(self._recent))

    @property
    def occupancy_entity_id(self) -> str:
        return str(self.config_entry.options.get(c.CONF_OCCUPANCY_ENTITY_ID, c.HOME_ZONE_ENTITY_ID)).strip() or c.HOME_ZONE_ENTITY_ID

    @property
    def completion_deadline(self) -> datetime | None:
        return None if self._completed_at is None else self._completed_at + timedelta(minutes=c.TIMER_COMPLETION_MINUTES)

    @property
    def parameters(self) -> RuleParameters:
        g, o = self.get_parameter, self.config_entry.options
        return RuleParameters(
            g(c.CONF_GENERATION_COOL_THRESHOLD, c.DEFAULT_GENERATION_COOL_THRESHOLD),
            g(c.CONF_GENERATION_DRY_THRESHOLD, c.DEFAULT_GENERATION_DRY_THRESHOLD),
            g(c.CONF_TEMPERATURE_THRESHOLD, c.DEFAULT_TEMPERATURE_THRESHOLD),
            c.DRY_MODE_HUMIDITY_CUTOFF,
            self.dry_mode_enabled,
            int(o.get(c.CONF_GRID_USAGE_DELAY, c.DEFAULT_GRID_USAGE_DELAY)),
            max(c.DEFAULT_REACTIVATE_DELAY_MINUTES, float(o.get(c.CONF_REACTIVATE_DELAY_MINUTES, c.DEFAULT_REACTIVATE_DELAY_MINUTES))),
            g(c.CONF_TEMPERATURE_COOL, c.DEFAULT_TEMPERATURE_COOL),
            self.stop_at_comfort_temperature,
            solar_run_on_minutes=float(o.get(c.CONF_SOLAR_RUN_ON_MINUTES, c.DEFAULT_SOLAR_RUN_ON_MINUTES)),
            evaluation_interval=float(o.get(c.CONF_EVAL_INTERVAL, c.DEFAULT_EVAL_INTERVAL)),
        )

    def _spawn_task(self, coro: Coroutine[Any, Any, None], name: str) -> None:
        if self._quiescing:
            coro.close()
            return
        self.config_entry.async_create_task(self.hass, coro, name)

    def schedule_utc_callback(self, key: str, deadline: datetime, action: Callable[[], Coroutine[Any, Any, None]]) -> None:
        self.cancel_utc_callback(key)
        if self._quiescing:
            return

        @callback
        def run(_now: datetime) -> None:
            self._tracked_unsubs.pop(key, None)
            if not self._quiescing:
                self._spawn_task(action(), f"home_rules {key}")

        self._tracked_unsubs[key] = async_track_point_in_utc_time(self.hass, run, deadline)

    def cancel_utc_callback(self, key: str) -> None:
        if unsub := self._tracked_unsubs.pop(key, None):
            unsub()

    @callback
    def _track_confirmed(self, key: str, entity_id: str, minutes: float, predicate: Callable[[State | None], bool], on_confirmed: Callable[[], None]) -> None:
        self.cancel_utc_callback(key)
        if self._quiescing:
            return

        @callback
        def fired() -> None:
            self._tracked_unsubs.pop(key, None)
            if not self._quiescing and predicate(self.hass.states.get(entity_id)):
                on_confirmed()

        self._tracked_unsubs[key] = async_track_same_state(self.hass, timedelta(minutes=minutes), fired, lambda _eid, _old, cur: predicate(cur), entity_id)

    def _climate_state(self) -> State | None:
        return self.hass.states.get(self._inputs.entity_id(c.CONF_CLIMATE_ENTITY_ID))

    def is_someone_home(self) -> bool:
        return self._inputs.read_occupancy(self.occupancy_entity_id)[0] is True

    @property
    def confirmed_home(self) -> bool:
        return self._confirmed_home

    def _is_own_context(self, context_id: str | None) -> bool:
        return bool(context_id and context_id in self._own_contexts)

    def _matches_expected_climate(self, old: State | None, new: State) -> bool:
        if self._expected_climate is None or new.context.user_id is not None:
            return False
        exp_mode, exp_temp, expires_at = self._expected_climate
        if dt_util.utcnow().timestamp() > expires_at:
            self._expected_climate = None
            return False
        if old is not None and old.state != new.state:
            if exp_mode is not None and new.state == exp_mode:
                self._expected_climate = (None, exp_temp, expires_at) if exp_temp is not None else None
                return True
            return False
        if exp_temp is not None and self._valid_setpoint(new.attributes.get("temperature")) == exp_temp:
            self._expected_climate = (exp_mode, None, expires_at) if exp_mode is not None else None
            return True
        return False

    @staticmethod
    def aircon_run_id(started_at: datetime) -> str:
        return f"aircon:{int(started_at.timestamp())}"

    @staticmethod
    def _valid_setpoint(value: object) -> float | None:
        return float(value) if isinstance(value, (int, float)) and isfinite(value) else None

    async def async_set_parameter(self, key: str, value: float) -> None:
        if key in (c.CONF_TEMPERATURE_THRESHOLD, c.CONF_TEMPERATURE_COOL):
            if not isfinite(value) or not c.MIN_TEMPERATURE <= value <= c.MAX_TEMPERATURE:
                raise ServiceValidationError(translation_domain=c.DOMAIN, translation_key="invalid_temperature_range")
            params = self.parameters
            if key == c.CONF_TEMPERATURE_THRESHOLD and value < params.temperature_cool:
                self._parameters[c.CONF_TEMPERATURE_COOL] = value
            elif key == c.CONF_TEMPERATURE_COOL and value > params.temperature_threshold:
                self._parameters[c.CONF_TEMPERATURE_THRESHOLD] = value
        self._parameters[key] = value
        self._schedule_save()
        self.async_update_listeners()
        if key in (c.CONF_TEMPERATURE_THRESHOLD, c.CONF_TEMPERATURE_COOL) and self._initialized and self._shade.temperature_target is not c.ShadeTemperatureTarget.NONE:
            await self.async_run_shade_evaluation("parameter")

    async def async_set_mode(self, mode: c.ControlMode) -> None:
        if self._timed_run is not None and mode is not c.ControlMode.AUTOMATIC:
            async with self._lock:
                if self._timed_run is not None:
                    if self._observed_aircon_running:
                        raise ServiceValidationError(translation_domain=c.DOMAIN, translation_key="timed_run_active")
                    self._clear_aircon_timer()
                    self._session.clear_pending_action()
                    self._sync_deadlines()
                self.control_mode = mode
                await self._save_state()
            await self.async_run_evaluation("control_mode")
            return
        self.control_mode = mode
        self._schedule_save()

    async def async_set_power_policy(self, policy: c.PowerPolicy) -> None:
        self.power_policy = policy
        self._session.tolerated = 0
        self._schedule_save()

    def _battery_priority_pending(self) -> bool:
        return self.prioritise_battery and self._battery_full_date != dt_util.now().date().isoformat()

    def _note_battery_soc(self, soc: float | None) -> bool:
        if not self.prioritise_battery or soc is None or soc != 100:
            return False
        today = dt_util.now().date().isoformat()
        if self._battery_full_date == today:
            return False
        self._battery_full_date = today
        self._schedule_save()
        return True

    async def async_set_control(self, key: str, value: bool) -> None:
        setattr(self, key, value)
        if key == c.CONF_PRIORITISE_BATTERY:
            self._battery_full_date = None
        self._schedule_save()
        if key == c.CONF_SHADE_ENABLED:
            await self.async_run_shade_evaluation("switch")
        elif key == c.CONF_PRIORITISE_BATTERY and self._initialized:
            await self._run_scheduled_evaluation("switch")

    async def _async_setup(self) -> None:
        self.config_entry.async_on_unload(self._unsubscribe)
        stored = await self._store.async_load() or {}
        controls, session = stored.get("controls", {}), stored.get("session", {})
        with suppress(ValueError):
            self.control_mode = c.ControlMode(controls.get("mode", c.ControlMode.MONITOR))
        with suppress(ValueError):
            self.power_policy = c.PowerPolicy(controls.get(c.CONF_POWER_POLICY, c.PowerPolicy.SOLAR_ONLY))
        for attr, key, default in _BOOL_CONTROLS:
            setattr(self, attr, bool(controls.get(key, default)))
        self._shade.restore(stored.get("shade", {}))
        pending_action = last_output = None
        with suppress(TypeError, ValueError):
            pending_action = HomeOutput(session["pending_action"]) if session.get("pending_action") else None
        with suppress(TypeError, ValueError):
            last_output = HomeOutput(session["last"]) if session.get("last") else None
        self._session = CachedState(
            reactivate_at=float(session.get("reactivate_at", 0)),
            tolerated=int(session.get("tolerated", 0)),
            last=last_output,
            failed_to_change=int(session.get("failed_to_change", 0)),
            solar_run_eligible=bool(session.get("solar_run_eligible", False)),
            solar_lost_at=session.get("solar_lost_at"),
            solar_recovered_at=session.get("solar_recovered_at"),
            manual_seen_home=bool(session.get("manual_seen_home", False)),
            pending_action=pending_action,
            pending_at=float(session.get("pending_at", 0)),
            pending_reason=session.get("pending_reason"),
        )
        for attr, key in _DT_STATE_FIELDS:
            setattr(self, attr, _parse_dt(stored.get(key)))
        if self._aircon_timer_finishes_at is not None and (timed_run := stored.get("timed_run")) in (HomeOutput.TIMER, HomeOutput.OVERRIDE):
            self._timed_run = HomeOutput(str(timed_run))
        self._auto_mode, self._last_changed = bool(stored.get("auto_mode", False)), stored.get("last_changed")
        raw_full_date = stored.get("battery_full_date")
        self._battery_full_date = raw_full_date if isinstance(raw_full_date, str) and raw_full_date else None
        self._recent = deque(stored.get("recent_evaluations", []), maxlen=c.MAX_RECENT_EVALUATIONS)
        self._observed_aircon_running = bool(stored.get("observed_aircon_running", self._aircon_run_started_at is not None))
        self._stop_intent = dict(stored["stop_intent"]) if isinstance(stored.get("stop_intent"), dict) else None
        self._completed_run_id = stored.get("completed_run_id")
        self._completion_stop_reason = str(stored.get("completion_stop_reason", "Turned off manually"))
        self._manual_comfort_armed = bool(stored.get("manual_comfort_armed", False))
        self._manual_comfort_reached = bool(stored.get("manual_comfort_reached", False))
        self._notifications.restore(stored)
        self._automatic_setpoint = self._valid_setpoint(stored.get("automatic_setpoint"))
        self._adjusted_setpoint = self._valid_setpoint(stored.get("adjusted_setpoint"))
        self._parameters = {}
        for k, v in stored.get("parameters", {}).items():
            if k in c.PERSISTED_PARAMETER_KEYS:
                with suppress(TypeError, ValueError):
                    self._parameters[str(k)] = float(v)
        raw_confirmed = stored.get("confirmed_home")
        self._confirmed_home = self.is_someone_home() and (raw_confirmed is not False)

    def async_subscribe(self) -> None:
        if self._unsubs:
            return
        self._unsubs = [
            async_track_state_change_event(self.hass, [self._inputs.entity_id(c.CONF_CLIMATE_ENTITY_ID)], self._async_handle_climate_change),
            async_track_state_change_event(self.hass, [self._inputs.entity_id(c.CONF_GENERATION_ENTITY_ID)], self._async_handle_generation_change),
            async_track_state_change_event(self.hass, [self.occupancy_entity_id], self._async_handle_occupancy_change),
        ]
        if soc_eid := self._inputs.optional_entity_id(c.CONF_BATTERY_SOC_ENTITY_ID):
            self._unsubs.append(async_track_state_change_event(self.hass, [soc_eid], self._async_handle_battery_soc_change))
        if not self._confirmed_home and self.is_someone_home():
            occ_eid = self.occupancy_entity_id
            self._track_confirmed(
                "occupancy-confirm",
                occ_eid,
                c.DEFAULT_OCCUPANCY_CONFIRMATION_MINUTES,
                partial(self._entity_has_occupancy, occ_eid, True),
                self._confirm_arrival,
            )
        self._shade.subscribe()
        self._sync_deadlines()

    async def async_quiesce_and_flush(self) -> None:
        self._quiescing = True
        self._unsubscribe()
        await super().async_shutdown()
        async with self._lock:
            self._unsubscribe()
            if self.hass.is_stopping:
                self._store.async_delay_save(self._build_stored_state, 0)
            else:
                await self._save_state()

    def _unsubscribe(self) -> None:
        for unsub in (*self._unsubs, *self._tracked_unsubs.values()):
            unsub()
        self._unsubs.clear()
        self._tracked_unsubs.clear()
        self._shade.unsubscribe()

    def _reset_target_tracking(self) -> None:
        self._automatic_setpoint = self._adjusted_setpoint = self._observed_setpoint = None

    def _matching_stop_intent(self, run_id: str | None, at_ts: float) -> dict[str, Any] | None:
        intent = self._stop_intent
        return intent if isinstance(intent, dict) and float(intent.get("expires_at", 0)) > at_ts and intent.get("run_id") == run_id else None

    def _record_observed_start(self, started_at: datetime) -> None:
        if self._observed_aircon_running and self._aircon_run_started_at is not None:
            return
        self._observed_aircon_running, self._aircon_run_started_at = True, started_at
        self._stop_intent = self._completed_at = self._completed_run_id = None
        self._manual_comfort_armed = self._manual_comfort_reached = False

    def _record_observed_stop(self, stopped_at: datetime) -> None:
        if not self._observed_aircon_running:
            return
        run_id = self.aircon_run_id(self._aircon_run_started_at) if self._aircon_run_started_at is not None else None
        intent = self._matching_stop_intent(run_id, stopped_at.timestamp())
        if run_id is not None:
            self._completed_at, self._completed_run_id = stopped_at, run_id
            self._completion_stop_reason = str(intent["reason"]) if intent is not None else "Turned off manually"
        self._observed_aircon_running = self._manual_comfort_armed = self._manual_comfort_reached = False
        self._aircon_run_started_at = self._stop_intent = None

    def _reconcile_observed_aircon(self, home: HomeInput) -> None:
        if home.aircon_mode is AirconMode.UNKNOWN:
            return
        now_dt = dt_util.utcnow()
        if home.aircon_mode is not AirconMode.OFF:
            if self._stop_intent is not None and float(self._stop_intent.get("expires_at", 0)) <= now_dt.timestamp():
                self._stop_intent = None
            if not self._observed_aircon_running:
                climate = self._climate_state()
                self._record_observed_start(self._aircon_run_started_at or (climate.last_changed if climate is not None else now_dt))
            return
        if not self._observed_aircon_running:
            return
        run_id = self.aircon_run_id(self._aircon_run_started_at) if self._aircon_run_started_at is not None else None
        if self._initialized or self._matching_stop_intent(run_id, now_dt.timestamp()) is not None:
            self._record_observed_stop(now_dt)
        else:
            self._observed_aircon_running = False
            self._aircon_run_started_at = self._stop_intent = None
        if not self._initialized:
            self._session.record_stop(now_dt.timestamp(), self.parameters.reactivate_delay)

    @callback
    def _async_handle_generation_change(self, event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        if new is None or str(new.state).lower() in _UNAVAILABLE:
            return
        with suppress(ValueError):
            self._inputs.record_generation_sample(self._inputs.normalized_power(new, "generation"), dt_util.utcnow().timestamp())

    @callback
    def _async_handle_battery_soc_change(self, event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        if not self.prioritise_battery or new is None or str(new.state).lower() in _UNAVAILABLE:
            return
        with suppress(ValueError):
            soc = self._inputs.state_to_float(new, "battery state of charge")
            if isfinite(soc) and self._note_battery_soc(soc) and self._initialized:
                self._spawn_task(self._run_scheduled_evaluation("battery_full"), "home_rules battery_full")

    @callback
    def _async_handle_climate_change(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        if new is None:
            return
        own_ctx = self._is_own_context(new.context.id)
        matched_expected = self._matches_expected_climate(old, new)
        is_own = own_ctx or matched_expected
        state_changed = old is not None and old.state != new.state
        old_inactive = old is None or old.state in _INACTIVE_STATES
        new_active = new.state not in _INACTIVE_STATES
        if state_changed and new_active:
            self._record_observed_start(new.last_changed)
            if old_inactive:
                self._session.record_start(new.last_changed.timestamp(), self.parameters.reactivate_delay)
        elif state_changed and new.state == AirconMode.OFF:
            self._record_observed_stop(new.last_changed)

        if new.state == AirconMode.OFF:
            was_running = (
                self._auto_mode
                or self._session.last in (HomeOutput.COOL, HomeOutput.DRY, HomeOutput.ON, HomeOutput.TIMER, HomeOutput.OVERRIDE)
                or (old is not None and old.state not in _INACTIVE_STATES)
            )
            self._auto_mode = False
            self._reset_target_tracking()
            if state_changed or self._timed_run is None:
                self._clear_aircon_timer()
            self._session.last = HomeOutput.OFF
            self._session.clear_solar_run()
            if was_running:
                self._session.failed_to_change = 0
                self._session.record_stop(dt_util.utcnow().timestamp(), self.parameters.reactivate_delay)
        elif state_changed and new_active and old is not None and old_inactive and self._session.last is HomeOutput.TIMER and self._timed_run is None:
            self._aircon_run_started_at = new.last_changed
            self._aircon_timer_finishes_at = new.last_changed + self._aircon_timer_duration()
            self._sync_deadlines()
            self._auto_mode = False
        elif self._auto_mode and state_changed and new_active and not is_own and old is not None and not old_inactive:
            started_at = self._aircon_run_started_at or old.last_changed
            self._aircon_run_started_at = started_at
            self._aircon_timer_finishes_at = started_at + self._aircon_timer_duration()
            self._sync_deadlines()
            self._auto_mode = False
            self._reset_target_tracking()
        elif self._auto_mode and new.state in (AirconMode.COOL, AirconMode.DRY):
            target = self._valid_setpoint(new.attributes.get("temperature"))
            if not is_own and old is not None and old.attributes.get("temperature") != target and target is not None and target != self._automatic_setpoint:
                self._adjusted_setpoint = target
            if not is_own or target == self._automatic_setpoint:
                self._observed_setpoint = target
        elif new.state in (AirconMode.AUTO, AirconMode.HEAT, AirconMode.HEAT_COOL, AirconMode.FAN_ONLY) and self._auto_mode:
            self._auto_mode = False
            self._reset_target_tracking()

        if state_changed and self._initialized and not is_own:
            self._spawn_task(self._run_scheduled_evaluation("climate"), "home_rules climate")

    @callback
    def _async_handle_occupancy_change(self, event: Event[EventStateChangedData]) -> None:
        old, new, entity_id = event.data["old_state"], event.data["new_state"], event.data["entity_id"]
        if not self._first_refresh_done:
            return
        new_occ, _ = parse_occupancy_state(entity_id, new)
        if new_occ is not True:
            was_confirmed = self._confirmed_home
            self._confirmed_home = False
            self.cancel_utc_callback("occupancy-confirm")
            if new_occ is False and any(st.kind == "warm_prompt" for st in self._notifications.live_activity_states.values()):
                self._spawn_task(self._notifications._reconcile_after_timer(), "home_rules warm prompt clear")
            old_occ = parse_occupancy_state(entity_id, old)[0] if old is not None else None
            if self._initialized and new_occ is False and (old_occ is not False or was_confirmed):
                self._track_confirmed(
                    "occupancy-confirm",
                    entity_id,
                    c.DEFAULT_OCCUPANCY_CONFIRMATION_MINUTES,
                    partial(self._entity_has_occupancy, entity_id, False),
                    lambda: self._spawn_task(self._run_scheduled_evaluation("occupancy"), "home_rules occupancy"),
                )
            return
        if not self._confirmed_home and self._initialized and "occupancy-confirm" not in self._tracked_unsubs:
            self._track_confirmed(
                "occupancy-confirm",
                entity_id,
                c.DEFAULT_OCCUPANCY_CONFIRMATION_MINUTES,
                partial(self._entity_has_occupancy, entity_id, True),
                self._confirm_arrival,
            )

    @callback
    def _confirm_arrival(self) -> None:
        self._confirmed_home = True
        self._spawn_task(self._run_occupancy_confirmed(), "home_rules occupancy")

    async def _run_occupancy_confirmed(self) -> None:
        try:
            await self.async_run_evaluation("occupancy")
        except UpdateFailed as err:
            self.async_set_update_error(err)
            await self.async_run_shade_evaluation("occupancy")

    @staticmethod
    def _entity_has_occupancy(entity_id: str, expected: bool, state: State | None) -> bool:
        return parse_occupancy_state(entity_id, state)[0] is expected

    async def _run_scheduled_evaluation(self, trigger: str) -> None:
        try:
            await self.async_run_evaluation(trigger)
        except UpdateFailed as err:
            self.async_set_update_error(err)

    async def async_start_timed_run(self, run: HomeOutput) -> None:
        trigger = "override_button" if run is HomeOutput.OVERRIDE else "manual_button"
        self.async_set_updated_data(await self._evaluate_with_error_handling(trigger, run))

    async def async_run_evaluation(self, trigger: str = "manual") -> None:
        self.async_set_updated_data(await self._evaluate_with_error_handling(trigger))

    async def async_run_shade_evaluation(self, trigger: str) -> None:
        async with self._lock:
            if self._quiescing:
                return
            result = await self._shade.evaluate(trigger)
            # Update listeners directly so daytime sun/cover events do not reset the aircon poll timer.
            self.data = replace(self.data, shade_phase=result.phase, shade_decision=result.reason)
            self.async_update_listeners()
            try:
                home, timer = self._inputs.build()
                home = replace(home, generation=self._inputs.smoothed_generation(home.generation, home.now))
            except ConfigEntryNotReady, HomeAssistantError, ValueError:
                climate = self._climate_state()
                mode = AirconMode.OFF if climate is not None and str(climate.state).lower().strip() == AirconMode.OFF else AirconMode.UNKNOWN
                home = HomeInput(mode, False, 0.0, 0.0, False, None, None, False, False, False, False, temperature_available=False, humidity_available=False)
                timer = None
            await self._notifications.sync_live_activity(home, timer)
            self._schedule_save()

    def _sync_deadlines(self) -> None:
        now = dt_util.utcnow()
        pending_dt = dt_util.utc_from_timestamp(self._session.pending_at) if self._session.pending_action is not None and self._session.pending_at > 0 else None
        for key, deadline, trigger in (("pending-action", pending_dt, "pending_action"), ("aircon-timer", self._aircon_timer_finishes_at, "timer_expiry")):
            if deadline is None:
                self._fired_deadlines.pop(key, None)
                self.cancel_utc_callback(key)
            elif deadline > now or self._fired_deadlines.get(key) != deadline:
                self.schedule_utc_callback(key, max(now, deadline), partial(self._fire_deadline, key, deadline, trigger))

    async def _fire_deadline(self, key: str, deadline: datetime, trigger: str) -> None:
        self._fired_deadlines[key] = deadline
        await self._run_scheduled_evaluation(trigger)

    async def _async_update_data(self) -> CoordinatorData:
        return await self._evaluate_with_error_handling("poll")

    async def _evaluate_with_error_handling(self, trigger: str, request: HomeOutput | None = None) -> CoordinatorData:
        try:
            return await self._evaluate(trigger, request)
        except ServiceValidationError:
            raise
        except ConfigEntryNotReady as err:
            raise UpdateFailed(str(err)) from err
        except _InputIssueError as err:
            raise UpdateFailed(translation_domain=c.DOMAIN, translation_key="update_failed", translation_placeholders={"error": str(err)}) from err
        except Exception as err:
            self._create_issue(c.ISSUE_RUNTIME, {"error": str(err)})
            raise UpdateFailed(translation_domain=c.DOMAIN, translation_key="update_failed", translation_placeholders={"error": str(err)}) from err

    async def _evaluate(self, trigger: str, request: HomeOutput | None = None) -> CoordinatorData:
        async with self._lock:
            if self._quiescing:
                return self.data
            if request is not None and self.control_mode is not c.ControlMode.AUTOMATIC:
                raise ServiceValidationError(translation_domain=c.DOMAIN, translation_key="timed_run_requires_automatic")
            now_dt = dt_util.utcnow()
            now = now_dt.isoformat()
            self._fallback_inputs = {}
            home = self._read_evaluation_inputs(now_dt)
            params = self.parameters
            smoothed_gen = self._inputs.smoothed_generation(home.generation, home.now)
            if not self._initialized and self._observed_aircon_running and home.aircon_mode is AirconMode.OFF:
                self._clear_aircon_timer()
                home = replace(home, timer=False, timer_expired=False, timed_run=None)
            self._reconcile_observed_aircon(home)
            if request is not None and self._timed_run is not request and self._timed_run is not HomeOutput.OVERRIDE:
                home = await self._begin_timed_run(request, home, now_dt)
            if (
                not self._initialized
                and not home.auto
                and home.aircon_mode not in (AirconMode.OFF, AirconMode.UNKNOWN)
                and self._aircon_timer_finishes_at is None
                and self._session.last is not HomeOutput.TIMER
            ):
                self._ensure_aircon_timer()
                home = replace(home, timer=False, timer_expired=self._active_aircon_timer() is None)
            recovery_check_at = self._session.solar_lost_at + max(1, params.grid_usage_delay) * params.evaluation_interval if self._session.solar_lost_at is not None else None
            if (
                home.auto
                and home.aircon_mode in (AirconMode.COOL, AirconMode.DRY)
                and home.allow_paid_power
                and self._session.solar_run_eligible
                and recovery_check_at is not None
                and home.now >= recovery_check_at
                and (not home.have_solar or home.grid_usage > 0 or home.battery_discharge > 0)
            ):
                home = replace(home, solar_forecast_recovery=await self._inputs.solar_forecast_recovery(params, home.aircon_mode))
            if trigger != "poll":
                home = replace(home, count_power_tolerance=False)
            if home.aircon_mode is AirconMode.OFF and self._timed_run is None:
                self._clear_aircon_timer()
                home = replace(home, timer=False, timer_expired=False)

            current = current_state(home)
            decision_home = replace(home, generation=smoothed_gen)
            if not self._initialized:
                self._initialized = True
                self._sync_on_startup(current, home)
            elif self._session.last is None:
                self._session.last = current

            previous_reactivate_at = self._session.reactivate_at
            is_monitor = self.control_mode is c.ControlMode.MONITOR
            monitor_stop = is_monitor and decision_home.aircon_mode is not AirconMode.OFF
            if monitor_stop:
                self._session.reactivate_at = 0
            adjustment, reason = adjust(params, decision_home, self._session)
            target_temperature = self._adjusted_setpoint if home.auto and self._adjusted_setpoint is not None else params.temperature_cool
            if monitor_stop:
                self._session.reactivate_at = previous_reactivate_at
            if adjustment is HomeOutput.OFF and home.aircon_mode is AirconMode.OFF and self._timed_run is not None:
                self._clear_aircon_timer()
                await self._save_state()
                adjustment = HomeOutput.NO_CHANGE
            if reason == R_TIMER_EXPIRED and adjustment is not HomeOutput.NO_CHANGE and self._aircon_timer_finishes_at is None:
                self._aircon_timer_finishes_at = now_dt

            previous = self._session.last
            applied = apply_adjustment(self._session, current, adjustment)
            if is_monitor:
                self._session.failed_to_change, applied = 0, True
            if not applied:
                raise HomeAssistantError("failed to apply adjustment")

            target_reactivate_at, next_last = self._session.reactivate_at, self._session.last
            if adjustment is HomeOutput.OFF and home.aircon_mode is not AirconMode.OFF and self.control_mode is c.ControlMode.AUTOMATIC:
                intent = {
                    "reason": reason,
                    "run_id": self.aircon_run_id(self._aircon_run_started_at) if self._aircon_run_started_at else None,
                    "expires_at": dt_util.utcnow().timestamp() + 120,
                }
                self._stop_intent = intent
                # Never persist a stop cooldown or OFF session before climate.turn_off is observed.
                self._session.last, self._session.reactivate_at = previous, previous_reactivate_at
                await self._save_state()
                if self.control_mode is not c.ControlMode.AUTOMATIC or self._stop_intent is not intent or not self._observed_aircon_running:
                    if self._stop_intent is intent:
                        self._stop_intent = None
                        await self._save_state()
                    adjustment = HomeOutput.NO_CHANGE
                else:
                    self._session.last = next_last
            try:
                await self._execute_adjustment(adjustment, target_temperature)
            except Exception:
                self._expected_climate = None
                self._session.last, self._session.failed_to_change = previous, 0
                if adjustment is HomeOutput.OFF:
                    self._stop_intent, self._session.reactivate_at = None, previous_reactivate_at
                await self._save_state()
                raise

            climate_state = self._climate_state()
            if adjustment is HomeOutput.OFF:
                self._session.reactivate_at = (
                    max(self._session.reactivate_at, target_reactivate_at) if climate_state is None or climate_state.state == AirconMode.OFF else previous_reactivate_at
                )
                if climate_state is not None and climate_state.state == AirconMode.OFF:
                    self._clear_aircon_timer()
            if (
                adjustment is HomeOutput.NO_CHANGE
                and (home.auto or home.timed_run is HomeOutput.OVERRIDE)
                and home.enabled
                and home.temperature_available
                and home.aircon_mode in (AirconMode.COOL, AirconMode.DRY)
                and self.control_mode is c.ControlMode.AUTOMATIC
                and climate_state is not None
                and climate_state.attributes.get("temperature") is not None
                and climate_state.attributes["temperature"] != target_temperature
            ):
                await self._set_climate_target(target_temperature)

            shade_result = await self._shade.evaluate(trigger)
            timer = self._active_aircon_timer() if adjustment is not HomeOutput.OFF else None
            if previous is not None and previous != self._session.last and adjustment is not HomeOutput.RESET and (self._first_refresh_done or adjustment is not HomeOutput.TIMER):
                self._last_changed = now

            activity_home = replace(home, generation=smoothed_gen)
            if (state := self._climate_state()) is not None:
                with suppress(ValueError):
                    activity_home = replace(activity_home, aircon_mode=AirconMode(str(state.state).lower().strip()))
            self._reconcile_observed_aircon(activity_home)
            if activity_home.aircon_mode is AirconMode.OFF:
                timer = None
            activity_home = replace(activity_home, timed_run=self._timed_run)
            self._update_manual_comfort(activity_home, timer)
            await self._notifications.sync_live_activity(activity_home, timer)

            mode = (self._timed_run or HomeOutput.TIMER) if timer is not None and home.enabled else self._session.last or current
            overview_reason = reason
            if self._timed_run is None and (reason == R_REACTIVATE_WAIT or (adjustment is HomeOutput.OFF and home.aircon_mode is not AirconMode.OFF)):
                observed = replace(decision_home, aircon_mode=activity_home.aircon_mode)
                overview_reason = cooling_blocked_reason(params, observed) or reason
            record = (
                {
                    "time": now,
                    "trigger": trigger,
                    "current": current.value,
                    "adjustment": adjustment.value,
                    "mode": mode.value,
                    "reason": reason,
                    "dry_run": is_monitor,
                    "control_mode": self.control_mode.value,
                    "power_policy": self.power_policy.value,
                    "target_temperature": target_temperature,
                    "adjusted_setpoint": self._adjusted_setpoint,
                    "stop_at_comfort_temperature": params.stop_at_comfort_temperature,
                    "battery_full_date": self._battery_full_date,
                    "raw_generation": home.generation,
                    "smoothed_generation": round(smoothed_gen, 1),
                    "fallback_inputs": dict(self._fallback_inputs),
                    "reactivate_delay_remaining": max(0.0, self._session.reactivate_at - home.now),
                    "solar_run_on_deadline": self._session.solar_run_on_deadline(params),
                    "shade_phase": shade_result.phase.value,
                    "shade_decision": shade_result.reason,
                    "shade_manual_override": sorted(self._shade.manual_overrides) or None,
                    "shade_hold_active": self._shade.shade_hold_active(),
                    "shade_owned_closed": self._shade.owned_closed_entities,
                    "shade_restore_prompt": bool(self._shade.restore_prompt_transition),
                    "shade_restore_prompt_expires_at": self._shade.restore_prompt_expires_at or None,
                    "parameters": asdict(params),
                }
                | {k: getattr(home, k) for k in _HOME_RECORD_FIELDS}
                | {k: getattr(self._session, k) for k in _SESSION_RECORD_FIELDS}
            )
            self._last_record = record
            self._recent.appendleft(record)
            self._schedule_save()
            self._sync_deadlines()
            for issue in _CLEAR_ISSUES:
                self._clear_issue(issue, force=not self._first_refresh_done)
            self._first_refresh_done = True
            return CoordinatorData(
                mode=mode,
                aircon_mode=activity_home.aircon_mode,
                adjustment=adjustment,
                decision=f"{mode.value} - {reason}",
                overview_reason=overview_reason,
                comfort=params.indoor_comfort(home),
                next_action=self._session.pending_action,
                next_action_at=dt_util.utc_from_timestamp(self._session.pending_at) if self._session.pending_action is not None else None,
                next_action_reason=self._session.pending_reason,
                solar_available=home.have_solar,
                auto_mode=self._auto_mode,
                timer_finishes_at=timer,
                last_changed=self._last_changed,
                shade_phase=shade_result.phase,
                shade_decision=shade_result.reason,
            )

    def _read_evaluation_inputs(self, now: datetime) -> HomeInput:
        try:
            return self._inputs.build()[0]
        except ConfigEntryNotReady, HomeAssistantError, ValueError:
            deadline = self._aircon_timer_finishes_at
            climate = self._climate_state()
            if self._timed_run is None or deadline is None or deadline > now or climate is None or climate.state in _UNAVAILABLE:
                raise
            # Missing energy or indoor readings must not prevent a timed stop.
            return HomeInput(
                AirconMode(climate.state),
                False,
                0,
                0,
                False,
                None,
                None,
                False,
                False,
                True,
                self.cooling_enabled,
                temperature_available=False,
                humidity_available=False,
                now=now.timestamp(),
                timer_expired=True,
                timed_run=self._timed_run,
            )

    async def _begin_timed_run(self, run: HomeOutput, home: HomeInput, now: datetime) -> HomeInput:
        previous = self._timed_run, self._aircon_timer_finishes_at, self._auto_mode
        self._timed_run = run
        self._aircon_timer_finishes_at = now + (timedelta(seconds=c.OVERRIDE_DURATION_SECONDS) if run is HomeOutput.OVERRIDE else self._aircon_timer_duration())
        self._auto_mode = False
        try:
            await self._save_state()
        except Exception:
            if self._timed_run is run:
                self._timed_run, self._aircon_timer_finishes_at, self._auto_mode = previous
            raise
        self._sync_deadlines()
        if self._timed_run is not run:
            return self._inputs.build()[0]
        self._reset_target_tracking()
        return replace(home, auto=False, timer=True, timer_expired=False, automatic_target_temperature=None, timed_run=run)

    def _update_manual_comfort(self, home: HomeInput, timer: datetime | None) -> None:
        if timer is None or home.timed_run is HomeOutput.OVERRIDE or self.control_mode is not c.ControlMode.AUTOMATIC or not home.temperature_available or home.temperature is None:
            return
        if home.temperature > self.parameters.temperature_threshold:
            self._manual_comfort_armed = True
        elif self._manual_comfort_armed:
            self._manual_comfort_reached = True

    def _sync_on_startup(self, current: HomeOutput, home: HomeInput) -> None:
        if (
            home.aircon_mode is AirconMode.OFF
            and self._session.last in (HomeOutput.COOL, HomeOutput.DRY, HomeOutput.ON, HomeOutput.TIMER, HomeOutput.OVERRIDE)
            and self._session.reactivate_at <= home.now
        ):
            self._session.record_stop(home.now, self.parameters.reactivate_delay)
        if self._session.last is None:
            self._session.last = current
        elif self._session.last is HomeOutput.TIMER and (home.timer or home.aircon_mode is not AirconMode.OFF):
            return
        elif self._session.last != current:
            c.LOGGER.info("Startup sync: restoring from %s to live state %s", self._session.last.value, current.value)
            self._session.last = current

    async def _call_service(self, domain: str, service: str, data: dict[str, Any]) -> None:
        ctx = Context()
        self._own_contexts.append(ctx.id)
        try:
            await self.hass.services.async_call(domain, service, data, blocking=True, context=ctx)
        except ServiceValidationError as err:
            raise HomeAssistantError(f"service call failed: {err}") from err

    async def _set_climate_target(self, target_temperature: float, mode: str | None = None) -> None:
        climate = self._inputs.entity_id(c.CONF_CLIMATE_ENTITY_ID)
        self._automatic_setpoint = target_temperature
        state = self.hass.states.get(climate)
        self._observed_setpoint = self._valid_setpoint(state.attributes.get("temperature")) if state is not None else None
        self._expected_climate = (mode, target_temperature, dt_util.utcnow().timestamp() + _CLIMATE_WRITE_EXPECT_SECONDS)
        try:
            if mode is not None:
                await self._call_service("climate", "set_hvac_mode", {"entity_id": climate, "hvac_mode": mode})
            await self._call_service("climate", "set_temperature", {"entity_id": climate, "temperature": target_temperature})
        except Exception:
            self._expected_climate = None
            raise
        if (state := self.hass.states.get(climate)) is not None and self._valid_setpoint(state.attributes.get("temperature")) == target_temperature:
            self._observed_setpoint = target_temperature

    async def _execute_adjustment(self, adjustment: HomeOutput, target_temperature: float) -> None:
        if adjustment in (HomeOutput.NO_CHANGE, HomeOutput.RESET, HomeOutput.DISABLED):
            return
        if self.control_mode is c.ControlMode.MONITOR:
            c.LOGGER.info("MONITOR: would apply adjustment %s", adjustment.value)
        elif self.control_mode is c.ControlMode.AUTOMATIC:
            climate = self._inputs.entity_id(c.CONF_CLIMATE_ENTITY_ID)
            if adjustment in (HomeOutput.COOL, HomeOutput.DRY):
                await self._set_climate_target(target_temperature, adjustment.value.lower())
            elif adjustment is HomeOutput.OFF:
                self._expected_climate = (AirconMode.OFF.value, None, dt_util.utcnow().timestamp() + _CLIMATE_WRITE_EXPECT_SECONDS)
                await self._call_service("climate", "turn_off", {"entity_id": climate})
        else:
            return
        if adjustment is HomeOutput.TIMER:
            self._ensure_aircon_timer()
        elif adjustment in (HomeOutput.COOL, HomeOutput.DRY):
            if self._timed_run is None:
                self._clear_aircon_timer()
            self._remember_aircon_run_start()
            self._aircon_run_started_at = self._aircon_run_started_at or dt_util.utcnow()
            self._auto_mode = self._timed_run is None

    def _active_aircon_timer(self) -> datetime | None:
        deadline = self._aircon_timer_finishes_at
        return deadline if deadline is not None and deadline > dt_util.utcnow() else None

    def _aircon_timer_duration(self) -> timedelta:
        return timedelta(minutes=max(1, int(self.config_entry.options.get(c.CONF_AIRCON_TIMER_DURATION, c.DEFAULT_AIRCON_TIMER_DURATION))))

    def _remember_aircon_run_start(self) -> None:
        if (climate := self._climate_state()) is not None and climate.state not in _INACTIVE_STATES:
            self._aircon_run_started_at = self._aircon_run_started_at or climate.last_changed

    def _ensure_aircon_timer(self) -> None:
        self._remember_aircon_run_start()
        if self._aircon_timer_finishes_at is None and self._aircon_run_started_at is not None:
            self._aircon_timer_finishes_at = self._aircon_run_started_at + self._aircon_timer_duration()
            self._sync_deadlines()

    def _clear_aircon_timer(self) -> None:
        self._aircon_timer_finishes_at = None
        self._timed_run = None
        self._session.manual_seen_home = False
        self.cancel_utc_callback("aircon-timer")

    def _build_stored_state(self) -> dict[str, Any]:
        session = asdict(self._session)
        session["last"] = self._session.last.value if self._session.last else None
        controls = {"mode": self.control_mode.value, c.CONF_POWER_POLICY: self.power_policy.value, **{key: getattr(self, attr) for attr, key, _ in _BOOL_CONTROLS}}
        return {
            "controls": controls,
            "session": session,
            "confirmed_home": self._confirmed_home,
            "auto_mode": self._auto_mode,
            "timed_run": self._timed_run.value if self._timed_run is not None else None,
            "battery_full_date": self._battery_full_date,
            "last_changed": self._last_changed,
            "recent_evaluations": list(self._recent)[:10],
            **{key: (val := getattr(self, attr)) and val.isoformat() for attr, key in _DT_STATE_FIELDS},
            "observed_aircon_running": self._observed_aircon_running,
            "stop_intent": self._stop_intent,
            "completed_run_id": self._completed_run_id,
            "completion_stop_reason": self._completion_stop_reason,
            "manual_comfort_armed": self._manual_comfort_armed,
            "manual_comfort_reached": self._manual_comfort_reached,
            "automatic_setpoint": self._automatic_setpoint,
            "adjusted_setpoint": self._adjusted_setpoint,
            "parameters": dict(self._parameters),
            "shade": self._shade.stored_state(),
            **self._notifications.stored_state(),
        }

    def _schedule_save(self) -> None:
        self._store.async_delay_save(self._build_stored_state, c.STORAGE_SAVE_DELAY_SECONDS)

    async def _save_state(self) -> None:
        await self._store.async_save(self._build_stored_state())

    def _create_issue(self, issue: str, placeholders: dict[str, str]) -> None:
        if self._active_issues.get(issue) == placeholders:
            return
        self._active_issues[issue] = dict(placeholders)
        ir.async_create_issue(
            self.hass,
            c.DOMAIN,
            f"{self.config_entry.entry_id}_{issue}",
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=issue,
            translation_placeholders=placeholders,
        )

    def _clear_issue(self, issue: str, *, force: bool = False) -> None:
        if not force and issue not in self._active_issues:
            return
        self._active_issues.pop(issue, None)
        ir.async_delete_issue(self.hass, c.DOMAIN, f"{self.config_entry.entry_id}_{issue}")


type HomeRulesConfigEntry = ConfigEntry[HomeRulesCoordinator]
