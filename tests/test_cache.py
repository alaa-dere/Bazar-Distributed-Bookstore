import sys
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import Mock

import pytest
import requests
from flask import Flask

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from frontend.catalog_routes import catalog_blueprint
from frontend.order_routes import order_blueprint


def reply(quantity=5, status=200):
    response = Mock(status_code=status)
    response.json.return_value = (
        {"title": "RPCs for Noobs", "quantity": quantity, "price": 50.0}
        if status == 200 else {"error": "Catalog error"}
    )
    return response


@pytest.fixture
def app(monkeypatch, request):
    monkeypatch.delenv("CACHE_ENABLED", raising=False)
    if hasattr(request, "param"):
        monkeypatch.setenv("CACHE_ENABLED", request.param)
    app = Flask(__name__)
    app.testing = True
    app.register_blueprint(catalog_blueprint)
    app.register_blueprint(order_blueprint)
    return app


@pytest.fixture
def backend(monkeypatch):
    get = Mock(return_value=reply())
    monkeypatch.setattr(requests, "get", get)
    return get


def test_miss_then_hit(app, backend, capsys):
    client = app.test_client()
    first = client.get("/info/2")
    second = client.get("/info/2")
    assert first.status_code == second.status_code == 200
    assert first.data == second.data
    assert second.get_json() == backend.return_value.json.return_value
    backend.assert_called_once()
    cache = app.extensions["book_cache"]
    assert cache.stats() == {"hits": 1, "misses": 1, "invalidations": 0}
    cache.invalidate(2)
    log = capsys.readouterr().out
    for event in ("MISS", "STORE", "HIT", "INVALIDATE"):
        assert f"CACHE {event}" in log


def test_invalidate_one_book(app, backend):
    client = app.test_client()
    client.get("/info/1")
    client.get("/info/2")
    cache = app.extensions["book_cache"]
    cache.invalidate(2)
    backend.return_value = reply(4)
    assert client.get("/info/2").get_json()["quantity"] == 4
    assert client.get("/info/1").get_json()["quantity"] == 5
    assert backend.call_count == 3
    assert cache.stats()["invalidations"] == 1


@pytest.mark.parametrize("app", ["false"], indirect=True)
def test_disabled(app, backend):
    client = app.test_client()
    for _ in range(2):
        assert client.get("/info/2").status_code == 200
    assert backend.call_count == 2
    assert app.extensions["book_cache"].stats() == {
        "hits": 0, "misses": 0, "invalidations": 0
    }


@pytest.mark.parametrize("status", [404, 500, 503, 504])
def test_errors_are_retried(app, backend, status):
    backend.side_effect = [reply(status=status), reply()]
    client = app.test_client()
    assert client.get("/info/2").status_code == status
    assert client.get("/info/2").status_code == 200
    assert backend.call_count == 2


def test_purchase_invalidates_and_always_forwards(app, backend, monkeypatch):
    post = Mock(return_value=Mock(status_code=200))
    post.return_value.json.return_value = {"status": "success"}
    monkeypatch.setattr(requests, "post", post)
    client = app.test_client()
    client.get("/info/2")
    for _ in range(2):
        assert client.post("/purchase/2").status_code == 200
    assert post.call_count == 2
    backend.return_value = reply(3)
    assert client.get("/info/2").get_json()["quantity"] == 3


def test_concurrent_requests(app, backend):
    barrier = Barrier(6)

    def fetch(*args, **kwargs):
        barrier.wait(timeout=5)
        return reply()

    def read():
        return app.test_client().get("/info/2").get_json()["quantity"]

    backend.side_effect = fetch
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(read) for _ in range(6)]
        assert all(f.result() == 5 for f in futures)
        assert list(pool.map(lambda _: read(), range(12))) == [5] * 12
    assert backend.call_count == 6
    assert app.extensions["book_cache"].stats() == {
        "hits": 12, "misses": 6, "invalidations": 0
    }


def test_invalidation_during_request(app, backend):
    started = Event()
    release = Event()

    def delayed(*args, **kwargs):
        started.set()
        assert release.wait(timeout=5)
        return reply(5)

    backend.side_effect = delayed
    client = app.test_client()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(app.test_client().get, "/info/2")
        try:
            assert started.wait(timeout=5)
            app.extensions["book_cache"].invalidate(2)
            backend.side_effect = None
            backend.return_value = reply(4)
            assert client.get("/info/2").get_json()["quantity"] == 4
        finally:
            release.set()
        assert pending.result().get_json()["quantity"] == 5

    assert client.get("/info/2").get_json()["quantity"] == 4
    assert backend.call_count == 2
