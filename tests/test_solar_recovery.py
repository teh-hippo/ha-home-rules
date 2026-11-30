"""Solar recovery forecast behaviour."""

from __future__ import annotations

from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import SupportsResponse

from custom_components.home_rules.const import CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID, ControlMode, PowerPolicy
from custom_components.home_rules.rules import (
    R_PAID_POWER,
    R_SOLAR_RECOVERY_UNLIKELY,
    AirconMode,
    CachedState,
    HomeInput,
    HomeOutput,
    RuleParameters,
    adjust,
)


def _params() -> RuleParameters:
    return RuleParameters(5500, 3500, 24, 65, True, 2, 6, 22, solar_run_on_minutes=60, evaluation_interval=180)


def _running(**changes: object) -> HomeInput:
    values = {
        "aircon_mode": AirconMode.COOL,
        "have_solar": False,
        "generation": 0,
        "grid_usage": 500,
        "timer": False,
        "temperature": 23,
        "humidity": 50,
        "auto": True,
        "allow_paid_power": True,
        "enabled": True,
        "cooling_enabled": True,
        "now": 500,
    }
    return HomeInput(**(values | changes))


def test_run_on_stops_after_tolerance_when_recovery_is_not_forecast() -> None:
    params = _params()
    state = CachedState(last=HomeOutput.COOL, solar_run_eligible=True, solar_lost_at=0)

    result = adjust(params, _running(solar_forecast_recovery=False), state)

    assert result.output is HomeOutput.OFF
    assert result.reason == R_SOLAR_RECOVERY_UNLIKELY


def test_run_on_continues_when_recovery_is_forecast() -> None:
    params = _params()
    state = CachedState(last=HomeOutput.COOL, solar_run_eligible=True, solar_lost_at=0)

    result = adjust(params, _running(solar_forecast_recovery=True), state)

    assert result.output is HomeOutput.NO_CHANGE
    assert result.reason == R_PAID_POWER


def test_run_on_without_forecast_keeps_fixed_allowance() -> None:
    params = _params()
    state = CachedState(last=HomeOutput.COOL, solar_run_eligible=True, solar_lost_at=0)

    result = adjust(params, _running(solar_forecast_recovery=None), state)

    assert result.output is HomeOutput.NO_CHANGE
    assert result.reason == R_PAID_POWER


async def test_forecast_is_checked_only_after_short_power_blip_tolerance(hass, coord_factory, freezer) -> None:
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_mock_service

    calls: list[str] = []

    async def get_forecast(call) -> dict[str, dict[str, float]]:
        calls.append(call.data["config_entry"])
        return {"wh_period": {dt_util.now().isoformat(): 6500}}

    hass.services.async_register(
        "forecast_solar",
        "get_forecast",
        get_forecast,
        supports_response=SupportsResponse.ONLY,
    )
    async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    coordinator = await coord_factory(
        options={CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID: "forecast-entry"},
    )
    coordinator.power_policy = PowerPolicy.ALLOW_BATTERY_GRID
    await coordinator.async_set_mode(ControlMode.AUTOMATIC)
    await coordinator.async_run_evaluation("poll")
    hass.states.async_set("climate.test", "cool", {"temperature": 22})
    coordinator._auto_mode = True
    hass.states.async_set("sensor.generation", "0", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.grid", "500", {"unit_of_measurement": "W"})

    await coordinator.async_run_evaluation("poll")

    assert not calls
    assert coordinator.last_evaluation["reason"] == R_PAID_POWER

    tolerance = coordinator.parameters.grid_usage_delay * coordinator.parameters.evaluation_interval
    freezer.tick(timedelta(seconds=tolerance))
    await coordinator.async_run_evaluation("poll")

    assert calls == ["forecast-entry"]
    assert coordinator.last_evaluation["reason"] == R_PAID_POWER


@pytest.mark.parametrize(
    ("mode", "power", "expected"),
    [
        (AirconMode.COOL, 6500, True),
        (AirconMode.COOL, 4000, False),
        (AirconMode.DRY, 4000, True),
    ],
)
async def test_forecast_checks_sufficient_recovery_within_run_on_allowance(
    hass, coord_factory, freezer, mode, power, expected
) -> None:
    from homeassistant.util import dt as dt_util

    calls: list[dict[str, str]] = []

    async def get_forecast(call) -> dict[str, dict[str, float]]:
        calls.append(call.data)
        return {
            "wh_period": {
                "2026-11-27T16:00:00+00:00": power,
                "2026-11-27T17:00:00+00:00": 0,
            }
        }

    hass.services.async_register(
        "forecast_solar",
        "get_forecast",
        get_forecast,
        supports_response=SupportsResponse.ONLY,
    )
    dt_util.set_default_time_zone(ZoneInfo("UTC"))
    freezer.move_to("2026-11-27 16:00:00+00:00")
    coordinator = await coord_factory(options={CONF_SOLAR_RECOVERY_FORECAST_CONFIG_ENTRY_ID: "forecast-entry"})

    result = await coordinator._inputs.solar_forecast_recovery(coordinator.parameters, mode)

    assert result is expected
    assert calls == [
        {
            "config_entry": "forecast-entry",
            "start": "2026-11-27T16:00:00+00:00",
            "end": (
                dt_util.now()
                + timedelta(
                    seconds=coordinator.parameters.grid_usage_delay * coordinator.parameters.evaluation_interval
                    + coordinator.parameters.solar_run_on_minutes * 60
                )
            ).isoformat(),
            "resolution": "raw",
        }
    ]
