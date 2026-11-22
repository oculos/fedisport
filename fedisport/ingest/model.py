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
class DeviceTotals:
    """What the watch itself computed (FIT session message). Preferred when present:
    barometric ascent and the watch's timer are better than anything we can recompute."""

    distance_m: float | None = None
    timer_s: float | None = None  # time the timer was running (excludes pauses)
    elapsed_s: float | None = None
    ascent_m: float | None = None
    descent_m: float | None = None


@dataclass(slots=True)
class ParsedActivity:
    sport: str  # normalized: run, ride, swim, walk, hike, ski, other
    samples: list[Sample] = field(default_factory=list)
    source_format: str = ""  # fit | gpx | tcx
    name: str | None = None
    indoor: bool = False  # treadmill, trainer, pool: no route to show
    device: DeviceTotals | None = None
    sub_sport: str | None = None  # device's own label, e.g. "treadmill"
    utc_offset_min: int | None = None  # local time offset the watch recorded (FIT only)


class ParseError(ValueError):
    """The file is not a workout we can read. Message is safe to show to the user."""
