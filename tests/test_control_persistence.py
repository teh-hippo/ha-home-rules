"""Control persistence and legacy-mode tests."""

from __future__ import annotations

import pytest


async def test_power_and_target_controls_persist_across_reload(hass, loaded_entry) -> None:
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": "select.home_rules_power_policy", "option": "allow_battery_grid"},
        blocking=True,
    )
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.home_rules_stop_at_comfort_temperature"}, blocking=True
    )
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": "switch.home_rules_automatic_target_notifications"}, blocking=True
    )
    assert await hass.config_entries.async_reload(loaded_entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get("select.home_rules_power_policy").state == "allow_battery_grid"
    assert hass.states.get("switch.home_rules_stop_at_comfort_temperature").state == "on"
    assert hass.states.get("switch.home_rules_automatic_target_notifications").state == "off"


@pytest.mark.parametrize(
    ("legacy_mode", "policy"), [("solar_cooling", "solar_only"), ("boost_cooling", "allow_battery_grid")]
)
async def test_legacy_modes_migrate(coord_factory, legacy_mode, policy) -> None:
    from custom_components.home_rules.const import ControlMode

    coordinator = await coord_factory(temperature="19")
    await coordinator._store.async_save({"controls": {"mode": legacy_mode}, "parameters": {"temperature_cool": 21}})
    await coordinator.async_shutdown()
    await coordinator.async_initialize()
    await coordinator.async_run_evaluation("restart")

    assert coordinator.control_mode is ControlMode.AUTOMATIC
    assert coordinator.power_policy.value == policy
    assert coordinator.parameters.temperature_cool == 21
    stored = await coordinator._store.async_load()
    assert stored["controls"]["mode"] == "automatic"
    assert stored["controls"]["power_policy"] == policy


async def test_shade_controls_persist_across_restart(coord_factory) -> None:
    from custom_components.home_rules.const import (
        CONF_SHADE_AFTERNOON_COVER_ENTITY_ID,
        CONF_SHADE_ENABLED,
        CONF_SHADE_MORNING_COVER_ENTITY_ID,
    )

    coordinator = await coord_factory(
        options={
            CONF_SHADE_MORNING_COVER_ENTITY_ID: "cover.verandah",
            CONF_SHADE_AFTERNOON_COVER_ENTITY_ID: "cover.backyard",
        }
    )
    await coordinator.async_set_control(CONF_SHADE_ENABLED, True)
    await coordinator.async_set_shade_overlap(45)
    coordinator._shade.morning_azimuth = 87.5
    coordinator._shade.afternoon_azimuth = 298
    coordinator._shade.evening_azimuth = 264
    coordinator._shade.manual_override_phase = "morning"
    coordinator._shade.observed_phase = "afternoon"
    coordinator._shade.observed_phase_at = 1_767_000_000.0
    coordinator._shade.owned_closed_covers = {"cover.backyard": {"phase": "afternoon", "closed_at": 1_767_000_000.0}}
    coordinator._shade.handled_evening_transition = "2026-12-01:evening"
    coordinator._shade.restore_prompt_transition = "2026-12-01:evening"
    coordinator._shade.restore_prompt_covers = ["cover.backyard"]
    coordinator._shade.restore_prompt_expires_at = 1_767_000_900.0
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
    assert coordinator._shade.restore_prompt_expires_at == 1_767_000_900.0


async def test_pending_evening_restore_runs_once_after_restart(hass, coord_factory) -> None:
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import (
        CONF_SHADE_AFTERNOON_COVER_ENTITY_ID,
        CONF_SHADE_MORNING_COVER_ENTITY_ID,
        ControlMode,
    )
    from custom_components.home_rules.coordinator import HomeRulesCoordinator

    hass.states.async_set("cover.verandah", "open", {"current_position": 100})
    hass.states.async_set("cover.backyard", "closed", {"current_position": 0})
    coordinator = await coord_factory(
        options={
            CONF_SHADE_MORNING_COVER_ENTITY_ID: "cover.verandah",
            CONF_SHADE_AFTERNOON_COVER_ENTITY_ID: "cover.backyard",
        }
    )
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    coordinator.automatic_sun_shading = True
    coordinator._shade.observed_phase = "afternoon"
    coordinator._shade.observed_phase_at = dt_util.utcnow().timestamp()
    coordinator._shade.owned_closed_covers = {
        "cover.backyard": {"phase": "afternoon", "closed_at": dt_util.utcnow().timestamp()}
    }
    await coordinator._save_state()
    await coordinator.async_shutdown()
    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 264, "elevation": 20, "rising": False})
    calls = async_mock_service(hass, "cover", "set_cover_position")
    restored = HomeRulesCoordinator(hass, coordinator.config_entry)
    try:
        await restored.async_initialize()
        await restored.async_run_shade_evaluation("restart")
        await restored.async_run_shade_evaluation("poll")
    finally:
        await restored.async_shutdown()

    assert [call.data for call in calls] == [
        {"entity_id": "cover.backyard", "position": 100},
    ]


@pytest.mark.parametrize(("behaviour", "stop"), [("timer", False), ("ask", False), ("stop", True)])
async def test_legacy_target_behaviour_migrates_to_independent_controls(coord_factory, behaviour, stop) -> None:
    from custom_components.home_rules.const import (
        CONF_AUTOMATIC_TARGET_NOTIFICATIONS,
        CONF_MANUAL_COOLING_BEHAVIOUR,
        CONF_STOP_AT_COMFORT_TEMPERATURE,
    )

    coordinator = await coord_factory(options={CONF_MANUAL_COOLING_BEHAVIOUR: behaviour})
    assert coordinator.stop_at_comfort_temperature is stop
    assert coordinator.automatic_target_notifications
    await coordinator.async_set_control(CONF_STOP_AT_COMFORT_TEMPERATURE, not stop)
    await coordinator.async_set_control(CONF_AUTOMATIC_TARGET_NOTIFICATIONS, False)
    await coordinator.async_shutdown()
    await coordinator.async_initialize()
    assert coordinator.stop_at_comfort_temperature is not stop
    assert not coordinator.automatic_target_notifications
