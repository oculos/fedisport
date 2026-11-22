"""Turn samples into the numbers people actually look at."""

import math
from dataclasses import dataclass, field
from statistics import mean

from .model import DeviceTotals, Sample

EARTH_RADIUS_M = 6_371_008.8
MOVING_SPEED_MS = 0.5  # below this we count you as stopped
MAX_GAP_S = 30  # a longer gap between samples is a pause, not movement
ELEVATION_HYSTERESIS_M = 2.0  # ignore barometer/GPS noise smaller than this


def haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(a))


def cumulative_distance(samples: list[Sample], use_device: bool = True) -> list[float]:
    """Metres from the start at each sample. Trusts the device's odometer when it recorded one."""
    if use_device and samples and all(s.distance is not None for s in samples):
        return [float(s.distance) for s in samples]  # type: ignore[arg-type]
    out = [0.0]
    last = samples[0] if samples else None
    for s in samples[1:]:
        d = 0.0
        if s.has_position and last is not None and last.has_position:
            d = haversine(last.lat, last.lon, s.lat, s.lon)  # type: ignore[arg-type]
        if s.has_position:
            last = s
        out.append(out[-1] + d)
    return out


def elevation_gain(samples: list[Sample]) -> tuple[float, float]:
    """(gain, loss) in metres, with hysteresis so noise doesn't add up to fake climbing."""
    eles = [s.ele for s in samples if s.ele is not None]
    if len(eles) < 2:
        return 0.0, 0.0
    gain = loss = 0.0
    anchor = eles[0]
    for e in eles[1:]:
        if e - anchor >= ELEVATION_HYSTERESIS_M:
            gain += e - anchor
            anchor = e
        elif anchor - e >= ELEVATION_HYSTERESIS_M:
            loss += anchor - e
            anchor = e
    return gain, loss


@dataclass
class Split:
    index: int  # 1-based km
    distance_m: float
    elapsed_s: float


@dataclass
class Summary:
    start_time: object
    elapsed_s: float
    moving_s: float
    distance_m: float
    elevation_gain_m: float
    elevation_loss_m: float
    avg_hr: float | None
    max_hr: int | None
    avg_power: float | None
    splits: list[Split] = field(default_factory=list)
    timer_s: float | None = None  # the watch's timer (excludes manual/auto pauses), when known
    source: str = "computed"  # "device" when the watch's own totals were used

    @property
    def pace_s_per_km(self) -> float | None:
        return self.moving_s / (self.distance_m / 1000) if self.distance_m > 0 else None

    @property
    def speed_kmh(self) -> float | None:
        return self.distance_m / self.moving_s * 3.6 if self.moving_s > 0 else None


def summarize(
    samples: list[Sample], split_m: float = 1000.0, device: DeviceTotals | None = None
) -> Summary:
    """Recompute everything from samples; then let the watch's own totals win where present."""
    s = _summarize_samples(samples, split_m)
    if device is None:
        return s
    if device.distance_m:
        s.distance_m = device.distance_m
    if device.ascent_m is not None:
        s.elevation_gain_m = device.ascent_m
    if device.descent_m is not None:
        s.elevation_loss_m = device.descent_m
    if device.timer_s:
        s.timer_s = device.timer_s
        s.moving_s = min(s.moving_s, device.timer_s)  # never "moving" while the timer was paused
    s.source = "device"
    return s


def _summarize_samples(samples: list[Sample], split_m: float) -> Summary:
    dist = cumulative_distance(samples)
    moving = 0.0
    splits: list[Split] = []
    next_split = split_m
    split_start_t = 0.0
    t0 = samples[0].time
    for i in range(1, len(samples)):
        dt = (samples[i].time - samples[i - 1].time).total_seconds()
        dd = dist[i] - dist[i - 1]
        if 0 < dt <= MAX_GAP_S and dd / dt >= MOVING_SPEED_MS:
            moving += dt
        # interpolate the exact moment each split boundary was crossed
        while dd > 0 and dist[i] >= next_split:
            frac = (next_split - dist[i - 1]) / dd
            t_cross = (samples[i - 1].time - t0).total_seconds() + frac * dt
            splits.append(Split(len(splits) + 1, split_m, t_cross - split_start_t))
            split_start_t = t_cross
            next_split += split_m
    total_elapsed = (samples[-1].time - t0).total_seconds()
    rest = dist[-1] - (next_split - split_m)
    if rest > split_m * 0.05:
        splits.append(Split(len(splits) + 1, rest, total_elapsed - split_start_t))

    hrs = [s.hr for s in samples if s.hr]
    pw = [s.power for s in samples if s.power is not None]
    gain, loss = elevation_gain(samples)
    return Summary(
        start_time=t0,
        elapsed_s=total_elapsed,
        moving_s=moving,
        distance_m=dist[-1],
        elevation_gain_m=gain,
        elevation_loss_m=loss,
        avg_hr=round(mean(hrs), 1) if hrs else None,
        max_hr=max(hrs) if hrs else None,
        avg_power=round(mean(pw), 1) if pw else None,
        splits=splits,
    )


def downsample(samples: list[Sample], step_m: float = 10.0) -> list[Sample]:
    """Keep roughly one sample per `step_m` of travel (always the first and last)."""
    if len(samples) < 3:
        return list(samples)
    dist = cumulative_distance(samples)
    out = [samples[0]]
    last = 0.0
    for s, d in zip(samples[1:-1], dist[1:-1], strict=True):
        if d - last >= step_m:
            out.append(s)
            last = d
    out.append(samples[-1])
    return out
