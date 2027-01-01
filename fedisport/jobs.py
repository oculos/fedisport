"""Background jobs (Procrastinate, on Postgres).

Queues and priorities (workers fetch by priority DESC, then age, across queues):
  ingest       single uploads, priority 10: never wait behind someone's import
  import       archive unpacking and imported files, priority 0
  maintenance  sweeps, route recomputes
  federation_out  signed deliveries to other servers' inboxes, retried with backoff

Imports are *pumped*: each keeps only IMPORT_IN_FLIGHT files queued, and every
finished file queues the next. Several imports then share the workers fairly,
and a cancelled import simply stops being pumped.
"""

import contextlib
import logging
from datetime import UTC, datetime, timedelta

import procrastinate
from sqlalchemy import select, update

from fedisport.config import get_settings
from fedisport.db import get_sessionmaker, libpq_url
from fedisport.db.models import Activity, Import, SourceFile
from fedisport.domain.ingest import process_source_file
from fedisport.domain.privacy import recompute_public_routes

log = logging.getLogger(__name__)

PRIORITY_UPLOAD = 10
PRIORITY_IMPORT = 0
IMPORT_IN_FLIGHT = 8

app = procrastinate.App(
    connector=procrastinate.PsycopgConnector(conninfo=libpq_url(get_settings().database_url)),
)
RETRY = procrastinate.RetryStrategy(max_attempts=3, exponential_wait=10)


async def _process(source_file_id: int) -> tuple[int | None, int | None]:
    """Process one file: (its import id, if any, so the caller can pump; the activity
    made, if any)."""
    async with get_sessionmaker()() as db, db.begin():
        activity = await process_source_file(db, source_file_id)
        if activity is not None and (activity.extra or {}).get("via"):
            from fedisport.domain.interactions import notify_self

            # sent in by a connector: news to its owner, who didn't upload it
            await notify_self(db, activity.user_id, "own_activity", activity_id=activity.id)
        sf = await db.get(SourceFile, source_file_id)
        if sf is not None and sf.status != "pending" and sf.processed_at is None:
            sf.processed_at = datetime.now(UTC)
        import_id = sf.import_id if sf else None
    aid = activity.id if activity else None
    log.info("source_file %s -> activity %s", source_file_id, aid)
    return import_id, aid


@app.task(name="ingest.process_upload", queue="ingest", retry=RETRY)
async def process_upload(source_file_id: int) -> None:
    _, aid = await _process(source_file_id)
    if aid:
        await enqueue_sync(aid)  # followers elsewhere hear about a new activity
    await enqueue_fill_locations()  # a place name for the new activity
    await enqueue_map_regions()  # and a basemap for its area, if new
    await enqueue_analyze()  # best efforts and other derived numbers


@app.task(name="import.process_file", queue="import", retry=RETRY)
async def process_import_file(source_file_id: int) -> None:
    import_id, _ = await _process(source_file_id)
    if import_id is not None:
        await pump_import(import_id)


async def enqueue_upload(source_file_id: int) -> None:
    """A single upload: call after the SourceFile row is committed. Locks make repeats
    harmless; the priority puts it ahead of any import work."""
    with contextlib.suppress(procrastinate.exceptions.AlreadyEnqueued):
        await process_upload.configure(
            queueing_lock=f"upload-{source_file_id}", priority=PRIORITY_UPLOAD
        ).defer_async(source_file_id=source_file_id)


async def pump_import(import_id: int) -> None:
    """Keep up to IMPORT_IN_FLIGHT of this import's pending files queued. When none
    remain, mark the import finished."""
    async with get_sessionmaker()() as db:
        imp = await db.get(Import, import_id)
        if imp is None or imp.status in ("pending", "running", "failed", "cancelled"):
            return  # not unpacked yet, or stopped
        ids = (
            await db.scalars(
                select(SourceFile.id)
                .where(SourceFile.import_id == import_id, SourceFile.status == "pending")
                .order_by(SourceFile.id)
                .limit(IMPORT_IN_FLIGHT)
            )
        ).all()
        if not ids and imp.finished_at is None:
            await db.execute(
                update(Import)
                .where(Import.id == import_id, Import.finished_at.is_(None))
                .values(finished_at=datetime.now(UTC))
            )
            await db.commit()
            await enqueue_fill_locations()  # place names for the whole import, politely
            await enqueue_map_regions()
            await enqueue_analyze()
            return
    for source_file_id in ids:
        # files already waiting keep their place (lock); one being processed right now may
        # be queued again, which is harmless: it's no longer "pending" when that job runs
        with contextlib.suppress(procrastinate.exceptions.AlreadyEnqueued):
            await process_import_file.configure(
                queueing_lock=f"upload-{source_file_id}", priority=PRIORITY_IMPORT
            ).defer_async(source_file_id=source_file_id)


@app.periodic(cron="*/5 * * * *")
@app.task(name="maintenance.requeue_pending_uploads", queue="maintenance")
async def requeue_pending_uploads(timestamp: int) -> None:
    """Safety net: single uploads committed but never queued get queued; imports that
    stalled (a worker restart mid-import) get pumped again."""
    cutoff = datetime.now(UTC) - timedelta(minutes=2)
    async with get_sessionmaker()() as db:
        singles = (
            await db.scalars(
                select(SourceFile.id).where(
                    SourceFile.status == "pending",
                    SourceFile.import_id.is_(None),
                    SourceFile.uploaded_at < cutoff,
                )
            )
        ).all()
        stalled = (
            await db.scalars(
                select(Import.id).where(Import.status == "done", Import.finished_at.is_(None))
            )
        ).all()
    for source_file_id in singles:
        await enqueue_upload(source_file_id)
    for import_id in stalled:
        await pump_import(import_id)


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


@app.task(name="import.strava", queue="import")
async def import_archive(import_id: int) -> None:
    """Unpack a Strava archive into pending uploads + manual activities, delete the
    archive, then start pumping its files."""
    import os

    from fedisport.domain.strava_import import ArchiveError, run_import

    sm = get_sessionmaker()
    async with sm() as db, db.begin():
        imp = await db.get(Import, import_id, with_for_update=True)
        if imp is None or imp.status != "pending":
            return
        imp.status, imp.started_at = "running", datetime.now(UTC)

    async def progress(done: int, total: int) -> None:
        # its own short transaction: the big unpack transaction isn't visible yet
        async with sm() as pdb, pdb.begin():
            await pdb.execute(
                update(Import).where(Import.id == import_id).values(unpacked=done, rows_total=total)
            )

    try:
        async with sm() as db, db.begin():
            imp = await db.get(Import, import_id)
            await run_import(db, imp, on_progress=progress)
            imp.status = "done"  # unpacked; files are processed by the pump from here
    except ArchiveError as exc:
        async with sm() as db, db.begin():
            imp = await db.get(Import, import_id)
            imp.status, imp.error, imp.finished_at = "failed", str(exc), datetime.now(UTC)
    except Exception:
        log.exception("import %s failed", import_id)
        async with sm() as db, db.begin():
            imp = await db.get(Import, import_id)
            imp.status, imp.finished_at = "failed", datetime.now(UTC)
            imp.error = "Something went wrong reading the archive"
    async with sm() as db, db.begin():
        imp = await db.get(Import, import_id)
        if imp.archive_path:
            with contextlib.suppress(OSError):
                os.remove(imp.archive_path)  # originals now live encrypted in storage
            imp.archive_path = None
    await pump_import(import_id)


@app.periodic(cron="*/15 * * * *")
@app.task(name="maintenance.fill_locations", queue="maintenance", lock="geocoder")
async def fill_locations_job(timestamp: int | None = None) -> None:
    """Town-level place names for new activities. One run at a time (job lock) keeps
    requests to the geocoder at ≤1/s even if runs overlap."""
    from fedisport.domain.geocode import fill_locations

    async with get_sessionmaker()() as db:
        stats = await fill_locations(db)
    if stats.get("enabled") and stats["activities"]:
        log.info("locations: %s", stats)


async def enqueue_fill_locations() -> None:
    with contextlib.suppress(procrastinate.exceptions.AlreadyEnqueued):
        await fill_locations_job.configure(queueing_lock="fill-locations").defer_async()


@app.periodic(cron="*/30 * * * *")
@app.task(name="maintenance.map_regions", queue="maintenance", lock="maps")
async def map_regions_job(timestamp: int | None = None) -> None:
    """Fetch basemap regions for areas activities are in, one extract at a time (the job
    lock), for at most ~25 minutes per run so a big backlog doesn't hog a worker slot."""
    from fedisport.domain import maps

    if get_settings().maps != "regions":
        return
    async with get_sessionmaker()() as db:
        # we hold the lock, so anything still "fetching" was cut off by a restart
        await maps.reset_stale(
            db,
            retry_failed=bool(timestamp)
            and datetime.fromtimestamp(timestamp, UTC).strftime("%H") == "04",
        )
        await maps.plan_regions(db)
        deadline = datetime.now(UTC) + timedelta(minutes=25)
        while datetime.now(UTC) < deadline and await maps.fetch_next_region(db):
            pass
    await _defer(federation_sweep)  # new activities that waited for their basemap


async def enqueue_map_regions() -> None:
    if get_settings().maps != "regions":
        return
    with contextlib.suppress(procrastinate.exceptions.AlreadyEnqueued):
        await map_regions_job.configure(queueing_lock="map-regions").defer_async()


async def enqueue_map_regions_soon() -> None:
    """From the web or the inbox: a queue that isn't open (tests) only logs."""
    try:
        await enqueue_map_regions()
    except Exception as e:  # noqa: BLE001
        log.warning("couldn't queue map regions: %s", e)


@app.periodic(cron="*/10 * * * *")
@app.task(name="maintenance.backfill_laps", queue="maintenance", lock="laps")
async def backfill_laps_job(timestamp: int | None = None) -> None:
    """Read laps from the stored originals of activities that predate them, in small
    committed batches for at most ~8 minutes per run. Once done it's a single query."""
    from fedisport.domain.ingest import backfill_laps

    deadline, total = datetime.now(UTC) + timedelta(minutes=8), 0
    while datetime.now(UTC) < deadline:
        async with get_sessionmaker()() as db, db.begin():
            n = await backfill_laps(db)
        total += n
        if n == 0:
            break
    if total:
        log.info("laps: read %s activities", total)


@app.periodic(cron="*/5 * * * *")
@app.task(name="maintenance.retry_stalled_jobs", queue="maintenance", queueing_lock="stalled")
async def retry_stalled_jobs(timestamp: int | None = None) -> None:
    """A worker stopped mid-job (a redeploy) leaves the job "doing" forever, and a job
    lock ("maps", "laps") then blocks every later run. Workers heartbeat; retry the
    jobs of any worker that stopped."""
    for job in await app.job_manager.get_stalled_jobs():
        log.info("retrying stalled job %s %s", job.id, job.task_name)
        await app.job_manager.retry_job(job)


@app.periodic(cron="*/10 * * * *")
@app.task(name="maintenance.analyze", queue="maintenance", lock="analysis")
async def analyze_job(timestamp: int | None = None) -> None:
    """Derived numbers (domain/analysis) for new activities, and for the whole history
    after an analyzer's version is bumped. Committed batch by batch."""
    from fedisport.domain.analysis.runner import analyze_pending

    total = 0
    while True:
        async with get_sessionmaker()() as db, db.begin():
            n = await analyze_pending(db)
        total += n
        if n == 0:
            break
    if total:
        log.info("analysis: %s activities", total)


async def enqueue_analyze() -> None:
    with contextlib.suppress(procrastinate.exceptions.AlreadyEnqueued):
        await analyze_job.configure(queueing_lock="analyze").defer_async()


@app.task(name="export.build", queue="import")
async def build_export_job(export_id: int) -> None:
    """Everything someone has here, zipped and encrypted (domain/account.py)."""
    from fedisport.domain.account import run_export

    async with get_sessionmaker()() as db:
        await run_export(db, export_id)


async def enqueue_export(export_id: int) -> None:
    await build_export_job.defer_async(export_id=export_id)


@app.periodic(cron="17 * * * *")
@app.task(name="maintenance.expire_exports", queue="maintenance", queueing_lock="exports")
async def expire_exports_job(timestamp: int | None = None) -> None:
    """Exports are kept for a week, then the file and its row go."""
    from fedisport.domain.account import expire_exports

    async with get_sessionmaker()() as db, db.begin():
        n = await expire_exports(db)
    if n:
        log.info("expired %s exports", n)


# A server that's down (an upgrade, a weekend outage) still gets what was sent: the
# waits between tries, about 2.9 days in all before giving up, like Mastodon's patience.
DELIVERY_WAITS_S = (60, 5 * 60, 30 * 60, 2 * 3600, 6 * 3600, 12 * 3600, 24 * 3600, 24 * 3600)


class DeliveryRetry(procrastinate.BaseRetryStrategy):
    def get_retry_decision(self, *, exception, job):
        if job.attempts >= len(DELIVERY_WAITS_S):
            return None  # given up: procrastinate logs the failure
        return procrastinate.RetryDecision(retry_in={"seconds": DELIVERY_WAITS_S[job.attempts]})


DELIVERY_RETRY = DeliveryRetry()


@app.task(name="federation.deliver", queue="federation_out", retry=DELIVERY_RETRY)
async def deliver(inbox: str, activity: dict, sender_id: int) -> None:
    from fedisport.federation import fetch, outbox

    async with get_sessionmaker()() as db:
        try:
            await outbox.deliver_now(db, inbox, activity, sender_id)
        except fetch.DeliveryRefused as exc:
            if not exc.final:
                raise  # tried again later
            log.info("delivery of %s to %s: %s; not retried", activity.get("type"), inbox, exc)


async def enqueue_delivery(inbox: str, activity: dict, sender_id: int) -> None:
    await deliver.defer_async(inbox=inbox, activity=activity, sender_id=sender_id)


@app.task(name="connectors.unlink", queue="federation_out", retry=DELIVERY_RETRY)
async def connector_unlink(unlink_url: str, token: str) -> None:
    """Tell a connector to let go of a link (disconnected, account deleted, connector
    removed): retried like a delivery, since it may be down for a while."""
    from fedisport.domain import connectors
    from fedisport.federation import fetch

    async with get_sessionmaker()() as db:
        try:
            await connectors.send_unlink(db, unlink_url, token)
        except fetch.DeliveryRefused as exc:
            if not exc.final:
                raise
            log.info("unlink at %s: %s; not retried", unlink_url, exc)


async def enqueue_connector_unlink(unlink_url: str, token: str) -> None:
    await _defer(connector_unlink, unlink_url=unlink_url, token=token)


@app.task(name="federation.sync_activity", queue="federation_out", retry=RETRY)
async def sync_activity(activity_id: int) -> None:
    from fedisport.domain import blocks, interactions
    from fedisport.federation import notes

    async with get_sessionmaker()() as db, db.begin():
        await blocks.fresh(db)
        await notes.sync(db, activity_id)
        await interactions.tell_followers(db, activity_id)  # and people here who asked


@app.task(name="federation.profile_update", queue="federation_out", retry=RETRY)
async def profile_update(user_id: int) -> None:
    """Send followers' servers the profile as it is now (federation/publish.py)."""
    from fedisport.db.models import User
    from fedisport.domain import blocks
    from fedisport.federation import notes, publish

    async with get_sessionmaker()() as db, db.begin():
        user = await db.get(User, user_id)
        if user is None or not publish.published(user):
            return  # private, suspended or gone: nothing to tell
        await blocks.fresh(db)
        n = await notes.send_to_followers(db, user, publish.update_person(user))
    log.info("profile update for user %s: %s servers", user_id, n)


async def enqueue_profile_update(user_id: int) -> None:
    """After a profile change is committed. A few seconds' wait, one at a time per
    person: a new picture and a new name saved together go out as one Update."""
    await _defer(profile_update.configure(queueing_lock=f"profile-{user_id}",
                                          schedule_in={"seconds": 5}), user_id=user_id)  # fmt: skip


@app.task(name="federation.retract", queue="federation_out", retry=RETRY)
async def retract_activity(owner_id: int, activity_id: int, visibility: str,
                           reached: list[str] | None = None) -> None:  # fmt: skip
    from fedisport.federation import notes

    async with get_sessionmaker()() as db:
        await notes.retract(db, owner_id, activity_id, visibility, reached or ())


@app.task(name="federation.backfill", queue="federation_out", retry=RETRY)
async def backfill(actor_id: int, user_id: int) -> None:
    from fedisport.db.models import Actor, User
    from fedisport.domain import blocks
    from fedisport.federation import outbox, remote

    async with get_sessionmaker()() as db, db.begin():
        await blocks.fresh(db)
        actor, user = await db.get(Actor, actor_id), await db.get(User, user_id)
        if actor and user:
            await remote.backfill(db, actor, outbox.user_signer(user))


@app.periodic(cron="*/10 * * * *")
@app.task(name="maintenance.federation_sweep", queue="maintenance", queueing_lock="fedsweep")
async def federation_sweep(timestamp: int | None = None) -> None:
    """Recent shared activities that were never sent (a hook that didn't run)."""
    from fedisport.federation import notes

    since = datetime.now(UTC) - notes.ANNOUNCE_WINDOW
    async with get_sessionmaker()() as db:
        ids = (
            await db.scalars(
                select(Activity.id)
                .where(
                    Activity.federated_visibility.is_(None),
                    Activity.visibility.in_(("public", "followers")),
                    Activity.start_time >= since,
                )
                .limit(50)
            )
        ).all()
    for aid in ids:
        async with get_sessionmaker()() as db, db.begin():
            await notes.sync(db, aid)


@app.periodic(cron="41 3 * * *")
@app.task(name="maintenance.block_lists", queue="maintenance", queueing_lock="blocklists")
async def sync_block_lists(timestamp: int | None = None) -> None:
    """Read the block lists this server follows (Admin → Domain blocks)."""
    from fedisport.db.models import BlockSource
    from fedisport.domain import blocks

    async with get_sessionmaker()() as db:
        ids = [s.id for s in await blocks.sources(db)]
    for sid in ids:
        async with get_sessionmaker()() as db, db.begin():
            await blocks.fresh(db, force=True)
            source = await db.get(BlockSource, sid)
            if source is not None:
                await blocks.sync_source(db, source)


@app.periodic(cron="23 * * * *")
@app.task(name="maintenance.expire_invites", queue="maintenance", queueing_lock="invites")
async def expire_invites(timestamp: int | None = None) -> None:
    """An invite (or a sign-up) whose account was made but never used, past its date: the
    sign-in account goes, so abandoned and bot sign-ups don't pile up in Keycloak."""
    from fedisport.auth.idp_admin import IdpError, get_idp_admin
    from fedisport.db.models import Invite

    idp = get_idp_admin()
    async with get_sessionmaker()() as db:
        rows = (
            await db.scalars(
                select(Invite)
                .where(
                    Invite.used_at.is_(None),
                    Invite.revoked_at.is_(None),
                    Invite.idp_subject.is_not(None),
                    Invite.expires_at < datetime.now(UTC),
                )
                .limit(200)
            )
        ).all()
        for inv in rows:
            try:
                await idp.delete_account(inv.idp_subject)
            except IdpError as exc:
                log.info("expired invite %s: %s", inv.id, exc)
                continue
            inv.revoked_at = datetime.now(UTC)
        await db.commit()
    if rows:
        log.info("removed %s unclaimed accounts", len(rows))
    from sqlalchemy import update as _update

    from fedisport.db.models import DepartedActor

    async with get_sessionmaker()() as db:
        await db.execute(
            _update(DepartedActor)
            .where(DepartedActor.deleted_at < datetime.now(UTC) - timedelta(days=30),
                   DepartedActor.encrypted_private_key.is_not(None))
            .values(encrypted_private_key=None)
        )  # fmt: skip
        await db.commit()


@app.periodic(cron="47 4 * * *")
@app.task(name="maintenance.map_pictures", queue="maintenance", queueing_lock="mappics")
async def sweep_map_pictures(timestamp: int | None = None) -> None:
    """Map pictures for other servers: drawn once per version and kept, so old versions
    (an edit, a new basemap, another visibility) pile up. Those untouched for 30 days
    go; any that's still wanted is drawn again on its next fetch."""
    import time

    from fedisport import storage

    folder = storage._path("federated-maps/x").parent
    if not folder.exists():
        return
    cutoff = time.time() - 30 * 86400
    n = 0
    for f in folder.glob("*.png"):
        with contextlib.suppress(OSError):
            if f.stat().st_atime < cutoff and f.stat().st_mtime < cutoff:
                f.unlink()
                n += 1
    if n:
        log.info("swept %s old map pictures", n)


@app.periodic(cron="13 */6 * * *")
@app.task(name="maintenance.network", queue="maintenance", queueing_lock="network")
async def network_check(timestamp: int | None = None) -> None:
    """Is there a newer Fedisport? And our membership in the network, if any."""
    from fedisport.domain import network
    from fedisport.domain.admin import site

    async with get_sessionmaker()() as db:
        s = await site(db)
        await network.check_updates(db, s)
        await network.refresh(db, s)
        await db.commit()


_hub_told = False  # per worker process: workers restart with every upgrade


@app.periodic(cron="*/10 * * * *")
@app.task(name="maintenance.network_after_start", queue="maintenance",
          queueing_lock="network_after_start")  # fmt: skip
async def network_after_start(timestamp: int | None = None) -> None:
    """Once after the worker starts, which is after every upgrade: check for updates
    (the notice in Admin goes away once upgraded), and a listed server asks
    joinfedisport.org to read its NodeInfo again, so the list shows the new version
    soon, not at the hub's next daily check."""
    global _hub_told
    if _hub_told:
        return
    from fedisport.domain import network
    from fedisport.domain.admin import site

    async with get_sessionmaker()() as db:
        s = await site(db)
        await network.check_updates(db, s)
        await network.settings_changed(db, s)
        await db.commit()
    _hub_told = True


async def _defer(task, **kwargs) -> None:
    """Queue from the web; a queue that isn't open (tests, scripts) only logs, and the
    sweep picks up anything a new activity missed."""
    try:
        await task.defer_async(**kwargs)
    except procrastinate.exceptions.AlreadyEnqueued:
        pass  # a queueing lock held: the job already waits, and that was the point
    except Exception as e:  # noqa: BLE001
        log.warning("couldn't queue %s %s: %s", _task_name(task), kwargs, e)


def _task_name(task) -> str:
    """A task, or one configured for this call (a JobDeferrer, which has no .name)."""
    name = getattr(task, "name", None)
    if name is None:
        name = getattr(getattr(task, "job", None), "task_name", None)
    return name or repr(task)


async def enqueue_sync(activity_id: int) -> None:
    from fedisport.federation import notes

    notes.forget_note(activity_id)  # changed: other servers get the new version
    await _defer(sync_activity, activity_id=activity_id)


async def enqueue_retract(owner_id: int, activity_id: int, visibility: str,
                          reached: list[str] | None = None) -> None:  # fmt: skip
    await _defer(retract_activity, owner_id=owner_id, activity_id=activity_id,
                 visibility=visibility, reached=reached or [])  # fmt: skip


async def enqueue_backfill(actor_id: int, user_id: int) -> None:
    await _defer(backfill, actor_id=actor_id, user_id=user_id)


@app.task(name="federation.comment", queue="federation_out", retry=RETRY)
async def send_comment(comment_id: int) -> None:
    from fedisport.federation import conversation

    async with get_sessionmaker()() as db:
        await conversation.send_comment(db, comment_id)


@app.task(name="federation.uncomment", queue="federation_out", retry=RETRY)
async def send_uncomment(comment_id: int) -> None:
    from fedisport.federation import conversation

    async with get_sessionmaker()() as db:
        await conversation.send_uncomment(db, comment_id)


async def enqueue_comment(comment_id: int) -> None:
    await _defer(send_comment, comment_id=comment_id)


async def enqueue_uncomment(comment_id: int) -> None:
    await _defer(send_uncomment, comment_id=comment_id)


@app.task(name="federation.welcome", queue="federation_out", retry=RETRY)
async def welcome_follower(owner_id: int, follower_actor_id: int) -> None:
    from fedisport.federation import notes

    async with get_sessionmaker()() as db:
        await notes.welcome(db, owner_id, follower_actor_id)


async def enqueue_welcome(owner_id: int, follower_actor_id: int) -> None:
    await _defer(welcome_follower, owner_id=owner_id, follower_actor_id=follower_actor_id)


# --- Garmin Connect (someone's own key) ------------------------------------------------


@app.task(name="garmin.check", queue="import", retry=RETRY)
async def garmin_check(user_id: int) -> None:
    from fedisport.domain import garmin

    async with get_sessionmaker()() as db, db.begin():
        found = await garmin.check(db, user_id)
    if found:
        log.info("garmin: %s new for user %s", found, user_id)


async def enqueue_garmin_check(user_id: int) -> None:
    with contextlib.suppress(procrastinate.exceptions.AlreadyEnqueued):
        await _defer(garmin_check.configure(queueing_lock=f"garmin-{user_id}"), user_id=user_id)


@app.task(name="garmin.survey", queue="import", lock="garmin-survey")
async def garmin_survey(user_id: int) -> None:
    from fedisport.domain import garmin

    async with get_sessionmaker()() as db:
        try:
            await garmin.survey(db, user_id, commit=True)
        except garmin.GarminError as exc:
            await db.rollback()
            from fedisport.db.models import GarminLink

            link = await db.get(GarminLink, user_id)
            if link is not None:
                link.last_error = str(exc)
        await db.commit()


async def enqueue_garmin_survey(user_id: int) -> None:
    with contextlib.suppress(procrastinate.exceptions.AlreadyEnqueued):
        await _defer(garmin_survey.configure(queueing_lock=f"garmin-survey-{user_id}"),
                     user_id=user_id)  # fmt: skip


@app.task(name="garmin.fetch", queue="import", retry=RETRY)
async def garmin_fetch(row_id: int) -> None:
    """Download one Garmin activity the person saved (or imported as history) and
    process it like an upload."""
    from fedisport.db.models import GarminActivity
    from fedisport.domain import garmin

    async with get_sessionmaker()() as db, db.begin():
        row = await db.get(GarminActivity, row_id, with_for_update=True)
        if row is None or row.state != "saving":
            return
        sid = await garmin.fetch_and_queue(db, row)
        made = row.activity_id if row.state == "saved" and not sid else None
    if sid:
        await enqueue_upload(sid)
    elif made:  # no file: made from Garmin's summary
        await enqueue_sync(made)
        await enqueue_analyze()


async def enqueue_garmin_fetch(row_id: int) -> None:
    with contextlib.suppress(procrastinate.exceptions.AlreadyEnqueued):
        await _defer(garmin_fetch.configure(queueing_lock=f"garmin-fetch-{row_id}"), row_id=row_id)


# --- notifications on people's devices (domain/webpush.py) ---------------------------------


@app.task(name="push.send", queue="federation_out", retry=RETRY)
async def push_send(user_id: int) -> None:
    from fedisport.domain import webpush

    async with get_sessionmaker()() as db:
        sent = await webpush.push_pending(db, user_id)
        await db.commit()
    if sent:
        log.info("push: %s sent for user %s", sent, user_id)


async def enqueue_push(user_id: int) -> None:
    """One waiting job per person: a burst of likes becomes one push."""
    try:
        await push_send.configure(
            queueing_lock=f"push-{user_id}", schedule_in={"seconds": 2}
        ).defer_async(user_id=user_id)
    except procrastinate.exceptions.AlreadyEnqueued:
        pass
    except Exception as e:  # noqa: BLE001
        log.warning("couldn't queue push.send %s: %s", user_id, e)


@app.periodic(cron="*/5 * * * *")
@app.task(name="push.sweep", queue="maintenance")
async def push_sweep(timestamp: int) -> None:
    """What a lost trigger missed (a restart between commit and queue)."""
    from fedisport.domain import webpush

    async with get_sessionmaker()() as db:
        users = await webpush.waiting_users(db)
    for uid in users:
        await enqueue_push(uid)
