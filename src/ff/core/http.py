"""A small cached, retrying JSON-over-HTTP client.

Why this exists:
  * Sleeper asks callers to stay under 1000 req/min and to fetch the ~15MB
    players file at most once a day. A disk cache with per-endpoint TTLs makes
    that automatic.
  * Both public APIs occasionally 429/5xx; urllib3's Retry handles backoff.

The cache is keyed by URL+params and stored as plain JSON under FF_HOME/cache,
so it is inspectable and trivially clearable (`rm -rf .ff/cache`).
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Union
from urllib.parse import urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from ff.core.config import atomic_write, cache_dir

DEFAULT_TIMEOUT = 30  # seconds
_MAX_REDIRECTS = 5


def _is_public_ip(ip: Union[ipaddress.IPv4Address, ipaddress.IPv6Address]) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_public_host(hostname: str, port: int = 443) -> None:
    """Reject literal IPs or DNS resolutions pointing to non-public addresses."""
    host = hostname.strip().strip("[]")
    if not host:
        raise ValueError("Missing hostname in URL")

    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if not _is_public_ip(literal_ip):
            raise ValueError(f"Refusing request to non-public IP address: {host}")
        return

    try:
        addrinfos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        # Offline / unresolvable host: let requests handle connection errors or
        # mocked HTTP responses without making any real network connection.
        return

    for _, _, _, _, sockaddr in addrinfos:
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        resolved_ip = ipaddress.ip_address(raw_ip)
        if not _is_public_ip(resolved_ip):
            raise ValueError(
                f"Refusing request to {host!r}: resolved to non-public IP {raw_ip}"
            )


def _check_url_public_ip(url: str) -> None:
    parsed = urlparse(url)
    host = parsed.hostname
    if not host:
        raise ValueError(f"Missing hostname in URL: {url!r}")
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    validate_public_host(host, port)


def _build_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=4,
        backoff_factor=0.5,  # 0.5, 1, 2, 4s between tries
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET"]),
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": "ff/0.1 (+https://github.com/savvides/ff)"})
    return session


_SESSION: Optional[requests.Session] = None


def _session() -> requests.Session:
    global _SESSION
    if _SESSION is None:
        _SESSION = _build_session()
    return _SESSION


def _cache_file(url: str, params: Optional[Dict[str, Any]]) -> Path:
    key = url + "?" + json.dumps(params or {}, sort_keys=True)
    digest = hashlib.sha256(key.encode()).hexdigest()[:24]
    return cache_dir() / f"{digest}.json"


def _fresh(path: Path, ttl: Optional[float]) -> bool:
    if not path.exists():
        return False
    if ttl is None:  # cache forever once written
        return True
    return (time.time() - path.stat().st_mtime) < ttl


def _fetch_once(
    url: str,
    *,
    params: Optional[Dict[str, Any]],
    timeout: int,
    retries: bool,
    allow_redirects: bool,
) -> requests.Response:
    if retries:
        return _session().get(
            url, params=params, timeout=timeout, allow_redirects=allow_redirects
        )
    return requests.get(
        url,
        params=params,
        headers={"User-Agent": "ff/0.1 (+https://github.com/savvides/ff)"},
        timeout=timeout,
        allow_redirects=allow_redirects,
    )


def _fetch_with_safe_redirects(
    url: str,
    *,
    params: Optional[Dict[str, Any]],
    timeout: int,
    retries: bool,
    url_validator: Optional[Callable[[str], str]],
    allow_redirects: bool,
    block_private_ips: bool,
) -> requests.Response:
    current_url = url
    current_params = params
    for _ in range(_MAX_REDIRECTS + 1):
        if block_private_ips:
            _check_url_public_ip(current_url)
        resp = _fetch_once(
            current_url,
            params=current_params,
            timeout=timeout,
            retries=retries,
            allow_redirects=False,
        )
        if not getattr(resp, "is_redirect", False):
            return resp
        location = resp.headers.get("location")
        if not location:
            return resp
        if not allow_redirects:
            raise ValueError(f"Redirects are disabled for {current_url!r}")
        next_url = urljoin(current_url, location)
        if url_validator is not None:
            next_url = url_validator(next_url)
        current_url = next_url
        current_params = None
    raise requests.exceptions.TooManyRedirects(
        f"Exceeded {_MAX_REDIRECTS} redirects for {url!r}"
    )


def get_json(
    url: str,
    params: Optional[Dict[str, Any]] = None,
    *,
    ttl: Optional[float] = 3600.0,
    timeout: int = DEFAULT_TIMEOUT,
    use_cache: bool = True,
    retries: bool = True,
    url_validator: Optional[Callable[[str], str]] = None,
    allow_redirects: bool = True,
    block_private_ips: bool = False,
) -> Any:
    """GET `url` and return parsed JSON, served from disk cache when fresh.

    ttl: seconds the cached copy stays valid. None = never expires until cleared.
         Pass ttl=0 / use_cache=False to force a live fetch.
    retries: set False for latency-bounded calls (e.g. news) to skip the 4-retry backoff.
    url_validator: optional callable validating/normalizing URLs (and every redirect target).
    allow_redirects: set False to reject 3xx redirect responses instead of following them.
    block_private_ips: set True to reject hostnames resolving to non-public IP addresses.
    """
    if url_validator is not None:
        url = url_validator(url)

    cache_path = _cache_file(url, params)
    # Delegate freshness entirely to _fresh: it returns True for ttl=None
    # (cache forever) and False for ttl=0 (force live). Guarding on `and ttl`
    # here would wrongly skip the cache when ttl is None.
    if use_cache and _fresh(cache_path, ttl):
        try:
            return json.loads(cache_path.read_text())
        except (ValueError, OSError):
            # A corrupt/unreadable cache entry must not surface as an error
            # (it would be misreported as a bad config). Ignore it and refetch.
            pass

    if url_validator is None and allow_redirects and not block_private_ips:
        if retries:
            resp = _session().get(url, params=params, timeout=timeout)
        else:
            resp = requests.get(
                url,
                params=params,
                headers={"User-Agent": "ff/0.1 (+https://github.com/savvides/ff)"},
                timeout=timeout,
            )
    else:
        resp = _fetch_with_safe_redirects(
            url,
            params=params,
            timeout=timeout,
            retries=retries,
            url_validator=url_validator,
            allow_redirects=allow_redirects,
            block_private_ips=block_private_ips,
        )

    resp.raise_for_status()
    data = resp.json()

    if use_cache:
        atomic_write(cache_path, json.dumps(data))
    return data


BROWSER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"


def get_text(url: str, *, ttl: Optional[float] = 3600.0, timeout: int = DEFAULT_TIMEOUT) -> str:
    """GET `url` as text (HTML/JS) with the same disk cache as get_json.

    Sends a browser User-Agent (the calculator sites reject bare clients) and falls
    back to curl on an SSL error: Apple's Command Line Tools Python links LibreSSL
    2.8.3, which cannot do the TLS 1.3 some of these sites require. No retrying
    session here: its backoff would spend ~8s retrying a handshake that cannot work
    before the curl fallback runs.
    """
    cache_path = _cache_file(url, None)
    if _fresh(cache_path, ttl):
        try:
            return cache_path.read_text()
        except (ValueError, OSError):
            pass
    try:
        resp = requests.get(url, headers={"User-Agent": BROWSER_UA}, timeout=timeout)
        resp.raise_for_status()
        body = resp.text
    except requests.exceptions.SSLError as ssl_err:
        try:
            res = subprocess.run(["curl", "-sfL", "--compressed", "-A", BROWSER_UA, url],
                                 capture_output=True, text=True, timeout=timeout, check=True)
            body = res.stdout
        except (subprocess.SubprocessError, FileNotFoundError) as err:
            raise requests.exceptions.RequestException(
                f"Failed to fetch {url} via curl fallback after SSL error ({ssl_err}): {err}"
            ) from err
    atomic_write(cache_path, body)
    return body
