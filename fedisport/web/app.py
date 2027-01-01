import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import extract, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only
from starlette.middleware.sessions import SessionMiddleware

from fedisport.auth import oidc
from fedisport.config import get_settings
from fedisport.db.models import Activity, SourceFile, User
from fedisport.devdata import sample_run
from fedisport.domain import maps, privacy, social
from fedisport.domain.ingest import UploadRejected, _streams, accept_upload
from fedisport.domain.localtime import local_start
from fedisport.domain.photos import photos_for
from fedisport.domain.privacy import parse_linestring_m
from fedisport.federation import notes
from fedisport.ingest.metrics import downsample, summarize
from fedisport.ingest.privacy import PrivacyZone, trim
from fedisport.web import account as account_routes
from fedisport.web import activities as activity_routes
from fedisport.web import admin as admin_routes
from fedisport.web import blocking as blocking_routes
from fedisport.web import blocks as block_routes
from fedisport.web import brand as brand_routes
from fedisport.web import connectors as connector_routes
from fedisport.web import federation as federation_routes
from fedisport.web import garmin as garmin_routes
from fedisport.web import gear as gear_routes
from fedisport.web import imports as import_routes
from fedisport.web import interactions as interaction_routes
from fedisport.web import maps as map_routes
from fedisport.web import moves as move_routes
from fedisport.web import photos as photo_routes
from fedisport.web import picture as picture_routes
from fedisport.web import profile, routeviz
from fedisport.web import push as push_routes
from fedisport.web import remote as remote_routes
from fedisport.web import reports as report_routes
from fedisport.web import search as search_routes
from fedisport.web import settings as settings_routes
from fedisport.web import signup as signup_routes
from fedisport.web import social as social_routes
from fedisport.web import terms as terms_routes
from fedisport.web.common import DB, HERE, render
from fedisport.web.feed import feed_page
from fedisport.web.filters import Filters, filter_bar, sport_chips
from fedisport.web.views import activity_view

log = logging.getLogger(__name__)

ERRORS = {
    400: ("That didn't work", "Something in the request wasn't right. Please try again."),
    401: ("Sign in first", "You need to be signed in for that."),
    403: ("Not allowed", "You can't do that here."),
    404: (
        "Not here",
        "This page doesn't exist, or isn't shared with you. An activity or a "
        "comment may have been deleted, or made private.",
    ),
    405: ("Not like that", "That address doesn't take this kind of request."),
    410: ("Gone", "This was deleted."),
    413: ("Too large", "That file is bigger than this server takes."),
    429: ("Slow down", "Too many requests in a short time. Wait a moment and try again."),
    500: (
        "Something broke",
        "That's our fault, not yours, and it's been noted. Try again in a moment.",
    ),
    503: ("Not available right now", "The server is busy or being updated. Try again soon."),
}
# Starlette's own words for a status: replaced by ours above
GENERIC_DETAILS = {"Not Found", "Forbidden", "Bad Request", "Method Not Allowed",
                   "Unauthorized", "Gone", "Too Many Requests", "Service Unavailable"}  # fmt: skip

CSP = (
    "default-src 'self'; img-src 'self' data: blob:; style-src 'self'; script-src 'self'; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
)


def _app_logging() -> None:
    """Uvicorn sets up only its own loggers; ours (inbox decisions, drop reasons) go
    to stderr at INFO beside its access log."""
    ours = logging.getLogger("fedisport")
    if not ours.handlers:
        h = logging.StreamHandler()
        h.setFormatter(logging.Formatter("%(levelname)s:%(name)s:%(message)s"))
        ours.addHandler(h)
        ours.propagate = False
    ours.setLevel(logging.INFO)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Open the job queue's connection pool so requests can defer jobs."""
    from fedisport.jobs import app as jobs_app

    _app_logging()
    async with jobs_app.open_async():
        yield


class HeadAsGet:
    """HEAD answered wherever GET is: the same status and headers, without the body.
    Link-preview fetchers and link checkers ask HEAD first, and FastAPI's GET routes
    refused it (405)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "HEAD":
            return await self.app(scope, receive, send)

        async def no_body(message):
            if message["type"] == "http.response.body":
                if message.get("more_body"):
                    return  # the rest of a streamed body: dropped too
                message = {"type": "http.response.body", "body": b"", "more_body": False}
            await send(message)

        await self.app({**scope, "method": "GET"}, receive, no_body)


def create_app(with_queue: bool = True) -> FastAPI:
    from fedisport.domain import branding

    try:
        branding.ensure()
    except OSError as exc:  # a read-only or missing upload folder: pages still work
        logging.getLogger(__name__).warning("brand files: %s", exc)
    settings = get_settings()
    app = FastAPI(
        title="Fedisport",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan if with_queue else None,
    )
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret.get_secret_value() or "dev-only-not-secret",
        session_cookie="fedisport_session",
        max_age=14 * 24 * 3600,
        same_site="lax",
        https_only=settings.public_url.startswith("https://"),
    )
    oidc.configure_oauth()
    # before the /activities/{id} page below, so /activities/new isn't parsed as an id
    app.include_router(activity_routes.router)
    app.include_router(gear_routes.router)
    app.include_router(import_routes.router)
    app.include_router(map_routes.router)
    app.include_router(picture_routes.router)
    app.include_router(photo_routes.router)
    app.include_router(settings_routes.router)
    app.include_router(profile.router)
    app.include_router(social_routes.router)
    app.include_router(interaction_routes.router)
    app.include_router(admin_routes.router)
    app.include_router(account_routes.router)
    app.include_router(search_routes.router)
    app.include_router(remote_routes.router)
    app.include_router(federation_routes.router)
    app.include_router(garmin_routes.router)
    app.include_router(connector_routes.router)
    app.include_router(terms_routes.router)
    app.include_router(move_routes.router)
    app.include_router(block_routes.router)
    app.include_router(brand_routes.router)
    app.include_router(push_routes.router)
    app.include_router(report_routes.router)
    app.include_router(blocking_routes.router)
    app.include_router(signup_routes.router)

    hsts = settings.public_url.startswith("https://")

    from fastapi.exception_handlers import http_exception_handler
    from starlette.exceptions import HTTPException as StarletteHTTPException

    @app.exception_handler(StarletteHTTPException)
    async def error_page(request: Request, exc: StarletteHTTPException):
        """People get a page; other servers, scripts and htmx keep the plain answer.
        Redirects raised as exceptions (303 to sign in) pass through untouched."""
        wants_page = (
            exc.status_code >= 400
            and "text/html" in request.headers.get("accept", "")
            and request.headers.get("hx-request") != "true"
        )
        if not wants_page:
            return await http_exception_handler(request, exc)
        return await _error_response(request, exc.status_code, exc.detail)

    from fastapi.exception_handlers import request_validation_exception_handler
    from fastapi.exceptions import RequestValidationError

    def _for_people(request: Request) -> bool:
        return ("text/html" in request.headers.get("accept", "")
                and request.headers.get("hx-request") != "true")  # fmt: skip

    @app.exception_handler(RequestValidationError)
    async def bad_input_page(request: Request, exc: RequestValidationError):
        """A broken link or form (a letter where a number goes): 400 for people."""
        if not _for_people(request):
            return await request_validation_exception_handler(request, exc)
        return await _error_response(request, 400, None)

    @app.exception_handler(Exception)
    async def crash_page(request: Request, exc: Exception):
        """Our bug: logged in full, and a calm page (no details) for people."""
        logging.getLogger("fedisport").exception("unhandled error on %s", request.url.path)
        if not _for_people(request):
            from fastapi.responses import PlainTextResponse

            return PlainTextResponse("Internal Server Error", status_code=500)
        return await _error_response(request, 500, None)

    async def _error_response(request: Request, status: int, detail) -> HTMLResponse:
        from fedisport.db import get_sessionmaker
        from fedisport.web.common import safe_back

        user = None
        try:
            if request.session.get("uid"):
                async with get_sessionmaker()() as db:
                    user = await oidc.current_user(request, db)
        except Exception:  # noqa: BLE001 (an error page must never fail itself)
            user = None
        heading, message = ERRORS.get(status, ("Something went wrong", "Please try again."))
        if isinstance(detail, str) and detail and detail not in GENERIC_DETAILS:
            message = detail
        back = safe_back(request, "")
        ctx = {"status": status, "heading": heading, "message": message,
               "back": back if back and back != request.url.path else None}  # fmt: skip
        return render(request, "error.html", ctx, user, status)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", CSP)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if hsts:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    # --- health -------------------------------------------------------------------

    @app.get("/healthz")
    async def healthz():
        return JSONResponse({"status": "ok"})

    @app.get("/readyz")
    async def readyz(db: DB):
        await db.execute(text("SELECT 1"))
        return JSONResponse({"status": "ready"})

    # --- auth ---------------------------------------------------------------------

    @app.get("/auth/login")
    async def login(request: Request):
        if not oidc.enabled():
            raise HTTPException(503, "No identity provider configured (FEDISPORT_OIDC_ISSUER)")
        return await oidc.oauth.idp.authorize_redirect(
            request, f"{settings.public_url}/auth/callback"
        )

    ACTIONS = {"password": "UPDATE_PASSWORD", "passkey": "webauthn-register-passwordless",
               "otp": "CONFIGURE_TOTP"}  # fmt: skip

    @app.get("/auth/action/{name}")
    async def idp_action(
        request: Request, db: DB, name: str, credential: str = "", uid: int = oidc.RequireUser
    ):
        """Keycloak's own pages for changing a password, adding a passkey or an
        authenticator app, or removing one (an application-initiated action: Keycloak
        asks, re-checks who you are when it should, and sends you back to Settings).
        Other providers ignore kc_action and just sign you in again."""
        if not oidc.enabled():
            raise HTTPException(503, "No identity provider configured (FEDISPORT_OIDC_ISSUER)")
        if name == "remove":
            from fedisport.auth.idp_admin import get_idp_admin

            user = await db.get(User, uid)
            mine = {c.id for c in await get_idp_admin().credentials(user.oidc_subject)}
            if credential not in mine:
                raise HTTPException(404)
            action = f"delete_credential:{credential}"
        elif name in ACTIONS:
            action = ACTIONS[name]
        else:
            raise HTTPException(404)
        request.session["after_login"] = "/settings#sign-in"
        return await oidc.oauth.idp.authorize_redirect(
            request, f"{settings.public_url}/auth/callback", kc_action=action
        )

    @app.get("/auth/callback")
    async def callback(request: Request, db: DB):
        from authlib.integrations.base_client.errors import OAuthError

        try:
            token = await oidc.oauth.idp.authorize_access_token(request)
        except OAuthError as exc:  # sent back with an error, or a stale/foreign state
            log.info("sign-in callback refused: %s", exc)
            back = request.session.pop("after_login", None) or ""
            if request.query_params.get("kc_action_status") or back.startswith("/settings"):
                # a Settings action (password, two-step) cancelled or failed: back there
                return RedirectResponse("/settings#sign-in", status_code=303)
            ctx = {"status": 400, "heading": "Signing in didn't finish",
                   "message": "The sign-in page sent you back without signing you in, or "
                   "the link had expired. Please try again.", "back": "/auth/login"}  # fmt: skip
            return render(request, "error.html", ctx, None, 400)
        claims = token["userinfo"]  # validated ID token claims (iss, aud, exp, nonce)
        request.session["id_token"] = token.get("id_token")
        user = await db.scalar(
            select(User).where(
                User.oidc_issuer == claims["iss"], User.oidc_subject == claims["sub"]
            )
        )
        if user and user.suspended_at:
            return render(request, "suspended.html", {}, None, 403)
        if user:
            request.session.pop("pending", None)
            oidc.sign_in(request, user)
            back = request.session.pop("after_login", None) or "/"
            if request.query_params.get("kc_action_status") == "success":
                back = "/settings?saved=signin#sign-in"  # Keycloak says it's done
            safe = back.startswith("/") and not back.startswith(("//", "/\\"))
            return RedirectResponse(back if safe else "/", status_code=303)
        request.session["pending"] = {
            "iss": claims["iss"],
            "sub": claims["sub"],
            "name": claims.get("name") or "",
            "suggested": oidc.suggest_username(claims),
            "handle": await oidc.handle_from_idp(db, claims),
        }
        return RedirectResponse("/welcome", status_code=303)

    @app.get("/welcome", response_class=HTMLResponse)
    async def welcome(request: Request, db: DB):
        pending = request.session.get("pending")
        if not pending:
            return RedirectResponse("/", status_code=303)
        return render(request, "welcome.html", await _welcome_ctx(request, db, pending, None))

    async def _welcome_ctx(
        request: Request, db, pending: dict, error: str | None, trim_m: int = 500
    ) -> dict:
        from fedisport.domain.admin import site as site_settings
        from fedisport.web.settings import PROFILE_MODES

        known = await oidc.invite_for_account(db, pending.get("sub"))
        return {
            "site": await site_settings(db),
            "invite_code": request.session.get("invite", ""),
            "invite_known": known is not None,  # made for this account: no code to type
            "pending": pending,
            "error": error,
            "trim_choices": privacy.TRIM_CHOICES,
            "trim_m": trim_m,
            "domain": settings.domain,
            "modes": PROFILE_MODES,
        }

    @app.post("/welcome", response_class=HTMLResponse)
    async def welcome_submit(
        request: Request,
        db: DB,
        csrf: Annotated[str, Form()],
        invite: Annotated[str, Form()] = "",
        username: Annotated[str, Form()] = "",
        display_name: Annotated[str, Form()] = "",
        privacy_trim_m: Annotated[int, Form()] = 500,
        timezone: Annotated[str, Form()] = "UTC",
        accept_rules: Annotated[str, Form()] = "",
        accept_terms: Annotated[str, Form()] = "",
        heart_rate: Annotated[str, Form()] = "",
        profile_mode: Annotated[str, Form()] = "",
    ):
        oidc.check_csrf(request, csrf)
        pending = request.session.get("pending")
        if not pending:
            return RedirectResponse("/", status_code=303)
        if pending.get("handle"):
            username = pending["handle"]  # the login name; the form can't change it
        try:
            user = await oidc.complete_onboarding(
                db,
                pending,
                invite,
                username,
                display_name,
                privacy_trim_m,
                timezone,
                accepted_rules=bool(accept_rules),
                accepted_terms=bool(accept_terms),
                hr_consent=heart_rate == "yes",
                profile_mode=profile_mode or None,
            )
            await db.commit()
        except oidc.OnboardingError as exc:
            await db.rollback()
            if pending.get("handle") == username and "handle" in str(exc).lower():
                pending = {**pending, "handle": None}  # taken meanwhile: let them pick
                request.session["pending"] = pending
            form = {**pending, "suggested": username, "name": display_name}
            ctx = await _welcome_ctx(request, db, form, str(exc), privacy_trim_m)
            return render(request, "welcome.html", ctx, status=400)
        request.session.pop("pending", None)
        request.session.pop("invite", None)
        oidc.sign_in(request, user)
        return RedirectResponse("/", status_code=303)

    @app.post("/auth/logout-everywhere")
    async def logout_everywhere(request: Request, db: DB, csrf: Annotated[str, Form()],
                                uid: int = oidc.RequireUser):  # fmt: skip
        """Every session of this person ends: other browsers and devices at their next
        request (a copied cookie too), this one now."""
        oidc.check_csrf(request, csrf)
        user = await db.get(User, uid)
        user.session_epoch = (user.session_epoch or 0) + 1
        await db.commit()
        return await logout(request, csrf)

    @app.post("/auth/logout")
    async def logout(request: Request, csrf: Annotated[str, Form()]):
        oidc.check_csrf(request, csrf)
        id_token = request.session.get("id_token")
        request.session.clear()
        target = "/"
        if oidc.enabled():
            meta = await oidc.oauth.idp.load_server_metadata()
            if end := meta.get("end_session_endpoint"):
                from urllib.parse import urlencode

                params = {"post_logout_redirect_uri": f"{settings.public_url}/"}
                if id_token:
                    params["id_token_hint"] = id_token
                target = f"{end}?{urlencode(params)}"
        return RedirectResponse(target, status_code=303)

    # --- pages --------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request, db: DB):
        """Signed in: Everyone, what people on this server did (the first tab). What the
        people you follow did is at /following, your own feed at /you."""
        user = await oidc.current_user(request, db)
        if not user:
            from fedisport.domain.admin import site as site_settings

            return render(request, "home.html", {"site": await site_settings(db)})
        if request.query_params:  # links from before your own feed moved to /you
            return RedirectResponse(f"/you?{request.url.query}", status_code=307)
        return await social_routes.everyone_response(request, db, user)

    @app.get("/you", response_class=HTMLResponse)
    async def you(request: Request, db: DB, uid: int = oidc.RequireUser):
        return await _you(request, db, await oidc.current_user(request, db))

    async def _you(request: Request, db, user: User):
        before = request.query_params.get("before")
        f = Filters.from_query(request.query_params)
        mine = Activity.user_id == user.id
        cond = mine & f.where(user.timezone, full_route=True)
        page = await feed_page(db, cond, user.timezone, before=before, viewer_id=user.id)
        paging = {
            "page": page,
            "more_base": f.url("/you"),
            "prev_month": request.query_params.get("m"),
        }
        if before and request.headers.get("hx-request") == "true":
            return render(request, "_feed_page.html", paging, user)  # the next cards only
        year = datetime.now(UTC).year
        totals = (
            await db.execute(
                select(
                    Activity.sport,
                    func.count(Activity.id),
                    func.coalesce(func.sum(Activity.distance_m), 0),
                    func.coalesce(func.sum(Activity.moving_s), 0),
                    func.coalesce(func.sum(Activity.elevation_gain_m), 0),
                )
                .where(
                    Activity.user_id == user.id,
                    extract("year", Activity.start_time) == year,
                )
                .group_by(Activity.sport)
                .order_by(func.sum(Activity.moving_s).desc())
            )
        ).all()
        return render(
            request,
            "dashboard.html",
            {
                "year": year,
                "totals": totals,
                **paging,
                "chips": await sport_chips(
                    db, mine & f.without_sport().where(user.timezone, True), f, "/you"
                ),
                "bar": await filter_bar(db, mine, f, "/you"),
                "paged": bool(before),  # no-JS "older" link: offer a way back
                "flash": request.session.pop("flash", []),
                "importing": await import_routes.running_import(db, user.id),
                **await _suggestion_ctx(db, user.id),
                **await _uploads(db, user.id),
            },
            user,
        )

    async def _suggestion_ctx(db: AsyncSession, user_id: int) -> dict:
        found = await privacy.suggest_zones(db, user_id)
        first = [(s, await privacy.suggestion_sketch(db, user_id, s)) for s in found[:1]]
        return {"suggestions": first, "suggestions_total": len(found)}

    async def _uploads(db: AsyncSession, user_id: int) -> dict:
        rows = (
            await db.scalars(
                select(SourceFile)
                .where(
                    SourceFile.user_id == user_id,
                    SourceFile.import_id.is_(None),  # imports have their own banner and page
                    SourceFile.status != "parsed",
                    SourceFile.dismissed_at.is_(None),
                    # skipped/failed notes fade after a day; pending ones always show
                    (SourceFile.status == "pending")
                    | (SourceFile.uploaded_at > datetime.now(UTC) - timedelta(days=1)),
                )
                .order_by(SourceFile.uploaded_at.desc())
                .limit(10)
            )
        ).all()
        return {"uploads": rows, "processing": any(r.status == "pending" for r in rows)}

    @app.post("/uploads/dismiss")
    async def dismiss_uploads(
        request: Request, db: DB, csrf: Annotated[str, Form()], uid: int = oidc.RequireUser
    ):
        """Read: the skipped and failed notes go (pending ones stay until done)."""
        oidc.check_csrf(request, csrf)
        await db.execute(
            update(SourceFile)
            .where(
                SourceFile.user_id == uid,
                SourceFile.status.in_(("skipped", "failed")),
                SourceFile.dismissed_at.is_(None),
            )
            .values(dismissed_at=datetime.now(UTC))
        )
        await db.commit()
        return RedirectResponse("/you", status_code=303)

    @app.get("/uploads/status", response_class=HTMLResponse)
    async def upload_status(request: Request, db: DB, uid: int = oidc.RequireUser):
        ctx = await _uploads(db, uid)
        resp = render(request, "_uploads.html", ctx)
        if not ctx["processing"]:
            resp.headers["HX-Refresh"] = "true"  # done: reload to show the new activity
        return resp

    @app.get("/upload", response_class=HTMLResponse)
    async def upload_page(request: Request, db: DB, uid: int = oidc.RequireUser):
        return render(request, "upload.html", {}, await oidc.current_user(request, db))

    @app.post("/upload")
    async def upload(
        request: Request,
        db: DB,
        csrf: Annotated[str, Form()],
        files: Annotated[list[UploadFile], File()],
        uid: int = oidc.RequireUser,
    ):
        oidc.check_csrf(request, csrf)
        from fedisport.jobs import enqueue_upload

        queued, notes = [], []
        max_bytes = get_settings().max_upload_bytes
        if len(files) > 20:
            notes.append(f"Only the first 20 of {len(files)} files were uploaded")
        for f in files[:20]:
            name = f.filename or "upload"
            data = await f.read(max_bytes + 1)
            try:
                result = await accept_upload(db, uid, name, data)
            except UploadRejected as exc:
                notes.append(f"{name}: {exc}")
                continue
            if result.duplicate:
                notes.append(f"{name} was already uploaded")
            else:
                queued.append(result.source_file.id)
        await db.commit()  # the row is the source of truth; queue only after commit
        for sid in queued:
            await enqueue_upload(sid)
        if notes:
            request.session["flash"] = notes[:10]
        return RedirectResponse("/you", status_code=303)

    async def _activity_row(db, activity_id: int):
        return (
            await db.execute(
                select(
                    Activity,
                    User,
                    # the full route never leaves the server: it only tells us how far
                    # from the real start the visible part begins (for km numbers)
                    func.ST_AsText(Activity.route),
                    func.ST_AsText(Activity.route_public),
                    func.ST_NPoints(Activity.route),
                    func.ST_NPoints(Activity.route_public),
                )
                .join(User, User.id == Activity.user_id)
                .where(Activity.id == activity_id)
                .execution_options(populate_existing=True)  # after a light load of it
            )
        ).one_or_none()

    @app.get("/activities/{activity_id}", response_class=HTMLResponse)
    async def activity_page(request: Request, db: DB, activity_id: int):
        from fedisport.web import federation as fed

        if fed.wants_activitypub(request):  # another server fetching the Note
            return await fed.activity_object(request, db, activity_id)
        viewer = await oidc.current_user(request, db)
        # who may see it first, from the light columns: the whole row (streams, both
        # routes) costs ~20 ms, and link-preview crawlers come by the hundred after a boost
        light = (
            await db.execute(
                select(Activity, User)
                .options(load_only(Activity.id, Activity.user_id, Activity.visibility))
                .join(User, User.id == Activity.user_id)
                .where(Activity.id == activity_id)
            )
        ).one_or_none()
        if light is None:
            raise HTTPException(404)
        acc = await social.access(db, viewer, light[1])
        if not social.can_see(light[0], light[1], acc):
            raise HTTPException(404)
        row = await _activity_row(db, activity_id)
        if row is None:
            raise HTTPException(404)
        return await _activity_response(request, db, row, viewer, acc.is_owner)

    def _splits_for(request: Request, a, streams: dict) -> tuple[int, list[dict]]:
        """The split length asked for (?splits=5), else the last one chosen for this
        sport (kept in the session), else the sport's default; and the splits."""
        from fedisport.web.views import SPLIT_KM, default_split_km, splits_every

        key = f"splits:{a.sport}"
        asked = request.query_params.get("splits", "")
        if asked.isdigit() and int(asked) in SPLIT_KM:
            request.session[key] = int(asked)
        km = request.session.get(key) or default_split_km(a.sport)
        if km == 1 and a.splits:
            return 1, a.splits  # from the full-resolution track
        return km, splits_every(streams, km * 1000) or ([] if km != 1 else a.splits or [])

    async def _activity_response(
        request: Request, db, row, viewer, is_owner: bool, example: bool = False
    ):
        """example: the instance's chosen activity on the public example page, shown as
        a stranger would see it if it were public, minus notes and photos."""
        a, owner, full_wkt, public_wkt, n_full, n_public = row
        viewer_id = viewer.id if viewer and not example else None
        map_shown = social.shows_map(owner, viewer_id)
        if not social.shows_route(a, owner, viewer_id):  # no route (and maybe no place)
            full_wkt = public_wkt = None
        public = parse_linestring_m(public_wkt)
        route = routeviz.build(
            public,
            sport=a.sport,
            full=parse_linestring_m(full_wkt),
            total_distance_m=a.distance_m,
            show_hidden=is_owner,  # owners see their whole route; nobody else gets these parts
        )
        streams = a.streams or {}
        split_km, splits = _splits_for(request, a, streams)
        view = activity_view(
            title=a.title,
            sport=a.sport,
            start_time=local_start(
                a.start_time, a.utc_offset_min, viewer.timezone if viewer else owner.timezone
            ),
            athlete_name=owner.display_name,
            handle=f"@{owner.username}@{settings.domain}",
            distance_m=a.distance_m,
            moving_s=a.moving_s,
            elevation_gain_m=a.elevation_gain_m,
            avg_hr=a.avg_hr,
            route_view=route,
            streams=streams,
            splits=splits,
            split_km=split_km,
            avg_power=a.avg_power,
            show_temperature=owner.show_temperature,
            laps=a.laps,
            show_health=is_owner,
            indoor=a.indoor or (not public and social.shows_route(a, owner, viewer_id)),
            visibility=a.visibility,
            source_note="Entered manually" if a.source == "manual" else "Recorded on a device",
            # honest about privacy: only claim trimming when points were actually removed
            privacy=(
                "trimmed"
                if n_full and (n_public or 0) < n_full
                else "exposed"
                if n_full and is_owner
                else None
            ),
        )
        basemap = None
        if len(public) >= 2:
            shown = public + [[c[1], c[0]] for h in route.hidden for c in h["coords"]]
            lats, lons = [p[0] for p in shown], [p[1] for p in shown]
            bbox = (min(lons), min(lats), max(lons), max(lats))
            if await maps.covered(db, bbox):
                basemap = {
                    "bounds": [round(v, 6) for v in bbox],
                    "maxzoom": settings.map_maxzoom,
                    "segments": [{"step": s.step, "coords": s.coords} for s in route.segments],
                    "markers": [[m.lon, m.lat, m.label] for m in route.markers],
                    "hidden": [h["coords"] for h in route.hidden],  # empty unless owner
                    # tap the map: "Activities through here", in the list this viewer has
                    "near_base": None
                    if example
                    else ("/you" if is_owner else f"/@{owner.username}"),
                }
        acc = await social.access(db, viewer, owner)
        social_part = {}
        if not example:  # likes and comments (the example page is a stranger's view)
            social_part = await interaction_routes.social_ctx(db, a, owner, viewer, acc)
            social_part["flash"] = request.session.pop("flash", [])
            social_part["draft"] = request.session.pop("draft", "")
        badges = []
        if a.source == "file":  # bests among what this viewer may see, like the profile
            from fedisport.domain.analysis.bests import personal_bests
            from fedisport.web.views import best_badges

            cond = social.activities_condition(owner, acc)
            badges = best_badges(await personal_bests(db, cond), a.id)
        gear_ctx = {}
        if is_owner:  # gear is private: only the owner sees what was used
            gear_ctx = await activity_routes._gear_ctx(db, a, owner.id, editing=False)
        return render(
            request,
            "activity.html",
            {
                "a": view,
                **gear_ctx,
                "notes": None if example else a.notes,
                "example": example,
                "badges": badges,
                "location": a.location_name if map_shown else None,
                "map_withheld": not map_shown,
                "a_shares": a.shares,
                "route_withheld": map_shown and not social.shows_route(a, owner, viewer_id),
                "location_source": a.location_source,
                "photos": await photos_for(db, a.id)
                if not example and social.shows_photos(a, owner, viewer_id)
                else [],
                "basemap": basemap,
                "effort": a.effort,
                "extra": a.extra or {},
                "activity_id": a.id,
                "is_owner": is_owner,
                "unannounced": notes.unannounced_reason(a, owner) if is_owner else None,
                "profile_url": f"/@{owner.username}",
                "owner": owner,
                "radius_choices": privacy.RADIUS_CHOICES,
                "comment_policy": a.comment_policy,
                **social_part,
            },
            viewer,
        )

    @app.get("/preview/activity", response_class=HTMLResponse)
    async def preview_activity(request: Request, db: DB):
        """The landing page's example. With FEDISPORT_EXAMPLE_ACTIVITY set, a real activity
        the instance owner chose, through the same privacy rules as any visitor (trimmed
        route, no heart rate, gear, notes or photos). Otherwise a synthetic run."""
        if settings.example_activity:
            row = await _activity_row(db, settings.example_activity)
            if row is not None and row[0].source == "file":
                return await _activity_response(request, db, row, None, False, example=True)
        activity = sample_run()
        first = activity.samples[0]
        zone = PrivacyZone(first.lat, first.lon, radius_m=200, extra_trim_m=120)
        public = downsample(trim(activity.samples, [zone]), step_m=15)
        s = summarize(activity.samples)

        view = activity_view(
            title=activity.name or "Run",
            sport=activity.sport,
            start_time=s.start_time,
            athlete_name="A runner",
            handle=f"@runner@{settings.domain}",
            distance_m=s.distance_m,
            moving_s=s.moving_s,
            elevation_gain_m=s.elevation_gain_m,
            avg_hr=s.avg_hr,
            route_view=routeviz.build(
                [(p.lat, p.lon, (p.time - s.start_time).total_seconds()) for p in public],
                sport=activity.sport,
                full=[
                    (p.lat, p.lon, (p.time - s.start_time).total_seconds())
                    for p in activity.samples
                ],
                total_distance_m=s.distance_m,
            ),
            streams=_streams(activity.samples),  # the same chart data real uploads get
            splits=[{"m": x.distance_m, "s": x.elapsed_s} for x in s.splits],
            indoor=False,
            visibility="followers",
            source_note="Synthetic preview",
            privacy="trimmed",
            show_health=True,  # synthetic data: show the full design
        )
        return render(request, "activity.html", {"a": view})

    app.add_middleware(HeadAsGet)  # last added: outermost
    return app


app = create_app()
