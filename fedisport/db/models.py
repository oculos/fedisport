"""Database schema. Enumerations are TEXT + CHECK (cheap to evolve, unlike PG enums).

Federation tables (actors, follows, inbox, deliveries, comments, likes) arrive with
their own migrations in M2/M3.
"""

from datetime import date, datetime

from geoalchemy2 import Geometry
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Computed,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy import true as sa_true
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.asyncio import AsyncAttrs
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(AsyncAttrs, DeclarativeBase):
    pass


def _check(column: str, values: tuple[str, ...]) -> CheckConstraint:
    allowed = ", ".join(f"'{v}'" for v in values)
    return CheckConstraint(f"{column} IN ({allowed})", name=f"{column}_valid")


PROFILE_MODES = ("open", "approval", "private")
VISIBILITIES = ("public", "followers", "private")
COMMENT_POLICIES = ("everyone", "followers", "nobody")
# what an activity shows others (here and on other servers): the owner always sees both
SHARES = ("both", "map", "photos")
GEAR_TYPES = ("shoes", "bike", "skis", "other")
SPORTS = (
    "run", "ride", "swim", "walk", "hike", "ski", "alpine_ski", "strength", "yoga", "other"
)  # fmt: skip


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("oidc_issuer", "oidc_subject", name="users_oidc_identity"),
        _check("profile_mode", PROFILE_MODES),
        _check("theme", ("auto", "light", "dark")),
        CheckConstraint("privacy_trim_m BETWEEN 0 AND 2000", name="privacy_trim_range"),
        _check("map_audience", ("everyone", "server", "owner")),
        CheckConstraint("username ~ '^[a-z0-9_]{1,30}$'", name="username_format"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # (issuer, subject) and not subject alone: switching providers is then a re-link
    oidc_issuer: Mapped[str] = mapped_column(Text)
    oidc_subject: Mapped[str] = mapped_column(Text)
    username: Mapped[str] = mapped_column(String(30), unique=True)  # permanent fediverse handle
    display_name: Mapped[str] = mapped_column(Text)
    summary: Mapped[str | None] = mapped_column(Text)
    profile_mode: Mapped[str] = mapped_column(Text, default="approval")
    is_admin: Mapped[bool] = mapped_column(default=False)
    theme: Mapped[str] = mapped_column(Text, default="auto", server_default="auto")
    # which notifications go to their devices, by category (domain/webpush.py CATEGORIES);
    # a category not in it has its default
    push_prefs: Mapped[dict | None] = mapped_column(JSONB)
    timezone: Mapped[str] = mapped_column(Text, default="UTC", server_default="UTC")
    # "hide the first and last N metres of every activity", on top of privacy zones
    privacy_trim_m: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    # profile picture: an encrypted 400×400 WebP in storage; the version busts caches
    avatar_key: Mapped[str | None] = mapped_column(Text)
    avatar_version: Mapped[int] = mapped_column(default=0, server_default="0")
    public_key_pem: Mapped[str] = mapped_column(Text)
    encrypted_private_key: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # set by an admin: can't sign in, and their profile and activities vanish for others
    suspended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rules_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # the terms and privacy notice they agreed to (instance_settings.terms_version)
    terms_version: Mapped[int | None] = mapped_column()
    terms_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # heart rate is health data (GDPR art. 9): kept only with explicit consent. None: not
    # asked yet (accounts from before consent existed), asked at their next visit
    hr_consent: Mapped[bool | None] = mapped_column()
    # who sees the maps (route, map picture, place name) of their activities, within
    # what each activity's visibility allows: "everyone" (here and on other servers),
    # "server" (people here only: other servers get the numbers, splits and photos) or
    # "owner" (nobody else, anywhere). See domain/social.py shows_map / federates_map.
    map_audience: Mapped[str] = mapped_column(Text, default="everyone", server_default="everyone")
    # show the recorded temperature on their activities: a bike computer's reads the air,
    # a watch's mostly the wrist; the owner knows which they have
    show_temperature: Mapped[bool] = mapped_column(default=True, server_default="true")
    # years whose review anyone may see as their followers do (never "only me" ones)
    public_years: Mapped[list[int]] = mapped_column(
        ARRAY(SmallInteger), default=list, server_default="{}"
    )
    # in every session cookie; "Sign out everywhere" bumps it, and older sessions end
    session_epoch: Mapped[int] = mapped_column(default=0, server_default="0")

    @property
    def federate_map(self) -> bool:
        return self.map_audience == "everyone"

    # account moves (ActivityPub Move): accounts elsewhere that are also this person,
    # and where this one has moved to (its followers were told)
    also_known_as: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    moved_to: Mapped[str | None] = mapped_column(Text)
    moved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    activities: Mapped[list["Activity"]] = relationship(back_populates="user")


class Invite(Base):
    __tablename__ = "invites"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    code_hash: Mapped[str] = mapped_column(Text, unique=True)  # sha256 of the code; never the code
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    used_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    note: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # with an identity-provider integration: the account made for the friend
    handle: Mapped[str | None] = mapped_column(Text)
    email: Mapped[str | None] = mapped_column(Text)
    idp_subject: Mapped[str | None] = mapped_column(Text)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Import(Base):
    """A bulk import (a Strava archive). Progress is derived from its source files."""

    __tablename__ = "imports"
    __table_args__ = (
        _check("status", ("pending", "running", "done", "failed", "cancelled")),
        _check("visibility", VISIBILITIES),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(Text, default="strava")
    filename: Mapped[str] = mapped_column(Text)
    archive_path: Mapped[str | None] = mapped_column(Text)  # deleted once unpacked
    visibility: Mapped[str] = mapped_column(Text, default="followers")
    status: Mapped[str] = mapped_column(Text, default="pending")
    error: Mapped[str | None] = mapped_column(Text)
    totals: Mapped[dict] = mapped_column(JSONB, default=dict)  # rows, manual, gear, skipped…
    # written during unpacking (separate commits), so progress shows before it finishes
    unpacked: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    rows_total: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SourceFile(Base):
    """An uploaded original. The row is the source of truth for the ingest queue:
    a periodic sweep re-queues anything still `pending`."""

    __tablename__ = "source_files"
    __table_args__ = (
        UniqueConstraint("user_id", "sha256", name="source_files_dedupe"),
        _check("status", ("pending", "parsed", "failed", "skipped")),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    sha256: Mapped[str] = mapped_column(String(64))
    filename: Mapped[str] = mapped_column(Text)
    size_bytes: Mapped[int] = mapped_column(Integer)
    storage_key: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, default="pending")
    error: Mapped[str | None] = mapped_column(Text)  # user-safe message
    import_id: Mapped[int | None] = mapped_column(
        ForeignKey("imports.id", ondelete="SET NULL"), index=True
    )
    # what the import source knew: title, notes, gear names, visibility (Strava CSV)
    import_meta: Mapped[dict | None] = mapped_column(JSONB)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # for ETA
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # note read
    uploaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Activity(Base):
    __tablename__ = "activities"
    __table_args__ = (
        _check("source", ("file", "manual")),
        _check("sport", SPORTS),
        _check("visibility", VISIBILITIES),
        _check("comment_policy", COMMENT_POLICIES),
        _check("shares", SHARES),
        CheckConstraint("effort IS NULL OR effort BETWEEN 1 AND 10", name="effort_range"),
        CheckConstraint(
            "(source = 'file') = (source_file_id IS NOT NULL)", name="source_consistent"
        ),
        Index("activities_user_start", "user_id", "start_time"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    source: Mapped[str] = mapped_column(Text)
    source_file_id: Mapped[int | None] = mapped_column(
        ForeignKey("source_files.id", ondelete="SET NULL"), unique=True
    )

    sport: Mapped[str] = mapped_column(Text)
    indoor: Mapped[bool] = mapped_column(default=False)
    title: Mapped[str] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    effort: Mapped[int | None] = mapped_column(SmallInteger)
    # e.g. "Oslo, Norway": from reverse geocoding (town level) or typed by the user
    location_name: Mapped[str | None] = mapped_column(Text)
    location_source: Mapped[str | None] = mapped_column(Text)  # "geocoded" | "manual"

    start_time: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    elapsed_s: Mapped[float] = mapped_column(Float)
    moving_s: Mapped[float] = mapped_column(Float)
    timer_s: Mapped[float | None] = mapped_column(Float)
    utc_offset_min: Mapped[int | None] = mapped_column(SmallInteger)  # NULL: use user's timezone
    distance_m: Mapped[float | None] = mapped_column(Float)  # NULL for strength, yoga…
    elevation_gain_m: Mapped[float | None] = mapped_column(Float)
    elevation_loss_m: Mapped[float | None] = mapped_column(Float)
    avg_hr: Mapped[float | None] = mapped_column(Float)
    max_hr: Mapped[int | None] = mapped_column(SmallInteger)
    avg_power: Mapped[float | None] = mapped_column(Float)
    totals_source: Mapped[str] = mapped_column(Text, default="computed")  # computed|device|manual

    # Full-resolution route, kept so segments can be matched retroactively later.
    # Never served raw: pages and federation use route_public (privacy-trimmed).
    # M = seconds since the start: speed and distance can be derived for any piece
    route = mapped_column(Geometry("LINESTRINGM", srid=4326, spatial_index=True), nullable=True)
    route_public = mapped_column(
        Geometry("LINESTRINGM", srid=4326, spatial_index=False), nullable=True
    )
    # computed by Postgres when a route is saved: privacy suggestions read these small
    # points instead of every full route (owner-only data, never shown to others)
    start_point = mapped_column(
        Geometry("POINT", srid=4326, spatial_index=False),
        Computed("ST_Force2D(ST_StartPoint(route))", persisted=True),
    )
    end_point = mapped_column(
        Geometry("POINT", srid=4326, spatial_index=False),
        Computed("ST_Force2D(ST_EndPoint(route))", persisted=True),
    )
    streams: Mapped[dict | None] = mapped_column(JSONB)  # downsampled, for charts
    # what followers' servers currently hold (federation/notes.py); NULL: nothing sent
    federated_visibility: Mapped[str | None] = mapped_column(Text)
    federated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # when other servers were last sent a change to it: the Note's `updated`, without
    # which Mastodon ignores an edit
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    splits: Mapped[list | None] = mapped_column(JSONB)
    # the device's laps (domain/laps.py); NULL = not read from the original yet
    laps: Mapped[list | None] = mapped_column(JSONB)
    extra: Mapped[dict] = mapped_column(JSONB, default=dict)  # sport-specific manual fields
    # the owner's "doesn't count for records" switch (GPS drift on a track, a car ride left
    # running): bests are picked at read time, so flipping it takes effect at once
    counts_for_records: Mapped[bool] = mapped_column(default=True, server_default=sa_true())

    visibility: Mapped[str] = mapped_column(Text, default="followers")
    comment_policy: Mapped[str] = mapped_column(Text, default="followers")
    # "map": the photos stay with the owner; "photos": the route and map pictures do
    shares: Mapped[str] = mapped_column(Text, default="both", server_default="both")
    ap_id: Mapped[str | None] = mapped_column(Text, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    user: Mapped[User] = relationship(back_populates="activities")
    gear: Mapped[list["Gear"]] = relationship(
        secondary="activity_gear", back_populates="activities"
    )


class Gear(Base):
    __tablename__ = "gear"
    __table_args__ = (
        _check("type", GEAR_TYPES),
        CheckConstraint(
            "retired_on IS NULL OR retired_on >= started_on", name="retired_after_start"
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    type: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(Text)
    started_on: Mapped[date] = mapped_column(Date, server_default=func.current_date())
    retired_on: Mapped[date | None] = mapped_column(Date)
    initial_distance_m: Mapped[float] = mapped_column(Float, default=0.0)
    alert_distance_m: Mapped[float | None] = mapped_column(Float)
    default_for_sports: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    activities: Mapped[list[Activity]] = relationship(
        secondary="activity_gear", back_populates="gear"
    )


class ActivityGear(Base):
    __tablename__ = "activity_gear"

    activity_id: Mapped[int] = mapped_column(
        ForeignKey("activities.id", ondelete="CASCADE"), primary_key=True
    )
    gear_id: Mapped[int] = mapped_column(
        ForeignKey("gear.id", ondelete="CASCADE"), primary_key=True, index=True
    )


class ActivityPhoto(Base):
    """A photo on an activity, stored re-encoded (pixels only: no EXIF, no GPS).
    Served through the app with the activity's own visibility rules, never as a public file."""

    __tablename__ = "activity_photos"
    __table_args__ = (UniqueConstraint("activity_id", "sha256", name="activity_photos_dedupe"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    activity_id: Mapped[int] = mapped_column(
        ForeignKey("activities.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    sha256: Mapped[str] = mapped_column(String(64))  # of the original upload, for dedupe
    display_key: Mapped[str] = mapped_column(Text)  # ≤1600 px WebP
    thumb_key: Mapped[str] = mapped_column(Text)  # 400 px square WebP
    width: Mapped[int] = mapped_column(Integer)
    height: Mapped[int] = mapped_column(Integer)
    alt: Mapped[str | None] = mapped_column(Text)
    position: Mapped[int] = mapped_column(SmallInteger, default=0)
    taken_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # ordering only
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ActivityAnalysis(Base):
    """Which version of which analyzer has run on an activity (domain/analysis). A missing
    or older row means the background job still has to (re)compute it."""

    __tablename__ = "activity_analysis"

    activity_id: Mapped[int] = mapped_column(
        ForeignKey("activities.id", ondelete="CASCADE"), primary_key=True
    )
    analyzer: Mapped[str] = mapped_column(Text, primary_key=True)
    version: Mapped[int] = mapped_column(Integer)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ActivityMetric(Base):
    """One derived number for one activity, e.g. best_5000 = 1184.2 s. Read through the
    same visibility condition as the activities themselves."""

    __tablename__ = "activity_metrics"
    __table_args__ = (Index("activity_metrics_key", "analyzer", "key", "value"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    activity_id: Mapped[int] = mapped_column(
        ForeignKey("activities.id", ondelete="CASCADE"), index=True
    )
    analyzer: Mapped[str] = mapped_column(Text)
    key: Mapped[str] = mapped_column(Text)
    value: Mapped[float] = mapped_column(Float)
    detail: Mapped[dict] = mapped_column(JSONB, default=dict)


class MapRegion(Base):
    """A 0.5° × 0.5° cell of basemap tiles cut from the planet, fetched on demand."""

    __tablename__ = "map_regions"
    __table_args__ = (_check("status", ("pending", "fetching", "ready", "failed", "skipped")),)

    cell: Mapped[str] = mapped_column(String(16), primary_key=True)  # south-west corner "59.5,10.5"
    status: Mapped[str] = mapped_column(Text, default="pending")
    path: Mapped[str | None] = mapped_column(Text)
    bytes: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    build: Mapped[str | None] = mapped_column(Text)  # which planet build it was cut from
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class GeocodeCache(Base):
    """Reverse-geocoding answers per ~1 km grid cell, so each place is looked up once."""

    __tablename__ = "geocode_cache"

    cell: Mapped[str] = mapped_column(String(32), primary_key=True)  # "59.90,10.75@en"
    label: Mapped[str | None] = mapped_column(Text)  # None: looked up, nothing usable
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PrivacyZone(Base):
    __tablename__ = "privacy_zones"
    __table_args__ = (CheckConstraint("radius_m BETWEEN 100 AND 2000", name="radius_range"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    label: Mapped[str] = mapped_column(Text, default="Home")
    center = mapped_column(Geometry("POINT", srid=4326, spatial_index=False), nullable=False)
    radius_m: Mapped[float] = mapped_column(Float)
    extra_trim_m: Mapped[float] = mapped_column(Float)  # random, chosen once at creation
    # False = a known place left visible on purpose (e.g. an old workplace): routes aren't
    # cut there, but it isn't suggested again, and it can be switched to hidden any time
    hidden: Mapped[bool] = mapped_column(default=True, server_default="true")


FOLLOW_STATES = ("pending", "accepted")


class Actor(Base):
    """Someone who can follow or be followed: a local user now, other servers' accounts
    once federation arrives (M3), so follows never need migrating."""

    __tablename__ = "actors"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), unique=True
    )  # NULL: a remote actor
    uri: Mapped[str] = mapped_column(Text, unique=True)
    inbox: Mapped[str] = mapped_column(Text)
    shared_inbox: Mapped[str | None] = mapped_column(Text)
    username: Mapped[str] = mapped_column(Text)
    domain: Mapped[str] = mapped_column(Text)
    display_name: Mapped[str | None] = mapped_column(Text)
    public_key_pem: Mapped[str | None] = mapped_column(Text)  # remote actors' (ours: users)
    software: Mapped[str | None] = mapped_column(Text)  # from NodeInfo
    is_fedisport: Mapped[bool] = mapped_column(default=False)
    data: Mapped[dict | None] = mapped_column(JSONB)  # the fetched actor document
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outbox_fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # someone elsewhere an admin cut off (domain/reports.py): what they send is dropped
    suspended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    @property
    def remote_avatar(self) -> str | None:
        """Someone elsewhere's picture, through our proxy (web/remote.py), so their
        server never sees who's looking. None for people here, or without one."""
        if self.user_id is not None:
            return None
        icon = (self.data or {}).get("icon")
        if isinstance(icon, list):
            icon = icon[0] if icon else None
        if isinstance(icon, dict):
            icon = icon.get("url")
        return f"/actors/{self.id}/avatar" if isinstance(icon, str) and icon else None


class Follow(Base):
    __tablename__ = "follows"
    __table_args__ = (
        UniqueConstraint("follower_id", "followed_id", name="follows_once"),
        CheckConstraint("follower_id <> followed_id", name="follows_not_self"),
        _check("state", FOLLOW_STATES),
        Index("follows_followed_state", "followed_id", "state"),
        Index("follows_follower", "follower_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    follower_id: Mapped[int] = mapped_column(ForeignKey("actors.id", ondelete="CASCADE"))
    followed_id: Mapped[int] = mapped_column(ForeignKey("actors.id", ondelete="CASCADE"))
    state: Mapped[str] = mapped_column(Text, default="pending")
    ap_id: Mapped[str | None] = mapped_column(Text, unique=True)  # the Follow activity (M3)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


NOTIFICATION_KINDS = (
    "follow",
    "follow_accepted",
    "like",
    "comment",
    "reply",
    "comment_like",
    "garmin_key",  # Garmin refused the key: expired or revoked
    "moved",  # someone they followed moved, and the follow went along
    "report",  # for admins: a new report (Admin → Reports)
    "connector",  # a connected service paused or ended their link
    "follow_request",  # someone asked to follow them (their profile needs approval)
    "activity",  # someone they follow has a new activity (only if they asked for these)
    "own_activity",  # a connected service sent in a new activity of theirs
)


class Like(Base):
    __tablename__ = "likes"
    __table_args__ = (UniqueConstraint("activity_id", "actor_id", name="likes_once"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    activity_id: Mapped[int] = mapped_column(ForeignKey("activities.id", ondelete="CASCADE"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("actors.id", ondelete="CASCADE"))
    ap_id: Mapped[str | None] = mapped_column(Text, unique=True)  # the Like activity (M3)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Boost(Base):
    """Someone elsewhere boosted (Announced) an activity: an edit or a deletion goes to
    their server too, as Mastodon does for reblogs."""

    __tablename__ = "boosts"
    __table_args__ = (UniqueConstraint("activity_id", "actor_id", name="boosts_once"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    activity_id: Mapped[int] = mapped_column(ForeignKey("activities.id", ondelete="CASCADE"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("actors.id", ondelete="CASCADE"))
    ap_id: Mapped[str | None] = mapped_column(Text, unique=True)  # the Announce activity
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Comment(Base):
    """A reply to an activity, or to another comment on it (in_reply_to). Removing one
    keeps the row with deleted_at set, so the replies under it still make sense."""

    __tablename__ = "comments"
    __table_args__ = (Index("comments_activity_time", "activity_id", "created_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    activity_id: Mapped[int] = mapped_column(ForeignKey("activities.id", ondelete="CASCADE"))
    author_id: Mapped[int] = mapped_column(ForeignKey("actors.id", ondelete="CASCADE"))
    in_reply_to_id: Mapped[int | None] = mapped_column(
        ForeignKey("comments.id", ondelete="SET NULL")
    )
    body: Mapped[str] = mapped_column(Text)  # plain text; remote HTML gets sanitized (M4)
    ap_id: Mapped[str | None] = mapped_column(Text, unique=True)
    # None: public (or unlisted). Otherwise the replier addressed only these actors and
    # followers collections, and only they (and the activity's owner, who oversees the
    # thread) see it; never in /replies.
    audience: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CommentLike(Base):
    """A like of a comment, by someone here or elsewhere (ap_id: the Like activity, when
    it came from or went to another server)."""

    __tablename__ = "comment_likes"
    __table_args__ = (UniqueConstraint("comment_id", "actor_id", name="comment_likes_once"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    comment_id: Mapped[int] = mapped_column(ForeignKey("comments.id", ondelete="CASCADE"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("actors.id", ondelete="CASCADE"))
    ap_id: Mapped[str | None] = mapped_column(Text, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (
        _check("kind", NOTIFICATION_KINDS),
        Index("notifications_user_unread", "user_id", "read_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))  # for whom
    kind: Mapped[str] = mapped_column(Text)
    actor_id: Mapped[int] = mapped_column(ForeignKey("actors.id", ondelete="CASCADE"))  # by whom
    activity_id: Mapped[int | None] = mapped_column(ForeignKey("activities.id", ondelete="CASCADE"))
    remote_activity_id: Mapped[int | None] = mapped_column(
        ForeignKey("remote_activities.id", ondelete="CASCADE")
    )  # for something on a workout elsewhere (a like of your comment there)
    comment_id: Mapped[int | None] = mapped_column(ForeignKey("comments.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # sent to their devices (domain/webpush.py); None: not yet, or they have none
    pushed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PushSubscription(Base):
    """A browser or home-screen app that may show this person's notifications: its push
    service address and keys (domain/webpush.py)."""

    __tablename__ = "push_subscriptions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    endpoint: Mapped[str] = mapped_column(Text, unique=True)
    p256dh: Mapped[str] = mapped_column(Text)
    auth: Mapped[str] = mapped_column(Text)
    failures: Mapped[int] = mapped_column(default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


SIGNUP_MODES = ("invite", "closed")


class InstanceSettings(Base):
    """One row (id = 1): what an admin can change about this server."""

    __tablename__ = "instance_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="single_row"),
        _check("signups", SIGNUP_MODES),
        _check("default_profile_mode", PROFILE_MODES),
    )

    id: Mapped[int] = mapped_column(primary_key=True, default=1)
    name: Mapped[str] = mapped_column(Text, default="Fedisport")
    description: Mapped[str | None] = mapped_column(Text)  # a line, under the name
    about: Mapped[str | None] = mapped_column(Text)  # longer, on /about
    contact_email: Mapped[str | None] = mapped_column(Text)
    rules: Mapped[list] = mapped_column(JSONB, default=list)  # short lines, in order
    # terms of use and privacy notice; None: the built-in GDPR-based draft. A change of
    # text bumps the version, and everyone agrees again at their next visit
    terms: Mapped[str | None] = mapped_column(Text)
    terms_version: Mapped[int] = mapped_column(default=1)
    terms_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # "invite": members may invite friends (admins always can); "closed": admins only
    signups: Mapped[str] = mapped_column(Text, default="invite")
    invites_per_user: Mapped[int] = mapped_column(default=5)
    invite_days: Mapped[int] = mapped_column(default=14)
    default_profile_mode: Mapped[str] = mapped_column(Text, default="approval")
    # the domain blocks on /about and /api/v1/instance/domain_blocks: "off", "domains"
    # or "reasons" (with their public comments)
    publish_blocks: Mapped[str] = mapped_column(Text, default="off")
    # the Fedisport network (domain/network.py): the newest release, and this server's
    # membership (secret encrypted; the proof is served only while joining)
    update_latest: Mapped[str | None] = mapped_column(Text)
    update_urgent: Mapped[bool] = mapped_column(default=False, server_default="false")
    update_notes: Mapped[str | None] = mapped_column(Text)
    update_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    hub_state: Mapped[str] = mapped_column(Text, default="none", server_default="none")
    hub_secret: Mapped[str | None] = mapped_column(Text)
    hub_proof: Mapped[str | None] = mapped_column(Text)
    hub_email: Mapped[str | None] = mapped_column(Text)
    hub_listed: Mapped[bool] = mapped_column(default=False, server_default="false")
    # who can join without an invite (domain/signups.py): "invite", "approval", "open"
    registrations: Mapped[str] = mapped_column(Text, default="invite", server_default="invite")
    # 0: Fedisport's own mark; each uploaded logo bumps it (domain/branding.py)
    logo_version: Mapped[int] = mapped_column(default=0)
    # the instance actor's keypair (federation/instance.py), private part encrypted with the KEK
    actor_public_key_pem: Mapped[str | None] = mapped_column(Text)
    actor_private_key: Mapped[str | None] = mapped_column(Text)
    # the Web Push (VAPID) key, P-256 PKCS#8 PEM encrypted with the KEK (domain/webpush.py)
    vapid_private_key: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class DepartedActor(Base):
    """Someone who deleted their account. The handle is never given out again (other
    servers know the address), /users/{name} answers 410 Gone, and the key stays a
    while, to sign the Delete that tells other servers (domain/account.py)."""

    __tablename__ = "departed_actors"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    username: Mapped[str] = mapped_column(Text, unique=True)
    uri: Mapped[str] = mapped_column(Text)
    encrypted_private_key: Mapped[str | None] = mapped_column(Text)  # dropped after 30 days
    deleted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SignupRequest(Base):
    """Someone asked to join a server that approves sign-ups (domain/signups.py)."""

    __tablename__ = "signup_requests"
    __table_args__ = (_check("state", ("pending", "approved", "declined")),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    handle: Mapped[str] = mapped_column(Text)
    email: Mapped[str | None] = mapped_column(Text)  # dropped when declined
    reason: Mapped[str | None] = mapped_column(Text)
    address: Mapped[str | None] = mapped_column(Text)  # a hash of where it came from
    state: Mapped[str] = mapped_column(Text, default="pending")
    invite_id: Mapped[int | None] = mapped_column(ForeignKey("invites.id", ondelete="SET NULL"))
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PersonalBlock(Base):
    """Someone here blocked or muted an account (domain/blocking.py)."""

    __tablename__ = "user_blocks"
    __table_args__ = (
        UniqueConstraint("user_id", "actor_id", name="user_blocks_once"),
        _check("kind", ("block", "mute")),
        Index("user_blocks_actor", "actor_id", "kind"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("actors.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


REPORT_STATES = ("open", "resolved", "dismissed")


class Report(Base):
    """Someone reported an account (domain/reports.py): from here, or from another server
    (a Flag)."""

    __tablename__ = "reports"
    __table_args__ = (
        _check("state", REPORT_STATES),
        _check("source", ("local", "remote")),
        Index("reports_state", "state", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(Text)
    reporter_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    reporter_actor_id: Mapped[int | None] = mapped_column(  # the server that sent a Flag
        ForeignKey("actors.id", ondelete="SET NULL")
    )
    origin_domain: Mapped[str | None] = mapped_column(Text)
    target_actor_id: Mapped[int | None] = mapped_column(
        ForeignKey("actors.id", ondelete="SET NULL")
    )
    target_label: Mapped[str] = mapped_column(Text)  # the handle, kept if the account goes
    reason: Mapped[str | None] = mapped_column(Text)
    items: Mapped[list] = mapped_column(JSONB, default=list)  # [{kind, id, excerpt, url}]
    forward: Mapped[bool] = mapped_column(default=False)
    forwarded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ap_id: Mapped[str | None] = mapped_column(Text, unique=True)  # the Flag's id
    state: Mapped[str] = mapped_column(Text, default="open")
    resolution: Mapped[str | None] = mapped_column(Text)
    resolved_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


BLOCK_SEVERITIES = ("noop", "silence", "suspend")
PUBLISH_BLOCKS = ("off", "domains", "reasons")


class DomainBlock(Base):
    """A server this one limits or cuts off (domain/blocks.py). Covers subdomains."""

    __tablename__ = "domain_blocks"
    __table_args__ = (_check("severity", BLOCK_SEVERITIES),)

    id: Mapped[int] = mapped_column(primary_key=True)
    domain: Mapped[str] = mapped_column(Text, unique=True)
    severity: Mapped[str] = mapped_column(Text)
    reject_media: Mapped[bool] = mapped_column(default=False)
    public_comment: Mapped[str | None] = mapped_column(Text)  # shown when blocks are published
    private_comment: Mapped[str | None] = mapped_column(Text)  # for admins only
    obfuscate: Mapped[bool] = mapped_column(default=False)  # published half-hidden
    # the list it came from; None: made (or last changed) by an admin
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("block_sources.id", ondelete="SET NULL")
    )
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class BlockSource(Base):
    """Another server's public block list (or a list at a URL) this one follows."""

    __tablename__ = "block_sources"
    __table_args__ = (_check("mode", ("review", "auto")),)

    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(Text, unique=True)
    name: Mapped[str] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(Text, default="review")  # auto: applied as it comes
    listed: Mapped[int | None] = mapped_column()  # entries at the last check
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class BlockSuggestion(Base):
    """A block a followed list has that this server doesn't: waiting for an admin, or
    dismissed (remembered, so it isn't asked again unless the list gets stricter)."""

    __tablename__ = "block_suggestions"
    __table_args__ = (
        UniqueConstraint("source_id", "domain"),
        _check("severity", BLOCK_SEVERITIES),
        _check("state", ("pending", "dismissed")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("block_sources.id", ondelete="CASCADE"))
    domain: Mapped[str] = mapped_column(Text)
    severity: Mapped[str] = mapped_column(Text)
    reject_media: Mapped[bool] = mapped_column(default=False)
    public_comment: Mapped[str | None] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text, default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AdminAudit(Base):
    """Every admin action: who, what, to whom, when."""

    __tablename__ = "admin_audit"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    admin_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    action: Mapped[str] = mapped_column(Text)
    target_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    detail: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


EXPORT_STATES = ("pending", "building", "ready", "failed")


class Export(Base):
    """Everything someone has here, as one zip: built in the background, kept
    encrypted, downloadable for a week."""

    __tablename__ = "exports"
    __table_args__ = (_check("status", EXPORT_STATES),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(Text, default="pending")
    storage_key: Mapped[str | None] = mapped_column(Text)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    # what went in: {"activities": 12, "originals": 10, "photos": 3, ...}
    contents: Mapped[dict | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RemoteLike(Base):
    """A like from someone here on a workout from another server. The like itself lives
    on that server; this row is for the button, and so the Undo can name it."""

    __tablename__ = "remote_likes"
    __table_args__ = (UniqueConstraint("remote_activity_id", "user_id", name="remote_likes_once"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    remote_activity_id: Mapped[int] = mapped_column(
        ForeignKey("remote_activities.id", ondelete="CASCADE")
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    ap_id: Mapped[str] = mapped_column(Text, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RemoteComment(Base):
    """A comment from someone here on a workout from another server. Its thread lives
    there; this is so its id resolves, and likes and replies to it reach its author."""

    __tablename__ = "remote_comments"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    remote_activity_id: Mapped[int] = mapped_column(
        ForeignKey("remote_activities.id", ondelete="CASCADE")
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    ap_id: Mapped[str] = mapped_column(Text, unique=True)
    in_reply_to: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RemoteActivity(Base):
    """A workout from someone on another Fedisport server, as their server sent it:
    the headline numbers and the privacy-trimmed route (no streams, no heart rate).
    Shown only to people here who may see it (federation/remote.py)."""

    __tablename__ = "remote_activities"
    __table_args__ = (
        CheckConstraint("visibility IN ('public', 'followers')", name="remote_visibility"),
        Index("remote_activities_actor_start", "actor_id", "start_time"),
        Index("remote_activities_start", "start_time"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    actor_id: Mapped[int] = mapped_column(ForeignKey("actors.id", ondelete="CASCADE"))
    ap_id: Mapped[str] = mapped_column(Text, unique=True)
    url: Mapped[str | None] = mapped_column(Text)
    visibility: Mapped[str] = mapped_column(Text)
    sport: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    caption: Mapped[str | None] = mapped_column(Text)
    start_time: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    utc_offset_min: Mapped[int | None] = mapped_column(SmallInteger)
    distance_m: Mapped[float | None] = mapped_column(Float)
    moving_s: Mapped[float | None] = mapped_column(Float)
    elapsed_s: Mapped[float | None] = mapped_column(Float)
    elevation_gain_m: Mapped[float | None] = mapped_column(Float)
    detail_url: Mapped[str | None] = mapped_column(Text)
    route = mapped_column(Geometry("LINESTRING", srid=4326, spatial_index=False), nullable=True)
    data: Mapped[dict | None] = mapped_column(JSONB)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


GARMIN_STATES = ("new", "matched", "missing", "saving", "saved", "skipped", "failed")


class GarminLink(Base):
    """Someone's Garmin Connect Personal API key (their own data only). The key is
    Fernet-encrypted like the actor keys; so is the 24 h bearer token cached from it."""

    __tablename__ = "garmin_links"
    __table_args__ = (_check("status", ("ok", "rejected")),)

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    encrypted_key: Mapped[str] = mapped_column(Text)
    encrypted_token: Mapped[str | None] = mapped_column(Text)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(Text, default="ok")
    # activities that started after this are "new" (offered for review); older ones
    # are history, compared with the log only when asked
    since: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    surveyed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class GarminActivity(Base):
    """One activity on Garmin, as listed (nothing downloaded until it's saved): new
    ones wait for a title, notes and photos; history is matched against the log."""

    __tablename__ = "garmin_activities"
    __table_args__ = (
        UniqueConstraint("user_id", "garmin_id", name="garmin_activities_once"),
        _check("state", GARMIN_STATES),
        Index("garmin_activities_user_state", "user_id", "state"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    garmin_id: Mapped[int] = mapped_column(BigInteger)
    start_time: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    kind: Mapped[str | None] = mapped_column(Text)  # Garmin's activity type key
    name: Mapped[str | None] = mapped_column(Text)
    distance_m: Mapped[float | None] = mapped_column(Float)
    duration_s: Mapped[float | None] = mapped_column(Float)
    state: Mapped[str] = mapped_column(Text)
    # matched: the activity already in the log; saved: the one made from it
    activity_id: Mapped[int | None] = mapped_column(
        ForeignKey("activities.id", ondelete="SET NULL")
    )
    source_file_id: Mapped[int | None] = mapped_column(
        ForeignKey("source_files.id", ondelete="SET NULL")
    )
    meta: Mapped[dict | None] = mapped_column(JSONB)  # what to save it with
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# --- connectors: services that send activities in (docs/admin/connectors.md) -----------

LINK_STATES = ("pending", "active", "paused", "ended")


class Connector(Base):
    """A service an admin trusts to send activities in for the people who link it, e.g.
    a Garmin bridge. It signs what it sends with the key in its descriptor."""

    __tablename__ = "connectors"

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(Text, unique=True)  # e.g. "garmin": in URLs
    name: Mapped[str] = mapped_column(Text)  # e.g. "Garmin Connect": shown to people
    descriptor_url: Mapped[str] = mapped_column(Text, unique=True)
    key_id: Mapped[str] = mapped_column(Text)
    public_key_pem: Mapped[str] = mapped_column(Text)
    link_url: Mapped[str] = mapped_column(Text)
    unlink_url: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(default=True, server_default=sa_true())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ConnectorLink(Base):
    """One person's link to a connector. The connector knows it only by `token`, never
    by handle; what they chose for new activities travels with it."""

    __tablename__ = "connector_links"
    __table_args__ = (
        _check("state", LINK_STATES),
        _check("visibility", VISIBILITIES),
        _check("shares", SHARES),
        Index(
            "connector_links_one_live",
            "connector_id",
            "user_id",
            unique=True,
            postgresql_where="state <> 'ended'",
        ),  # fmt: skip
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    connector_id: Mapped[int] = mapped_column(ForeignKey("connectors.id", ondelete="CASCADE"))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    token: Mapped[str] = mapped_column(Text, unique=True)
    state: Mapped[str] = mapped_column(Text, default="pending")
    visibility: Mapped[str] = mapped_column(Text, default="followers")
    shares: Mapped[str] = mapped_column(Text, default="both")
    reason: Mapped[str | None] = mapped_column(Text)  # why paused or ended, as told to them
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ConnectorItem(Base):
    """An activity a connector sent, by its id there: the same one twice is one."""

    __tablename__ = "connector_items"
    __table_args__ = (
        UniqueConstraint("connector_id", "user_id", "external_id", name="connector_items_once"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    connector_id: Mapped[int] = mapped_column(ForeignKey("connectors.id", ondelete="CASCADE"))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    external_id: Mapped[str] = mapped_column(Text)
    activity_id: Mapped[int | None] = mapped_column(
        ForeignKey("activities.id", ondelete="SET NULL")
    )
    source_file_id: Mapped[int | None] = mapped_column(
        ForeignKey("source_files.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
