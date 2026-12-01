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


@dataclass(frozen=True)
class ShadeResult:
    phase: ShadePhase
    reason: str
    morning_position: int | None
    afternoon_position: int | None


def shade(params: ShadeInput) -> ShadeResult:
    """Choose the desired curtain state without changing any devices."""
    if not params.enabled:
        return ShadeResult(ShadePhase.DISABLED, "Automatic shading disabled", None, None)
    if (
        params.sun_above_horizon is None
        or params.sun_rising is None
        or params.sun_azimuth is None
        or params.sun_elevation is None
        or not isfinite(params.sun_azimuth)
        or not isfinite(params.sun_elevation)
    ):
        return ShadeResult(ShadePhase.UNAVAILABLE, "Sun position unavailable", None, None)
    if not params.sun_above_horizon:
        return ShadeResult(ShadePhase.NIGHT, "Sun below horizon; dawn/night automation owns curtains", None, None)

    if params.sun_rising:
        phase = (
            ShadePhase.MORNING
            if params.sun_azimuth <= params.morning_azimuth and params.sun_elevation >= params.minimum_morning_elevation
            else ShadePhase.OPEN
        )
    elif params.sun_azimuth > params.afternoon_azimuth:
        phase = ShadePhase.MORNING
    elif params.sun_azimuth <= params.evening_azimuth:
        phase = ShadePhase.EVENING
    elif (
        params.afternoon_overlap_started_at is None
        or params.now - params.afternoon_overlap_started_at < params.overlap_minutes * 60
    ):
        phase = ShadePhase.AFTERNOON_OVERLAP
    else:
        phase = ShadePhase.AFTERNOON

    positions = {
        ShadePhase.OPEN: (None, None, "Sun outside shade arc"),
        ShadePhase.MORNING: (0, None, "Morning sun on verandah glazing"),
        ShadePhase.AFTERNOON_OVERLAP: (0, 0, "Afternoon hand-off overlap"),
        ShadePhase.AFTERNOON: (100, 0, "Afternoon sun on backyard glazing"),
        ShadePhase.EVENING: (None, None, "Evening sun below shade arc"),
    }
    morning, afternoon, reason = positions[phase]
    return ShadeResult(phase, reason, morning, afternoon)
