from collections import deque
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.util import dt as dt_util

from . import const as c
from .decision_text import battery_status_text, battery_wait_detail
from .rules import R_PRIORITISE_BATTERY, AirconMode, HomeInput, HomeOutput, cooling_blocked_reason
from .shade_rules import ShadePhase

if TYPE_CHECKING:
    from .coordinator import HomeRulesCoordinator

_START_HANDSHAKE_SECONDS = 30.0
_START_RETRY_SECONDS = 300.0
_MAX_START_ATTEMPTS = 2
_MAX_CLEAR_AGE_SECONDS = 12 * 3600.0
_CURTAIN_GLYPH = "🪟"


@dataclass(slots=True)
class ActivityCandidate:
    kind: str
    episode: str
    payload: dict[str, Any]
    required_run_id: str | None = None
    live_message: bool = False


@dataclass(slots=True)
class LiveActivityState:
    phase: str = "starting"
    kind: str = ""
    episode: str = ""
    attempted_payload: dict[str, Any] = field(default_factory=dict)
    started_at: float = 0.0
    last_attempted_at: float = 0.0
    start_attempts: int = 0
    token_seen: bool = False
    token_expires_at: float = 0.0
    dismissed_episodes: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class TokenInfo:
    active: bool
    expires_at: float


def mobile_app_live_activity_support(hass: Any, service: str) -> bool | None:
    """Return True/False if mobile_app knows Live Activity support, or None if unavailable/loading."""
    mobile_app = hass.data.get("mobile_app")
    if not isinstance(mobile_app, Mapping):
        return None
    entries = mobile_app.get("config_entries")
    targets = getattr(mobile_app.get("notify"), "registered_targets", None)
    if not isinstance(targets, Mapping) or not isinstance(entries, Mapping):
        return None
    entry = entries.get(targets.get(service.removeprefix("notify.")))
    if entry is None:
        return None
    app_data = entry.data.get("app_data", {})
    return bool(isinstance(app_data, Mapping) and app_data.get("start_live_activity_token"))


class NotificationController:
    def __init__(self, coordinator: HomeRulesCoordinator) -> None:
        self.coordinator = coordinator
        self.live_activity_states: dict[str, LiveActivityState] = {}
        self._dispatches: deque[dict[str, Any]] = deque(maxlen=20)

    def restore(self, stored: Mapping[str, Any]) -> None:
        self.live_activity_states = {}
        states = stored.get("live_activity_states")
        if not isinstance(states, Mapping):
            return
        for service, raw in states.items():
            if not isinstance(raw, Mapping):
                continue
            try:
                self.live_activity_states[str(service)] = LiveActivityState(
                    phase=str(raw.get("phase", "starting")),
                    kind=str(raw.get("kind", "")),
                    episode=str(raw.get("episode", "")),
                    attempted_payload=deepcopy(dict(raw.get("attempted_payload", {}))),
                    started_at=float(raw.get("started_at", 0)),
                    last_attempted_at=float(raw.get("last_attempted_at", 0)),
                    start_attempts=int(raw.get("start_attempts", 0)),
                    token_seen=bool(raw.get("token_seen", False)),
                    token_expires_at=float(raw.get("token_expires_at", 0)),
                    dismissed_episodes=[str(ep) for ep in raw.get("dismissed_episodes", [])],
                )
            except TypeError, ValueError:
                continue

    def stored_state(self) -> dict[str, Any]:
        return {"live_activity_states": {svc: asdict(st) for svc, st in self.live_activity_states.items()}}

    @property
    def configured_services(self) -> tuple[str, ...]:
        configured = self.coordinator.config_entry.options.get(c.CONF_FULL_STATUS_NOTIFICATION_SERVICES, [])
        if isinstance(configured, str):
            configured = [configured]
        return tuple(dict.fromkeys(svc for raw in configured if (svc := str(raw).strip()).startswith("notify.mobile_app_")))

    @property
    def full_status_services(self) -> tuple[str, ...]:
        return tuple(svc for svc in self.configured_services if mobile_app_live_activity_support(self.coordinator.hass, svc) is True)

    def _token_info(self, service: str) -> TokenInfo | None:
        try:
            mobile_app = self.coordinator.hass.data.get("mobile_app")
            if not isinstance(mobile_app, Mapping):
                return None
            targets = getattr(mobile_app.get("notify"), "registered_targets", None)
            if not isinstance(targets, Mapping):
                return None
            webhook_id = targets.get(service.removeprefix("notify."))
            if not webhook_id:
                return None
            stored = mobile_app.get("live_activity_tokens", {}).get(webhook_id, {}).get(c.NOTIFICATION_TAG_TIMER)
            if not isinstance(stored, Mapping):
                return TokenInfo(False, 0.0)
            expires_at = float(stored.get("expires_at", 0))
            return TokenInfo(expires_at > dt_util.utcnow().timestamp(), expires_at)
        except AttributeError, TypeError, ValueError:
            return None

    async def send(self, payload: dict[str, Any], service: str) -> bool:
        domain, _, name = service.partition(".")
        if domain != "notify" or not name:
            return False
        if not self.coordinator.hass.services.has_service(domain, name):
            self.coordinator._create_issue(c.ISSUE_NOTIFICATION_SERVICE, {"service": service})
            return False
        self.coordinator._clear_issue(c.ISSUE_NOTIFICATION_SERVICE)
        try:
            await self.coordinator.hass.services.async_call(domain, name, payload, blocking=True)
        except HomeAssistantError, TimeoutError:
            self.coordinator._create_issue(c.ISSUE_NOTIFICATION_SERVICE, {"service": service})
            return False
        return True

    async def clear(self, service: str) -> bool:
        return await self.send({"message": "clear_notification", "data": {"tag": c.NOTIFICATION_TAG_TIMER}}, service)

    async def sync_live_activity(self, home: HomeInput, timer: datetime | None) -> None:
        if home.aircon_mode is AirconMode.UNKNOWN:
            return
        now = dt_util.utcnow().timestamp()
        candidates, valid_episodes = self._build_candidates(home, timer, now)
        configured_raw = set(self.configured_services)

        for service in list(self.live_activity_states):
            if service not in configured_raw or mobile_app_live_activity_support(self.coordinator.hass, service) is False:
                await self._reconcile_clear(service, self._token_info(service), now, removed=True)

        for service in self.full_status_services:
            token = self._token_info(service)
            state = self.live_activity_states.get(service)
            if state is not None:
                state.dismissed_episodes = [ep for ep in state.dismissed_episodes if ep in valid_episodes]
                if state.phase == "starting" and ((token is not None and token.active) or (token is None and now - state.started_at >= _START_HANDSHAKE_SECONDS)):
                    state.phase = "active"
                    if token is not None:
                        state.token_seen, state.token_expires_at = True, token.expires_at
                    self.coordinator._schedule_save()
                elif state.phase in ("active", "completed") and token is not None and not token.active and state.token_seen and state.token_expires_at > now:
                    if state.episode and state.episode not in state.dismissed_episodes:
                        state.dismissed_episodes.append(state.episode)
                    state.phase = "dismissed"
                    self.coordinator._schedule_save()
            candidate = self._select_candidate(candidates, state)
            if candidate is None:
                await self._reconcile_clear(service, token, now)
            else:
                await self._reconcile_candidate(service, candidate, token, now)
        self._schedule_sync_deadlines()

    def render_live_activity_candidates(self, home: HomeInput, timer: datetime | None) -> list[ActivityCandidate]:
        return self._build_candidates(home, timer, dt_util.utcnow().timestamp())[0]

    def _build_candidates(self, home: HomeInput, timer: datetime | None, now: float) -> tuple[list[ActivityCandidate], set[str]]:
        coord = self.coordinator
        shade_rec = coord._shade.recommendation()
        shade_active = bool(shade_rec and coord.automatic_sun_shading and coord._shade.phase in (ShadePhase.MANUAL, ShadePhase.DEFERRED))
        shade_episode = f"shade:{coord._shade.phase.value}:{shade_rec}" if shade_active else None
        metrics = self.metrics_text(home, curtains=coord._shade.curtains_should_close())
        candidates: list[ActivityCandidate] = []

        if home.aircon_mode not in (AirconMode.OFF, AirconMode.UNKNOWN):
            run_id = coord.aircon_run_id(coord._aircon_run_started_at or dt_util.utcnow())
            mode_title = "Drying" if home.aircon_mode is AirconMode.DRY else "Cooling"
            shade_suffix = f" · {shade_rec}" if shade_rec else ""
            if coord._session.pending_action is HomeOutput.OFF and coord._session.pending_at > now:
                when = dt_util.as_local(dt_util.utc_from_timestamp(coord._session.pending_at))
                candidates.append(
                    ActivityCandidate(
                        "aircon",
                        run_id,
                        self._payload(
                            f"{mode_title} · Off pending",
                            f"Off at {when:%H:%M} if conditions remain",
                            metrics,
                            "mdi:timer-sand",
                            "#FB8C00",
                            0.85,
                            chronometer=coord._session.pending_at,
                            duration=coord.parameters.reactivate_delay * 60.0,
                            now=now,
                        ),
                    )
                )
            elif timer is not None:
                override = home.timed_run is HomeOutput.OVERRIDE
                off_by = dt_util.as_local(timer).strftime("%H:%M")
                message = f"Override · off at {coord.parameters.temperature_cool:g}°C or by {off_by}" if override else f"Off by {off_by}"
                deadline = timer.timestamp()
                if override:
                    duration = float(c.OVERRIDE_DURATION_SECONDS)
                elif coord._aircon_run_started_at is not None and deadline > coord._aircon_run_started_at.timestamp():
                    duration = deadline - coord._aircon_run_started_at.timestamp()
                else:
                    duration = coord._aircon_timer_duration().total_seconds()
                candidates.append(
                    ActivityCandidate(
                        "aircon",
                        run_id,
                        self._payload(
                            "Override" if override else "Timer",
                            f"{message}{shade_suffix}",
                            metrics,
                            "mdi:air-conditioner",
                            "#F44336" if override else "#F9A825",
                            0.9,
                            chronometer=deadline,
                            duration=duration,
                            now=now,
                        ),
                    )
                )
            else:
                colour = "#26A69A" if home.aircon_mode is AirconMode.DRY else "#03A9F4"
                message = " · ".join(filter(None, (battery_status_text(home, dt_util.utc_from_timestamp(now)), shade_rec)))
                candidates.append(
                    ActivityCandidate(
                        "aircon",
                        run_id,
                        self._payload(
                            mode_title,
                            message,
                            metrics,
                            "mdi:air-conditioner",
                            colour,
                            0.8,
                        ),
                        live_message=True,
                    )
                )
        else:
            pending_action = coord._session.pending_action
            pending_start = pending_action in (HomeOutput.COOL, HomeOutput.DRY) and coord._session.pending_at > now
            if pending_start and pending_action is not None:
                when = dt_util.as_local(dt_util.utc_from_timestamp(coord._session.pending_at))
                candidates.append(
                    ActivityCandidate(
                        "pending",
                        f"pending:{pending_action.value}:{int(coord._session.pending_at)}",
                        self._payload(
                            f"{pending_action.value} pending",
                            f"Starts at {when:%H:%M} if conditions hold",
                            metrics,
                            "mdi:timer-sand",
                            "#FB8C00",
                            0.85,
                            chronometer=coord._session.pending_at,
                            duration=coord.parameters.reactivate_delay * 60.0,
                            now=now,
                        ),
                    )
                )
            if coord._completed_at is not None and coord._completed_run_id and now - coord._completed_at.timestamp() < c.TIMER_COMPLETION_MINUTES * 60:
                comfort = coord.parameters.indoor_comfort(home)
                comfort_label = comfort.value.capitalize() if comfort is not None else "Temperature unknown"
                candidates.append(
                    ActivityCandidate(
                        "completed",
                        f"completed:{coord._completed_run_id}",
                        self._payload("Aircon off", f"{coord._completion_stop_reason} · {comfort_label}", metrics, "mdi:power-off", "#607D8B", 0.5),
                        required_run_id=coord._completed_run_id,
                    )
                )
            if shade_active and shade_episode:
                candidates.append(ActivityCandidate("shade", shade_episode, self._payload("Home Comfort", str(shade_rec), metrics, "mdi:home-thermometer", "#F9A825", 0.9)))
            if (
                not pending_start
                and coord.control_mode is c.ControlMode.AUTOMATIC
                and coord.confirmed_home
                and (blocked_reason := cooling_blocked_reason(coord.parameters, home)) is not None
            ):
                if blocked_reason == R_PRIORITISE_BATTERY:
                    title = "Battery wait"
                    message = battery_wait_detail(home, dt_util.utc_from_timestamp(now))
                else:
                    title = "Warm inside"
                    mins = int(coord._aircon_timer_duration().total_seconds() // 60)
                    dur = f"{mins // 60} hr" if mins % 60 == 0 else f"{mins} min"
                    message = f"Turn on aircon for {dur} · {blocked_reason}"
                candidates.append(
                    ActivityCandidate(
                        "warm_prompt",
                        "warm_prompt",
                        self._payload(
                            title,
                            message,
                            metrics,
                            "mdi:thermometer-alert",
                            "#EF6C00",
                            0.8,
                            url=c.NOTIFICATION_URL_AIRCON,
                        ),
                    )
                )

        valid_episodes = {cand.episode for cand in candidates}
        if shade_episode:
            valid_episodes.add(shade_episode)
        return candidates, valid_episodes

    @staticmethod
    def _select_candidate(candidates: list[ActivityCandidate], state: LiveActivityState | None) -> ActivityCandidate | None:
        dismissed = set(state.dismissed_episodes) if state is not None else set()
        for candidate in candidates:
            if candidate.episode in dismissed:
                continue
            if candidate.required_run_id is not None:
                run_id = candidate.required_run_id
                if run_id in dismissed or state is None or state.phase not in ("active", "completed"):
                    continue
                if (state.kind, state.episode) not in {("aircon", run_id), ("completed", f"completed:{run_id}")}:
                    continue
            return candidate
        return None

    def _retire_or_keep_dismissed(self, service: str, state: LiveActivityState, *, removed: bool) -> None:
        if state.dismissed_episodes and not removed:
            state.phase = "dismissed"
        else:
            self.live_activity_states.pop(service, None)

    async def _reconcile_clear(self, service: str, token: TokenInfo | None, now: float, *, removed: bool = False) -> None:
        state = self.live_activity_states.get(service)
        token_active = token is not None and token.active
        if state is None and not token_active:
            return
        if state is not None and state.phase == "dismissed" and not token_active:
            if removed or not state.dismissed_episodes:
                self.live_activity_states.pop(service, None)
                self.coordinator._schedule_save()
            return

        state = state or LiveActivityState(phase="clearing", started_at=now)
        if token_active and token is not None:
            state.token_seen = True
            state.token_expires_at = token.expires_at
        elif token is not None:
            late_start_pending = state.phase in ("starting", "clearing") and state.start_attempts > 0 and not state.token_seen and now - state.started_at < _MAX_CLEAR_AGE_SECONDS
            if not late_start_pending:
                self._retire_or_keep_dismissed(service, state, removed=removed)
                self.coordinator._schedule_save()
                return
            state.phase = "clearing"
            self.live_activity_states[service] = state
            self.coordinator._schedule_save()
            if now - state.started_at < _START_RETRY_SECONDS:
                self._schedule_timer(f"live-clear:{service}", _START_HANDSHAKE_SECONDS)
            return

        state.phase = "clearing"
        self.live_activity_states[service] = state
        sent = await self.clear(service)
        self._record_dispatch(service, "clear", state.kind, sent)
        if sent:
            state.last_attempted_at = now
        after = self._token_info(service) if token is not None else None
        if token is None:
            if sent:
                self._retire_or_keep_dismissed(service, state, removed=removed)
            self.coordinator._schedule_save()
            return
        if after is not None and not after.active:
            self._retire_or_keep_dismissed(service, state, removed=removed)
        elif after is not None and after.active:
            if removed and now >= after.expires_at:
                self.live_activity_states.pop(service, None)
            else:
                delay = _START_HANDSHAKE_SECONDS if now - state.started_at < _START_RETRY_SECONDS else self._metric_interval()
                self._schedule_timer(f"live-clear:{service}", delay)
        self.coordinator._schedule_save()

    async def _reconcile_candidate(self, service: str, candidate: ActivityCandidate, token: TokenInfo | None, now: float) -> None:
        state = self.live_activity_states.get(service)
        dismissed = list(state.dismissed_episodes) if state is not None else []
        token_active = token is not None and token.active

        if state is not None and state.phase == "clearing":
            if token_active and token is not None:
                state.phase = "active"
                state.token_seen = True
                state.token_expires_at = token.expires_at
                self.coordinator._schedule_save()
            elif token is not None and state.start_attempts > 0 and not state.token_seen and now - state.started_at < _START_RETRY_SECONDS:
                state.phase = "starting"
            else:
                self.live_activity_states.pop(service, None)
                state = None

        if state is not None and state.phase == "starting":
            if token_active and token is not None:
                state.phase = "active"
                state.token_seen = True
                state.token_expires_at = token.expires_at
                self.coordinator._schedule_save()
            elif token is None and now - state.started_at >= _START_HANDSHAKE_SECONDS:
                state.phase = "active"
                self.coordinator._schedule_save()
            else:
                elapsed = now - state.started_at
                if elapsed >= _START_RETRY_SECONDS and state.start_attempts < _MAX_START_ATTEMPTS:
                    state.start_attempts += 1
                    state.started_at = now
                    await self.coordinator._save_state()
                    if await self._send_candidate(service, state, candidate, start=True):
                        state.last_attempted_at = now
                    self.coordinator._schedule_save()
                if state.start_attempts < _MAX_START_ATTEMPTS or now - state.started_at < _START_HANDSHAKE_SECONDS:
                    self._schedule_timer(f"live-handshake:{service}", _START_HANDSHAKE_SECONDS)
                return

        if state is not None and state.phase in ("active", "completed"):
            if token is not None:
                if token.active:
                    state.token_seen = True
                    state.token_expires_at = token.expires_at
                else:
                    # Token expired or missing from Core: fall through to guarded START instead of sending UPDATE.
                    self.live_activity_states.pop(service, None)
                    state = None
                    self.coordinator._schedule_save()
            if state is not None:
                await self._update_candidate(service, state, candidate, now)
                return

        if state is not None and state.phase == "dismissed":
            state = None

        start = not token_active
        new_state = LiveActivityState(
            phase="starting" if start else "active",
            kind=candidate.kind,
            episode=candidate.episode,
            started_at=now,
            start_attempts=1 if start else 0,
            token_seen=token_active,
            token_expires_at=token.expires_at if token is not None else 0.0,
            dismissed_episodes=dismissed,
        )
        self.live_activity_states[service] = new_state
        await self.coordinator._save_state()
        if await self._send_candidate(service, new_state, candidate, start=start):
            new_state.last_attempted_at = now
            if new_state.phase == "starting":
                self._schedule_timer(f"live-handshake:{service}", _START_HANDSHAKE_SECONDS)
            self.coordinator._schedule_save()
        else:
            self._retire_or_keep_dismissed(service, new_state, removed=False)
            await self.coordinator._save_state()

    async def _update_candidate(self, service: str, state: LiveActivityState, candidate: ActivityCandidate, now: float) -> None:
        discrete_changed = self._without_metrics(candidate.payload, candidate.live_message) != self._without_metrics(state.attempted_payload, candidate.live_message)
        skip_send = candidate.payload == state.attempted_payload or (not discrete_changed and now - state.last_attempted_at < self._metric_interval())
        if skip_send:
            if (state.kind, state.episode) != (candidate.kind, candidate.episode):
                state.kind, state.episode = candidate.kind, candidate.episode
                self.coordinator._schedule_save()
            return
        if await self._send_candidate(service, state, candidate, start=False):
            state.last_attempted_at = now
            self.coordinator._schedule_save()

    async def _send_candidate(self, service: str, state: LiveActivityState, candidate: ActivityCandidate, *, start: bool) -> bool:
        payload = deepcopy(candidate.payload)
        payload["data"]["silent"] = not start
        sent = await self.send(payload, service)
        if sent:
            state.kind = candidate.kind
            state.episode = candidate.episode
            state.phase = "starting" if start else ("completed" if candidate.kind == "completed" else "active")
            state.attempted_payload = deepcopy(candidate.payload)
        self._record_dispatch(service, "start" if start else "update", candidate.kind, sent)
        return sent

    @staticmethod
    def _without_metrics(payload: dict[str, Any], live_message: bool) -> dict[str, Any]:
        result = deepcopy(payload)
        if live_message:
            result.pop("message", None)
        if isinstance(data := result.get("data"), dict):
            data["critical_text"] = str(data.get("critical_text", "")).startswith(_CURTAIN_GLYPH)
            data.pop("progress", None)
        return result

    def _schedule_timer(self, key: str, seconds: float) -> None:
        self.coordinator.schedule_utc_callback(key, dt_util.utcnow() + timedelta(seconds=seconds), self._reconcile_after_timer)

    def _schedule_sync_deadlines(self) -> None:
        deadline = self.coordinator.completion_deadline
        if deadline is not None and deadline > dt_util.utcnow():
            self.coordinator.schedule_utc_callback("live-expiry", deadline, self._reconcile_after_timer)
        else:
            self.coordinator.cancel_utc_callback("live-expiry")

    async def _clear_expired_without_climate(self) -> None:
        now_dt = dt_util.utcnow()
        now = now_dt.timestamp()
        completion_expired = self.coordinator.completion_deadline is None or self.coordinator.completion_deadline <= now_dt
        for service, state in list(self.live_activity_states.items()):
            if state.phase == "clearing" or (state.kind == "completed" and completion_expired):
                await self._reconcile_clear(service, self._token_info(service), now)
        self._schedule_sync_deadlines()

    async def _reconcile_after_timer(self) -> None:
        async with self.coordinator._lock:
            try:
                home, timer = self.coordinator._inputs.build()
                home = replace(home, generation=self.coordinator._inputs.smoothed_generation(home.generation, home.now))
            except ConfigEntryNotReady, HomeAssistantError, ValueError:
                climate = self.coordinator._climate_state()
                if climate is not None and str(climate.state).lower().strip() == AirconMode.OFF:
                    home = HomeInput(AirconMode.OFF, False, 0.0, 0.0, False, None, None, False, False, False, False, temperature_available=False, humidity_available=False)
                    await self.sync_live_activity(home, None)
                    self.coordinator._schedule_save()
                else:
                    await self._clear_expired_without_climate()
                return
            if home.aircon_mode is AirconMode.UNKNOWN:
                await self._clear_expired_without_climate()
                return
            await self.sync_live_activity(home, timer)
            self.coordinator._schedule_save()

    def _metric_interval(self) -> float:
        return max(60.0, float(self.coordinator.config_entry.options.get(c.CONF_EVAL_INTERVAL, c.DEFAULT_EVAL_INTERVAL)))

    def _record_dispatch(self, service: str, event: str, kind: str, success: bool) -> None:
        self._dispatches.appendleft({"time": dt_util.utcnow().isoformat(), "service": service, "event": event, "kind": kind, "outcome": "sent" if success else "failed"})

    def diagnostics(self) -> dict[str, Any]:
        services = sorted(set(self.live_activity_states) | set(self.configured_services))
        aliases = {service: f"recipient_{idx + 1}" for idx, service in enumerate(services)}
        return {
            "recipients": {
                aliases[svc]: {
                    **asdict(st),
                    "attempted_payload": "**REDACTED**",
                    "token_active": bool(info.active) if (info := self._token_info(svc)) is not None else None,
                    "token_expires_at": (info.expires_at or None) if info is not None else (st.token_expires_at or None),
                }
                for svc, st in sorted(self.live_activity_states.items())
            },
            "dispatches": [{**d, "service": aliases.get(d["service"], "**REDACTED**")} for d in self._dispatches],
        }

    @staticmethod
    def metrics_text(home: HomeInput, *, curtains: bool = False) -> str:
        temp = f"{home.temperature:g}°C" if home.temperature_available and home.temperature is not None else "unknown"
        if curtains:
            temp = f"{_CURTAIN_GLYPH} {temp}"
        if home.battery_soc is None:
            return f"{temp} · unknown"
        glyph = "🪫" if home.battery_soc < 50 else "🔋︎"
        return f"{temp} · {glyph}{home.battery_soc:g}%"

    @staticmethod
    def _payload(
        title: str,
        message: str,
        metrics: str,
        icon: str,
        colour: str,
        relevance: float,
        *,
        chronometer: float | None = None,
        duration: float | None = None,
        now: float = 0.0,
        url: str | None = None,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {
            "tag": c.NOTIFICATION_TAG_TIMER,
            "live_update": True,
            "critical_text": metrics,
            "notification_icon": icon,
            "notification_icon_color": colour,
            "relevance_score": relevance,
        }
        if chronometer is not None:
            data |= {"chronometer": True, "when": int(chronometer), "when_relative": False}
            if duration is not None and duration > 0:
                dur = max(1, int(round(duration)))
                elapsed = max(0, min(dur, int(now - (chronometer - dur))))
                data |= {"progress": elapsed, "progress_max": dur, "progress_bar_direction": "decreasing"}
        if url is not None:
            data["url"] = url
        return {"title": title, "message": message, "data": data}
