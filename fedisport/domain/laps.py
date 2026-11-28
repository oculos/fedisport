"""Device laps: what to store, whether they're worth showing, and when to call it intervals.

The rule is to guess nothing. Interval sessions vary too much (pyramids, fartlek, hill
reps, manual lap presses, laps with no tags at all) for speed heuristics to label them
reliably, and a wrong "intervals" label is worse than none. So:

- laps are shown as plain laps whenever the device recorded laps other than auto-laps;
- they get work/rest kinds, and the activity an "Intervals · 6 × 1 km" label, only when
  the file itself tags them (FIT `intensity`, written by structured workouts).

New sources of certainty (other brands' workout steps, a TCX exporter whose Intensity
can be trusted) are added one at a time, each with a real file as a test.
"""

from datetime import datetime

from fedisport.ingest.model import Lap

# FIT intensity values that only a structured workout writes. Garmin tags every lap of an
# ordinary run "active", so "active" alone says nothing.
WORKOUT_TAGS = {"rest", "warmup", "cooldown", "recovery"}
REST_TAGS = {"rest", "recovery"}

_KEYS = {  # storage key ← Lap attribute
    "elapsed": "elapsed_s",
    "timer": "timer_s",
    "m": "distance_m",
    "hr": "avg_hr",
    "max_hr": "max_hr",
    "cad": "cadence",
    "trigger": "trigger",
    "intensity": "intensity",
    "step": "step",
}


def to_rows(laps: list[Lap], start_time: datetime) -> list[dict]:
    """Compact JSON for `activities.laps`: offsets from the activity start, no Nones."""
    rows = []
    for lap in laps:
        row = {"at": round((lap.start - start_time).total_seconds(), 1)}
        for key, attr in _KEYS.items():
            v = getattr(lap, attr)
            if v is not None:
                row[key] = round(v, 1) if isinstance(v, float) else v
        rows.append(row)
    return rows


def duration_s(lap: dict) -> float | None:
    return lap.get("timer") or lap.get("elapsed")


def structured(laps: list[dict]) -> bool:
    """The file says which laps were work and which were rest."""
    return any(lap.get("intensity") in WORKOUT_TAGS for lap in laps)


def _same(values: list[float], rel: float = 0.015, abs_: float = 0.0) -> bool:
    if not values:
        return False
    lo, hi = min(values), max(values)
    return hi - lo <= max(abs_, rel * hi)


def auto_laps(laps: list[dict]) -> bool:
    """Every lap but the last is the same distance: the watch's auto-lap (every km, every
    mile, every 5 km on a ride). The km splits already say all of that."""
    body = laps[:-1]
    dists = [lap.get("m") or 0 for lap in body]
    if not body or min(dists) <= 0 or not _same(dists):
        return False
    return (laps[-1].get("m") or 0) <= max(dists) * 1.015


def worth_showing(laps: list[dict] | None) -> bool:
    if not laps or len(laps) < 2:
        return False
    return structured(laps) or not auto_laps(laps)


def _distance(m: float) -> str:
    if m < 1000:
        return f"{round(m)} m"
    km = m / 1000
    return f"{km:g} km" if abs(km - round(km, 1)) < 0.005 else f"{km:.2f} km"


def _clock(s: float) -> str:
    s = round(s)
    m, s = divmod(s, 60)
    return f"{m}:{s:02d}"


def is_work(lap: dict, stepped: bool) -> bool:
    """A lap of a rep. In a file with workout step indexes, an "active" lap without one
    was recorded after the workout ended (the run home), so it isn't a rep."""
    if lap.get("intensity") not in ("active", "interval"):
        return False
    return lap.get("step") is not None or not stepped


def has_steps(laps: list[dict]) -> bool:
    return any(lap.get("step") is not None for lap in laps)


def reps(laps: list[dict]) -> list[list[dict]]:
    """The work reps. One rep can span several laps: an auto-lap inside a rep, then the
    lap press that ended the step. With step indexes, consecutive work laps of the same
    step are one rep; without them, each work lap is its own."""
    stepped, out, prev = has_steps(laps), [], None
    for lap in laps:
        if not is_work(lap, stepped):
            prev = None
            continue
        if stepped and prev is not None and lap.get("step") == prev:
            out[-1].append(lap)
        else:
            out.append([lap])
        prev = lap.get("step")
    return out


def interval_label(laps: list[dict] | None) -> str | None:
    """'Intervals · 6 × 1 km', '… · 8 × 1:00', or '… · 5 reps' when the reps differ
    (a pyramid) or ended on a lap press. Only for files that tag both work and rest."""
    if not laps or not structured(laps):
        return None
    work = reps(laps)
    if len(work) < 2 or not any(lap.get("intensity") in REST_TAGS for lap in laps):
        return None
    n = len(work)
    ended = {rep[-1].get("trigger") for rep in work}  # what ended each rep: the target
    if ended == {"distance"}:
        dists = [sum(lap.get("m") or 0 for lap in rep) for rep in work]
        if min(dists) > 0 and _same(dists, rel=0.01):
            mean = sum(dists) / n
            step = 100 if mean >= 1000 else 10  # the target, not what GPS measured
            return f"Intervals · {n} × {_distance(round(mean / step) * step)}"
    if ended == {"time"}:
        times = [sum(duration_s(lap) or 0 for lap in rep) for rep in work]
        if min(times) > 0 and _same(times, rel=0, abs_=1.5):
            return f"Intervals · {n} × {_clock(sum(times) / n)}"
    return f"Intervals · {n} reps"
