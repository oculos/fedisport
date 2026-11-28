"""Laps: shown plainly unless the file itself says which were work and rest."""

from datetime import UTC, datetime, timedelta

import pytest

from fedisport.domain.laps import interval_label, to_rows, worth_showing
from fedisport.ingest.model import Lap
from fedisport.ingest.parsers import parse
from fedisport.web.views import lap_rows

from .conftest import straight_line, to_tcx


def lap(m, s, trigger="manual", intensity=None, hr=140, step=None):
    row = {"m": m, "timer": s, "elapsed": s, "trigger": trigger, "hr": hr}
    if intensity:
        row["intensity"] = intensity
    if step is not None:
        row["step"] = step
    return row


def bislett():
    """Activity 66, '6x1 interval @ Bislett' (a structured Garmin workout), as the watch
    wrote it: warm-up, 6 × 1000 m (distance trigger), 2:00 rests (time), cool-down."""
    work = [210.4, 209.0, 207.7, 207.4, 215.2, 212.5]
    rest = [460, 460, 470, 450, 450, 470]
    laps = [lap(920, 241.4, "manual", "warmup", step=0)]
    for i, (w, r) in enumerate(zip(work, rest, strict=True)):
        laps.append(lap(1000, w, "distance", "active", step=1))
        if i < 5:
            laps.append(lap(r, 120.0, "time", "rest", step=2))
    laps.append(lap(470, 120.0, "time", "rest", step=2))
    laps.append(lap(330, 80.8, "session_end", "cooldown", step=4))
    return laps


def test_structured_workout_gets_kinds_and_a_label():
    laps = bislett()
    assert len(laps) == 14
    assert worth_showing(laps)
    assert interval_label(laps) == "Intervals · 6 × 1 km"
    view = lap_rows(laps, "run", show_hr=True)
    assert view["tagged"]
    kinds = [r["kind"] for r in view["rows"]]
    assert kinds[:3] == ["Warm-up", "Work", "Rest"] and kinds[-1] == "Cool-down"
    # fastest is a rep, never a rest or the warm-up
    fastest = [r for r in view["rows"] if r["fastest"]]
    assert len(fastest) == 1 and fastest[0]["kind"] == "Work" and fastest[0]["n"] == 8
    assert all(r["easy"] for r in view["rows"] if r["kind"] != "Work")


def test_auto_km_laps_are_left_to_the_splits():
    laps = [lap(1000, 300, "distance", "active") for _ in range(10)] + [
        lap(420, 130, "session_end")
    ]
    assert not worth_showing(laps)
    assert lap_rows(laps, "run", show_hr=True) is None
    miles = [lap(1609.3, 480, "distance") for _ in range(5)] + [lap(900, 270, "session_end")]
    assert not worth_showing(miles)


def test_ordinary_garmin_run_tagged_active_everywhere_is_not_a_workout():
    laps = [lap(1000, 300, "distance", "active") for _ in range(5)]
    assert interval_label(laps) is None


def test_manual_laps_show_plainly_without_guessing():
    # looks like intervals by speed, but nothing in the file says so
    laps = [lap(2000, 660), lap(400, 80), lap(200, 70), lap(400, 79), lap(200, 72), lap(1500, 500)]
    assert worth_showing(laps)
    assert interval_label(laps) is None
    view = lap_rows(laps, "run", show_hr=True)
    assert not view["tagged"] and all(r["kind"] is None and not r["easy"] for r in view["rows"])


def test_time_based_reps_and_pyramids():
    timed = [lap(1500, 600, "manual", "warmup")]
    for _ in range(8):
        timed += [lap(300, 60.0, "time", "active"), lap(150, 60.0, "time", "recovery")]
    assert interval_label(timed) == "Intervals · 8 × 1:00"
    pyramid = [lap(1000, 360, "manual", "warmup")]
    for m in (400, 800, 1200, 800, 400):
        pyramid += [lap(m, m / 4.5, "distance", "active"), lap(200, 90, "time", "rest")]
    assert interval_label(pyramid) == "Intervals · 5 reps"
    short = [lap(1000, 360, "manual", "warmup")]
    for _ in range(10):
        short += [lap(400, 80, "distance", "active"), lap(100, 60, "time", "rest")]
    assert interval_label(short) == "Intervals · 10 × 400 m"


def test_tempo_workout_without_rest_is_tagged_but_not_intervals():
    laps = [
        lap(2000, 660, "manual", "warmup"),
        lap(6000, 1500, "distance", "active"),
        lap(1500, 520, "manual", "cooldown"),
    ]
    assert worth_showing(laps)
    assert interval_label(laps) is None
    assert lap_rows(laps, "run", show_hr=True)["tagged"]


def test_one_lap_is_not_a_table():
    assert not worth_showing([lap(10000, 3000)])
    assert not worth_showing([])
    assert not worth_showing(None)


def test_lap_heart_rate_is_for_the_owner_only():
    view = lap_rows(bislett(), "run", show_hr=False)
    assert not view["has_hr"] and all(r["hr"] is None for r in view["rows"])


def test_rows_are_offsets_without_nones():
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    rows = to_rows([Lap(start=t0 + timedelta(seconds=90), distance_m=400.04, trigger="time")], t0)
    assert rows == [{"at": 90.0, "m": 400.0, "trigger": "time"}]


def test_tcx_laps_are_read():
    samples = straight_line(101)
    data = to_tcx(samples).decode()
    t = samples[0].time.isoformat().replace("+00:00", "Z")
    data = data.replace(
        "<Lap>",
        f'<Lap StartTime="{t}"><TotalTimeSeconds>100</TotalTimeSeconds>'
        "<DistanceMeters>1112</DistanceMeters><AverageHeartRateBpm><Value>150</Value>"
        "</AverageHeartRateBpm><Intensity>Resting</Intensity><TriggerMethod>Manual</TriggerMethod>",
    )
    (only,) = parse("x.tcx", data.encode()).laps
    assert only.distance_m == pytest.approx(1112) and only.timer_s == 100
    assert only.avg_hr == 150 and only.trigger == "manual"
    assert only.intensity is None  # TCX Intensity isn't trusted (yet)


def test_laps_after_the_workout_are_not_reps():
    """Activity 429: six 1 km reps, then the run home, still tagged "active" but with no
    workout step, plus an 18 m blip as the watch stopped."""
    laps = [lap(1000, 300, "distance", "warmup", step=0), lap(380, 110, "manual", "warmup", step=0)]
    for _ in range(6):
        laps += [
            lap(1000, 207, "distance", "active", step=1),
            lap(490, 120, "time", "rest", step=2),
        ]
    laps += [lap(40, 15, "manual", "cooldown", step=4), lap(10, 4, "session_end", "cooldown")]
    laps += [lap(1000, 271.5, "distance", "active"), lap(18, 4.7, "session_end", "active")]
    assert interval_label(laps) == "Intervals · 6 × 1 km"
    rows = lap_rows(laps, "run", show_hr=True)["rows"]
    assert [r["kind"] for r in rows[-2:]] == ["After", "After"]
    assert not any(r["fastest"] for r in rows[-2:])


def test_a_rep_can_span_several_laps():
    """Activity 116: each rep is one workout step of two 550 m auto-laps plus the lap
    press that ended it, so 18 work laps are 6 reps."""
    laps = [lap(550, 160, "distance", "warmup", step=0)]
    for press in (66, 85, 94, 85, 108, 99):
        laps += [lap(550, 120, "distance", "active", step=1)] * 2
        laps += [lap(press, 18, "manual", "active", step=1)]
        laps += [lap(550, 200, "distance", "rest", step=2), lap(60, 25, "manual", "rest", step=2)]
    laps += [lap(550, 180, "distance", "cooldown", step=4)]
    assert interval_label(laps) == "Intervals · 6 reps"  # ended by a press: no target


def test_lap_press_reps_say_reps_not_a_distance():
    """Activity 382: reps ended by pressing lap at about 725 m. The distance wasn't the
    target, so the label doesn't claim one."""
    laps = [lap(1000, 300, "distance", "warmup", step=0)]
    for m in (727, 722, 725, 726, 727, 732):
        laps += [lap(m, 205, "manual", "active", step=1), lap(520, 180, "manual", "rest", step=2)]
    assert interval_label(laps) == "Intervals · 6 reps"
