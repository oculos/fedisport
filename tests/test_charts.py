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
