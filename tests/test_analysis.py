"""Best efforts: the fastest stretch inside an activity, read from the stored streams."""

from datetime import UTC, datetime

import pytest

from fedisport.domain.analysis import best_efforts
from fedisport.domain.analysis.bests import Best
from fedisport.web.views import best_badges, bests_view


def stream(segments):
    """[(metres, seconds per km), ...] → 10 m-spaced d/t streams like ingest stores."""
    d, t = [0.0], [0.0]
    for metres, pace in segments:
        for _ in range(int(metres / 10)):
            d.append(d[-1] + 10)
            t.append(t[-1] + pace / 100)
    return {"d": d, "t": t}


def test_the_fast_middle_of_a_long_run_is_the_best_5k():
    s = stream([(3000, 360), (5000, 240), (4000, 360)])  # 4:00/km in the middle
    (one, five, ten) = best_efforts.run("run", s)
    assert five.key == "best_5000" and five.value == pytest.approx(1200, abs=0.5)
    assert five.detail["d0"] == pytest.approx(3000, abs=10)
    assert one.value == pytest.approx(240, abs=0.5)
    assert ten.value == pytest.approx(5000 * 0.24 + 5000 * 0.36, abs=1)


def test_windows_are_interpolated_not_snapped_to_samples():
    s = {"d": [0, 400, 1100], "t": [0, 100, 200]}  # 1 km somewhere inside
    w = best_efforts.best_window(s["d"], s["t"], 1000, 7.0)
    # start at 100 m: 25 s in, so 1000 m takes 200 - 25 s
    assert w["s"] == pytest.approx(175) and w["d0"] == pytest.approx(100)


def test_shorter_than_the_distance_has_no_effort():
    assert [m.key for m in best_efforts.run("run", stream([(4990, 300)]))] == ["best_1000"]


def test_gps_glitches_dont_make_records():
    s = stream([(2000, 300), (1000, 100), (2000, 300)])  # 1 km in 1:40: a teleport
    one = best_efforts.run("run", s)[0]
    assert one.value > 140  # the glitch window is skipped; a plausible one wins
    # a whole 5 km window containing it is still plausible, and counts
    assert best_efforts.best_window(s["d"], s["t"], 5000, 7.0) is not None


def test_per_sport_distances():
    s = stream([(41000, 120)])  # 30 km/h
    assert [m.key for m in best_efforts.run("ride", s)] == ["best_20000", "best_40000"]
    assert best_efforts.run("walk", s) == []
    assert best_efforts.run("run", {"d": [0, 1], "t": [0]}) == []  # broken streams


def test_profile_rows_and_activity_badges():
    when = datetime(2025, 8, 29, 6, 18, tzinfo=UTC)
    bests = [
        Best("run", "best_5000", "5 km", 5000, 1184.2, 7, "Tempo", when, 120),
        Best("run", "longest", "Longest", 42500, 12600, 9, "Marathon", when, 120),
        Best("ride", "best_20000", "20 km", 20000, 2400, 7, "Tempo", when, 120),
    ]
    (run, ride) = bests_view(bests, "Europe/Oslo")
    assert run["sport"] == "Run"
    assert run["rows"][0] | {} == run["rows"][0] and run["rows"][0]["value"] == "19:44"
    assert run["rows"][0]["rate"] == "3:57/km" and run["rows"][0]["when"] == "29 Aug 2025"
    assert run["rows"][1]["value"] == "42.5 km"
    assert ride["rows"][0]["rate"] == "30.0 km/h"
    assert best_badges(bests, 7) == ["Best 5 km", "Best 20 km"]
    assert best_badges(bests, 9) == ["Longest run"]


def test_a_jump_in_the_track_is_never_part_of_an_effort():
    """Activity 482: after a pause the distance jumps 845 m in 3 s as the GPS catches up.
    Every window over the jump would otherwise look like a record (1 km in 2:27)."""
    s = stream([(3100, 330)])
    d, t = s["d"], s["t"]
    d.append(d[-1] + 845)
    t.append(t[-1] + 3)
    tail = stream([(6000, 330)])
    d += [d[-1] + x for x in tail["d"][1:]]
    t += [t[-1] + x for x in tail["t"][1:]]
    one, five = best_efforts.run("run", {"d": d, "t": t})[:2]
    assert one.value == pytest.approx(330, abs=1)  # an honest km, not 2:27
    assert five.value == pytest.approx(1650, abs=1)  # found after the jump
    assert not five.detail["d0"] < 3100 + 845 < five.detail["d0"] + 5000


def test_fast_real_running_is_not_a_jump():
    s = stream([(2000, 300), (400, 150), (2000, 300)])  # 400 m at 2:30/km: a hard rep
    prefix = best_efforts.jumps(s["d"], s["t"], best_efforts.JUMP_SPEED["run"])
    assert prefix[-1] == 0
