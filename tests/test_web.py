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
    assert 'class="route-seg pace-' in r.text and 'class="km-marker"' in r.text
    assert "pace-legend" in r.text
    assert "Heart rate" in r.text and "data-charts=" in r.text and "data-route-dot" in r.text
    assert "style=" not in r.text  # strict CSP: no inline style attributes


def test_visitor_theme_choice_is_remembered_in_a_cookie():
    page = client.get("/")
    csrf = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = client.post("/prefs/theme", data={"csrf": csrf, "theme": "dark"}, follow_redirects=False)
    assert r.status_code == 303 and "fedisport_theme=dark" in r.headers["set-cookie"]
    assert '<html lang="en" data-theme="dark">' in client.get("/").text
    client.post("/prefs/theme", data={"csrf": csrf, "theme": "auto"})
    assert '<html lang="en">' in client.get("/").text  # auto = follow the device


def test_theme_rejects_unknown_values_and_forged_forms():
    page = client.get("/")
    csrf = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    assert client.post("/prefs/theme", data={"csrf": csrf, "theme": "neon"}).status_code == 400
    assert client.post("/prefs/theme", data={"csrf": "x", "theme": "dark"}).status_code == 403


def test_settings_requires_login():
    r = client.get("/settings", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/auth/login"
