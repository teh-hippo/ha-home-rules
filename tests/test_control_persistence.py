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
    from custom_components.home_rules.const import CONF_SHADE_ENABLED

    coordinator = await coord_factory()
    await coordinator.async_set_control(CONF_SHADE_ENABLED, True)
    await coordinator.async_set_shade_overlap(45)
    coordinator._shade.morning_azimuth = 87.5
    coordinator._shade.afternoon_azimuth = 298
    coordinator._shade.evening_azimuth = 264
    coordinator._shade.manual_override_phase = "morning"
    await coordinator._save_state()
    await coordinator.async_shutdown()
    await coordinator.async_initialize()

    assert coordinator.automatic_sun_shading
    assert coordinator.shade_overlap_minutes == 45
    assert coordinator._shade.morning_azimuth == 87.5
    assert coordinator._shade.afternoon_azimuth == 298
    assert coordinator._shade.evening_azimuth == 264
    assert coordinator._shade.manual_override_phase == "morning"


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
