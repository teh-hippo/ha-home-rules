"""Pure decision engine for solar shade control."""

from dataclasses import dataclass
from enum import StrEnum
from math import isfinite


class ShadePhase(StrEnum):
    DISABLED = "disabled"
    UNAVAILABLE = "inputs_unavailable"
    OPEN = "open"
    MORNING = "morning"
    AFTERNOON_OVERLAP = "afternoon_overlap"
    AFTERNOON = "afternoon"
    EVENING = "evening"
    NIGHT = "night"
    DEFERRED = "deferred"
    MANUAL = "manual"


class ShadeTarget(StrEnum):
    NONE = "none"
    MORNING = "morning"
    AFTERNOON = "afternoon"
    BOTH = "both"


@dataclass(frozen=True)
class ShadeInput:
    enabled: bool
    sun_above_horizon: bool | None
    sun_rising: bool | None
    sun_azimuth: float | None
    sun_elevation: float | None
    morning_azimuth: float
    afternoon_azimuth: float
    evening_azimuth: float
    minimum_morning_elevation: float
    now: float
    overlap_minutes: float
    afternoon_overlap_started_at: float | None = None
    temperature_target: str = ShadeTarget.NONE
    temperature: float | None = None
    temperature_threshold: float = 24.0
    reopen_offset: float = 1.5
    morning_heat_demand: bool = False
    afternoon_heat_demand: bool = False


@dataclass(frozen=True)
class ShadeResult:
    phase: ShadePhase
    reason: str
    morning_position: int | None
    afternoon_position: int | None
    morning_heat_demand: bool = False
    afternoon_heat_demand: bool = False
    morning_wants_shade: bool = False
    afternoon_wants_shade: bool = False


def _next_heat_demand(in_arc: bool, prev: bool, temp: float | None, threshold: float, offset: float) -> bool:
    if not in_arc:
        return False
    if temp is None or not isfinite(temp):
        return prev
    if temp >= threshold:
        return True
    if temp <= threshold - offset:
        return False
    return prev


def _gated_reason(base: str, temp_ok: bool, m_gated: bool, a_gated: bool, m_wants: bool, a_wants: bool, phase: ShadePhase) -> str:
    suffix = "temperature unavailable" if not temp_ok else "below comfort temperature"
    if phase is ShadePhase.MORNING and m_gated and not m_wants:
        return f"{base}; {suffix}"
    if phase is ShadePhase.AFTERNOON and a_gated and not a_wants:
        return f"{base}; {suffix}"
    if phase is ShadePhase.AFTERNOON_OVERLAP:
        if not m_wants and not a_wants:
            return f"{base}; {suffix}"
        if not m_wants:
            return f"Afternoon sun on backyard glazing; verandah {suffix}"
        if not a_wants:
            return f"Morning sun on verandah glazing; backyard {suffix}"
    return base


def shade(params: ShadeInput) -> ShadeResult:
    if not params.enabled:
        return ShadeResult(ShadePhase.DISABLED, "Automatic shading disabled", None, None)
    if (
        params.sun_above_horizon is None
        or params.sun_rising is None
        or params.sun_azimuth is None
        or (params.sun_elevation is None)
        or (not isfinite(params.sun_azimuth))
        or (not isfinite(params.sun_elevation))
    ):
        return ShadeResult(ShadePhase.UNAVAILABLE, "Sun position unavailable", None, None, params.morning_heat_demand, params.afternoon_heat_demand)
    if not params.sun_above_horizon:
        return ShadeResult(ShadePhase.NIGHT, "Sun below horizon; dawn/night automation owns curtains", None, None)
    if params.sun_rising:
        phase = ShadePhase.MORNING if params.sun_azimuth <= params.morning_azimuth and params.sun_elevation >= params.minimum_morning_elevation else ShadePhase.OPEN
    elif params.sun_azimuth < 180 or params.sun_azimuth > params.afternoon_azimuth:
        phase = ShadePhase.MORNING
    elif params.sun_azimuth <= params.evening_azimuth:
        phase = ShadePhase.EVENING
    elif params.afternoon_overlap_started_at is None or params.now - params.afternoon_overlap_started_at < params.overlap_minutes * 60:
        phase = ShadePhase.AFTERNOON_OVERLAP
    else:
        phase = ShadePhase.AFTERNOON

    base_reasons = {
        ShadePhase.OPEN: "Sun outside shade arc",
        ShadePhase.MORNING: "Morning sun on verandah glazing",
        ShadePhase.AFTERNOON_OVERLAP: "Afternoon hand-off overlap",
        ShadePhase.AFTERNOON: "Afternoon sun on backyard glazing",
        ShadePhase.EVENING: "Evening sun below shade arc",
    }
    m_in_arc = phase in (ShadePhase.MORNING, ShadePhase.AFTERNOON_OVERLAP)
    a_in_arc = phase in (ShadePhase.AFTERNOON_OVERLAP, ShadePhase.AFTERNOON)
    m_gated = params.temperature_target in (ShadeTarget.MORNING, ShadeTarget.BOTH)
    a_gated = params.temperature_target in (ShadeTarget.AFTERNOON, ShadeTarget.BOTH)
    temp_ok = params.temperature is not None and isfinite(params.temperature)
    m_heat = _next_heat_demand(m_in_arc, params.morning_heat_demand, params.temperature, params.temperature_threshold, params.reopen_offset)
    a_heat = _next_heat_demand(a_in_arc, params.afternoon_heat_demand, params.temperature, params.temperature_threshold, params.reopen_offset)
    m_wants = m_in_arc and (m_heat if m_gated else True)
    a_wants = a_in_arc and (a_heat if a_gated else True)
    morning_pos = 0 if m_wants else (100 if phase is ShadePhase.AFTERNOON and not m_gated else None)
    afternoon_pos = 0 if a_wants else None
    reason = _gated_reason(base_reasons[phase], temp_ok, m_gated, a_gated, m_wants, a_wants, phase)
    return ShadeResult(phase, reason, morning_pos, afternoon_pos, m_heat, a_heat, m_wants, a_wants)
