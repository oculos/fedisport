from fedisport.domain.privacy import linestring, parse_linestring_m
from fedisport.web import routeviz

from .conftest import straight_line

STEP_M = 11.119


def track(n=901, slow_from=None, dt=3, slow_dt=6):
    """Due north, (lat, lon, seconds); slower (bigger time steps) after `slow_from`."""
    pts, t = [], 0.0
    for i in range(n):
        pts.append((60 + i * 0.0001, 10.0, t))
        t += slow_dt if slow_from is not None and i >= slow_from else dt
    return pts


def test_linestring_m_roundtrip_keeps_time_from_the_real_start():
    samples = straight_line(5, dt=3)
    wkt = linestring(samples[2:], t0=samples[0].time)  # a trimmed piece
    assert wkt.startswith("SRID=4326;LINESTRINGM(")
    pts = parse_linestring_m(wkt.split(";", 1)[1].replace("LINESTRINGM", "LINESTRING M "))
    assert [round(p[2]) for p in pts] == [6, 9, 12]  # seconds since the real start, not 0


def test_fast_and_slow_halves_get_opposite_colours():
    view = routeviz.build(track(slow_from=450), sport="run", markers=False)
    steps = [s.step for s in view.segments]
    first_half, second_half = steps[: len(steps) // 3], steps[-len(steps) // 3 :]
    assert max(first_half) <= routeviz.MID and min(second_half) >= routeviz.MID
    assert min(steps) < routeviz.MID < max(steps)  # both arms actually used
    assert view.legend["fast"].endswith("/km") and view.legend["kind"] == "pace"
    assert all(s.label.startswith("about ") for s in view.segments)


def test_steady_effort_stays_near_typical():
    view = routeviz.build(track(), sport="run", markers=False)
    assert {s.step for s in view.segments} <= {3, 4, 5}


def test_rides_use_speed_and_sports_without_rate_are_plain():
    assert routeviz.build(track(), sport="ride").legend["fast"].endswith("km/h")
    view = routeviz.build(track(), sport="strength")
    assert view.legend is None and {s.step for s in view.segments} == {-1}


def test_km_markers_count_from_the_real_start_and_match_the_official_distance():
    full = track(n=901)  # ~10 km
    visible = full[45:-45]  # ~500 m hidden at each end (privacy)
    view = routeviz.build(visible, sport="run", full=full, total_distance_m=10_000)
    labels = [m.label for m in view.markers]
    assert labels == [str(k) for k in range(1, 10)]  # km 1..9 fall inside the visible part
    assert view.marker_every_km == 1
    long = routeviz.build(track(n=4000), sport="ride", total_distance_m=44_000)
    assert long.marker_every_km == 5 and [m.label for m in long.markers][:2] == ["5", "10"]


def test_thumbnails_have_no_markers_and_few_points():
    view = routeviz.build(track(), sport="run", width=120, height=90, markers=False, max_points=90)
    assert view.markers == [] and view.outline.count("L") <= 95
