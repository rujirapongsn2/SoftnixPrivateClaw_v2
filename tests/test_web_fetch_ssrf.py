"""web_fetch must not reach this server's own network, in either mode.

Only DNS and the socket are replaced: the address check, pinning and redirect
handling under test are the real ones.
"""

import asyncio
import gzip
import socket
import time
import tracemalloc

import httpx
import pytest

import claw.security.public_fetch as public_fetch
import claw.tools.web
import sbot.tools.web
from claw.security.ssrf import pinned_client

PUBLIC = "93.184.216.34"

DNS = {
    "site.test": [PUBLIC],
    "other.test": [PUBLIC],
    "intranet.test": ["10.0.0.5"],
    "mixed.test": [PUBLIC, "127.0.0.1"],
    "localhost": ["127.0.0.1"],
}


async def _chunks(*parts):
    for part in parts:
        yield part


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    monkeypatch.setattr("urllib.request.getproxies", dict)


@pytest.fixture(params=[claw.tools.web, sbot.tools.web], ids=["claw", "sbot"])
def fetch(request):
    return request.param.WebFetchTool().execute


@pytest.fixture
async def serve(monkeypatch):
    """serve(handler) answers every dialled request and returns the list of
    (dialled address, Host header, path)."""

    async def getaddrinfo(host, port, **_):
        if host not in DNS:
            raise socket.gaierror("unknown")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in DNS[host]]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)

    def install(handler):
        dialled = []

        async def record(request):
            dialled.append((request.url.host, request.headers["host"], request.url.path))
            response = handler(request)
            if response.is_stream_consumed:
                # A ready-made body arrives already decoded; send it as a socket would.
                response = httpx.Response(
                    response.status_code, headers=response.headers, content=_chunks(response.content)
                )
            return response

        monkeypatch.setattr(
            public_fetch,
            "pinned_client",
            lambda **kw: pinned_client(inner=lambda: httpx.MockTransport(record), **kw),
        )
        return dialled

    return install


async def test_reads_a_public_page(fetch, serve):
    seen = {}

    def handler(request):
        seen["ua"] = request.headers["user-agent"]
        return httpx.Response(200, html="<p>Hello</p><script>x()</script>")

    dialled = serve(handler)
    assert await fetch(url="https://site.test/a") == "[200] https://site.test/a\n\nHello"
    assert dialled == [(PUBLIC, "site.test", "/a")]
    assert seen["ua"] == "ClawAgent/0.1"


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8700/api/ready",
        "http://localhost:5442/",
        "http://169.254.169.254/latest/meta-data/",
        "http://192.168.1.1/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://intranet.test/",
        "http://mixed.test/",
        "http://[fec0::1]/",
        "http://[ff02::1]/",
        "http://239.1.1.1/",
    ],
)
async def test_internal_addresses_are_never_dialled(fetch, serve, url):
    dialled = serve(lambda request: httpx.Response(200, text="SECRET"))
    result = await fetch(url=url)
    assert result.startswith("Error:")
    assert "SECRET" not in result
    assert dialled == []


async def test_refusal_does_not_reveal_the_internal_address(fetch, serve):
    """A name that exists internally must read the same as one that doesn't."""
    serve(lambda request: httpx.Response(200))
    internal = await fetch(url="http://intranet.test/")
    missing = await fetch(url="http://missing.test/")
    assert "10.0.0.5" not in internal
    assert internal.replace("intranet", "missing") == missing


@pytest.mark.parametrize("target", ["http://127.0.0.1:8700/x", "http://intranet.test/x", "file:///etc/passwd"])
async def test_redirect_to_an_internal_address_is_refused(fetch, serve, target):
    def handler(request):
        if request.url.path == "/start":
            return httpx.Response(302, headers={"location": target})
        return httpx.Response(200, text="SECRET")

    dialled = serve(handler)
    result = await fetch(url="https://site.test/start")
    assert result.startswith("Error:")
    assert "SECRET" not in result
    assert dialled == [(PUBLIC, "site.test", "/start")]


async def test_public_redirects_are_followed_with_cookies(fetch, serve):
    def handler(request):
        if request.url.path == "/start":
            return httpx.Response(301, headers={"location": "/next", "set-cookie": "seen=1"})
        if request.url.path == "/next":
            assert request.headers.get("cookie") == "seen=1"
            return httpx.Response(302, headers={"location": "https://other.test/end"})
        assert "cookie" not in request.headers
        return httpx.Response(200, text="arrived")

    dialled = serve(handler)
    assert (await fetch(url="https://site.test/start")).endswith("arrived")
    assert [host for _, host, _ in dialled] == ["site.test", "site.test", "other.test"]


async def test_redirect_loop_stops(fetch, serve):
    dialled = serve(lambda request: httpx.Response(302, headers={"location": "/again"}))
    result = await fetch(url="https://site.test/")
    assert result.startswith("Error:") and "redirected" in result
    assert len(dialled) == public_fetch.MAX_REDIRECTS + 1


async def test_endless_body_is_cut_off(fetch, serve, monkeypatch):
    monkeypatch.setattr(public_fetch, "MAX_PAGE_BYTES", 1000)
    sent = 0

    async def endless():
        nonlocal sent
        while True:
            sent += 100
            yield b"x" * 100

    serve(lambda request: httpx.Response(200, content=endless()))
    result = await fetch(url="https://site.test/")
    assert result.count("x") == 1000
    assert sent <= 1200
    assert result.endswith("... (truncated)")


async def test_page_of_exactly_the_limit_is_not_called_truncated(fetch, serve, monkeypatch):
    monkeypatch.setattr(public_fetch, "MAX_PAGE_BYTES", 1000)
    serve(lambda request: httpx.Response(200, content=_chunks(b"x" * 1000)))
    assert (await fetch(url="https://site.test/")).endswith("x")


async def test_page_cut_inside_a_script_says_so_and_shows_no_code(fetch, serve, monkeypatch):
    monkeypatch.setattr(public_fetch, "MAX_PAGE_BYTES", 1000)
    page = "<p>Intro</p><script>" + "var a=1;" * 500 + "</script><p>Article</p>"
    serve(lambda request: httpx.Response(200, html=page))
    result = await fetch(url="https://site.test/")
    assert "Intro" in result and "var a" not in result
    assert result.endswith("... (truncated)")


def _encoded(body, encoding):
    # Compressed bytes split across chunks, as they arrive from a socket.
    middle = len(body) // 2
    return httpx.Response(
        200,
        headers={"content-type": "text/plain", "content-encoding": encoding},
        content=_chunks(body[:middle], body[middle:]),
    )


async def test_gzip_page_is_read(fetch, serve):
    serve(lambda request: _encoded(gzip.compress(b"compressed hello"), "gzip"))
    assert (await fetch(url="https://site.test/")).endswith("compressed hello")


async def test_compression_bomb_does_not_fill_memory(fetch, serve):
    bomb = gzip.compress(b"x" * (100 * 1024 * 1024))
    serve(lambda request: _encoded(bomb, "gzip"))
    tracemalloc.start()
    try:
        result = await fetch(url="https://site.test/")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert result.endswith("... (truncated)")
    assert peak < 40 * 1024 * 1024


@pytest.mark.parametrize("encoding", ["gzip, gzip", "br"])
async def test_unrequested_compression_is_refused(fetch, serve, encoding):
    serve(lambda request: _encoded(gzip.compress(gzip.compress(b"x")), encoding))
    assert (await fetch(url="https://site.test/")).startswith("Error:")


async def test_damaged_gzip_is_an_error(fetch, serve):
    serve(lambda request: _encoded(b"not gzip at all", "gzip"))
    assert "damaged" in await fetch(url="https://site.test/")


@pytest.mark.parametrize("piece", ["<script ", "<style>", "<", "<a ", "</script", "<script></style>"])
async def test_hostile_html_is_converted_quickly(fetch, serve, piece):
    page = piece * (2 * 1024 * 1024 // len(piece))
    serve(lambda request: httpx.Response(200, html=page))
    started = time.perf_counter()
    await asyncio.wait_for(fetch(url="https://site.test/"), 20)
    assert time.perf_counter() - started < 10


async def test_failure_mentions_a_proxy_only_when_one_is_set(fetch, serve, monkeypatch):
    def handler(request):
        raise httpx.ConnectError("unreachable", request=request)

    serve(handler)
    assert "proxy" not in await fetch(url="https://site.test/")
    monkeypatch.setattr("urllib.request.getproxies", lambda: {"https": "http://proxy.test:3128"})
    assert "proxy" in await fetch(url="https://site.test/")


async def test_tls_name_is_the_encoded_domain(fetch, serve, monkeypatch):
    monkeypatch.setitem(DNS, "xn--fa-hia.test", [PUBLIC])
    seen = []

    def handler(request):
        seen.append((request.extensions["sni_hostname"], request.headers["host"]))
        return httpx.Response(200, text="ok")

    serve(handler)
    await fetch(url="https://faß.test/")
    assert seen == [("xn--fa-hia.test", "xn--fa-hia.test")]


async def test_slow_site_is_abandoned(fetch, serve, monkeypatch):
    monkeypatch.setattr(public_fetch, "TOTAL_TIMEOUT_SECONDS", 0.05)

    async def drip():
        while True:
            await asyncio.sleep(0.01)
            yield b"x"

    serve(lambda request: httpx.Response(200, content=drip()))
    result = await asyncio.wait_for(fetch(url="https://site.test/"), 5)
    assert result.startswith("Error:") and "too long" in result


async def test_page_charset_is_respected(fetch, serve):
    serve(
        lambda request: httpx.Response(
            200, content="สวัสดี".encode("tis-620"), headers={"content-type": "text/plain; charset=tis-620"}
        )
    )
    assert (await fetch(url="https://site.test/")).endswith("สวัสดี")
