"""Run analyzers over activities that lack their current version (new uploads, history
after a version bump)."""

from sqlalchemy import and_, delete, exists, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.db.models import Activity, ActivityAnalysis, ActivityMetric
from fedisport.domain.analysis import Analyzer, registry


def _pending(analyzer: Analyzer):
    done = exists().where(
        and_(
            ActivityAnalysis.activity_id == Activity.id,
            ActivityAnalysis.analyzer == analyzer.name,
            ActivityAnalysis.version == analyzer.version,
        )
    )
    # file-backed only: manual entries have no streams and never count for records
    return and_(Activity.source == "file", ~done)


async def analyze_pending(db: AsyncSession, batch: int = 200) -> int:
    """One batch per analyzer; returns how many activities were (re)analyzed (0: done).
    Pure Python over ~10 m streams: milliseconds per activity, so no CPU pool needed."""
    total = 0
    for analyzer in registry():
        rows = (
            await db.scalars(
                select(Activity)
                .where(_pending(analyzer))
                .order_by(Activity.start_time.desc())
                .limit(batch)
                .with_for_update(skip_locked=True)
            )
        ).all()
        for a in rows:
            await analyze(db, a, analyzer)
        total += len(rows)
    return total


async def analyze(db: AsyncSession, a: Activity, analyzer: Analyzer) -> None:
    metrics = [] if a.indoor else analyzer.run(a.sport, a.streams or {})
    await db.execute(
        delete(ActivityMetric).where(
            ActivityMetric.activity_id == a.id, ActivityMetric.analyzer == analyzer.name
        )
    )
    db.add_all(
        ActivityMetric(
            activity_id=a.id, analyzer=analyzer.name, key=m.key, value=m.value, detail=m.detail
        )
        for m in metrics
    )
    stmt = insert(ActivityAnalysis).values(
        activity_id=a.id, analyzer=analyzer.name, version=analyzer.version
    )
    await db.execute(
        stmt.on_conflict_do_update(
            index_elements=["activity_id", "analyzer"],
            set_={"version": analyzer.version, "computed_at": stmt.excluded.computed_at},
        )
    )


async def invalidate(db: AsyncSession, activity_id: int) -> None:
    """The activity's data changed (reprocessed): recompute everything for it."""
    await db.execute(delete(ActivityAnalysis).where(ActivityAnalysis.activity_id == activity_id))
