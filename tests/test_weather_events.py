"""Adverse-weather windows for the hourly chart markers."""

from datetime import UTC, datetime, timedelta

import pytest

from inkydash.providers.openmeteo import Hour
from inkydash.weather_events import find_events

T0 = datetime(2026, 11, 16, 6, 0, tzinfo=UTC)
NOW = T0 + timedelta(minutes=20)


def hours(codes, probs=None):
    """`probs[i]` describes hour i (the forecast stamps it on hour i+1); default: 80% when coded wet."""
    probs = probs or [80 if c and c >= 50 else 5 for c in codes]
    hs = [Hour(T0 + timedelta(hours=i), 5.0, None, 0.0, c, True) for i, c in enumerate(codes)]
    for i in range(1, len(hs)):
        hs[i].precip_prob = probs[i - 1]
    return hs, probs[-1]


def events(codes, probs=None, **kw):
    hs, nxt = hours(codes, probs)
    return find_events(hs, nxt, **kw)


def test_snow_window_with_times():
    (e,) = events([3, 3, 73, 73, 73, 3, 3])
    assert (e.kind, e.first, e.last, e.code) == ("snow", 2, 4, 73)
    assert e.start == T0 + timedelta(hours=2) and e.end == T0 + timedelta(hours=5)
    assert not e.ongoing


def test_a_one_hour_gap_joins_two_runs():
    (e,) = events([61, 61, 3, 61, 61, 3, 3])
    assert (e.kind, e.first, e.last) == ("rain", 0, 4)
    assert e.ongoing


def test_a_longer_gap_keeps_two_windows():
    a, b = events([61, 61, 3, 3, 3, 61, 61])
    assert (a.first, a.last, b.first, b.last) == (0, 1, 5, 6)


def test_scattered_showers_become_one_showers_window():
    (e,) = events([3, 80, 80, 3, 3, 80, 80, 3])
    assert (e.kind, e.first, e.last) == ("showers", 1, 6)


def test_lone_hours_need_to_be_severe():
    assert events([3, 3, 53, 3, 3]) == []                         # one hour of drizzle
    assert [e.kind for e in events([3, 3, 95, 3, 3])] == ["thunder"]
    assert [e.code for e in events([3, 3, 65, 3, 3])] == [65]     # heavy rain


def test_probability_hysteresis():
    # 45% can't open a window, but keeps one open that started at 60%
    assert events([61, 61, 3], [45, 45, 5]) == []
    (e,) = events([61, 61, 61, 3], [60, 45, 35, 5])
    assert (e.first, e.last) == (0, 2)
    # dropping below 30% ends it
    (e,) = events([61, 61, 61, 61, 3], [60, 60, 20, 20, 5])
    assert (e.first, e.last) == (0, 1)


def test_fog_ignores_precipitation_probability():
    (e,) = events([3, 45, 45, 48, 3], [5] * 5)
    assert (e.kind, e.first, e.last) == ("fog", 1, 3)


def test_rain_turning_to_snow_gives_two_windows():
    a, b = events([61, 61, 73, 73, 3])
    assert (a.kind, a.last, b.kind, b.first) == ("rain", 1, "snow", 2)


def test_thunder_inside_rain_labels_the_window():
    (e,) = events([61, 95, 61, 3])
    assert (e.kind, e.code, e.first, e.last) == ("thunder", 95, 0, 2)


def test_kinds_filter():
    assert events([3, 45, 45, 3], kinds=["rain", "snow"]) == []


@pytest.mark.parametrize(("wet_from", "expected"), [(3, 45), (0, None)])
def test_quarter_hour_data_sharpens_the_start(wet_from, expected):
    hs, nxt = hours([3, 3, 61, 61, 3])
    # 15-minute sums stamped at the end of their quarter; it starts raining at 07:45
    quarter = [(T0 + timedelta(minutes=15 * (i + 1)), 0.5 if i >= wet_from + 4 else 0.0) for i in range(16)]
    if expected is None:     # already wet at NOW: keep the hourly window
        quarter = [(t, 0.5) for t, _ in quarter]
    (e,) = find_events(hs, nxt, quarter, NOW)
    if expected is None:
        assert e.start == T0 + timedelta(hours=2) and not e.precise_start
    else:
        assert e.start == T0 + timedelta(hours=1, minutes=expected) and e.precise_start
