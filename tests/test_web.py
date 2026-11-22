from fastapi.testclient import TestClient

from fedisport.web.app import create_app

client = TestClient(create_app(with_queue=False))  # no database in unit tests


def test_health():
    assert client.get("/healthz").json() == {"status": "ok"}


def test_anonymous_home_offers_login():
    r = client.get("/")
    assert r.status_code == 200 and 'href="/auth/login"' in r.text


def test_upload_requires_login():
    r = client.post("/upload", data={"csrf": "x"}, follow_redirects=False)
    assert r.status_code in (303, 422)


def test_security_headers():
    r = client.get("/")
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert "unsafe-inline" not in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"


def test_preview_activity_renders_without_inline_styles():
    r = client.get("/preview/activity")
    assert r.status_code == 200
    assert "Sunday loop" in r.text
    assert "/static/js/htmx.min.js" in r.text
    assert 'class="route-line" d="M' in r.text
    assert "style=" not in r.text  # strict CSP: no inline style attributes
