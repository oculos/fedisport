"""Public profile: /@username."""

import asyncio
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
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
