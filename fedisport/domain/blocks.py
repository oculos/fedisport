"""Domain blocks: servers this one limits or cuts off, as Mastodon does them.

- **suspend:** nothing comes in or goes out. Their deliveries are dropped unread, we
  never fetch from them or deliver to them, and everything we kept of theirs (accounts,
  follows either way, comments, likes, workouts, notifications) is deleted.
- **silence** (Mastodon calls it "limit"): they stay connected, but quieter. Follows
  from there need approval even on an open profile; their comments under our activities
  show only to the activity's owner and to people who follow the commenter; and they
  notify only people who follow them.
- **noop:** neither; only useful with reject media.
- **reject media:** their pictures (avatars) aren't fetched.

A block covers the domain and all its subdomains. Blocks can come from a CSV file in
Mastodon's format, and from subscriptions: other servers' public block lists (Mastodon's
/api/v1/instance/domain_blocks, which Fedisport serves too) or a CSV at a URL. What a
subscription brings in waits for an admin, or is applied at once when the admin trusts
that source. A subscription never unblocks anything and never changes a block made by
hand; a block it made can only be made stricter by it.
"""

import csv
import hashlib
import io
import json
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.db.models import (
    Actor,
    BlockSource,
    BlockSuggestion,
    DomainBlock,
    Follow,
    User,
)

log = logging.getLogger(__name__)

SEVERITIES = ("noop", "silence", "suspend")
RANK = {s: n for n, s in enumerate(SEVERITIES)}
SEVERITY_NAMES = {"noop": "No limit", "silence": "Limit", "suspend": "Suspend"}
MAX_COMMENT = 500
MAX_LIST = 20_000  # entries read from one source or file
STALE_S = 30  # how long a process trusts its copy of the rules


class BlockError(Exception):
    """Shown to the admin as is."""


# --- names -----------------------------------------------------------------------------


def normalize(text: str) -> str:
    """A domain as stored: lowercase, punycode, no scheme, path, port or leading '*.'."""
    from fedisport.federation import fetch, lookup

    d = (text or "").strip().lower()
    if "://" in d:
        d = urlsplit(d).hostname or ""
    d = d.split("/", 1)[0].split(":", 1)[0].rstrip(".")
    while d.startswith("*."):
        d = d[2:]
    d = d.lstrip("@").rsplit("@", 1)[-1]  # someone@server: the server
    try:
        d = d.encode("idna").decode("ascii")
    except UnicodeError:
        raise BlockError(f"{text!r} isn't a server name") from None
    if not fetch._HOST.match(d):
        raise BlockError(f"{text!r} isn't a server name")
    if lookup.is_ours(d) or lookup.our_host().endswith("." + d):
        raise BlockError("That's this server")
    return d


def parents(host: str) -> list[str]:
    """a.b.example → [a.b.example, b.example, example]: every block that covers it."""
    parts = (host or "").lower().rstrip(".").split(".")
    return [".".join(parts[i:]) for i in range(len(parts))]


def covers(domain: str):
    """SQL: Actor.domain is domain or a subdomain of it."""
    return or_(Actor.domain == domain, Actor.domain.like("%." + domain))


def obfuscated(domain: str) -> str:
    """Mastodon's way of showing a block without naming the server outright."""
    n = len(domain)
    keep = n / 4
    return "".join(c if i <= keep or i >= n - keep or c == "." else "*"
                   for i, c in enumerate(domain))  # fmt: skip


def digest(domain: str) -> str:
    return hashlib.sha256(domain.encode()).hexdigest()


# --- the rules, cached per process -----------------------------------------------------------


@dataclass(frozen=True)
class Rule:
    domain: str
    severity: str
    reject_media: bool


_rules: dict[str, Rule] = {}
_loaded_at = 0.0


async def fresh(db: AsyncSession, force: bool = False) -> None:
    """Reload this process's copy when it's older than a few seconds."""
    global _rules, _loaded_at
    if not force and time.monotonic() - _loaded_at < STALE_S:
        return
    rows = (await db.execute(select(DomainBlock.domain, DomainBlock.severity,
                                    DomainBlock.reject_media))).all()  # fmt: skip
    _rules = {d: Rule(d, s, m) for d, s, m in rows}
    _loaded_at = time.monotonic()


def invalidate() -> None:
    global _loaded_at
    _loaded_at = 0.0


def rule_for(host: str | None) -> Rule | None:
    """The strictest block that covers host (from the cached copy)."""
    found = [_rules[p] for p in parents(host or "") if p in _rules]
    if not found:
        return None
    severity = max((r.severity for r in found), key=RANK.__getitem__)
    return Rule(found[0].domain, severity, any(r.reject_media for r in found))


def host_of(uri: str | None) -> str:
    return (urlsplit(uri or "").hostname or "").lower() if isinstance(uri, str) else ""


def suspended(host_or_uri: str | None) -> bool:
    host = host_of(host_or_uri) if "/" in (host_or_uri or "") else (host_or_uri or "")
    r = rule_for(host)
    return r is not None and r.severity == "suspend"


def silenced(host: str | None) -> bool:
    r = rule_for(host)
    return r is not None and r.severity == "silence"


def rejects_media(host: str | None) -> bool:
    r = rule_for(host)
    return r is not None and (r.reject_media or r.severity == "suspend")


async def follows(db: AsyncSession, user_id: int, actor_id: int) -> bool:
    """Does user (here) follow that actor: what lets a limited account through to them."""
    me = select(Actor.id).where(Actor.user_id == user_id).scalar_subquery()
    return bool(
        await db.scalar(
            select(Follow.id).where(Follow.follower_id == me, Follow.followed_id == actor_id,
                                    Follow.state == "accepted")
        )
    )  # fmt: skip


# --- what a block does to what's here --------------------------------------------------------


@dataclass
class Impact:
    accounts: int
    followers: int  # their accounts following people here
    following: int  # people here following their accounts


async def impact(db: AsyncSession, domain: str) -> Impact:
    ids = select(Actor.id).where(Actor.user_id.is_(None), covers(domain))
    accounts = await db.scalar(select(func.count()).select_from(ids.subquery()))
    followers = await db.scalar(select(func.count(Follow.id)).where(Follow.follower_id.in_(ids)))
    following = await db.scalar(select(func.count(Follow.id)).where(Follow.followed_id.in_(ids)))
    return Impact(accounts or 0, followers or 0, following or 0)


async def purge(db: AsyncSession, domain: str) -> int:
    """Forget every account there; follows, comments, likes, workouts and notifications
    go with them (the foreign keys cascade). Returns how many accounts."""
    res = await db.execute(delete(Actor).where(Actor.user_id.is_(None), covers(domain)))
    return res.rowcount or 0


# --- blocks by hand ----------------------------------------------------------------------


def _clean(text: str | None) -> str | None:
    t = (text or "").strip()[:MAX_COMMENT]
    return t or None


async def save(
    db: AsyncSession, admin: User | None, domain: str, severity: str, *,
    reject_media: bool = False, public_comment: str | None = None,
    private_comment: str | None = None, obfuscate: bool = False,
    source: BlockSource | None = None,
) -> tuple[DomainBlock, int]:  # fmt: skip
    """Make or change a block. Returns (the block, accounts removed by a suspension)."""
    from fedisport.domain.admin import audit

    domain = normalize(domain)
    if severity not in SEVERITIES:
        raise BlockError("Pick what the block does")
    if severity == "noop" and not reject_media:
        raise BlockError("A block that doesn't limit has to reject media at least")
    b = await db.scalar(select(DomainBlock).where(DomainBlock.domain == domain))
    if b is None:
        b = DomainBlock(domain=domain, created_by=admin.id if admin else None)
        db.add(b)
    b.severity, b.reject_media, b.obfuscate = severity, reject_media, obfuscate
    b.public_comment, b.private_comment = _clean(public_comment), _clean(private_comment)
    b.source_id = source.id if source else None  # by hand: it's the admin's from now on
    b.updated_at = datetime.now(UTC)
    await db.flush()
    removed = await purge(db, domain) if severity == "suspend" else 0
    # suggestions for it are settled by this
    await db.execute(
        delete(BlockSuggestion).where(BlockSuggestion.domain == domain,
                                      BlockSuggestion.state == "pending")
    )  # fmt: skip
    if admin is not None:
        await audit(db, admin, "domain_block", domain=domain, severity=severity,
                    removed=removed, source=source.name if source else None)  # fmt: skip
    invalidate()
    return b, removed


async def remove(db: AsyncSession, admin: User, block_id: int) -> str:
    from fedisport.domain.admin import audit

    b = await db.get(DomainBlock, block_id)
    if b is None:
        raise BlockError("That block is gone already")
    domain = b.domain
    await db.delete(b)
    await audit(db, admin, "domain_unblock", domain=domain)
    await db.flush()
    invalidate()
    return domain


async def all_blocks(db: AsyncSession) -> list[tuple[DomainBlock, str | None]]:
    rows = await db.execute(
        select(DomainBlock, BlockSource.name)
        .outerjoin(BlockSource, BlockSource.id == DomainBlock.source_id)
        .order_by(DomainBlock.domain)
    )
    return [(b, name) for b, name in rows.all()]


# --- Mastodon's CSV --------------------------------------------------------------------------


CSV_FIELDS = ("#domain", "#severity", "#reject_media", "#reject_reports", "#public_comment",
              "#obfuscate")  # fmt: skip


@dataclass
class Entry:
    domain: str
    severity: str
    reject_media: bool = False
    public_comment: str | None = None
    obfuscate: bool = False


def _truthy(v) -> bool:
    return str(v).strip().lower() in ("true", "1", "yes", "t")


def parse_csv(text: str) -> list[Entry]:
    """Mastodon's export (#domain,#severity,...), with or without the '#', or a bare
    list of domains, one per line. Unreadable lines are skipped."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return []
    head = [h.strip().lstrip("#").lower() for h in next(csv.reader([lines[0]]))]
    rows = csv.reader(lines[1:] if "domain" in head else lines)
    if "domain" not in head:
        head = ["domain", "severity"]
    out: list[Entry] = []
    for cells in rows:
        rec = dict(zip(head, (c.strip() for c in cells), strict=False))
        dom = rec.get("domain", "")
        if not dom or dom.startswith("#"):
            continue
        sev = (rec.get("severity") or "suspend").lower()
        sev = {"limit": "silence"}.get(sev, sev)
        try:
            out.append(Entry(normalize(dom), sev if sev in SEVERITIES else "suspend",
                             _truthy(rec.get("reject_media")), _clean(rec.get("public_comment")),
                             _truthy(rec.get("obfuscate"))))  # fmt: skip
        except BlockError:
            continue
        if len(out) >= MAX_LIST:
            break
    return out


def to_csv(blocks: list[DomainBlock]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(CSV_FIELDS)
    for b in blocks:
        w.writerow([b.domain, b.severity, str(b.reject_media).lower(), "false",
                    b.public_comment or "", str(b.obfuscate).lower()])  # fmt: skip
    return buf.getvalue()


async def import_entries(db: AsyncSession, admin: User, entries: list[Entry]) -> tuple[int, int]:
    """A file the admin chose: applied as if typed by hand, except that a block already
    here is never made milder. Returns (added or made stricter, accounts removed)."""
    changed = removed = 0
    existing = {b.domain: b for b, _ in await all_blocks(db)}
    for e in entries:
        b = existing.get(e.domain)
        if (
            b is not None
            and RANK[b.severity] >= RANK[e.severity]
            and (b.reject_media or not e.reject_media)
        ):
            continue
        if e.severity == "noop" and not e.reject_media:
            continue
        sev = e.severity if b is None else max(e.severity, b.severity, key=RANK.__getitem__)
        _, n = await save(db, None, e.domain, sev,
                          reject_media=e.reject_media or bool(b and b.reject_media),
                          public_comment=e.public_comment or (b.public_comment if b else None),
                          private_comment=b.private_comment if b else None,
                          obfuscate=e.obfuscate)  # fmt: skip
        changed, removed = changed + 1, removed + n
    if changed:
        from fedisport.domain.admin import audit

        await audit(db, admin, "domain_import", added=changed, removed=removed)
    return changed, removed


# --- what we publish -------------------------------------------------------------------------


PUBLISH_MODES = ("off", "domains", "reasons")


def public_list(blocks: list[DomainBlock], mode: str) -> list[dict]:
    """Mastodon's /api/v1/instance/domain_blocks shape."""
    if mode not in ("domains", "reasons"):
        return []
    return [
        {
            "domain": obfuscated(b.domain) if b.obfuscate else b.domain,
            "digest": digest(b.domain),
            "severity": b.severity,
            "comment": (b.public_comment or "") if mode == "reasons" else "",
        }
        for b in blocks
        if b.severity != "noop"
    ]


# --- subscriptions ------------------------------------------------------------------------


SOURCE_MODES = ("review", "auto")


def source_url(text: str) -> str:
    """A server's name (its public list) or the address of a list (JSON or CSV)."""
    t = (text or "").strip()
    if not t:
        raise BlockError("Give a server or the address of a list")
    if "://" not in t:
        host = normalize(t)
        return f"https://{host}/api/v1/instance/domain_blocks"
    if not t.startswith("https://"):
        raise BlockError("Lists are fetched over https only")
    return t


async def add_source(db: AsyncSession, admin: User, text: str, mode: str) -> BlockSource:
    from fedisport.domain.admin import audit

    url = source_url(text)
    if mode not in SOURCE_MODES:
        raise BlockError("Pick how its blocks are applied")
    if await db.scalar(select(BlockSource.id).where(BlockSource.url == url)):
        raise BlockError("That list is already followed")
    s = BlockSource(url=url, name=urlsplit(url).hostname or url, mode=mode,
                    created_by=admin.id)  # fmt: skip
    db.add(s)
    await db.flush()
    await audit(db, admin, "block_source_add", url=url, mode=mode)
    return s


async def remove_source(db: AsyncSession, admin: User, source_id: int) -> None:
    """Stop following a list. Blocks it made stay (now as if made by hand); what it
    suggested and nobody applied goes."""
    from fedisport.domain.admin import audit

    s = await db.get(BlockSource, source_id)
    if s is None:
        return
    await db.execute(delete(BlockSuggestion).where(BlockSuggestion.source_id == s.id))
    await db.delete(s)
    await audit(db, admin, "block_source_remove", url=s.url)
    await db.flush()


def parse_list(body: bytes, ctype: str) -> list[Entry | tuple[str, str, str | None]]:
    """A source's answer: Mastodon's JSON (entries, or (digest, severity, comment) for an
    obfuscated name) or CSV."""
    text = body.decode("utf-8", errors="replace")
    if "json" in ctype or text.lstrip().startswith("["):
        try:
            rows = json.loads(text)
        except ValueError:
            raise BlockError("The list isn't readable JSON") from None
        if not isinstance(rows, list):
            raise BlockError("That isn't a list of blocks")
        out: list = []
        for r in rows[:MAX_LIST]:
            if not isinstance(r, dict) or not isinstance(r.get("domain"), str):
                continue
            sev = r.get("severity") if r.get("severity") in SEVERITIES else "suspend"
            comment = _clean(r.get("comment")) if isinstance(r.get("comment"), str) else None
            if "*" in r["domain"]:
                if isinstance(r.get("digest"), str):
                    out.append((r["digest"].lower(), sev, comment))
                continue
            try:
                out.append(Entry(normalize(r["domain"]), sev, False, comment))
            except BlockError:
                continue
        return out
    return parse_csv(text)


async def _unhide(db: AsyncSession, digests: dict[str, tuple[str, str | None]]) -> list[Entry]:
    """An obfuscated entry can be used when it's a server we know: its name's digest
    matches."""
    if not digests:
        return []
    known = set((await db.scalars(select(Actor.domain).where(Actor.user_id.is_(None))
                                   .distinct())).all())  # fmt: skip
    out = []
    for d in known:
        hit = digests.get(digest(d))
        if hit:
            out.append(Entry(d, hit[0], False, hit[1]))
    return out


async def sync_source(db: AsyncSession, source: BlockSource) -> dict:
    """Fetch the list and bring in what's new. Returns counts."""
    from fedisport.federation import fetch

    source.checked_at = datetime.now(UTC)
    try:
        body, ctype = await fetch.get_text(source.url, "application/json, text/csv, text/plain")
        parsed = parse_list(body, ctype)
    except (fetch.FetchError, BlockError) as exc:
        source.last_error = str(exc)
        await db.flush()
        return {"error": str(exc)}
    entries = [e for e in parsed if isinstance(e, Entry)]
    entries += await _unhide(db, {d: (s, c) for d, s, c in
                                  (p for p in parsed if isinstance(p, tuple))})  # fmt: skip
    existing = {b.domain: b for b, _ in await all_blocks(db)}
    seen = {s.domain: s for s in (await db.scalars(
        select(BlockSuggestion).where(BlockSuggestion.source_id == source.id))).all()}  # fmt: skip
    counts = {"listed": len(entries), "applied": 0, "suggested": 0, "removed": 0}
    for e in entries:
        if e.severity == "noop" and not e.reject_media:
            continue
        try:
            normalize(e.domain)  # never ours, whatever the list says
        except BlockError:
            continue
        b = existing.get(e.domain)
        if b is not None and RANK[b.severity] >= RANK[e.severity]:
            continue  # already as strict
        if source.mode == "auto":
            if b is not None and b.source_id != source.id:
                continue  # someone else's call (made by hand, or by another list)
            _, n = await save(db, None, e.domain, e.severity, reject_media=e.reject_media,
                              public_comment=e.public_comment, source=source)  # fmt: skip
            counts["applied"] += 1
            counts["removed"] += n
            continue
        s = seen.get(e.domain)
        if s is None:
            db.add(
                BlockSuggestion(
                    source_id=source.id,
                    domain=e.domain,
                    severity=e.severity,
                    reject_media=e.reject_media,
                    public_comment=e.public_comment,
                )
            )
            counts["suggested"] += 1
        elif s.state == "dismissed" and RANK[e.severity] > RANK[s.severity]:
            s.state, s.severity = "pending", e.severity  # it got stricter: ask again
            counts["suggested"] += 1
        elif s.state == "pending":
            s.severity, s.public_comment = e.severity, e.public_comment
    source.last_error = None
    source.listed = len(entries)
    await db.flush()
    log.info("block list %s: %s", source.url, counts)
    return counts


async def suggestions(db: AsyncSession) -> list[tuple[BlockSuggestion, str, Impact]]:
    rows = (
        await db.execute(
            select(BlockSuggestion, BlockSource.name)
            .join(BlockSource, BlockSource.id == BlockSuggestion.source_id)
            .where(BlockSuggestion.state == "pending")
            .order_by(BlockSuggestion.domain)
        )
    ).all()
    return [(s, name, await impact(db, s.domain)) for s, name in rows]


async def apply_suggestion(db: AsyncSession, admin: User, sid: int) -> tuple[str, int]:
    s = await db.get(BlockSuggestion, sid)
    if s is None or s.state != "pending":
        raise BlockError("That suggestion is gone")
    source = await db.get(BlockSource, s.source_id)
    _, n = await save(db, admin, s.domain, s.severity, reject_media=s.reject_media,
                      public_comment=s.public_comment, source=source)  # fmt: skip
    await db.execute(delete(BlockSuggestion).where(BlockSuggestion.id == sid))
    return s.domain, n


async def dismiss_suggestion(db: AsyncSession, sid: int) -> None:
    s = await db.get(BlockSuggestion, sid)
    if s is not None:
        s.state = "dismissed"  # remembered, so the next sync doesn't ask again
        await db.flush()


async def sources(db: AsyncSession) -> list[BlockSource]:
    return list((await db.scalars(select(BlockSource).order_by(BlockSource.name))).all())
