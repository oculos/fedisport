from fastapi.testclient import TestClient

from fedisport.web.app import create_app

client = TestClient(create_app())


def test_health():
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").status_code == 200


def test_security_headers():
    r = client.get("/")
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert "unsafe-inline" not in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"


def test_preview_activity_renders_without_inline_styles():
    r = client.get("/preview/activity")
    assert r.status_code == 200
    assert "Sunday loop" in r.text
    assert 'class="route-line" d="M' in r.text
    assert "style=" not in r.text  # strict CSP: no inline style attributes
