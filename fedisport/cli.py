"""`fedisport` command line: instance administration.

Keeps the command-map shape of the 2025 prototype's coach.py.
"""

import argparse
import json
import sys
from pathlib import Path

from fedisport.crypto import generate_secret
from fedisport.domain import format as fmt
from fedisport.ingest.metrics import summarize
from fedisport.ingest.parsers import parse


def cmd_gen_secret(args: argparse.Namespace) -> None:
    print(generate_secret())


def cmd_inspect(args: argparse.Namespace) -> None:
    """Parse a workout file locally and print what Fedisport would make of it."""
    path = Path(args.file)
    activity = parse(path.name, path.read_bytes())
    s = summarize(activity.samples, device=activity.device)
    out = {
        "format": activity.source_format,
        "sport": activity.sport,
        "indoor": activity.indoor,
        "totals_from": s.source,
        "timer": fmt.duration(s.timer_s) if s.timer_s else None,
        "samples": len(activity.samples),
        "start": s.start_time.isoformat(),
        "headline": fmt.headline(activity.sport, s.distance_m, s.moving_s),
        "distance_m": round(s.distance_m, 1),
        "elapsed": fmt.duration(s.elapsed_s),
        "moving": fmt.duration(s.moving_s),
        "elevation_gain_m": round(s.elevation_gain_m),
        "avg_hr": s.avg_hr,
        "max_hr": s.max_hr,
        "splits": [fmt.duration(x.elapsed_s) for x in s.splits],
    }
    print(json.dumps(out, indent=2))


def _brand_files() -> None:
    """The logo files, which Keycloak's theme mounts: there before it starts."""
    from fedisport.domain import branding

    try:
        branding.ensure()
    except OSError as exc:
        print(f"brand files not written: {exc}")


def cmd_migrate(args: argparse.Namespace) -> None:
    """Apply database migrations (ours via Alembic, then Procrastinate's queue schema)."""
    import psycopg
    from alembic import command
    from alembic.config import Config

    from fedisport.config import get_settings
    from fedisport.db import libpq_url

    cfg = Config()  # alembic.ini is for developers; the image only ships the package
    cfg.set_main_option("script_location", str(Path(__file__).parent / "db" / "migrations"))
    # several web pods starting at once: one migrates, the others wait for it and then
    # find nothing left to do (the lock goes with the connection)
    with psycopg.connect(libpq_url(get_settings().database_url), autocommit=True) as lock:
        lock.execute("SELECT pg_advisory_lock(hashtext(%s))", ("fedisport-migrate",))
        command.upgrade(cfg, "head")
        _brand_files()

        with psycopg.connect(libpq_url(get_settings().database_url)) as conn:
            has_queue = conn.execute(
                "SELECT to_regclass('procrastinate_jobs') IS NOT NULL"
            ).fetchone()
            if has_queue and has_queue[0]:
                print("procrastinate schema present")
                return
        import asyncio

        from fedisport.jobs import app as jobs_app

        async def apply() -> None:
            async with jobs_app.open_async():
                await jobs_app.schema_manager.apply_schema_async()

        asyncio.run(apply())
        print("procrastinate schema applied")


def cmd_invite(args: argparse.Namespace) -> None:
    """Create an invite code. The first person to sign up with one becomes the admin."""
    import asyncio

    from fedisport.auth.oidc import create_invite
    from fedisport.db import get_sessionmaker

    async def run() -> str:
        async with get_sessionmaker()() as db, db.begin():
            return await create_invite(db, created_by=None, note=args.note, days=args.days)

    code = asyncio.run(run())
    print(f"Invite code (valid {args.days} days, single use): {code}")


def cmd_reprocess(args: argparse.Namespace) -> None:
    """Re-derive activities from their stored originals (after parser improvements)."""
    import asyncio

    from sqlalchemy import select

    from fedisport.db import get_sessionmaker
    from fedisport.db.models import Activity, User
    from fedisport.domain.ingest import reprocess_activity

    async def run() -> int:
        async with get_sessionmaker()() as db, db.begin():
            q = select(Activity).where(Activity.source == "file")
            if args.user:
                q = q.join(User, User.id == Activity.user_id).where(User.username == args.user)
            n = 0
            for activity in (await db.scalars(q)).all():
                n += await reprocess_activity(db, activity)
            return n

    print(f"reprocessed {asyncio.run(run())} activities")


def cmd_comment_audience(args: argparse.Namespace) -> None:
    """Fill in whom earlier replies from elsewhere were addressed to, by fetching each
    (signed as the activity's owner). One that can't be fetched wasn't public (it would
    have been there to fetch): it goes to the owner, and on a followers-only activity to
    their followers too."""
    import asyncio

    from sqlalchemy import select

    from fedisport.config import get_settings
    from fedisport.db import get_sessionmaker
    from fedisport.db.models import Activity, Comment, User
    from fedisport.domain import social
    from fedisport.domain.interactions import comment_audience
    from fedisport.federation import fetch, instance, outbox, publish

    async def run() -> None:
        ours = get_settings().public_url + "/"
        async with get_sessionmaker()() as db, db.begin():
            rows = (
                await db.execute(
                    select(Comment, User)
                    .join(Activity, Activity.id == Comment.activity_id)
                    .join(User, User.id == Activity.user_id)
                    .where(Comment.ap_id.is_not(None), Comment.deleted_at.is_(None))
                    .order_by(Comment.id)
                )
            ).all()
            for c, owner in rows:
                if c.ap_id.startswith(ours):
                    continue
                signer = (
                    outbox.user_signer(owner)
                    if publish.published(owner)
                    else await instance.signer(db)
                )
                try:
                    doc, _ = await fetch.get_json(c.ap_id, signer=signer)
                    audience = comment_audience(doc)
                except Exception as exc:  # gone, or not for us to fetch
                    me = social.actor_uri(owner.username)
                    a = await db.get(Activity, c.activity_id)
                    audience = [me] if a.visibility == "public" else [me, f"{me}/followers"]
                    print(f"comment {c.id}: {c.ap_id} not fetched ({exc.__class__.__name__})")
                print(f"comment {c.id}: {'public' if audience is None else audience}")
                c.audience = audience
            if args.dry_run:
                await db.rollback()
                print("dry run: nothing saved")

    asyncio.run(run())


def make_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="fedisport", description="Fedisport instance tools")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate", help="apply database migrations").set_defaults(func=cmd_migrate)
    inv = sub.add_parser("invite", help="create a single-use invite code")
    inv.add_argument("--note", help="who it's for (stored, shown to admins)")
    inv.add_argument("--days", type=int, default=14)
    inv.set_defaults(func=cmd_invite)
    rep = sub.add_parser("reprocess", help="re-derive activities from stored originals")
    rep.add_argument("--user", help="only this username")
    rep.set_defaults(func=cmd_reprocess)
    sub.add_parser("gen-secret", help="print a new key-encryption key").set_defaults(
        func=cmd_gen_secret
    )
    ca = sub.add_parser("comment-audience", help="fill in whom earlier replies addressed")
    ca.add_argument("--dry-run", action="store_true")
    ca.set_defaults(func=cmd_comment_audience)
    i = sub.add_parser("inspect", help="parse a .fit/.gpx/.tcx file and print the summary")
    i.add_argument("file")
    i.set_defaults(func=cmd_inspect)
    return p


def main(argv: list[str] | None = None) -> None:
    args = make_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main(sys.argv[1:])
