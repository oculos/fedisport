from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from fedisport.devdata import sample_run
from fedisport.domain import format as fmt
from fedisport.ingest.metrics import downsample, summarize
from fedisport.ingest.privacy import PrivacyZone, trim
from fedisport.web import charts

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.globals["fmt"] = fmt

CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
)


def create_app() -> FastAPI:
    app = FastAPI(title="Fedisport", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", CSP)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    @app.get("/healthz")
    async def healthz():
        return JSONResponse({"status": "ok"})

    @app.get("/readyz")
    async def readyz():
        # becomes a database round-trip once Postgres is wired in
        return JSONResponse({"status": "ready"})

    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request):
        return templates.TemplateResponse(request, "home.html", {})

    @app.get("/preview/activity", response_class=HTMLResponse)
    async def preview_activity(request: Request):
        """Design preview: the real pipeline over a synthetic run."""
        activity = sample_run()
        first = activity.samples[0]
        zone = PrivacyZone(first.lat, first.lon, radius_m=200, extra_trim_m=120)
        public = downsample(trim(activity.samples, [zone]), step_m=15)
        s = summarize(activity.samples)
        ele_line, ele_area = charts.elevation_area(public, width=800, height=140)
        paces = [sp.elapsed_s / (sp.distance_m / 1000) for sp in s.splits]
        full = [p for sp, p in zip(s.splits, paces, strict=True) if sp.distance_m >= 1000] or paces
        fastest, slowest = min(full), max(paces)
        rows = [{
            "label": str(sp.index) if sp.distance_m >= 1000 else f"{sp.distance_m / 1000:.1f}",
            "pace": fmt.pace(p),
            # bar length: faster is longer, scaled into 35–100 so slow splits stay visible
            "bar": round(35 + 65 * (slowest - p) / ((slowest - fastest) or 1), 1),
            "fastest": p == fastest,
        } for sp, p in zip(s.splits, paces, strict=True)]
        return templates.TemplateResponse(request, "activity.html", {
            "activity": activity,
            "s": s,
            "route": charts.route_path(public, 600, 420),
            "ele_line": ele_line,
            "ele_area": ele_area,
            "splits": rows,
            "athlete": {"name": "Francis", "handle": "@francis@fedisports.no"},
        })

    return app


app = create_app()
