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


def test_session_concurrent_init_is_thread_safe_and_sized_for_workers(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    build_calls = 0
    build_lock = threading.Lock()
    orig_build = http._build_session

    def counting_build():
        nonlocal build_calls
        # Small pause widens the race window if _session() is not locked.
        time.sleep(0.01)
        with build_lock:
            build_calls += 1
        return orig_build()

    monkeypatch.setattr(http, "_SESSION", None)
    monkeypatch.setattr(http, "_build_session", counting_build)

    barrier = threading.Barrier(8, timeout=2.0)

    def fetch_session(_: int):
        barrier.wait()
        return http._session()

    with ThreadPoolExecutor(max_workers=8) as pool:
        sessions = list(pool.map(fetch_session, range(8)))

    assert build_calls == 1
    assert len({id(s) for s in sessions}) == 1
    https_adapter = sessions[0].get_adapter("https://api.sleeper.app/v1/state/nfl")
    http_adapter = sessions[0].get_adapter("http://example.test")
    assert https_adapter._pool_maxsize >= 8
    assert http_adapter._pool_maxsize >= 8


def test_get_json_concurrent_writes_and_reads_are_thread_safe(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import json
    import threading
    import requests

    class MockResponse:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    def mock_get(self, url, params=None, timeout=None):
        return MockResponse({"url": url, "params": params})

    monkeypatch.setattr(requests.Session, "get", mock_get)

    # Mix shared URLs (concurrent writes to same cache file) and distinct URLs.
    urls = [f"https://example.test/item/{i % 4}" for i in range(16)]
    barrier = threading.Barrier(8, timeout=2.0)

    def worker(idx: int):
        if idx < 8:
            barrier.wait()
        return get_json(urls[idx], ttl=3600)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, range(16)))

    for url, res in zip(urls, results):
        assert res == {"url": url, "params": None}
        cache_path = http._cache_file(url, None)
        assert cache_path.exists()
        assert json.loads(cache_path.read_text()) == {"url": url, "params": None}



