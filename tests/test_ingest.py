import os
from pathlib import Path

import pytest

from fedisport.ingest.metrics import downsample, elevation_gain, haversine, summarize
from fedisport.ingest.model import ParseError
from fedisport.ingest.parsers import detect_format, normalize_sport, parse
from fedisport.ingest.privacy import PrivacyZone, trim

from .conftest import straight_line, to_gpx, to_tcx

STEP_M = 11.119  # 0.0001° of latitude


def test_straight_line_distance_and_moving_time():
    s = summarize(straight_line(101))
    assert s.distance_m == pytest.approx(100 * STEP_M, rel=1e-3)
    assert s.elapsed_s == 300
    assert s.moving_s == 300  # 3.7 m/s, never stopped
    assert s.avg_hr == pytest.approx(144.5, abs=0.1)


def test_pauses_are_not_moving_time():
    samples = straight_line(51)
    for s in samples[25:]:
        s.time = s.time.replace(minute=s.time.minute + 10)  # a 10-minute stop mid-run
    s = summarize(samples)
    assert s.elapsed_s > 600
    assert s.moving_s == pytest.approx(49 * 3)


def test_splits_interpolate_km_boundaries():
    s = summarize(straight_line(1000, dt=3))  # ~11.1 km at 11.12 m / 3 s
    assert [sp.index for sp in s.splits][:11] == list(range(1, 12))
    assert s.splits[0].elapsed_s == pytest.approx(1000 / STEP_M * 3, rel=1e-3)
    assert sum(sp.elapsed_s for sp in s.splits) == pytest.approx(s.elapsed_s, abs=0.01)


def test_elevation_noise_is_ignored_but_real_climbs_count():
    noisy = straight_line(200, ele=lambda i: 100 + (0.8 if i % 2 else -0.8))
    assert elevation_gain(noisy)[0] == 0
    climb = straight_line(101, ele=lambda i: 100 + i * 0.5)  # 50 m steady climb
    assert elevation_gain(climb)[0] == pytest.approx(50, abs=2)


def test_downsample_keeps_ends_and_thins():
    samples = straight_line(1000)
    thin = downsample(samples, step_m=50)
    assert thin[0] is samples[0] and thin[-1] is samples[-1]
    assert 200 < len(thin) < 240


@pytest.mark.parametrize("builder,fmt", [(to_gpx, "gpx"), (to_tcx, "tcx")])
def test_xml_formats_roundtrip(builder, fmt):
    samples = straight_line(101)
    activity = parse(f"x.{fmt}", builder(samples))
    assert activity.source_format == fmt
    assert activity.sport == "run"
    assert len(activity.samples) == 101
    assert activity.samples[10].hr == samples[10].hr
    assert summarize(activity.samples).distance_m == pytest.approx(100 * STEP_M, rel=1e-3)


def test_xml_entity_bombs_are_rejected():
    bomb = (
        b'<?xml version="1.0"?><!DOCTYPE gpx [<!ENTITY a "aaaaaaaaaa">'
        b'<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]><gpx>&b;</gpx>'
    )
    with pytest.raises(ParseError):
        parse("evil.gpx", bomb)


def test_unknown_files_are_rejected():
    with pytest.raises(ParseError):
        detect_format("notes.txt", b"hello")
    with pytest.raises(ParseError):
        parse("broken.fit", b"\x0e\x10\x00\x00\x00\x00\x00\x00.FIT" + b"\x00" * 20)


def test_garmin_indoor_gpx_export_gets_a_helpful_error():
    """Garmin Connect's GPX export of a treadmill run: header, name, type, empty segment."""
    empty = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<gpx creator="Garmin Connect" version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
        b"<metadata><time>2026-11-21T06:54:50.000Z</time></metadata>"
        b"<trk><name>Treadmill Running</name><type>treadmill_running</type><trkseg/></trk></gpx>"
    )
    with pytest.raises(ParseError, match=r"upload the \.fit or \.tcx"):
        parse("activity.gpx", empty)


def test_sport_normalization():
    assert normalize_sport("treadmill_running") == "run"
    assert normalize_sport("road_biking") == "ride"
    assert normalize_sport("Running") == "run"
    assert normalize_sport("cycling") == "ride"
    assert normalize_sport(None) == "other"
    assert normalize_sport("underwater_hockey") == "other"


FIT_FIXTURE = os.environ.get("FEDISPORT_FIT_FIXTURE")


@pytest.mark.skipif(not FIT_FIXTURE, reason="set FEDISPORT_FIT_FIXTURE to a dir of real .fit files")
@pytest.mark.parametrize("path", sorted(Path(FIT_FIXTURE or ".").glob("*.fit")) or [None])
def test_real_fit_files_agree_with_the_watch(path):
    """Our recomputation from raw samples must land close to what the watch itself reported.
    Real files stay outside the repo: they contain someone's actual GPS tracks."""
    if path is None:
        pytest.skip("no .fit files in FEDISPORT_FIT_FIXTURE")
    activity = parse(path.name, path.read_bytes())
    dev = activity.device
    assert dev is not None and dev.distance_m
    raw = summarize(activity.samples)
    assert raw.distance_m == pytest.approx(dev.distance_m, rel=0.01)
    assert raw.elapsed_s == pytest.approx(dev.elapsed_s, abs=5)
    if dev.ascent_m:
        assert raw.elevation_gain_m == pytest.approx(dev.ascent_m, rel=0.15, abs=5)
    final = summarize(activity.samples, device=dev)
    assert final.source == "device" and final.distance_m == dev.distance_m
    # the temperature is kept, with the device that measured it: the owner decides
    from fedisport.domain.ingest import _streams

    assert activity.recorded_by and activity.recorded_by.startswith("Garmin ")
    streams = _streams(activity.samples, activity.recorded_by)
    if "temp" in streams:
        assert streams["temp_by"] == activity.recorded_by
    assert final.moving_s <= dev.timer_s
    if not any(s.has_position for s in activity.samples):
        assert activity.indoor
    # the watch recorded its local time; Garmin always does
    assert activity.utc_offset_min is not None and activity.utc_offset_min % 15 == 0
    # the laps add up to the session
    assert activity.laps
    assert sum(lap.distance_m or 0 for lap in activity.laps) == pytest.approx(
        dev.distance_m, abs=20
    )


def test_device_totals_win_but_moving_time_is_capped_by_the_timer():
    from fedisport.ingest.model import DeviceTotals

    samples = straight_line(101)  # 300 s, all moving
    s = summarize(samples, device=DeviceTotals(distance_m=1200, timer_s=240, ascent_m=7))
    assert (s.distance_m, s.elevation_gain_m, s.timer_s, s.moving_s) == (1200, 7, 240, 240)
    assert s.source == "device"


# --- privacy zones -----------------------------------------------------------


def test_zone_trims_start_and_end():
    samples = straight_line(101)  # 0 → ~1112 m north
    home = PrivacyZone(60.0, 10.0, radius_m=200)
    work = PrivacyZone(samples[-1].lat, 10.0, radius_m=100)
    public = trim(samples, [home, work])
    assert all(not home.contains(s) and not work.contains(s) for s in public)
    assert haversine(60.0, 10.0, public[0].lat, public[0].lon) > 200
    assert haversine(samples[-1].lat, 10.0, public[-1].lat, public[-1].lon) > 100
    assert len(public) == 101 - 18 - 9  # 18 points within 200 m of home, 9 within 100 m of work


def test_zone_extra_trim_hides_the_circle_edge():
    samples = straight_line(101)
    plain = trim(samples, [PrivacyZone(60.0, 10.0, radius_m=200)])
    extra = trim(samples, [PrivacyZone(60.0, 10.0, radius_m=200, extra_trim_m=150)])
    assert extra[0].lat - plain[0].lat == pytest.approx(150 / 111_195, abs=0.00015)


def test_zone_trims_reversed_odometer_tracks_correctly():
    samples = straight_line(101)
    for i, s in enumerate(samples):
        s.distance = i * STEP_M  # device odometer present
    public = trim(samples, [PrivacyZone(samples[-1].lat, 10.0, radius_m=100, extra_trim_m=50)])
    assert samples[-1].lat - public[-1].lat > 140 / 111_195


def test_activity_entirely_inside_a_zone_has_no_public_route():
    samples = straight_line(10)
    assert trim(samples, [PrivacyZone(60.0, 10.0, radius_m=500)]) == []


def test_the_recording_device_gets_a_readable_name():
    from fedisport.ingest.parsers import _device_label

    assert _device_label("garmin", "edge_1040") == "Garmin Edge 1040"
    assert _device_label("garmin", "fr945_lte") == "Garmin FR945 LTE"
    assert _device_label("wahoo_fitness", None) == "Wahoo"
    assert _device_label(None, "edge_1040") is None and _device_label(255, 12) is None
