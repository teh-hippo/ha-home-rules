"""Solar shading rules, Matter bounce, hold light, and restore tests."""

from __future__ import annotations

from datetime import time, timedelta
from zoneinfo import ZoneInfo

import pytest
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed_exact, async_mock_service

from custom_components.home_rules.shade_rules import ShadeInput, ShadePhase, shade


def _input(**overrides: object) -> ShadeInput:
    values = {
        "enabled": True,
        "sun_above_horizon": True,
        "sun_rising": True,
        "sun_azimuth": 120.0,
        "sun_elevation": 50.0,
        "morning_azimuth": 87.0,
        "afternoon_azimuth": 315.0,
        "evening_azimuth": 264.55,
        "minimum_morning_elevation": 20.0,
        "now": 1000.0,
        "overlap_minutes": 30.0,
    }
    values.update(overrides)
    return ShadeInput(**values)


@pytest.mark.parametrize(
    ("overrides", "expected_phase", "expected_pos"),
    [
        ({"enabled": False}, ShadePhase.DISABLED, (None, None)),
        ({"sun_azimuth": None}, ShadePhase.UNAVAILABLE, (None, None)),
        ({"sun_above_horizon": False}, ShadePhase.NIGHT, (None, None)),
        ({"sun_azimuth": 100, "sun_rising": True}, ShadePhase.OPEN, (None, None)),
        ({"sun_azimuth": 80, "sun_elevation": 10, "sun_rising": True}, ShadePhase.OPEN, (None, None)),
        ({"sun_azimuth": 87, "sun_rising": True}, ShadePhase.MORNING, (0, None)),
        # Southern Hemisphere solar-noon azimuth wrap: rising flips False near 0°/360°.
        ({"sun_azimuth": 0.03, "sun_rising": False}, ShadePhase.MORNING, (0, None)),
        ({"sun_azimuth": 5.0, "sun_rising": False}, ShadePhase.MORNING, (0, None)),
        ({"sun_azimuth": 359.5, "sun_rising": False}, ShadePhase.MORNING, (0, None)),
        ({"sun_azimuth": 315.0, "sun_rising": False, "afternoon_overlap_started_at": 900}, ShadePhase.AFTERNOON_OVERLAP, (0, 0)),
        ({"sun_azimuth": 310.0, "sun_rising": False, "afternoon_overlap_started_at": -900}, ShadePhase.AFTERNOON, (100, 0)),
        ({"sun_azimuth": 264.55, "sun_rising": False, "afternoon_overlap_started_at": -900}, ShadePhase.EVENING, (None, None)),
        ({"sun_azimuth": 87, "sun_rising": True, "temperature_target": "morning", "temperature": 23.5}, ShadePhase.MORNING, (None, None)),
        ({"sun_azimuth": 87, "sun_rising": True, "temperature_target": "morning", "temperature": 24.0}, ShadePhase.MORNING, (0, None)),
        (
            {"sun_azimuth": 87, "sun_rising": True, "temperature_target": "morning", "temperature": 23.0, "morning_heat_demand": True},
            ShadePhase.MORNING,
            (0, None),
        ),
        (
            {"sun_azimuth": 87, "sun_rising": True, "temperature_target": "morning", "temperature": 22.5, "morning_heat_demand": True},
            ShadePhase.MORNING,
            (None, None),
        ),
        (
            {"sun_azimuth": 87, "sun_rising": True, "temperature_target": "morning", "temperature": None, "morning_heat_demand": True},
            ShadePhase.MORNING,
            (0, None),
        ),
        (
            {"sun_azimuth": 315.0, "sun_rising": False, "afternoon_overlap_started_at": 900, "temperature_target": "afternoon", "temperature": 22.0},
            ShadePhase.AFTERNOON_OVERLAP,
            (0, None),
        ),
    ],
)
def test_shade_pure_rules(overrides: dict, expected_phase: ShadePhase, expected_pos: tuple[int | None, int | None]) -> None:
    result = shade(_input(**overrides))
    assert result.phase is expected_phase
    assert (result.morning_position, result.afternoon_position) == expected_pos


def _shade_options(**overrides: str) -> dict:
    from custom_components.home_rules.const import CONF_SHADE_AFTERNOON_COVER_ENTITY_ID, CONF_SHADE_MORNING_COVER_ENTITY_ID, CONF_SHADE_ROOM_IN_USE_ENTITY_ID

    return {
        CONF_SHADE_MORNING_COVER_ENTITY_ID: "cover.verandah",
        CONF_SHADE_AFTERNOON_COVER_ENTITY_ID: "cover.backyard",
        CONF_SHADE_ROOM_IN_USE_ENTITY_ID: "light.dream_tv",
        **overrides,
    }


def _set_shade_states(hass, *, azimuth: float = 80, rising: bool = True, shade_hold: str = "off", occupancy: str = "1") -> None:
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": azimuth, "elevation": 50, "rising": rising})
    hass.states.async_set("cover.verandah", "open", {"current_position": 100, "friendly_name": "Verandah"})
    hass.states.async_set("cover.backyard", "open", {"current_position": 100, "friendly_name": "Backyard"})
    hass.states.async_set("light.dream_tv", shade_hold)
    hass.states.async_set("zone.home", occupancy)


async def test_morning_afternoon_overlap_and_shade_hold_light(hass, init_integration, virtual_covers, freezer) -> None:
    from custom_components.home_rules.const import ControlMode

    await virtual_covers("Verandah", "Backyard")
    _set_shade_states(hass, azimuth=80, rising=True, shade_hold="on")
    entry = await init_integration(options=_shade_options())
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": ControlMode.AUTOMATIC.value}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.home_rules_automatic_sun_shading"}, blocking=True)

    # An active Dream TV light defers closing without latching manual override.
    assert hass.states.get("sensor.home_rules_shade_phase").state == "deferred"
    assert hass.states.get("cover.verandah").attributes["current_position"] == 100

    # Only a confirmed off state allows closing immediately.
    hass.states.async_set("light.dream_tv", "off")
    await hass.async_block_till_done()
    assert hass.states.get("sensor.home_rules_shade_phase").state == "morning"
    assert hass.states.get("cover.verandah").attributes["current_position"] == 0
    assert hass.states.get("cover.backyard").attributes["current_position"] == 100

    # Turning the TV light on later does not undo a curtain Home Rules already closed.
    hass.states.async_set("light.dream_tv", "on")
    await hass.async_block_till_done()
    assert hass.states.get("sensor.home_rules_shade_phase").state == "deferred"
    assert hass.states.get("cover.verandah").attributes["current_position"] == 0
    hass.states.async_set("light.dream_tv", "off")
    await hass.async_block_till_done()

    # Afternoon overlap closes both, then after overlap_minutes opens verandah.
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 315, "elevation": 40, "rising": False})
    await hass.async_block_till_done()
    assert hass.states.get("sensor.home_rules_shade_phase").state == "afternoon_overlap"
    assert hass.states.get("cover.backyard").attributes["current_position"] == 0

    freezer.tick(timedelta(minutes=31))
    await hass.services.async_call("home_rules", "apply_shade", blocking=True)
    assert hass.states.get("sensor.home_rules_shade_phase").state == "afternoon"
    assert hass.states.get("cover.verandah").attributes["current_position"] == 100
    assert hass.states.get("cover.backyard").attributes["current_position"] == 0

    # Evening crossing restores only Home Rules-owned closed cover (backyard).
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 260, "elevation": 15, "rising": False})
    await hass.async_block_till_done()
    assert hass.states.get("sensor.home_rules_shade_phase").state == "evening"
    assert hass.states.get("cover.backyard").attributes["current_position"] == 100
    assert entry.runtime_data._shade.owned_closed_entities == []


async def test_unavailable_shade_hold_light_defers_closing(hass, init_integration, virtual_covers) -> None:
    await virtual_covers("Verandah", "Backyard")
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 80, "elevation": 50, "rising": True})
    hass.states.async_set("light.dream_tv", STATE_UNAVAILABLE)
    await init_integration(options=_shade_options())
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.home_rules_automatic_sun_shading"}, blocking=True)
    assert hass.states.get("sensor.home_rules_shade_phase").state == "deferred"
    assert hass.states.get("cover.verandah").attributes["current_position"] == 100

    hass.states.async_set("light.dream_tv", "off")
    await hass.async_block_till_done()
    assert hass.states.get("sensor.home_rules_shade_phase").state == "morning"
    assert hass.states.get("cover.verandah").attributes["current_position"] == 0


async def test_evening_restore_prompt_waits_for_hold_light_off_and_resets_timer_on_reactivation(hass, init_integration, register_mobile_app, freezer) -> None:
    from custom_components.home_rules.const import CONF_FULL_STATUS_NOTIFICATION_SERVICES

    register_mobile_app("mobile_app_test")
    notify_calls = async_mock_service(hass, "notify", "mobile_app_test")
    cover_calls = async_mock_service(hass, "cover", "set_cover_position")
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 300, "elevation": 40, "rising": False})
    hass.states.async_set("cover.verandah", "open", {"current_position": 100, "friendly_name": "Verandah"})
    hass.states.async_set("cover.backyard", "closed", {"current_position": 0, "friendly_name": "Backyard"})
    hass.states.async_set("light.dream_tv", "on")
    hass.states.async_set("zone.home", "1")
    entry = await init_integration(options=_shade_options() | {CONF_FULL_STATUS_NOTIFICATION_SERVICES: ["notify.mobile_app_test"]})
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.home_rules_automatic_sun_shading"}, blocking=True)
    notify_calls.clear()
    cover_calls.clear()

    # Cross into evening while the hold light is on: no open, no prompt, timer not started yet.
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 250, "elevation": 15, "rising": False})
    await hass.async_block_till_done()
    assert not cover_calls
    assert not notify_calls
    assert entry.runtime_data._shade.recommendation() is None
    assert entry.runtime_data._shade.restore_prompt_expires_at == 0.0

    # Even 20 minutes later while still on, prompt stays armed (not expired).
    freezer.tick(timedelta(minutes=20))
    await hass.services.async_call("home_rules", "apply_shade", blocking=True)
    assert entry.runtime_data._shade.recommendation() is None
    assert entry.runtime_data._shade.restore_prompt_transition is not None

    # Hold light turns off -> starts a fresh 15-minute prompt to open Backyard (never opens automatically).
    hass.states.async_set("light.dream_tv", "off")
    await hass.async_block_till_done()
    assert not cover_calls
    assert entry.runtime_data._shade.recommendation() == "Recommend: Open Backyard"
    assert any("Recommend: Open Backyard" in call.data.get("message", "") for call in notify_calls)
    first_expiry = entry.runtime_data._shade.restore_prompt_expires_at

    # 10 minutes into the prompt, hold light turns on -> prompt suppressed and timer resets.
    freezer.tick(timedelta(minutes=10))
    hass.states.async_set("light.dream_tv", "on")
    await hass.async_block_till_done()
    assert entry.runtime_data._shade.recommendation() is None
    assert entry.runtime_data._shade.restore_prompt_expires_at == 0.0

    # 10 minutes later the hold light turns off -> gets a brand-new 15-minute timer past first_expiry.
    freezer.tick(timedelta(minutes=10))
    hass.states.async_set("light.dream_tv", "off")
    await hass.async_block_till_done()
    assert entry.runtime_data._shade.recommendation() == "Recommend: Open Backyard"
    assert entry.runtime_data._shade.restore_prompt_expires_at > first_expiry + 600

    # After 15 continuous minutes off, prompt expires cleanly.
    freezer.tick(timedelta(minutes=15))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert entry.runtime_data._shade.recommendation() is None
    assert entry.runtime_data._shade.restore_prompt_transition is None


async def test_restart_with_hold_light_does_not_latch_false_manual_override(hass, init_integration, virtual_covers) -> None:
    await virtual_covers("Verandah", "Backyard")
    _set_shade_states(hass, azimuth=300, rising=False, shade_hold="on")
    entry = await init_integration(options=_shade_options())
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.home_rules_automatic_sun_shading"}, blocking=True)
    assert hass.states.get("sensor.home_rules_shade_phase").state == "deferred"

    # Reload with the hold light on and curtain open -> stays deferred, NEVER latches manual.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.home_rules_shade_phase").state == "deferred"

    hass.states.async_set("light.dream_tv", "off")
    await hass.async_block_till_done()
    assert hass.states.get("cover.backyard").attributes["current_position"] == 0


async def test_matter_cover_bounce_ignored_while_external_command_and_stationary_move_latch_manual(hass, init_integration) -> None:
    calls = async_mock_service(hass, "cover", "set_cover_position")
    _set_shade_states(hass, azimuth=80, rising=True, shade_hold="off")
    entry = await init_integration(options=_shade_options())
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.home_rules_automatic_sun_shading"}, blocking=True)
    assert len(calls) == 1
    assert calls[0].data == {"entity_id": "cover.verandah", "position": 0}

    # Matter motor reports closing -> spurious open (unattributed bounce) -> closed (contextless).
    hass.states.async_set("cover.verandah", "closing", {"current_position": 50})
    await hass.async_block_till_done()
    hass.states.async_set("cover.verandah", "open", {"current_position": 100})
    await hass.async_block_till_done()
    assert entry.runtime_data._shade.manual_overrides == {}
    hass.states.async_set("cover.verandah", "closed", {"current_position": 0})
    await hass.async_block_till_done()
    assert entry.runtime_data._shade.manual_overrides == {}
    assert "cover.verandah" in entry.runtime_data._shade.owned_closed_entities

    # Stationary manual reopen (or user-attributed command) latches manual override.
    hass.states.async_set("cover.verandah", "open", {"current_position": 100}, context=Context(user_id="user-1"))
    await hass.async_block_till_done()
    assert hass.states.get("sensor.home_rules_shade_phase").state == "manual"
    assert entry.runtime_data._shade.stored_state()["manual_overrides"] == {"cover.verandah": "morning"}
    assert len(calls) == 1


async def test_matter_cover_settled_hardware_reversal_latches_manual_override(hass, init_integration, freezer) -> None:
    calls = async_mock_service(hass, "cover", "set_cover_position")
    _set_shade_states(hass, azimuth=80, rising=True, shade_hold="off")
    entry = await init_integration(options=_shade_options())
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.home_rules_automatic_sun_shading"}, blocking=True)
    assert len(calls) == 1

    # Hardware tug reverses back to open and stays open past 5s settle -> latches manual instead of re-closing.
    hass.states.async_set("cover.verandah", "closing", {"current_position": 50})
    await hass.async_block_till_done()
    hass.states.async_set("cover.verandah", "open", {"current_position": 100})
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=6))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get("sensor.home_rules_shade_phase").state == "manual"
    assert entry.runtime_data._shade.stored_state()["manual_overrides"] == {"cover.verandah": "morning"}
    assert len(calls) == 1


async def test_apply_shade_works_when_climate_unavailable_and_raises_on_cover_error(hass, init_integration) -> None:
    async def _fail(call) -> None:
        raise HomeAssistantError("cover offline")

    hass.services.async_register("cover", "set_cover_position", _fail)
    _set_shade_states(hass, azimuth=80, rising=True, shade_hold="off")
    await init_integration(options=_shade_options())
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    hass.states.async_set("climate.test", STATE_UNAVAILABLE)
    with pytest.raises(HomeAssistantError, match="cover offline"):
        await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.home_rules_automatic_sun_shading"}, blocking=True)
    with pytest.raises(HomeAssistantError, match="cover offline"):
        await hass.services.async_call("home_rules", "apply_shade", blocking=True)


async def test_evening_restore_manual_block_and_arc_edit_baseline_reset(hass, init_integration, register_mobile_app) -> None:
    from custom_components.home_rules.const import CONF_FULL_STATUS_NOTIFICATION_SERVICES

    cover_calls = async_mock_service(hass, "cover", "set_cover_position")
    notify_calls = async_mock_service(hass, "notify", "mobile_app_test")
    register_mobile_app("mobile_app_test")
    _set_shade_states(hass, azimuth=300, rising=False, shade_hold="off")
    # Backyard was closed manually (not by Home Rules).
    hass.states.async_set("cover.backyard", "closed", {"current_position": 0, "friendly_name": "Backyard"})
    entry = await init_integration(options=_shade_options() | {CONF_FULL_STATUS_NOTIFICATION_SERVICES: ["notify.mobile_app_test"]})
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.home_rules_automatic_sun_shading"}, blocking=True)

    # Cross into evening: manual backyard curtain is NOT forced open, Live Activity recommends opening it.
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 260, "elevation": 15, "rising": False})
    await hass.async_block_till_done()
    assert hass.states.get("sensor.home_rules_shade_phase").state == "deferred"
    assert not any(c.data["entity_id"] == "cover.backyard" and c.data["position"] == 100 for c in cover_calls)
    assert any("Recommend: Open Backyard" in c.data.get("message", "") for c in notify_calls)

    # Editing evening arc time resets crossing baseline so it does not trigger a spurious restore.
    await hass.config.async_set_time_zone("Australia/Sydney")
    hass.config.latitude, hass.config.longitude = -33.76, 151.22
    entry.runtime_data._shade.handled_evening_transition = None
    entry.runtime_data._shade.owned_closed_covers["cover.backyard"] = {"phase": "afternoon", "closed_at": 1.0}
    cover_calls.clear()
    await hass.services.async_call("time", "set_value", {"entity_id": "time.home_rules_evening_sun_arc", "time": time(16, 45)}, blocking=True)
    assert not cover_calls


async def test_shade_arc_time_recalculates_and_validates(hass, init_integration, freezer) -> None:
    await hass.config.async_set_time_zone("Australia/Sydney")
    hass.config.latitude, hass.config.longitude = -33.76, 151.22
    freezer.move_to("2026-11-29T22:30:00+00:00")
    entry = await init_integration(options=_shade_options())
    shade_ctrl = entry.runtime_data._shade
    summer = shade_ctrl.arc_time("morning")
    winter = shade_ctrl.arc_times_for_date(dt_util.as_local(dt_util.parse_datetime("2026-06-21T02:00:00+00:00")).date())["morning"]
    assert summer != winter
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call("time", "set_value", {"entity_id": "time.home_rules_afternoon_sun_arc", "time": time(9, 0)}, blocking=True)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call("number", "set_value", {"entity_id": "number.home_rules_afternoon_shade_overlap", "value": 150}, blocking=True)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call("number", "set_value", {"entity_id": "number.home_rules_curtain_re_open_offset", "value": 6.0}, blocking=True)
    assert hass.states.get("sun.sun") is None or hass.states.get("sensor.home_rules_shade_phase").state != STATE_UNKNOWN
    assert ZoneInfo("Australia/Sydney") is not None


@pytest.mark.parametrize(("options", "boundary"), [({}, 77), ({"shade_outdoor_threshold": 20.0}, 68)])
async def test_outdoor_temperature_gates_new_closes_only(hass, init_integration, virtual_covers, options, boundary) -> None:
    await virtual_covers("Verandah", "Backyard")
    _set_shade_states(hass)
    entry = await init_integration(temperature="24.5", options=_shade_options(shade_weather_entity_id="weather.outside", **options))
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_temperature_shade_curtains", "option": "both"}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.home_rules_automatic_sun_shading"}, blocking=True)

    assert hass.states.get("cover.verandah").attributes["current_position"] == 100
    assert "outdoor temperature unavailable" in entry.runtime_data._shade.last_result.reason
    hass.states.async_set("weather.outside", "sunny", {"temperature": boundary, "temperature_unit": "°F"})
    await hass.async_block_till_done()
    assert hass.states.get("cover.verandah").attributes["current_position"] == 100
    assert "outdoor temperature not above" in entry.runtime_data._shade.last_result.reason

    hass.states.async_set("weather.outside", "sunny", {"temperature": boundary + 1, "temperature_unit": "°F"})
    await hass.async_block_till_done()
    assert hass.states.get("cover.verandah").attributes["current_position"] == 0
    hass.states.async_set("weather.outside", "sunny", {"temperature": boundary - 1, "temperature_unit": "°F"})
    await hass.async_block_till_done()
    assert hass.states.get("cover.verandah").attributes["current_position"] == 0
    hass.states.async_set("sensor.temperature", "22.0", {"unit_of_measurement": "°C"})
    await hass.async_block_till_done()
    assert hass.states.get("cover.verandah").attributes["current_position"] == 100


async def test_per_curtain_temperature_hysteresis_and_independent_manual_override(hass, init_integration, virtual_covers, freezer) -> None:
    await virtual_covers("Verandah", "Backyard")
    _set_shade_states(hass, azimuth=80, rising=True, shade_hold="off", occupancy="1")
    await init_integration(temperature="23.0", options=_shade_options())
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_temperature_shade_curtains", "option": "morning"}, blocking=True)
    await hass.services.async_call("number", "set_value", {"entity_id": "number.home_rules_curtain_re_open_offset", "value": 2.0}, blocking=True)
    assert float(hass.states.get("number.home_rules_curtain_re_open_offset").state) == 2.0
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.home_rules_automatic_sun_shading"}, blocking=True)

    # Below 24°C comfort threshold -> Verandah stays open.
    assert hass.states.get("cover.verandah").attributes["current_position"] == 100
    assert "below comfort temperature" in hass.states.get("sensor.home_rules_shade_decision").state

    # Reaches 24.0°C -> Verandah closes; dipping to 22.5°C (above 24.0 - 2.0 = 22.0°C) stays closed.
    hass.states.async_set("sensor.temperature", "24.0", {"unit_of_measurement": "°C"})
    await hass.async_block_till_done()
    assert hass.states.get("cover.verandah").attributes["current_position"] == 0
    hass.states.async_set("sensor.temperature", "22.5", {"unit_of_measurement": "°C"})
    await hass.async_block_till_done()
    assert hass.states.get("cover.verandah").attributes["current_position"] == 0

    # Cools to 22.0°C (<= 24.0 - 2.0) while home -> reopens without latching manual override.
    hass.states.async_set("sensor.temperature", "22.0", {"unit_of_measurement": "°C"})
    await hass.async_block_till_done()
    assert hass.states.get("cover.verandah").attributes["current_position"] == 100
    assert hass.states.get("sensor.home_rules_shade_phase").state == "morning"

    # Reheating to 24.5°C in the same morning window closes Verandah again.
    hass.states.async_set("sensor.temperature", "24.5", {"unit_of_measurement": "°C"})
    await hass.async_block_till_done()
    assert hass.states.get("cover.verandah").attributes["current_position"] == 0

    # User manually opens Verandah -> manual is king for Verandah's entire window, even across cool/reheat and overlap,
    # while Backyard (pure-arc) still closes automatically at afternoon overlap.
    hass.states.async_set("cover.verandah", "open", {"current_position": 100}, context=Context(user_id="user-1"))
    await hass.async_block_till_done()
    assert hass.states.get("sensor.home_rules_shade_phase").state == "manual"
    hass.states.async_set("sensor.temperature", "21.0", {"unit_of_measurement": "°C"})
    await hass.async_block_till_done()
    hass.states.async_set("sensor.temperature", "25.0", {"unit_of_measurement": "°C"})
    await hass.async_block_till_done()
    assert hass.states.get("cover.verandah").attributes["current_position"] == 100

    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 315, "elevation": 40, "rising": False})
    await hass.async_block_till_done()
    assert hass.states.get("cover.verandah").attributes["current_position"] == 100
    assert hass.states.get("cover.backyard").attributes["current_position"] == 0

    # Transient sun.sun outage must NOT wipe manual overrides or owned covers.
    hass.states.async_set("sun.sun", STATE_UNAVAILABLE)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.home_rules_shade_phase").state == "inputs_unavailable"
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 315, "elevation": 40, "rising": False})
    await hass.async_block_till_done()
    assert hass.states.get("cover.verandah").attributes["current_position"] == 100
    assert hass.states.get("cover.backyard").attributes["current_position"] == 0

    freezer.tick(timedelta(minutes=31))
    await hass.services.async_call("home_rules", "apply_shade", blocking=True)
    assert hass.states.get("sensor.home_rules_shade_phase").state == "afternoon"


async def test_occupancy_gated_reopen_debounce_deadband_away_and_night_cutoff(hass, init_integration, virtual_covers, freezer) -> None:
    await virtual_covers("Verandah", "Backyard")
    _set_shade_states(hass, azimuth=80, rising=True, shade_hold="off", occupancy="0")
    entry = await init_integration(temperature="24.5", options=_shade_options())
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_control_mode", "option": "automatic"}, blocking=True)
    await hass.services.async_call("select", "select_option", {"entity_id": "select.home_rules_temperature_shade_curtains", "option": "both"}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.home_rules_automatic_sun_shading"}, blocking=True)

    # Closes while nobody is home to block solar gain.
    assert hass.states.get("cover.verandah").attributes["current_position"] == 0

    # Cools below 22.5°C while away, then drifts back into deadband (23.4°C): demand stays False, cover stays closed.
    hass.states.async_set("sensor.temperature", "22.0", {"unit_of_measurement": "°C"})
    await hass.async_block_till_done()
    assert hass.states.get("cover.verandah").attributes["current_position"] == 0
    assert hass.states.get("sensor.home_rules_shade_phase").state == "deferred"
    hass.states.async_set("sensor.temperature", "23.4", {"unit_of_measurement": "°C"})
    await hass.async_block_till_done()
    assert hass.states.get("cover.verandah").attributes["current_position"] == 0

    # Arrival at T+0 with climate unavailable: sun update at T+15s and second arrival (1 -> 2) at T+30s
    # must neither open early nor push confirmation past T+60s.
    hass.states.async_set("climate.test", STATE_UNAVAILABLE)
    hass.states.async_set("zone.home", "1")
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=15))
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 78, "elevation": 52, "rising": True})
    await hass.async_block_till_done()
    assert hass.states.get("cover.verandah").attributes["current_position"] == 0

    freezer.tick(timedelta(seconds=15))
    hass.states.async_set("zone.home", "2")
    await hass.async_block_till_done()
    assert hass.states.get("cover.verandah").attributes["current_position"] == 0

    freezer.tick(timedelta(seconds=30))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get("cover.verandah").attributes["current_position"] == 100

    # Afternoon closes Backyard while away; evening holds it closed; sunset clears ownership so dark arrival never opens it.
    hass.states.async_set("zone.home", "0")
    hass.states.async_set("sensor.temperature", "25.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 300, "elevation": 40, "rising": False})
    await hass.async_block_till_done()
    assert hass.states.get("cover.backyard").attributes["current_position"] == 0

    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 255, "elevation": 12, "rising": False})
    await hass.async_block_till_done()
    assert hass.states.get("cover.backyard").attributes["current_position"] == 0

    hass.states.async_set("sun.sun", "below_horizon", {"azimuth": 240, "elevation": -5, "rising": False})
    await hass.async_block_till_done()
    assert entry.runtime_data._shade.owned_closed_entities == []
    hass.states.async_set("cover.backyard", "closed", {"current_position": 0, "friendly_name": "Backyard"})
    hass.states.async_set("zone.home", "1")
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed_exact(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get("cover.backyard").attributes["current_position"] == 0
