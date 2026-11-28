"""Best efforts: the fastest stretch of a standard distance inside any activity, not only
whole activities of that length (your best 5 km may be the middle of a 12 km run).

Read from the stored chart streams (one point per ~10 m), interpolated at the window
start, so a result is within a second or two of what the full-rate file would give.
Time is elapsed time, pauses included, as on a race clock.
"""

from fedisport.domain.analysis import Analyzer, Metric

VERSION = 2  # 2: windows containing a GPS jump are skipped

# (metres, label) per sport
DISTANCES: dict[str, list[tuple[float, str]]] = {
    "run": [
        (1000, "1 km"),
        (5000, "5 km"),
        (10000, "10 km"),
        (21097.5, "Half marathon"),
        (42195, "Marathon"),
    ],
    "ride": [(20000, "20 km"), (40000, "40 km"), (100000, "100 km")],
    "swim": [(400, "400 m"), (1500, "1500 m")],
}

# Faster than this over a whole window is a GPS glitch, not a performance: the window is
# skipped. Deliberately generous (run: 2:23/km), so no real effort is ever dropped.
MAX_SPEED = {"run": 7.0, "ride": 20.0, "swim": 2.5}

# Faster than this over any 100 m is a jump in the track (typically the GPS catching up
# after a pause: 845 m in 3 s in one real file), and no effort may contain one.
# Beyond anyone's sprint, so real running never trips it.
JUMP_SPEED = {"run": 10.5, "ride": 28.0, "swim": 3.0}
JUMP_SPAN_M = 100.0  # long enough that whole-second times in the streams don't matter


def jumps(d: list[float], t: list[float], speed: float) -> list[int]:
    """Prefix counts of jump segments: segment k (d[k]→d[k+1]) is bad when some ≥100 m
    span over it is covered faster than `speed`. bad(i..j) = out[j] - out[i] > 0."""
    n = len(d)
    bad = [False] * n
    j = 0
    for k in range(n - 1):
        j = max(j, k + 1)
        while j < n - 1 and d[j] - d[k] < JUMP_SPAN_M:
            j += 1
        dt = t[j] - t[k]
        if d[j] - d[k] >= JUMP_SPAN_M and (dt <= 0 or (d[j] - d[k]) / dt > speed):
            for m in range(k, j):
                bad[m] = True
    out = [0]
    for k in range(n - 1):
        out.append(out[-1] + bad[k])
    return out


def key(metres: float) -> str:
    return f"best_{int(metres)}"


def best_window(
    d: list[float],
    t: list[float],
    target: float,
    max_speed: float,
    jump_prefix: list[int] | None = None,
) -> dict | None:
    """Shortest time to cover `target` metres: {"s", "d0", "t0"} (seconds, start metre,
    start second), or None if the activity is shorter or every window is implausible."""
    n = len(d)
    if n < 2 or d[-1] - d[0] < target:
        return None
    best, i = None, 0
    for j in range(1, n):
        if d[j] - d[0] < target:
            continue
        while i + 1 < j and d[j] - d[i + 1] >= target:
            i += 1
        start = d[j] - target  # lies in [d[i], d[i+1]]
        span = d[i + 1] - d[i]
        t0 = t[i] + (t[i + 1] - t[i]) * ((start - d[i]) / span if span > 0 else 0.0)
        secs = t[j] - t0
        if secs <= 0 or target / secs > max_speed:
            continue
        if jump_prefix and jump_prefix[j] - jump_prefix[i] > 0:
            continue  # the window contains a jump in the track
        if best is None or secs < best["s"]:
            best = {"s": round(secs, 1), "d0": round(start, 1), "t0": round(t0, 1)}
    return best


def run(sport: str, streams: dict) -> list[Metric]:
    targets = DISTANCES.get(sport)
    d, t = streams.get("d") or [], streams.get("t") or []
    if not targets or len(d) != len(t) or len(d) < 2:
        return []
    out = []
    prefix = jumps(d, t, JUMP_SPEED[sport])
    for metres, _ in targets:
        w = best_window(d, t, metres, MAX_SPEED[sport], prefix)
        if w:
            out.append(Metric(key(metres), w["s"], {"d0": w["d0"], "t0": w["t0"]}))
    return out


ANALYZER = Analyzer("best_efforts", VERSION, run)
