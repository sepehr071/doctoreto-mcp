"""Shared async HTTP client for the Doctoreto APIs.

Every tool goes through `fetch`, which caps concurrency, sends the `app-version` header (some routes answer
HTTP 426 "you must update" without it), unwraps the `{items, message, errors}` envelope and turns HTTP failures
into `ToolError` messages the model can act on.
"""

from __future__ import annotations

import asyncio
import copy
import os
import random
import re
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
from httpx_curl_cffi import AsyncCurlTransport
from mcp.server.mcpserver.exceptions import ToolError

API = "https://api.doctoreto.com/api/web/patient/v1"
ROOT = "https://api.doctoreto.com"  # center search and map live here, without the /api/... prefix
SITE = "https://doctoreto.com"
STATICS = "https://statics.doctoreto.com"  # image proxy for s3:// avatar paths
BLOG = f"{SITE}/blog/"

HEADERS = {
    # User-Agent, sec-ch-ua and TLS come from the impersonated Chrome profile (see _get_client).
    "Accept": "application/json",
    "Accept-Language": "fa-IR,fa;q=0.9,en;q=0.8",
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "priority": "u=1, i",
}

MAX_CONCURRENCY = 2
JITTER = (0.15, 0.6)  # seconds before each upstream call
MAX_RETRIES = 2
RETRY_DELAY = 0.5
MAX_RETRY_WAIT = 10  # cap for Retry-After and backoff, seconds

_transport: httpx.AsyncBaseTransport | None = None
_client: httpx.AsyncClient | None = None
_limit: asyncio.Semaphore | None = None
_proxy_index = 0
_retired: set[asyncio.Task] = set()
_browser_lock: asyncio.Lock | None = None
_cleared: tuple[httpx.AsyncClient, float] | None = None
_cache: dict[tuple, tuple[float, Any]] = {}  # (url, sorted params) -> (expires, body), for static lookups only


class _XhrTransport(AsyncCurlTransport):
    """The Chrome profile sends navigation-only headers; a None value makes curl drop them (API calls are XHR)."""

    def _create_request_params(self, req: httpx.Request) -> dict[str, Any]:
        p = super()._create_request_params(req)
        p["headers"] = [*p["headers"], (b"upgrade-insecure-requests", None), (b"sec-fetch-user", None)]
        return p


class ApiError(ToolError):
    """A failed upstream call; `status` is the HTTP status (None for network errors)."""

    def __init__(self, message: str, status: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def set_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    """Swap the transport (tests use httpx.MockTransport). Drops the current client."""
    global _transport, _client, _limit, _proxy_index, _browser_lock, _cleared
    _transport, _client, _limit, _proxy_index, _browser_lock, _cleared = transport, None, None, 0, None, None
    _cache.clear()


def _proxies() -> list[str]:
    """DOCTORETO_MCP_PROXY: one proxy URL, or a comma-separated list used one at a time."""
    return [p.strip() for p in os.environ.get("DOCTORETO_MCP_PROXY", "").split(",") if p.strip()]


# Plain CDN error pages are not challenges; only a page that carries a bot-check marker is.
_CHALLENGE = re.compile(r"just a moment|captcha|challenge|arvan|attention required|enable javascript", re.I)


def _is_challenge(r: httpx.Response) -> bool:
    """A bot-check page: 403/429/503 with an HTML body that carries a known challenge marker."""
    return (
        r.status_code in (403, 429, 503)
        and "html" in r.headers.get("content-type", "") + r.text[:20].lower()
        and bool(_CHALLENGE.search(r.text[:5000]))
    )


def _next_proxy(client: httpx.AsyncClient) -> None:
    """Sticky pool: move to the next proxy after a block or connect error; the next call rebuilds the client.

    Only the client that failed may rotate: a slower request that failed on an old client must not skip a good proxy.
    The old client is closed late because other requests may still be using it.
    """
    global _client, _limit, _proxy_index
    if len(_proxies()) < 2 or client is not _client:
        return
    _client, _limit, _proxy_index = None, None, _proxy_index + 1
    t = asyncio.create_task(_close_later(client))
    _retired.add(t)
    t.add_done_callback(_retired.discard)


async def _close_later(client: httpx.AsyncClient) -> None:
    await asyncio.sleep(30)  # longer than the 30 s request timeout
    await client.aclose()


def _get_client() -> tuple[httpx.AsyncClient, asyncio.Semaphore]:
    global _client, _limit
    if _client is None:
        # Direct calls are fastest; ignore system proxy settings unless the user opts in
        # with DOCTORETO_MCP_PROXY. curl_cffi presents Chrome's TLS/HTTP2 fingerprint and default headers;
        # cookies and redirects stay with httpx. The proxy goes to the transport (a client-level proxy
        # would be ignored once a transport is given).
        proxies = _proxies()
        _client = httpx.AsyncClient(
            transport=_transport
            or _XhrTransport(
                impersonate="chrome",
                default_headers=True,
                proxy=proxies[_proxy_index % len(proxies)] if proxies else None,
                max_connections=2 * MAX_CONCURRENCY,
            ),
            headers=HEADERS,
            timeout=30,
            limits=httpx.Limits(max_connections=2 * MAX_CONCURRENCY),
            follow_redirects=True,
            trust_env=False,
        )
        _limit = asyncio.Semaphore(MAX_CONCURRENCY)
    assert _limit is not None
    return _client, _limit


def _host_headers(host: str | None) -> dict[str, str]:
    """What the web app's browser sends per host: the API is cross-origin (same-site) from doctoreto.com."""
    if host == httpx.URL(SITE).host:  # the blog is same-origin; browsers omit Origin on same-origin GET
        return {"Referer": f"{SITE}/blog/", "sec-fetch-site": "same-origin"}
    return {"Origin": SITE, "Referer": f"{SITE}/", "sec-fetch-site": "same-site", "app-version": "2.0.0"}


async def fetch(url: str, params: dict[str, Any] | None = None, ttl: float = 0, *, html_page: bool = False) -> Any:
    """GET an endpoint and return parsed JSON, or a public magazine page as HTML.

    `ttl` (seconds) caches the body for static lookups (specialities, cities, insurances); callers get a copy.
    A timeout, network error, 5xx or 429 is retried up to MAX_RETRIES times with jittered exponential backoff,
    or after Retry-After when sent (every call is an idempotent GET). Other 4xx (403 too) are never retried.
    """
    params = {k: v for k, v in (params or {}).items() if v is not None}
    key = (url, tuple(sorted((k, str(v)) for k, v in params.items())), html_page)
    if ttl and (hit := _cache.get(key)) and hit[0] > time.monotonic():
        return copy.deepcopy(hit[1])
    for attempt in range(MAX_RETRIES + 1):
        try:
            body = await _get(url, params, html_page=html_page)
            break
        except ApiError as e:
            if attempt == MAX_RETRIES or (e.status is not None and e.status < 500 and e.status != 429):
                raise
            wait = e.retry_after if e.retry_after is not None else RETRY_DELAY * 2**attempt * random.uniform(1, 1.5)
            await asyncio.sleep(min(wait, MAX_RETRY_WAIT))
    if ttl:
        _cache[key] = (time.monotonic() + ttl, copy.deepcopy(body))
    return body


async def _send(
    client: httpx.AsyncClient, limit: asyncio.Semaphore, url: str, params: dict[str, Any], host, *, html_page: bool
):
    try:
        async with limit:
            await asyncio.sleep(random.uniform(*JITTER))
            headers = _host_headers(host)
            if html_page:
                headers.update({"Accept": "text/html", "sec-fetch-dest": "document", "sec-fetch-mode": "navigate"})
            return await client.get(url, params=params, headers=headers, follow_redirects=not html_page)
    except httpx.TimeoutException as e:
        raise ApiError(f"{host} did not answer in time. Try again in a moment.") from e
    except httpx.RequestError as e:
        if isinstance(e, httpx.ConnectError | httpx.ProxyError):
            _next_proxy(client)
        raise ApiError(
            f"Could not reach {host} ({type(e).__name__}). Check the internet connection, or set DOCTORETO_MCP_PROXY."
        ) from e


async def _browser_cookies(proxy: str | None) -> list[dict[str, Any]]:
    """Open the home page in headless patchright, wait for the challenge to clear, return the cookies."""
    try:
        from patchright.async_api import async_playwright
    except ImportError as e:
        raise ApiError(
            "Doctoreto served a bot-check page. Install the browser extra (`pip install doctoreto-mcp[browser]`, or "
            "`uvx --with patchright==1.63.0 doctoreto-mcp`) and run `patchright install chromium`.",
            403,
        ) from e
    u = httpx.URL(proxy) if proxy else None
    opts = u and {"server": f"{u.scheme}://{u.host}:{u.port}", "username": u.username, "password": u.password}
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, proxy=opts)
        try:
            page = await browser.new_page()
            await page.goto(SITE, wait_until="domcontentloaded", timeout=30_000)
            await page.wait_for_function(
                "!/just a moment|access denied|attention required|arvancloud/i.test(document.title)", timeout=30_000
            )
            return await browser.contexts[0].cookies()
        finally:
            await browser.close()


async def _clear_challenge(client: httpx.AsyncClient) -> None:
    """Rung 2: let a real browser pass the bot check once and share its cookies with the httpx jar."""
    global _browser_lock, _cleared
    _browser_lock = _browser_lock or asyncio.Lock()
    async with _browser_lock:  # one browser at a time; callers that waited reuse the cookies just fetched
        if _cleared and _cleared[0] is client and time.monotonic() - _cleared[1] < 30:
            return
        proxies = _proxies()
        try:
            cookies = await _browser_cookies(proxies[_proxy_index % len(proxies)] if proxies else None)
        except ApiError:
            raise
        except Exception as e:
            raise ApiError(f"Doctoreto bot check was not cleared by the browser ({type(e).__name__}).", 403) from e
        for c in cookies:
            client.cookies.set(c["name"], c["value"], domain=c["domain"], path=c["path"])
        _cleared = (client, time.monotonic())


async def _get(url: str, params: dict[str, Any], *, html_page: bool = False) -> Any:
    client, limit = _get_client()
    host = urlsplit(url).hostname
    r = await _send(client, limit, url, params, host, html_page=html_page)
    if not html_page and _is_challenge(r):
        _next_proxy(client)
        client, limit = _get_client()
        await _clear_challenge(client)
        r = await _send(client, limit, url, params, host, html_page=html_page)
        if _is_challenge(r):
            _next_proxy(client)

    if r.status_code >= 400 or (html_page and 300 <= r.status_code < 400):
        raise ApiError(_status_message(r, host), r.status_code, _retry_after(r))
    if html_page:
        if "text/html" not in r.headers.get("content-type", ""):
            raise ApiError(f"{host} returned a non-HTML response (HTTP {r.status_code}).", r.status_code)
        return r.text
    if r.status_code == 204 or not r.content:  # some lookups answer 204 for "no data"
        return None
    try:
        body = r.json()
    except ValueError as e:
        raise ApiError(f"{host} returned a non-JSON response (HTTP {r.status_code}).", r.status_code) from e
    return unwrap(body)


def _retry_after(r: httpx.Response) -> float | None:
    """Seconds from a numeric Retry-After on a 429/503, else None (HTTP-date form is ignored)."""
    v = r.headers.get("retry-after", "")
    return float(v) if r.status_code in (429, 503) and v.replace(".", "", 1).isdigit() else None


def unwrap(body: Any) -> Any:
    """The patient API wraps every body in {items, message, errors}; return `items`."""
    if isinstance(body, dict) and "items" in body and "errors" in body:
        return body["items"]
    return body


def _status_message(r: httpx.Response, host: str | None) -> str:
    code = r.status_code
    if code == 426:
        return f"{host} wants a newer app version (HTTP 426). The API changed; please report it."
    if code == 429:
        return f"{host} is rate limiting requests (HTTP 429). Wait a minute before retrying."
    if code == 401:
        return f"{host} needs a login for this (HTTP 401). This server is read-only and cannot log in."
    detail = error_text(r)
    if code == 404:
        return f"Not found on {host} (HTTP 404){': ' + detail if detail else ''}. Check the id or slug."
    if code >= 500:
        return f"{host} had a server error (HTTP {code}): {detail}. Try again later."
    return f"{host} rejected the request (HTTP {code}): {detail}"


def error_text(r: httpx.Response) -> str:
    """The Persian message plus the first field error, e.g. 'مقادیر نامعتبر است (start_date: ...)'."""
    try:
        body = r.json()
    except ValueError:
        return r.text[:200]
    if not isinstance(body, dict):
        return str(body)[:300]
    msg = str(body.get("message") or "")
    errors = body.get("errors")
    if isinstance(errors, dict) and errors:
        field, reasons = next(iter(errors.items()))
        reason = reasons[0] if isinstance(reasons, list) and reasons else reasons
        msg = f"{msg} ({field}: {reason})" if msg else f"{field}: {reason}"
    return msg[:300]
