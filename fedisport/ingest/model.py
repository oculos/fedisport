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
    temp: float | None = None  # °C, as the device measured it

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
class Lap:
    """A lap as the device recorded it (FIT lap message, TCX Lap)."""

    start: datetime  # timezone-aware, UTC
    elapsed_s: float | None = None
    timer_s: float | None = None
    distance_m: float | None = None
    avg_hr: int | None = None
    max_hr: int | None = None
    cadence: int | None = None
    trigger: str | None = None  # manual | distance | time | position_* | session_end ...
    # FIT only, and only trusted as written: active | rest | warmup | cooldown | recovery ...
    intensity: str | None = None
    step: int | None = None  # FIT wkt_step_index: which workout step this lap ran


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
    laps: list[Lap] = field(default_factory=list)
    # the device that recorded it, e.g. "Garmin Edge 1040" (FIT only): shown with the
    # temperature, so people can judge it themselves (a watch reads the wrist)
    recorded_by: str | None = None


class ParseError(ValueError):
    """The file is not a workout we can read. Message is safe to show to the user."""
