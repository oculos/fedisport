"""Format-neutral representation of a recorded workout."""

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(slots=True)
class Sample:
    time: datetime  # timezone-aware, UTC
    lat: float | None = None
    lon: float | None = None
    ele: float | None = None  # metres
    hr: int | None = None  # bpm
    cadence: int | None = None
    power: int | None = None  # watts
    distance: float | None = None  # cumulative metres, when the device recorded it

    @property
    def has_position(self) -> bool:
        return self.lat is not None and self.lon is not None


@dataclass(slots=True)
class ParsedActivity:
    sport: str  # normalized: run, ride, swim, walk, hike, ski, other
    samples: list[Sample] = field(default_factory=list)
    source_format: str = ""  # fit | gpx | tcx
    name: str | None = None


class ParseError(ValueError):
    """The file is not a workout we can read. Message is safe to show to the user."""
