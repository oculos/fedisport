"""Readers for .fit, .gpx and .tcx. Every input is untrusted.

The worker calls these with a time and memory limit; here we additionally cap
the number of samples so a hostile file can't make us allocate without bound.
"""

import io
from datetime import UTC, datetime

import defusedxml.ElementTree as SafeET
import fitdecode
import gpxpy
import gpxpy.gpx

from .model import DeviceTotals, Lap, ParsedActivity, ParseError, Sample

MAX_SAMPLES = 200_000  # ~55 h at 1 Hz
MAX_LAPS = 1_000
SEMICIRCLE = 180.0 / 2**31

_SPORTS = {
    "running": "run",
    "run": "run",
    "trail_running": "run",
    "treadmill": "run",
    "treadmill_running": "run",
    "indoor_running": "run",
    "street_running": "run",
    "track_running": "run",
    "virtual_run": "run",
    "cycling": "ride",
    "biking": "ride",
    "ride": "ride",
    "mountain": "ride",
    "road": "ride",
    "road_biking": "ride",
    "mountain_biking": "ride",
    "gravel_cycling": "ride",
    "indoor_cycling": "ride",
    "virtual_ride": "ride",
    "swimming": "swim",
    "lap_swimming": "swim",
    "open_water": "swim",
    "walking": "walk",
    "walk": "walk",
    "hiking": "hike",
    "hike": "hike",
    "cross_country_skiing": "ski",
    "cross_country_skiing_ws": "ski",
    "skate_skiing": "ski",
    "skate_skiing_ws": "ski",
    "nordic_ski": "ski",
    "nordicski": "ski",
    "alpine_skiing": "alpine_ski",
    "snowboarding": "alpine_ski",
    "resort_skiing": "alpine_ski",
    "resort_snowboarding": "alpine_ski",
    "resort_skiing_snowboarding": "alpine_ski",
    "resort_skiing_snowboarding_ws": "alpine_ski",
    "backcountry": "alpine_ski",
    "backcountry_skiing": "alpine_ski",
    "backcountry_snowboarding": "alpine_ski",
    "backcountry_skiing_snowboarding_ws": "alpine_ski",
    "alpine_ski": "alpine_ski",
    "alpineski": "alpine_ski",
    "backcountryski": "alpine_ski",
    "snowboard": "alpine_ski",
}


def normalize_sport(raw: str | None) -> str:
    if not raw:
        return "other"
    return _SPORTS.get(str(raw).strip().lower().replace(" ", "_"), "other")


def detect_format(filename: str, head: bytes) -> str:
    if len(head) >= 12 and head[8:12] == b".FIT":
        return "fit"
    text = head[:2048].lower()
    if b"<gpx" in text:
        return "gpx"
    if b"<trainingcenterdatabase" in text:
        return "tcx"
    ext = filename.rsplit(".", 1)[-1].lower()
    if ext in {"fit", "gpx", "tcx"}:
        return ext
    raise ParseError("Unsupported file type: upload a .fit, .gpx or .tcx file")


def parse(filename: str, data: bytes) -> ParsedActivity:
    fmt = detect_format(filename, data[:4096])
    if fmt in ("gpx", "tcx"):
        # some exporters (Strava's TCX, for one) put whitespace or a BOM before the
        # XML declaration, which strict parsers reject
        data = data.lstrip(b"\xef\xbb\xbf \t\r\n")
    parser = {"fit": parse_fit, "gpx": parse_gpx, "tcx": parse_tcx}[fmt]
    try:
        activity = parser(data)
    except ParseError:
        raise
    except Exception as exc:  # parsers raise many things on malformed input
        raise ParseError(f"Could not read this {fmt.upper()} file") from exc
    activity.samples.sort(key=lambda s: s.time)
    if fmt == "gpx" and not activity.samples:
        # GPX can only carry samples as GPS points. Garmin Connect still exports a GPX for
        # treadmill and other indoor activities, with the name and start time but an empty track.
        raise ParseError(
            "This GPX file has no track points. Indoor activities (treadmill, trainer, pool) "
            "have no GPS, so their GPX export is empty: upload the .fit or .tcx file instead"
        )
    if len(activity.samples) < 2:
        raise ParseError("The file contains no recorded track")
    return activity


def _utc(t: datetime) -> datetime:
    return t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC)


def _append(samples: list[Sample], s: Sample) -> None:
    if len(samples) >= MAX_SAMPLES:
        raise ParseError("The file has too many samples")
    samples.append(s)


# --- FIT -------------------------------------------------------------------

INDOOR_SUB_SPORTS = {
    "treadmill",
    "indoor_cycling",
    "indoor_running",
    "lap_swimming",
    "virtual_activity",
    "indoor_rowing",
    "spin",
    "indoor_walking",
}


def _num(v) -> float | None:
    return float(v) if isinstance(v, int | float) else None


def _whole(v) -> int | None:
    return int(v) if isinstance(v, int | float) else None


def _enum(v) -> str | None:
    """fitdecode gives enum names as str, and unknown values as int: keep only names."""
    return v.strip().lower()[:32] if isinstance(v, str) and v.strip() else None


def _add_lap(laps: list[Lap], lap: Lap) -> None:
    if len(laps) < MAX_LAPS:  # past that, the laps are noise: keep the activity anyway
        laps.append(lap)


def _fit_lap(frame) -> Lap | None:
    start = frame.get_value("start_time", fallback=None)
    if not isinstance(start, datetime):
        return None
    cad = frame.get_value("avg_running_cadence", fallback=None)
    if cad is None:
        cad = frame.get_value("avg_cadence", fallback=None)
    return Lap(
        start=_utc(start),
        elapsed_s=_num(frame.get_value("total_elapsed_time", fallback=None)),
        timer_s=_num(frame.get_value("total_timer_time", fallback=None)),
        distance_m=_num(frame.get_value("total_distance", fallback=None)),
        avg_hr=_whole(frame.get_value("avg_heart_rate", fallback=None)),
        max_hr=_whole(frame.get_value("max_heart_rate", fallback=None)),
        cadence=_whole(cad),
        trigger=_enum(frame.get_value("lap_trigger", fallback=None)),
        intensity=_enum(frame.get_value("intensity", fallback=None)),
        step=_whole(frame.get_value("wkt_step_index", fallback=None)),
    )


def _device_label(manufacturer, product) -> str | None:
    """A readable name from the FIT file's creator: garmin/edge_1040 → "Garmin Edge 1040".
    Only a label: nothing is decided from it."""
    if not isinstance(manufacturer, str) or not manufacturer:
        return None
    maker = manufacturer.replace("_fitness", "").replace("_", " ").title()
    if not isinstance(product, str) or not product:
        return maker
    words = [w.upper() if any(c.isdigit() for c in w) or len(w) <= 3 else w.capitalize()
             for w in product.replace("_", " ").split()]  # fmt: skip
    return f"{maker} {' '.join(words)}"[:60]


def parse_fit(data: bytes) -> ParsedActivity:
    samples: list[Sample] = []
    sport = sub_sport = None
    device: DeviceTotals | None = None
    utc_offset_min: int | None = None
    laps: list[Lap] = []
    recorded_by = None
    with fitdecode.FitReader(io.BytesIO(data), check_crc=fitdecode.CrcCheck.WARN) as fit:
        for frame in fit:
            if frame.frame_type != fitdecode.FIT_FRAME_DATA:
                continue
            if frame.name == "file_id" and recorded_by is None:
                recorded_by = _device_label(
                    frame.get_value("manufacturer", fallback=None),
                    frame.get_value("garmin_product", fallback=None)
                    or frame.get_value("product", fallback=None),
                )
            if frame.name in ("session", "sport"):
                sport = sport or frame.get_value("sport", fallback=None)
                sub_sport = sub_sport or frame.get_value("sub_sport", fallback=None)
            if frame.name == "session" and device is None:  # multisport: first session wins
                device = DeviceTotals(
                    distance_m=_num(frame.get_value("total_distance", fallback=None)),
                    timer_s=_num(frame.get_value("total_timer_time", fallback=None)),
                    elapsed_s=_num(frame.get_value("total_elapsed_time", fallback=None)),
                    ascent_m=_num(frame.get_value("total_ascent", fallback=None)),
                    descent_m=_num(frame.get_value("total_descent", fallback=None)),
                )
            elif frame.name == "lap":
                if (lap := _fit_lap(frame)) is not None:
                    _add_lap(laps, lap)
            elif frame.name == "activity":
                # local_timestamp is wall-clock time (fitdecode labels it UTC); the
                # difference to timestamp is the watch's timezone offset at the time
                ts = frame.get_value("timestamp", fallback=None)
                local = frame.get_value("local_timestamp", fallback=None)
                if isinstance(ts, datetime) and isinstance(local, datetime):
                    delta = (local.replace(tzinfo=None) - ts.replace(tzinfo=None)).total_seconds()
                    if abs(delta) <= 14 * 3600:
                        utc_offset_min = round(delta / 900) * 15  # zones are 15-min multiples
            elif frame.name == "record":
                ts = frame.get_value("timestamp", fallback=None)
                if not isinstance(ts, datetime):
                    continue
                lat = frame.get_value("position_lat", fallback=None)
                lon = frame.get_value("position_long", fallback=None)
                ele = frame.get_value("enhanced_altitude", fallback=None)
                if ele is None:
                    ele = frame.get_value("altitude", fallback=None)
                _append(
                    samples,
                    Sample(
                        time=_utc(ts),
                        lat=lat * SEMICIRCLE if lat is not None else None,
                        lon=lon * SEMICIRCLE if lon is not None else None,
                        ele=float(ele) if ele is not None else None,
                        hr=frame.get_value("heart_rate", fallback=None),
                        cadence=frame.get_value("cadence", fallback=None),
                        power=frame.get_value("power", fallback=None),
                        distance=frame.get_value("distance", fallback=None),
                        temp=_num(frame.get_value("temperature", fallback=None)),
                    ),
                )
    return ParsedActivity(
        sport=normalize_sport(sport),
        samples=samples,
        source_format="fit",
        indoor=str(sub_sport) in INDOOR_SUB_SPORTS or not any(s.has_position for s in samples),
        device=device,
        sub_sport=str(sub_sport) if sub_sport else None,
        utc_offset_min=utc_offset_min,
        laps=sorted(laps, key=lambda lap: lap.start),
        recorded_by=recorded_by,
    )


# --- GPX -------------------------------------------------------------------


def _ext_values(extensions) -> dict[str, str]:
    """Flatten Garmin TrackPointExtension (gpxtpx:hr, gpxtpx:cad, ...) into {tag: text}."""
    out: dict[str, str] = {}
    for ext in extensions or []:
        for el in ext.iter():
            tag = el.tag.rsplit("}", 1)[-1].lower()
            if el.text and el.text.strip():
                out[tag] = el.text.strip()
    return out


def _float(v: str | None) -> float | None:
    try:
        return float(v) if v is not None else None
    except ValueError:
        return None


def _int(v: str | None) -> int | None:
    try:
        return int(float(v)) if v is not None else None
    except ValueError:
        return None


def parse_gpx(data: bytes) -> ParsedActivity:
    # Validate with defusedxml first (entity expansion, external entities), then let gpxpy parse.
    SafeET.fromstring(data)
    gpx = gpxpy.parse(data.decode("utf-8", errors="replace"))
    samples: list[Sample] = []
    sport_raw = None
    name = None
    for track in gpx.tracks:
        sport_raw = sport_raw or track.type
        name = name or track.name
        for seg in track.segments:
            for p in seg.points:
                if p.time is None:
                    continue
                ext = _ext_values(p.extensions)
                _append(
                    samples,
                    Sample(
                        time=_utc(p.time),
                        lat=p.latitude,
                        lon=p.longitude,
                        ele=p.elevation,
                        hr=_int(ext.get("hr")),
                        cadence=_int(ext.get("cad")),
                        power=_int(ext.get("power")),
                        temp=_float(ext.get("atemp")),
                    ),
                )
    return ParsedActivity(
        sport=normalize_sport(sport_raw), samples=samples, source_format="gpx", name=name
    )


# --- TCX -------------------------------------------------------------------


def _local(el) -> str:
    return el.tag.rsplit("}", 1)[-1]


def _child(el, name):
    for c in el:
        if _local(c) == name:
            return c
    return None


def _text(el, *path) -> str | None:
    for name in path:
        if el is None:
            return None
        el = _child(el, name)
    return el.text.strip() if el is not None and el.text else None


def _float(v: str | None) -> float | None:
    try:
        return float(v) if v is not None else None
    except ValueError:
        return None


def parse_tcx(data: bytes) -> ParsedActivity:
    root = SafeET.fromstring(data)
    samples: list[Sample] = []
    laps: list[Lap] = []
    sport_raw = None
    for activity in root.iter():
        if _local(activity) != "Activity":
            continue
        sport_raw = sport_raw or activity.get("Sport")
        for el in activity:
            if _local(el) != "Lap" or not el.get("StartTime"):
                continue
            try:
                start = _utc(datetime.fromisoformat(el.get("StartTime").replace("Z", "+00:00")))
            except ValueError:
                continue
            timer = _float(_text(el, "TotalTimeSeconds"))
            trigger = _text(el, "TriggerMethod")
            _add_lap(
                laps,
                Lap(
                    start=start,
                    timer_s=timer,
                    elapsed_s=timer,  # TCX has only the one duration
                    distance_m=_float(_text(el, "DistanceMeters")),
                    avg_hr=_int(_text(el, "AverageHeartRateBpm", "Value")),
                    max_hr=_int(_text(el, "MaximumHeartRateBpm", "Value")),
                    cadence=_int(_text(el, "Cadence")),
                    trigger=trigger.lower()[:32] if trigger else None,
                    # TCX <Intensity> (Active/Resting) isn't trusted yet: exporters write
                    # "Active" on everything. Add it when a real file shows it's reliable.
                ),
            )
        for tp in activity.iter():
            if _local(tp) != "Trackpoint":
                continue
            t = _text(tp, "Time")
            if not t:
                continue
            _append(
                samples,
                Sample(
                    time=_utc(datetime.fromisoformat(t.replace("Z", "+00:00"))),
                    lat=_float(_text(tp, "Position", "LatitudeDegrees")),
                    lon=_float(_text(tp, "Position", "LongitudeDegrees")),
                    ele=_float(_text(tp, "AltitudeMeters")),
                    distance=_float(_text(tp, "DistanceMeters")),
                    hr=_int(_text(tp, "HeartRateBpm", "Value")),
                    cadence=_int(_text(tp, "Cadence")),
                ),
            )
    return ParsedActivity(
        sport=normalize_sport(sport_raw),
        samples=samples,
        source_format="tcx",
        indoor=not any(s.has_position for s in samples),
        laps=sorted(laps, key=lambda lap: lap.start),
    )
