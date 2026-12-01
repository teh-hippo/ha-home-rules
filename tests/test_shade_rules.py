"""Solar shade decision tests."""

from custom_components.home_rules.shade_rules import ShadeInput, ShadePhase, shade


def _input(**overrides: object) -> ShadeInput:
    values = {
        "enabled": True,
        "sun_above_horizon": True,
        "sun_rising": True,
        "sun_azimuth": 120.0,
        "sun_elevation": 50.0,
        "morning_azimuth": 87.0,
        "afternoon_azimuth": 300.0,
        "evening_azimuth": 265.0,
        "minimum_morning_elevation": 20.0,
        "now": 1_000.0,
        "overlap_minutes": 30.0,
    }
    values.update(overrides)
    return ShadeInput(**values)


def test_dawn_leaves_both_curtains_unchanged_before_morning_arc() -> None:
    result = shade(_input(sun_azimuth=100))

    assert result.phase is ShadePhase.OPEN
    assert (result.morning_position, result.afternoon_position) == (None, None)


def test_morning_arc_closes_only_verandah_curtain() -> None:
    result = shade(_input(sun_azimuth=87))

    assert result.phase is ShadePhase.MORNING
    assert (result.morning_position, result.afternoon_position) == (0, None)


def test_low_morning_sun_leaves_dawn_curtains_unchanged() -> None:
    result = shade(_input(sun_azimuth=80, sun_elevation=10))

    assert result.phase is ShadePhase.OPEN
    assert (result.morning_position, result.afternoon_position) == (None, None)


def test_afternoon_arc_closes_both_during_overlap() -> None:
    result = shade(_input(sun_rising=False, sun_azimuth=300, afternoon_overlap_started_at=900))

    assert result.phase is ShadePhase.AFTERNOON_OVERLAP
    assert (result.morning_position, result.afternoon_position) == (0, 0)


def test_afternoon_overlap_opens_verandah_after_delay() -> None:
    result = shade(_input(sun_rising=False, sun_azimuth=299, afternoon_overlap_started_at=-800))

    assert result.phase is ShadePhase.AFTERNOON
    assert (result.morning_position, result.afternoon_position) == (100, 0)


def test_evening_arc_leaves_backyard_curtain_unchanged() -> None:
    result = shade(_input(sun_rising=False, sun_azimuth=265, afternoon_overlap_started_at=-800))

    assert result.phase is ShadePhase.EVENING
    assert (result.morning_position, result.afternoon_position) == (None, None)


def test_night_leaves_curtains_for_dawn_night_automation() -> None:
    result = shade(_input(sun_above_horizon=False))

    assert result.phase is ShadePhase.NIGHT
    assert (result.morning_position, result.afternoon_position) == (None, None)
