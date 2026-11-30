"""Solar shade decision tests."""

from custom_components.home_rules.rules import ShadeInput, ShadePhase, shade


def _input(**overrides: object) -> ShadeInput:
    values = {
        "enabled": True,
        "sun_above_horizon": True,
        "sun_rising": True,
        "sun_azimuth": 120.0,
        "sun_elevation": 50.0,
        "morning_azimuth": 87.0,
        "afternoon_azimuth": 300.0,
        "minimum_morning_elevation": 20.0,
        "now": 1_000.0,
        "overlap_minutes": 30.0,
    }
    values.update(overrides)
    return ShadeInput(**values)


def test_dawn_keeps_both_curtains_open_before_morning_arc() -> None:
    result = shade(_input(sun_azimuth=100))

    assert result.phase is ShadePhase.OPEN
    assert (result.morning_position, result.afternoon_position) == (100, 100)


def test_morning_arc_closes_only_verandah_curtain() -> None:
    result = shade(_input(sun_azimuth=87))

    assert result.phase is ShadePhase.MORNING
    assert (result.morning_position, result.afternoon_position) == (0, 100)


def test_low_morning_sun_keeps_dawn_curtains_open() -> None:
    result = shade(_input(sun_azimuth=80, sun_elevation=10))

    assert result.phase is ShadePhase.OPEN
    assert (result.morning_position, result.afternoon_position) == (100, 100)


def test_afternoon_arc_closes_both_during_overlap() -> None:
    result = shade(_input(sun_rising=False, sun_azimuth=300, afternoon_overlap_started_at=900))

    assert result.phase is ShadePhase.AFTERNOON_OVERLAP
    assert (result.morning_position, result.afternoon_position) == (0, 0)


def test_afternoon_overlap_opens_verandah_after_delay() -> None:
    result = shade(_input(sun_rising=False, sun_azimuth=299, afternoon_overlap_started_at=-800))

    assert result.phase is ShadePhase.AFTERNOON
    assert (result.morning_position, result.afternoon_position) == (100, 0)


def test_room_in_use_defers_current_phase() -> None:
    result = shade(_input(sun_azimuth=80, room_in_use=True))

    assert result.phase is ShadePhase.DEFERRED
    assert result.morning_position is None
    assert result.afternoon_position is None


def test_manual_override_only_defers_matching_phase() -> None:
    deferred = shade(_input(sun_azimuth=80, manual_override_phase="morning"))
    next_phase = shade(
        _input(
            sun_rising=False,
            sun_azimuth=299,
            manual_override_phase="morning",
            afternoon_overlap_started_at=900,
        )
    )

    assert deferred.phase is ShadePhase.MANUAL
    assert next_phase.phase is ShadePhase.AFTERNOON_OVERLAP


def test_night_closes_both_curtains() -> None:
    result = shade(_input(sun_above_horizon=False))

    assert result.phase is ShadePhase.NIGHT
    assert (result.morning_position, result.afternoon_position) == (0, 0)
