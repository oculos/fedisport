"""Privacy zones: hide where an activity starts and ends (usually home or work).

Trimming happens before *any* rendering, including the owner's own public page,
so the public route never contains points inside a zone at the ends.

A zone's radius alone would leak its centre (the trim always stops on the circle),
so we also trim an extra per-zone offset, derived from a secret, past the circle.
"""

from dataclasses import dataclass

from .metrics import cumulative_distance, haversine
from .model import Sample


@dataclass(frozen=True)
class PrivacyZone:
    lat: float
    lon: float
    radius_m: float
    extra_trim_m: float = 0.0  # chosen once per zone, e.g. random 50–250 m, then stored

    def contains(self, s: Sample) -> bool:
        return s.has_position and haversine(self.lat, self.lon, s.lat, s.lon) <= self.radius_m  # type: ignore[arg-type]


def _trim_index(samples: list[Sample], zones: list[PrivacyZone], min_trim_m: float) -> int:
    """Index of the first sample that is outside every zone, plus the extra offset."""
    # geometric distance: the list may be reversed, so the device odometer would run backwards
    dist = cumulative_distance(samples, use_device=False)
    i = 0
    hit: PrivacyZone | None = None
    while i < len(samples):
        z = next((z for z in zones if z.contains(samples[i])), None)
        if z is None:
            break
        hit = z
        i += 1
    extra = max(min_trim_m, hit.extra_trim_m if hit else 0.0)
    if i < len(samples) and extra > 0:
        target = dist[i] + extra if hit else extra
        while i < len(samples) and dist[i] < target:
            i += 1
    return i


def trim(samples: list[Sample], zones: list[PrivacyZone], min_trim_m: float = 0.0) -> list[Sample]:
    """Return the publicly showable part of the track (may be empty: then show no map)."""
    positioned = [s for s in samples if s.has_position]
    if not positioned:
        return []
    start = _trim_index(positioned, zones, min_trim_m)
    end = len(positioned) - _trim_index(positioned[::-1], zones, min_trim_m)
    return positioned[start:end] if start < end else []
