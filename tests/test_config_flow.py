"""Config and options flow tests for Home Rules."""

from __future__ import annotations

from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er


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


def _valid_options_input() -> dict:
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

    return {
        CONF_CLIMATE_ENTITY_ID: "climate.test",
        CONF_GENERATION_ENTITY_ID: "sensor.generation",
        CONF_GRID_ENTITY_ID: "sensor.grid",
        CONF_TEMPERATURE_ENTITY_ID: "sensor.temperature",
        CONF_HUMIDITY_ENTITY_ID: "sensor.humidity",
        CONF_AIRCON_TIMER_DURATION: DEFAULT_AIRCON_TIMER_DURATION,
        CONF_EVAL_INTERVAL: DEFAULT_EVAL_INTERVAL,
        CONF_SMOOTHING_WINDOW: DEFAULT_SMOOTHING_WINDOW,
        CONF_GENERATION_COOL_THRESHOLD: DEFAULT_GENERATION_COOL_THRESHOLD,
        CONF_GENERATION_DRY_THRESHOLD: DEFAULT_GENERATION_DRY_THRESHOLD,
        CONF_GRID_USAGE_DELAY: DEFAULT_GRID_USAGE_DELAY,
        CONF_REACTIVATE_DELAY_MINUTES: DEFAULT_REACTIVATE_DELAY_MINUTES,
        CONF_SOLAR_RUN_ON_MINUTES: DEFAULT_SOLAR_RUN_ON_MINUTES,
    }


async def test_config_flow_happy_path_and_single_instance(hass: HomeAssistant) -> None:
    from custom_components.home_rules.const import CONF_HUMIDITY_ENTITY_ID, CONF_TEMPERATURE_ENTITY_ID, DOMAIN

    result = await _move_to_comfort_step(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_TEMPERATURE_ENTITY_ID: "sensor.temp", CONF_HUMIDITY_ENTITY_ID: "sensor.humidity"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Home Rules"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1

    duplicate = await _start_user_flow(hass)
    assert duplicate["type"] is FlowResultType.ABORT
    assert duplicate["reason"] == "single_instance_allowed"


async def test_config_flow_rejects_missing_and_invalid_units(hass: HomeAssistant) -> None:
    from custom_components.home_rules.const import CONF_CLIMATE_ENTITY_ID, CONF_GENERATION_ENTITY_ID, CONF_GRID_ENTITY_ID

    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_CLIMATE_ENTITY_ID: "climate.missing"})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "entity_not_found"}

    _seed_valid_states(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_CLIMATE_ENTITY_ID: "climate.ac"})
    assert result["step_id"] == "solar"
    hass.states.async_set("sensor.solar_generation", "6000", {"unit_of_measurement": "Wh"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_GENERATION_ENTITY_ID: "sensor.solar_generation", CONF_GRID_ENTITY_ID: "sensor.grid_usage"})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_power_unit"}


async def test_validate_entities_resolves_uuids_and_rejects_own_entities(hass: HomeAssistant, loaded_entry) -> None:
    from custom_components.home_rules.config_flow import _validate_entities
    from custom_components.home_rules.const import CONF_CLIMATE_ENTITY_ID, CONF_OCCUPANCY_ENTITY_ID, CONF_SHADE_ROOM_IN_USE_ENTITY_ID, CONF_TEMPERATURE_ENTITY_ID

    ent_reg = er.async_get(hass)
    own_sensor = ent_reg.async_get("sensor.home_rules_mode")
    assert own_sensor is not None
    # Even if renamed AND submitted by registry UUID, own entity is rejected.
    ent_reg.async_update_entity(own_sensor.entity_id, new_entity_id="sensor.renamed_rule_mode")
    hass.states.async_set("sensor.renamed_rule_mode", "off")
    assert _validate_entities(hass, {CONF_TEMPERATURE_ENTITY_ID: own_sensor.id}, [CONF_TEMPERATURE_ENTITY_ID], own_entry_id=loaded_entry.entry_id) == {
        "base": "invalid_entity_selection"
    }

    hass.states.async_set("switch.lamp", "on")
    assert _validate_entities(hass, {CONF_CLIMATE_ENTITY_ID: "switch.lamp"}, [CONF_CLIMATE_ENTITY_ID]) == {"base": "invalid_climate_entity"}
    assert _validate_entities(hass, {CONF_OCCUPANCY_ENTITY_ID: "switch.lamp"}, [CONF_OCCUPANCY_ENTITY_ID]) == {"base": "invalid_occupancy_entity"}
    assert _validate_entities(hass, {CONF_SHADE_ROOM_IN_USE_ENTITY_ID: "switch.lamp"}, [CONF_SHADE_ROOM_IN_USE_ENTITY_ID]) == {"base": "invalid_shade_entity"}
    assert _validate_entities(hass, {CONF_TEMPERATURE_ENTITY_ID: "switch.lamp"}, [CONF_TEMPERATURE_ENTITY_ID]) == {"base": "invalid_sensor_entity"}

    # Only a light is accepted for the shade hold.
    hass.states.async_set("light.dream_tv", "off")
    hass.states.async_set("binary_sensor.sun_room_in_use", "off")
    hass.states.async_set("input_boolean.guest_mode", "off")
    hass.states.async_set("media_player.sun_room", "idle")
    assert _validate_entities(hass, {CONF_SHADE_ROOM_IN_USE_ENTITY_ID: "light.dream_tv"}, [CONF_SHADE_ROOM_IN_USE_ENTITY_ID]) == {}
    assert _validate_entities(hass, {CONF_SHADE_ROOM_IN_USE_ENTITY_ID: "binary_sensor.sun_room_in_use"}, [CONF_SHADE_ROOM_IN_USE_ENTITY_ID]) == {"base": "invalid_shade_entity"}
    assert _validate_entities(hass, {CONF_SHADE_ROOM_IN_USE_ENTITY_ID: "input_boolean.guest_mode"}, [CONF_SHADE_ROOM_IN_USE_ENTITY_ID]) == {"base": "invalid_shade_entity"}
    assert _validate_entities(hass, {CONF_SHADE_ROOM_IN_USE_ENTITY_ID: "media_player.sun_room"}, [CONF_SHADE_ROOM_IN_USE_ENTITY_ID]) == {"base": "invalid_shade_entity"}
    assert _validate_entities(hass, {CONF_OCCUPANCY_ENTITY_ID: "binary_sensor.sun_room_in_use"}, [CONF_OCCUPANCY_ENTITY_ID]) == {}


async def test_options_flow_selectors_exclude_own_entities_and_filter_mobile_app(hass: HomeAssistant, loaded_entry, register_mobile_app) -> None:
    from custom_components.home_rules.const import CONF_FULL_STATUS_NOTIFICATION_SERVICES, CONF_TEMPERATURE_ENTITY_ID

    async def _noop(call) -> None:
        return None

    for name in ("mobile_app_ios27", "mobile_app_ios15", "family"):
        hass.services.async_register("notify", name, _noop)
    register_mobile_app("mobile_app_ios27", webhook_id="w1", start_key="tok")
    register_mobile_app("mobile_app_ios15", webhook_id="w2", start_key=None)
    hass.config_entries.async_update_entry(loaded_entry, options={CONF_FULL_STATUS_NOTIFICATION_SERVICES: ["notify.mobile_app_saved"]})

    result = await hass.config_entries.options.async_init(loaded_entry.entry_id)
    assert result["data_schema"] is not None
    schema = result["data_schema"].schema
    notify_sel = next(v for k, v in schema.items() if getattr(k, "schema", k) == CONF_FULL_STATUS_NOTIFICATION_SERVICES)
    assert [opt["value"] for opt in notify_sel.config["options"]] == ["notify.mobile_app_ios27", "notify.mobile_app_saved"]
    temp_sel = next(v for k, v in schema.items() if getattr(k, "schema", k) == CONF_TEMPERATURE_ENTITY_ID)
    assert "sensor.home_rules_mode" in temp_sel.config["exclude_entities"]


async def test_options_flow_updates_values_shade_section_and_drops_stale_keys(hass: HomeAssistant, mock_entry, register_mobile_app) -> None:
    from custom_components.home_rules.const import (
        CONF_BATTERY_FULL_TIME_ENTITY_ID,
        CONF_BATTERY_RUNTIME_ENTITY_ID,
        CONF_BATTERY_SOC_ENTITY_ID,
        CONF_FULL_STATUS_NOTIFICATION_SERVICES,
        CONF_OCCUPANCY_ENTITY_ID,
        CONF_REACTIVATE_DELAY_MINUTES,
        CONF_SHADE_AFTERNOON_COVER_ENTITY_ID,
        CONF_SHADE_MORNING_COVER_ENTITY_ID,
        CONF_SHADE_OUTDOOR_THRESHOLD,
        CONF_SHADE_ROOM_IN_USE_ENTITY_ID,
        CONF_SHADE_SECTION,
        CONF_SHADE_WEATHER_ENTITY_ID,
        CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID,
        CONF_SOLAR_RUN_ON_MINUTES,
    )

    async def _noop(call) -> None:
        return None

    hass.services.async_register("notify", "mobile_app_hippo16s", _noop)
    register_mobile_app("mobile_app_hippo16s", webhook_id="w1", start_key="tok")
    hass.states.async_set("sensor.battery_soc", "100", {"unit_of_measurement": "%"})
    hass.states.async_set("sensor.battery_full_time", "2026-12-02T03:30:00+00:00", {"device_class": "timestamp"})
    hass.states.async_set("sensor.battery_runtime", "830", {"device_class": "duration", "unit_of_measurement": "min"})
    hass.states.async_set("binary_sensor.home_occupied", "on")
    hass.states.async_set("cover.verandah", "open")
    hass.states.async_set("cover.backyard", "open")
    hass.states.async_set("light.dream_tv", "off")
    hass.states.async_set("weather.outside", "sunny")
    hass.config_entries.async_update_entry(mock_entry, options={"temperature_threshold": 24.0, "humidity_threshold": 65.0})

    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    user_input = _valid_options_input() | {
        CONF_BATTERY_SOC_ENTITY_ID: "sensor.battery_soc",
        CONF_BATTERY_FULL_TIME_ENTITY_ID: "sensor.battery_full_time",
        CONF_BATTERY_RUNTIME_ENTITY_ID: "sensor.battery_runtime",
        CONF_OCCUPANCY_ENTITY_ID: "binary_sensor.home_occupied",
        CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID: "forecast-entry",
        CONF_FULL_STATUS_NOTIFICATION_SERVICES: ["notify.mobile_app_hippo16s"],
        CONF_REACTIVATE_DELAY_MINUTES: 20,
        CONF_SOLAR_RUN_ON_MINUTES: 37,
        CONF_SHADE_SECTION: {
            CONF_SHADE_MORNING_COVER_ENTITY_ID: "cover.verandah",
            CONF_SHADE_AFTERNOON_COVER_ENTITY_ID: "cover.backyard",
            CONF_SHADE_ROOM_IN_USE_ENTITY_ID: "light.dream_tv",
            CONF_SHADE_WEATHER_ENTITY_ID: "weather.outside",
            CONF_SHADE_OUTDOOR_THRESHOLD: 27.0,
        },
    }
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_SHADE_ROOM_IN_USE_ENTITY_ID] == "light.dream_tv"
    assert result["data"][CONF_SHADE_WEATHER_ENTITY_ID] == "weather.outside"
    assert result["data"][CONF_SHADE_OUTDOOR_THRESHOLD] == 27.0
    assert result["data"][CONF_BATTERY_FULL_TIME_ENTITY_ID] == "sensor.battery_full_time"
    assert result["data"][CONF_BATTERY_RUNTIME_ENTITY_ID] == "sensor.battery_runtime"
    assert CONF_SHADE_SECTION not in result["data"]
    assert "temperature_threshold" not in result["data"]
    assert "humidity_threshold" not in result["data"]

    # Preserves valid shade keys when section omitted, and validates retained keys.
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], _valid_options_input())
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_SHADE_MORNING_COVER_ENTITY_ID] == "cover.verandah"
    assert result["data"][CONF_SHADE_OUTDOOR_THRESHOLD] == 27.0
    await hass.async_block_till_done()


async def test_options_flow_rejects_bad_battery_unit_and_missing_entity(hass: HomeAssistant, mock_entry) -> None:
    from custom_components.home_rules.const import CONF_BATTERY_FULL_TIME_ENTITY_ID, CONF_BATTERY_RUNTIME_ENTITY_ID, CONF_BATTERY_SOC_ENTITY_ID, CONF_CLIMATE_ENTITY_ID

    hass.states.async_set("sensor.battery_soc", "100", {"unit_of_measurement": "V"})
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], _valid_options_input() | {CONF_BATTERY_SOC_ENTITY_ID: "sensor.battery_soc"})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_percentage_unit"}

    hass.states.async_set("sensor.battery_full_time", "2026-12-02T03:30:00+00:00")
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], _valid_options_input() | {CONF_BATTERY_FULL_TIME_ENTITY_ID: "sensor.battery_full_time"})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_timestamp_entity"}

    hass.states.async_set("sensor.battery_runtime", "830", {"unit_of_measurement": "W"})
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], _valid_options_input() | {CONF_BATTERY_RUNTIME_ENTITY_ID: "sensor.battery_runtime"})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_duration_entity"}

    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], _valid_options_input() | {CONF_CLIMATE_ENTITY_ID: "climate.missing"})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "entity_not_found"}

    hass.states.async_set("cover.verandah", "open")
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        _valid_options_input()
        | {
            "solar_shading": {
                "morning_cover_entity_id": "cover.verandah",
                "afternoon_cover_entity_id": "cover.verandah",
            }
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_shade_entity"}
