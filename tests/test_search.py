"""Search parsing and the outbound-fetch guard (no network, no database)."""

import asyncio

import pytest

from fedisport.federation import fetch, lookup
from fedisport.federation.fetch import FetchError


@pytest.mark.parametrize(
    ("q", "kind", "value", "domain"),
    [
        ("@ana@mastodon.social", "acct", "ana", "mastodon.social"),
        ("ana@Mastodon.Social", "acct", "ana", "mastodon.social"),
        ("acct:ana@pixelfed.no", "acct", "ana", "pixelfed.no"),
        ("https://mastodon.social/@ana", "url", "https://mastodon.social/@ana", ""),
        ("@ana", "text", "ana", ""),
        ("Ana Lima", "text", "Ana Lima", ""),
        ("ana@localhost", "text", "ana@localhost", ""),  # not a server name
        ("a@b@c.org", "text", "a@b@c.org", ""),
    ],
)
def test_parse(q, kind, value, domain):
    assert lookup.parse(q) == lookup.Query(kind, value, domain)


@pytest.mark.parametrize(
    "url",
    [
        "http://mastodon.social/@ana",  # https only
        "https://10.0.0.1/users/a",  # no IP literals
        "https://[::1]/users/a",
        "https://localhost/users/a",
        "https://user:pw@mastodon.social/",
        "https://mastodon.social:8443/users/a",
        "ftp://mastodon.social/",
    ],
)
def test_check_url_refuses(url):
    with pytest.raises(FetchError):
        fetch.check_url(url)


@pytest.mark.parametrize(
    ("ip", "ok"),
    [
        ("10.100.30.85", False),
        ("192.168.1.1", False),
        ("127.0.0.1", False),
        ("169.254.169.254", False),  # cloud metadata
        ("100.64.0.1", False),  # carrier-grade NAT
        ("::1", False),
        ("fd00::1", False),
        ("::ffff:10.0.0.1", False),  # IPv4-mapped private
        ("224.0.0.1", False),
        ("1.1.1.1", True),
        ("2606:4700:4700::1111", True),
    ],
)
def test_public_address(ip, ok):
    assert fetch.public_address(ip) is ok


def test_a_name_that_resolves_to_a_private_address_is_refused(monkeypatch):
    async def fake_getaddrinfo(host, port, **kw):
        return [(2, 1, 6, "", ("1.1.1.1", 443)), (2, 1, 6, "", ("10.0.0.5", 443))]

    async def run():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
        with pytest.raises(FetchError, match="public internet"):
            await fetch.get_json("https://rebind.example.org/users/a")

    asyncio.run(run())


def test_local_urls_map_to_pages(monkeypatch):
    monkeypatch.setattr(lookup, "our_host", lambda: "fedisport.no")
    assert lookup.local_path("https://fedisport.no/@ana") == "/@ana"
    assert lookup.local_path("https://fedisport.no/users/ana") == "/@ana"
    assert lookup.local_path("https://fedisport.no/activities/12") == "/activities/12"
    assert lookup.local_path("https://fedisport.no/settings") is None
    assert lookup.local_path("https://elsewhere.org/@ana") is None


def test_remote_html_becomes_short_text():
    html = "<p>Hello&nbsp;<b>there</b></p><p>a &amp; b</p><script>x()</script>"
    assert lookup._text(html, 100) == "Hello there a & b"
    assert lookup._text("x" * 50, 10) == "x" * 9 + "…"
