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
