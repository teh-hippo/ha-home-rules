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


def battery_wait_detail(home: HomeInput, now: datetime) -> str:
    charge = f"{home.battery_soc:.0f}% charged" if home.battery_soc is not None else "charging"
    if home.battery_full_today is False:
        return f"won't be full today · {charge}"
    if home.battery_full_at is not None and home.battery_full_at > now:
        minutes = ceil((home.battery_full_at - now).total_seconds() / 300) * 5
        hours, remainder = divmod(minutes, 60)
        estimate = f"{hours} hr {remainder} min" if hours and remainder else f"{hours} hr" if hours else f"{remainder} min"
        return f"full in ~{estimate}"
    return charge


def overview_text(
    control_mode: ControlMode,
    mode: HomeOutput,
    aircon_mode: AirconMode,
    reason: str,
    comfort: Comfort | None,
    timer_seconds: float | None = None,
    battery_status: str | None = None,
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
        return f"Battery charging.\n{battery_status or 'Cooling on hold.'}"
    if aircon_mode is AirconMode.OFF and reason in (R_NO_SOLAR, R_INSUFFICIENT_SOLAR):
        return "Waiting for solar."
    if reason == R_REACTIVATE_WAIT:
        return "Restart delay."
    if (reason, aircon_mode) in ((R_SOLAR_COOL, AirconMode.COOL), (R_SOLAR_DRY, AirconMode.DRY)):
        return "Auto"
    if reason == R_NO_CHANGE:
        return ""
    return reason
