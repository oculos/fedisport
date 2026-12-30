"""The sports registry: one entry per sport decides how it is shown, entered and equipped.

Adding a sport = adding an entry here (and to models.SPORTS for the DB check).
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Sport:
    key: str
    label: str  # "Run"
    noun: str  # "run", for "Morning run"
    rate: str | None  # "pace_km" | "pace_100m" | "speed" | None (no distance)
    distance: str  # "required" | "optional" | "none"
    extra_fields: tuple[str, ...] = ()  # manual-entry extras beyond the common ones
    gear_types: tuple[str, ...] = field(default=())


SPORTS: dict[str, Sport] = {
    s.key: s
    for s in (
        Sport("run", "Run", "run", "pace_km", "required", ("elevation", "avg_hr"), ("shoes",)),
        Sport(
            "ride",
            "Ride",
            "ride",
            "speed",
            "required",
            ("elevation", "avg_hr", "avg_power"),
            ("bike", "shoes"),
        ),
        Sport("swim", "Swim", "swim", "pace_100m", "required", ("pool_length", "avg_hr"), ()),
        Sport("walk", "Walk", "walk", "pace_km", "required", ("elevation", "avg_hr"), ("shoes",)),
        Sport("hike", "Hike", "hike", "pace_km", "required", ("elevation", "avg_hr"), ("shoes",)),
        Sport(
            "ski",
            "Cross-country ski",
            "cross-country ski",
            "speed",
            "required",
            ("elevation", "avg_hr"),
            ("skis",),
        ),
        # resort skiing, snowboarding and touring: days of runs (domain/runs.py)
        Sport(
            "alpine_ski",
            "Alpine ski",
            "alpine ski",
            "speed",
            "required",
            ("elevation", "avg_hr"),
            ("skis",),
        ),
        Sport("strength", "Strength", "strength session", None, "none", ("avg_hr",), ()),
        Sport("yoga", "Yoga", "yoga", None, "none", (), ()),
        Sport("other", "Workout", "workout", "speed", "optional", ("avg_hr",), ()),
    )
}

GEAR_TYPES = {
    "shoes": "Shoes",
    "bike": "Bike",
    "skis": "Skis",
    "other": "Other",
}

POOL_LENGTHS = (25, 50)  # metres; 0 = open water


def get(key: str) -> Sport:
    return SPORTS.get(key, SPORTS["other"])


def label(key: str) -> str:
    return get(key).label


def gear_applies(sport: str, gear_type: str) -> bool:
    """'other' gear can go on anything; typed gear only where it makes sense."""
    return gear_type == "other" or gear_type in get(sport).gear_types
