from fedisport.web.charts import stream_charts
from fedisport.web.views import split_rows


def streams(n=400, hr=True, ele=True, stop_at=None):
    """10 m per sample at 3.3 m/s; optional stop (time passes, distance doesn't)."""
    t, d, out_t, out_d = 0.0, 0.0, [], []
    for i in range(n):
        out_t.append(round(t))
        out_d.append(d)
        if stop_at and i == stop_at:
            t += 120  # a two-minute stop
        t += 3
        d += 10
    return {
        "t": out_t,
        "d": out_d,
        "ele": [200 + (i % 100) * 0.5 for i in range(n)] if ele else [None] * n,
        "hr": [130 + i // 20 for i in range(n)] if hr else [None] * n,
    }


def test_all_three_charts_on_one_distance_axis():
    c = stream_charts(streams(), "run")
    assert [ch["key"] for ch in c["charts"]] == ["ele", "hr", "rate"]
    hr = c["charts"][1]
    assert hr["summary"].startswith("avg ") and hr["top"] == "149 bpm" and "avg_y" in hr
    assert c["charts"][2]["title"] == "Pace" and c["charts"][2]["top"].endswith("/km")
    assert c["data"]["total_km"] == 3.99 and len(c["data"]["d"]) == len(c["data"]["hr"])
    assert [t["label"] for t in c["axis_km"]][:3] == ["0", "0.5", "1"]


def test_missing_data_hides_charts_instead_of_drawing_nothing():
    c = stream_charts(streams(hr=False, ele=False), "run")
    assert [ch["key"] for ch in c["charts"]] == ["rate"]
    assert stream_charts({}, "run") is None  # manual entries have no streams
    assert stream_charts(streams(hr=False, ele=False), "strength") is None


def test_rides_show_speed_and_stops_do_not_squash_the_scale():
    c = stream_charts(streams(stop_at=200), "ride")
    rate = c["charts"][-1]
    assert rate["title"] == "Speed" and rate["top"].endswith("km/h")
    assert float(rate["bottom"].split()[0]) > 5  # the stop didn't drag the bottom to 0


def test_splits_get_average_heart_rate():
    s = streams(n=250)  # 2.5 km
    rows = split_rows([{"m": 1000, "s": 300}, {"m": 1000, "s": 300}, {"m": 490, "s": 150}], s)
    assert [r["hr"] for r in rows] == [132, 137, 141]
    assert all(r["hr"] is None for r in split_rows([{"m": 1000, "s": 300}], {}))


def ride(n=1200):
    """A 12 km ride, 10 m apart: 8 m/s, with a fast descent (16 m/s, 58 km/h) over the
    last 15% and power, cadence and temperature from a bike computer."""
    t, out_t, out_d = 0.0, [], []
    for i in range(n):
        out_t.append(round(t, 1))
        out_d.append(i * 10.0)
        t += 10 / (16.0 if i > n * 0.85 else 8.0)
    return {"t": out_t, "d": out_d, "ele": [None] * n, "hr": [None] * n,
            "power": [0 if i > n * 0.85 else 180 + i % 40 for i in range(n)],  # coasting down
            "cad": [0 if i > n * 0.85 else 85 + i % 6 for i in range(n)],
            "temp": [12.0 + i / n * 3 for i in range(n)],
            "temp_by": "Garmin Edge 1040"}  # fmt: skip


def test_a_ride_shows_its_descent_power_cadence_and_temperature():
    c = stream_charts(ride(), "ride")
    keys = [ch["key"] for ch in c["charts"]]
    assert keys == ["rate", "power", "cad", "temp"]
    by = {ch["key"]: ch for ch in c["charts"]}
    assert float(by["rate"]["top"].split()[0]) > 55  # the descent isn't capped at cruising speed
    assert by["power"]["summary"].startswith("avg ") and by["power"]["summary"].endswith("W")
    assert "max 219 W" in by["power"]["summary"] and by["power"]["bottom"] == "0 W"
    assert "while pedalling" in by["cad"]["summary"] and "avg 87 rpm" in by["cad"]["summary"]
    assert by["temp"]["summary"].startswith("12–15 °C")
    assert by["temp"]["summary"].endswith("measured by Garmin Edge 1040")
    data = c["data"]
    assert len(data["power"]) == len(data["cad"]) == len(data["temp"]) == len(data["d"])


def test_cadence_is_for_bikes_and_the_owner_can_hide_temperature():
    run = stream_charts(ride(), "run")
    keys = [ch["key"] for ch in run["charts"]]
    assert "cad" not in keys and "temp" in keys  # a runner's cadence is another unit
    hidden = stream_charts(ride(), "ride", show_temp=False)  # their watch reads the wrist
    assert "temp" not in [ch["key"] for ch in hidden["charts"]] and "temp" not in hidden["data"]


def test_splits_of_any_length_and_speed_on_a_bike():
    from fedisport.web.views import default_split_km, splits_every

    r = ride()  # 11.99 km
    five = splits_every(r, 5000)
    assert [round(sp["m"]) for sp in five] == [5000, 5000, 1990]
    assert five[0]["s"] == 625.0  # 5 km at 8 m/s
    rows = split_rows(five, r, "ride", 5)
    assert [x["label"] for x in rows] == ["5", "10", "12.0"]
    assert rows[0]["pace"] == "28.8"  # km/h on a bike
    assert default_split_km("ride") == 5 and default_split_km("run") == 1
    assert splits_every(r, 20000) == []  # shorter than one split


def test_average_power_comes_from_the_whole_file_when_known():
    c = stream_charts(ride(), "ride", avg_power=94.0)
    power = next(ch for ch in c["charts"] if ch["key"] == "power")
    assert power["summary"].startswith("avg 94 ")
