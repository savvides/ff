"""core/http cache behavior: freshness, the cache-forever and force-live paths,
and per-params keying. This is the mechanism that keeps us under Sleeper's rate
limit and keeps in-season data fresh, so it gets real coverage."""

import os
import time

import pytest
import responses

from ff.core import http
from ff.core.http import get_json

URL = "https://example.test/data"


@responses.activate
def test_fresh_entry_served_from_cache():
    responses.add(responses.GET, URL, json={"v": 1}, status=200)
    assert get_json(URL, ttl=100) == {"v": 1}
    assert get_json(URL, ttl=100) == {"v": 1}
    assert len(responses.calls) == 1  # second served from disk


@responses.activate
def test_expired_entry_refetches():
    responses.add(responses.GET, URL, json={"v": 1}, status=200)
    responses.add(responses.GET, URL, json={"v": 2}, status=200)
    assert get_json(URL, ttl=100) == {"v": 1}
    path = http._cache_file(URL, None)
    old = time.time() - 1000
    os.utime(path, (old, old))  # backdate the cache file past its TTL
    assert get_json(URL, ttl=100) == {"v": 2}
    assert len(responses.calls) == 2


@responses.activate
def test_ttl_none_caches_forever():
    responses.add(responses.GET, URL, json={"v": 1}, status=200)
    assert get_json(URL, ttl=None) == {"v": 1}
    path = http._cache_file(URL, None)
    old = time.time() - 10 ** 9
    os.utime(path, (old, old))
    assert get_json(URL, ttl=None) == {"v": 1}  # never expires
    assert len(responses.calls) == 1


@responses.activate
def test_use_cache_false_always_live_and_never_writes():
    responses.add(responses.GET, URL, json={"v": 1}, status=200)
    responses.add(responses.GET, URL, json={"v": 2}, status=200)
    assert get_json(URL, use_cache=False) == {"v": 1}
    assert get_json(URL, use_cache=False) == {"v": 2}
    assert len(responses.calls) == 2
    assert not http._cache_file(URL, None).exists()


@responses.activate
def test_corrupt_cache_refetches_instead_of_raising():
    responses.add(responses.GET, URL, json={"v": 1}, status=200)
    responses.add(responses.GET, URL, json={"v": 2}, status=200)
    assert get_json(URL, ttl=100) == {"v": 1}
    http._cache_file(URL, None).write_text("{ not valid json")  # corrupt it
    assert get_json(URL, ttl=100) == {"v": 2}  # silently refetched, no raise
    assert len(responses.calls) == 2


@responses.activate
def test_distinct_params_distinct_cache_files():
    responses.add(responses.GET, URL, json={"v": "a"}, status=200)
    responses.add(responses.GET, URL, json={"v": "b"}, status=200)
    a = get_json(URL, params={"p": 1})
    b = get_json(URL, params={"p": 2})
    assert a != b
    assert http._cache_file(URL, {"p": 1}) != http._cache_file(URL, {"p": 2})


@responses.activate
def test_http_error_raises():
    import requests
    responses.add(responses.GET, URL, body="not found", status=404)
    with pytest.raises(requests.exceptions.HTTPError):
        get_json(URL, use_cache=False)


@responses.activate
def test_non_json_body_raises():
    responses.add(responses.GET, URL, body="<html>nope</html>", status=200,
                  content_type="text/html")
    with pytest.raises(ValueError):
        get_json(URL, use_cache=False)


@responses.activate
def test_get_json_retries_on_5xx_and_succeeds():
    responses.add(responses.GET, URL, status=500)
    responses.add(responses.GET, URL, status=502)
    responses.add(responses.GET, URL, status=503)
    responses.add(responses.GET, URL, json={"v": 1}, status=200)

    assert get_json(URL, use_cache=False) == {"v": 1}
    assert len(responses.calls) == 4


@responses.activate
def test_get_json_retries_on_429_and_succeeds():
    responses.add(responses.GET, URL, status=429)
    responses.add(responses.GET, URL, json={"v": 2}, status=200)

    assert get_json(URL, use_cache=False) == {"v": 2}
    assert len(responses.calls) == 2


@responses.activate
def test_get_json_raises_retry_error_after_max_retries():
    import requests
    # default total=4 retries + 1 initial = 5 calls
    for _ in range(5):
        responses.add(responses.GET, URL, status=500)

    with pytest.raises(requests.exceptions.RetryError):
        get_json(URL, use_cache=False)

    assert len(responses.calls) == 5


@responses.activate
def test_ttl_zero_forces_live_fetch():
    responses.add(responses.GET, URL, json={"v": 1}, status=200)
    responses.add(responses.GET, URL, json={"v": 2}, status=200)

    assert get_json(URL, ttl=100) == {"v": 1}
    assert len(responses.calls) == 1

    # ttl=0 forces live fetch despite cache existing and being fresh
    assert get_json(URL, ttl=0) == {"v": 2}
    assert len(responses.calls) == 2


def test_timeout_parameter_passed_to_requests(monkeypatch):
    import requests

    class MockResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"v": 1}

    called = False

    def mock_get(*args, **kwargs):
        nonlocal called
        called = True
        assert kwargs.get("timeout") == 5
        return MockResponse()

    monkeypatch.setattr(requests.Session, "get", mock_get)

    get_json(URL, use_cache=False, timeout=5)
    assert called


def test_curl_fallback_error_raises_request_exception(monkeypatch):
    import subprocess
    import requests
    from ff.core.http import get_text

    def mock_requests_get(*args, **kwargs):
        raise requests.exceptions.SSLError("SSL handshake failed")

    def mock_subprocess_run(*args, **kwargs):
        raise subprocess.CalledProcessError(returncode=22, cmd="curl", output="", stderr="404 Not Found")

    monkeypatch.setattr(requests, "get", mock_requests_get)
    monkeypatch.setattr(subprocess, "run", mock_subprocess_run)

    with pytest.raises(requests.exceptions.RequestException):
        get_text("https://example.test/failing", ttl=0)


@responses.activate
def test_get_json_allow_redirects_false_rejects_302():
    responses.add(
        responses.GET,
        URL,
        status=302,
        headers={"Location": "https://example.test/other"},
    )
    with pytest.raises(ValueError, match="Redirects are disabled"):
        get_json(URL, use_cache=False, retries=False, allow_redirects=False)
    assert len(responses.calls) == 1


@responses.activate
def test_get_json_url_validator_checks_redirects():
    safe_target = "https://example.test/final"
    responses.add(responses.GET, URL, status=302, headers={"Location": "/final"})
    responses.add(responses.GET, safe_target, json={"ok": True}, status=200)

    def only_example_test(u: str) -> str:
        if not u.startswith("https://example.test/"):
            raise ValueError(f"blocked {u}")
        return u

    assert get_json(URL, use_cache=False, retries=False, url_validator=only_example_test) == {
        "ok": True
    }
    assert len(responses.calls) == 2

    responses.reset()
    responses.add(
        responses.GET,
        URL,
        status=302,
        headers={"Location": "http://127.0.0.1:8080/internal"},
    )
    with pytest.raises(ValueError, match="blocked"):
        get_json(URL, use_cache=False, retries=False, url_validator=only_example_test)
    assert len(responses.calls) == 1
    assert not http._cache_file(URL, None).exists()


@responses.activate
def test_get_json_block_private_ips_rejects_literal_and_resolved(monkeypatch):
    import socket

    for bad_url in (
        "http://127.0.0.1/internal",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/internal",
        "http://[::ffff:127.0.0.1]/internal",
    ):
        with pytest.raises(ValueError, match="non-public IP"):
            get_json(bad_url, use_cache=False, retries=False, block_private_ips=True)
    assert len(responses.calls) == 0

    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(ValueError, match="non-public IP"):
        get_json(URL, use_cache=False, retries=False, block_private_ips=True)
    assert len(responses.calls) == 0



