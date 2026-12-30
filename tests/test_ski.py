"""Skiing: cross-country and alpine, from the words files use for them."""

from datetime import UTC, datetime, timedelta

from fedisport.ingest.model import Sample
from fedisport.ingest.parsers import normalize_sport, parse

from .conftest import to_gpx


def test_garmin_and_other_ski_words():
    for raw in ("cross_country_skiing_ws", "skate_skiing_ws", "cross_country_skiing",
                "NordicSki"):  # fmt: skip
        assert normalize_sport(raw) == "ski", raw
    for raw in ("resort_skiing", "resort_skiing_snowboarding_ws", "alpine_skiing",
                "snowboarding", "backcountry_skiing", "AlpineSki"):  # fmt: skip
        assert normalize_sport(raw) == "alpine_ski", raw


def test_garmin_gpx_exports_of_ski_days():
    t0 = datetime(2026, 12, 27, 10, tzinfo=UTC)
    pts = [Sample(time=t0 + timedelta(seconds=i * 3), lat=60 + i * 1e-4, lon=10.0,
                  ele=500 - i, hr=120) for i in range(100)]  # fmt: skip
    assert parse("a.gpx", to_gpx(pts, "resort_skiing")).sport == "alpine_ski"
    assert parse("a.gpx", to_gpx(pts, "cross_country_skiing_ws")).sport == "ski"
