"""Terms of use and the privacy notice (GDPR), and consent to them.

Each server has one document, versioned. Until its admin writes their own, it's the
draft below, written from what Fedisport actually does; the operator still has to fill
in who they are ([brackets]). People agree at signup, and again whenever the text
changes. Heart rate is health data (GDPR art. 9): it needs its own explicit consent,
and without it heart rate is never stored.
"""

import re
from datetime import UTC, datetime

from markupsafe import Markup, escape
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.db.models import Activity, InstanceSettings, User

PLACEHOLDER = re.compile(r"\[[A-Z][^\]]*\]")

DEFAULT = """\
These are the terms for using {name} ({domain}), and how it handles your personal data. \
They're written to follow the EU General Data Protection Regulation (GDPR).

## Who is responsible

{name} is run by [OPERATOR: your name or organisation, and postal address], the data \
controller. Contact: {contact}.

## What we store, and why

- **Your account:** your handle, display name and profile picture, and the email address \
and password you sign in with (kept by the sign-in service; the password only as a \
one-way hash). Needed to give you an account (GDPR art. 6(1)(b), a contract with you).
- **Your activities:** the files you upload or import, and what's worked out from them: \
GPS routes, times, distance, pace, elevation, cadence and power, plus titles, notes and \
photos you add. Photos are stored with their location and camera details removed. \
Needed to keep your training log (art. 6(1)(b)).
- **Heart rate**, only if you say yes to it separately. Heart rate is health data \
(art. 9), so it's stored only with your explicit consent (art. 9(2)(a)). Without it, \
heart rate is dropped from every file before anything is saved. You can withdraw it at \
any time in Settings, and the heart rate already stored is deleted.
- **What you do with others:** who you follow and who follows you, likes and comments. \
Needed for those features to work (art. 6(1)(b)).
- **A Garmin Connect key**, only if you connect Garmin, kept encrypted and used only to \
read your own activities.
- **Technical data:** a session cookie that keeps you signed in (strictly necessary, so \
there's no cookie banner), and IP addresses in server logs, kept for a short time to \
keep the service secure (art. 6(1)(f), a legitimate interest).

We don't sell your data, show ads, or profile you.

## What leaves this server

{name} is part of the fediverse. When you share an activity with followers or the \
public, a post with its summary, a map with the start and end hidden around your \
private places, and your photos is sent to the servers of your followers, which may be \
outside the EU/EEA. That's at your request (art. 49(1)(b)). Comments and likes you make \
on others' posts go to their servers too. Heart rate, raw GPS tracks and your original \
files never leave this server.

If you turn on notifications on a device, each one (who did what, and on which activity) \
goes through that device maker's push service (Apple, Google, Mozilla or Microsoft), \
encrypted so that the service can't read it. That's at your request, and stops when you \
turn them off (art. 6(1)(b)).

When you delete something, a request to delete it is sent to those servers, but we \
can't guarantee that they do.

Others who process data for us: [HOSTING: who hosts the server, and where] and \
[EMAIL: who sends the email, if any].

## How long we keep it

Until you delete it, or your account. Deleted data stays in encrypted backups until \
they're replaced, at most 12 months.

## Your rights

You can see and download everything (Settings → Your data → Export), correct it, delete \
any of it or your whole account (Settings → Delete my account), and withdraw consent at \
any time (art. 15–22, art. 7(3)). Ask {contact} for anything else. You may also \
complain to your data protection authority (in Norway, Datatilsynet).

You need to be old enough to agree to this yourself where you live (13 in Norway, 16 in \
much of the EU).

## Using {name}

- Follow this server's rules (see /about), and post only what you have the right to \
share.
- The admins may remove content or suspend accounts that break the rules, and may \
change these terms; when they do, you're asked to agree again.
- {name} is run without a guarantee of availability. Keep your own copies of what \
matters to you; the export is there for that.
"""


def default_terms(site: InstanceSettings, domain: str) -> str:
    return DEFAULT.format(
        name=site.name or "Fedisport",
        domain=domain,
        contact=site.contact_email or "[CONTACT: an email address for privacy questions]",
    )


def current(site: InstanceSettings, domain: str) -> str:
    return site.terms or default_terms(site, domain)


def needs_consent(user: User, site: InstanceSettings) -> bool:
    return (
        user.terms_version is None
        or user.terms_version < site.terms_version
        or (user.hr_consent is None)
    )


def placeholders(body: str) -> list[str]:
    """What the operator still has to fill in, e.g. [OPERATOR: …]."""
    return PLACEHOLDER.findall(body)


def render(body: str) -> Markup:
    """A small, safe subset: '## ' headings, '- ' lists, **bold**, paragraphs."""

    def inline(s: str) -> str:
        out = str(escape(s))
        return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", out)

    html, para, items = [], [], []

    def flush():
        if para:
            html.append(f"<p>{inline(' '.join(para))}</p>")
            para.clear()
        if items:
            html.append("<ul>" + "".join(f"<li>{inline(i)}</li>" for i in items) + "</ul>")
            items.clear()

    for raw in body.replace("\\\n", " ").splitlines():
        line = raw.strip()
        if not line:
            flush()
        elif line.startswith("## "):
            flush()
            html.append(f"<h2>{inline(line[3:])}</h2>")
        elif line.startswith("- "):
            if para:
                flush()
            items.append(line[2:])
        elif items:  # a list item running onto the next line
            items[-1] += " " + line
        else:
            para.append(line)
    flush()
    return Markup("\n".join(html))  # noqa: S704 (every piece was escaped above)


async def agree(db: AsyncSession, user: User, site: InstanceSettings, hr: bool) -> None:
    """They agreed to the current terms, and said yes or no to heart rate."""
    user.terms_version, user.terms_accepted_at = site.terms_version, datetime.now(UTC)
    await set_hr_consent(db, user, hr)


async def set_hr_consent(db: AsyncSession, user: User, hr: bool) -> None:
    """No (or no longer): the heart rate already stored is deleted, everywhere."""
    user.hr_consent = hr
    if not hr:
        await strip_heart_rate(db, user.id)


async def strip_heart_rate(db: AsyncSession, user_id: int) -> None:
    await db.execute(
        update(Activity).where(Activity.user_id == user_id).values(avg_hr=None, max_hr=None)
    )
    # chart data and laps keep their shape, without the heart-rate fields
    await db.execute(
        text(
            "UPDATE activities SET streams = streams - 'hr' WHERE user_id = :u AND streams ? 'hr'"
        ),
        {"u": user_id},
    )
    await db.execute(
        text(
            "UPDATE activities SET laps = ("
            "  SELECT coalesce(jsonb_agg(l - 'hr' - 'max_hr' - 'avg_hr'), '[]'::jsonb)"
            "  FROM jsonb_array_elements(laps) l)"
            " WHERE user_id = :u AND jsonb_typeof(laps) = 'array'"
        ),
        {"u": user_id},
    )
    await db.flush()


def drop_heart_rate(samples, laps) -> None:
    """At ingest, for someone without heart-rate consent: gone before anything is
    worked out or stored (the summary is computed from the samples afterwards)."""
    for s in samples:
        s.hr = None
    for lap in laps or []:
        lap.avg_hr = None
        lap.max_hr = None
