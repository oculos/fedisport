"""Synthetic workouts for previews and tests. Deterministic; no real person's route."""

import math
from datetime import UTC, datetime, timedelta

from fedisport.ingest.model import ParsedActivity, Sample


def sample_run(start: datetime | None = None, laps: float = 1.0) -> ParsedActivity:
    """A ~8.4 km rolling loop, one sample every 2 s."""
    start = start or datetime(2026, 11, 14, 9, 12, tzinfo=UTC)
    c_lat, c_lon = 59.9600, 10.7300
    samples: list[Sample] = []
    t = start
    theta = 0.0
    total = 2 * math.pi * laps
    while theta <= total:
        wobble = 1 + 0.18 * math.sin(3 * theta) + 0.07 * math.cos(7 * theta)
        lat = c_lat + 0.0105 * wobble * math.sin(theta)
        lon = c_lon + 0.0215 * wobble * math.cos(theta)
        ele = 205 + 28 * math.sin(theta * 2 + 0.6) + 9 * math.sin(theta * 5)
        climb = math.cos(theta * 2 + 0.6)  # >0 going uphill
        speed = 3.25 - 0.45 * climb  # m/s, slower uphill
        hr = round(148 + 12 * climb + 6 * (theta / total))
        samples.append(Sample(time=t, lat=lat, lon=lon, ele=ele, hr=hr, cadence=86))
        # advance ~2 s along the loop
        step_m = speed * 2
        radius_m = 0.0105 * 111_320 * wobble
        theta += step_m / radius_m * 0.75
        t += timedelta(seconds=2)
    return ParsedActivity(sport="run", samples=samples, source_format="synthetic",
                          name="Sunday loop")
