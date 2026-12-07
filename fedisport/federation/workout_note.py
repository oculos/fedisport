"""The public face of a workout on the fediverse: a plain `Note`.

Every server that receives this object can read all of it, so it carries only what
is already visible to a human reader: the headline numbers, a caption and a PNG map.
Never pass coordinates, streams or file references into this module.
Rich detail for other Fedisport instances lives behind `fedisport:detail`, which is
served only on an authorized signed fetch.
"""

from dataclasses import dataclass
from datetime import datetime
from html import escape

import nh3

from fedisport.domain import format as fmt

AS_PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
FEDISPORT_NS = "https://fedisport.no/ns#"

CONTEXT = [
    "https://www.w3.org/ns/activitystreams",
    {
        "fedisport": FEDISPORT_NS,
        "workout": "fedisport:workout",
        "detail": {"@id": "fedisport:detail", "@type": "@id"},
        "sport": "fedisport:sport",
        "distance": "fedisport:distance",
        "movingTime": "fedisport:movingTime",
        "elapsedTime": "fedisport:elapsedTime",
        "elevationGain": "fedisport:elevationGain",
        "commentPolicy": "fedisport:commentPolicy",
    },
]


@dataclass(frozen=True)
class WorkoutPublic:
    """Exactly the fields allowed to leave the instance."""

    note_id: str
    page_url: str | None  # None: the page isn't open to strangers, so no link
    actor_id: str
    followers_id: str
    detail_id: str
    published: datetime
    sport: str
    distance_m: float
    moving_s: float
    elapsed_s: float
    elevation_gain_m: float
    caption: str | None = None
    map_png_url: str | None = None
    map_alt: str | None = None
    title: str | None = None
    # (url, alt, width, height) of the owner's photos, after the map
    photos: tuple[tuple[str, str | None, int, int], ...] = ()
    start_time: datetime | None = None
    utc_offset_min: int | None = None
    comment_policy: str | None = None  # everyone, followers or nobody
    replies_id: str | None = None
    likes_id: str | None = None
    updated: datetime | None = None  # the last change sent out: Mastodon needs it


def build_note(w: WorkoutPublic, visibility: str) -> dict:
    if visibility == "public":
        to, cc = [AS_PUBLIC], [w.followers_id]
    elif visibility == "followers":
        to, cc = [w.followers_id], []
    else:
        raise ValueError("private workouts are never federated")

    headline = fmt.headline(w.sport, w.distance_m, w.moving_s)
    caption = nh3.clean(w.caption, tags=set()) if w.caption else ""
    if w.title:
        content = f"<p><strong>{escape(w.title)}</strong><br>{escape(headline)}</p>"
    else:
        content = f"<p><strong>{escape(headline)}</strong></p>"
    if caption:
        content += f"<p>{escape(caption)}</p>"
    if w.page_url:  # a link only where it opens: Mastodon fetches it for a preview card
        content += f'<p><a href="{escape(w.page_url)}">{escape(w.page_url)}</a></p>'

    note: dict = {
        "@context": CONTEXT,
        "id": w.note_id,
        "type": "Note",
        "attributedTo": w.actor_id,
        "published": w.published.isoformat().replace("+00:00", "Z"),
        "to": to,
        "cc": cc,
        "url": w.page_url or w.note_id,
        "summary": None,
        "content": content,
        "attachment": [],
        "workout": {
            "type": "fedisport:WorkoutSummary",
            "sport": w.sport,
            "distance": round(w.distance_m, 1),
            "movingTime": round(w.moving_s),
            "elapsedTime": round(w.elapsed_s),
            "elevationGain": round(w.elevation_gain_m),
            "detail": w.detail_id,
        },
    }
    for url, alt, width, height in w.photos:
        note["attachment"].append(
            {
                "type": "Image",
                "mediaType": "image/webp",
                "url": url,
                "name": alt or "",
                "width": width,
                "height": height,
            }
        )
    if w.title:
        note["workout"]["name"] = w.title
    if w.start_time:
        note["workout"]["startTime"] = w.start_time.isoformat().replace("+00:00", "Z")
    if w.utc_offset_min is not None:
        note["workout"]["utcOffset"] = w.utc_offset_min
    if caption:
        note["workout"]["caption"] = caption
    if w.comment_policy:
        note["workout"]["commentPolicy"] = w.comment_policy
    if w.replies_id:
        note["replies"] = w.replies_id
    if w.likes_id:
        note["likes"] = w.likes_id
    if w.updated:  # without it Mastodon takes an Update for a poll refresh, and drops it
        note["updated"] = w.updated.isoformat().replace("+00:00", "Z")
    if w.map_png_url:
        note["attachment"].append(
            {
                "type": "Image",
                "mediaType": "image/png",
                "url": w.map_png_url,
                "name": w.map_alt or f"Map of a {headline}",
            }
        )
    return note
