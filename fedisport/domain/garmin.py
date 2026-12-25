"""Garmin Connect Personal API: someone's own activities, pulled on request.

Garmin's personal key (made in Garmin Connect's settings, valid 30 days to a year) is
swapped for a 24 h bearer token. Nothing is pushed to us, so we look when the person
uses Fedisport. New activities wait for a title, notes and photos; only then is the
original file downloaded and ingested like an upload. History can be compared with
the log first (nothing written but the list), then imported or ignored.
"""

import base64
import io
import json
import logging
import zipfile
from datetime import UTC, datetime, timedelta

import httpx
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.config import get_settings
from fedisport.db.models import Activity, GarminActivity, GarminLink, Notification, User

log = logging.getLogger(__name__)

BASE = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"  # noqa: S105
LIST_PATH = "/activitylist-service/activities/search/activities"
DOWNLOAD_PATH = "/download-service/files/activity/{id}"
CHECK_EVERY = timedelta(minutes=10)
PAGE = 100
MAX_HISTORY = 20_000
MAX_FILE = 64 * 1024 * 1024
ACTIVITY_FILES = (".fit", ".gpx", ".tcx")
# the same workout in two places: starts this close, and about as long or as far
START_SLACK = timedelta(minutes=2)


class GarminError(Exception):
    """Shown to the user as is."""

    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status


class KeyRejected(GarminError):
    pass


class NoFile(GarminError):
    """Garmin has no original for it (typed in by hand, or very old)."""


SPORT_OF = {"run": ("running", "treadmill", "track_running", "trail_running", "indoor_running",
                    "street_running", "ultra_run", "virtual_run"),
            "ride": ("cycling", "biking", "bike", "gravel", "cyclocross", "spinning"),
            "swim": ("swimming",), "walk": ("walking",), "hike": ("hiking",),
            "ski": ("skiing", "ski", "snowboard"), "strength": ("strength",),
            "yoga": ("yoga", "pilates")}  # fmt: skip


def sport_of(kind: str | None) -> str:
    """Our sport for a Garmin activity type, e.g. trail_running -> run."""
    k = (kind or "").lower()
    for sport, words in SPORT_OF.items():
        if any(w in k for w in words):
            return sport
    return "other"


# --- the key, at rest ------------------------------------------------------------------


def _fernet() -> Fernet:
    return Fernet(get_settings().key_encryption_key.get_secret_value().encode())


def seal(text: str) -> str:
    return _fernet().encrypt(text.encode()).decode()


def unseal(token: str) -> str:
    return _fernet().decrypt(token.encode()).decode()


# --- the API ---------------------------------------------------------------------------


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=BASE, timeout=30, follow_redirects=False)


def _jwt_exp(token: str) -> datetime:
    """When a bearer token runs out (its exp claim; Garmin signs it, we only read it)."""
    try:
        part = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return datetime.fromtimestamp(float(claims["exp"]), UTC)
    except (IndexError, KeyError, ValueError, TypeError):
        return datetime.now(UTC) + timedelta(hours=1)  # unknown: assume short-lived


async def exchange(key: str) -> tuple[str, datetime]:
    """Personal key -> (bearer token, when it expires)."""
    async with _client() as c:
        r = await c.post(TOKEN_PATH, headers={"Accept": "*/*", "Authorization": f"ApiKey {key}"})
    if r.status_code in (400, 401, 403, 404):
        raise KeyRejected("Garmin didn't accept this key: it may have expired, or been revoked")
    if r.status_code != 200 or not r.text.strip():
        raise GarminError(f"Garmin didn't answer properly (HTTP {r.status_code}); try again later")
    token = r.text.strip().strip('"')
    return token, _jwt_exp(token)


async def bearer(db: AsyncSession, link: GarminLink) -> str:
    """A token with at least an hour left, from the cache or a new exchange. A refused
    key marks the link and tells its owner, once."""
    now = datetime.now(UTC)
    fresh = link.token_expires_at and link.token_expires_at > now + timedelta(hours=1)
    if link.encrypted_token and fresh:
        try:
            return unseal(link.encrypted_token)
        except InvalidToken:
            pass
    try:
        token, expires = await exchange(unseal(link.encrypted_key))
    except KeyRejected as exc:
        await reject(db, link, str(exc))
        raise
    link.encrypted_token, link.token_expires_at = seal(token), expires
    return token


async def reject(db: AsyncSession, link: GarminLink, why: str) -> None:
    if link.status != "rejected":
        link.status, link.last_error = "rejected", why
        link.encrypted_token = None
        user = await db.get(User, link.user_id)
        from fedisport.domain import social

        db.add(Notification(user_id=link.user_id, kind="garmin_key",
                            actor_id=(await social.local_actor(db, user)).id))  # fmt: skip
    await db.flush()


async def _get(token: str, path: str, params=None, accept="application/json") -> httpx.Response:
    async with _client() as c:
        r = await c.get(path, params=params,
                        headers={"Accept": accept, "Authorization": f"Bearer {token}"})  # fmt: skip
    if r.status_code == 401:
        raise KeyRejected("Garmin stopped accepting this key: it may have expired")
    if r.status_code != 200:
        raise GarminError(f"Garmin answered HTTP {r.status_code}; try again later", r.status_code)
    return r


async def list_page(token: str, start: int, limit: int = PAGE, since: datetime | None = None):
    params = {"start": start, "limit": limit}
    if since is not None:
        params["startDate"] = since.date().isoformat()
    data = (await _get(token, LIST_PATH, params)).json()
    if isinstance(data, dict):  # in case it comes wrapped
        data = data.get("activityList") or data.get("activities") or data.get("data") or []
    return [x for x in data if isinstance(x, dict)]


def summary(item: dict) -> dict | None:
    """The fields we keep from Garmin's list entry (None if it lacks an id or a start)."""
    gid = item.get("activityId") or item.get("activityUUID") or item.get("id")
    raw = item.get("startTimeGMT") or item.get("startTimeGmt") or item.get("beginTimestamp")
    try:
        gid = int(gid)
        if isinstance(raw, (int, float)):
            start = datetime.fromtimestamp(raw / 1000, UTC)
        else:
            start = datetime.fromisoformat(str(raw).replace(" ", "T").replace("Z", "+00:00"))
            start = start if start.tzinfo else start.replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None
    kind = item.get("activityType")
    kind = kind.get("typeKey") if isinstance(kind, dict) else kind
    dist = item.get("distance")
    dur = item.get("elapsedDuration") or item.get("duration")
    return {
        "garmin_id": gid,
        "start_time": start,
        "kind": kind if isinstance(kind, str) else None,
        "name": (item.get("activityName") or None) and str(item["activityName"])[:120],
        "distance_m": float(dist) if isinstance(dist, (int, float)) and dist > 0 else None,
        "duration_s": float(dur) if isinstance(dur, (int, float)) and dur > 0 else None,
    }


async def download(token: str, garmin_id: int) -> tuple[str, bytes]:
    """The original file (Garmin sends a ZIP): (its name, its bytes)."""
    zips = "application/zip, application/x-zip-compressed, application/octet-stream"
    try:
        r = await _get(token, DOWNLOAD_PATH.format(id=garmin_id), accept=zips)
    except GarminError as exc:
        if exc.status in (404, 500):  # what Garmin answers for activities without a file
            raise NoFile("Garmin has no file for this one") from exc
        raise
    data = r.content
    if len(data) > MAX_FILE:
        raise GarminError("That file is too large")
    if data[:2] != b"PK":
        return f"garmin-{garmin_id}.fit", data
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for m in zf.infolist():
            if m.filename.lower().endswith(ACTIVITY_FILES) and m.file_size <= MAX_FILE:
                return f"garmin-{garmin_id}-{m.filename.rsplit('/', 1)[-1]}"[:200], zf.read(m)
    raise NoFile("Garmin's download had no activity file in it")


# --- matching with the log -------------------------------------------------------------


def _close(a: float | None, b: float | None, pct: float, floor: float) -> bool:
    return a is not None and b is not None and abs(a - b) <= max(floor, pct * max(a, b))


async def match(db: AsyncSession, user_id: int, s: dict) -> int | None:
    """The activity already in the log that this Garmin one is, if any: it started
    within two minutes, and it's about as far or about as long. Either will do: a
    treadmill run's distance is often corrected afterwards, and Garmin's multisport
    entries add up every leg."""
    rows = (
        await db.execute(
            select(Activity.id, Activity.distance_m, Activity.elapsed_s, Activity.start_time).where(
                Activity.user_id == user_id,
                Activity.start_time.between(
                    s["start_time"] - START_SLACK, s["start_time"] + START_SLACK
                ),
            )
        )
    ).all()
    best = None
    for aid, dist, elapsed, start in rows:
        ok = (
            _close(s["distance_m"], dist, 0.03, 150)
            or _close(s["duration_s"], elapsed, 0.05, 120)
            or (s["duration_s"] is None and abs((start - s["start_time"]).total_seconds()) <= 60)
        )
        if ok:
            gap = abs((start - s["start_time"]).total_seconds())
            if best is None or gap < best[0]:
                best = (gap, aid)
    return best[1] if best else None


async def _upsert(db: AsyncSession, user_id: int, s: dict, state: str, activity_id=None) -> bool:
    """A Garmin activity we haven't listed before; False if we have."""
    exists = await db.scalar(
        select(GarminActivity.id).where(
            GarminActivity.user_id == user_id, GarminActivity.garmin_id == s["garmin_id"]
        )  # fmt: skip
    )
    if exists:
        return False
    db.add(GarminActivity(user_id=user_id, state=state, activity_id=activity_id, **s))
    return True


# --- what the jobs do ------------------------------------------------------------------


async def check(db: AsyncSession, user_id: int) -> int:
    """New activities since the last look: each one waits for review (or is linked to
    the activity already in the log, e.g. a file uploaded by hand). Returns how many."""
    link = await db.get(GarminLink, user_id, with_for_update=True)
    if link is None or link.status != "ok":
        return 0
    link.checked_at = datetime.now(UTC)
    try:
        token = await bearer(db, link)
        items = await list_page(token, 0, 50, since=link.since - timedelta(days=1))
    except GarminError as exc:
        link.last_error = str(exc)
        return 0
    link.last_error = None
    found, newest = 0, link.since
    for item in items:
        s = summary(item)
        if s is None or s["start_time"] <= link.since:
            continue
        newest = max(newest, s["start_time"])
        same = await match(db, user_id, s)
        if await _upsert(db, user_id, s, "matched" if same else "new", same):
            found += 0 if same else 1
    link.since = newest
    await db.flush()
    return found


async def survey(db: AsyncSession, user_id: int, commit: bool = False) -> dict:
    """The dry run: list everything on Garmin before `since` and pair it with the log.
    Writes only the list (matched or missing), never an activity."""
    link = await db.get(GarminLink, user_id)
    if link is None or link.status != "ok":
        return {}
    token = await bearer(db, link)
    seen = 0
    counts = {"matched": 0, "missing": 0}
    start = 0
    while start < MAX_HISTORY:
        page = await list_page(token, start)
        if not page:
            break
        for item in page:
            s = summary(item)
            if s is None or s["start_time"] > link.since:
                continue
            seen += 1
            same = await match(db, user_id, s)
            state = "matched" if same else "missing"
            if await _upsert(db, user_id, s, state, same):
                counts[state] += 1
        start += len(page)
        await (db.commit() if commit else db.flush())  # commit: the page shows progress
    link.surveyed_at = datetime.now(UTC)
    await db.flush()
    log.info("garmin survey for user %s: %s listed, %s", user_id, seen, counts)
    return counts


async def fetch_and_queue(db: AsyncSession, row: GarminActivity) -> int | None:
    """Download a saved (or imported) Garmin activity and hand it to the ingest queue
    with what the person wrote. Returns the source file to process, if a new one."""
    from fedisport.domain.ingest import UploadRejected, accept_upload

    link = await db.get(GarminLink, row.user_id)
    if link is None or link.status != "ok":
        row.state, row.error = "failed", "Garmin isn't connected"
        return None
    try:
        token = await bearer(db, link)
        name, data = await download(token, row.garmin_id)
        meta = {**(row.meta or {}), "garmin_row": row.id}  # a file without a track: see ingest
        result = await accept_upload(db, row.user_id, name, data, import_meta=meta)
    except NoFile:
        if await manual_from_summary(db, row) is None:
            row.state, row.error = "failed", "Garmin has no file for this one"
        return None
    except (GarminError, UploadRejected) as exc:
        row.state, row.error = "failed", str(exc)
        return None
    row.source_file_id = result.source_file.id
    if result.duplicate:
        row.state, row.error = "matched", None
        row.activity_id = await db.scalar(
            select(Activity.id).where(Activity.source_file_id == result.source_file.id)
        )
        return None
    row.state, row.error = "saved", None
    return result.source_file.id


async def waiting(db: AsyncSession, user_id: int) -> int:
    return await db.scalar(
        select(func.count(GarminActivity.id)).where(
            GarminActivity.user_id == user_id, GarminActivity.state == "new"
        )
    )


async def maybe_check(db: AsyncSession, user_id: int) -> tuple[int, str | None]:
    """On every page for someone with Garmin connected: queue a look when the last one
    is over CHECK_EVERY old, and say how many activities wait for review. When a look
    was queued, also the stamp it will replace: the page asks again until it changes,
    since this page is drawn before Garmin answers."""
    link = await db.get(GarminLink, user_id)
    if link is None:
        return 0, None
    asked = None
    if link.status == "ok" and (
        link.checked_at is None or link.checked_at < datetime.now(UTC) - CHECK_EVERY
    ):
        from fedisport import jobs  # not at import: it opens the queue from settings

        await jobs.enqueue_garmin_check(user_id)
        asked = stamp(link.checked_at)
    return await waiting(db, user_id), asked


def stamp(when: datetime | None) -> str:
    return when.isoformat() if when else "never"


async def manual_from_summary(db: AsyncSession, row: GarminActivity) -> Activity | None:
    """An activity with no recording behind it (typed in on Garmin, or too old to have a
    file): a manual entry from Garmin's own summary, with what they wrote for it."""
    from fedisport.db.models import Gear
    from fedisport.domain import sports
    from fedisport.domain.photos import attach_pending_photos

    if not row.duration_s:
        return None
    meta = row.meta or {}
    sport = sport_of(row.kind)
    extra = {"garmin_id": row.garmin_id}
    if meta.get("source"):
        extra["imported_from"] = meta["source"]  # history: never announced
    a = Activity(
        user_id=row.user_id,
        source="manual",
        sport=sport,
        title=(meta.get("title") or row.name or sports.label(sport))[:120],
        notes=meta.get("notes"),
        effort=meta.get("effort"),
        visibility=meta.get("visibility", "followers"),
        shares=meta.get("shares", "both"),
        start_time=row.start_time,
        elapsed_s=row.duration_s,
        moving_s=row.duration_s,
        distance_m=row.distance_m if sports.get(sport).distance != "none" else None,
        totals_source="manual",
        extra=extra,
    )
    ids = meta.get("gear_ids")
    if ids is None and not meta.get("source"):  # a new one: the sport's default gear
        ids = list(await db.scalars(select(Gear.id).where(
            Gear.user_id == row.user_id, Gear.retired_on.is_(None),
            Gear.default_for_sports.any(sport))))  # fmt: skip
    a.gear = list((await db.scalars(select(Gear).where(Gear.id.in_(ids or [])))).all())
    db.add(a)
    await db.flush()
    if meta.get("photos"):
        await attach_pending_photos(db, a, meta["photos"])
    row.state, row.error, row.activity_id = "saved", None, a.id
    return a
