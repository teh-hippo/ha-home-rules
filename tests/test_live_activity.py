"""Unified Live Activity projection, Core token routing, tri-state mobile_app, and warm-house prompt tests."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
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


async def test_solar_cooling_keeps_same_decision_without_a_second_start(hass, init_integration, virtual_climates, register_mobile_app) -> None:
    from custom_components.home_rules.rules import R_SOLAR_COOL

    register_mobile_app("mobile_app_test")
    calls = async_mock_service(hass, "notify", "mobile_app_test")
    (climate,) = await virtual_climates()
    await init_integration(climate_entity=climate.entity_id, generation="6000", temperature="28", options=_opts())
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    evaluate = {"entity_id": "button.home_rules_evaluate_now"}
    await hass.services.async_call("button", "press", evaluate, blocking=True)
    assert hass.states.get(climate.entity_id).state == "cool"
    decision = hass.states.get("sensor.home_rules_decision")
    assert decision.attributes["reason"] == R_SOLAR_COOL
    assert decision.attributes["overview_heading"] == "Cooling"
    assert decision.attributes["overview_heading_tone"] == "cooling"
    assert decision.attributes["overview_text"] == "Auto"
    assert calls[-1].data["message"] == ""
    sent = len(calls)
    assert sent > 0

    await hass.services.async_call("button", "press", evaluate, blocking=True)
    decision = hass.states.get("sensor.home_rules_decision")
    assert decision.attributes["reason"] == R_SOLAR_COOL
    assert decision.attributes["overview_text"] == "Auto"
    assert hass.states.get("sensor.home_rules_action").state == "no_change"
    assert len(calls) == sent


@pytest.mark.parametrize("mode", ["cool", "dry"])
@pytest.mark.parametrize("maintain", [False, True])
@pytest.mark.parametrize("policy", ["solar_only", "allow_battery_grid"])
async def test_automatic_activity_omits_stop_conditions_but_keeps_shade(hass, init_integration, mode: str, maintain: bool, policy: str) -> None:
    from custom_components.home_rules.const import PowerPolicy
    from custom_components.home_rules.rules import AirconMode

    entry = await init_integration()
    coord = entry.runtime_data
    coord.stop_at_comfort_temperature = not maintain
    coord.power_policy = PowerPolicy(policy)
    home = replace(coord._read_evaluation_inputs(dt_util.utcnow()), aircon_mode=AirconMode(mode))
    with patch.object(coord._shade, "recommendation", return_value="Recommend: Close curtain"):
        candidate = coord._notifications.render_live_activity_candidates(home, None)[0]
    assert candidate.payload["title"] == ("Cooling" if mode == "cool" else "Drying")
    assert candidate.payload["message"] == "Recommend: Close curtain"


async def test_curtain_glyph_change_updates_immediately(hass, init_integration) -> None:
    from copy import deepcopy

    from custom_components.home_rules.notification_controller import ActivityCandidate, LiveActivityState

    entry = await init_integration()
    notifications = entry.runtime_data._notifications
    home = entry.runtime_data._read_evaluation_inputs(dt_util.utcnow())
    payload = notifications._payload("Battery wait", "wait", notifications.metrics_text(home, curtains=True), "mdi:x", "#000", 0.8)
    now = dt_util.utcnow().timestamp()
    state = LiveActivityState(phase="active", kind="warm_prompt", episode="warm_prompt", attempted_payload=payload, last_attempted_at=now)
    cleared = deepcopy(payload)
    cleared["data"]["critical_text"] = notifications.metrics_text(home)
    with patch.object(notifications, "send", return_value=True) as send:
        await notifications._update_candidate("notify.mobile_app_test", state, ActivityCandidate("warm_prompt", "warm_prompt", cleared), now + 1)
    send.assert_awaited_once()
    assert not state.attempted_payload["data"]["critical_text"].startswith("🪟")


async def test_running_activity_and_decision_share_battery_status(hass, init_integration, virtual_climates, register_mobile_app, freezer) -> None:
    from custom_components.home_rules.const import CONF_BATTERY_FULL_TIME_ENTITY_ID, CONF_BATTERY_POWER_ENTITY_ID, CONF_BATTERY_RUNTIME_ENTITY_ID

    register_mobile_app("mobile_app_test", active_key="tok", expires_at=(dt_util.utcnow() + timedelta(hours=8)).timestamp())
    calls = async_mock_service(hass, "notify", "mobile_app_test")
    (climate,) = await virtual_climates()
    hass.states.async_set("sensor.battery_power", "-1876", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.battery_runtime", "0", {"unit_of_measurement": "min", "device_class": "duration"})
    full_at = (dt_util.utcnow() + timedelta(minutes=22)).isoformat()
    hass.states.async_set("sensor.battery_full_time", full_at, {"device_class": "timestamp", "reaches_full": True})
    options = {
        **_opts(),
        CONF_BATTERY_POWER_ENTITY_ID: "sensor.battery_power",
        CONF_BATTERY_RUNTIME_ENTITY_ID: "sensor.battery_runtime",
        CONF_BATTERY_FULL_TIME_ENTITY_ID: "sensor.battery_full_time",
    }
    await init_integration(climate_entity=climate.entity_id, generation="6000", temperature="28", options=options)
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    evaluate = {"entity_id": "button.home_rules_evaluate_now"}
    await hass.services.async_call("button", "press", evaluate, blocking=True)
    decision = hass.states.get("sensor.home_rules_decision").attributes
    assert calls[-1].data["message"] == decision["battery_status"] == "1.9 kW in · ~25m to full"
    assert (decision["battery_flow"], decision["battery_power_kw"], decision["battery_estimate_minutes"]) == ("charging", 1.88, 22)

    sent = len(calls)
    hass.states.async_set("sensor.battery_power", "-1700", {"unit_of_measurement": "W"})
    await hass.services.async_call("button", "press", evaluate, blocking=True)
    assert len(calls) == sent

    for watts, runtime, flow, kw, minutes, status in (
        ("100", "0", "idle", 0.1, None, "Battery idle"),
        ("1600", "830", "discharging", 1.6, 830, "1.6 kW out · ~13h 50m left"),
        ("1600", "0", "discharging", 1.6, None, "1.6 kW out"),
        ("unavailable", "0", "unknown", None, None, ""),
    ):
        freezer.tick(timedelta(minutes=4))
        hass.states.async_set("sensor.battery_power", watts, {"unit_of_measurement": "W"})
        hass.states.async_set("sensor.battery_runtime", runtime, {"unit_of_measurement": "min", "device_class": "duration"})
        await hass.services.async_call("button", "press", evaluate, blocking=True)
        decision = hass.states.get("sensor.home_rules_decision").attributes
        assert calls[-1].data["message"] == decision["battery_status"] == status
        assert (decision["battery_flow"], decision["battery_power_kw"], decision["battery_estimate_minutes"]) == (flow, kw, minutes)


async def test_override_takes_over_auto_and_ends_at_ideal_even_with_maintain(hass, init_integration, virtual_climates, register_mobile_app, freezer) -> None:
    from custom_components.home_rules.const import CONF_BATTERY_SOC_ENTITY_ID, NOTIFICATION_TAG_TIMER

    register_mobile_app("mobile_app_test", active_key="tok", expires_at=(dt_util.utcnow() + timedelta(hours=8)).timestamp())
    calls = async_mock_service(hass, "notify", "mobile_app_test")
    (climate,) = await virtual_climates()
    hass.states.async_set("sensor.battery_soc", "97", {"unit_of_measurement": "%"})
    await init_integration(climate_entity=climate.entity_id, temperature="28", options={**_opts(), CONF_BATTERY_SOC_ENTITY_ID: "sensor.battery_soc"})
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_at_cooling_target", "option": "maintain"}, blocking=True)
    evaluate = {"entity_id": "button.home_rules_evaluate_now"}
    await hass.services.async_call("button", "press", evaluate, blocking=True)
    assert hass.states.get("sensor.home_rules_mode").state == "cool"
    assert calls[-1].data["title"] == "Cooling"
    metrics = calls[-1].data["data"]["critical_text"]
    assert "28°C" in metrics and "97%" in metrics

    freezer.tick(timedelta(minutes=2))
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_override"}, blocking=True)
    assert hass.states.get("sensor.home_rules_mode").state == "override"
    assert hass.states.get("binary_sensor.home_rules_auto_mode").state == "off"
    payload = calls[-1].data
    assert payload["title"] == "Override"
    assert payload["data"]["tag"] == NOTIFICATION_TAG_TIMER
    assert payload["data"]["silent"] is True
    assert payload["data"]["notification_icon_color"] == "#F44336"
    assert payload["data"]["critical_text"] == metrics
    assert payload["data"]["chronometer"] is True
    assert payload["data"]["progress"] == 0
    assert payload["data"]["progress_max"] == 14400
    assert payload["data"]["progress_bar_direction"] == "decreasing"
    deadline = payload["data"]["when"]

    sent = len(calls)
    freezer.tick(timedelta(minutes=1))
    await hass.services.async_call("button", "press", evaluate, blocking=True)
    assert len(calls) == sent

    freezer.tick(timedelta(minutes=29))
    await hass.services.async_call("button", "press", evaluate, blocking=True)
    updated = calls[-1].data["data"]
    assert (updated["progress"], updated["progress_max"], updated["when"]) == (1800, 14400, deadline)

    hass.states.async_set("sensor.temperature", "22", {"unit_of_measurement": "°C"})
    await hass.services.async_call("button", "press", evaluate, blocking=True)
    assert hass.states.get(climate.entity_id).state == "off"
    assert hass.states.get("sensor.home_rules_mode").state == "off"
    assert calls[-1].data["title"] == "Aircon off"
    assert "Cooling target reached" in calls[-1].data["message"]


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


async def test_warm_prompt_while_home_blocked_url_arrival_and_departure_clear(hass, init_integration, register_mobile_app, freezer) -> None:
    from custom_components.home_rules.const import NOTIFICATION_TAG_TIMER, NOTIFICATION_URL_AIRCON

    register_mobile_app("mobile_app_test")
    calls = async_mock_service(hass, "notify", "mobile_app_test")
    hass.states.async_set("zone.home", "0", {"persons": []})
    entry = await init_integration(climate="off", generation="0", temperature="25", options=_opts())
    assert not calls  # Monitor mode + away -> no warm prompt.

    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert not calls  # Away -> no warm prompt.

    # Someone arrives home, but the warm threshold has not yet been exceeded.
    hass.states.async_set("zone.home", "1", {"persons": ["person.sena"]})
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert not calls
    hass.states.async_set("sensor.temperature", "25.1", {"unit_of_measurement": "°C"})
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert calls[-1].data["title"] == "Warm inside"
    assert calls[-1].data["message"] == "Turn on aircon for 1 hr · No solar available"
    assert calls[-1].data["data"]["url"] == NOTIFICATION_URL_AIRCON

    # Register active token; dropping to the warm threshold clears the prompt.
    hass.data["mobile_app"]["live_activity_tokens"]["wh-1"] = {NOTIFICATION_TAG_TIMER: {"token": "tok", "expires_at": (dt_util.utcnow() + timedelta(hours=8)).timestamp()}}
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    hass.states.async_set("sensor.temperature", "25.0", {"unit_of_measurement": "°C"})
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert calls[-1].data["message"] == "clear_notification"
    hass.data["mobile_app"]["live_activity_tokens"]["wh-1"].pop(NOTIFICATION_TAG_TIMER)

    hass.states.async_set("sensor.temperature", "25.5", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.generation", "2000", {"unit_of_measurement": "W"})
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert calls[-1].data["message"] == "Turn on aircon for 1 hr · Insufficient solar"

    await hass.services.async_call("number", "set_value", {"entity_id": "number.home_rules_warm_temperature", "value": 26}, blocking=True)
    hass.data["mobile_app"]["live_activity_tokens"]["wh-1"] = {NOTIFICATION_TAG_TIMER: {"token": "tok-custom", "expires_at": (dt_util.utcnow() + timedelta(hours=8)).timestamp()}}
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert calls[-1].data["message"] == "clear_notification"
    hass.data["mobile_app"]["live_activity_tokens"]["wh-1"].pop(NOTIFICATION_TAG_TIMER)
    hass.states.async_set("sensor.temperature", "26.1", {"unit_of_measurement": "°C"})
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert calls[-1].data["title"] == "Warm inside"

    # When rules permit cooling (even if waiting on reactivate delay), pending Cool replaces warm_prompt.
    hass.data["mobile_app"]["live_activity_tokens"]["wh-1"] = {NOTIFICATION_TAG_TIMER: {"token": "tok2", "expires_at": (dt_util.utcnow() + timedelta(hours=8)).timestamp()}}
    coord = entry.runtime_data
    hass.states.async_set("sensor.generation", "6000", {"unit_of_measurement": "W"})
    freezer.tick(timedelta(minutes=11))
    coord._session.reactivate_at = dt_util.utcnow().timestamp() + 600
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert calls[-1].data["title"] == "Cool pending"
    assert "url" not in calls[-1].data["data"]
    plan = hass.states.get("sensor.home_rules_next_action")
    assert plan.state == "cool"
    assert plan.attributes["reason"] == "Solar above cool threshold"
    scheduled_at = dt_util.parse_datetime(plan.attributes["scheduled_at"])
    assert scheduled_at is not None
    assert int(scheduled_at.timestamp()) == calls[-1].data["data"]["when"]

    # Back to blocked -> warm_prompt; last person leaves -> clears immediately.
    coord._session.reactivate_at = 0
    hass.states.async_set("sensor.generation", "0", {"unit_of_measurement": "W"})
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert calls[-1].data["title"] == "Warm inside"
    plan = hass.states.get("sensor.home_rules_next_action")
    assert plan.state == "none"
    assert "scheduled_at" not in plan.attributes
    hass.states.async_set("zone.home", "0", {"persons": []})
    await hass.async_block_till_done()
    assert calls[-1].data["message"] == "clear_notification"


async def test_timer_keeps_yellow_title_draining_progress_and_completion_clears_when_sensors_fail(hass, init_integration, register_mobile_app, freezer) -> None:
    from custom_components.home_rules.const import (
        CONF_SHADE_AFTERNOON_COVER_ENTITY_ID,
        CONF_SHADE_MORNING_COVER_ENTITY_ID,
        NOTIFICATION_TAG_TIMER,
    )

    register_mobile_app("mobile_app_test")
    calls = async_mock_service(hass, "notify", "mobile_app_test")
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 80, "elevation": 50, "rising": True})
    hass.states.async_set("cover.verandah", "open", {"current_position": 100, "friendly_name": "Verandah"})
    hass.states.async_set("cover.backyard", "open", {"current_position": 100, "friendly_name": "Backyard"})
    hass.states.async_set("zone.home", "1")
    entry = await init_integration(
        climate="cool",
        generation="0",
        temperature="26",
        options=_opts()
        | {
            CONF_SHADE_MORNING_COVER_ENTITY_ID: "cover.verandah",
            CONF_SHADE_AFTERNOON_COVER_ENTITY_ID: "cover.backyard",
        },
    )
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    entry.runtime_data._shade.manual_overrides["cover.verandah"] = "morning"
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.home_rules_automatic_sun_shading"}, blocking=True)
    hass.data["mobile_app"]["live_activity_tokens"]["wh-1"] = {NOTIFICATION_TAG_TIMER: {"token": "tok", "expires_at": (dt_util.utcnow() + timedelta(hours=8)).timestamp()}}
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert calls[-1].data["title"] == "Timer"
    assert calls[-1].data["data"]["notification_icon"] == "mdi:air-conditioner"
    assert calls[-1].data["data"]["notification_icon_color"] == "#F9A825"
    assert calls[-1].data["data"]["progress"] == 0
    assert calls[-1].data["data"]["progress_max"] == 3600
    assert calls[-1].data["data"]["progress_bar_direction"] == "decreasing"
    assert "Recommend: Close the verandah curtain" in calls[-1].data["message"]
    assert calls[-1].data["data"]["critical_text"] == "🪟 26°C · unknown"

    # Room cools below comfort threshold -> stays 'Timer' in yellow, silent metric/progress update after interval.
    freezer.tick(timedelta(minutes=15))
    hass.states.async_set("sensor.temperature", "23.0", {"unit_of_measurement": "°C"})
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    last_call = calls[-1].data
    assert last_call["title"] == "Timer"
    assert last_call["data"]["notification_icon_color"] == "#F9A825"
    assert last_call["data"]["silent"] is True
    assert (last_call["data"]["progress"], last_call["data"]["progress_max"]) == (900, 3600)
    assert last_call["data"]["critical_text"] == "🪟 23°C · unknown"

    hass.states.async_set("cover.verandah", "closed", {"current_position": 0, "friendly_name": "Verandah"})
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert calls[-1].data["data"]["critical_text"] == "23°C · unknown"

    # Stop aircon, break climate + temperature sensors, then after 5 min expiry still clears cleanly.
    hass.states.async_set("climate.test", "off")
    await hass.async_block_till_done()
    assert calls[-1].data["title"] == "Aircon off"
    assert calls[-1].data["message"].endswith(" · Comfortable")
    assert hass.states.get("sensor.home_rules_comfort").state == "comfortable"
    hass.states.async_set("climate.test", "unavailable")
    hass.states.async_set("sensor.temperature", "not-a-number", {"unit_of_measurement": "°C"})
    freezer.tick(timedelta(minutes=6))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert calls[-1].data.get("message") == "clear_notification"


async def test_failed_end_gives_next_run_fresh_budget_and_warm_prompt_dismissal(hass, init_integration, register_mobile_app) -> None:
    from custom_components.home_rules.const import (
        CONF_AIRCON_TIMER_DURATION,
        CONF_SHADE_AFTERNOON_COVER_ENTITY_ID,
        CONF_SHADE_MORNING_COVER_ENTITY_ID,
        NOTIFICATION_TAG_TIMER,
    )
    from custom_components.home_rules.notification_controller import LiveActivityState

    register_mobile_app("mobile_app_test")
    calls = async_mock_service(hass, "notify", "mobile_app_test")
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 80, "elevation": 50, "rising": True})
    hass.states.async_set("cover.verandah", "open", {"current_position": 100, "friendly_name": "Verandah"})
    hass.states.async_set("cover.backyard", "open", {"current_position": 100, "friendly_name": "Backyard"})
    hass.states.async_set("zone.home", "1", {"persons": ["person.sena"]})
    entry = await init_integration(
        climate="cool",
        generation="2000",
        temperature="26",
        options=_opts()
        | {
            CONF_AIRCON_TIMER_DURATION: 45,
            CONF_SHADE_MORNING_COVER_ENTITY_ID: "cover.verandah",
            CONF_SHADE_AFTERNOON_COVER_ENTITY_ID: "cover.backyard",
        },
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

    # Dismissing warm_prompt stays suppressed even if blocked reason changes, and resets once no longer warm.
    hass.states.async_set("climate.test", "off")
    hass.states.async_set("zone.home", "1", {"persons": ["person.sena"]})
    await hass.async_block_till_done()
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    entry.runtime_data._completed_at = None
    controller.live_activity_states.pop(service, None)
    calls.clear()
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert calls[-1].data["message"] == "Turn on aircon for 45 min · Insufficient solar"

    hass.data["mobile_app"]["live_activity_tokens"]["wh-1"] = {NOTIFICATION_TAG_TIMER: {"token": "act-tok", "expires_at": (dt_util.utcnow() + timedelta(hours=8)).timestamp()}}
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    hass.data["mobile_app"]["live_activity_tokens"]["wh-1"].pop(NOTIFICATION_TAG_TIMER)
    calls.clear()
    hass.states.async_set("sensor.generation", "0", {"unit_of_measurement": "W"})
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert controller.live_activity_states[service].phase == "dismissed"
    assert not calls

    hass.states.async_set("sensor.temperature", "23.5", {"unit_of_measurement": "°C"})
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    hass.states.async_set("sensor.temperature", "25.5", {"unit_of_measurement": "°C"})
    await hass.services.async_call("button", "press", {"entity_id": "button.home_rules_evaluate_now"}, blocking=True)
    assert calls[-1].data["message"] == "Turn on aircon for 45 min · No solar available"
    assert SimpleNamespace is not None
