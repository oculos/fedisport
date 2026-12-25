"""The feed's filters: sport, a month to jump to, a text search, and a spot on a map.

One object parses them from the URL, turns them into a WHERE clause, and writes them back
into links, so every link on a filtered page (chips, paging, the form) keeps the others.
"""

import math
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.db.models import Activity, User
from fedisport.domain import sports

Month = tuple[int, int]  # (year, month)

MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
               "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]  # fmt: skip
NEAR_RADII = (100, 250, 500, 1000)  # metres from the spot
NEAR_DEFAULT = 250
MAX_QUERY = 80
_M_PER_DEG = 111_320


@dataclass(frozen=True, slots=True)
class Near:
    lat: float
    lon: float
    r: int = NEAR_DEFAULT


def month_param(year: str | None, mon: str | None) -> Month | None:
    """?year=2022&mon=9: the feed starts at the end of that month and goes on into older
    activities. A year alone means its December; a month alone means nothing."""
    try:
        y = int(year or "")
        m = int(mon) if mon else 12
    except ValueError:
        return None
    return (y, m) if 1970 <= y <= 2100 and 1 <= m <= 12 else None


def near_param(raw: str | None, radius: str | None) -> Near | None:
    """?near=59.92,10.70&r=250, from tapping a spot on an activity's map."""
    try:
        lat, lon = (float(v) for v in (raw or "").split(","))
    except ValueError:
        return None
    if not (-85 <= lat <= 85 and -180 <= lon <= 180) or math.isnan(lat + lon):
        return None
    try:
        r = int(radius or NEAR_DEFAULT)
    except ValueError:
        r = NEAR_DEFAULT
    return Near(round(lat, 5), round(lon, 5), r if r in NEAR_RADII else NEAR_DEFAULT)


def query_param(raw: str | None) -> str | None:
    q = " ".join((raw or "").split())[:MAX_QUERY]
    return q or None


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


@dataclass(frozen=True, slots=True)
class Filters:
    sport: str | None = None
    month: Month | None = None
    q: str | None = None
    near: Near | None = None

    @classmethod
    def from_query(cls, qp) -> "Filters":
        sport = qp.get("sport")
        return cls(
            sport=sport if sport in sports.SPORTS else None,  # unknown values are ignored
            month=month_param(qp.get("year"), qp.get("mon")),
            q=query_param(qp.get("q")),
            near=near_param(qp.get("near"), qp.get("r")),
        )

    def without_sport(self) -> "Filters":
        return replace(self, sport=None)

    def active(self) -> bool:
        return any((self.sport, self.month, self.q, self.near))

    def params(self) -> dict:
        p: dict = {}
        if self.sport:
            p["sport"] = self.sport
        if self.month:
            p |= {"year": self.month[0], "mon": self.month[1]}
        if self.q:
            p["q"] = self.q
        if self.near:
            p["near"] = f"{self.near.lat},{self.near.lon}"
            if self.near.r != NEAR_DEFAULT:
                p["r"] = self.near.r
        return p

    def url(self, base: str, **changes) -> str:
        p = replace(self, **changes).params()
        return f"{base}?{urlencode(p)}" if p else base

    def where(self, tz: str, full_route: bool):
        """`full_route` only for the owner. Anyone else is matched against the
        privacy-trimmed route, so a spot inside a privacy zone finds nothing."""
        clauses = []
        if self.sport:
            clauses.append(Activity.sport == self.sport)
        if self.month:
            clauses.append(Activity.start_time < _month_end(self.month, tz))
        # someone who keeps maps to themselves can't be found by place, except by themselves
        maps_shown = (
            true()
            if full_route
            else Activity.user_id.not_in(select(User.id).where(User.map_audience == "owner"))
        )
        if self.q:
            pattern = _like(self.q)
            clauses.append(
                or_(
                    Activity.title.ilike(pattern, escape="\\"),
                    and_(maps_shown, Activity.location_name.ilike(pattern, escape="\\")),
                )
            )
        if self.near:
            clauses.append(
                and_(maps_shown, true() if full_route else Activity.shares != "photos",
                     _passes(self.near, Activity.route if full_route else Activity.route_public))
            )  # fmt: skip
        return and_(true(), *clauses)


def _month_end(month: Month, tz: str) -> datetime:
    """When the next month begins in the viewer's time zone (as the month headings use)."""
    y, m = month
    y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    try:
        zone = ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        zone = UTC
    return datetime(y, m, 1, tzinfo=zone)


def _passes(near: Near, route):
    """The route comes within near.r metres of the spot. The bounding-box test uses the
    GiST index on routes. The exact test is planar on a map squashed east-west by
    cos(latitude), which makes a degree the same length both ways near the spot: within
    a metre or so of measuring on the sphere at these distances, and ~15x faster (the
    geography cast of every full-resolution route was 8 ms each: 6 s for an Oslo spot)."""
    spot = func.ST_SetSRID(func.ST_MakePoint(near.lon, near.lat), 4326)
    k = max(math.cos(math.radians(near.lat)), 0.01)
    dy = near.r / _M_PER_DEG
    squashed_spot = func.ST_SetSRID(func.ST_MakePoint(near.lon * k, near.lat), 4326)
    return and_(
        route.op("&&")(func.ST_Expand(spot, dy / k, dy)),
        func.ST_DWithin(func.ST_Scale(func.ST_Force2D(route), k, 1), squashed_spot, dy),
    )


async def filter_bar(db: AsyncSession, condition, f: Filters, base: str) -> dict | None:
    """The search box and month picker above the list. `condition` is the unfiltered
    list. Not worth showing for a list that fits on one page, unless a filter is on."""
    from fedisport.web.feed import PAGE_SIZE

    first, n = (
        await db.execute(
            select(func.min(Activity.start_time), func.count(Activity.id)).where(condition)
        )
    ).one()
    if first is None or (n <= PAGE_SIZE and not f.active()):
        return None
    now = datetime.now(UTC)
    oldest = min(first.year, f.month[0]) if f.month else first.year
    hidden = []
    if f.sport:
        hidden.append(("sport", f.sport))
    if f.near:
        hidden.append(("near", f"{f.near.lat},{f.near.lon}"))
    only_month = f.month and not (f.q or f.near)
    return {
        "base": base,
        "hidden": hidden,
        "q": f.q,
        "years": list(range(now.year, oldest - 1, -1)),
        "months": list(enumerate(MONTH_NAMES, start=1)),
        "year": f.month[0] if f.month else None,
        "mon": f.month[1] if f.month else None,
        "near": f.near,
        "radii": NEAR_RADII,
        "any_place": f.url(base, near=None) if f.near else None,
        "latest": base if f.active() else None,
        "empty": (
            f"Nothing in {datetime(*f.month, 1).strftime('%B %Y')} or before it."
            if only_month
            else "Nothing matches."
        ),
    }


async def sport_chips(db: AsyncSession, condition, f: Filters, base: str) -> list[dict]:
    """Chips for the sports in this list, most used first, "All" leading. The counts
    follow the other filters (a search, a month, a spot): what each chip would show."""
    rows = (
        await db.execute(
            select(Activity.sport, func.count(Activity.id))
            .where(condition)
            .group_by(Activity.sport)
            .order_by(func.count(Activity.id).desc(), Activity.sport)
        )
    ).all()
    if len(rows) < 2 and not f.sport:
        return []
    chips = [
        {
            "label": "All",
            "n": sum(n for _, n in rows),
            "url": f.url(base, sport=None),
            "active": not f.sport,
        }
    ]
    for key, n in rows:
        chips.append(
            {
                "label": sports.get(key).label,
                "n": n,
                "url": f.url(base, sport=key),
                "active": key == f.sport,
            }
        )
    return chips
