"""
Order Service for Bazar.com.

Handles book purchases. It checks the book with the Catalog Service,
asks the catalog to decrement the stock, and saves the order in its
own SQLite database.

Lab 2 runs two order replicas. Orders are only ever added, never
changed, and their IDs are UUIDs, so both replicas can accept purchases
and simply copy each new order to the other one. Copies that fail are
retried in the background, and at startup each replica exchanges the
orders the other one is missing. See shared/LAB2_REPLICATION_CONTRACT.md.
"""

import os
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone

import requests
from flask import Flask, jsonify, request

from db import init_db, DB_PATH

app = Flask(__name__)

CATALOG_URL = os.getenv("CATALOG_URL", "http://localhost:5001")

# So a slow catalog cannot block a purchase request forever.
CATALOG_TIMEOUT = 5

# Other order replicas that receive a copy of every order.
PEER_URLS = [
    url.strip().rstrip("/")
    for url in os.getenv("ORDER_PEERS", "").split(",") if url.strip()
]

# The frontend waits 15 s for a purchase. A purchase may wait up to
# CATALOG_TIMEOUT twice (info and decrement), so the copy to the peer
# gets a short, hard limit of its own. A failed copy is not lost: the
# repair thread sends it again every SYNC_INTERVAL seconds.
PEER_PUSH_TIMEOUT = 1.0
PEER_SYNC_TIMEOUT = 2.0
SYNC_INTERVAL = 2.0

init_db()


class CatalogUnavailable(Exception):
    """Raised when the Catalog Service cannot be reached."""


def elapsed_ms(start):
    """
    Milliseconds since a time.perf_counter() value.

    Args:
        start: Value returned by time.perf_counter().

    Returns:
        float: Elapsed time in ms, rounded to 0.1.
    """
    return round((time.perf_counter() - start) * 1000, 1)


def call_catalog(method, endpoint, body=None):
    """
    Send a request to the Catalog Service.

    Args:
        method: HTTP method, e.g. "GET" or "POST".
        endpoint: Catalog path, e.g. "/info/2".
        body: Optional JSON body for the request.

    Returns:
        tuple: (status code, JSON body).

    Raises:
        CatalogUnavailable: on connection error, timeout, or non-JSON reply.
    """
    url = f"{CATALOG_URL}{endpoint}"

    try:
        response = requests.request(
            method, url, json=body, timeout=CATALOG_TIMEOUT
        )
        return response.status_code, response.json()

    except requests.Timeout as error:
        print(f"[ORDER] Catalog timeout: {method} {endpoint}", flush=True)
        raise CatalogUnavailable("Catalog service timeout") from error

    except (requests.RequestException, ValueError) as error:
        print(
            f"[ORDER] Catalog unavailable: {method} {endpoint} | {error}",
            flush=True
        )
        raise CatalogUnavailable("Catalog service unavailable") from error


def call_peer(method, url, timeout, body=None):
    """
    Call another order replica with a hard deadline.

    requests applies its timeout to the connect and to each read on its
    own, so the call runs in a thread and we stop waiting after `timeout`
    seconds in total. (The catalog has the same helper; each service image
    only contains its own folder, so they cannot share a module.)

    Args:
        method: HTTP method.
        url: Full URL.
        timeout: Seconds to wait in total.
        body: Optional JSON body.

    Returns:
        Response with status 200, or None on any failure or timeout.
    """
    result = {}

    def send():
        try:
            result["reply"] = requests.request(
                method, url, json=body, timeout=timeout
            )
        except requests.RequestException:
            pass

    thread = threading.Thread(target=send, daemon=True)
    thread.start()
    thread.join(timeout)

    reply = result.get("reply")
    if reply is None or reply.status_code != 200:
        return None
    return reply


def record_order(item_id, title):
    """
    Save a successful purchase in the orders table.

    The creation time is set here, not by SQLite, so the copy on the
    other replica gets exactly the same value.

    Args:
        item_id: ID of the book.
        title: Title of the book.

    Returns:
        dict: The saved order (id, book_id, book_title, status, created_at).

    Raises:
        sqlite3.Error: if the order cannot be saved.
    """
    order = {
        "id": str(uuid.uuid4()),
        "book_id": item_id,
        "book_title": title,
        "status": "success",
        "created_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    }
    save_orders([order])
    return order


def save_orders(orders):
    """
    Insert orders, skipping any ID that is already stored.

    Skipping makes receiving the same order twice harmless.

    Args:
        orders: List of order dicts.

    Returns:
        int: Number of orders that were new.

    Raises:
        sqlite3.Error: if the orders cannot be saved.
    """
    with closing(sqlite3.connect(DB_PATH, timeout=10)) as conn:
        before = conn.total_changes
        conn.executemany(
            """
            INSERT OR IGNORE INTO orders
            (id, book_id, book_title, status, created_at)
            VALUES (:id, :book_id, :book_title, :status, :created_at)
            """,
            orders
        )
        conn.commit()
        return conn.total_changes - before


def load_orders(order_ids=None):
    """
    Read orders from the database.

    Args:
        order_ids: IDs to read, or None for all orders.

    Returns:
        list: Order dicts sorted by created_at and id.
    """
    query = "SELECT id, book_id, book_title, status, created_at FROM orders"
    params = ()

    if order_ids is not None:
        order_ids = list(order_ids)
        if not order_ids:
            return []
        query += f" WHERE id IN ({','.join('?' * len(order_ids))})"
        params = order_ids

    with closing(sqlite3.connect(DB_PATH, timeout=10)) as conn:
        rows = conn.execute(query + " ORDER BY created_at, id", params).fetchall()

    return [
        {
            "id": row[0], "book_id": row[1], "book_title": row[2],
            "status": row[3], "created_at": row[4]
        }
        for row in rows
    ]


# Order IDs not yet copied to a peer, and peers that still need a full
# exchange because the startup exchange failed.
_pending = {}
_needs_full_sync = set()
_pending_guard = threading.Lock()


def mark_pending(peer, order_ids, reason):
    """
    Remember orders that a peer has not received yet.

    The failure is logged only when the peer becomes pending, not on every
    retry.

    Args:
        peer: Base URL of the peer.
        order_ids: IDs of the orders to send again.
        reason: Short text for the log.
    """
    with _pending_guard:
        is_new = not _pending.get(peer) and peer not in _needs_full_sync
        _pending.setdefault(peer, set()).update(order_ids)

    if is_new:
        print(
            f"[ORDER] SYNC FAILED peer {peer}: {reason}. "
            f"Retrying every {SYNC_INTERVAL:g}s",
            flush=True
        )


def pending_orders():
    """
    Return what is still waiting to be copied.

    Returns:
        dict: Peer URL -> sorted order IDs, plus "full" -> sorted peers
        that need a full exchange.
    """
    with _pending_guard:
        state = {peer: sorted(ids) for peer, ids in _pending.items() if ids}
        if _needs_full_sync:
            state["full"] = sorted(_needs_full_sync)
        return state


def push_to_peers(orders):
    """
    Send new orders to every peer.

    Args:
        orders: List of order dicts.

    Returns:
        list: Peers that did not accept them (empty on success).
    """
    failed = []
    for peer in PEER_URLS:
        reply = call_peer(
            "POST", f"{peer}/internal/orders", PEER_PUSH_TIMEOUT,
            {"orders": orders}
        )
        if reply is None:
            failed.append(peer)
    return failed


def exchange_with_peer(peer):
    """
    Make this replica and one peer hold the same orders.

    Orders are never changed or deleted, so the union of both sets is
    always correct: pull the orders we lack, then send the ones the peer
    lacks.

    Args:
        peer: Base URL of the peer.

    Returns:
        bool: True if both directions worked.
    """
    started = time.perf_counter()
    reply = call_peer("GET", f"{peer}/internal/orders", PEER_SYNC_TIMEOUT)

    try:
        if reply is None:
            return False
        theirs = reply.json()
        their_ids = {order["id"] for order in theirs}
        pulled = save_orders(theirs)
    except (ValueError, KeyError, TypeError, sqlite3.Error):
        app.logger.exception("Orders from %s could not be applied", peer)
        return False

    missing = [order for order in load_orders() if order["id"] not in their_ids]
    if missing:
        sent = call_peer(
            "POST", f"{peer}/internal/orders", PEER_SYNC_TIMEOUT,
            {"orders": missing}
        )
        if sent is None:
            return False

    print(
        f"[ORDER] SYNC with peer {peer} | pulled {pulled} | "
        f"sent {len(missing)} | {elapsed_ms(started)}ms",
        flush=True
    )
    return True


def sync_peers():
    """
    Run one repair pass for the peers.

    Peers that need a full exchange get one. Otherwise the pending orders
    are sent again. A peer is cleared only if its copy worked.

    The repair thread calls this every SYNC_INTERVAL seconds. Tests call
    it directly.

    Returns:
        dict: What is still pending, as returned by pending_orders().
    """
    with _pending_guard:
        full = set(_needs_full_sync)
        partial = {peer: set(ids) for peer, ids in _pending.items() if ids}

    for peer in full:
        if exchange_with_peer(peer):
            with _pending_guard:
                _needs_full_sync.discard(peer)
                # A full exchange also covers the pending orders it saw.
                _pending.get(peer, set()).difference_update(partial.get(peer, set()))
            partial.pop(peer, None)
            print(f"[ORDER] SYNC RECOVERED peer {peer}", flush=True)

    for peer, ids in partial.items():
        orders = load_orders(ids)
        reply = call_peer(
            "POST", f"{peer}/internal/orders", PEER_PUSH_TIMEOUT,
            {"orders": orders}
        )
        if reply is None:
            continue

        with _pending_guard:
            # Only remove what was sent: a purchase may have added more.
            _pending[peer].difference_update(ids)
        print(
            f"[ORDER] SYNC RECOVERED peer {peer} | resent {len(orders)} orders",
            flush=True
        )

    return pending_orders()


def sync_forever():
    """Repair thread: call sync_peers() every SYNC_INTERVAL seconds."""
    while True:
        time.sleep(SYNC_INTERVAL)
        try:
            sync_peers()
        except Exception:
            app.logger.exception("Order sync pass failed")


def start_peer_sync():
    """
    Exchange orders with every peer at startup and start the repair thread.

    Both replicas often start at the same time, so the first exchange may
    fail. Such a peer is retried by the repair thread.
    """
    if not PEER_URLS:
        return

    for peer in PEER_URLS:
        if not exchange_with_peer(peer):
            with _pending_guard:
                _needs_full_sync.add(peer)
            print(
                f"[ORDER] Startup sync with peer {peer} failed. "
                f"Retrying every {SYNC_INTERVAL:g}s",
                flush=True
            )

    threading.Thread(target=sync_forever, daemon=True).start()


def restore_stock(item_id):
    """
    Give one copy back to the catalog with PUT /update/<id>.

    Args:
        item_id: ID of the book.

    Returns:
        bool: True if the catalog accepted the update, False otherwise.
    """
    try:
        status, _ = call_catalog(
            "PUT", f"/update/{item_id}", {"quantity_delta": 1}
        )
    except CatalogUnavailable:
        status = None

    if status == 200:
        print(f"[ORDER] Restored one copy of book {item_id}", flush=True)
        return True

    # Here the stock stays one lower than it should be, so the log
    # message is the only way to find and fix it by hand.
    print(
        f"[ORDER] ERROR: could not restore stock for book {item_id} "
        f"(catalog status {status})",
        flush=True
    )
    return False


@app.route("/health", methods=["GET"])
def health():
    """
    Check that the service is running.

    Returns:
        200: {"service", "status"}.
    """
    return jsonify({
        "service": "order",
        "status": "running"
    }), 200


@app.route("/purchase/<int:item_id>", methods=["POST"])
def purchase(item_id):
    """
    Buy one copy of a book.

    Args:
        item_id: ID of the book.

    Returns:
        200: {"message", "book_id", "title", "status"} on success.
        404: book not found.
        409: book out of stock.
        500: order could not be saved (the copy is given back).
        503: catalog is down, timed out, or gave a bad reply.
    """
    print(f"[ORDER] Purchase request for book {item_id}", flush=True)
    started = time.perf_counter()

    try:
        status, info = call_catalog("GET", f"/info/{item_id}")

        if status == 404:
            print(f"[ORDER] Book {item_id} not found", flush=True)
            return jsonify({"error": "Book not found"}), 404

        if status != 200:
            print(
                f"[ORDER] Unexpected catalog status {status} on info",
                flush=True
            )
            return jsonify({"error": "Catalog service unavailable"}), 503

        title = info["title"]

        # Stop early if there are no copies. This check is not enough
        # when two requests come at the same time, so the decrement
        # below is the real check.
        if info["quantity"] <= 0:
            print(f"[ORDER] Book {item_id} out of stock", flush=True)
            return jsonify({"error": "Out of stock"}), 409

        # The catalog primary serializes writes per book, so if two
        # requests try to buy the last copy (even through different
        # replicas), only one succeeds and the other gets 409.
        step = time.perf_counter()
        status, _ = call_catalog("POST", f"/decrement/{item_id}")
        decrement_ms = elapsed_ms(step)

        if status == 409:
            print(
                f"[ORDER] Book {item_id} sold out before decrement",
                flush=True
            )
            return jsonify({"error": "Out of stock"}), 409

        if status == 404:
            print(f"[ORDER] Book {item_id} not found", flush=True)
            return jsonify({"error": "Book not found"}), 404

        if status != 200:
            print(
                f"[ORDER] Unexpected catalog status {status} on decrement",
                flush=True
            )
            return jsonify({"error": "Catalog service unavailable"}), 503

    except CatalogUnavailable as error:
        return jsonify({"error": str(error)}), 503

    except (KeyError, TypeError):
        # The catalog replied 200 but without the expected fields.
        print(f"[ORDER] Malformed catalog reply for book {item_id}", flush=True)
        return jsonify({"error": "Catalog service unavailable"}), 503

    try:
        step = time.perf_counter()
        order = record_order(item_id, title)
        record_ms = elapsed_ms(step)

    except sqlite3.Error:
        app.logger.exception("Order could not be recorded")
        print(f"[ORDER] Failed to record order for book {item_id}", flush=True)

        # The copy was already taken from the catalog, but there is no
        # order for it. We give the copy back so the stock and the order
        # log stay in sync.
        restore_stock(item_id)

        return jsonify({"error": "Order could not be recorded"}), 500

    # The purchase is already final here, so a peer that cannot be
    # reached does not fail it. The repair thread sends the order later.
    step = time.perf_counter()
    failed = push_to_peers([order])
    sync_ms = elapsed_ms(step)
    for peer in failed:
        mark_pending(peer, [order["id"]], "push failed")

    print(
        f"[ORDER] bought book {title} (order {order['id']}) | "
        f"decrement {decrement_ms}ms | record {record_ms}ms | "
        f"sync {sync_ms}ms{' FAILED' if failed else ''} | "
        f"total {elapsed_ms(started)}ms",
        flush=True
    )

    return jsonify({
        "message": f"bought book {title}",
        "book_id": item_id,
        "title": title,
        "status": "success"
    }), 200


@app.route("/internal/orders", methods=["POST"])
def receive_orders():
    """
    Store orders copied from a peer replica.

    Args:
        JSON body {"orders": [order, ...]}.

    Returns:
        200: {"received", "inserted"}.
        400: invalid body.
        500: the orders could not be saved.
    """
    data = request.get_json(silent=True)
    orders = data.get("orders") if isinstance(data, dict) else None
    fields = {"id", "book_id", "book_title", "status", "created_at"}

    if not isinstance(orders, list) or not all(
        isinstance(order, dict) and fields <= set(order) for order in orders
    ):
        return jsonify({"error": "Invalid orders body"}), 400

    try:
        inserted = save_orders(orders)
    except sqlite3.Error:
        app.logger.exception("Replicated orders could not be saved")
        return jsonify({"error": "Orders could not be saved"}), 500

    print(
        f"[ORDER] REPLICATE received {len(orders)} orders | new {inserted}",
        flush=True
    )
    return jsonify({"received": len(orders), "inserted": inserted}), 200


@app.route("/internal/orders", methods=["GET"])
def list_orders():
    """
    Return every order stored on this replica.

    Used by a peer at startup and by tests to compare replicas.

    Returns:
        200: [{"id", "book_id", "book_title", "status", "created_at"}, ...].
    """
    orders = load_orders()
    print(f"[ORDER] Orders list requested | {len(orders)} orders", flush=True)
    return jsonify(orders), 200


if __name__ == "__main__":
    # Sync work starts only here, never at import, so tests that import
    # this module do not get background threads or network calls.
    start_peer_sync()

    port = int(os.getenv("PORT", "5002"))
    app.run(host="0.0.0.0", port=port, threaded=True)
