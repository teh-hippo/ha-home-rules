"""Unified Live Activity projection, Core token routing, and recovery tests."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any


def _opts(services: list[str] | None = None) -> dict[str, Any]:
    from custom_components.home_rules.const import CONF_FULL_STATUS_NOTIFICATION_SERVICES

    return {CONF_FULL_STATUS_NOTIFICATION_SERVICES: services if services is not None else ["notify.mobile_app_test"]}


def _setup_mobile_app(
    hass: Any, *, service_slug: str = "mobile_app_test", webhook_id: str = "wh-1", start_key: str | None = "start-id", active_key: str | None = None, expires_at: float = 0.0
) -> dict[str, Any]:
    from custom_components.home_rules.const import NOTIFICATION_TAG_TIMER

    app_data: dict[str, Any] = {}
    if start_key:
        app_data["start_live_activity_token"] = start_key
    entry = SimpleNamespace(data={"webhook_id": webhook_id, "manufacturer": "Apple", "app_data": app_data})
    tokens: dict[str, dict[str, dict[str, Any]]] = {}
    if active_key:
        tokens[webhook_id] = {NOTIFICATION_TAG_TIMER: {"token": active_key, "expires_at": expires_at}}
    data = {
        "notify": SimpleNamespace(registered_targets={service_slug: webhook_id}),
        "config_entries": {webhook_id: entry},
        "live_activity_tokens": tokens,
        "live_activity_cleanup_cancel": None,
        "store": SimpleNamespace(async_delay_save=lambda *_args, **_kw: None),
    }
    hass.data["mobile_app"] = data
    return entry.data


def _load_core_prepare(monkeypatch: Any) -> Any:
    import sys
    import types
    from pathlib import Path

    import homeassistant.components as comps

    ma_dir = Path(comps.__file__).parent / "mobile_app"
    pkg = types.ModuleType("homeassistant.components.mobile_app")
    pkg.__path__ = [str(ma_dir)]
    monkeypatch.setitem(sys.modules, "homeassistant.components.mobile_app", pkg)
    monkeypatch.setitem(sys.modules, "homeassistant.components.mobile_app.live_activity.webhook", types.ModuleType("homeassistant.components.mobile_app.live_activity.webhook"))
    from homeassistant.components.mobile_app.live_activity import prepare_live_activity_remote_push

    return prepare_live_activity_remote_push


async def test_core_live_activity_routing_start_update_end_and_token_cleanup(hass, coord_factory, freezer, monkeypatch) -> None:
    """Exercise HA Core's real prepare_live_activity_remote_push across START -> UPDATE -> END."""
    from homeassistant.util import dt as dt_util

    from custom_components.home_rules.const import NOTIFICATION_TAG_TIMER, ControlMode

    prepare_live_activity_remote_push = _load_core_prepare(monkeypatch)
    registration = _setup_mobile_app(hass)
    routed: list[tuple[str | None, dict[str, Any]]] = []

    async def notify_handler(call) -> None:
        payload, on_success = prepare_live_activity_remote_push(hass, registration, dict(call.data))
        event = payload.get("data", {}).get("event")
        routed.append((event, payload))
        if event == "start":
            hass.data["mobile_app"]["live_activity_tokens"]["wh-1"] = {
                NOTIFICATION_TAG_TIMER: {"token": "act-tok", "expires_at": (dt_util.utcnow() + timedelta(hours=8)).timestamp()}
            }
        if on_success is not None:
            on_success()

    hass.services.async_register("notify", "mobile_app_test", notify_handler)
    coordinator = await coord_factory(climate="cool", generation="0", temperature="25", options=_opts())
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")

    # START routed with start token and silent=False.
    assert [ev for ev, _ in routed] == ["start"]
    assert routed[0][1]["live_activity_token"] == registration["app_data"]["start_live_activity_token"]
    assert routed[0][1]["data"]["silent"] is False

    # Metric-only change within eval_interval is suppressed; after eval_interval updates in-place silently.
    hass.states.async_set("sensor.temperature", "24.5", {"unit_of_measurement": "°C"})
    await coordinator.async_run_evaluation("poll")
    assert len(routed) == 1
    freezer.tick(timedelta(minutes=5))
    await coordinator.async_run_evaluation("poll")
    assert [ev for ev, _ in routed] == ["start", "update"]
    assert routed[-1][1]["live_activity_token"] == hass.data["mobile_app"]["live_activity_tokens"]["wh-1"][NOTIFICATION_TAG_TIMER]["token"]
    assert routed[-1][1]["data"]["silent"] is True

    # Manual stop transitions in-place to Aircon off, then 5-min expiry sends END and drops Core token.
    hass.states.async_set("climate.test", "off")
    await hass.async_block_till_done()
    assert [ev for ev, _ in routed] == ["start", "update", "update"]
    assert routed[-1][1]["title"] == "Aircon off"
    assert "Turned off manually" in routed[-1][1]["message"]
    assert "chronometer" not in routed[-1][1]["data"]
    assert "when" not in routed[-1][1]["data"]

    # Subsequent poll inside 5-min window retains Aircon off without clearing or spamming.
    freezer.tick(timedelta(minutes=2))
    await coordinator.async_run_evaluation("poll")
    assert len(routed) == 3

    # After 5 minutes, expiry timer sends END and Core's on_success removes the token cleanly.
    freezer.tick(timedelta(minutes=4))
    from pytest_homeassistant.common import async_fire_time_changed

    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert [ev for ev, _ in routed] == ["start", "update", "update", "end"]
    assert NOTIFICATION_TAG_TIMER not in hass.data["mobile_app"]["live_activity_tokens"].get("wh-1", {})
    assert coordinator._notifications.live_activity_states == {}


async def test_start_handshake_coalesces_retries_once_and_clears_late_token(hass, coord_factory, freezer) -> None:
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import NOTIFICATION_TAG_TIMER, ControlMode
    from custom_components.home_rules.rules import AirconMode

    _setup_mobile_app(hass)
    calls = async_mock_service(hass, "notify", "mobile_app_test")
    coordinator = await coord_factory(climate="cool", options=_opts())
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    assert len(calls) == 1

    # No token yet: updates and brief candidate gap must not trigger duplicate immediate START.
    home, timer = coordinator._inputs.build()
    freezer.tick(timedelta(seconds=30))
    await coordinator._notifications.sync_live_activity(replace(home, aircon_mode=AirconMode.OFF), None)
    await coordinator._notifications.sync_live_activity(home, timer)
    assert len(calls) == 1

    # After 5 minutes without token, one bounded retry is allowed, then no further duplicate starts.
    freezer.tick(timedelta(minutes=5))
    await coordinator.async_run_evaluation("poll")
    assert len(calls) == 2
    freezer.tick(timedelta(minutes=10))
    await coordinator.async_run_evaluation("poll")
    assert len(calls) == 2

    # Cancelled start before token arrives moves to clearing and immediately clears a late-arriving token.
    await coordinator._notifications.sync_live_activity(replace(home, aircon_mode=AirconMode.OFF), None)
    assert len(calls) == 2
    hass.data["mobile_app"]["live_activity_tokens"]["wh-1"] = {NOTIFICATION_TAG_TIMER: {"token": "late-tok", "expires_at": (dt_util.utcnow() + timedelta(hours=8)).timestamp()}}
    await coordinator._notifications.sync_live_activity(replace(home, aircon_mode=AirconMode.OFF), None)
    assert calls[-1].data["message"] == "clear_notification"


async def test_opaque_target_promotes_after_handshake_and_clears_once(hass, coord_factory, freezer) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import ControlMode

    calls = async_mock_service(hass, "notify", "mobile_app_test")
    coordinator = await coord_factory(climate="cool", generation="0", temperature="25", options=_opts())
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    assert len(calls) == 1

    # After 30s coalesce window, opaque target promotes to active and sends in-place updates.
    hass.states.async_set("sensor.temperature", "26", {"unit_of_measurement": "°C"})
    freezer.tick(timedelta(minutes=5))
    await coordinator.async_run_evaluation("poll")
    assert len(calls) == 2
    assert calls[-1].data["data"]["silent"] is True

    # Clearing removes local state after one clear call (no infinite clear loop).
    hass.states.async_set("climate.test", "off")
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=6))
    await coordinator.async_run_evaluation("poll")
    clears = [c for c in calls if c.data.get("message") == "clear_notification"]
    assert len(clears) == 1
    freezer.tick(timedelta(minutes=10))
    await coordinator.async_run_evaluation("poll")
    assert len([c for c in calls if c.data.get("message") == "clear_notification"]) == 1


async def test_dismissed_shade_survives_intervening_aircon_and_expired_token_restarts_safely(hass, coord_factory, freezer) -> None:
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import NOTIFICATION_TAG_TIMER, ControlMode
    from custom_components.home_rules.notification_controller import ActivityCandidate, LiveActivityState

    _setup_mobile_app(hass, active_key="act-1", expires_at=(dt_util.utcnow() + timedelta(hours=8)).timestamp())
    calls = async_mock_service(hass, "notify", "mobile_app_test")
    coordinator = await coord_factory(climate="cool", options=_opts())
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    service = "notify.mobile_app_test"
    controller = coordinator._notifications
    state = controller.live_activity_states[service]
    assert state.token_seen is True

    # User dismisses active card before token expiry -> episode suppressed.
    hass.data["mobile_app"]["live_activity_tokens"]["wh-1"].pop(NOTIFICATION_TAG_TIMER)
    await coordinator.async_run_evaluation("poll")
    assert state.phase == "dismissed"
    assert state.episode in state.dismissed_episodes
    prev_calls = len(calls)
    await coordinator.async_run_evaluation("poll")
    assert len(calls) == prev_calls

    # Intervening episode carries still-valid dismissed episodes forward.
    controller.live_activity_states[service] = LiveActivityState(phase="dismissed", kind="shade", episode="shade:same", dismissed_episodes=["shade:same"])
    cand = ActivityCandidate("aircon", "aircon:2", controller._payload("Cooling", "Until / solar loss", "24°C", "mdi:air-conditioner", "#03A9F4", 0.8))
    await controller._reconcile_candidate(service, cand, controller._token_info(service), dt_util.utcnow().timestamp())
    assert controller.live_activity_states[service].dismissed_episodes == ["shade:same"]
    assert controller.live_activity_states[service].phase == "starting"

    # Expired token on an active state must re-enter guarded START, never send an unguarded UPDATE.
    controller.live_activity_states[service] = LiveActivityState(
        phase="active", kind="aircon", episode="aircon:2", token_seen=True, token_expires_at=dt_util.utcnow().timestamp() - 10
    )
    calls.clear()
    await controller._reconcile_candidate(service, cand, controller._token_info(service), dt_util.utcnow().timestamp())
    assert len(calls) == 1
    assert calls[0].data["data"]["silent"] is False
    assert controller.live_activity_states[service].phase == "starting"


async def test_manual_comfort_milestone_fires_once_even_across_handshake(hass, coord_factory, freezer) -> None:
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import NOTIFICATION_TAG_TIMER, ControlMode

    _setup_mobile_app(hass)
    calls = async_mock_service(hass, "notify", "mobile_app_test")
    coordinator = await coord_factory(climate="cool", temperature="26", options=_opts())
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    assert calls[0].data["title"] == "Cooling"
    assert calls[0].data["data"]["silent"] is False

    # Comfort crossed while START is still in handshake: milestone stays latched until token arrives.
    hass.states.async_set("sensor.temperature", "24", {"unit_of_measurement": "°C"})
    await coordinator.async_run_evaluation("poll")
    assert len(calls) == 1

    # Token arrives -> single non-silent in-place Comfortable update, then subsequent polls stay silent.
    hass.data["mobile_app"]["live_activity_tokens"]["wh-1"] = {NOTIFICATION_TAG_TIMER: {"token": "tok-1", "expires_at": (dt_util.utcnow() + timedelta(hours=8)).timestamp()}}
    await coordinator.async_run_evaluation("poll")
    assert len(calls) == 2
    assert calls[-1].data["title"] == "Cooling · Comfortable"
    assert calls[-1].data["data"]["notification_icon_color"] == "#4CAF50"
    assert calls[-1].data["data"]["silent"] is False

    hass.states.async_set("sensor.temperature", "23.5", {"unit_of_measurement": "°C"})
    freezer.tick(timedelta(minutes=5))
    await coordinator.async_run_evaluation("poll")
    assert len(calls) == 3
    assert calls[-1].data["data"]["silent"] is True


async def test_pending_countdown_warm_arrival_and_departure_clear(hass, coord_factory, freezer) -> None:
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_fire_time_changed, async_mock_service

    from custom_components.home_rules.const import ControlMode
    from custom_components.home_rules.rules import HomeOutput

    calls = async_mock_service(hass, "notify", "mobile_app_test")
    hass.states.async_set("person.hippo", "not_home")
    coordinator = await coord_factory(generation="0", temperature="26", options=_opts())
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")

    # Pending start renders chronometer countdown.
    coordinator._session.pending_action = HomeOutput.COOL
    coordinator._session.pending_at = dt_util.utcnow().timestamp() + 120
    cands = coordinator._notifications.render_live_activity_candidates(coordinator._inputs.build()[0], None)
    assert cands[0].kind == "pending"
    assert cands[0].payload["data"]["chronometer"] is True
    coordinator._session.clear_pending_action()

    # Person arrives and stays home 1 min -> Warm inside Live Activity with exact idle reason.
    hass.states.async_set("person.hippo", "home")
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert calls[-1].data["title"] == "Warm inside"
    assert calls[-1].data["message"] == "No solar available"

    # Person departs -> Warm inside clears immediately without triggering climate control.
    hass.states.async_set("person.hippo", "not_home")
    await hass.async_block_till_done()
    assert calls[-1].data["message"] == "clear_notification"


async def test_registry_gap_unsupported_and_removed_recipients_and_restart_gap(hass, coord_factory) -> None:
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import ControlMode
    from custom_components.home_rules.coordinator import HomeRulesCoordinator
    from custom_components.home_rules.notification_controller import LiveActivityState

    _setup_mobile_app(hass, service_slug="mobile_app_test", webhook_id="wh-1", start_key="s1", active_key="a1", expires_at=(dt_util.utcnow() + timedelta(hours=8)).timestamp())
    calls = async_mock_service(hass, "notify", "mobile_app_test")
    coordinator = await coord_factory(climate="cool", generation="0", options=_opts())
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")

    # Temporary mobile_app registry gap preserves active recipient instead of clearing.
    saved = hass.data["mobile_app"]
    hass.data["mobile_app"] = {"notify": SimpleNamespace(registered_targets={}), "config_entries": {}, "live_activity_tokens": {}}
    calls.clear()
    await coordinator.async_run_evaluation("poll")
    assert calls == []
    assert "notify.mobile_app_test" in coordinator._notifications.live_activity_states
    hass.data["mobile_app"] = saved

    # Restart after unobserved stop while HA was down must NOT fabricate a 5-min Aircon off completion.
    await coordinator.async_shutdown()
    hass.states.async_set("climate.test", "off")
    restored = HomeRulesCoordinator(hass, coordinator.config_entry)
    try:
        await restored.async_initialize()
        calls.clear()
        await restored.async_run_evaluation("restart")
        assert restored._completed_at is None
        assert calls[-1].data["message"] == "clear_notification"
    finally:
        await restored.async_shutdown()

    # Removed recipient with active token clears and retires once Core drops the token.
    coordinator._notifications.live_activity_states["notify.mobile_app_old"] = LiveActivityState(phase="active", kind="aircon", episode="aircon:1")
    old_calls = async_mock_service(hass, "notify", "mobile_app_old")
    await coordinator.async_run_evaluation("poll")
    assert old_calls[-1].data["message"] == "clear_notification"
    assert "notify.mobile_app_old" not in coordinator._notifications.live_activity_states


async def test_completion_expiry_still_clears_when_non_climate_sensor_invalid(hass, coord_factory, freezer) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import ControlMode

    calls = async_mock_service(hass, "notify", "mobile_app_test")
    coordinator = await coord_factory(climate="cool", generation="0", options=_opts())
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    freezer.tick(timedelta(seconds=35))
    hass.states.async_set("climate.test", "off")
    await hass.async_block_till_done()
    assert calls[-1].data["title"] == "Aircon off"

    # Corrupt non-climate sensor so _inputs.build() raises ValueError, then expire completion timer.
    hass.states.async_set("sensor.temperature", "bad-number", {"unit_of_measurement": "°C"})
    freezer.tick(timedelta(minutes=6))
    await coordinator._notifications._reconcile_after_timer()
    assert calls[-1].data["message"] == "clear_notification"


async def test_completion_expiry_clears_even_when_climate_unavailable(hass, coord_factory, freezer) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import ControlMode

    calls = async_mock_service(hass, "notify", "mobile_app_test")
    coordinator = await coord_factory(climate="cool", generation="0", options=_opts())
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    freezer.tick(timedelta(seconds=35))
    hass.states.async_set("climate.test", "off")
    await hass.async_block_till_done()
    assert calls[-1].data["title"] == "Aircon off"

    hass.states.async_set("climate.test", "unavailable")
    freezer.tick(timedelta(minutes=6))
    await coordinator._notifications._reconcile_after_timer()
    assert calls[-1].data["message"] == "clear_notification"


async def test_failed_end_gives_next_run_fresh_start_budget_and_dedup_tracks_episode(hass, coord_factory, freezer) -> None:
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import NOTIFICATION_TAG_TIMER, ControlMode
    from custom_components.home_rules.notification_controller import LiveActivityState

    _setup_mobile_app(hass)
    calls = async_mock_service(hass, "notify", "mobile_app_test")
    coordinator = await coord_factory(climate="cool", generation="0", temperature="26", options=_opts())
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    service = "notify.mobile_app_test"
    controller = coordinator._notifications

    # Old run spent 2 start attempts, acquired token, then entered clearing and lost token -> next run gets a fresh START.
    controller.live_activity_states[service] = LiveActivityState(
        phase="clearing", kind="aircon", episode="aircon:old", start_attempts=2, token_seen=True, started_at=dt_util.utcnow().timestamp() - 60
    )
    await coordinator.async_run_evaluation("startup")
    assert len(calls) == 1
    assert controller.live_activity_states[service].start_attempts == 1

    # Deduped episode extension (e.g. second warm arrival) updates tracked episode so dismissal suppresses the latest episode.
    hass.states.async_set("climate.test", "off")
    hass.states.async_set("person.hippo", "home")
    await hass.async_block_till_done()
    hass.data["mobile_app"]["live_activity_tokens"]["wh-1"] = {NOTIFICATION_TAG_TIMER: {"token": "act-tok", "expires_at": (dt_util.utcnow() + timedelta(hours=8)).timestamp()}}
    calls.clear()
    coordinator._warm_arrival_expires_at = dt_util.utcnow().timestamp() + 900
    coordinator._warm_arrival_reason = "No solar available"
    controller.live_activity_states[service] = LiveActivityState(
        phase="active", kind="warm_arrival", episode="warm_arrival:old", token_seen=True, token_expires_at=dt_util.utcnow().timestamp() + 3600
    )
    await controller.sync_live_activity(coordinator._inputs.build()[0], None)
    assert len(calls) == 1
    coordinator._warm_arrival_expires_at += 60
    await controller.sync_live_activity(coordinator._inputs.build()[0], None)
    assert len(calls) == 1
    assert controller.live_activity_states[service].episode == f"warm_arrival:{int(coordinator._warm_arrival_expires_at)}"
    hass.data["mobile_app"]["live_activity_tokens"]["wh-1"].pop(NOTIFICATION_TAG_TIMER)
    await controller.sync_live_activity(coordinator._inputs.build()[0], None)
    assert controller.live_activity_states[service].phase == "dismissed"
    assert len(calls) == 1


async def test_interrupted_stop_restart_enforces_cooldown_and_disabled_blocks_queued_stop(hass, coord_factory, freezer) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_AIRCON_TIMER_DURATION, ControlMode
    from custom_components.home_rules.coordinator import HomeRulesCoordinator
    from custom_components.home_rules.rules import HomeOutput

    starts = async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    stops = async_mock_service(hass, "climate", "turn_off")
    coordinator = await coord_factory(climate="cool", generation="6000", temperature="26", options={CONF_AIRCON_TIMER_DURATION: 2})
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    freezer.tick(timedelta(minutes=20))

    # Simulate switching to DISABLED during the pre-turn_off stop_intent save -> turn_off must not run.
    orig_save = coordinator._save_state
    flipped = False

    async def save_and_disable() -> None:
        nonlocal flipped
        await orig_save()
        if not flipped and coordinator._stop_intent is not None:
            flipped = True
            coordinator.control_mode = ControlMode.DISABLED

    coordinator._save_state = save_and_disable
    await coordinator.async_run_evaluation("poll")
    assert stops == []
    assert coordinator._stop_intent is None

    # Now simulate crash after stop_intent saved and climate turned off while HA was restarting -> cooldown must hold.
    coordinator._save_state = orig_save
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    assert coordinator._aircon_run_started_at is not None
    coordinator._stop_intent = {
        "reason": "Timer expired",
        "run_id": coordinator.aircon_run_id(coordinator._aircon_run_started_at),
        "expires_at": coordinator._aircon_run_started_at.timestamp() + 3600,
    }
    await coordinator._save_state()
    await coordinator.async_shutdown()
    hass.states.async_set("climate.test", "off")
    restored = HomeRulesCoordinator(hass, coordinator.config_entry)
    try:
        await restored.async_initialize()
        await restored.async_run_evaluation("restart")
        assert restored.data.adjustment is HomeOutput.NO_CHANGE
        assert starts == []
    finally:
        await restored.async_shutdown()
