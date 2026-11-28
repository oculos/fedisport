"""Derived numbers, kept apart from the raw data so they can be added and recomputed
without touching ingest.

An *analyzer* is a small, versioned, pure function of one activity (its sport and stored
streams) that returns metric rows. Results live in `activity_metrics`; `activity_analysis`
records which version ran on which activity. Bumping an analyzer's VERSION makes the
background job (jobs.analyze_job) recompute it over the whole history.

Rules: analyzers read only the owner's own data; results inherit the activity's
visibility (queries go through the same condition as the feed); health-derived results
are owner-only; nothing derived is federated unless explicitly designed to be.
"""

from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Metric:
    key: str  # e.g. "best_5000"
    value: float  # e.g. seconds
    detail: dict = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Analyzer:
    name: str
    version: int
    run: Callable[[str, dict], list[Metric]]  # (sport, streams) -> metrics


def registry() -> list[Analyzer]:
    from fedisport.domain.analysis import best_efforts

    return [best_efforts.ANALYZER]
