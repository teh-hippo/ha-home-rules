# fmt: off
# ruff: noqa: E501, E701, E702

import asyncio
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.util import dt as dt_util

from . import const as c
from .rules import AirconMode, HomeInput, HomeOutput, RuleParameters
from .shade_rules import ShadePhase

if TYPE_CHECKING:
    from .coordinator import HomeRulesCoordinator


class NotificationController:
    def __init__(self, coordinator: HomeRulesCoordinator) -> None:
        self.coordinator = coordinator
        self.comfort_prompt_sent = False
        self.comfort_prompt_service: str | None = None
        self.live_activity_active = False
        self.live_activity_mode: str | None = None
        self.live_activity_title: str | None = None
        self.live_activity_timer: int | None = None
        self.live_activity_metrics: str | None = None
        self.live_activity_service: str | None = None
        self.live_activity_completed_at: datetime | None = None
        self.full_status_active = False
        self.full_status_title: str | None = None
        self.full_status_completed_at: datetime | None = None
        self.aircon_timer_completion_pending = False
        self.live_activity_cleanup_task: asyncio.Task[None] | None = None
        self.target_notified = False
        self.manual_target_armed = False
        self.comfort_action_pending = False
        self.pending_action_notification: str | None = None
        self.pending_action_notification_at: float = 0.0
        self.pending_action_notification_service: str | None = None
        self.startup_notification_cleanup_pending = False
        self.timer_tag_last_clear_at: datetime | None = None

    def restore(self, stored: Mapping[str, Any], legacy_service: str) -> None:
        self.comfort_prompt_sent = bool(stored.get("comfort_prompt_sent", False))
        self.comfort_prompt_service = stored.get("comfort_prompt_service")
        self.live_activity_active = bool(stored.get("live_activity_active", False))
        self.live_activity_mode = stored.get("live_activity_mode")
        self.live_activity_title = stored.get("live_activity_title")
        self.live_activity_timer = stored.get("live_activity_timer")
        self.live_activity_metrics = stored.get("live_activity_metrics")
        self.live_activity_service = stored.get("live_activity_service")
        self.aircon_timer_completion_pending = bool(stored.get("aircon_timer_completion_pending", False))
        self.live_activity_completed_at = self._parse_datetime(stored.get("live_activity_completed_at"))
        self.full_status_active = bool(stored.get("full_status_active", False))
        self.full_status_title = stored.get("full_status_title")
        self.full_status_completed_at = self._parse_datetime(stored.get("full_status_completed_at"))
        self.target_notified = bool(stored.get("target_notified", stored.get("timer_target_notified", False)))
        self.manual_target_armed = bool(stored.get("manual_target_armed", False))
        self.comfort_action_pending = bool(stored.get("comfort_action_pending", False))
        self.pending_action_notification = stored.get("pending_action_notification")
        self.pending_action_notification_at = float(stored.get("pending_action_notification_at", 0))
        self.pending_action_notification_service = stored.get("pending_action_notification_service")
        self.startup_notification_cleanup_pending = bool(
            stored.get("live_activity_service")
            or stored.get("full_status_title")
        )
        self.timer_tag_last_clear_at = self._parse_datetime(stored.get("timer_tag_last_clear_at"))
        if self.comfort_prompt_sent and self.comfort_prompt_service is None: self.comfort_prompt_service = legacy_service
        if self.live_activity_active and self.live_activity_service is None: self.live_activity_service = legacy_service

    @staticmethod
    def _parse_datetime(value: object) -> datetime | None:
        return dt_util.parse_datetime(str(value)) if value else None

    def stored_state(self) -> dict[str, Any]:
        return {
            "comfort_prompt_sent": self.comfort_prompt_sent,
            "comfort_prompt_service": self.comfort_prompt_service,
            "live_activity_active": self.live_activity_active,
            "live_activity_mode": self.live_activity_mode,
            "live_activity_title": self.live_activity_title,
            "live_activity_timer": self.live_activity_timer,
            "live_activity_metrics": self.live_activity_metrics,
            "live_activity_service": self.live_activity_service,
            "live_activity_completed_at": self.live_activity_completed_at and self.live_activity_completed_at.isoformat(),
            "full_status_active": self.full_status_active,
            "full_status_title": self.full_status_title,
            "full_status_completed_at": self.full_status_completed_at and self.full_status_completed_at.isoformat(),
            "aircon_timer_completion_pending": self.aircon_timer_completion_pending,
            "target_notified": self.target_notified,
            "manual_target_armed": self.manual_target_armed,
            "comfort_action_pending": self.comfort_action_pending,
            "pending_action_notification": self.pending_action_notification,
            "pending_action_notification_at": self.pending_action_notification_at,
            "pending_action_notification_service": self.pending_action_notification_service,
            "timer_tag_last_clear_at": self.timer_tag_last_clear_at and self.timer_tag_last_clear_at.isoformat(),
        }

    async def shutdown(self) -> None:
        if self.live_activity_cleanup_task is not None:
            self.live_activity_cleanup_task.cancel()
            await asyncio.gather(self.live_activity_cleanup_task, return_exceptions=True)
            self.live_activity_cleanup_task = None

    @property
    def comfort_service(self) -> str:
        options = self.coordinator.config_entry.options
        return str(options.get(c.CONF_COMFORT_NOTIFICATION_SERVICE, options.get(c.CONF_NOTIFICATION_SERVICE, ""))).strip()

    @property
    def full_status_services(self) -> tuple[str, ...]:
        configured = self.coordinator.config_entry.options.get(c.CONF_FULL_STATUS_NOTIFICATION_SERVICES, [])
        if isinstance(configured, str): configured = [configured]
        return tuple(str(service).strip() for service in configured if str(service).strip())

    async def send(self, data: dict[str, Any], service: str | None = None) -> bool:
        service = service if service is not None else str(self.coordinator.config_entry.options.get(c.CONF_NOTIFICATION_SERVICE, "")).strip()
        if not service: self.coordinator._clear_issue(c.ISSUE_NOTIFICATION_SERVICE); return False
        domain, name = service.split(".", 1) if "." in service else ("notify", service)
        if not self.coordinator.hass.services.has_service(domain, name):
            self.coordinator._create_issue(c.ISSUE_NOTIFICATION_SERVICE, {"service": service})
            return False
        self.coordinator._clear_issue(c.ISSUE_NOTIFICATION_SERVICE)
        try: await self.coordinator.hass.services.async_call(domain, name, data, blocking=True)
        except (HomeAssistantError, TimeoutError):
            self.coordinator._create_issue(c.ISSUE_NOTIFICATION_SERVICE, {"service": service})
            return False
        return True

    async def clear(self, tag: str, *, service: str | None = None) -> bool:
        return await self.send({"message": "clear_notification", "data": {"tag": tag}}, service)

    async def sync_live_activity(self, home: HomeInput, timer: datetime | None) -> None:
        if timer is None:
            service = self.live_activity_service or self.comfort_service
            completion_times = (
                self.live_activity_completed_at,
                self.full_status_completed_at,
            )
            completion_active = any(
                completed_at is not None
                and (dt_util.utcnow() - completed_at).total_seconds() < c.TIMER_COMPLETION_MINUTES * 60
                for completed_at in completion_times
            )
            reconcile_due = self.startup_notification_cleanup_pending or (
                self.timer_tag_last_clear_at is not None
                and (dt_util.utcnow() - self.timer_tag_last_clear_at).total_seconds()
                >= c.NOTIFICATION_RECONCILE_MINUTES * 60
            )
            if (
                home.aircon_mode is AirconMode.OFF
                and not self.aircon_timer_completion_pending
                and not completion_active
                and reconcile_due
            ):
                services = dict.fromkeys(
                    filter(None, (service, self.comfort_service, *self.full_status_services))
                )
                cleared = True
                for recipient in services:
                    cleared = await self.clear(c.NOTIFICATION_TAG_TIMER, service=recipient) and cleared
                if services and cleared:
                    self.timer_tag_last_clear_at = dt_util.utcnow()
                    self.startup_notification_cleanup_pending = False
            if self.aircon_timer_completion_pending and home.aircon_mode is not AirconMode.OFF: return
            if self.aircon_timer_completion_pending and home.aircon_mode is AirconMode.OFF:
                self.aircon_timer_completion_pending = False
                self.live_activity_completed_at = dt_util.utcnow()
                self.live_activity_mode = "complete"
                completion = self.stopped_activity(home)
                if self.live_activity_title is not None and self.live_activity_title != completion["title"]:
                    await self.clear(c.NOTIFICATION_TAG_TIMER, service=service)
                if await self.send(completion, service):
                    self.live_activity_active = True
                    self.live_activity_title = str(completion["title"])
                self.schedule_cleanup()
                await self.sync_full_status_activity(home, None)
                return
            if self.live_activity_completed_at is not None:
                elapsed = (dt_util.utcnow() - self.live_activity_completed_at).total_seconds()
                if elapsed < c.TIMER_COMPLETION_MINUTES * 60:
                    self.schedule_cleanup()
                    return
            if self.live_activity_active and await self.clear(c.NOTIFICATION_TAG_TIMER, service=service):
                self.live_activity_active = False; self.live_activity_mode = None; self.live_activity_title = None; self.live_activity_timer = None; self.live_activity_metrics = None
            self.live_activity_completed_at = None
            await self.sync_full_status_activity(home, None)
            return
        if self.live_activity_completed_at is not None:
            self.live_activity_completed_at = None
            if self.live_activity_cleanup_task is not None:
                self.live_activity_cleanup_task.cancel()
                self.live_activity_cleanup_task = None
        mode = home.aircon_mode.value
        service = self.comfort_service
        timer_timestamp = int(timer.timestamp())
        metrics = self.metrics_text(home)
        if self.live_activity_active and self.live_activity_mode == mode and self.live_activity_timer == timer_timestamp and self.live_activity_metrics == metrics and self.live_activity_service == service:
            await self.sync_full_status_activity(home, timer)
            return
        if self.live_activity_active and self.live_activity_service != service:
            await self.clear(c.NOTIFICATION_TAG_TIMER, service=self.live_activity_service)
        data = self.running_activity(home, timer)
        title = str(data["title"])
        if self.live_activity_active and self.live_activity_title != title:
            await self.clear(c.NOTIFICATION_TAG_TIMER, service=service)
            self.live_activity_active = False
        data["data"]["silent"] = self.live_activity_active
        if await self.send(data, service):
            self.live_activity_active = True; self.live_activity_mode = mode; self.live_activity_title = title; self.live_activity_timer = timer_timestamp; self.live_activity_metrics = metrics; self.live_activity_service = service
        await self.sync_full_status_activity(home, timer)

    async def sync_full_status_activity(self, home: HomeInput, timer: datetime | None) -> None:
        services = self.full_status_services
        if not services: return
        aircon_running = home.aircon_mode not in (AirconMode.OFF, AirconMode.UNKNOWN)
        shade_recommendation = self.coordinator._shade.recommendation()
        shade_active = bool(shade_recommendation) and self.coordinator.automatic_sun_shading and self.coordinator._shade.last_result.phase in (
            ShadePhase.MANUAL, ShadePhase.DEFERRED
        )
        if aircon_running or shade_active:
            was_active = self.full_status_active
            self.full_status_completed_at = None
            self.full_status_active = True
            shade_status = f" · {shade_recommendation}" if shade_recommendation else ""
            details = self.running_activity(home, timer, shade_status=shade_status, shade_active=shade_active)
            title = str(details["title"])
            if was_active and self.full_status_title != title:
                for service in services: await self.clear(c.NOTIFICATION_TAG_TIMER, service=service)
                was_active = False
            self.full_status_title = title
            details["data"]["silent"] = was_active
            for service in services: await self.send(details, service)
            return
        if self.full_status_active and self.full_status_title == "Home Comfort":
            cleared = True
            for service in services:
                cleared = await self.clear(c.NOTIFICATION_TAG_TIMER, service=service) and cleared
            if cleared: self.full_status_active = False; self.full_status_title = None
            return
        if not self.full_status_active and self.full_status_completed_at is None: return
        if self.full_status_completed_at is None:
            self.full_status_completed_at = dt_util.utcnow()
            completion = self.stopped_activity(home)
            title = str(completion["title"])
            if self.full_status_active and self.full_status_title != title:
                for service in services: await self.clear(c.NOTIFICATION_TAG_TIMER, service=service)
            self.full_status_title = title
            for service in services: await self.send(completion, service)
            self.schedule_cleanup()
            return
        self.schedule_cleanup()

    def schedule_cleanup(self) -> None:
        completion_times = [value for value in (self.live_activity_completed_at, self.full_status_completed_at) if value is not None]
        if not completion_times: return
        remaining = max(0.0, min((c.TIMER_COMPLETION_MINUTES * 60 - (dt_util.utcnow() - value).total_seconds()) for value in completion_times))
        if self.live_activity_cleanup_task is not None and not self.live_activity_cleanup_task.done(): return
        self.live_activity_cleanup_task = self.coordinator.hass.async_create_background_task(
            self.clear_completed_live_activity(remaining), "home_rules live activity completion"
        )

    async def clear_completed_live_activity(self, delay: float) -> None:
        await asyncio.sleep(delay)
        now = dt_util.utcnow()
        changed = False
        if self.live_activity_completed_at is not None and self.live_activity_completed_at + timedelta(minutes=c.TIMER_COMPLETION_MINUTES) <= now:
            service = self.live_activity_service or self.comfort_service
            if await self.clear(c.NOTIFICATION_TAG_TIMER, service=service):
                self.live_activity_active = False; self.live_activity_mode = None; self.live_activity_title = None; self.live_activity_timer = None; self.live_activity_metrics = None; self.live_activity_completed_at = None; changed = True
        if self.full_status_completed_at is not None and self.full_status_completed_at + timedelta(minutes=c.TIMER_COMPLETION_MINUTES) <= now:
            for service in self.full_status_services: await self.clear(c.NOTIFICATION_TAG_TIMER, service=service)
            self.full_status_active = False; self.full_status_title = None; self.full_status_completed_at = None; changed = True
        if changed: await self.coordinator._save_state()
        if self.live_activity_completed_at is not None or self.full_status_completed_at is not None: self.schedule_cleanup()

    async def handle_comfort_action(self, action: str) -> None:
        coordinator = self.coordinator
        if not self.comfort_prompt_sent and action != c.ACTION_COMFORT_DISMISS: return
        service = self.comfort_prompt_service or self.comfort_service
        await self.clear(c.NOTIFICATION_TAG_COMFORT, service=service)
        if action == c.ACTION_COMFORT_DISMISS: return
        try:
            home, _ = coordinator._inputs.build()
            if home.aircon_mode is not AirconMode.OFF or not home.enabled or not home.cooling_enabled: return
            if home.someone_home is not True or not home.temperature_available or home.temperature is None or home.temperature < coordinator.parameters.temperature_threshold: return
            mode = AirconMode.DRY if coordinator.dry_mode_enabled and home.humidity_available and home.humidity is not None and home.humidity >= coordinator.parameters.dry_mode_humidity_cutoff else AirconMode.COOL
            self.comfort_action_pending = True
            await coordinator._save_state()
            coordinator._climate_write_in_progress = True
            try:
                await coordinator._call_service(
                    "climate",
                    "set_hvac_mode",
                    {
                        "entity_id": coordinator._inputs.entity_id(c.CONF_CLIMATE_ENTITY_ID),
                        "hvac_mode": mode.value,
                    },
                )
            finally:
                coordinator._climate_write_in_progress = False
            await coordinator._save_state()
        except (HomeAssistantError, ValueError, ConfigEntryNotReady) as err:
            self.comfort_action_pending = False
            await coordinator._save_state()
            c.LOGGER.warning("Could not apply comfort prompt action: %s", err)

    @staticmethod
    def temperature_status(home: HomeInput) -> str:
        return f"{home.temperature:g}°C" if home.temperature_available and home.temperature is not None else "unknown"

    def comfort_status(self, home: HomeInput) -> str:
        if not home.temperature_available or home.temperature is None: return "Temperature unknown"
        temperature = home.temperature
        if temperature <= self.coordinator.parameters.temperature_cool: label = "Cooled"
        elif temperature <= self.coordinator.parameters.temperature_threshold: label = "Comfortable"
        else: label = "Warm"
        return f"{label} {temperature:g}°C"

    @staticmethod
    def battery_status(home: HomeInput) -> str:
        return f"{home.battery_soc:g}%" if home.battery_soc is not None else "unknown"

    @staticmethod
    def battery_glyph(home: HomeInput) -> str:
        if home.battery_soc is None: return ""
        return "🪫" if home.battery_soc < 50 else "🔋︎"

    def metrics_text(self, home: HomeInput) -> str:
        temperature = self.temperature_status(home)
        battery = self.battery_status(home)
        glyph = self.battery_glyph(home)
        return f"{temperature} · {glyph}{battery}" if glyph else f"{temperature} · {battery}"

    def running_activity(
        self,
        home: HomeInput,
        timer: datetime | None,
        *,
        shade_status: str = "",
        shade_active: bool = False,
    ) -> dict[str, Any]:
        if shade_active and home.aircon_mode in (AirconMode.OFF, AirconMode.UNKNOWN):
            return {
                "title": "Home Comfort",
                "message": shade_status.removeprefix(" · "),
                "data": {
                    "tag": c.NOTIFICATION_TAG_TIMER,
                    "live_update": True,
                    "critical_text": self.metrics_text(home),
                    "notification_icon": "mdi:home-thermometer",
                    "notification_icon_color": "#F9A825",
                    "silent": False,
                    "relevance_score": 0.9,
                },
            }
        mode = "Drying" if home.aircon_mode is AirconMode.DRY else "Cooling"
        target = home.automatic_target_temperature
        if target is None: target = self.coordinator.parameters.temperature_cool
        if timer is not None:
            message = f"Timer off by {timer:%H:%M}{shade_status}"
            data: dict[str, Any] = {
                "chronometer": True,
                "when": int(timer.timestamp()),
                "when_relative": False,
                "actions": [{"action": c.ACTION_TIMER_EXTEND, "title": f"Extend {c.TIMER_EXTENSION_MINUTES} min"}],
            }
            icon_color = "#F9A825"
        else:
            stop = f"Off: {target:g}°" if self.coordinator.stop_at_comfort_temperature else "Until"
            solar = " / solar loss" if self.coordinator.power_policy is c.PowerPolicy.SOLAR_ONLY else " / energy policy"
            message = f"{stop}{solar}{shade_status}"
            data = {}
            icon_color = {"cool": "#03A9F4", "dry": "#26A69A"}.get(home.aircon_mode.value, "#03A9F4")
        data |= {
            "tag": c.NOTIFICATION_TAG_TIMER,
            "live_update": True,
            "critical_text": self.metrics_text(home),
            "notification_icon": "mdi:home-thermometer" if shade_active else "mdi:air-conditioner",
            "notification_icon_color": "#F9A825" if shade_active else icon_color,
            "relevance_score": 0.9 if timer is not None else 0.8,
        }
        return {
            "title": "Home Comfort" if shade_active else mode,
            "message": message,
            "data": data,
        }

    def stopped_activity(self, home: HomeInput) -> dict[str, Any]:
        return {
            "title": "Aircon off",
            "message": f"{self.comfort_status(home)} · Battery {self.battery_status(home)}",
            "data": {
                "tag": c.NOTIFICATION_TAG_TIMER,
                "live_update": True,
                "critical_text": self.metrics_text(home),
                "notification_icon": "mdi:power-off",
                "notification_icon_color": "#607D8B",
                "silent": True,
            },
        }

    async def maybe_prompt_for_comfort(self, home: HomeInput, adjustment: HomeOutput, prompt_service: str | None = None) -> None:
        eligible = (
            self.coordinator.control_mode is c.ControlMode.AUTOMATIC
            and home.enabled
            and home.cooling_enabled
            and home.aircon_mode is AirconMode.OFF
            and home.someone_home is True
            and home.temperature_available
            and home.temperature is not None
            and home.temperature >= self.coordinator.parameters.temperature_threshold
            and home.now >= self.coordinator._session.reactivate_at
            and adjustment is HomeOutput.NO_CHANGE
        )
        if not eligible:
            if self.comfort_prompt_sent and await self.clear(c.NOTIFICATION_TAG_COMFORT, service=self.comfort_prompt_service or self.comfort_service):
                self.comfort_prompt_sent = False; self.comfort_prompt_service = None
            elif not eligible: self.comfort_prompt_sent = False
            return
        if prompt_service is None: return
        if self.comfort_prompt_sent:
            if self.comfort_prompt_service == prompt_service: return
            await self.clear(c.NOTIFICATION_TAG_COMFORT, service=self.comfort_prompt_service or self.comfort_service)
            self.comfort_prompt_sent = False; self.comfort_prompt_service = None
        mode = "Dry" if self.coordinator.dry_mode_enabled and home.humidity_available and home.humidity is not None and home.humidity >= self.coordinator.parameters.dry_mode_humidity_cutoff else "Cool"
        service = prompt_service
        if not service: return
        sent = await self.send({
            "title": "Cool the house?",
            "message": f"It is {home.temperature:g}°C inside. Home Rules cannot cool under the current energy policy. Run {mode} for one hour?",
            "data": {
                "tag": c.NOTIFICATION_TAG_COMFORT,
                "actions": [
                    {"action": c.ACTION_COMFORT_COOL, "title": f"Run {mode} for 1 hour"},
                    {"action": c.ACTION_COMFORT_DISMISS, "title": "Not now"},
                ],
            },
        }, service)
        if sent: self.comfort_prompt_sent = True; self.comfort_prompt_service = service

    async def sync_pending_action(self) -> None:
        session = self.coordinator._session
        action, deadline = session.pending_action, session.pending_at
        service = self.comfort_service
        if action is None or deadline <= 0 or not service:
            if self.pending_action_notification is not None and await self.clear(
                c.NOTIFICATION_TAG_PENDING,
                service=self.pending_action_notification_service or service,
            ):
                self.pending_action_notification = None
                self.pending_action_notification_at = 0.0
                self.pending_action_notification_service = None
            return
        action_name = action.value
        if self.pending_action_notification == action_name and self.pending_action_notification_at == deadline and self.pending_action_notification_service == service: return
        when = dt_util.as_local(dt_util.utc_from_timestamp(deadline))
        state = "off" if action is HomeOutput.OFF else action_name.lower()
        sent = await self.send({
            "title": f"Aircon {state} pending",
            "message": f"Home Rules will set the aircon to {state} at {when:%H:%M} if the current conditions remain.  Waiting for the minimum time between on/off changes.",
            "data": {
                "tag": c.NOTIFICATION_TAG_PENDING,
                "silent": self.pending_action_notification is not None,
                "notification_icon": "mdi:air-conditioner",
            },
        }, service)
        if sent:
            self.pending_action_notification = action_name
            self.pending_action_notification_at = deadline
            self.pending_action_notification_service = service

    async def maybe_notify_target(self, home: HomeInput, adjustment: HomeOutput, params: RuleParameters) -> None:
        if self.target_notified or home.aircon_mode not in (AirconMode.COOL, AirconMode.DRY): return
        if self.coordinator.control_mode in (c.ControlMode.DISABLED, c.ControlMode.MONITOR): return
        if home.auto and not self.coordinator.automatic_target_notifications: return
        if not home.auto and adjustment is HomeOutput.OFF: return
        target = (home.automatic_target_temperature if home.automatic_target_temperature is not None else params.temperature_cool) if home.auto else params.temperature_threshold
        if not home.temperature_available or home.temperature is None: return
        if not home.auto and home.temperature > target: self.manual_target_armed = True; return
        if home.temperature > target or (not home.auto and not self.manual_target_armed): return
        title = "Aircon target reached" if home.auto else "Aircon comfort temperature reached"
        data = {"title": title, "message": f"Room: {home.temperature:g}°C. Target: {target:g}°C."}
        if not home.auto: data["message"] += " The manual timer is still running."
        self.target_notified = await self.send(data)
