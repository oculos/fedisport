from datetime import UTC, datetime

from fedisport.domain.localtime import default_title, local_start, valid_timezone

START = datetime(2026, 11, 17, 11, 44, 33, tzinfo=UTC)


def test_watch_offset_wins_over_profile_timezone():
    t = local_start(START, 60, "America/New_York")
    assert (t.hour, t.minute) == (12, 44)


def test_profile_timezone_is_the_fallback_and_knows_dst():
    assert local_start(START, None, "Europe/Oslo").hour == 12  # CET in November
    summer = datetime(2026, 7, 1, 6, 0, tzinfo=UTC)
    assert local_start(summer, None, "Europe/Oslo").hour == 8  # CEST
    assert local_start(START, None, "Not/AZone").hour == 11  # garbage → UTC, never a crash


def test_titles_follow_local_time_and_device_labels():
    morning = local_start(datetime(2026, 11, 21, 6, 54, tzinfo=UTC), 60, "UTC")
    assert default_title("run", morning, False, None) == "Morning run"
    assert default_title("run", morning, True, "treadmill") == "Treadmill run"
    assert default_title("ride", morning, True, "indoor_cycling") == "Indoor ride"
    assert default_title("swim", morning, True, "lap_swimming") == "Pool swim"
    assert default_title("run", local_start(START, 60, "UTC"), False, "generic") == "Lunch run"


def test_timezone_validation():
    assert valid_timezone("Europe/Oslo") and not valid_timezone("Mars/Olympus")
