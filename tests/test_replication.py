"""
Tests for Lab 2 replication and backend consistency.

Each test runs a whole Bazar system in one process: the frontend, two
catalog replicas (catalog1 primary, catalog2 backup) and two order
replicas, each with its own temporary database. HTTP calls between them
go through a fake network that hands each request to the right Flask
app, so no servers or Docker are needed. The network can also make a
service unreachable or slow, and run hooks around requests so a test
can act at an exact point of a write.
"""

import importlib.util
import itertools
import os
import runpy
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIR = ROOT / "frontend"

FE = "http://frontend:5000"
C1 = "http://catalog1:5001"
C2 = "http://catalog2:5001"
O1 = "http://order1:5002"
O2 = "http://order2:5002"

ORIGINAL_BOOKS = [
    (1, "How to get a good grade in DOS in 40 minutes a day", "distributed systems", 50.0, 5),
    (2, "RPCs for Noobs", "distributed systems", 50.0, 5),
    (3, "Xen and the Art of Surviving Undergraduate School", "undergraduate school", 40.0, 5),
    (4, "Cooking for the Impatient Undergrad", "undergraduate school", 30.0, 5),
]

_module_ids = itertools.count()


def load_service(name, db_file):
    """
    Load a fresh copy of a service's db.py and app.py.

    Every copy gets its own module objects, so two replicas of the same
    service keep separate settings, locks and pending sets.

    Args:
        name: Service folder, "catalog" or "order".
        db_file: Database path for this replica.

    Returns:
        module: The loaded app module.
    """
    env_var = "CATALOG_DB_PATH" if name == "catalog" else "ORDER_DB_PATH"
    folder = ROOT / name
    unique = f"{name}_replica_{next(_module_ids)}"
    old_env = os.environ.get(env_var)
    old_db = sys.modules.get("db")
    os.environ[env_var] = str(db_file)

    try:
        db_spec = importlib.util.spec_from_file_location(
            f"{unique}_db", folder / "db.py"
        )
        db_module = importlib.util.module_from_spec(db_spec)
        db_spec.loader.exec_module(db_module)

        # app.py does "from db import ...", so it must find this copy.
        sys.modules["db"] = db_module

        app_spec = importlib.util.spec_from_file_location(
            f"{unique}_app", folder / "app.py"
        )
        app_module = importlib.util.module_from_spec(app_spec)
        app_spec.loader.exec_module(app_module)

    finally:
        if old_db is None:
            sys.modules.pop("db", None)
        else:
            sys.modules["db"] = old_db

        if old_env is None:
            os.environ.pop(env_var, None)
        else:
            os.environ[env_var] = old_env

    app_module.app.config["TESTING"] = True
    app_module.db_module = db_module
    return app_module


class FakeResponse:
    """The parts of requests.Response that the services use."""

    def __init__(self, reply):
        self.status_code = reply.status_code
        self._json = reply.get_json(silent=True)

    def json(self):
        """Return the JSON body, or raise ValueError like requests does."""
        if self._json is None:
            raise ValueError("not JSON")
        return self._json


class Network:
    """
    Sends HTTP calls to in-process Flask apps by base URL.

    Attributes:
        apps: Base URL -> Flask app.
        down: Base URLs that refuse connections.
        hang: Base URL -> seconds to wait before failing with a timeout.
        before / after: Hooks called as hook(method, base, path) around
            each delivered request.
        events: (method, base, path) of every call, in order.
    """

    def __init__(self):
        self.apps = {}
        self.down = set()
        self.hang = {}
        self.before = []
        self.after = []
        self.events = []
        self._lock = threading.Lock()

    def request(self, method, url, json=None, timeout=None, **_):
        """Deliver one request, like requests.request."""
        parts = urlsplit(url)
        base = f"{parts.scheme}://{parts.netloc}"
        path = parts.path + (f"?{parts.query}" if parts.query else "")

        with self._lock:
            self.events.append((method, base, path))

        if base in self.hang:
            time.sleep(self.hang[base])
            raise requests.Timeout(f"{base} did not answer")
        if base in self.down or base not in self.apps:
            raise requests.ConnectionError(f"{base} is down")

        for hook in list(self.before):
            hook(method, base, path)

        # A Flask test client is not thread safe, so each call gets its own.
        reply = self.apps[base].test_client().open(path, method=method, json=json)

        for hook in list(self.after):
            hook(method, base, path)

        return FakeResponse(reply)

    def get(self, url, timeout=None, **kwargs):
        """Like requests.get (used by the frontend)."""
        return self.request("GET", url, timeout=timeout, **kwargs)

    def post(self, url, json=None, timeout=None, **kwargs):
        """Like requests.post (used by the frontend)."""
        return self.request("POST", url, json=json, timeout=timeout, **kwargs)

    def calls(self, method=None, base=None, prefix=""):
        """Return recorded calls that match the filters."""
        return [
            event for event in self.events
            if (method is None or event[0] == method)
            and (base is None or event[1] == base)
            and event[2].startswith(prefix)
        ]


@pytest.fixture
def system(tmp_path, monkeypatch):
    """
    A full Bazar deployment wired through a fake network.

    order1 reads from catalog1 and order2 from catalog2, as in Compose, so
    purchases through order2 use the backup's forwarding.

    Returns:
        SimpleNamespace: net, fe (frontend app), c1, c2, o1, o2 (modules).
    """
    for name in ("CATALOG_ROLE", "CATALOG_PRIMARY_URL", "CATALOG_BACKUPS",
                 "FRONTEND_URLS", "ORDER_PEERS"):
        monkeypatch.delenv(name, raising=False)

    net = Network()
    monkeypatch.setattr(requests, "request", net.request)
    monkeypatch.setattr(requests, "get", net.get)
    monkeypatch.setattr(requests, "post", net.post)

    c1 = load_service("catalog", tmp_path / "catalog1.db")
    c1.ROLE, c1.BACKUP_URLS, c1.FRONTEND_URLS = "primary", [C2], [FE]

    c2 = load_service("catalog", tmp_path / "catalog2.db")
    c2.ROLE, c2.PRIMARY_URL = "backup", C1

    o1 = load_service("order", tmp_path / "orders1.db")
    o1.CATALOG_URL, o1.PEER_URLS = C1, [O2]

    o2 = load_service("order", tmp_path / "orders2.db")
    o2.CATALOG_URL, o2.PEER_URLS = C2, [O1]

    monkeypatch.syspath_prepend(str(FRONTEND_DIR))
    monkeypatch.setenv("CACHE_ENABLED", "true")
    monkeypatch.setenv("CATALOG_REPLICAS", f"{C1},{C2}")
    monkeypatch.setenv("ORDER_REPLICAS", f"{O1},{O2}")
    fe = runpy.run_path(str(FRONTEND_DIR / "app.py"))["app"]
    fe.testing = True

    net.apps.update({FE: fe, C1: c1.app, C2: c2.app, O1: o1.app, O2: o2.app})
    return SimpleNamespace(net=net, fe=fe, c1=c1, c2=c2, o1=o1, o2=o2)


def table(service):
    """Return every book row of one catalog replica."""
    with closing(sqlite3.connect(service.DB_PATH)) as conn:
        return conn.execute(
            "SELECT id, title, topic, price, quantity, version "
            "FROM books ORDER BY id"
        ).fetchall()


def quantity(service, item_id):
    """Return one book's stock on one catalog replica."""
    with closing(sqlite3.connect(service.DB_PATH)) as conn:
        return conn.execute(
            "SELECT quantity FROM books WHERE id = ?", (item_id,)
        ).fetchone()[0]


def set_stock(system, item_id, stock):
    """Set the same stock on both catalog replicas, outside the protocol."""
    for service in (system.c1, system.c2):
        with closing(sqlite3.connect(service.DB_PATH)) as conn:
            conn.execute(
                "UPDATE books SET quantity = ? WHERE id = ?", (stock, item_id)
            )
            conn.commit()


def force_catalog_pool(system, *replicas):
    """Make the frontend read only from the given catalog replicas."""
    pool_type = type(system.fe.extensions["catalog_pool"])
    system.fe.extensions["catalog_pool"] = pool_type(list(replicas))


# ---------------------------------------------------------------- new books


def test_new_books_visible_and_old_books_unchanged(system):
    """The 3 Lab 2 books can be found and read; the Lab 1 books are as before."""
    client = system.fe.test_client()

    search = client.get("/search/distributed%20systems").get_json()
    assert sorted(book["id"] for book in search) == [1, 2, 5]

    search = client.get("/search/undergraduate%20school").get_json()
    assert sorted(book["id"] for book in search) == [3, 4, 6, 7]

    expected = {
        5: ("How to finish Project 3 on time", 40.0),
        6: ("Why theory classes are so hard.", 35.0),
        7: ("Spring in the Pioneer Valley", 25.0),
    }
    for item_id, (title, price) in expected.items():
        info = client.get(f"/info/{item_id}").get_json()
        assert info == {"title": title, "price": price, "quantity": 5}

    for service in (system.c1, system.c2):
        assert [row[:5] for row in table(service)[:4]] == ORIGINAL_BOOKS


# ---------------------------------------------------------------- replication


@pytest.mark.parametrize("entry", [C1, C2])
def test_write_through_either_catalog_reaches_both(system, entry):
    """Writes sent to the primary or the backup leave both databases identical."""
    client = system.net.apps[entry].test_client()

    response = client.put("/update/3", json={"price": 42.5, "quantity_delta": 2})
    assert response.status_code == 200
    assert response.get_json() == {"id": 3, "price": 42.5, "quantity": 7}

    response = client.post("/decrement/3")
    assert response.status_code == 200
    assert response.get_json() == {"id": 3, "quantity": 6}

    assert table(system.c1) == table(system.c2)
    assert table(system.c2)[2][3:] == (42.5, 6, 2)


@pytest.mark.parametrize("entry", ["o1", "o2"])
def test_order_through_either_replica_reaches_both(system, entry):
    """An order appears on both replicas with the same UUID and created_at."""
    service = getattr(system, entry)

    response = service.app.test_client().post("/purchase/2")
    assert response.status_code == 200

    orders = system.o1.load_orders()
    assert len(orders) == 1
    assert orders == system.o2.load_orders()
    assert len(orders[0]["id"]) == 36
    assert table(system.c1) == table(system.c2)
    assert quantity(system.c1, 2) == 4


def test_receiving_an_order_twice_stores_it_once(system):
    """Copying the same order again is harmless."""
    system.o1.app.test_client().post("/purchase/2")
    order = system.o1.load_orders()[0]
    peer = system.o2.app.test_client()

    reply = peer.post("/internal/orders", json={"orders": [order]})
    assert reply.get_json() == {"received": 1, "inserted": 0}
    reply = peer.post("/internal/orders", json={"orders": [order, order]})
    assert reply.get_json() == {"received": 2, "inserted": 0}

    assert system.o2.load_orders() == [order]


def test_order_ids_are_unique_across_replicas(system):
    """Both replicas creating orders never produce the same ID."""
    for service in (system.o1, system.o2, system.o1, system.o2):
        assert service.app.test_client().post("/purchase/1").status_code == 200

    orders = system.o1.load_orders()
    assert len({order["id"] for order in orders}) == 4
    assert orders == system.o2.load_orders()


# ---------------------------------------------------------------- write sequence


def test_write_sequence_order(system):
    """Primary order: invalidate, commit, push, invalidate."""
    seen = []

    def record(method, base, path):
        if path.startswith(("/cache/invalidate", "/internal/replicate")):
            seen.append((method, base, path,
                         quantity(system.c1, 2), quantity(system.c2, 2)))

    system.net.before.append(record)

    assert system.c1.app.test_client().post("/decrement/2").status_code == 200

    # The quantities show when each call happened relative to the commit
    # on the primary and the update on the backup.
    assert seen == [
        ("POST", FE, "/cache/invalidate/2", 5, 5),
        ("PUT", C2, "/internal/replicate/2", 4, 5),
        ("POST", FE, "/cache/invalidate/2", 4, 4),
    ]


@pytest.mark.parametrize("entry", [C1, C2])
def test_rejected_writes_do_nothing(system, entry):
    """400, 404 and 409 trigger no invalidation, no write and no push."""
    client = system.net.apps[entry].test_client()
    before = table(system.c1)

    assert client.put("/update/2", json={"price": -1}).status_code == 400
    assert client.put("/update/2", json={"title": "x"}).status_code == 400
    assert client.put("/update/99", json={"price": 1}).status_code == 404
    assert client.post("/decrement/99").status_code == 404
    assert client.put("/update/2", json={"quantity_delta": -6}).status_code == 409

    set_stock(system, 2, 0)
    before = table(system.c1)
    assert client.post("/decrement/2").status_code == 409

    assert system.net.calls(prefix="/cache/invalidate") == []
    assert system.net.calls(prefix="/internal/replicate") == []
    assert table(system.c1) == before == table(system.c2)
    assert system.c1.pending_books() == []


# ---------------------------------------------------------------- cache consistency


def test_buy_then_info_is_miss_with_new_quantity(system):
    """After a purchase the next /info through the frontend is a MISS."""
    client = system.fe.test_client()
    cache = system.fe.extensions["book_cache"]

    assert client.get("/info/2").get_json()["quantity"] == 5
    assert client.get("/info/2").get_json()["quantity"] == 5
    assert cache.stats()["hits"] == 1

    assert client.post("/purchase/2").status_code == 200

    misses = cache.stats()["misses"]
    assert client.get("/info/2").get_json()["quantity"] == 4
    assert cache.stats()["misses"] == misses + 1


def test_read_after_first_invalidation_is_removed(system):
    """
    The race the frontend contract describes: a read misses after the
    first invalidation and caches the old row from the backup before the
    push. The second invalidation must remove that entry.
    """
    force_catalog_pool(system, C2)
    client = system.fe.test_client()
    during = {}

    def read_during_push(method, base, path):
        if path == "/internal/replicate/2" and "quantity" not in during:
            during["quantity"] = client.get("/info/2").get_json()["quantity"]

    system.net.before.append(read_during_push)

    assert system.c1.app.test_client().post("/decrement/2").status_code == 200

    # The race really happened: the read saw and cached the old value.
    assert during["quantity"] == 5

    misses = system.fe.extensions["book_cache"].stats()["misses"]
    assert client.get("/info/2").get_json()["quantity"] == 4
    assert system.fe.extensions["book_cache"].stats()["misses"] == misses + 1


def test_slow_read_with_old_value_is_not_cached(system):
    """
    A read that fetched the old row before the write and returns after it
    may answer its own caller with the old value, but must not cache it.
    """
    force_catalog_pool(system, C2)
    reader_has_old = threading.Event()
    write_done = threading.Event()
    reader = {}

    def hold_reader(method, base, path):
        if threading.current_thread() is reader.get("thread"):
            reader_has_old.set()
            assert write_done.wait(5)

    system.net.after.append(hold_reader)

    def read():
        reader["quantity"] = system.fe.test_client().get("/info/2").get_json()["quantity"]

    thread = threading.Thread(target=read)
    reader["thread"] = thread
    thread.start()
    assert reader_has_old.wait(5)

    assert system.c1.app.test_client().post("/decrement/2").status_code == 200
    write_done.set()
    thread.join(5)

    assert reader["quantity"] == 5
    assert system.fe.test_client().get("/info/2").get_json()["quantity"] == 4


# ---------------------------------------------------------------- concurrency


def test_concurrent_buys_through_both_order_replicas(system):
    """
    Ten buyers race for three copies through the frontend, which sends
    them to order1 and order2 in turn (order2 goes through the backup).
    """
    set_stock(system, 2, 3)
    start = threading.Barrier(10, timeout=10)

    def buy(_):
        client = system.fe.test_client()
        start.wait()
        return client.post("/purchase/2").status_code

    with ThreadPoolExecutor(max_workers=10) as executor:
        results = list(executor.map(buy, range(10)))

    assert results.count(200) == 3
    assert results.count(409) == 7
    assert quantity(system.c1, 2) == quantity(system.c2, 2) == 0
    assert table(system.c1) == table(system.c2)

    orders = system.o1.load_orders()
    assert len(orders) == 3
    assert orders == system.o2.load_orders()

    # Both order replicas really took part.
    assert system.net.calls("POST", O1, "/purchase/2")
    assert system.net.calls("POST", O2, "/purchase/2")
    assert system.net.calls("POST", C1, "/decrement/2")


def test_writes_to_one_book_are_serialized(system):
    """
    While a write holds a book's lock, another write to that book waits
    before its first invalidation. Writes to other books are not blocked.
    """
    lock = system.c1.book_lock(2)
    lock.acquire()
    result = {}

    def write():
        result["status"] = system.c1.app.test_client().post("/decrement/2").status_code

    thread = threading.Thread(target=write)
    thread.start()
    time.sleep(0.3)

    assert "status" not in result
    assert system.net.calls(prefix="/cache/invalidate/2") == []
    assert quantity(system.c1, 2) == 5

    assert system.c1.app.test_client().post("/decrement/3").status_code == 200

    lock.release()
    thread.join(5)
    assert result["status"] == 200
    assert quantity(system.c1, 2) == quantity(system.c2, 2) == 4


def test_last_copy_through_different_order_replicas(system):
    """Two buyers, one copy, one through each order replica."""
    set_stock(system, 2, 1)
    start = threading.Barrier(2, timeout=10)

    def buy(service):
        client = service.app.test_client()
        start.wait()
        return client.post("/purchase/2").status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = sorted(executor.map(buy, [system.o1, system.o2]))

    assert results == [200, 409]
    assert quantity(system.c1, 2) == quantity(system.c2, 2) == 0
    assert len(system.o1.load_orders()) == 1
    assert system.o1.load_orders() == system.o2.load_orders()


# ---------------------------------------------------------------- failures


def test_backup_down_write_succeeds_and_is_repaired(system, capsys):
    """With the backup down the write succeeds; the retry step repairs it."""
    system.net.down.add(C2)
    client = system.c1.app.test_client()

    assert client.post("/decrement/2").status_code == 200
    assert client.post("/decrement/2").status_code == 200
    assert quantity(system.c1, 2) == 3
    assert quantity(system.c2, 2) == 5
    assert system.c1.pending_books() == [2]

    # Still down: the book stays pending.
    assert system.c1.sync_pending() == [2]

    system.net.down.discard(C2)
    assert system.c1.sync_pending() == []
    assert table(system.c1) == table(system.c2)

    out = capsys.readouterr().out
    assert out.count("SYNC FAILED book 2") == 1
    assert out.count("SYNC RECOVERED book 2") == 1


def test_repair_also_clears_stale_cache(system):
    """
    While the backup is stale, a frontend may cache its old row. The
    repair must invalidate that entry.
    """
    force_catalog_pool(system, C2)
    system.net.down.add(C2)
    assert system.c1.app.test_client().post("/decrement/2").status_code == 200

    # The backup comes back still stale, and the frontend caches its row.
    system.net.down.discard(C2)
    client = system.fe.test_client()
    assert client.get("/info/2").get_json()["quantity"] == 5

    assert system.c1.sync_pending() == []
    assert client.get("/info/2").get_json()["quantity"] == 4


def test_late_push_cannot_overwrite_newer_data(system):
    """A push older than the backup's row is answered "applied": false."""
    client = system.c2.app.test_client()
    source = system.c1.db_id()

    reply = client.put("/internal/replicate/2", json={
        "price": 50.0, "quantity": 3, "version": 5, "source": source})
    assert reply.get_json() == {
        "id": 2, "applied": True, "version": 5, "source": source}

    # Same primary database, lower version: a late push.
    reply = client.put("/internal/replicate/2", json={
        "price": 50.0, "quantity": 4, "version": 4, "source": source})
    assert reply.status_code == 200
    assert reply.get_json() == {
        "id": 2, "applied": False, "version": 5, "source": source}

    # An older primary database, even with a higher version.
    reply = client.put("/internal/replicate/2", json={
        "price": 50.0, "quantity": 4, "version": 99,
        "source": "0000000000000000000-00000000"})
    assert reply.get_json()["applied"] is False

    assert quantity(system.c2, 2) == 3


def test_ignored_push_is_not_counted_as_synced(system, capsys):
    """
    If the backup ignores a push, the rows differ: the primary must keep
    the book pending and never log it as synced.
    """
    with closing(sqlite3.connect(system.c2.DB_PATH)) as conn:
        conn.execute("UPDATE books SET quantity = 1, version = 9, source = ? WHERE id = 2",
                     (system.c1.db_id(),))
        conn.commit()

    assert system.c1.app.test_client().post("/decrement/2").status_code == 200
    assert quantity(system.c1, 2) == 4
    assert quantity(system.c2, 2) == 1
    assert system.c1.pending_books() == [2]
    assert system.c1.sync_pending() == [2]

    out = capsys.readouterr().out
    assert out.count("SYNC FAILED book 2") == 1
    assert "SYNC RECOVERED" not in out
    assert "IGNORED" in out


def test_primary_refuses_replicated_writes(system):
    """Only a backup accepts /internal/replicate."""
    reply = system.c1.app.test_client().put(
        "/internal/replicate/2", json={"price": 1.0, "quantity": 1, "version": 9}
    )
    assert reply.status_code == 409
    assert quantity(system.c1, 2) == 5


def test_frontend_down_purchase_within_budget(system):
    """
    A frontend that never answers does not fail the purchase, and the
    hard deadlines keep the write well inside Order's 5 s catalog timeout.
    """
    system.net.hang[FE] = 3.0

    started = time.perf_counter()
    response = system.o1.app.test_client().post("/purchase/2")
    elapsed = time.perf_counter() - started

    assert response.status_code == 200
    budget = (
        system.c1.INVALIDATE_ATTEMPTS_BEFORE * system.c1.INVALIDATE_TIMEOUT
        + system.c1.PUSH_TIMEOUT
        + system.c1.INVALIDATE_ATTEMPTS_AFTER * system.c1.INVALIDATE_TIMEOUT
    )
    assert elapsed < budget < system.o1.CATALOG_TIMEOUT
    assert table(system.c1) == table(system.c2)
    assert len(system.o2.load_orders()) == 1

    # The second invalidation failed, so the book waits for repair.
    assert system.c1.pending_books() == [2]
    del system.net.hang[FE]
    assert system.c1.sync_pending() == []


def test_frontend_refusing_connections_does_not_fail_purchase(system):
    """A frontend that is not running at all does not fail the purchase."""
    system.net.down.add(FE)

    assert system.o2.app.test_client().post("/purchase/2").status_code == 200
    assert quantity(system.c1, 2) == quantity(system.c2, 2) == 4


def test_primary_down_write_through_backup_fails(system):
    """Without the primary, writes through the backup return 503 and change nothing."""
    system.net.down.add(C1)
    before = (table(system.c1), table(system.c2))
    client = system.c2.app.test_client()

    reply = client.put("/update/2", json={"quantity_delta": 1})
    assert reply.status_code == 503
    assert reply.get_json() == {"error": "Catalog primary unavailable"}
    assert client.post("/decrement/2").status_code == 503

    # order2 reads from the backup, then its decrement is forwarded.
    reply = system.o2.app.test_client().post("/purchase/2")
    assert reply.status_code == 503

    # Reads still work from the backup.
    assert client.get("/info/2").status_code == 200

    assert (table(system.c1), table(system.c2)) == before
    assert system.o1.load_orders() == system.o2.load_orders() == []


def test_order_peer_down_then_repaired(system, capsys):
    """A purchase succeeds with the peer down; the retry step copies it later."""
    system.net.down.add(O2)
    client = system.o1.app.test_client()

    assert client.post("/purchase/1").status_code == 200
    assert client.post("/purchase/2").status_code == 200
    assert len(system.o1.load_orders()) == 2
    assert system.o2.load_orders() == []
    assert len(system.o1.pending_orders()[O2]) == 2

    assert O2 in system.o1.sync_peers()

    system.net.down.discard(O2)
    assert system.o1.sync_peers() == {}
    assert system.o1.load_orders() == system.o2.load_orders()

    out = capsys.readouterr().out
    assert out.count(f"SYNC FAILED peer {O2}") == 1


# ---------------------------------------------------------------- startup sync


def test_order_startup_exchange(system):
    """Each replica pulls the orders it lacks and sends the ones its peer lacks."""
    def order(order_id):
        return {"id": order_id, "book_id": 1, "book_title": "t",
                "status": "success", "created_at": f"2026-01-01T00:00:0{order_id[-1]}"}

    system.o1.save_orders([order("a1"), order("c3")])
    system.o2.save_orders([order("b2"), order("c3")])

    assert system.o1.exchange_with_peer(O2)
    assert [o["id"] for o in system.o1.load_orders()] == ["a1", "b2", "c3"]
    assert system.o1.load_orders() == system.o2.load_orders()


def test_order_failed_startup_exchange_is_retried(system):
    """If the peer is down at startup, the retry step does the full exchange later."""
    system.o2.save_orders([{"id": "x1", "book_id": 1, "book_title": "t",
                            "status": "success", "created_at": "2026-01-01"}])
    system.net.down.add(O2)
    assert not system.o1.exchange_with_peer(O2)
    system.o1._needs_full_sync.add(O2)

    assert system.o1.sync_peers() == {"full": [O2]}

    system.net.down.discard(O2)
    assert system.o1.sync_peers() == {}
    assert system.o1.load_orders() == system.o2.load_orders()


def test_backup_pulls_snapshot_at_startup(system):
    """A backup with old data copies the primary's table before serving."""
    with closing(sqlite3.connect(system.c1.DB_PATH)) as conn:
        conn.execute("UPDATE books SET quantity = 1, price = 9.5, version = 7 WHERE id = 4")
        conn.commit()

    assert system.c2.pull_snapshot()
    assert table(system.c1) == table(system.c2)


def test_backup_starts_anyway_when_primary_is_down(system, monkeypatch):
    """If the primary stays unreachable the backup gives up and keeps its data."""
    monkeypatch.setattr(system.c2, "SNAPSHOT_ATTEMPTS", 2)
    monkeypatch.setattr(system.c2, "SNAPSHOT_RETRY_DELAY", 0)
    system.net.down.add(C1)
    before = table(system.c2)

    assert not system.c2.pull_snapshot()
    assert table(system.c2) == before
    assert len(system.net.calls("GET", C1, "/internal/snapshot")) == 2


def test_primary_startup_resyncs_every_book(system, monkeypatch):
    """After a restart the primary pushes every book once, in case it crashed mid-write."""
    monkeypatch.setattr(system.c1, "sync_forever", lambda: None)
    with closing(sqlite3.connect(system.c1.DB_PATH)) as conn:
        conn.execute("UPDATE books SET quantity = 2, version = 1 WHERE id = 6")
        conn.commit()

    system.c1.start_primary_sync()
    assert system.c1.pending_books() == [1, 2, 3, 4, 5, 6, 7]

    assert system.c1.sync_pending() == []
    assert table(system.c1) == table(system.c2)


def test_primary_startup_logs_only_real_failures(system, monkeypatch, capsys):
    """A clean startup resync logs nothing; a backup down at startup is logged once."""
    monkeypatch.setattr(system.c1, "sync_forever", lambda: None)

    system.c1.start_primary_sync()
    system.c1.sync_pending()
    out = capsys.readouterr().out
    assert "SYNC FAILED" not in out and "SYNC RECOVERED" not in out

    system.net.down.add(C2)
    system.c1.start_primary_sync()
    system.c1.sync_pending()
    system.c1.sync_pending()
    system.net.down.discard(C2)
    assert system.c1.sync_pending() == []

    out = capsys.readouterr().out
    assert out.count("SYNC FAILED") == 1
    assert out.count("SYNC RECOVERED") == 1


# ---------------------------------------------------------------- local databases


def test_old_orders_database_is_refused(system, tmp_path):
    """A Lab 1 orders.db with integer IDs stops the service with a clear message."""
    old = tmp_path / "old_orders.db"
    with closing(sqlite3.connect(old)) as conn:
        conn.execute(
            "CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "book_id INTEGER, book_title TEXT, status TEXT, created_at TEXT)"
        )
        conn.execute("INSERT INTO orders (book_id, book_title, status) VALUES (1, 't', 'success')")
        conn.commit()

    db_module = system.o1.db_module
    original = db_module.DB_PATH
    db_module.DB_PATH = old
    try:
        with pytest.raises(db_module.OldSchemaError, match="Lab 1"):
            db_module.init_db()
    finally:
        db_module.DB_PATH = original

    # Nothing was deleted or migrated.
    with closing(sqlite3.connect(old)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1


def test_old_catalog_database_gets_version_column(system, tmp_path):
    """A Lab 1 catalog.db keeps its data and gains the version column."""
    old = tmp_path / "old_catalog.db"
    with closing(sqlite3.connect(old)) as conn:
        conn.execute(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT NOT NULL, "
            "topic TEXT NOT NULL, price REAL NOT NULL, quantity INTEGER NOT NULL)"
        )
        conn.execute("INSERT INTO books VALUES (2, 'RPCs for Noobs', 'distributed systems', 50.0, 1)")
        conn.commit()

    db_module = system.c1.db_module
    original = db_module.DB_PATH
    db_module.DB_PATH = old
    try:
        db_module.init_db()
    finally:
        db_module.DB_PATH = original

    with closing(sqlite3.connect(old)) as conn:
        rows = conn.execute("SELECT id, quantity, version FROM books ORDER BY id").fetchall()
    assert rows[1] == (2, 1, 0)
    assert len(rows) == 7


# ---------------------------------------------------------------- rebuilt primary


def snapshot(system, base):
    """Return /internal/snapshot of one catalog replica."""
    return system.net.apps[base].test_client().get("/internal/snapshot").get_json()


def age_backup(system):
    """
    Give the backup rows from an older primary database: higher versions
    and different stock than the freshly rebuilt primary.
    """
    with closing(sqlite3.connect(system.c2.DB_PATH)) as conn:
        conn.execute("UPDATE books SET quantity = 1, version = 9")
        conn.commit()
    assert table(system.c1) != table(system.c2)


def test_rebuilt_primary_backup_restarts(system):
    """catalog1 lost its database; catalog2 restarts and takes the snapshot."""
    age_backup(system)

    assert system.c2.pull_snapshot()
    assert table(system.c1) == table(system.c2)
    assert snapshot(system, C1) == snapshot(system, C2)


def test_rebuilt_primary_backup_keeps_running(system, monkeypatch, capsys):
    """catalog1 lost its database; the running catalog2 accepts its rows."""
    age_backup(system)
    monkeypatch.setattr(system.c1, "sync_forever", lambda: None)

    system.c1.start_primary_sync()
    assert system.c1.sync_pending() == []
    assert table(system.c1) == table(system.c2)
    assert snapshot(system, C1) == snapshot(system, C2)

    # Later writes keep replicating normally.
    assert system.c1.app.test_client().post("/decrement/2").status_code == 200
    assert snapshot(system, C1) == snapshot(system, C2)
