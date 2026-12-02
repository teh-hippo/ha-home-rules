"""Config and options flow tests for Home Rules."""

from __future__ import annotations

from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType


def _seed_valid_states(hass: HomeAssistant) -> None:
    hass.states.async_set("climate.ac", "off")
    hass.states.async_set("sensor.solar_generation", "6000", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.grid_usage", "0", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.temp", "25", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.humidity", "40", {"unit_of_measurement": "%"})


async def _start_user_flow(hass: HomeAssistant) -> ConfigFlowResult:
    from custom_components.home_rules.const import DOMAIN

    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})


async def _move_to_solar_step(hass: HomeAssistant) -> ConfigFlowResult:
    from custom_components.home_rules.const import CONF_CLIMATE_ENTITY_ID

    _seed_valid_states(hass)
    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_CLIMATE_ENTITY_ID: "climate.ac"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "solar"
    return result


async def _move_to_comfort_step(hass: HomeAssistant) -> ConfigFlowResult:
    from custom_components.home_rules.const import CONF_GENERATION_ENTITY_ID, CONF_GRID_ENTITY_ID

    result = await _move_to_solar_step(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_GENERATION_ENTITY_ID: "sensor.solar_generation", CONF_GRID_ENTITY_ID: "sensor.grid_usage"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "comfort"
    return result


async def test_config_flow_happy_path_creates_entry(hass) -> None:
    from custom_components.home_rules.const import (
        CONF_AIRCON_TIMER_DURATION,
        CONF_CLIMATE_ENTITY_ID,
        CONF_EVAL_INTERVAL,
        CONF_GENERATION_COOL_THRESHOLD,
        CONF_GENERATION_DRY_THRESHOLD,
        CONF_GENERATION_ENTITY_ID,
        CONF_GRID_ENTITY_ID,
        CONF_GRID_USAGE_DELAY,
        CONF_HUMIDITY_ENTITY_ID,
        CONF_REACTIVATE_DELAY_MINUTES,
        CONF_SMOOTHING_WINDOW,
        CONF_SOLAR_RUN_ON_MINUTES,
        CONF_TEMPERATURE_ENTITY_ID,
        DEFAULT_AIRCON_TIMER_DURATION,
        DEFAULT_EVAL_INTERVAL,
        DEFAULT_GENERATION_COOL_THRESHOLD,
        DEFAULT_GENERATION_DRY_THRESHOLD,
        DEFAULT_GRID_USAGE_DELAY,
        DEFAULT_REACTIVATE_DELAY_MINUTES,
        DEFAULT_SMOOTHING_WINDOW,
        DEFAULT_SOLAR_RUN_ON_MINUTES,
    )

    result = await _move_to_comfort_step(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_TEMPERATURE_ENTITY_ID: "sensor.temp", CONF_HUMIDITY_ENTITY_ID: "sensor.humidity"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Home Rules"
    assert result["data"] == {
        CONF_CLIMATE_ENTITY_ID: "climate.ac",
        CONF_GENERATION_ENTITY_ID: "sensor.solar_generation",
        CONF_GRID_ENTITY_ID: "sensor.grid_usage",
        CONF_TEMPERATURE_ENTITY_ID: "sensor.temp",
        CONF_HUMIDITY_ENTITY_ID: "sensor.humidity",
    }
    assert result["options"] == {
        CONF_AIRCON_TIMER_DURATION: DEFAULT_AIRCON_TIMER_DURATION,
        CONF_EVAL_INTERVAL: DEFAULT_EVAL_INTERVAL,
        CONF_GENERATION_COOL_THRESHOLD: DEFAULT_GENERATION_COOL_THRESHOLD,
        CONF_GENERATION_DRY_THRESHOLD: DEFAULT_GENERATION_DRY_THRESHOLD,
        CONF_GRID_USAGE_DELAY: DEFAULT_GRID_USAGE_DELAY,
        CONF_REACTIVATE_DELAY_MINUTES: DEFAULT_REACTIVATE_DELAY_MINUTES,
        CONF_SOLAR_RUN_ON_MINUTES: DEFAULT_SOLAR_RUN_ON_MINUTES,
        CONF_SMOOTHING_WINDOW: DEFAULT_SMOOTHING_WINDOW,
    }


async def test_config_flow_rejects_missing_entities(hass) -> None:
    from custom_components.home_rules.const import CONF_CLIMATE_ENTITY_ID

    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_CLIMATE_ENTITY_ID: "climate.missing"})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "entity_not_found"}


async def test_config_flow_rejects_invalid_power_unit(hass) -> None:
    from custom_components.home_rules.const import CONF_GENERATION_ENTITY_ID, CONF_GRID_ENTITY_ID

    result = await _move_to_solar_step(hass)
    hass.states.async_set("sensor.bad_power", "1", {"unit_of_measurement": "kWh"})
    invalid_power = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_GENERATION_ENTITY_ID: "sensor.bad_power", CONF_GRID_ENTITY_ID: "sensor.grid_usage"})
    assert invalid_power["errors"] == {"base": "invalid_power_unit"}


async def test_config_flow_aborts_when_already_configured(hass) -> None:
    from pytest_homeassistant.common import MockConfigEntry

    from custom_components.home_rules.const import DOMAIN

    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, data={})
    entry.add_to_hass(hass)
    result = await _start_user_flow(hass)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] in {"already_configured", "single_instance_allowed"}


def test_validate_entities_covers_all_custom_errors(hass) -> None:
    from custom_components.home_rules.config_flow import _validate_entities
    from custom_components.home_rules.const import CONF_CLIMATE_ENTITY_ID, CONF_GENERATION_ENTITY_ID, CONF_GRID_ENTITY_ID, CONF_HUMIDITY_ENTITY_ID, CONF_TEMPERATURE_ENTITY_ID

    hass.states.async_set("climate.ok", "off")
    hass.states.async_set("sensor.ok", "1", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.home_rules_mode", "off", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.bad_power", "1", {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.temp", "25", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.humidity", "40", {"unit_of_measurement": "%"})
    hass.states.async_set("sensor.not_climate", "off")
    hass.states.async_set("timer.not_sensor", "idle")
    assert _validate_entities(hass, {CONF_CLIMATE_ENTITY_ID: "sensor.not_climate"}, required_keys=[CONF_CLIMATE_ENTITY_ID]) == {"base": "invalid_climate_entity"}
    assert _validate_entities(
        hass, {CONF_GENERATION_ENTITY_ID: "sensor.home_rules_mode", CONF_GRID_ENTITY_ID: "sensor.ok"}, required_keys=[CONF_GENERATION_ENTITY_ID, CONF_GRID_ENTITY_ID]
    ) == {"base": "invalid_entity_selection"}
    assert _validate_entities(
        hass, {CONF_GENERATION_ENTITY_ID: "sensor.bad_power", CONF_GRID_ENTITY_ID: "sensor.ok"}, required_keys=[CONF_GENERATION_ENTITY_ID, CONF_GRID_ENTITY_ID]
    ) == {"base": "invalid_power_unit"}
    assert _validate_entities(
        hass, {CONF_TEMPERATURE_ENTITY_ID: "timer.not_sensor", CONF_HUMIDITY_ENTITY_ID: "sensor.humidity"}, required_keys=[CONF_TEMPERATURE_ENTITY_ID, CONF_HUMIDITY_ENTITY_ID]
    ) == {"base": "invalid_sensor_entity"}


def _valid_options_input() -> dict[str, str | int | float | list[str] | dict[str, str]]:
    from custom_components.home_rules.const import (
        CONF_AIRCON_TIMER_DURATION,
        CONF_CLIMATE_ENTITY_ID,
        CONF_EVAL_INTERVAL,
        CONF_GENERATION_COOL_THRESHOLD,
        CONF_GENERATION_DRY_THRESHOLD,
        CONF_GENERATION_ENTITY_ID,
        CONF_GRID_ENTITY_ID,
        CONF_GRID_USAGE_DELAY,
        CONF_HUMIDITY_ENTITY_ID,
        CONF_REACTIVATE_DELAY_MINUTES,
        CONF_SOLAR_RUN_ON_MINUTES,
        CONF_TEMPERATURE_ENTITY_ID,
        DEFAULT_AIRCON_TIMER_DURATION,
        DEFAULT_EVAL_INTERVAL,
        DEFAULT_GENERATION_COOL_THRESHOLD,
        DEFAULT_GENERATION_DRY_THRESHOLD,
        DEFAULT_GRID_USAGE_DELAY,
        DEFAULT_REACTIVATE_DELAY_MINUTES,
        DEFAULT_SOLAR_RUN_ON_MINUTES,
    )

    return {
        CONF_CLIMATE_ENTITY_ID: "climate.test",
        CONF_GENERATION_ENTITY_ID: "sensor.generation",
        CONF_GRID_ENTITY_ID: "sensor.grid",
        CONF_TEMPERATURE_ENTITY_ID: "sensor.temperature",
        CONF_HUMIDITY_ENTITY_ID: "sensor.humidity",
        CONF_AIRCON_TIMER_DURATION: DEFAULT_AIRCON_TIMER_DURATION,
        CONF_EVAL_INTERVAL: DEFAULT_EVAL_INTERVAL,
        CONF_GENERATION_COOL_THRESHOLD: DEFAULT_GENERATION_COOL_THRESHOLD,
        CONF_GENERATION_DRY_THRESHOLD: DEFAULT_GENERATION_DRY_THRESHOLD,
        CONF_GRID_USAGE_DELAY: DEFAULT_GRID_USAGE_DELAY,
        CONF_REACTIVATE_DELAY_MINUTES: DEFAULT_REACTIVATE_DELAY_MINUTES,
        CONF_SOLAR_RUN_ON_MINUTES: DEFAULT_SOLAR_RUN_ON_MINUTES,
    }


async def test_options_flow_updates_values_and_accepts_notify_service(hass, mock_entry) -> None:
    from custom_components.home_rules.const import CONF_FULL_STATUS_NOTIFICATION_SERVICES, CONF_REACTIVATE_DELAY_MINUTES, CONF_SOLAR_RUN_ON_MINUTES

    async def _notify_service(call) -> None:
        return None

    hass.services.async_register("notify", "mobile_app_test", _notify_service)
    hass.services.async_register("notify", "mobile_app_hippo16s", _notify_service)
    hass.services.async_register("notify", "family", _notify_service)
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    user_input = _valid_options_input()
    user_input[CONF_FULL_STATUS_NOTIFICATION_SERVICES] = ["notify.mobile_app_hippo16s"]
    user_input[CONF_REACTIVATE_DELAY_MINUTES] = 20
    user_input[CONF_SOLAR_RUN_ON_MINUTES] = 37
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_FULL_STATUS_NOTIFICATION_SERVICES] == ["notify.mobile_app_hippo16s"]
    assert result["data"][CONF_REACTIVATE_DELAY_MINUTES] == 20
    assert result["data"][CONF_SOLAR_RUN_ON_MINUTES] == 37


async def test_options_flow_preserves_temporarily_missing_notify_service(hass, mock_entry) -> None:
    from custom_components.home_rules.const import CONF_FULL_STATUS_NOTIFICATION_SERVICES

    service = "notify.mobile_app_temporarily_missing"
    hass.config_entries.async_update_entry(mock_entry, options={CONF_FULL_STATUS_NOTIFICATION_SERVICES: [service]})
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    user_input = _valid_options_input()
    user_input[CONF_FULL_STATUS_NOTIFICATION_SERVICES] = [service]
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_FULL_STATUS_NOTIFICATION_SERVICES] == [service]


async def test_options_flow_accepts_percentage_battery_sensor(hass, mock_entry) -> None:
    from custom_components.home_rules.const import CONF_BATTERY_SOC_ENTITY_ID

    hass.states.async_set("sensor.battery_soc", "100", {"unit_of_measurement": "%"})
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    user_input = _valid_options_input()
    user_input[CONF_BATTERY_SOC_ENTITY_ID] = "sensor.battery_soc"
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_BATTERY_SOC_ENTITY_ID] == "sensor.battery_soc"


async def test_options_flow_rejects_non_percentage_battery_sensor(hass, mock_entry) -> None:
    from custom_components.home_rules.const import CONF_BATTERY_SOC_ENTITY_ID

    hass.states.async_set("sensor.battery_soc", "100", {"unit_of_measurement": "V"})
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    user_input = _valid_options_input()
    user_input[CONF_BATTERY_SOC_ENTITY_ID] = "sensor.battery_soc"
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_percentage_unit"}


async def test_options_flow_accepts_person_for_comfort_occupancy(hass, mock_entry) -> None:
    from custom_components.home_rules.const import CONF_OCCUPANCY_ENTITY_ID

    hass.states.async_set("person.camille", "not_home")
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    user_input = _valid_options_input()
    user_input[CONF_OCCUPANCY_ENTITY_ID] = "person.camille"
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_OCCUPANCY_ENTITY_ID] == "person.camille"


async def test_options_flow_accepts_solar_recovery_forecast(hass, mock_entry) -> None:
    from custom_components.home_rules.const import CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID

    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    user_input = _valid_options_input()
    user_input[CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID] = "forecast-entry"
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID] == "forecast-entry"


async def test_options_flow_accepts_solar_shading_section(hass, mock_entry) -> None:
    from custom_components.home_rules.const import CONF_SHADE_AFTERNOON_COVER_ENTITY_ID, CONF_SHADE_MORNING_COVER_ENTITY_ID, CONF_SHADE_ROOM_IN_USE_ENTITY_ID, CONF_SHADE_SECTION

    hass.states.async_set("cover.verandah", "open")
    hass.states.async_set("cover.backyard", "open")
    hass.states.async_set("media_player.sun_room", "off")
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    user_input = _valid_options_input()
    user_input[CONF_SHADE_SECTION] = {
        CONF_SHADE_MORNING_COVER_ENTITY_ID: "cover.verandah",
        CONF_SHADE_AFTERNOON_COVER_ENTITY_ID: "cover.backyard",
        CONF_SHADE_ROOM_IN_USE_ENTITY_ID: "media_player.sun_room",
    }
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_SHADE_MORNING_COVER_ENTITY_ID] == "cover.verandah"
    assert result["data"][CONF_SHADE_AFTERNOON_COVER_ENTITY_ID] == "cover.backyard"
    assert result["data"][CONF_SHADE_ROOM_IN_USE_ENTITY_ID] == "media_player.sun_room"
    assert CONF_SHADE_SECTION not in result["data"]


async def test_options_flow_preserves_shading_when_section_is_omitted(hass, mock_entry) -> None:
    from custom_components.home_rules.const import CONF_SHADE_AFTERNOON_COVER_ENTITY_ID, CONF_SHADE_MORNING_COVER_ENTITY_ID

    hass.config_entries.async_update_entry(mock_entry, options={CONF_SHADE_MORNING_COVER_ENTITY_ID: "cover.verandah", CONF_SHADE_AFTERNOON_COVER_ENTITY_ID: "cover.backyard"})
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], _valid_options_input())
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_SHADE_MORNING_COVER_ENTITY_ID] == "cover.verandah"
    assert result["data"][CONF_SHADE_AFTERNOON_COVER_ENTITY_ID] == "cover.backyard"


async def test_options_flow_validates_entities(hass, mock_entry) -> None:
    from custom_components.home_rules.const import CONF_CLIMATE_ENTITY_ID

    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    user_input = _valid_options_input()
    user_input[CONF_CLIMATE_ENTITY_ID] = "climate.missing"
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "entity_not_found"}


async def test_options_flow_drops_stale_option_keys(hass, mock_entry) -> None:
    hass.config_entries.async_update_entry(mock_entry, options={"temperature_threshold": 24.0, "temperature_cool": 23.0, "humidity_threshold": 65.0})
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], _valid_options_input())
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "temperature_threshold" not in result["data"]
    assert "temperature_cool" not in result["data"]
    assert "humidity_threshold" not in result["data"]


async def test_options_flow_filters_mobile_app_live_activity_recipients(hass, mock_entry) -> None:
    from types import SimpleNamespace

    from custom_components.home_rules.const import CONF_FULL_STATUS_NOTIFICATION_SERVICES

    async def _noop(call) -> None:
        return None

    for name in ("mobile_app_ios27", "mobile_app_ios15", "family"):
        hass.services.async_register("notify", name, _noop)
    hass.data["mobile_app"] = {
        "notify": SimpleNamespace(registered_targets={"mobile_app_ios27": "w1", "mobile_app_ios15": "w2"}),
        "config_entries": {
            "w1": SimpleNamespace(data={"app_data": {"start_live_activity_token": "tok"}}),
            "w2": SimpleNamespace(data={"app_data": {}}),
        },
    }
    hass.config_entries.async_update_entry(mock_entry, options={CONF_FULL_STATUS_NOTIFICATION_SERVICES: ["notify.mobile_app_saved"]})
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    sel = next(v for k, v in result["data_schema"].schema.items() if getattr(k, "schema", k) == CONF_FULL_STATUS_NOTIFICATION_SERVICES)
    assert [opt["value"] for opt in sel.config["options"]] == ["notify.mobile_app_ios27", "notify.mobile_app_saved"]
