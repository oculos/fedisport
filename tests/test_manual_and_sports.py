import pytest

from fedisport.domain import sports
from fedisport.domain.manual import ManualEntryError, parse_duration
from fedisport.web.views import stat_tiles


@pytest.mark.parametrize(
    "text,seconds",
    [("45", 2700), ("45:30", 2730), ("1:05:00", 3900), (" 2:00:05 ", 7205), ("90", 5400)],
)
def test_duration_formats(text, seconds):
    assert parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["", "abc", "45:75", "1:75:00", "1:2:3:4", "-5"])
def test_bad_durations_are_explained(text):
    with pytest.raises(ManualEntryError):
        parse_duration(text)


def test_registry_drives_gear_and_rates():
    assert sports.gear_applies("run", "shoes") and not sports.gear_applies("run", "bike")
    assert sports.gear_applies("ride", "bike") and sports.gear_applies("ride", "shoes")
    assert sports.gear_applies("yoga", "other") and not sports.gear_applies("yoga", "shoes")
    assert sports.get("strength").distance == "none"
    assert sports.get("unknown-sport").key == "other"


def test_swims_show_metres_and_pace_per_100m():
    tiles = {t["label"]: t for t in stat_tiles("swim", 1500, 1800, None, None)}
    assert tiles["Distance"]["value"] == "1,500" and tiles["Distance"]["unit"] == "m"
    assert tiles["Pace"]["value"] == "2:00" and tiles["Pace"]["unit"] == "/100 m"


def test_strength_has_no_distance_or_pace():
    labels = [t["label"] for t in stat_tiles("strength", None, 3600, None, 120)]
    assert labels == ["Moving time", "Heart rate"]
