"""Notification behaviour regression tests."""

import asyncio

import pytest


async def test_diagnostic_mode_changes_are_not_notified(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_NOTIFICATION_SERVICE

    calls = async_mock_service(hass, "notify", "mobile_app_test")
    coordinator = await coord_factory(options={CONF_NOTIFICATION_SERVICE: "notify.mobile_app_test"})
    await coordinator.async_run_evaluation("manual")

    assert calls == []
    await coordinator.async_run_evaluation("poll")
    assert calls == []


async def test_manual_comfort_alert_is_information_only_and_survives_reload(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_NOTIFICATION_SERVICE, ControlMode
    from custom_components.home_rules.coordinator import HomeRulesCoordinator

    calls = async_mock_service(hass, "notify", "mobile_app_test")
    stops = async_mock_service(hass, "climate", "turn_off")
    coordinator = await coord_factory(climate="cool", options={CONF_NOTIFICATION_SERVICE: "notify.mobile_app_test"})
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_set_control("stop_at_comfort_temperature", True)
    await coordinator.async_set_control("automatic_target_notifications", False)
    await coordinator.async_run_evaluation("poll")
    deadline = coordinator.data.timer_finishes_at
    assert deadline is not None

    for temperature in ("24", "26", "21"):
        hass.states.async_set("sensor.temperature", temperature, {"unit_of_measurement": "°C"})
        await coordinator.async_run_evaluation("poll")

    await coordinator.async_shutdown()
    restored = HomeRulesCoordinator(hass, coordinator.config_entry)
    try:
        await restored.async_initialize()
        await restored.async_run_evaluation("poll")
        alerts = [call.data for call in calls if call.data["title"] == "Aircon comfort temperature reached"]
        assert len(alerts) == 1
        assert "Room: 24°C" in alerts[0]["message"]
        assert "data" not in alerts[0]
        assert not stops
        assert restored.data.timer_finishes_at == deadline
    finally:
        await restored.async_shutdown()


async def test_restart_retries_clear_for_previously_used_inactive_timer_tag(hass, coord_factory, freezer) -> None:
    from datetime import timedelta

    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_NOTIFICATION_SERVICE, NOTIFICATION_TAG_TIMER
    from custom_components.home_rules.coordinator import HomeRulesCoordinator

    calls = async_mock_service(hass, "notify", "mobile_app_test")
    coordinator = await coord_factory(
        climate="off",
        options={CONF_NOTIFICATION_SERVICE: "notify.mobile_app_test"},
    )
    coordinator._notifications.live_activity_service = "notify.mobile_app_test"
    await coordinator._save_state()
    await coordinator.async_shutdown()

    restored = HomeRulesCoordinator(hass, coordinator.config_entry)
    try:
        await restored.async_initialize()
        await restored.async_run_evaluation("restart")
        clears = [
            call
            for call in calls
            if call.data
            == {
                "message": "clear_notification",
                "data": {"tag": NOTIFICATION_TAG_TIMER},
            }
        ]
        assert len(clears) == 1
        assert not restored._notifications.startup_notification_cleanup_pending
        assert restored._notifications.timer_tag_last_clear_at is not None

        freezer.tick(timedelta(minutes=14))
        await restored.async_run_evaluation("poll")
        assert len([call for call in calls if call.data["message"] == "clear_notification"]) == 1
        freezer.tick(timedelta(minutes=1))
        await restored.async_run_evaluation("poll")
        assert len([call for call in calls if call.data["message"] == "clear_notification"]) == 2
    finally:
        await restored.async_shutdown()


async def test_failed_manual_comfort_alert_is_retried_without_changing_deadline(hass, coord_factory) -> None:
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.home_rules.const import CONF_NOTIFICATION_SERVICE, ControlMode

    attempts: list[str] = []

    async def notify(call):
        if call.data["title"] == "Aircon comfort temperature reached":
            attempts.append(call.data["message"])
            if len(attempts) == 1:
                raise HomeAssistantError("Delivery failed")

    hass.services.async_register("notify", "mobile_app_test", notify)
    coordinator = await coord_factory(climate="cool", options={CONF_NOTIFICATION_SERVICE: "notify.mobile_app_test"})
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("poll")
    deadline = coordinator.data.timer_finishes_at
    for temperature in ("unavailable", "nan", "24", "24", "24"):
        hass.states.async_set("sensor.temperature", temperature, {"unit_of_measurement": "°C"})
        await coordinator.async_run_evaluation("poll")

    assert len(attempts) == 2
    assert all("Room: 24°C" in message for message in attempts)
    assert coordinator.data.timer_finishes_at == deadline


async def test_manual_comfort_alert_waits_for_crossing(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_NOTIFICATION_SERVICE, ControlMode

    calls = async_mock_service(hass, "notify", "mobile_app_test")
    coordinator = await coord_factory(
        climate="cool", temperature="20", options={CONF_NOTIFICATION_SERVICE: "notify.mobile_app_test"}
    )
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    assert not [call for call in calls if call.data["title"] == "Aircon comfort temperature reached"]

    hass.states.async_set("sensor.temperature", "25", {"unit_of_measurement": "°C"})
    await coordinator.async_run_evaluation("poll")
    assert not [call for call in calls if call.data["title"] == "Aircon comfort temperature reached"]

    hass.states.async_set("sensor.temperature", "24", {"unit_of_measurement": "°C"})
    await coordinator.async_run_evaluation("poll")
    assert len([call for call in calls if call.data["title"] == "Aircon comfort temperature reached"]) == 1


async def test_existing_manual_run_restores_without_notification(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_NOTIFICATION_SERVICE, ControlMode
    from custom_components.home_rules.coordinator import HomeRulesCoordinator

    calls = async_mock_service(hass, "notify", "mobile_app_test")
    coordinator = await coord_factory(climate="cool", options={CONF_NOTIFICATION_SERVICE: "notify.mobile_app_test"})
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    call_count = len(calls)
    await coordinator.async_shutdown()

    restored = HomeRulesCoordinator(hass, coordinator.config_entry)
    try:
        await restored.async_initialize()
        await restored.async_run_evaluation("restart")
        assert len(calls) == call_count
    finally:
        await restored.async_shutdown()


@pytest.mark.parametrize(("humidity", "expected_mode"), [("61", "cool"), ("70", "dry")])
async def test_comfort_prompt_starts_best_mode_as_manual_timer(
    hass, coord_factory, virtual_climates, humidity, expected_mode
) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import (
        ACTION_COMFORT_COOL,
        CONF_NOTIFICATION_SERVICE,
        EVENT_MOBILE_APP_ACTION,
        NOTIFICATION_TAG_COMFORT,
        ControlMode,
    )

    calls = async_mock_service(hass, "notify", "mobile_app_test")
    (climate,) = await virtual_climates()
    hass.states.async_set("zone.home", "1")
    coordinator = await coord_factory(
        climate_entity=climate.entity_id,
        generation="0",
        humidity=humidity,
        temperature="26",
        options={CONF_NOTIFICATION_SERVICE: "notify.mobile_app_test"},
    )
    coordinator.only_cool_when_home = True
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    await coordinator.async_run_evaluation("arrival", prompt_service="notify.mobile_app_test")

    prompts = [call for call in calls if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_COMFORT]
    assert len(prompts) == 1
    assert prompts[0].data["data"]["actions"][0]["action"] == ACTION_COMFORT_COOL
    assert prompts[0].data["data"]["actions"][0]["title"] == f"Run {expected_mode.title()} for 1 hour"

    hass.bus.async_fire(EVENT_MOBILE_APP_ACTION, {"action": ACTION_COMFORT_COOL})
    await hass.async_block_till_done()

    assert hass.states.get(climate.entity_id).state == expected_mode
    assert coordinator.data.mode is not None
    assert coordinator.data.timer_finishes_at is not None
    assert not coordinator.data.auto_mode
    live_updates = [call for call in calls if call.data.get("data", {}).get("live_update") is True]
    assert len(live_updates) == 1
    assert live_updates[0].data["data"]["chronometer"] is True


async def test_comfort_prompt_resets_only_after_eligibility_changes(
    hass, coord_factory, freezer, virtual_climates
) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_fire_time_changed, async_mock_service

    from custom_components.home_rules.const import (
        CONF_NOTIFICATION_SERVICE,
        NOTIFICATION_TAG_COMFORT,
        ControlMode,
    )

    calls = async_mock_service(hass, "notify", "mobile_app_test")
    (climate,) = await virtual_climates()
    hass.states.async_set("zone.home", "1")
    coordinator = await coord_factory(
        climate_entity=climate.entity_id,
        generation="0",
        temperature="26",
        options={CONF_NOTIFICATION_SERVICE: "notify.mobile_app_test"},
    )
    coordinator.only_cool_when_home = True
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    await coordinator.async_run_evaluation("arrival", prompt_service="notify.mobile_app_test")
    assert len([call for call in calls if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_COMFORT]) == 1

    hass.states.async_set("zone.home", "0")
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    hass.states.async_set("zone.home", "1")
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    await coordinator.async_run_evaluation("arrival", prompt_service="notify.mobile_app_test")

    prompts = [
        call
        for call in calls
        if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_COMFORT
        and call.data.get("message") != "clear_notification"
    ]
    assert len(prompts) == 2


async def test_startup_person_state_does_not_schedule_arrival_prompt(hass, coord_factory, monkeypatch) -> None:
    from homeassistant.core import Event, EventStateChangedData
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_NOTIFICATION_SERVICE

    calls = async_mock_service(hass, "notify", "mobile_app_hippo16s")
    hass.states.async_set("person.camille", "home", {"source": "device_tracker.camilles_phone"})
    coordinator = await coord_factory(
        options={CONF_NOTIFICATION_SERVICE: "notify.mobile_app_hippo16s"},
    )

    old = None
    new = hass.states.get("person.camille")
    assert new is not None
    event = Event(
        "state_changed",
        EventStateChangedData(entity_id="person.camille", old_state=old, new_state=new),
    )
    coordinator._async_handle_occupancy_change(event)

    assert coordinator._arrival_tasks == {}
    assert not calls


async def test_poll_does_not_create_arrival_prompt_while_already_home(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import (
        CONF_NOTIFICATION_SERVICE,
        NOTIFICATION_TAG_COMFORT,
        ControlMode,
    )

    calls = async_mock_service(hass, "notify", "mobile_app_hippo16s")
    hass.states.async_set("zone.home", "1")
    coordinator = await coord_factory(
        climate="off",
        generation="0",
        temperature="26",
        options={CONF_NOTIFICATION_SERVICE: "notify.mobile_app_hippo16s"},
    )
    coordinator.only_cool_when_home = True
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    await coordinator.async_run_evaluation("poll")

    assert not [call for call in calls if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_COMFORT]


async def test_occupancy_change_requires_one_continuous_minute(hass, coord_factory, freezer) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_fire_time_changed, async_mock_service

    from custom_components.home_rules.const import ControlMode

    starts = async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    hass.states.async_set("zone.home", "0")
    coordinator = await coord_factory()
    coordinator.only_cool_when_home = True
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")

    hass.states.async_set("zone.home", "1")
    await hass.async_block_till_done()
    assert not starts

    freezer.tick(timedelta(seconds=59))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert not starts

    hass.states.async_set("zone.home", "0")
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=2))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert not starts

    freezer.tick(timedelta(seconds=59))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert not starts

    freezer.tick(timedelta(seconds=1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert not starts

    hass.states.async_set("zone.home", "1")
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert len(starts) == 1
    assert coordinator.last_evaluation["trigger"] == "occupancy"


async def test_comfort_action_waits_for_delayed_climate_state(hass, coord_factory) -> None:
    from datetime import timedelta

    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import (
        ACTION_COMFORT_COOL,
        CONF_NOTIFICATION_SERVICE,
        EVENT_MOBILE_APP_ACTION,
        ControlMode,
    )

    async_mock_service(hass, "climate", "set_hvac_mode")
    calls = async_mock_service(hass, "notify", "mobile_app_test")
    hass.states.async_set("zone.home", "1")
    coordinator = await coord_factory(
        climate="off",
        generation="0",
        temperature="26",
        options={CONF_NOTIFICATION_SERVICE: "notify.mobile_app_test"},
    )
    coordinator.only_cool_when_home = True
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    await coordinator.async_run_evaluation("arrival", prompt_service="notify.mobile_app_test")

    hass.bus.async_fire(EVENT_MOBILE_APP_ACTION, {"action": ACTION_COMFORT_COOL})
    await hass.async_block_till_done()
    assert coordinator._notifications.comfort_action_pending
    assert coordinator._aircon_timer_finishes_at is None
    assert coordinator._session.last.value == "Off"

    hass.states.async_set("climate.test", "cool")
    await hass.async_block_till_done()
    state = hass.states.get("climate.test")
    assert state is not None
    assert coordinator._aircon_run_started_at == state.last_changed
    assert coordinator._aircon_timer_finishes_at == state.last_changed + timedelta(minutes=60)
    assert coordinator.data.mode.value == "Timer"
    assert not coordinator.data.auto_mode
    assert not coordinator._notifications.comfort_action_pending
    assert any(call.data.get("data", {}).get("live_update") is True for call in calls)


async def test_arrival_prompt_and_timer_use_configured_hippo_service(hass, coord_factory, monkeypatch) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import (
        ACTION_COMFORT_COOL,
        CONF_COMFORT_NOTIFICATION_SERVICE,
        CONF_NOTIFICATION_SERVICE,
        EVENT_MOBILE_APP_ACTION,
        NOTIFICATION_TAG_COMFORT,
        NOTIFICATION_TAG_TIMER,
        ControlMode,
    )

    release = asyncio.Event()
    original_sleep = asyncio.sleep

    async def wait_for_arrival(_: float) -> None:
        await release.wait()

    monkeypatch.setattr("custom_components.home_rules.coordinator.asyncio.sleep", wait_for_arrival)
    debug = async_mock_service(hass, "notify", "mobile_app_hippo16s")
    camille = async_mock_service(hass, "notify", "mobile_app_camilles_phone")
    family = async_mock_service(hass, "notify", "family")
    async_mock_service(hass, "climate", "turn_off")
    hass.states.async_set("person.camille", "not_home", {"source": "device_tracker.camilles_phone"})
    hass.states.async_set("zone.home", "0")
    coordinator = await coord_factory(
        climate="off",
        generation="0",
        temperature="26",
        options={
            CONF_NOTIFICATION_SERVICE: "notify.mobile_app_hippo16s",
            CONF_COMFORT_NOTIFICATION_SERVICE: "notify.mobile_app_hippo16s",
        },
    )
    coordinator.only_cool_when_home = True
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")

    hass.states.async_set("person.camille", "home", {"source": "device_tracker.camilles_phone"})
    hass.states.async_set("zone.home", "1")
    await original_sleep(0)
    assert not camille
    assert not family
    arrival_task = next(iter(coordinator._arrival_tasks.values()))

    release.set()
    await arrival_task
    await hass.async_block_till_done()
    hippo_prompts = [call for call in debug if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_COMFORT]
    assert len(hippo_prompts) == 1
    assert not [call for call in camille if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_COMFORT]
    assert not [call for call in family if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_COMFORT]

    hass.bus.async_fire(EVENT_MOBILE_APP_ACTION, {"action": ACTION_COMFORT_COOL})
    await hass.async_block_till_done()
    hass.states.async_set("climate.test", "cool")
    await hass.async_block_till_done()
    assert (
        len(
            [
                call
                for call in debug
                if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER
                and call.data.get("data", {}).get("live_update") is True
            ]
        )
        == 1
    )
    assert not [
        call
        for call in family
        if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER
        and call.data.get("data", {}).get("live_update") is True
    ]
    assert not [
        call
        for call in camille
        if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER
        and call.data.get("data", {}).get("live_update") is True
    ]


async def test_comfort_prompt_waits_for_minimum_off_time(hass, coord_factory, freezer) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_NOTIFICATION_SERVICE, NOTIFICATION_TAG_COMFORT, ControlMode

    calls = async_mock_service(hass, "notify", "mobile_app_hippo16s")
    hass.states.async_set("zone.home", "1")
    coordinator = await coord_factory(
        climate="off",
        generation="0",
        temperature="26",
        options={CONF_NOTIFICATION_SERVICE: "notify.mobile_app_hippo16s"},
    )
    coordinator.only_cool_when_home = True
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    coordinator._session.record_stop(dt_util.utcnow().timestamp(), coordinator.parameters.reactivate_delay)
    await coordinator.async_run_evaluation("poll")
    assert not [call for call in calls if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_COMFORT]

    freezer.tick(timedelta(minutes=coordinator.parameters.reactivate_delay))
    await coordinator.async_run_evaluation("arrival", prompt_service="notify.mobile_app_hippo16s")
    assert len([call for call in calls if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_COMFORT]) == 1


async def test_departure_defers_stop_and_rechecks_at_short_cycle_deadline(
    hass, coord_factory, freezer, virtual_climates
) -> None:
    from datetime import timedelta

    from homeassistant.components.climate import HVACMode
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_fire_time_changed, async_mock_service

    from custom_components.home_rules.const import (
        CONF_COMFORT_NOTIFICATION_SERVICE,
        NOTIFICATION_TAG_PENDING,
        ControlMode,
    )
    from custom_components.home_rules.rules import HomeOutput

    calls = async_mock_service(hass, "notify", "family")
    (climate,) = await virtual_climates()
    hass.states.async_set("zone.home", "1")
    coordinator = await coord_factory(
        climate_entity=climate.entity_id,
        options={CONF_COMFORT_NOTIFICATION_SERVICE: "notify.family"},
    )
    coordinator.only_cool_when_home = True
    coordinator._session.reactivate_at = 0
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    await hass.async_block_till_done()
    assert hass.states.get(climate.entity_id).state == HVACMode.COOL, {
        "reason": coordinator.last_evaluation["reason"],
        "reactivate_at": coordinator._session.reactivate_at,
        "now": dt_util.utcnow().timestamp(),
    }

    hass.states.async_set("zone.home", "0")
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get(climate.entity_id).state == HVACMode.COOL
    assert coordinator.last_evaluation["adjustment"] == HomeOutput.NO_CHANGE.value
    pending_action = coordinator._session.pending_action
    assert pending_action is HomeOutput.OFF
    pending = [
        call
        for call in calls
        if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_PENDING
        and call.data.get("title") == "Aircon off pending"
    ]
    assert len(pending) == 1

    hass.states.async_set("zone.home", "1")
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    pending_action = coordinator._session.pending_action
    assert pending_action is None
    assert any(
        call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_PENDING
        and call.data.get("message") == "clear_notification"
        for call in calls
    )

    hass.states.async_set("zone.home", "0")
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    pending_action = coordinator._session.pending_action
    assert pending_action is HomeOutput.OFF
    freezer.tick(timedelta(minutes=coordinator.parameters.reactivate_delay))
    coordinator._async_handle_pending_action(dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get(climate.entity_id).state == HVACMode.OFF
    assert coordinator.last_evaluation["adjustment"] == HomeOutput.OFF.value
    pending_action = coordinator._session.pending_action
    assert pending_action is None
    assert any(
        call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_PENDING
        and call.data.get("message") == "clear_notification"
        for call in calls
    )


async def test_live_activity_uses_one_countdown_and_clears_at_off(hass, coord_factory, virtual_climates) -> None:
    from homeassistant.components.climate import HVACMode
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import (
        CONF_NOTIFICATION_SERVICE,
        NOTIFICATION_TAG_TIMER,
        ControlMode,
    )

    calls = async_mock_service(hass, "notify", "mobile_app_test")
    (climate,) = await virtual_climates()
    coordinator = await coord_factory(
        climate_entity=climate.entity_id,
        generation="0",
        options={CONF_NOTIFICATION_SERVICE: "notify.mobile_app_test"},
    )
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    await hass.services.async_call(
        "climate", "set_hvac_mode", {"entity_id": climate.entity_id, "hvac_mode": HVACMode.COOL}, blocking=True
    )
    await hass.async_block_till_done()
    await coordinator.async_run_evaluation("poll")
    await coordinator.async_run_evaluation("poll")

    live_updates = [
        call
        for call in calls
        if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER
        and call.data["data"].get("live_update") is True
    ]
    assert len(live_updates) == 1
    deadline = coordinator.data.timer_finishes_at
    assert deadline is not None
    assert live_updates[0].data["data"]["when"] == int(deadline.timestamp())
    assert live_updates[0].data["data"]["when_relative"] is False
    assert live_updates[0].data["data"]["notification_icon_color"] == "#F9A825"

    await hass.services.async_call("climate", "turn_off", {"entity_id": climate.entity_id}, blocking=True)
    await hass.async_block_till_done()
    clears = [
        call
        for call in calls
        if call.data.get("message") == "clear_notification"
        and call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER
    ]
    assert len(clears) == 1


async def test_full_status_enriches_only_selected_recipient(hass, coord_factory, virtual_climates) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import (
        CONF_COMFORT_NOTIFICATION_SERVICE,
        CONF_FULL_STATUS_NOTIFICATION_SERVICES,
        NOTIFICATION_TAG_TIMER,
    )
    from custom_components.home_rules.rules import HomeOutput

    family = async_mock_service(hass, "notify", "family")
    hippo = async_mock_service(hass, "notify", "mobile_app_hippo16s")
    (climate,) = await virtual_climates()
    hass.states.async_set("sensor.battery_soc", "83", {"unit_of_measurement": "%"})
    coordinator = await coord_factory(
        climate_entity=climate.entity_id,
        temperature="26",
        options={
            CONF_COMFORT_NOTIFICATION_SERVICE: "notify.family",
            CONF_FULL_STATUS_NOTIFICATION_SERVICES: ["notify.mobile_app_hippo16s"],
        },
        extra_data={"battery_soc_entity_id": "sensor.battery_soc"},
    )
    hass.states.async_set(climate.entity_id, "cool")
    await coordinator.async_run_evaluation("startup")
    assert coordinator.data.adjustment is HomeOutput.TIMER

    compact = [call for call in family if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER]
    full = [call for call in hippo if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER]
    assert len(compact) == 1
    assert compact[0].data["title"] == "Cooling"
    assert len(full) == 1
    assert full[0].data["title"] == "Cooling"
    assert full[0].data["message"].startswith("Timer off by ")
    assert full[0].data["data"]["critical_text"] == "26°C · 🔋︎83%"
    assert full[0].data["data"]["chronometer"] is True
    assert full[0].data["data"]["notification_icon_color"] == "#F9A825"

    await coordinator.async_run_evaluation("poll")
    assert len([call for call in hippo if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER]) == 2


async def test_full_status_activity_tracks_automatic_run(hass, coord_factory, virtual_climates) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import (
        CONF_FULL_STATUS_NOTIFICATION_SERVICES,
        NOTIFICATION_TAG_TIMER,
        ControlMode,
    )
    from custom_components.home_rules.rules import HomeOutput

    hippo = async_mock_service(hass, "notify", "mobile_app_hippo16s")
    (climate,) = await virtual_climates()
    coordinator = await coord_factory(
        climate_entity=climate.entity_id,
        options={CONF_FULL_STATUS_NOTIFICATION_SERVICES: ["notify.mobile_app_hippo16s"]},
    )
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    coordinator.stop_at_comfort_temperature = True
    await coordinator.async_run_evaluation("startup")
    assert coordinator.data.adjustment is HomeOutput.COOL

    full = [call for call in hippo if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER]
    assert len(full) == 1
    assert full[0].data["title"] == "Cooling"
    assert full[0].data["message"] == "Off: 22° / solar loss"
    assert full[0].data["data"]["critical_text"] == "25°C · unknown"
    assert "chronometer" not in full[0].data["data"]

    await hass.services.async_call("climate", "turn_off", {"entity_id": climate.entity_id}, blocking=True)
    await hass.async_block_till_done()
    completion = [
        call
        for call in hippo
        if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER and call.data.get("title") == "Aircon off"
    ]
    assert len(completion) == 1
    assert "actions" not in completion[0].data["data"]
    assert completion[0].data["message"] == "Warm 25°C · Battery unknown"
    assert "progress" not in completion[0].data["data"]
    assert completion[0].data["data"]["notification_icon_color"] == "#607D8B"


async def test_full_status_activity_omits_normal_solar_shade(hass, coord_factory) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import (
        CONF_FULL_STATUS_NOTIFICATION_SERVICES,
        CONF_SHADE_AFTERNOON_COVER_ENTITY_ID,
        CONF_SHADE_MORNING_COVER_ENTITY_ID,
        CONF_SHADE_ROOM_IN_USE_ENTITY_ID,
        NOTIFICATION_TAG_TIMER,
        ControlMode,
    )

    hass.states.async_set(
        "sun.sun",
        "above_horizon",
        {"azimuth": 80, "elevation": 50, "rising": True},
    )
    hass.states.async_set("cover.verandah", "open", {"current_position": 100})
    hass.states.async_set("cover.backyard", "open", {"current_position": 100})
    hass.states.async_set("media_player.sun_room", "off")
    hippo = async_mock_service(hass, "notify", "mobile_app_hippo16s")
    async_mock_service(hass, "cover", "set_cover_position")
    coordinator = await coord_factory(
        options={
            CONF_SHADE_MORNING_COVER_ENTITY_ID: "cover.verandah",
            CONF_SHADE_AFTERNOON_COVER_ENTITY_ID: "cover.backyard",
            CONF_SHADE_ROOM_IN_USE_ENTITY_ID: "media_player.sun_room",
            CONF_FULL_STATUS_NOTIFICATION_SERVICES: ["notify.mobile_app_hippo16s"],
        }
    )
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    coordinator.automatic_sun_shading = True

    await coordinator.async_run_shade_evaluation("test")

    full = [call for call in hippo if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER]
    assert full == []


async def test_evening_restore_live_activity_expires_after_fifteen_minutes(hass, coord_factory, freezer) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import (
        CONF_FULL_STATUS_NOTIFICATION_SERVICES,
        CONF_SHADE_AFTERNOON_COVER_ENTITY_ID,
        CONF_SHADE_ENABLED,
        CONF_SHADE_MORNING_COVER_ENTITY_ID,
        CONF_SHADE_ROOM_IN_USE_ENTITY_ID,
        NOTIFICATION_TAG_TIMER,
        ControlMode,
    )

    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 264, "elevation": 20, "rising": False})
    hass.states.async_set("cover.verandah", "open", {"current_position": 100, "friendly_name": "Verandah"})
    hass.states.async_set("cover.backyard", "closed", {"current_position": 0, "friendly_name": "Backyard"})
    hass.states.async_set("media_player.sun_room", "off")
    hippo = async_mock_service(hass, "notify", "mobile_app_hippo16s")
    async_mock_service(hass, "cover", "set_cover_position")
    coordinator = await coord_factory(
        options={
            CONF_SHADE_MORNING_COVER_ENTITY_ID: "cover.verandah",
            CONF_SHADE_AFTERNOON_COVER_ENTITY_ID: "cover.backyard",
            CONF_SHADE_ROOM_IN_USE_ENTITY_ID: "media_player.sun_room",
            CONF_FULL_STATUS_NOTIFICATION_SERVICES: ["notify.mobile_app_hippo16s"],
        }
    )
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_set_control(CONF_SHADE_ENABLED, True)
    coordinator._shade.observed_phase = "afternoon"
    coordinator._shade.observed_phase_at = dt_util.utcnow().timestamp()

    await coordinator.async_run_shade_evaluation("state:sun.sun")

    updates = [
        call
        for call in hippo
        if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER
        and call.data.get("message") != "clear_notification"
    ]
    assert len(updates) == 1
    assert updates[0].data["message"] == "Recommend: Open Backyard"
    assert updates[0].data["data"]["silent"] is False

    freezer.tick(delta=timedelta(minutes=16))
    await coordinator.async_run_shade_evaluation("shade_prompt_expiry")

    assert coordinator._shade.recommendation() is None
    assert any(
        call.data.get("message") == "clear_notification"
        and call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER
        for call in hippo
    )


async def test_evening_restore_live_activity_resumes_silently_after_restart(hass, coord_factory) -> None:
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import (
        CONF_FULL_STATUS_NOTIFICATION_SERVICES,
        CONF_SHADE_AFTERNOON_COVER_ENTITY_ID,
        CONF_SHADE_ENABLED,
        CONF_SHADE_MORNING_COVER_ENTITY_ID,
        CONF_SHADE_ROOM_IN_USE_ENTITY_ID,
        NOTIFICATION_TAG_TIMER,
        ControlMode,
    )
    from custom_components.home_rules.coordinator import HomeRulesCoordinator

    hass.states.async_set("sun.sun", "above_horizon", {"azimuth": 264, "elevation": 20, "rising": False})
    hass.states.async_set("cover.verandah", "open", {"current_position": 100, "friendly_name": "Verandah"})
    hass.states.async_set("cover.backyard", "closed", {"current_position": 0, "friendly_name": "Backyard"})
    hass.states.async_set("media_player.sun_room", "off")
    hippo = async_mock_service(hass, "notify", "mobile_app_hippo16s")
    async_mock_service(hass, "cover", "set_cover_position")
    coordinator = await coord_factory(
        options={
            CONF_SHADE_MORNING_COVER_ENTITY_ID: "cover.verandah",
            CONF_SHADE_AFTERNOON_COVER_ENTITY_ID: "cover.backyard",
            CONF_SHADE_ROOM_IN_USE_ENTITY_ID: "media_player.sun_room",
            CONF_FULL_STATUS_NOTIFICATION_SERVICES: ["notify.mobile_app_hippo16s"],
        }
    )
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_set_control(CONF_SHADE_ENABLED, True)
    coordinator._shade.observed_phase = "afternoon"
    coordinator._shade.observed_phase_at = dt_util.utcnow().timestamp()
    await coordinator.async_run_shade_evaluation("state:sun.sun")
    await coordinator.async_shutdown()
    hippo.clear()

    restored = HomeRulesCoordinator(hass, coordinator.config_entry)
    try:
        await restored.async_initialize()
        await restored.async_run_shade_evaluation("restart")

        updates = [
            call
            for call in hippo
            if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER
            and call.data.get("message") != "clear_notification"
        ]
        assert len(updates) == 1
        assert updates[0].data["message"] == "Recommend: Open Backyard"
        assert updates[0].data["data"]["silent"] is True
    finally:
        await restored.async_shutdown()


async def test_live_activity_uses_low_battery_glyph(hass, coord_factory, virtual_climates) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import (
        CONF_FULL_STATUS_NOTIFICATION_SERVICES,
        NOTIFICATION_TAG_TIMER,
        ControlMode,
    )

    hippo = async_mock_service(hass, "notify", "mobile_app_hippo16s")
    (climate,) = await virtual_climates()
    hass.states.async_set("sensor.battery_soc", "42", {"unit_of_measurement": "%"})
    coordinator = await coord_factory(
        climate_entity=climate.entity_id,
        options={CONF_FULL_STATUS_NOTIFICATION_SERVICES: ["notify.mobile_app_hippo16s"]},
        extra_data={"battery_soc_entity_id": "sensor.battery_soc"},
    )
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")

    running = [call for call in hippo if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER]
    assert running[-1].data["data"]["critical_text"] == "25°C · 🪫42%"


async def test_live_activity_migrates_to_new_comfort_service(hass, coord_factory, virtual_climates) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import (
        CONF_COMFORT_NOTIFICATION_SERVICE,
        CONF_NOTIFICATION_SERVICE,
        NOTIFICATION_TAG_TIMER,
    )
    from custom_components.home_rules.coordinator import HomeRulesCoordinator

    debug = async_mock_service(hass, "notify", "mobile_app_debug")
    family = async_mock_service(hass, "notify", "family")
    (climate,) = await virtual_climates()
    coordinator = await coord_factory(
        climate_entity=climate.entity_id,
        options={
            CONF_NOTIFICATION_SERVICE: "notify.mobile_app_debug",
            CONF_COMFORT_NOTIFICATION_SERVICE: "notify.family",
        },
    )
    coordinator._aircon_run_started_at = dt_util.utcnow()
    coordinator._aircon_timer_finishes_at = dt_util.utcnow() + timedelta(minutes=60)
    coordinator._notifications.live_activity_active = True
    coordinator._notifications.live_activity_mode = "cool"
    coordinator._notifications.live_activity_service = "notify.mobile_app_debug"
    await coordinator._save_state()
    await coordinator.async_shutdown()

    restored = HomeRulesCoordinator(hass, coordinator.config_entry)
    try:
        await restored.async_initialize()
        hass.states.async_set(climate.entity_id, "cool")
        await restored.async_run_evaluation("restart")
        debug_clears = [
            call
            for call in debug
            if call.data.get("message") == "clear_notification"
            and call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER
        ]
        family_updates = [
            call
            for call in family
            if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER
            and call.data.get("data", {}).get("live_update") is True
        ]
        assert len(debug_clears) == 1
        assert len(family_updates) == 1
    finally:
        await restored.async_shutdown()


async def test_timer_extension_adds_fifteen_minutes_without_restarting(hass, coord_factory, virtual_climates) -> None:
    from datetime import timedelta

    from homeassistant.components.climate import HVACMode
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import (
        ACTION_TIMER_EXTEND,
        CONF_COMFORT_NOTIFICATION_SERVICE,
        EVENT_MOBILE_APP_ACTION,
        NOTIFICATION_TAG_TIMER,
    )

    calls = async_mock_service(hass, "notify", "family")
    (climate,) = await virtual_climates()
    coordinator = await coord_factory(
        climate_entity=climate.entity_id,
        options={CONF_COMFORT_NOTIFICATION_SERVICE: "notify.family"},
    )
    hass.states.async_set(climate.entity_id, "cool")
    await coordinator.async_run_evaluation("startup")
    deadline = coordinator._aircon_timer_finishes_at
    assert deadline is not None

    hass.bus.async_fire(EVENT_MOBILE_APP_ACTION, {"action": ACTION_TIMER_EXTEND})
    await hass.async_block_till_done()

    assert coordinator._aircon_timer_finishes_at == deadline + timedelta(minutes=15)
    assert hass.states.get(climate.entity_id).state == HVACMode.COOL
    extension_updates = [
        call
        for call in calls
        if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER
        and call.data.get("data", {}).get("live_update") is True
    ]
    assert extension_updates[-1].data["data"]["actions"][0]["action"] == ACTION_TIMER_EXTEND


async def test_timer_deadline_aligns_to_regular_evaluation_cycle(coord_factory, freezer) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    from custom_components.home_rules.const import CONF_AIRCON_TIMER_DURATION, ControlMode
    from custom_components.home_rules.rules import HomeOutput

    coordinator = await coord_factory(climate="off", generation="0", options={CONF_AIRCON_TIMER_DURATION: 60})
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("poll")
    poll_at = dt_util.parse_datetime(coordinator.last_evaluation["time"])
    assert poll_at is not None
    freezer.tick(timedelta(seconds=37))
    hass_state = coordinator.hass.states.get("climate.test")
    assert hass_state is not None

    coordinator.hass.states.async_set("climate.test", "cool")
    await coordinator.hass.async_block_till_done()
    assert coordinator.data.adjustment is HomeOutput.TIMER
    assert coordinator._aircon_timer_finishes_at == poll_at + timedelta(minutes=63)


async def test_timer_completion_stays_for_five_minutes_before_clear(
    hass, coord_factory, freezer, virtual_climates
) -> None:
    from datetime import timedelta

    from homeassistant.components.climate import HVACMode
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import (
        CONF_AIRCON_TIMER_DURATION,
        CONF_COMFORT_NOTIFICATION_SERVICE,
        NOTIFICATION_TAG_TIMER,
        ControlMode,
    )

    calls = async_mock_service(hass, "notify", "family")
    (climate,) = await virtual_climates()
    coordinator = await coord_factory(
        climate_entity=climate.entity_id,
        generation="0",
        options={
            CONF_AIRCON_TIMER_DURATION: 1,
            CONF_COMFORT_NOTIFICATION_SERVICE: "notify.family",
        },
    )
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("startup")
    await hass.services.async_call(
        "climate", "set_hvac_mode", {"entity_id": climate.entity_id, "hvac_mode": HVACMode.COOL}, blocking=True
    )
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=coordinator.parameters.reactivate_delay))
    await coordinator.async_run_evaluation("poll")
    await hass.async_block_till_done()

    completed = [
        call
        for call in calls
        if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER and call.data.get("title") == "Aircon off"
    ]
    assert len(completed) == 1
    assert "actions" not in completed[0].data["data"]
    assert "Warm 25°C" in completed[0].data["message"]
    assert "Battery unknown" in completed[0].data["message"]
    assert "progress" not in completed[0].data["data"]
    assert completed[0].data["data"]["notification_icon_color"] == "#607D8B"
    assert hass.states.get(climate.entity_id).state == HVACMode.OFF

    freezer.tick(timedelta(minutes=5))
    cleanup = coordinator._notifications.live_activity_cleanup_task
    assert cleanup is not None
    cleanup.cancel()
    await asyncio.gather(cleanup, return_exceptions=True)
    await coordinator._notifications.clear_completed_live_activity(0)
    clears = [
        call
        for call in calls
        if call.data.get("data", {}).get("tag") == NOTIFICATION_TAG_TIMER
        and call.data.get("message") == "clear_notification"
    ]
    assert len(clears) == 2
    assert coordinator._notifications.live_activity_completed_at is None


@pytest.mark.parametrize("notify", [False, True])
@pytest.mark.parametrize("stop", [False, True])
async def test_automatic_target_alert_is_optional_information_only(
    hass, coord_factory, virtual_climates, notify, stop
) -> None:
    from pytest_homeassistant.common import async_mock_service

    from custom_components.home_rules.const import CONF_NOTIFICATION_SERVICE, ControlMode

    notifications = async_mock_service(hass, "notify", "mobile_app_test")
    (climate,) = await virtual_climates()
    coordinator = await coord_factory(
        climate_entity=climate.entity_id, options={CONF_NOTIFICATION_SERVICE: "notify.mobile_app_test"}
    )
    coordinator.stop_at_comfort_temperature = stop
    coordinator.automatic_target_notifications = notify
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("poll")
    coordinator._session.reactivate_at = 0
    hass.states.async_set("sensor.temperature", "22", {"unit_of_measurement": "°C"})
    await coordinator.async_run_evaluation("poll")

    target_alerts = [call for call in notifications if call.data["title"] == "Aircon target reached"]
    assert len(target_alerts) == int(notify)
    assert all("data" not in call.data for call in target_alerts)
    assert (hass.states.get(climate.entity_id).state == "off") is stop
    assert coordinator.data.timer_finishes_at is None
