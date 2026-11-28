"""Adverse weather in the hourly forecast (rain, snow, thunderstorms, fog), grouped into
time windows for the markers on the weather overview's hourly chart.

Open-Meteo semantics this relies on: an hourly `weather_code` is the condition *at* its
timestamp, while `precipitation_probability` covers the hour *before* it. So the hour that
starts at T counts as wet when the code at T is wet and the probability at T+1h is high
enough.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from inkydash.providers.openmeteo import Hour

KINDS = ("thunder", "snow", "rain", "fog")
SEVERITY = {"thunder": 4, "snow": 3, "rain": 2, "showers": 2, "fog": 1}

START_PROB = 50   # % an hour needs to open a precipitation window
KEEP_PROB = 30    # % an hour needs to keep an open window going (hysteresis)
WET_MM = 0.1      # mm per 15 min that counts as "it's falling" in the 15-minute data
HEAVY = {65, 67, 75, 82, 86}
SHOWERS = {80, 81, 82, 85, 86}


def kind_of(code: int | None) -> str | None:
    """Our event kind for a WMO code: drizzle and freezing rain count as rain."""
    if code is None:
        return None
    if code in (45, 48):
        return "fog"
    if 51 <= code <= 67 or 80 <= code <= 82:
        return "rain"
    if 71 <= code <= 77 or code in (85, 86):
        return "snow"
    if code >= 95:
        return "thunder"
    return None


def _group(kind: str) -> str:
    """Kinds that share one window: a thunderstorm inside rain doesn't split the rain."""
    return "rain" if kind in ("rain", "thunder") else kind


@dataclass
class Event:
    kind: str                 # thunder | snow | rain | showers | fog
    first: int                # index of the first hour (in the hours given)
    last: int                 # index of the last hour, inclusive
    start: datetime           # start of the first hour, or a 15-minute time when known
    end: datetime             # end of the last hour
    code: int                 # most severe WMO code inside the window (for the icon)
    ongoing: bool = False     # already happening at the first hour shown
    precise_start: bool = False

    @property
    def hours(self) -> int:
        return self.last - self.first + 1

    @property
    def severity(self) -> int:
        return SEVERITY[self.kind]


def _code_rank(code: int) -> tuple[int, int, int]:
    return SEVERITY.get(kind_of(code) or "", 0), int(code in HEAVY), code


def find_events(hours: Sequence[Hour], next_prob: float | None = None,
                quarter: Sequence[tuple[datetime, float]] = (), now: datetime | None = None,
                kinds: Sequence[str] = KINDS) -> list[Event]:
    """Windows of adverse weather in `hours` (consecutive hourly steps, first one = the current hour).

    `next_prob` is the probability stamped one hour after the last hour (it describes that
    last hour); `quarter` is the 15-minute precipitation (preceding-15-minute sums) used to
    sharpen the start of rain and snow that begins within its range.
    """
    n = len(hours)
    probs = [h.precip_prob for h in hours[1:]] + [next_prob]

    # 1. which group each hour belongs to, with hysteresis on the probability
    marks: list[str | None] = [None] * n
    for i, h in enumerate(hours):
        k = kind_of(h.code)
        if k is None:
            continue
        g = _group(k)
        if g == "fog":
            marks[i] = "fog"
            continue
        p = probs[i]
        need = KEEP_PROB if i and marks[i - 1] == g else START_PROB
        if p is None or p >= need:
            marks[i] = g

    # 2. runs of the same group
    runs: list[list[int]] = []
    for i, g in enumerate(marks):
        if g is None:
            continue
        if runs and marks[runs[-1][-1]] == g and i - runs[-1][-1] - 1 <= 1:
            runs[-1].append(i)          # a gap of one hour or less joins the runs
        else:
            runs.append([i])

    # 3. showers: same-group runs 2–3 h apart become one "showers" window when they're
    #    shower codes and the stretch is at least half wet
    merged: list[tuple[list[int], bool]] = []
    for r in runs:
        if merged:
            prev, showery = merged[-1]
            gap = r[0] - prev[-1] - 1
            g = marks[r[0]]
            if (g == "rain" and marks[prev[0]] == g and gap <= 3
                    and any(hours[i].code in SHOWERS for i in prev + r)):
                span = r[-1] - prev[0] + 1
                if len(prev) + len(r) >= span / 2:
                    merged[-1] = (prev + r, True)
                    continue
        merged.append((r, False))

    # 4. events, dropping lone hours that aren't severe
    events: list[Event] = []
    for idx, showery in merged:
        first, last = idx[0], idx[-1]
        codes = [hours[i].code for i in idx if hours[i].code is not None]
        code = max(codes, key=_code_rank)  # type: ignore[arg-type]
        g = marks[first]
        kind = "fog" if g == "fog" else "snow" if g == "snow" else (
            "thunder" if kind_of(code) == "thunder" else "showers" if showery else "rain")
        if last == first and kind != "thunder" and code not in HEAVY:
            continue
        if kind not in kinds and not (kind == "showers" and "rain" in kinds):
            continue
        start = hours[first].time
        ev = Event(kind, first, last, start, hours[last].time + timedelta(hours=1), code,  # type: ignore[arg-type]
                   ongoing=first == 0)
        if kind in ("rain", "showers", "snow", "thunder") and quarter:
            _sharpen(ev, quarter, now)
        events.append(ev)
    return events


def _sharpen(ev: Event, quarter: Sequence[tuple[datetime, float]], now: datetime | None) -> None:
    """Move the start to where the 15-minute data has it begin, if that's within an hour of
    the hourly start and still ahead of us."""
    lo, hi = ev.start - timedelta(hours=1), ev.start + timedelta(hours=1)
    if quarter[-1][0] < ev.start + timedelta(minutes=15):
        return                                  # the 15-minute data doesn't reach that far
    run: datetime | None = None                 # start of the current wet run
    for t, p in quarter:
        begin = t - timedelta(minutes=15)       # each value is the sum of the preceding 15 minutes
        if p < WET_MM:
            run = None
            continue
        run = run or begin
        if lo <= begin <= hi:
            if run < lo or (now is not None and run <= now):
                return                          # already falling, or the data disagree: keep the hour
            ev.start, ev.precise_start, ev.ongoing = run, True, False
            return
