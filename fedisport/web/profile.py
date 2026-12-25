"""Public profile: /@username."""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import extract, func, select

from fedisport import storage
from fedisport.auth import oidc
from fedisport.config import get_settings
from fedisport.db.models import Activity, User
from fedisport.domain import blocking, social
from fedisport.domain.analysis.bests import personal_bests
from fedisport.web.common import DB, render
from fedisport.web.feed import feed_page
from fedisport.web.filters import Filters, filter_bar, sport_chips
from fedisport.web.views import bests_view

router = APIRouter()


def visible_to(viewer: User | None, owner: User, follower: bool = False):
    """SQL condition: which of owner's activities this viewer may see (see domain/social).
    Callers with a database at hand use social.access() to find out `follower`."""
    is_owner = viewer is not None and viewer.id == owner.id
    return social.activities_condition(owner, social.Access(is_owner, follower and not is_owner))


@router.get("/@{username}/avatar.webp")
async def avatar(request: Request, db: DB, username: str):
    """Seen by whoever may see the profile header (everyone, unless it's private)."""
    owner = await db.scalar(select(User).where(User.username == username.lower()))
    if owner is None or not owner.avatar_key:
        raise HTTPException(404)
    private = owner.profile_mode == "private"
    if private:
        viewer = await oidc.current_user(request, db)
        if viewer is None or viewer.id != owner.id:
            raise HTTPException(404)
    data = await asyncio.to_thread(storage.get, owner.avatar_key)
    return Response(
        data,
        media_type="image/webp",
        # the URL carries ?v=, so a new picture is a new URL
        headers={"Cache-Control": f"{'private' if private else 'public'}, max-age=31536000"},
    )


@router.get("/@{username}", response_class=HTMLResponse)
async def profile(request: Request, db: DB, username: str):
    from fedisport.web import federation as fed

    if "@" in username:  # /@name@server: someone elsewhere
        from fedisport.web.remote import remote_profile

        return await remote_profile(request, db, username)
    if fed.wants_activitypub(request):  # another server resolving a profile link
        return await fed.person(request, db, username)
    viewer = await oidc.current_user(request, db)
    owner = await db.scalar(select(User).where(User.username == username.lower()))
    if owner is None:
        raise HTTPException(404)
    acc = await social.access(db, viewer, owner)
    is_owner = acc.is_owner
    if not social.profile_exists(owner, acc):
        raise HTTPException(404)  # a private profile doesn't exist for anyone else
    # approval-only: until someone is an accepted follower, they see just the header
    show_activities = social.shows_activities(owner, acc)
    follow_state = await social.follow_state(db, viewer, owner)
    followers, following = await social.counts(db, owner)

    year = datetime.now(UTC).year
    year_totals, all_time, page, chips, bests, bar = [], None, None, [], [], None
    base = f"/@{owner.username}"
    f = Filters.from_query(request.query_params)
    tz = viewer.timezone if viewer else owner.timezone
    if show_activities:
        cond = social.activities_condition(owner, acc)
        year_totals = (
            await db.execute(
                select(
                    Activity.sport,
                    func.count(Activity.id),
                    func.coalesce(func.sum(Activity.distance_m), 0),
                    func.coalesce(func.sum(Activity.moving_s), 0),
                )
                .where(cond, extract("year", Activity.start_time) == year)
                .group_by(Activity.sport)
                .order_by(func.sum(Activity.moving_s).desc())
            )
        ).all()
        all_time = (
            await db.execute(
                select(
                    func.count(Activity.id),
                    func.coalesce(func.sum(Activity.distance_m), 0),
                    func.coalesce(func.sum(Activity.moving_s), 0),
                    func.min(Activity.start_time),
                ).where(cond)
            )
        ).one()
        # the filters narrow the list (and its month totals), not the year summary above
        page = await feed_page(
            db,
            cond & f.where(tz, full_route=is_owner),
            tz,
            before=request.query_params.get("before"),
            viewer_id=viewer.id if viewer else None,
        )
        if request.query_params.get("before") and request.headers.get("hx-request") == "true":
            ctx = {
                "page": page,
                "more_base": f.url(base),
                "prev_month": request.query_params.get("m"),
            }
            return render(request, "_feed_page.html", ctx, viewer)
        chips = await sport_chips(db, cond & f.without_sport().where(tz, is_owner), f, base)
        bar = await filter_bar(db, cond, f, base)
        bests = bests_view(
            await personal_bests(db, cond), viewer.timezone if viewer else owner.timezone
        )

    return render(
        request,
        "profile.html",
        {
            "owner": owner,
            "owner_actor_id": (owner_actor := (await social.local_actor(db, owner)).id)
            if viewer
            else None,
            "my_relation": await blocking.relation(db, viewer.id, owner_actor)
            if viewer and not is_owner
            else None,
            "handle": f"@{owner.username}@{get_settings().domain}",
            "is_owner": is_owner,
            "show_activities": show_activities,
            "year": year,
            "year_totals": year_totals,
            "all_time": all_time,
            "page": page,
            "chips": chips,
            "bests": bests,
            "bar": bar,
            "follow_state": follow_state,
            "followers": followers,
            "following": following,
            "flash": request.session.pop("flash", []),
            "more_base": f.url(base),
            "prev_month": request.query_params.get("m"),
            "tz": tz,
        },
        viewer,
    )


# --- the year in review ------------------------------------------------------------------

YEAR_PICTURE_KEEP_S = 600.0  # a shared link brings every server that sees it at once
_year_pictures: dict[tuple, tuple[float, bytes]] = {}


@dataclass
class _YearSeen:
    owner: User
    viewer: User | None
    acc: social.Access
    review: object | None  # domain.review.Year
    tz: str
    first: datetime | None
    opened: bool  # seen as a follower would, because the owner made the year public
    visible: set[int]  # of the year's activities, the ones this viewer may open


async def _year_of(request: Request, db, username: str, year: int) -> _YearSeen:
    """The year as this viewer may see it; 404 as the profile. A year the owner made
    public is counted as their followers see it, for anyone; titles and links still
    only for the activities each viewer may open."""
    from fedisport.domain.review import year_review

    viewer = await oidc.current_user(request, db)
    owner = await db.scalar(select(User).where(User.username == username.lower()))
    if owner is None or not 2000 <= year <= datetime.now(UTC).year + 1:
        raise HTTPException(404)
    acc = await social.access(db, viewer, owner)
    if not social.profile_exists(owner, acc):
        raise HTTPException(404)
    tz = viewer.timezone if viewer else owner.timezone
    opened = not acc.is_owner and not acc.follower and year in (owner.public_years or [])
    counted = social.Access(follower=True) if opened else acc
    seen = _YearSeen(owner, viewer, acc, None, tz, None, opened, set())
    if social.shows_activities(owner, counted):
        cond = social.activities_condition(owner, counted)
        seen.review = await year_review(db, cond, year, tz)
        seen.first = await db.scalar(select(func.min(Activity.start_time)).where(cond))
        ids = seen.review.activity_ids
        if not opened:
            seen.visible = set(ids)
        elif ids:
            own = social.activities_condition(owner, acc)
            mine = select(Activity.id).where(own, Activity.id.in_(ids))
            seen.visible = set(await db.scalars(mine))
    return seen


def _km(metres: float) -> str:
    km = metres / 1000
    return f"{km:,.0f}" if km >= 100 else f"{km:,.1f}"


def _hours(seconds: float) -> tuple[str, str]:
    if seconds < 3600:
        return f"{seconds / 60:.0f}", "min"
    return f"{seconds / 3600:,.0f}" if seconds >= 36000 else f"{seconds / 3600:.1f}", "h"


def _sport_distance(sport: str, metres: float) -> str:
    return f"{metres:,.0f} m" if sport == "swim" else f"{_km(metres)} km"


def _year_stats(r) -> list[tuple[str, str, str]]:
    t, unit = _hours(r.seconds)
    stats = [("Activities", f"{r.count:,}", ""), ("Time", t, unit)]
    if r.metres:
        stats.append(("Distance", _km(r.metres), "km"))
    if r.climb_m:
        stats.append(("Climbed", f"{r.climb_m:,.0f}", "m"))
    stats.append(("Active days", f"{r.days}", ""))
    return stats


def _summary(stats) -> str:
    """ "120 activities · 94 h · 1,204 km": the preview's words."""
    return " · ".join(f"{v} {u}" if u else f"{v} {label.lower()}" for label, v, u in stats[:3])


def _sport_line(s) -> str:
    t, unit = _hours(s.seconds)
    parts = [_sport_distance(s.sport, s.metres)] if s.metres else []
    return " · ".join([*parts, f"{t} {unit}"])


def _year_view(r, visible: set[int]) -> dict:
    from fedisport.domain import format as fmt
    from fedisport.domain import sports
    from fedisport.web.views import _rate

    peak = max((s for _, s, _ in r.months), default=0) or 1
    cards = []
    for s in r.sports:
        has_distance = sports.get(s.sport).distance != "none" and s.metres
        tops = []
        if s.longest and has_distance and s.count > 1:
            tops.append(("Longest", s.longest, _sport_distance(s.sport, s.longest.metres)))
        if s.longest_time and s.count > 1:
            tops.append(("Longest time", s.longest_time, fmt.duration(s.longest_time.seconds)))
        cards.append({
            "sport": sports.label(s.sport),
            "count": s.count,
            "distance": _sport_distance(s.sport, s.metres) if has_distance else None,
            "time": "{} {}".format(*_hours(s.seconds)),
            "climb": f"{s.climb_m:,.0f} m" if s.climb_m >= 1 else None,
            "rate": _rate(s.sport, s.metres, s.seconds) if has_distance else None,
            "tops": [{"label": label, "value": value, "when": t.when.strftime("%-d %b"),
                      **({"title": t.title, "url": f"/activities/{t.activity_id}"}
                         if t.activity_id in visible
                         else {"title": f"a {sports.get(s.sport).noun}", "url": None})}
                     for label, t, value in tops],
        })  # fmt: skip
    return {
        "stats": _year_stats(r),
        "streak": r.streak,
        "busiest_month": r.busiest_month,
        "favourite_day": r.favourite_day,
        "months": [
            {
                "name": name,
                "pct": round(100 * s / peak),
                "time": "{} {}".format(*_hours(s)),
                "distance": f"{_km(m)} km" if m else "",
            }
            for name, s, m in r.months
        ],  # fmt: skip
        "sports": cards,
    }


@router.get("/@{username}/year/{year:int}", response_class=HTMLResponse)
async def year_page(request: Request, db: DB, username: str, year: int):
    from fedisport.domain.analysis.bests import personal_bests

    seen = await _year_of(request, db, username, year)
    owner, viewer, acc, review, tz, first = (
        seen.owner,
        seen.viewer,
        seen.acc,
        seen.review,
        seen.tz,
        seen.first,
    )
    view = _year_view(review, seen.visible) if review and review.count else None
    bests = []
    if view:
        bests = bests_view(await personal_bests(db, Activity.id.in_(review.activity_ids)), tz)
        for card in bests:  # what this viewer can't open: the time, without title or link
            for row in card["rows"]:
                if int(row["url"].rsplit("/", 1)[1]) not in seen.visible:
                    row["url"] = row["title"] = None
    now = datetime.now(UTC).year
    settings = get_settings()
    return render(
        request,
        "year.html",
        {
            "owner": owner,
            "handle": f"@{owner.username}@{settings.domain}",
            "year": year,
            "so_far": year == now,
            "prev_year": year - 1 if first and first.year < year else None,
            "next_year": year + 1 if year < now else None,
            "shown": review is not None,
            "view": view,
            "bests": bests,
            "is_owner": acc.is_owner,
            "is_public": year in (owner.public_years or []),
            "opened": seen.opened,
            "page_url": f"{settings.public_url}/@{owner.username}/year/{year}",
            "picture_url": f"{settings.public_url}/@{owner.username}/year/{year}.png",
            "summary": _summary(view["stats"]) if view else None,
        },
        viewer,
    )


@router.get("/@{username}/year/{year:int}.png")
async def year_picture(request: Request, db: DB, username: str, year: int):
    """The picture link previews show: the year as this viewer may see it (a stranger,
    like a server making a preview, gets the public activities only)."""
    import time

    from fedisport.cpu import TooSlow, run_cpu
    from fedisport.domain.yearcard import YearCardSpec, render_year
    from fedisport.web.common import HERE

    seen = await _year_of(request, db, username, year)
    owner, acc, review = seen.owner, seen.acc, seen.review
    if review is None:
        raise HTTPException(404)
    tier = "owner" if acc.is_owner else "follower" if acc.follower or seen.opened else "anyone"
    key = (owner.id, year, tier, review.count, round(review.seconds), owner.display_name)
    public = not acc.is_owner and not acc.follower  # what anyone gets
    headers = {"Cache-Control": f"{'public' if public else 'private'}, max-age=3600"}
    now = time.monotonic()
    hit = _year_pictures.get(key)
    if hit and hit[0] > now:
        return Response(hit[1], media_type="image/png", headers=headers)
    spec = YearCardSpec(
        year=year,
        name=owner.display_name,
        byline=f"@{owner.username}@{get_settings().domain}",
        stats=_year_stats(review)[:4],
        sports=[(sports_label(s.sport), _sport_line(s)) for s in review.sports[:4]],
        months=[s for _, s, _ in review.months],
        fonts_dir=str(HERE / "static" / "vendor" / "inter"),
    )
    await db.rollback()  # drawing takes a moment: let go of the connection first
    try:
        png = await run_cpu(render_year, spec, timeout=30)
    except TooSlow:
        raise HTTPException(503, "Busy, try again") from None
    if len(_year_pictures) > 500:
        _year_pictures.clear()
    _year_pictures[key] = (now + YEAR_PICTURE_KEEP_S, png)
    return Response(png, media_type="image/png", headers=headers)


@router.post("/@{username}/year/{year:int}/public")
async def year_public(
    request: Request, db: DB, username: str, year: int, csrf: Annotated[str, Form()],
    public: Annotated[str, Form()] = "", uid: int = oidc.RequireUser,
):  # fmt: skip
    """The owner's switch: anyone sees this year as followers do, or not."""
    oidc.check_csrf(request, csrf)
    owner = await db.get(User, uid)
    if owner is None or owner.username != username.lower() or not 2000 <= year <= 2100:
        raise HTTPException(404)
    years = set(owner.public_years or [])
    years = years | {year} if public else years - {year}
    owner.public_years = sorted(years)
    await db.commit()
    return RedirectResponse(f"/@{owner.username}/year/{year}", status_code=303)


def sports_label(key: str) -> str:
    from fedisport.domain import sports

    return sports.label(key)
