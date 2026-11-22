"""Background jobs (Procrastinate, on Postgres).

Queues: `ingest` (CPU: parsing, map rendering), `maintenance` (sweeps);
`federation_in` / `federation_out` arrive with M3.
"""

import contextlib
import logging
from datetime import UTC, datetime, timedelta

import procrastinate
from sqlalchemy import select

from fedisport.config import get_settings
from fedisport.db import get_sessionmaker, libpq_url
from fedisport.db.models import SourceFile
from fedisport.domain.ingest import process_source_file
from fedisport.domain.privacy import recompute_public_routes

log = logging.getLogger(__name__)

app = procrastinate.App(
    connector=procrastinate.PsycopgConnector(conninfo=libpq_url(get_settings().database_url)),
)


@app.task(
    name="ingest.process_upload",
    queue="ingest",
    retry=procrastinate.RetryStrategy(max_attempts=3, exponential_wait=10),
)
async def process_upload(source_file_id: int) -> None:
    async with get_sessionmaker()() as db, db.begin():
        activity = await process_source_file(db, source_file_id)
    log.info("source_file %s -> activity %s", source_file_id, activity.id if activity else None)


async def enqueue_upload(source_file_id: int) -> None:
    """Call after the SourceFile row is committed. The lock makes repeats harmless."""
    with contextlib.suppress(procrastinate.exceptions.AlreadyEnqueued):
        await process_upload.configure(queueing_lock=f"upload-{source_file_id}").defer_async(
            source_file_id=source_file_id
        )


@app.periodic(cron="*/5 * * * *")
@app.task(name="maintenance.requeue_pending_uploads", queue="maintenance")
async def requeue_pending_uploads(timestamp: int) -> None:
    """Safety net: an upload committed but never queued (crash, restart) gets picked up."""
    cutoff = datetime.now(UTC) - timedelta(minutes=2)
    async with get_sessionmaker()() as db:
        ids = (
            await db.scalars(
                select(SourceFile.id).where(
                    SourceFile.status == "pending", SourceFile.uploaded_at < cutoff
                )
            )
        ).all()
    for source_file_id in ids:
        await enqueue_upload(source_file_id)


@app.task(name="privacy.recompute_routes", queue="maintenance")
async def recompute_routes(user_id: int) -> None:
    """After zones or the endpoint trim change: re-derive every public route."""
    async with get_sessionmaker()() as db, db.begin():
        n = await recompute_public_routes(db, user_id)
    log.info("recomputed %s public routes for user %s", n, user_id)


async def enqueue_recompute(user_id: int) -> None:
    with contextlib.suppress(procrastinate.exceptions.AlreadyEnqueued):
        await recompute_routes.configure(queueing_lock=f"recompute-{user_id}").defer_async(
            user_id=user_id
        )
