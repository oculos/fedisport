import json
import re
from datetime import UTC, datetime

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.serialization import load_pem_public_key

from fedisport.crypto import generate_actor_keypair, generate_secret, load_private_key
from fedisport.federation.workout_note import AS_PUBLIC, WorkoutPublic, build_note


def workout(**kw):
    base = dict(
        note_id="https://fedisports.no/users/francis/workouts/1",
        page_url="https://fedisports.no/@francis/workouts/1",
        actor_id="https://fedisports.no/users/francis",
        followers_id="https://fedisports.no/users/francis/followers",
        detail_id="https://fedisports.no/users/francis/workouts/1/detail",
        published=datetime(2026, 11, 14, 9, 12, tzinfo=UTC),
        sport="run",
        distance_m=10_234.0,
        moving_s=3134,
        elapsed_s=3301,
        elevation_gain_m=86,
        caption="Frosty <b>loop</b> around the lake",
        map_png_url="https://fedisports.no/media/1.png",
    )
    base.update(kw)
    return WorkoutPublic(**base)


def test_public_note_is_addressed_and_readable():
    note = build_note(workout(), "public")
    assert note["type"] == "Note"
    assert note["to"] == [AS_PUBLIC]
    assert "10.2 km run · 52:14 · 5:06/km" in note["content"]
    assert "<b>" not in note["content"]  # caption is stripped and escaped
    assert note["attachment"][0]["mediaType"] == "image/png"
    assert note["workout"]["detail"].endswith("/detail")


def test_followers_note_never_addresses_public():
    note = build_note(workout(), "followers")
    assert AS_PUBLIC not in json.dumps(note)


def test_private_is_never_federated():
    with pytest.raises(ValueError):
        build_note(workout(), "private")


def test_note_carries_no_coordinates():
    """The rule that matters most: nothing that looks like a lat/lon pair leaves."""
    blob = json.dumps(build_note(workout(), "public"))
    assert not re.search(r"-?\d{1,3}\.\d{4,}", blob)
    for word in ("lat", "lon", "coordinates", "polyline", "geometry", ".fit"):
        assert word not in blob.lower()


def test_actor_keys_roundtrip_and_sign():
    kek = generate_secret()
    pair = generate_actor_keypair(kek)
    assert "PRIVATE" not in pair.encrypted_private
    key = load_private_key(kek, pair.encrypted_private)
    sig = key.sign(b"(request-target): post /inbox", padding.PKCS1v15(), hashes.SHA256())
    load_pem_public_key(pair.public_pem.encode()).verify(
        sig, b"(request-target): post /inbox", padding.PKCS1v15(), hashes.SHA256()
    )


def test_wrong_kek_cannot_decrypt():
    pair = generate_actor_keypair(generate_secret())
    with pytest.raises(Exception):  # noqa: B017 - Fernet raises InvalidToken
        load_private_key(generate_secret(), pair.encrypted_private)


def test_keycloak_public_url_is_enough_for_sign_in(monkeypatch):
    from fedisport.config import Settings

    for k in ("FEDISPORT_OIDC_ISSUER", "FEDISPORT_OIDC_DISCOVERY_URL"):
        monkeypatch.delenv(k, raising=False)
    s = Settings(_env_file=None, keycloak_public_url="https://auth.example/", idp_admin="keycloak")
    assert s.oidc_issuer == "https://auth.example/realms/fedisport"
    assert s.oidc_discovery_url == (
        "http://keycloak:8080/realms/fedisport/.well-known/openid-configuration"
    )
    own = Settings(_env_file=None, keycloak_public_url="https://auth.example",
                   oidc_issuer="https://idp.example/x")  # fmt: skip
    assert own.oidc_issuer == "https://idp.example/x"  # what's set wins


def test_setup_keycloak_plans_from_settings_and_never_shows_secrets(monkeypatch):
    from fedisport.auth import keycloak_setup as ks
    from fedisport.config import get_settings

    monkeypatch.setenv("FEDISPORT_OIDC_CLIENT_SECRET", "s3cret-signin")
    monkeypatch.setenv("FEDISPORT_IDP_ADMIN", "keycloak")
    monkeypatch.setenv("FEDISPORT_IDP_ADMIN_CLIENT_SECRET", "s3cret-admin")
    monkeypatch.setenv("FEDISPORT_PUBLIC_URL", "https://run.example/")
    monkeypatch.setenv("KEYCLOAK_SMTP_HOST", "smtp.example")
    monkeypatch.setenv("KEYCLOAK_SMTP_FROM", "noreply@run.example")
    monkeypatch.setenv("KEYCLOAK_SMTP_SECURITY", "ssl")
    get_settings.cache_clear()
    try:
        plan = ks.plan_from_settings("Run Club")
        client = plan.sign_in_client()
        assert client["redirectUris"] == ["https://run.example/auth/callback",
                                          "https://run.example/invite/*"]  # fmt: skip
        assert client["attributes"]["post.logout.redirect.uris"] == "https://run.example/"
        assert plan.managed()["displayName"] == "Run Club"
        assert plan.smtp["ssl"] == "true" and plan.smtp["auth"] == "false"
        assert plan.smtp["fromDisplayName"] == "Run Club"
        changes = ks._diff("client", {"secret": "old", "name": "x"}, client)
        assert not any("s3cret" in c for c in changes)
        monkeypatch.delenv("KEYCLOAK_SMTP_FROM")
        with __import__("pytest").raises(ks.SetupError, match="KEYCLOAK_SMTP_FROM"):
            ks.plan_from_settings("Run Club")
    finally:
        get_settings.cache_clear()


def test_new_env_makes_a_complete_env_with_fresh_secrets(capsys):
    from fedisport.cli import main

    main(["new-env", "--domain", "run.example", "--name", "Run Club"])
    first = capsys.readouterr().out
    main(["new-env", "--domain", "run.example"])
    second = capsys.readouterr().out
    lines = dict(
        ln.split("=", 1) for ln in first.splitlines() if "=" in ln and not ln.startswith("#")
    )
    assert lines["FEDISPORT_PUBLIC_URL"] == "https://run.example"
    assert lines["KEYCLOAK_PUBLIC_URL"] == "https://auth.run.example"
    assert lines["FEDISPORT_NAME"] == "Run Club"
    for key in (
        "FEDISPORT_KEY_ENCRYPTION_KEY",
        "POSTGRES_PASSWORD",
        "FEDISPORT_OIDC_CLIENT_SECRET",
    ):
        assert len(lines[key]) >= 32 and f"{key}={lines[key]}" not in second


def test_no_link_in_the_text_when_the_page_is_closed():
    """Mastodon fetches a link in the text for a preview card, every server at once: only
    link the page when strangers can open it. The Note keeps its url either way."""
    opened = build_note(workout(), "public")
    assert '<a href="https://fedisports.no/@francis/workouts/1">' in opened["content"]
    closed = build_note(workout(page_url=None), "public")
    assert "<a " not in closed["content"]
    assert closed["url"] == closed["id"]


def test_person_collections_kept_a_minute(monkeypatch):
    """A boost brings every server for the author's followers, following and outbox:
    built once a minute per process, not each time."""
    import asyncio
    from types import SimpleNamespace

    from fedisport.web import federation

    monkeypatch.setattr(federation, "COLLECTION_CACHE_S", 60.0)
    calls = []

    async def outbox(db, user, page):
        calls.append(page)
        return {"type": "OrderedCollection", "page": page}

    monkeypatch.setattr(federation.notes, "outbox", outbox)
    user = SimpleNamespace(id=4242, username="crowd")

    async def go():
        for _ in range(5):
            await federation._collection_doc(None, user, "outbox", False)
        await federation._collection_doc(None, user, "outbox", True)

    asyncio.run(go())
    assert calls == [False, True]


def test_an_edit_says_when():
    """Mastodon applies an Update only when the Note says when it changed."""
    assert "updated" not in build_note(workout(), "public")
    when = datetime(2026, 12, 6, 11, 0, tzinfo=UTC)
    assert build_note(workout(updated=when), "public")["updated"] == "2026-12-06T11:00:00Z"


def test_setup_keycloak_gives_the_admin_client_the_admin_api_scope_where_it_exists():
    """Keycloak 26.8 refuses Admin API tokens without kc-admin-api; older ones lack it."""
    from fedisport.auth import keycloak_setup as ks

    class FakeKc:
        check = False

        def __init__(self, scopes, default):
            self.scopes, self.default, self.writes = scopes, default, []

        def get(self, path):
            if path.endswith("/client-scopes"):
                return self.scopes
            if path.endswith("/default-client-scopes"):
                return self.default
            raise AssertionError(path)

        def write(self, method, path, body):
            self.writes.append((method, path))

    plan = ks.Plan.__new__(ks.Plan)
    plan.changes = []
    old = FakeKc([{"id": "1", "name": "profile"}], [])  # 26.4: no such scope, nothing to do
    ks._admin_api_scope(old, plan, "r", "cid")
    assert old.writes == [] and plan.changes == []
    new = FakeKc([{"id": "9", "name": "kc-admin-api"}], [{"name": "profile"}])
    ks._admin_api_scope(new, plan, "r", "cid")
    assert new.writes == [("PUT", "/r/clients/cid/default-client-scopes/9")]
    assert "kc-admin-api" in plan.changes[0]
    done = FakeKc([{"id": "9", "name": "kc-admin-api"}], [{"name": "kc-admin-api"}])
    ks._admin_api_scope(done, plan, "r", "cid")
    assert done.writes == []  # already there: left alone
