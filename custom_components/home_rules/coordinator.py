import asyncio
from collections import deque
from collections.abc import Callable, Coroutine
from contextlib import suppress
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from math import ceil, isfinite
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_point_in_utc_time, async_track_same_state, async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import const as c
from .home_input import HomeInputReader
from .notification_controller import NotificationController
from .rules import R_TIMER_EXPIRED, AirconMode, CachedState, HomeInput, HomeOutput, RuleParameters, adjust, apply_adjustment, current_state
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
    ("stop_at_comfort_temperature", c.CONF_STOP_AT_COMFORT_TEMPERATURE, False),
    ("automatic_sun_shading", c.CONF_SHADE_ENABLED, False),
)
_CLEAR_ISSUES = (c.ISSUE_RUNTIME, c.ISSUE_ENTITY_MISSING, c.ISSUE_INVALID_UNIT, c.ISSUE_ENTITY_UNAVAILABLE)
_INACTIVE_STATES = (AirconMode.OFF, STATE_UNKNOWN, STATE_UNAVAILABLE)


def _parse_dt(value: object) -> datetime | None:
    return dt_util.parse_datetime(str(value)) if value else None


@dataclass
class CoordinatorData:
    mode: HomeOutput = HomeOutput.OFF
    adjustment: HomeOutput = HomeOutput.NO_CHANGE
    decision: str = ""
    solar_available: bool = False
    auto_mode: bool = False
    timer_finishes_at: datetime | None = None
    last_evaluated: str | None = None
    last_changed: str | None = None
    shade_phase: ShadePhase = ShadePhase.DISABLED
    shade_decision: str = "Automatic shading disabled"


class HomeRulesCoordinator(DataUpdateCoordinator[CoordinatorData]):
    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        self.hass, self.config_entry = hass, config_entry
        self._lock, self._session = asyncio.Lock(), CachedState()
        self.control_mode, self.power_policy = c.ControlMode.MONITOR, c.PowerPolicy.SOLAR_ONLY
        self.cooling_enabled, self.dry_mode_enabled = True, True
        self.only_cool_when_home = self.stop_at_comfort_temperature = self.automatic_sun_shading = False
        self._inputs = HomeInputReader(self)
        self._notifications = NotificationController(self)
        self._shade = ShadeController(self)
        self._parameters: dict[str, float] = {}
        self._auto_mode = self._initialized = self._first_refresh_done = self._climate_write_in_progress = False
        self._recent: deque[dict[str, Any]] = deque(maxlen=c.MAX_RECENT_EVALUATIONS)
        self._last_changed: str | None = None
        self._last_record: dict[str, Any] = {}
        self._fallback_inputs: dict[str, str] = {}
        self._aircon_timer_finishes_at: datetime | None = None
        self._aircon_run_started_at: datetime | None = None
        self._observed_aircon_running = False
        self._stop_intent: dict[str, Any] | None = None
        self._completed_at: datetime | None = None
        self._completed_run_id: str | None = None
        self._completion_stop_reason = "Turned off manually"
        self._manual_comfort_armed = self._manual_comfort_reached = False
        self._warm_arrival_expires_at = 0.0
        self._warm_arrival_reason: str | None = None
        self._automatic_setpoint: float | None = None
        self._adjusted_setpoint: float | None = None
        self._observed_setpoint: float | None = None
        self._climate_unsub: CALLBACK_TYPE | None = None
        self._occupancy_unsub: CALLBACK_TYPE | None = None
        self._occupancy_confirmation_unsub: CALLBACK_TYPE | None = None
        self._climate_tasks: set[asyncio.Task[Any]] = set()
        self._arrival_unsubs: dict[str, CALLBACK_TYPE] = {}
        self._scheduled_unsubs: dict[str, CALLBACK_TYPE] = {}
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
    def shade_phase(self) -> ShadePhase:
        return self._shade.phase

    @property
    def shade_overlap_minutes(self) -> float:
        return self._shade.overlap_minutes

    @property
    def completion_deadline(self) -> datetime | None:
        return None if self._completed_at is None else self._completed_at + timedelta(minutes=c.TIMER_COMPLETION_MINUTES)

    @property
    def warm_arrival_active(self) -> bool:
        return self._warm_arrival_expires_at > dt_util.utcnow().timestamp()

    @property
    def warm_arrival_deadline(self) -> datetime | None:
        return dt_util.utc_from_timestamp(self._warm_arrival_expires_at) if self.warm_arrival_active else None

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

    def _track_task(self, coro: Coroutine[Any, Any, None], name: str) -> None:
        task: asyncio.Task[None] = self.hass.async_create_task(coro, name)
        self._climate_tasks.add(task)
        task.add_done_callback(self._climate_tasks.discard)

    def schedule_utc_callback(self, key: str, deadline: datetime, action: Callable[[], Coroutine[Any, Any, None]]) -> None:
        self.cancel_utc_callback(key)

        @callback
        def run(_now: datetime) -> None:
            self._scheduled_unsubs.pop(key, None)
            self._track_task(action(), f"home_rules {key}")

        self._scheduled_unsubs[key] = async_track_point_in_utc_time(self.hass, run, deadline)

    def cancel_utc_callback(self, key: str) -> None:
        if unsub := self._scheduled_unsubs.pop(key, None):
            unsub()

    def _climate_state(self) -> State | None:
        return self.hass.states.get(self._inputs.entity_id(c.CONF_CLIMATE_ENTITY_ID))

    def _someone_home(self) -> bool:
        for entity_id in dict.fromkeys([self.occupancy_entity_id, *(s.entity_id for s in self.hass.states.async_all("person"))]):
            state = self.hass.states.get(entity_id)
            if state is None or str(state.state).lower() in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                continue
            if entity_id.startswith("zone."):
                with suppress(TypeError, ValueError):
                    if float(state.state) > 0:
                        return True
            elif str(state.state).lower() == "home":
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
        await self._save_state()
        self.async_update_listeners()

    async def async_set_mode(self, mode: c.ControlMode) -> None:
        self.control_mode = mode
        await self._save_state()

    async def async_set_power_policy(self, policy: c.PowerPolicy) -> None:
        self.power_policy = policy
        self._session.tolerated = 0
        await self._save_state()

    async def async_set_control(self, key: str, value: bool) -> None:
        setattr(self, key, value)
        await self._save_state()
        if key == c.CONF_SHADE_ENABLED:
            await self._shade.run_evaluation("switch")

    async def async_initialize(self) -> None:
        stored = await self._store.async_load() or {}
        controls, session = stored.get("controls", {}), stored.get("session", {})
        with suppress(ValueError):
            self.control_mode = c.ControlMode(controls.get("mode", c.ControlMode.MONITOR))
        with suppress(ValueError):
            self.power_policy = c.PowerPolicy(controls.get(c.CONF_POWER_POLICY, c.PowerPolicy.SOLAR_ONLY))
        for attr, key, default in _BOOL_CONTROLS:
            setattr(self, attr, bool(controls.get(key, default)))
        self._shade.restore(stored.get("shade", {}))
        pending_action: HomeOutput | None = None
        with suppress(TypeError, ValueError):
            pending_action = HomeOutput(session["pending_action"]) if session.get("pending_action") else None
        last = session.get("last")
        self._session = CachedState(
            reactivate_at=float(session.get("reactivate_at", 0)),
            tolerated=int(session.get("tolerated", 0)),
            last=HomeOutput(last) if last else None,
            failed_to_change=int(session.get("failed_to_change", 0)),
            solar_run_eligible=bool(session.get("solar_run_eligible", False)),
            solar_lost_at=session.get("solar_lost_at"),
            solar_recovered_at=session.get("solar_recovered_at"),
            manual_seen_home=bool(session.get("manual_seen_home", False)),
            pending_action=pending_action,
            pending_at=float(session.get("pending_at", 0)),
            pending_reason=session.get("pending_reason"),
        )
        self._auto_mode, self._last_changed = bool(stored.get("auto_mode", False)), stored.get("last_changed")
        self._recent = deque(stored.get("recent_evaluations", []), maxlen=c.MAX_RECENT_EVALUATIONS)
        self._aircon_timer_finishes_at = _parse_dt(stored.get("aircon_timer_finishes_at"))
        self._aircon_run_started_at = _parse_dt(stored.get("aircon_run_started_at"))
        self._observed_aircon_running = bool(stored.get("observed_aircon_running", self._aircon_run_started_at is not None))
        self._stop_intent = dict(stored["stop_intent"]) if isinstance(stored.get("stop_intent"), dict) else None
        self._completed_at = _parse_dt(stored.get("completed_at"))
        self._completed_run_id = stored.get("completed_run_id")
        self._completion_stop_reason = str(stored.get("completion_stop_reason", "Turned off manually"))
        self._manual_comfort_armed = bool(stored.get("manual_comfort_armed", False))
        self._manual_comfort_reached = bool(stored.get("manual_comfort_reached", False))
        with suppress(TypeError, ValueError):
            self._warm_arrival_expires_at = float(stored.get("warm_arrival_expires_at", 0))
        self._warm_arrival_reason = stored.get("warm_arrival_reason")
        self._notifications.restore(stored)
        self._automatic_setpoint = self._valid_setpoint(stored.get("automatic_setpoint"))
        self._adjusted_setpoint = self._valid_setpoint(stored.get("adjusted_setpoint"))
        self._parameters = {}
        for k, v in stored.get("parameters", {}).items():
            if k in c.PERSISTED_PARAMETER_KEYS:
                with suppress(TypeError, ValueError):
                    self._parameters[str(k)] = float(v)
        if self._climate_unsub is None:
            self._climate_unsub = async_track_state_change_event(self.hass, [self._inputs.entity_id(c.CONF_CLIMATE_ENTITY_ID)], self._async_handle_climate_change)
            occupancy_entities = list(dict.fromkeys([self.occupancy_entity_id, *(s.entity_id for s in self.hass.states.async_all("person"))]))
            self._occupancy_unsub = async_track_state_change_event(self.hass, occupancy_entities, self._async_handle_occupancy_change)
            self._shade.subscribe()
            self.config_entry.async_on_unload(self._unsubscribe_climate)

    async def async_shutdown(self) -> None:
        self._unsubscribe_climate()
        if tasks := tuple(self._climate_tasks):
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._climate_tasks.clear()

    def _unsubscribe_climate(self) -> None:
        for attr in ("_climate_unsub", "_occupancy_unsub", "_occupancy_confirmation_unsub"):
            if unsub := getattr(self, attr):
                unsub()
                setattr(self, attr, None)
        for unsubs in (self._arrival_unsubs, self._scheduled_unsubs):
            for unsub in unsubs.values():
                unsub()
            unsubs.clear()
        self._shade.unsubscribe()

    def _reset_target_tracking(self) -> None:
        self._automatic_setpoint = self._adjusted_setpoint = self._observed_setpoint = None

    def _matching_stop_intent(self, run_id: str | None, at_ts: float) -> dict[str, Any] | None:
        intent = self._stop_intent
        if isinstance(intent, dict) and float(intent.get("expires_at", 0)) > at_ts and intent.get("run_id") == run_id:
            return intent
        return None

    def _record_observed_start(self, started_at: datetime) -> None:
        if self._observed_aircon_running and self._aircon_run_started_at is not None:
            return
        self._observed_aircon_running = True
        self._aircon_run_started_at = started_at
        self._stop_intent = self._completed_at = self._completed_run_id = self._warm_arrival_reason = None
        self._manual_comfort_armed = self._manual_comfort_reached = False
        self._warm_arrival_expires_at = 0.0

    def _record_observed_stop(self, stopped_at: datetime) -> None:
        if not self._observed_aircon_running:
            return
        run_id = self.aircon_run_id(self._aircon_run_started_at) if self._aircon_run_started_at is not None else None
        intent = self._matching_stop_intent(run_id, stopped_at.timestamp())
        if run_id is not None:
            self._completed_at = stopped_at
            self._completed_run_id = run_id
            self._completion_stop_reason = str(intent["reason"]) if intent is not None else "Turned off manually"
        self._observed_aircon_running = False
        self._aircon_run_started_at = self._stop_intent = None
        self._manual_comfort_armed = self._manual_comfort_reached = False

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
    def _async_handle_climate_change(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        if new is None:
            return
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
                or self._session.last in (HomeOutput.COOL, HomeOutput.DRY, HomeOutput.ON, HomeOutput.TIMER)
                or (old is not None and old.state not in _INACTIVE_STATES)
            )
            self._auto_mode = False
            self._reset_target_tracking()
            self._clear_aircon_timer()
            self._session.last = HomeOutput.OFF
            self._session.clear_solar_run()
            if was_running:
                self._session.failed_to_change = 0
                self._session.record_stop(dt_util.utcnow().timestamp(), self.parameters.reactivate_delay)
        elif state_changed and new_active and old is not None and old_inactive and self._session.last is HomeOutput.TIMER:
            self._aircon_run_started_at = new.last_changed
            self._aircon_timer_finishes_at = self._evaluation_aligned_deadline(new.last_changed + self._aircon_timer_duration())
            self._auto_mode = False
        elif self._auto_mode and state_changed and new_active and not self._climate_write_in_progress and old is not None and not old_inactive:
            started_at = self._aircon_run_started_at or old.last_changed
            self._aircon_run_started_at = started_at
            self._aircon_timer_finishes_at = self._evaluation_aligned_deadline(started_at + self._aircon_timer_duration())
            self._auto_mode = False
            self._reset_target_tracking()
        elif self._auto_mode and new.state in (AirconMode.COOL, AirconMode.DRY):
            target = self._valid_setpoint(new.attributes.get("temperature"))
            if (
                not self._climate_write_in_progress
                and old is not None
                and old.attributes.get("temperature") != target
                and target is not None
                and target != self._automatic_setpoint
            ):
                self._adjusted_setpoint = target
            if not self._climate_write_in_progress or target == self._automatic_setpoint:
                self._observed_setpoint = target
        elif new.state in (AirconMode.AUTO, AirconMode.HEAT, AirconMode.HEAT_COOL, AirconMode.FAN_ONLY) and self._auto_mode:
            self._auto_mode = False
            self._reset_target_tracking()

        if state_changed and self._initialized and not self._climate_write_in_progress:
            self._schedule_evaluation("climate")

    @callback
    def _async_handle_occupancy_change(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        entity_id = event.data["entity_id"]
        if entity_id.startswith("person.") and new is not None:
            if not self._first_refresh_done or old is None:
                return
            previous, current = str(old.state).lower(), str(new.state).lower()
            if previous != "home" and current == "home":
                if unsub := self._arrival_unsubs.pop(entity_id, None):
                    unsub()
                arrived_at = new.last_changed

                @callback
                def confirmed() -> None:
                    self._arrival_unsubs.pop(entity_id, None)
                    state = self.hass.states.get(entity_id)
                    if state is not None and str(state.state).lower() == "home" and state.last_changed == arrived_at:
                        self._schedule_evaluation("arrival")

                self._arrival_unsubs[entity_id] = async_track_same_state(
                    self.hass,
                    timedelta(minutes=1),
                    confirmed,
                    lambda _eid, _old, cur: cur is not None and str(cur.state).lower() == "home" and cur.last_changed == arrived_at,
                    entity_id,
                )
            elif previous == "home" and current != "home":
                if unsub := self._arrival_unsubs.pop(entity_id, None):
                    unsub()
                if self.warm_arrival_active and not self._someone_home():
                    self._warm_arrival_expires_at = 0.0
                    self._warm_arrival_reason = None
                    self._track_task(self._notifications._reconcile_after_timer(), "home_rules warm arrival clear")
            if self._initialized and entity_id == self.occupancy_entity_id:
                self._async_confirm_occupancy_change(new)
            return
        if self._initialized and old != new:
            self._async_confirm_occupancy_change(new)

    @callback
    def _async_confirm_occupancy_change(self, state: State | None) -> None:
        if self._occupancy_confirmation_unsub is not None:
            self._occupancy_confirmation_unsub()
        expected = state.state if state is not None else None

        @callback
        def on_confirmed() -> None:
            self._occupancy_confirmation_unsub = None
            self._schedule_evaluation("occupancy")

        self._occupancy_confirmation_unsub = async_track_same_state(
            self.hass,
            timedelta(minutes=c.DEFAULT_OCCUPANCY_CONFIRMATION_MINUTES),
            on_confirmed,
            lambda _eid, _old, new: (new.state if new is not None else None) == expected,
            self.occupancy_entity_id,
        )

    async def _run_scheduled_evaluation(self, trigger: str) -> None:
        try:
            await self.async_run_evaluation(trigger)
        except UpdateFailed as err:
            self.async_set_update_error(err)

    @callback
    def _schedule_evaluation(self, trigger: str) -> None:
        self._track_task(self._run_scheduled_evaluation(trigger), f"home_rules {trigger}")

    async def async_run_evaluation(self, trigger: str = "manual") -> None:
        self.async_set_updated_data(await self._evaluate_with_error_handling(trigger))

    def _sync_pending_action_callback(self) -> None:
        self.cancel_utc_callback("pending-action")
        if self._session.pending_action is None or self._session.pending_at <= 0:
            return
        deadline = dt_util.utc_from_timestamp(max(dt_util.utcnow().timestamp(), self._session.pending_at))
        self.schedule_utc_callback("pending-action", deadline, lambda: self._run_scheduled_evaluation("pending_action"))

    async def _async_update_data(self) -> CoordinatorData:
        return await self._evaluate_with_error_handling("poll")

    async def _evaluate_with_error_handling(self, trigger: str) -> CoordinatorData:
        try:
            return await self._evaluate(trigger)
        except ConfigEntryNotReady as err:
            raise UpdateFailed(str(err)) from err
        except Exception as err:
            self._create_issue(c.ISSUE_RUNTIME, {"error": str(err)})
            raise UpdateFailed(translation_domain=c.DOMAIN, translation_key="update_failed", translation_placeholders={"error": str(err)}) from err

    async def _evaluate(self, trigger: str) -> CoordinatorData:
        async with self._lock:
            now = dt_util.utcnow().isoformat()
            self._fallback_inputs = {}
            self._clear_issue(c.ISSUE_ENTITY_UNAVAILABLE)
            home, _ = self._inputs.build()
            params = self.parameters
            self._reconcile_observed_aircon(home)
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
            if trigger == "climate":
                home = replace(home, count_power_tolerance=False)
            if home.aircon_mode is AirconMode.OFF:
                self._clear_aircon_timer()
                home = replace(home, timer=False, timer_expired=False)

            current = current_state(home)
            smoothed_gen = self._inputs.smoothed_generation(home.generation)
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
            if reason == R_TIMER_EXPIRED and self._aircon_timer_finishes_at is None:
                self._aircon_timer_finishes_at = dt_util.utcnow()

            previous = self._session.last
            applied = apply_adjustment(self._session, current, adjustment)
            if is_monitor:
                self._session.failed_to_change, applied = 0, True
            if not applied:
                raise HomeAssistantError("failed to apply adjustment")

            target_reactivate_at = self._session.reactivate_at
            next_last = self._session.last
            stopping_auto = adjustment is HomeOutput.OFF and home.aircon_mode is not AirconMode.OFF and self.control_mode is c.ControlMode.AUTOMATIC
            if stopping_auto:
                intent = {
                    "reason": reason,
                    "run_id": self.aircon_run_id(self._aircon_run_started_at) if self._aircon_run_started_at else None,
                    "expires_at": dt_util.utcnow().timestamp() + 120,
                }
                self._stop_intent = intent
                # Never persist a stop cooldown or OFF session before climate.turn_off is observed.
                self._session.last = previous
                self._session.reactivate_at = previous_reactivate_at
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
                self._session.last = previous
                self._session.failed_to_change = 0
                if adjustment is HomeOutput.OFF:
                    self._stop_intent = None
                    self._session.reactivate_at = previous_reactivate_at
                await self._save_state()
                raise

            climate_state = self._climate_state()
            if adjustment is HomeOutput.OFF:
                self._session.reactivate_at = (
                    max(self._session.reactivate_at, target_reactivate_at) if climate_state is None or climate_state.state == AirconMode.OFF else previous_reactivate_at
                )
            if (
                adjustment is HomeOutput.NO_CHANGE
                and home.auto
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

            activity_home = home
            if (state := self._climate_state()) is not None:
                with suppress(ValueError):
                    activity_home = replace(home, aircon_mode=AirconMode(str(state.state).lower().strip()))
            self._reconcile_observed_aircon(activity_home)
            if activity_home.aircon_mode is AirconMode.OFF:
                timer = None
            self._update_manual_comfort(activity_home, timer)
            self._update_warm_arrival(activity_home, adjustment, reason, trigger)
            await self._notifications.sync_live_activity(activity_home, timer)

            mode = HomeOutput.TIMER if timer is not None and home.enabled else self._session.last or current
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
                    "raw_generation": home.generation,
                    "smoothed_generation": round(smoothed_gen, 1),
                    "fallback_inputs": dict(self._fallback_inputs),
                    "reactivate_delay_remaining": max(0.0, self._session.reactivate_at - home.now),
                    "solar_run_on_deadline": self._session.solar_run_on_deadline(params),
                    "shade_phase": shade_result.phase.value,
                    "shade_decision": shade_result.reason,
                    "shade_manual_override": self._shade.manual_override_phase,
                    "shade_room_in_use": self._shade.room_in_use(),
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
            await self._save_state()
            self.hass.bus.async_fire(c.EVENT_EVALUATION, record)
            self._sync_pending_action_callback()
            for issue in _CLEAR_ISSUES:
                self._clear_issue(issue)
            self._first_refresh_done = True
            return CoordinatorData(
                mode=mode,
                adjustment=adjustment,
                decision=f"{mode.value} - {reason}",
                solar_available=home.have_solar,
                auto_mode=self._auto_mode,
                timer_finishes_at=timer,
                last_evaluated=now,
                last_changed=self._last_changed,
                shade_phase=shade_result.phase,
                shade_decision=shade_result.reason,
            )

    def _update_manual_comfort(self, home: HomeInput, timer: datetime | None) -> None:
        if timer is None or self.control_mode is not c.ControlMode.AUTOMATIC or not home.temperature_available or home.temperature is None:
            return
        if home.temperature > self.parameters.temperature_threshold:
            self._manual_comfort_armed = True
        elif self._manual_comfort_armed:
            self._manual_comfort_reached = True

    def _update_warm_arrival(self, home: HomeInput, adjustment: HomeOutput, reason: str, trigger: str) -> None:
        still_warm = (
            self.control_mode is c.ControlMode.AUTOMATIC
            and home.enabled
            and home.cooling_enabled
            and home.aircon_mode is AirconMode.OFF
            and self._someone_home()
            and home.temperature_available
            and home.temperature is not None
            and home.temperature >= self.parameters.temperature_threshold
        )
        if trigger == "arrival" and still_warm and adjustment is HomeOutput.NO_CHANGE:
            self._warm_arrival_expires_at = dt_util.utcnow().timestamp() + c.WARM_ARRIVAL_MINUTES * 60
            self._warm_arrival_reason = reason
        elif not still_warm:
            self._warm_arrival_expires_at = 0.0
            self._warm_arrival_reason = None

    def _sync_on_startup(self, current: HomeOutput, home: HomeInput) -> None:
        if (
            home.aircon_mode is AirconMode.OFF
            and self._session.last in (HomeOutput.COOL, HomeOutput.DRY, HomeOutput.ON, HomeOutput.TIMER)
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
        try:
            await self.hass.services.async_call(domain, service, data, blocking=True)
        except ServiceValidationError as err:
            raise HomeAssistantError(f"service call failed: {err}") from err

    async def _set_climate_target(self, target_temperature: float, mode: str | None = None) -> None:
        climate = self._inputs.entity_id(c.CONF_CLIMATE_ENTITY_ID)
        self._automatic_setpoint = target_temperature
        state = self.hass.states.get(climate)
        self._observed_setpoint = self._valid_setpoint(state.attributes.get("temperature")) if state is not None else None
        self._climate_write_in_progress = True
        try:
            if mode is not None:
                await self._call_service("climate", "set_hvac_mode", {"entity_id": climate, "hvac_mode": mode})
            await self._call_service("climate", "set_temperature", {"entity_id": climate, "temperature": target_temperature})
        finally:
            self._climate_write_in_progress = False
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
                self._climate_write_in_progress = True
                try:
                    await self._call_service("climate", "turn_off", {"entity_id": climate})
                finally:
                    self._climate_write_in_progress = False
        else:
            return
        if adjustment is HomeOutput.TIMER:
            self._ensure_aircon_timer()
        elif adjustment in (HomeOutput.COOL, HomeOutput.DRY):
            self._clear_aircon_timer()
            self._remember_aircon_run_start()
            self._aircon_run_started_at = self._aircon_run_started_at or dt_util.utcnow()
            self._auto_mode = True

    def _active_aircon_timer(self) -> datetime | None:
        deadline = self._aircon_timer_finishes_at
        return deadline if deadline is not None and deadline > dt_util.utcnow() else None

    def _aircon_timer_duration(self) -> timedelta:
        return timedelta(minutes=max(1, int(self.config_entry.options.get(c.CONF_AIRCON_TIMER_DURATION, c.DEFAULT_AIRCON_TIMER_DURATION))))

    def _evaluation_aligned_deadline(self, requested: datetime) -> datetime:
        interval = max(60, int(self.config_entry.options.get(c.CONF_EVAL_INTERVAL, c.DEFAULT_EVAL_INTERVAL)))
        for record in self._recent:
            if record.get("trigger") == "poll" and (anchor := _parse_dt(record.get("time"))) is not None:
                return anchor + timedelta(seconds=max(0, ceil((requested - anchor).total_seconds() / interval)) * interval)
        return requested

    def _remember_aircon_run_start(self) -> None:
        if (climate := self._climate_state()) is not None and climate.state not in _INACTIVE_STATES:
            self._aircon_run_started_at = self._aircon_run_started_at or climate.last_changed

    def _ensure_aircon_timer(self) -> None:
        self._remember_aircon_run_start()
        if self._aircon_timer_finishes_at is None and self._aircon_run_started_at is not None:
            self._aircon_timer_finishes_at = self._evaluation_aligned_deadline(self._aircon_run_started_at + self._aircon_timer_duration())

    def _clear_aircon_timer(self) -> None:
        self._aircon_timer_finishes_at = None
        self._session.manual_seen_home = False

    async def _save_state(self) -> None:
        session = asdict(self._session)
        session["last"] = self._session.last.value if self._session.last else None
        history_size = max(1, int(self.config_entry.options.get(c.CONF_SMOOTHING_WINDOW, c.DEFAULT_SMOOTHING_WINDOW)))
        controls = {"mode": self.control_mode.value, c.CONF_POWER_POLICY: self.power_policy.value, **{key: getattr(self, attr) for attr, key, _ in _BOOL_CONTROLS}}
        await self._store.async_save(
            {
                "controls": controls,
                "session": session,
                "auto_mode": self._auto_mode,
                "last_changed": self._last_changed,
                "recent_evaluations": list(self._recent)[:history_size],
                "aircon_run_started_at": self._aircon_run_started_at and self._aircon_run_started_at.isoformat(),
                "aircon_timer_finishes_at": self._aircon_timer_finishes_at and self._aircon_timer_finishes_at.isoformat(),
                "observed_aircon_running": self._observed_aircon_running,
                "stop_intent": self._stop_intent,
                "completed_at": self._completed_at and self._completed_at.isoformat(),
                "completed_run_id": self._completed_run_id,
                "completion_stop_reason": self._completion_stop_reason,
                "manual_comfort_armed": self._manual_comfort_armed,
                "manual_comfort_reached": self._manual_comfort_reached,
                "warm_arrival_expires_at": self._warm_arrival_expires_at,
                "warm_arrival_reason": self._warm_arrival_reason,
                "automatic_setpoint": self._automatic_setpoint,
                "adjusted_setpoint": self._adjusted_setpoint,
                "parameters": dict(self._parameters),
                "shade": self._shade.stored_state(),
                **self._notifications.stored_state(),
            }
        )

    def _create_issue(self, issue: str, placeholders: dict[str, str]) -> None:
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

    def _clear_issue(self, issue: str) -> None:
        ir.async_delete_issue(self.hass, c.DOMAIN, f"{self.config_entry.entry_id}_{issue}")


type HomeRulesConfigEntry = ConfigEntry[HomeRulesCoordinator]
