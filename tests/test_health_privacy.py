"""Heart rate is health data: only the owner sees it, anywhere on the activity page."""

import json
from types import SimpleNamespace

from fedisport.domain.ingest import _streams
from fedisport.ingest.metrics import summarize
from fedisport.web.views import activity_view

from .test_laps import bislett


def view(run, show_health: bool, visibility="followers"):
    s = summarize(run.samples)
    return activity_view(
        title="Run",
        sport="run",
        start_time=s.start_time,
        athlete_name="A",
        handle="@a@example.org",
        distance_m=s.distance_m,
        moving_s=s.moving_s,
        elevation_gain_m=s.elevation_gain_m,
        avg_hr=s.avg_hr,
        route_view=SimpleNamespace(outline=None),
        streams=_streams(run.samples),
        splits=[{"m": x.distance_m, "s": x.elapsed_s} for x in s.splits],
        indoor=True,
        visibility=visibility,
        source_note="",
        privacy=None,
        laps=bislett(),
        show_health=show_health,
    )


def test_owner_sees_heart_rate_everywhere(run):
    v = view(run, show_health=True)
    assert any(t["label"] == "Heart rate" for t in v["tiles"])
    assert any(c["key"] == "hr" for c in v["charts"]["charts"])
    assert any(sp["hr"] for sp in v["splits"]) and v["laps"]["has_hr"]
    assert v["health_private"]
    assert not view(run, show_health=True, visibility="private")["health_private"]


def test_nobody_else_gets_heart_rate_anywhere(run):
    v = view(run, show_health=False)
    assert not any(t["label"] == "Heart rate" for t in v["tiles"])
    assert not any(c["key"] == "hr" for c in v["charts"]["charts"])
    assert "hr" not in v["charts"]["data"]  # the crosshair's numbers, embedded in the page
    assert not any(sp["hr"] for sp in v["splits"])
    assert not v["laps"]["has_hr"]
    assert not v["health_private"]
    assert "bpm" not in json.dumps(v, default=str)
