"""Solar shading rules and coordinator tests."""

from __future__ import annotations

from datetime import time
from zoneinfo import ZoneInfo

from homeassistant.const import STATE_UNKNOWN
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.home_rules.shade_rules import ShadeInput, ShadePhase, shade


def _input(**overrides: object) -> ShadeInput:
    values = {
        "enabled": True,
        "sun_above_horizon": True,
        "sun_rising": True,
        "sun_azimuth": 120.0,
        "sun_elevation": 50.0,
        "morning_azimuth": 87.0,
        "afternoon_azimuth": 300.0,
        "evening_azimuth": 265.0,
        "minimum_morning_elevation": 20.0,
        "now": 1000.0,
        "overlap_minutes": 30.0,
    }
    values.update(overrides)
    return ShadeInput(**values)


def test_dawn_leaves_both_curtains_unchanged_before_morning_arc() -> None:
    result = shade(_input(sun_azimuth=100))
    assert result.phase is ShadePhase.OPEN
    assert (result.morning_position, result.afternoon_position) == (None, None)


def test_morning_arc_closes_only_verandah_curtain() -> None:
    result = shade(_input(sun_azimuth=87))
    assert result.phase is ShadePhase.MORNING
    assert (result.morning_position, result.afternoon_position) == (0, None)


def test_low_morning_sun_leaves_dawn_curtains_unchanged() -> None:
    result = shade(_input(sun_azimuth=80, sun_elevation=10))
    assert result.phase is ShadePhase.OPEN
    assert (result.morning_position, result.afternoon_position) == (None, None)


def test_afternoon_arc_closes_both_during_overlap() -> None:
    result = shade(_input(sun_rising=False, sun_azimuth=300, afternoon_overlap_started_at=900))
    assert result.phase is ShadePhase.AFTERNOON_OVERLAP
    assert (result.morning_position, result.afternoon_position) == (0, 0)


def test_afternoon_overlap_opens_verandah_after_delay() -> None:
    result = shade(_input(sun_rising=False, sun_azimuth=299, afternoon_overlap_started_at=-800))
    assert result.phase is ShadePhase.AFTERNOON
    assert (result.morning_position, result.afternoon_position) == (100, 0)


def test_evening_arc_leaves_backyard_curtain_unchanged() -> None:
    result = shade(_input(sun_rising=False, sun_azimuth=265, afternoon_overlap_started_at=-800))
    assert result.phase is ShadePhase.EVENING
    assert (result.morning_position, result.afternoon_position) == (None, None)


def test_night_leaves_curtains_for_dawn_night_automation() -> None:
    result = shade(_input(sun_above_horizon=False))
    assert result.phase is ShadePhase.NIGHT
    assert (result.morning_position, result.afternoon_position) == (None, None)


def _shade_options(**overrides: str) -> dict:
    from custom_components.home_rules.const import CONF_SHADE_AFTERNOON_COVER_ENTITY_ID, CONF_SHADE_MORNING_COVER_ENTITY_ID, CONF_SHADE_ROOM_IN_USE_ENTITY_ID

    options = {
        CONF_SHADE_MORNING_COVER_ENTITY_ID: "cover.verandah",
        CONF_SHADE_AFTERNOON_COVER_ENTITY_ID: "cover.backyard",
        CONF_SHADE_ROOM_IN_USE_ENTITY_ID: "media_player.sun_room",
    }
    options.update(overrides)
    return options


def _set_shade_states(hass, *, azimuth: float = 80, rising: bool = True, tv: str = "off") -> None:
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": azimuth, "elevation": 50, "rising": rising})
    hass.states.async_set("cover.verandah", "open", {"current_position": 100, "friendly_name": "Verandah"})
    hass.states.async_set("cover.backyard", "open", {"current_position": 100, "friendly_name": "Backyard"})
    hass.states.async_set("media_player.sun_room", tv)


async def _automatic_shade(hass, coord_factory, **options: str):
    from custom_components.home_rules.const import ControlMode

    _set_shade_states(hass)
    coordinator = await coord_factory(options=_shade_options(**options))
    coordinator.control_mode = ControlMode.AUTOMATIC
    coordinator.automatic_sun_shading = True
    return coordinator


async def test_morning_arc_applies_only_exposed_cover(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    coordinator = await _automatic_shade(hass, coord_factory)
    calls = async_mock_service(hass, "cover", "set_cover_position")
    await coordinator._shade.run_evaluation("test")
    assert [call.data for call in calls] == [{"entity_id": "cover.verandah", "position": 0}]
    assert coordinator.shade_phase.value == "morning"


async def test_active_room_defers_shade_action(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    coordinator = await _automatic_shade(hass, coord_factory)
    calls = async_mock_service(hass, "cover", "set_cover_position")
    hass.states.async_set("media_player.sun_room", "playing")
    await coordinator._shade.run_evaluation("test")
    assert calls == []
    assert coordinator.shade_phase.value == "deferred"
    assert coordinator._shade.recommendation() is None


async def test_deferred_shade_live_activity_clears_when_covers_match(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_FULL_STATUS_NOTIFICATION_SERVICES

    coordinator = await _automatic_shade(hass, coord_factory, **{CONF_FULL_STATUS_NOTIFICATION_SERVICES: "notify.mobile_app_hippo"})
    notifications = async_mock_service(hass, "notify", "mobile_app_hippo")
    async_mock_service(hass, "cover", "set_cover_position")
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 80, "elevation": 50, "rising": True})
    await hass.async_block_till_done()
    coordinator._shade.manual_override_phase = "morning"
    await coordinator._shade.run_evaluation("test")
    assert any("Recommend: Close the verandah curtain" in call.data["message"] for call in notifications)
    notifications.clear()
    hass.states.async_set("cover.verandah", "closed", {"current_position": 0})
    await coordinator._shade.run_evaluation("test")
    assert coordinator._shade.recommendation() is None
    assert [call.data for call in notifications] == [{"message": "clear_notification", "data": {"tag": "home_rules_aircon_timer"}}]


async def test_room_in_use_suppresses_shade_live_activity(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_FULL_STATUS_NOTIFICATION_SERVICES

    coordinator = await _automatic_shade(hass, coord_factory, **{CONF_FULL_STATUS_NOTIFICATION_SERVICES: "notify.mobile_app_hippo"})
    notifications = async_mock_service(hass, "notify", "mobile_app_hippo")
    async_mock_service(hass, "cover", "set_cover_position")
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 80, "elevation": 50, "rising": True})
    await hass.async_block_till_done()
    coordinator._shade.manual_override_phase = "morning"
    await coordinator._shade.run_evaluation("test")
    assert any("Recommend: Close the verandah curtain" in call.data["message"] for call in notifications)
    notifications.clear()
    hass.states.async_set("media_player.sun_room", "playing")
    await hass.async_block_till_done()
    assert coordinator._shade.recommendation() is None
    assert [call.data for call in notifications] == [{"message": "clear_notification", "data": {"tag": "home_rules_aircon_timer"}}]


async def test_afternoon_handoff_opens_morning_cover_after_overlap(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    coordinator = await _automatic_shade(hass, coord_factory)
    calls = async_mock_service(hass, "cover", "set_cover_position")
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 299, "elevation": 50, "rising": False})
    hass.states.async_set("cover.verandah", "closed", {"current_position": 0})
    coordinator._shade.overlap_started_at = dt_util.utcnow().timestamp() - coordinator.shade_overlap_minutes * 60
    await hass.async_block_till_done()
    coordinator._shade.manual_override_phase = None
    calls.clear()
    await coordinator._shade.run_evaluation("test")
    assert [call.data for call in calls] == [{"entity_id": "cover.verandah", "position": 100}, {"entity_id": "cover.backyard", "position": 0}]
    assert coordinator.shade_phase.value == "afternoon"


async def test_evening_arc_leaves_curtains_as_is(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    coordinator = await _automatic_shade(hass, coord_factory)
    calls = async_mock_service(hass, "cover", "set_cover_position")
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 264, "elevation": 20, "rising": False})
    hass.states.async_set("cover.verandah", "open", {"current_position": 100})
    hass.states.async_set("cover.backyard", "closed", {"current_position": 0})
    await hass.async_block_till_done()
    coordinator._shade.manual_override_phase = None
    calls.clear()
    await coordinator._shade.run_evaluation("test")
    assert calls == []
    assert coordinator.shade_phase.value == "evening"
    hass.states.async_set("cover.backyard", "open", {"current_position": 100})
    await hass.async_block_till_done()
    coordinator._shade.manual_override_phase = None
    calls.clear()
    await coordinator._shade.run_evaluation("test")
    assert calls == []
    assert coordinator.shade_phase.value == "evening"


async def test_evening_crossing_restores_all_home_rules_owned_covers(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    coordinator = await _automatic_shade(hass, coord_factory)
    calls = async_mock_service(hass, "cover", "set_cover_position")
    hass.states.async_set("cover.verandah", "closed", {"current_position": 0})
    hass.states.async_set("cover.backyard", "closed", {"current_position": 0})
    await hass.async_block_till_done()
    coordinator._shade.manual_override_phase = None
    coordinator._shade.observed_phase = "afternoon"
    coordinator._shade.observed_phase_at = dt_util.utcnow().timestamp()
    coordinator._shade.owned_closed_covers = {
        "cover.verandah": {"phase": "morning", "closed_at": dt_util.utcnow().timestamp()},
        "cover.backyard": {"phase": "afternoon", "closed_at": dt_util.utcnow().timestamp()},
    }
    calls.clear()
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 264, "elevation": 20, "rising": False})
    await hass.async_block_till_done()
    assert [call.data for call in calls] == [{"entity_id": "cover.verandah", "position": 100}, {"entity_id": "cover.backyard", "position": 100}]
    assert coordinator._shade.handled_evening_transition == f"{dt_util.now().date().isoformat()}:evening"


async def test_evening_crossing_cancels_pending_home_rules_close(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    coordinator = await _automatic_shade(hass, coord_factory)
    calls = async_mock_service(hass, "cover", "set_cover_position")
    coordinator._shade.observed_phase = "afternoon"
    coordinator._shade.observed_phase_at = dt_util.utcnow().timestamp()
    coordinator._shade.expected_positions["cover.backyard"] = (0, dt_util.utcnow().timestamp() + 120, "afternoon")
    calls.clear()
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 264, "elevation": 20, "rising": False})
    await hass.async_block_till_done()
    assert [call.data for call in calls] == [{"entity_id": "cover.backyard", "position": 100}]


async def test_evening_crossing_preserves_manual_close_and_prompts_once(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    coordinator = await _automatic_shade(hass, coord_factory)
    calls = async_mock_service(hass, "cover", "set_cover_position")
    hass.states.async_set("cover.backyard", "closed", {"current_position": 0, "friendly_name": "Backyard"})
    await hass.async_block_till_done()
    coordinator._shade.manual_override_phase = None
    coordinator._shade.observed_phase = "afternoon"
    coordinator._shade.observed_phase_at = dt_util.utcnow().timestamp()
    coordinator._shade.expected_positions.clear()
    calls.clear()
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 264, "elevation": 20, "rising": False})
    await hass.async_block_till_done()
    assert calls == []
    assert coordinator.shade_phase.value == "deferred"
    assert coordinator._shade.recommendation() == "Recommend: Open Backyard"
    await coordinator._shade.run_evaluation("poll")
    assert calls == []


async def test_evening_crossing_defers_in_use_room_without_late_retry(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    coordinator = await _automatic_shade(hass, coord_factory)
    calls = async_mock_service(hass, "cover", "set_cover_position")
    hass.states.async_set("cover.backyard", "closed", {"current_position": 0, "friendly_name": "Backyard"})
    await hass.async_block_till_done()
    hass.states.async_set("media_player.sun_room", "playing")
    await hass.async_block_till_done()
    coordinator._shade.manual_override_phase = None
    coordinator._shade.observed_phase = "afternoon"
    coordinator._shade.observed_phase_at = dt_util.utcnow().timestamp()
    coordinator._shade.owned_closed_covers = {"cover.backyard": {"phase": "afternoon", "closed_at": dt_util.utcnow().timestamp()}}
    coordinator._shade.expected_positions.clear()
    calls.clear()
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 264, "elevation": 20, "rising": False})
    await hass.async_block_till_done()
    assert calls == []
    assert coordinator._shade.recommendation() == "Recommend: Open Backyard"
    hass.states.async_set("media_player.sun_room", "off")
    await hass.async_block_till_done()
    assert calls == []
    assert coordinator._shade.recommendation() == "Recommend: Open Backyard"


async def test_evening_arc_recalibration_does_not_restore_late(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    coordinator = await _automatic_shade(hass, coord_factory)
    calls = async_mock_service(hass, "cover", "set_cover_position")
    hass.states.async_set("cover.backyard", "closed", {"current_position": 0})
    coordinator._shade.owned_closed_covers = {"cover.backyard": {"phase": "afternoon", "closed_at": dt_util.utcnow().timestamp()}}
    coordinator._shade.observed_phase = "afternoon"
    coordinator._shade.observed_phase_at = dt_util.utcnow().timestamp()
    coordinator._shade.unsubscribe()
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 264, "elevation": 20, "rising": False})
    calls.clear()
    await coordinator._shade.evaluate("sun_arc")
    await hass.async_block_till_done()
    calls.clear()
    await coordinator._shade.run_evaluation("poll")
    assert calls == []
    assert coordinator._shade.observed_phase == "evening"
    assert coordinator._shade.handled_evening_transition is None


async def test_home_rules_close_records_and_clears_cover_ownership(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    coordinator = await _automatic_shade(hass, coord_factory)
    calls = async_mock_service(hass, "cover", "set_cover_position")
    await coordinator._shade.run_evaluation("test")
    assert calls[0].data == {"entity_id": "cover.verandah", "position": 0}
    hass.states.async_set("cover.verandah", "closed", {"current_position": 0})
    await hass.async_block_till_done()
    assert "cover.verandah" in coordinator._shade.owned_closed_covers
    stored = await coordinator._store.async_load()
    assert "cover.verandah" in stored["shade"]["owned_closed_covers"]
    calls.clear()
    hass.states.async_set("cover.verandah", "open", {"current_position": 100})
    await hass.async_block_till_done()
    assert "cover.verandah" not in coordinator._shade.owned_closed_covers


async def test_manual_cover_change_is_retained_as_phase_override(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    coordinator = await _automatic_shade(hass, coord_factory)
    calls = async_mock_service(hass, "cover", "set_cover_position")
    await coordinator._shade.run_evaluation("test")
    calls.clear()
    coordinator._shade.write_in_progress = True
    hass.states.async_set("cover.verandah", "closed", {"current_position": 0, "friendly_name": "Verandah"})
    await hass.async_block_till_done()
    coordinator._shade.write_in_progress = False
    hass.states.async_set("cover.verandah", "open", {"current_position": 100, "friendly_name": "Verandah"})
    await hass.async_block_till_done()
    assert coordinator._shade.manual_override_phase == "morning"
    assert calls == []
    assert coordinator._shade.recommendation() == "Recommend: Close the verandah curtain"


async def test_conflicting_final_cover_position_overrides_pending_write(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    coordinator = await _automatic_shade(hass, coord_factory)
    calls = async_mock_service(hass, "cover", "set_cover_position")
    await coordinator._shade.run_evaluation("test")
    calls.clear()
    hass.states.async_set("cover.verandah", "closing", {"current_position": 50, "friendly_name": "Verandah"})
    hass.states.async_set("cover.verandah", "open", {"current_position": 100, "friendly_name": "Verandah"})
    await hass.async_block_till_done()
    assert coordinator._shade.manual_override_phase == "morning"
    assert calls == []


async def test_first_active_room_evaluation_preserves_cover_mismatch(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import ControlMode

    _set_shade_states(hass, tv="playing")
    coordinator = await coord_factory(options=_shade_options())
    coordinator.control_mode = ControlMode.AUTOMATIC
    coordinator.automatic_sun_shading = True
    calls = async_mock_service(hass, "cover", "set_cover_position")
    await coordinator._shade.run_evaluation("test")
    assert coordinator._shade.manual_override_phase == "morning"
    assert coordinator.shade_phase.value == "manual"
    assert calls == []


async def test_shade_arc_time_recalculates_current_day(hass, coord_factory, freezer) -> None:
    hass.config.latitude = -33.8688
    hass.config.longitude = 151.2093
    hass.config.time_zone = "Australia/Sydney"
    dt_util.set_default_time_zone(ZoneInfo("Australia/Sydney"))
    hass.config.elevation = 0
    freezer.move_to("2026-11-29T22:30:00+00:00")
    coordinator = await coord_factory(options=_shade_options())
    morning = coordinator._shade.arc_time("morning")
    afternoon = coordinator._shade.arc_time("afternoon")
    evening = coordinator._shade.arc_time("evening")
    await coordinator._shade.set_arc_time("morning", time(10, 0))
    recalibrated = coordinator._shade.arc_time("morning")
    assert time(9, 25) <= morning <= time(9, 35)
    assert time(13, 25) <= afternoon <= time(13, 40)
    assert time(16, 45) <= evening <= time(17, 15)
    assert recalibrated == time(10, 0)
    assert coordinator._shade.arc_attributes("morning")["sun_azimuth"] < 87


async def test_afternoon_arc_rejects_morning_time(hass, coord_factory, freezer) -> None:
    import pytest

    hass.config.latitude = -33.8688
    hass.config.longitude = 151.2093
    hass.config.time_zone = "Australia/Sydney"
    dt_util.set_default_time_zone(ZoneInfo("Australia/Sydney"))
    freezer.move_to("2026-11-29T22:30:00+00:00")
    coordinator = await coord_factory(options=_shade_options())
    with pytest.raises(ServiceValidationError):
        await coordinator._shade.set_arc_time("afternoon", time(10, 0))


async def test_unavailable_room_state_defers_shading(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    coordinator = await _automatic_shade(hass, coord_factory)
    calls = async_mock_service(hass, "cover", "set_cover_position")
    hass.states.async_set("media_player.sun_room", STATE_UNKNOWN)
    await coordinator._shade.run_evaluation("test")
    assert calls == []
    assert coordinator.shade_phase.value == "deferred"


async def test_apply_shade_service_reconciles_loaded_entry(hass, loaded_entry) -> None:
    assert hass.services.has_service("home_rules", "apply_shade")
    await hass.services.async_call("home_rules", "apply_shade", {}, blocking=True)
    await hass.async_block_till_done()
    assert loaded_entry.runtime_data.data.shade_phase.value == "inputs_unavailable"


async def test_evening_boundary_callback_is_scheduled_and_cancelled(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    coordinator = await _automatic_shade(hass, coord_factory)
    async_mock_service(hass, "cover", "set_cover_position")
    await coordinator._shade.run_evaluation("test")
    assert coordinator._shade._scheduled_evening_at is not None
    await coordinator.async_shutdown()
    assert "shade-evening" not in coordinator._scheduled_unsubs
    assert coordinator._shade._scheduled_evening_at is None


async def test_shade_controls_persist_across_restart(coord_factory) -> None:
    from custom_components.home_rules.const import CONF_SHADE_AFTERNOON_COVER_ENTITY_ID, CONF_SHADE_ENABLED, CONF_SHADE_MORNING_COVER_ENTITY_ID

    coordinator = await coord_factory(options={CONF_SHADE_MORNING_COVER_ENTITY_ID: "cover.verandah", CONF_SHADE_AFTERNOON_COVER_ENTITY_ID: "cover.backyard"})
    await coordinator.async_set_control(CONF_SHADE_ENABLED, True)
    await coordinator._shade.set_overlap(45)
    coordinator._shade.morning_azimuth = 87.5
    coordinator._shade.afternoon_azimuth = 298
    coordinator._shade.evening_azimuth = 264
    coordinator._shade.manual_override_phase = "morning"
    coordinator._shade.observed_phase = "afternoon"
    coordinator._shade.observed_phase_at = 1767000000.0
    coordinator._shade.owned_closed_covers = {"cover.backyard": {"phase": "afternoon", "closed_at": 1767000000.0}}
    coordinator._shade.handled_evening_transition = "2026-12-01:evening"
    coordinator._shade.restore_prompt_transition = "2026-12-01:evening"
    coordinator._shade.restore_prompt_covers = ["cover.backyard"]
    coordinator._shade.restore_prompt_expires_at = 1767000900.0
    await coordinator._save_state()
    await coordinator.async_shutdown()
    await coordinator.async_initialize()
    assert coordinator.automatic_sun_shading
    assert coordinator.shade_overlap_minutes == 45
    assert coordinator._shade.morning_azimuth == 87.5
    assert coordinator._shade.afternoon_azimuth == 298
    assert coordinator._shade.evening_azimuth == 264
    assert coordinator._shade.manual_override_phase == "morning"
    assert coordinator._shade.observed_phase == "afternoon"
    assert coordinator._shade.owned_closed_covers["cover.backyard"]["phase"] == "afternoon"
    assert coordinator._shade.handled_evening_transition == "2026-12-01:evening"
    assert coordinator._shade.restore_prompt_covers == ["cover.backyard"]
    assert coordinator._shade.restore_prompt_expires_at == 1767000900.0


async def test_pending_evening_restore_runs_once_after_restart(hass, coord_factory) -> None:
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_SHADE_AFTERNOON_COVER_ENTITY_ID, CONF_SHADE_MORNING_COVER_ENTITY_ID, ControlMode
    from custom_components.home_rules.coordinator import HomeRulesCoordinator

    hass.states.async_set("cover.verandah", "open", {"current_position": 100})
    hass.states.async_set("cover.backyard", "closed", {"current_position": 0})
    coordinator = await coord_factory(options={CONF_SHADE_MORNING_COVER_ENTITY_ID: "cover.verandah", CONF_SHADE_AFTERNOON_COVER_ENTITY_ID: "cover.backyard"})
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    coordinator.automatic_sun_shading = True
    coordinator._shade.observed_phase = "afternoon"
    coordinator._shade.observed_phase_at = dt_util.utcnow().timestamp()
    coordinator._shade.owned_closed_covers = {"cover.backyard": {"phase": "afternoon", "closed_at": dt_util.utcnow().timestamp()}}
    await coordinator._save_state()
    await coordinator.async_shutdown()
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 264, "elevation": 20, "rising": False})
    calls = async_mock_service(hass, "cover", "set_cover_position")
    restored = HomeRulesCoordinator(hass, coordinator.config_entry)
    try:
        await restored.async_initialize()
        await restored._shade.run_evaluation("restart")
        await restored._shade.run_evaluation("poll")
    finally:
        await restored.async_shutdown()
    assert [call.data for call in calls] == [{"entity_id": "cover.backyard", "position": 100}]
