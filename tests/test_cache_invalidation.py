"""Exercise the registered frontend routes without running backend services."""

import runpy
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
import requests

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
INVALIDATE = "/cache/invalidate/2"


@pytest.fixture
def app(monkeypatch):
    monkeypatch.syspath_prepend(str(FRONTEND))
    monkeypatch.setenv("CACHE_ENABLED", "true")
    app = runpy.run_path(str(FRONTEND / "app.py"))["app"]
    app.testing = True
    return app


def book(quantity):
    response = Mock(status_code=200)
    response.json.return_value = {"title": "RPCs for Noobs", "quantity": quantity}
    return response


def test_invalidate_and_refetch(app, monkeypatch):
    get = Mock(side_effect=[book(5), book(4)])
    monkeypatch.setattr(requests, "get", get)
    client = app.test_client()
    assert client.get("/health").status_code == 200
    assert client.get("/info/2").get_json()["quantity"] == 5
    assert client.get("/info/2").get_json()["quantity"] == 5
    result = client.post(INVALIDATE)
    assert result.status_code == 200
    assert result.get_json() == {"status": "invalidated", "book_id": 2}
    assert client.get("/info/2").get_json()["quantity"] == 4
    assert get.call_count == 2
    assert client.get("/cache/stats").get_json() == {
        "hits": 1, "misses": 2, "invalidations": 1
    }


def test_repeat_uncached_invalidation(app):
    client = app.test_client()
    for _ in range(2):
        result = client.post(INVALIDATE)
        assert result.status_code == 200
        assert result.get_json() == {"status": "invalidated", "book_id": 2}
    assert client.get("/cache/stats").get_json()["invalidations"] == 2


@pytest.mark.parametrize("value", ["0", "-2", "abc", "1.5"])
def test_invalid_id(app, value):
    response = app.test_client().post(f"/cache/invalidate/{value}")
    assert response.status_code == 400
    assert "error" in response.get_json()
    assert app.extensions["book_cache"].stats()["invalidations"] == 0


def test_methods(app):
    client = app.test_client()
    assert client.get(INVALIDATE).status_code == 405
    assert client.put(INVALIDATE).status_code == 405
    assert client.post("/cache/stats").status_code == 405
    assert client.post("/cache/invalidate/").status_code == 404


def test_invalidation_error(app, monkeypatch, caplog):
    cache = app.extensions["book_cache"]
    monkeypatch.setattr(cache, "invalidate", Mock(side_effect=RuntimeError("failed")))
    response = app.test_client().post(INVALIDATE)
    assert response.status_code == 500
    assert response.get_json() == {"error": "Cache invalidation failed"}
    assert "Cache invalidation failed for book 2" in caplog.text


def test_invalidate_during_read(app, monkeypatch):
    started = Event()
    release = Event()

    def fetch(*args, **kwargs):
        if not started.is_set():
            started.set()
            assert release.wait(timeout=5)
            return book(5)
        return book(4)

    get = Mock(side_effect=fetch)
    monkeypatch.setattr(requests, "get", get)
    client = app.test_client()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(app.test_client().get, "/info/2")
        try:
            assert started.wait(timeout=5)
            assert client.post(INVALIDATE).status_code == 200
            assert client.get("/info/2").get_json()["quantity"] == 4
        finally:
            release.set()
        assert pending.result().get_json()["quantity"] == 5

    assert client.get("/info/2").get_json()["quantity"] == 4
    assert get.call_count == 2
