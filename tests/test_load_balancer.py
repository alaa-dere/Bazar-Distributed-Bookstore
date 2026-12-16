import runpy
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, call

import pytest
import requests

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"


@pytest.fixture
def make_app(monkeypatch):
    monkeypatch.syspath_prepend(str(FRONTEND))
    monkeypatch.setenv("CACHE_ENABLED", "true")
    monkeypatch.setenv("CATALOG_URL", "http://catalog:5001")
    monkeypatch.setenv("ORDER_URL", "http://order:5002")
    monkeypatch.setenv("CATALOG_REPLICAS", " http://c1/, ,http://c2 ")
    monkeypatch.setenv("ORDER_REPLICAS", "http://o1,http://o2")

    def create():
        app = runpy.run_path(str(FRONTEND / "app.py"))["app"]
        app.testing = True
        return app

    return create


@pytest.fixture
def backend(monkeypatch):
    http = Mock()
    for method in (http.get, http.post):
        method.return_value.status_code = 200
        method.return_value.json.return_value = {"ok": True}
    monkeypatch.setattr(requests, "get", http.get)
    monkeypatch.setattr(requests, "post", http.post)
    return http


def test_independent_rotation_and_cache(make_app, backend, capsys):
    client = make_app().test_client()
    client.get("/info/2")
    client.get("/info/2")
    backend.get.assert_called_once_with("http://c1/info/2", timeout=5)
    client.post("/purchase/2")
    client.get("/info/2")  # Successful purchase invalidated the cached book.
    client.get("/search/two%20words")
    client.post("/purchase/2")
    client.post("/purchase/2")
    assert backend.get.call_args_list == [
        call("http://c1/info/2", timeout=5),
        call("http://c2/info/2", timeout=5),
        call("http://c1/search/two%20words", timeout=5),
    ]
    assert backend.post.call_args_list == [
        call("http://o1/purchase/2", timeout=15),
        call("http://o2/purchase/2", timeout=15),
        call("http://o1/purchase/2", timeout=15),
    ]
    logs = capsys.readouterr().out
    assert logs.count("Catalog replica:") == 3
    assert logs.count("Order replica:") == 3


@pytest.mark.parametrize("setting", [None, " , "])
def test_lab1_fallback(make_app, backend, monkeypatch, setting):
    for key in ("CATALOG_REPLICAS", "ORDER_REPLICAS"):
        if setting is None:
            monkeypatch.delenv(key)
        else:
            monkeypatch.setenv(key, setting)
    client = make_app().test_client()
    for _ in range(2):
        client.get("/search/books")
        client.post("/purchase/2")
    assert backend.get.call_args_list == [
        call("http://catalog:5001/search/books", timeout=5)
    ] * 2
    assert backend.post.call_args_list == [
        call("http://order:5002/purchase/2", timeout=15)
    ] * 2


def test_cache_disabled_rotates(make_app, backend, monkeypatch):
    monkeypatch.setenv("CACHE_ENABLED", "false")
    client = make_app().test_client()
    for _ in range(2):
        client.get("/info/2")
    assert backend.get.call_args_list == [
        call("http://c1/info/2", timeout=5),
        call("http://c2/info/2", timeout=5),
    ]


@pytest.mark.parametrize("method,path,status", [
    ("get", "/info/9", 404),
    ("post", "/purchase/9", 409),
    ("post", "/purchase/9", 500),
])
def test_backend_response(make_app, backend, method, path, status):
    reply = getattr(backend, method).return_value
    reply.status_code = status
    reply.json.return_value = {"error": "backend message"}
    response = make_app().test_client().open(path, method=method.upper())
    assert response.status_code == status
    assert response.get_json() == reply.json.return_value
    getattr(backend, method).assert_called_once()


@pytest.mark.parametrize("method,path,service", [
    ("get", "/info/2", "Catalog"),
    ("post", "/purchase/2", "Order"),
])
@pytest.mark.parametrize("error,status,message", [
    (requests.Timeout, 504, "timeout"),
    (requests.ConnectionError, 503, "unavailable"),
    (ValueError, 503, "unavailable"),
])
def test_failure_without_retry(make_app, backend, method, path, service,
                               error, status, message):
    forward = getattr(backend, method)
    if error is ValueError:
        forward.return_value.json.side_effect = error
    else:
        forward.side_effect = error
    response = make_app().test_client().open(path, method=method.upper())
    assert response.status_code == status
    assert response.get_json() == {"error": f"{service} service {message}"}
    forward.assert_called_once()


def test_concurrent_selection(make_app):
    pool = make_app().extensions["catalog_pool"]
    barrier = Barrier(8)

    def select_many():
        barrier.wait(timeout=5)
        return [pool.select() for _ in range(1001)]

    with ThreadPoolExecutor(max_workers=8) as workers:
        batches = [workers.submit(select_many) for _ in range(8)]
        counts = Counter(url for batch in batches for url in batch.result())
    assert counts == {"http://c1": 4004, "http://c2": 4004}
    assert pool.select() == "http://c1"
