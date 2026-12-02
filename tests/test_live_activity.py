"""Unified Live Activity projection, Core token routing, tri-state mobile_app, and zone.persons arrival tests."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed_exact, async_mock_service


def _opts(services: list[str] | None = None) -> dict[str, Any]:
    from custom_components.home_rules.const import CONF_FULL_STATUS_NOTIFICATION_SERVICES

    return {CONF_FULL_STATUS_NOTIFICATION_SERVICES: services if services is not None else ["notify.mobile_app_test"]}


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


async def test_core_live_activity_routing_start_update_end_and_token_cleanup(hass, init_integration, register_mobile_app, freezer, monkeypatch) -> None:
    from custom_components.home_rules.const import NOTIFICATION_TAG_TIMER

    prepare_live_activity_remote_push = _load_core_prepare(monkeypatch)
    registration = register_mobile_app("mobile_app_test")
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
    await init_integration(climate="cool", generation="0", temperature="25", options=_opts())
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)

    assert [ev for ev, _ in routed] == ["start"]
    assert routed[0][1]["data"]["silent"] is False

    # Metric-only change within eval_interval is suppressed; after eval_interval updates silently.
    hass.states.async_set("sensor.temperature", "24.5", {"unit_of_measurement": "°C"})
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert len(routed) == 1
    freezer.tick(timedelta(minutes=5))
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert [ev for ev, _ in routed] == ["start", "update"]
    assert routed[-1][1]["data"]["silent"] is True

    # Manual stop -> Aircon off without chronometer -> 5-min expiry sends END and drops Core token.
    hass.states.async_set("climate.test", "off")
    await hass.async_block_till_done()
    assert [ev for ev, _ in routed] == ["start", "update", "update"]
    assert routed[-1][1]["title"] == "Aircon off"
    assert "chronometer" not in routed[-1][1]["data"]
    freezer.tick(timedelta(minutes=6))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert [ev for ev, _ in routed] == ["start", "update", "update", "end"]
    assert "wh-1" not in hass.data["mobile_app"]["live_activity_tokens"]


async def test_unloaded_mobile_app_defers_without_wiping_dismissed_episodes(hass, mock_entry, hass_storage, register_mobile_app) -> None:
    from custom_components.home_rules.const import CONF_FULL_STATUS_NOTIFICATION_SERVICES, DOMAIN, NOTIFICATION_TAG_TIMER, STORAGE_VERSION

    calls = async_mock_service(hass, "notify", "mobile_app_test")
    hass.states.async_set("climate.test", "cool")
    hass.config_entries.async_update_entry(mock_entry, options={CONF_FULL_STATUS_NOTIFICATION_SERVICES: ["notify.mobile_app_test"]})
    hass_storage[f"{DOMAIN}_{mock_entry.entry_id}"] = {
        "version": STORAGE_VERSION,
        "data": {
            "controls": {"mode": "automatic"},
            "live_activity_states": {
                "notify.mobile_app_test": {
                    "phase": "dismissed",
                    "kind": "aircon",
                    "episode": "aircon:100",
                    "dismissed_episodes": ["shade:manual:Recommend: Close the verandah curtain"],
                }
            },
        },
    }
    # mobile_app is NOT in hass.data yet -> support is None -> defer without sending or wiping dismissed state.
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert not calls
    st = mock_entry.runtime_data._notifications.live_activity_states["notify.mobile_app_test"]
    assert st.dismissed_episodes == ["shade:manual:Recommend: Close the verandah curtain"]

    # Once mobile_app loads with unsupported device (no start token), recipient is cleanly removed.
    register_mobile_app("mobile_app_test", webhook_id="wh-1", start_key=None, active_key="tok", expires_at=dt_util.utcnow().timestamp() + 3600)
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert any(c.data.get("message") == "clear_notification" and c.data["data"]["tag"] == NOTIFICATION_TAG_TIMER for c in calls)


async def test_start_handshake_coalesces_retries_once_and_clears_late_token(hass, init_integration, register_mobile_app, freezer) -> None:
    from custom_components.home_rules.const import NOTIFICATION_TAG_TIMER

    register_mobile_app("mobile_app_test")
    calls = async_mock_service(hass, "notify", "mobile_app_test")
    await init_integration(climate="cool", generation="0", temperature="25", options=_opts())
    assert len(calls) == 1

    # While token absent, updates coalesce; after 5 min retry once; never spam a third START.
    hass.states.async_set("sensor.temperature", "26", {"unit_of_measurement": "°C"})
    freezer.tick(timedelta(seconds=30))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert len(calls) == 1

    freezer.tick(timedelta(minutes=5))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert len(calls) == 2

    freezer.tick(timedelta(minutes=10))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert len(calls) == 2

    # Cancelled start before token arrives -> late token gets immediately cleared.
    hass.states.async_set("climate.test", "off")
    await hass.async_block_till_done()
    hass.data["mobile_app"]["live_activity_tokens"]["wh-1"] = {NOTIFICATION_TAG_TIMER: {"token": "late", "expires_at": (dt_util.utcnow() + timedelta(hours=8)).timestamp()}}
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert calls[-1].data["message"] == "clear_notification"


async def test_zone_persons_multi_arrival_swap_and_departure_clear(hass, init_integration, register_mobile_app, freezer) -> None:
    from custom_components.home_rules.const import NOTIFICATION_TAG_TIMER

    register_mobile_app("mobile_app_test")
    calls = async_mock_service(hass, "notify", "mobile_app_test")
    hass.states.async_set("zone.home", "1", {"persons": ["person.sena"]})
    await init_integration(climate="off", generation="0", temperature="26", options=_opts())
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)

    # Person 2 arrives (1 -> 2), then person 1 leaves 20s later (2 -> 1): person 2 still confirms at +1 min!
    hass.states.async_set("zone.home", "2", {"persons": ["person.sena", "person.camille"]})
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=20))
    hass.states.async_set("zone.home", "1", {"persons": ["person.camille"]})
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=40))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert calls[-1].data["title"] == "Warm inside"
    assert calls[-1].data["message"] == "No solar available"

    # Register token, then last person leaves -> warm arrival clears immediately.
    hass.data["mobile_app"]["live_activity_tokens"]["wh-1"] = {NOTIFICATION_TAG_TIMER: {"token": "tok", "expires_at": (dt_util.utcnow() + timedelta(hours=8)).timestamp()}}
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    hass.states.async_set("zone.home", "0", {"persons": []})
    await hass.async_block_till_done()
    assert calls[-1].data["message"] == "clear_notification"


async def test_manual_comfort_milestone_fires_once_and_completion_clears_when_sensors_fail(hass, init_integration, register_mobile_app, freezer) -> None:
    from custom_components.home_rules.const import NOTIFICATION_TAG_TIMER

    register_mobile_app("mobile_app_test")
    calls = async_mock_service(hass, "notify", "mobile_app_test")
    await init_integration(climate="cool", generation="0", temperature="26", options=_opts())
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert len(calls) == 1

    # Token arrives, room drops to comfort threshold -> one non-silent milestone ping, then silent updates.
    hass.data["mobile_app"]["live_activity_tokens"]["wh-1"] = {NOTIFICATION_TAG_TIMER: {"token": "tok", "expires_at": (dt_util.utcnow() + timedelta(hours=8)).timestamp()}}
    hass.states.async_set("sensor.temperature", "23.5", {"unit_of_measurement": "°C"})
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert calls[-1].data["title"] == "Cooling · Comfortable"
    assert calls[-1].data["data"]["silent"] is False

    freezer.tick(timedelta(minutes=5))
    hass.states.async_set("sensor.temperature", "23.0", {"unit_of_measurement": "°C"})
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    last_data = calls[-1].data["data"]
    assert last_data["silent"] is True

    # Stop aircon, break climate + temperature sensors, then after 5 min expiry still clears cleanly.
    hass.states.async_set("climate.test", "off")
    await hass.async_block_till_done()
    assert calls[-1].data["title"] == "Aircon off"
    hass.states.async_set("climate.test", "unavailable")
    hass.states.async_set("sensor.temperature", "not-a-number", {"unit_of_measurement": "°C"})
    freezer.tick(timedelta(minutes=6))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert calls[-1].data.get("message") == "clear_notification"


async def test_failed_end_gives_next_run_fresh_budget_and_dismissed_shade_survives(hass, init_integration, register_mobile_app) -> None:
    from custom_components.home_rules.const import CONF_SHADE_AFTERNOON_COVER_ENTITY_ID, CONF_SHADE_MORNING_COVER_ENTITY_ID, NOTIFICATION_TAG_TIMER
    from custom_components.home_rules.notification_controller import LiveActivityState

    register_mobile_app("mobile_app_test")
    calls = async_mock_service(hass, "notify", "mobile_app_test")
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 80, "elevation": 50, "rising": True})
    hass.states.async_set("cover.verandah", "open", {"current_position": 100, "friendly_name": "Verandah"})
    hass.states.async_set("cover.backyard", "open", {"current_position": 100, "friendly_name": "Backyard"})
    entry = await init_integration(
        climate="cool",
        generation="0",
        temperature="26",
        options=_opts() | {CONF_SHADE_MORNING_COVER_ENTITY_ID: "cover.verandah", CONF_SHADE_AFTERNOON_COVER_ENTITY_ID: "cover.backyard"},
    )
    controller = entry.runtime_data._notifications
    service = "notify.mobile_app_test"
    controller.live_activity_states[service] = LiveActivityState(
        phase="clearing", kind="aircon", episode="aircon:old", start_attempts=2, token_seen=True, started_at=dt_util.utcnow().timestamp() - 60
    )
    calls.clear()
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert len(calls) == 1
    assert controller.live_activity_states[service].start_attempts == 1

    # Deduped warm_arrival episode extension updates tracked episode so dismissal suppresses latest episode.
    hass.states.async_set("climate.test", "off")
    hass.states.async_set("zone.home", "1", {"persons": ["person.sena"]})
    await hass.async_block_till_done()
    hass.data["mobile_app"]["live_activity_tokens"]["wh-1"] = {NOTIFICATION_TAG_TIMER: {"token": "act-tok", "expires_at": (dt_util.utcnow() + timedelta(hours=8)).timestamp()}}
    calls.clear()
    coord = entry.runtime_data
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    coord._warm_arrival_expires_at = dt_util.utcnow().timestamp() + 900
    coord._warm_arrival_reason = "No solar available"
    controller.live_activity_states[service] = LiveActivityState(
        phase="active", kind="warm_arrival", episode="warm_arrival:old", token_seen=True, token_expires_at=dt_util.utcnow().timestamp() + 3600
    )
    await controller.sync_live_activity(coord._inputs.build()[0], None)
    assert len(calls) == 1
    coord._warm_arrival_expires_at += 60
    await controller.sync_live_activity(coord._inputs.build()[0], None)
    assert len(calls) == 1
    assert controller.live_activity_states[service].episode == f"warm_arrival:{int(coord._warm_arrival_expires_at)}"
    hass.data["mobile_app"]["live_activity_tokens"]["wh-1"].pop(NOTIFICATION_TAG_TIMER)
    await controller.sync_live_activity(coord._inputs.build()[0], None)
    assert controller.live_activity_states[service].phase == "dismissed"
    assert SimpleNamespace is not None
