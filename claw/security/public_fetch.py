"""Read a web page whose URL the model chose (the web_fetch tool, both modes).

That URL can come from a user or from text inside a page the agent just read,
so it must never reach this server's own network. Every hop goes through
`PinnedTransport`, which refuses non-public addresses and dials exactly the
address it checked; redirects are followed here, one checked hop at a time.
"""

import asyncio
import urllib.request
import zlib
from dataclasses import dataclass

import httpx
from loguru import logger

from claw.security.ssrf import UnsafeUrlError, pinned_client

MAX_REDIRECTS = 10
MAX_PAGE_BYTES = 5 * 1024 * 1024
TOTAL_TIMEOUT_SECONDS = 60
# Addresses are tried one after another, so an unreachable IPv6 address must
# not use up the time the IPv4 one needs.
_TIMEOUT = httpx.Timeout(30, connect=5)


class PageFetchError(Exception):
    """Why a page could not be read, worded for the model."""


@dataclass(frozen=True)
class Page:
    status_code: int
    content_type: str
    text: str
    truncated: bool


async def fetch_public_page(url: str, *, user_agent: str) -> Page:
    """GET `url`, following redirects. The body is cut at MAX_PAGE_BYTES."""
    try:
        # httpx's own timeouts restart on every chunk, so a server that drips
        # bytes would otherwise hold the turn open indefinitely.
        async with asyncio.timeout(TOTAL_TIMEOUT_SECONDS):
            headers = {"User-Agent": user_agent, "Accept-Encoding": "gzip"}
            async with pinned_client(timeout=_TIMEOUT, headers=headers) as client:
                return await _follow(client, httpx.URL(url))
    except UnsafeUrlError as exc:
        # The detail names the internal address, so it goes to the log only.
        logger.warning("web_fetch refused a URL: {}", exc)
        raise PageFetchError(
            "this address was not found or is not on the public internet. "
            "Internal and private network addresses cannot be fetched." + _proxy_hint()
        ) from exc
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise PageFetchError("the site took too long to respond" + _proxy_hint()) from exc
    except httpx.InvalidURL as exc:
        raise PageFetchError("the URL is not valid") from exc
    except httpx.HTTPError as exc:
        raise PageFetchError(f"the request failed ({type(exc).__name__})" + _proxy_hint()) from exc


def _proxy_hint() -> str:
    """A proxy resolves names itself, so the address check could not hold
    through one. Say so, or a proxy-only server just looks offline."""
    if urllib.request.getproxies().keys() & {"http", "https", "all"}:
        return ". Note: this server is set to use an outbound proxy, which web_fetch does not support"
    return ""


async def _follow(client: httpx.AsyncClient, url: httpx.URL) -> Page:
    for _ in range(MAX_REDIRECTS + 1):
        async with client.stream("GET", url) as response:
            if response.has_redirect_location:
                url = url.join(response.headers["location"])
                continue
            body, truncated = await _read_body(response)
            return Page(
                status_code=response.status_code,
                content_type=response.headers.get("content-type", ""),
                text=body.decode(response.encoding or "utf-8", errors="replace"),
                truncated=truncated,
            )
    raise PageFetchError(f"the site redirected more than {MAX_REDIRECTS} times")


async def _read_body(response: httpx.Response) -> tuple[bytes, bool]:
    """The first MAX_PAGE_BYTES of the body, and whether there was more.

    Decompressed here rather than by httpx, which expands a whole network chunk
    before its size can be checked: a few hundred bytes can become gigabytes.
    """
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if encoding not in ("identity", "", "gzip", "x-gzip"):
        raise PageFetchError("the site sent a compressed format that was not asked for")
    gunzip = zlib.decompressobj(16 + zlib.MAX_WBITS) if "gzip" in encoding else None

    limit = MAX_PAGE_BYTES + 1
    body = bytearray()
    async for chunk in response.aiter_raw():
        if gunzip is not None:
            try:
                chunk = gunzip.decompress(chunk, limit - len(body))
            except zlib.error as exc:
                raise PageFetchError("the site sent a damaged response") from exc
        body += chunk[: limit - len(body)]
        if len(body) >= limit:
            return bytes(body[:MAX_PAGE_BYTES]), True
    return bytes(body), False
