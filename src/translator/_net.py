"""HTTP plumbing: bounded timeouts, retries, proxies.

Every network call made by this package goes through :func:`build_session`,
which guarantees a connect/read timeout. Requests are **not** retried by
default: the provider fallback chain is the retry strategy, and retrying the
same endpoint burns the lookup deadline, especially when the failure is rate
limiting (HTTP 429). ``retries`` is kept as a parameter for callers that
really want the old behaviour.
"""

from __future__ import annotations

import math
import os

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

#: Connect timeouts are capped: a TCP handshake either happens quickly or not
#: at all. The read timeout is the tunable part (``GD_TIMEOUT``).
CONNECT_TIMEOUT = 3.05
DEFAULT_READ_TIMEOUT = 5.0

#: Upper bound for the whole lookup, across all providers (``GD_DEADLINE``).
DEFAULT_DEADLINE = 12.0

#: Google's mobile endpoint returns a consent/challenge page to unknown
#: clients, so present a browser-ish UA.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

_TRANSIENT_STATUS = (408, 500, 502, 503, 504)


def _positive_float_env(name: str, default: float) -> float:
    """Read a positive float from the environment, ignoring bad values."""
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    # Reject inf/nan too: they would make the deadline or a socket timeout
    # meaningless (and ``Thread.join(inf)`` raises OverflowError).
    return value if value > 0 and math.isfinite(value) else default


def request_timeout() -> tuple[float, float]:
    """Return the ``(connect, read)`` timeout tuple for a single request."""
    read = _positive_float_env("GD_TIMEOUT", DEFAULT_READ_TIMEOUT)
    return (min(CONNECT_TIMEOUT, read), read)


def deadline_seconds() -> float:
    """Return the wall-clock budget for one lookup, across all providers."""
    return _positive_float_env("GD_DEADLINE", DEFAULT_DEADLINE)


def pick_proxies() -> dict[str, str] | None:
    """Build a requests-style proxies dict from the environment.

    ``GD_PROXY`` overrides both protocols. Otherwise the standard
    ``HTTP_PROXY`` / ``HTTPS_PROXY`` variables (upper or lower case) are
    used. Returns ``None`` when no proxy is configured.
    """
    override = os.environ.get("GD_PROXY")
    if override:
        return {"http": override, "https": override}

    http = os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")
    https = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if not http and not https:
        return None

    proxies: dict[str, str] = {}
    if http:
        proxies["http"] = http
    if https:
        proxies["https"] = https
    return proxies


def build_session(retries: int = 0) -> requests.Session:
    """Return a session with bounded timeouts and optional retries.

    ``retries`` defaults to 0 because :mod:`translator` already fails over to
    the next provider, which is bounded by the lookup deadline. Callers that
    opt into retries accept that one slow endpoint can consume more of that
    budget.
    """
    retry = Retry(
        total=retries,
        connect=retries,
        read=retries,
        status=retries,
        status_forcelist=_TRANSIENT_STATUS,
        allowed_methods=frozenset({"GET"}),
        backoff_factor=0.4,
        # No ``backoff_max`` here: it only exists in urllib3 >= 2 and
        # ``requests`` still permits urllib3 1.x.
        # Google's 429 pages carry no useful Retry-After; obeying one would
        # stall GoldenDict for seconds.
        respect_retry_after_header=False,
        # Let the caller inspect the response instead of raising deep inside
        # urllib3, so a 429 can fail over immediately. Like the status/backoff
        # fields above, this only matters when ``retries > 0``.
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)

    session = requests.Session()
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
        }
    )
    proxies = pick_proxies()
    if proxies:
        session.proxies.update(proxies)
    if os.environ.get("GD_PROXY"):
        # ``GD_PROXY`` is an explicit override. Without this, requests'
        # ``trust_env`` merges HTTP_PROXY/HTTPS_PROXY/ALL_PROXY on top of the
        # session proxies at request time (request-level settings win), so a
        # stale environment proxy would silently override GD_PROXY.
        session.trust_env = False
        # Keep the CA-bundle escape hatch that trust_env would otherwise
        # provide; corporate MITM proxies often rely on it.
        bundle = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get(
            "CURL_CA_BUNDLE"
        )
        if bundle:
            session.verify = bundle
    return session
