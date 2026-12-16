"""Short Home Rules decision copy for compact displays."""

from datetime import datetime
from math import ceil

from .const import ControlMode
from .rules import R_INSUFFICIENT_SOLAR, R_NO_CHANGE, R_NO_SOLAR, R_PRIORITISE_BATTERY, R_REACTIVATE_WAIT, R_SOLAR_COOL, R_SOLAR_DRY, AirconMode, Comfort, HomeInput, HomeOutput

_AIRCON_HEADINGS = {
    AirconMode.OFF: ("Off", "normal"),
    AirconMode.COOL: ("Cooling", "cooling"),
    AirconMode.DRY: ("Dry", "dry"),
}


def overview_heading(control_mode: ControlMode, aircon_mode: AirconMode, comfort: Comfort | None) -> tuple[str, str]:
    if aircon_mode is AirconMode.OFF:
        if comfort is Comfort.COOL:
            return "Cool", "normal"
        if comfort is Comfort.COMFORTABLE:
            return "Comfy", "normal"
        if comfort is Comfort.WARM and control_mode is ControlMode.AUTOMATIC:
            return "Too warm", "warm"
    return _AIRCON_HEADINGS.get(aircon_mode, ("Aircon --", "normal"))


def _estimate(seconds: float) -> str:
    hours, minutes = divmod(ceil(seconds / 300) * 5, 60)
    return f"{hours}h {minutes}m" if hours and minutes else f"{hours}h" if hours else f"{minutes}m"


def _seconds_to_full(home: HomeInput, now: datetime) -> float | None:
    if home.battery_full_today is not False and home.battery_full_at is not None and home.battery_full_at > now:
        return (home.battery_full_at - now).total_seconds()
    return None


def battery_estimate_seconds(home: HomeInput, now: datetime) -> float | None:
    if home.battery_flow == "charging":
        return _seconds_to_full(home, now)
    return home.battery_runtime if home.battery_flow == "discharging" else None


def battery_wait_detail(home: HomeInput, now: datetime) -> str:
    charge = f"{home.battery_soc:.0f}% charged" if home.battery_soc is not None else "charging"
    if home.battery_full_today is False:
        return f"Won't fill today · {charge}"
    seconds = _seconds_to_full(home, now)
    return f"~{_estimate(seconds)} to full" if seconds is not None else charge


def battery_status_text(home: HomeInput, now: datetime) -> str:
    if home.battery_power is None:
        return ""
    if home.battery_flow == "idle":
        return "Battery idle"
    charging = home.battery_flow == "charging"
    power = f"{abs(home.battery_power) / 1000:.1f} kW {'in' if charging else 'out'}"
    seconds = battery_estimate_seconds(home, now)
    estimate = f"~{_estimate(seconds)} {'to full' if charging else 'left'}" if seconds is not None else None
    return " · ".join(filter(None, (power, estimate)))


def overview_text(
    control_mode: ControlMode,
    mode: HomeOutput,
    aircon_mode: AirconMode,
    reason: str,
    comfort: Comfort | None,
    timer_seconds: float | None = None,
    battery_wait: str | None = None,
) -> str:
    if control_mode in (ControlMode.MONITOR, ControlMode.DISABLED):
        return "Auto disabled"
    if mode is HomeOutput.TIMER:
        if timer_seconds is None:
            return ""
        hours, minutes = divmod(max(0, ceil(timer_seconds / 60)), 60)
        duration = f"{minutes}m" if not hours else f"{hours}h {minutes}m" if minutes else f"{hours}h"
        return f"{duration} left"
    if mode is HomeOutput.OVERRIDE:
        return "Override"
    if aircon_mode is AirconMode.OFF and comfort in (Comfort.COOL, Comfort.COMFORTABLE):
        return ""
    if reason == R_PRIORITISE_BATTERY:
        return f"Battery charging.\n{battery_wait or 'Cooling on hold.'}"
    if aircon_mode is AirconMode.OFF and reason in (R_NO_SOLAR, R_INSUFFICIENT_SOLAR):
        return "Waiting for solar."
    if reason == R_REACTIVATE_WAIT:
        return "Restart delay."
    if (reason, aircon_mode) in ((R_SOLAR_COOL, AirconMode.COOL), (R_SOLAR_DRY, AirconMode.DRY)):
        return "Auto"
    if reason == R_NO_CHANGE:
        return ""
    return reason
