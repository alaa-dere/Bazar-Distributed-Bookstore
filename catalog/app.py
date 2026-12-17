"""
Catalog Service for Bazar.com.

Stores the books (title, topic, price and stock) in its own SQLite
database and answers search, info and update requests.

Lab 2 runs several replicas of this service with a primary-backup
protocol:

- The primary applies every write. For each write it invalidates the
  frontend caches, commits, pushes the new row to the backups and
  invalidates the caches again.
- A backup answers reads from its own copy and forwards every write to
  the primary.

With no replication settings the service runs alone as a primary, which
is the Lab 1 behaviour. See shared/LAB2_REPLICATION_CONTRACT.md.
"""

import math
import os
import sqlite3
import threading
import time
from contextlib import closing

import requests
from flask import Flask, jsonify, request

from db import init_db, DB_PATH

app = Flask(__name__)


def parse_urls(value):
    """
    Turn a comma-separated list of base URLs into a list.

    Args:
        value: Text such as "http://a:5001, http://b:5001/".

    Returns:
        list: URLs without spaces or trailing slashes, empty entries removed.
    """
    return [url.strip().rstrip("/") for url in value.split(",") if url.strip()]


# Replication settings. They are read once here, and the functions below
# read these globals on every call, so tests can change them per replica.
ROLE = os.getenv("CATALOG_ROLE", "primary").strip().lower()
PRIMARY_URL = os.getenv("CATALOG_PRIMARY_URL", "").strip().rstrip("/")
BACKUP_URLS = parse_urls(os.getenv("CATALOG_BACKUPS", ""))
FRONTEND_URLS = parse_urls(os.getenv("FRONTEND_URLS", ""))

if ROLE not in ("primary", "backup"):
    raise ValueError(f"CATALOG_ROLE must be 'primary' or 'backup', not {ROLE!r}")

# Timeout budget. The Order Service waits CATALOG_TIMEOUT = 5 s for any
# catalog call, so one write on the primary must finish well before that.
# Otherwise Order returns 503 although the stock was already taken.
#
#   first invalidation   2 attempts x 0.5 s   = 1.0 s
#   push to the backups  1 attempt  x 1.0 s   = 1.0 s
#   second invalidation  1 attempt  x 0.5 s   = 0.5 s
#                                     total   = 2.5 s (plus the SQLite commit)
#
# All frontends (and all backups) are contacted in parallel, so the total
# does not grow with the length of the lists. A backup forwarding a write
# waits FORWARD_TIMEOUT = 4 s, so it can still answer 503 before Order's
# 5 s run out. Writes that wait for the same book lock can still exceed
# the budget (see the contract, known limitations).
INVALIDATE_TIMEOUT = 0.5
INVALIDATE_ATTEMPTS_BEFORE = 2
INVALIDATE_ATTEMPTS_AFTER = 1
PUSH_TIMEOUT = 1.0
FORWARD_TIMEOUT = 4.0

# Background repair of books whose push or second invalidation failed.
SYNC_INTERVAL = 2.0

# A backup pulls the primary's table before it starts listening.
SNAPSHOT_ATTEMPTS = 5
SNAPSHOT_TIMEOUT = 2.0
SNAPSHOT_RETRY_DELAY = 1.0

init_db()


def tag():
    """
    Return the log prefix for this replica's role.

    Returns:
        str: "[CATALOG-PRIMARY]" or "[CATALOG-REPLICA]".
    """
    return "[CATALOG-PRIMARY]" if ROLE == "primary" else "[CATALOG-REPLICA]"


def elapsed_ms(start):
    """
    Milliseconds since a time.perf_counter() value.

    Args:
        start: Value returned by time.perf_counter().

    Returns:
        float: Elapsed time in ms, rounded to 0.1.
    """
    return round((time.perf_counter() - start) * 1000, 1)


def call_many(method, urls, timeout, body=None):
    """
    Send the same request to several URLs in parallel, with a hard deadline.

    requests applies its timeout to the connect and to each read on its
    own, so one call can take longer than the timeout. Running the calls
    in threads and waiting at most `timeout` seconds in total keeps every
    step of a write inside its share of the budget.

    Args:
        method: HTTP method, e.g. "POST".
        urls: Full URLs to call.
        timeout: Seconds to wait for all answers together.
        body: Optional JSON body.

    Returns:
        dict: URL -> response, or None if it failed or did not answer in
        time. A late request may still reach the other side.
    """
    results = {}

    def send(url):
        try:
            results[url] = requests.request(
                method, url, json=body, timeout=timeout
            )
        except requests.RequestException:
            results[url] = None

    threads = [
        threading.Thread(target=send, args=(url,), daemon=True)
        for url in urls
    ]
    deadline = time.monotonic() + timeout

    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))

    return {url: results.get(url) for url in urls}


def read_book(item_id):
    """
    Read the replicated fields of one book.

    Args:
        item_id: ID of the book.

    Returns:
        tuple: (price, quantity, version), or None if the book does not exist.
    """
    with closing(sqlite3.connect(DB_PATH, timeout=10)) as conn:
        return conn.execute(
            "SELECT price, quantity, version FROM books WHERE id = ?",
            (item_id,)
        ).fetchone()


def db_id():
    """
    Return the ID of this replica's database file (see db.new_db_id).

    Returns:
        str: The ID stored in the meta table.
    """
    with closing(sqlite3.connect(DB_PATH, timeout=10)) as conn:
        return conn.execute(
            "SELECT value FROM meta WHERE key = 'db_id'"
        ).fetchone()[0]


# One lock per book on the primary. A write holds it from the first
# invalidation until the second one, so the pushes for one book reach the
# backup in commit order and the stock check cannot race another buyer.
_book_locks = {}
_book_locks_guard = threading.Lock()


def book_lock(item_id):
    """
    Return the lock that serializes writes to one book.

    Args:
        item_id: ID of the book.

    Returns:
        threading.Lock: The same lock object for every call with this ID.
    """
    with _book_locks_guard:
        return _book_locks.setdefault(item_id, threading.Lock())


# Books whose backup copy or cache invalidation may be out of date, and
# the subset whose failure was already logged.
_pending = set()
_reported = set()
_pending_guard = threading.Lock()


def mark_pending(item_id, reason):
    """
    Remember that a book must be pushed and invalidated again.

    The failure is logged once, the first time it is reported, not on
    every retry.

    Args:
        item_id: ID of the book.
        reason: Short text for the log.
    """
    with _pending_guard:
        _pending.add(item_id)
        is_new = item_id not in _reported
        _reported.add(item_id)

    if is_new:
        print(
            f"{tag()} SYNC FAILED book {item_id}: {reason}. "
            f"Retrying every {SYNC_INTERVAL:g}s",
            flush=True
        )


def pending_books():
    """
    Return the books waiting for repair.

    Returns:
        list: Sorted book IDs.
    """
    with _pending_guard:
        return sorted(_pending)


def invalidate_caches(item_id, attempts):
    """
    Ask every frontend to drop its cached copy of a book.

    Only the frontends that failed are retried.

    Args:
        item_id: ID of the book.
        attempts: How many rounds to try.

    Returns:
        list: Frontend URLs that never acknowledged (empty on success).
    """
    remaining = list(FRONTEND_URLS)

    for _ in range(attempts):
        if not remaining:
            break

        targets = {
            f"{url}/cache/invalidate/{item_id}": url for url in remaining
        }
        replies = call_many("POST", list(targets), INVALIDATE_TIMEOUT)
        remaining = [
            targets[target] for target, reply in replies.items()
            if reply is None or reply.status_code != 200
        ]

    return remaining


def push_to_backups(item_id, price, quantity, version):
    """
    Send the absolute price, stock and version of a book to every backup.

    Absolute values (not a delta) make a repeated push harmless. The
    source (this database's ID) and the version let a backup ignore a late
    push that is older than its copy, while still accepting the rows of a
    primary whose database was rebuilt.

    A push the backup ignored counts as failed: the two rows then differ,
    so it must not be reported as synced.

    Args:
        item_id: ID of the book.
        price: New price.
        quantity: New stock.
        version: Version of the row on the primary.

    Returns:
        list: Backup URLs that did not apply the push (empty on success).
    """
    if not BACKUP_URLS:
        return []

    targets = {
        f"{url}/internal/replicate/{item_id}": url for url in BACKUP_URLS
    }
    replies = call_many(
        "PUT", list(targets), PUSH_TIMEOUT,
        {"price": price, "quantity": quantity, "version": version,
         "source": db_id()}
    )

    failed = []
    for target, reply in replies.items():
        try:
            applied = reply.status_code == 200 and reply.json()["applied"] is True
        except (AttributeError, ValueError, KeyError, TypeError):
            applied = False
        if not applied:
            failed.append(targets[target])
    return failed


def commit_write(item_id, sql, params):
    """
    Run one conditional UPDATE and read the row back in the same transaction.

    The UPDATE carries its own stock condition as a second guard, in case
    something changed the row outside the book lock.

    Args:
        item_id: ID of the book.
        sql: UPDATE statement that also increments the version.
        params: Parameters for the statement.

    Returns:
        tuple: (price, quantity, version) after the write, or None if the
        UPDATE condition matched no row.

    Raises:
        sqlite3.Error: if the database operation fails.
    """
    with closing(sqlite3.connect(DB_PATH, timeout=10)) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(sql, params)

            if cursor.rowcount == 0:
                conn.rollback()
                return None

            row = conn.execute(
                "SELECT price, quantity, version FROM books WHERE id = ?",
                (item_id,)
            ).fetchone()
            conn.commit()
            return row

        except sqlite3.Error:
            conn.rollback()
            raise


def replicated_write(item_id, check, sql, params):
    """
    Apply one write on the primary using the Lab 2 write sequence.

    Under the book lock: validate, invalidate the caches, commit, push to
    the backups, invalidate again. Rejected writes (404, 409) stop before
    the first invalidation, so they touch nothing.

    The SQLite transaction is closed before any HTTP call, so a slow
    frontend or backup never blocks writes to other books.

    Args:
        item_id: ID of the book.
        check: Function (price, quantity) -> error message or None.
        sql: Conditional UPDATE for commit_write().
        params: Parameters for the UPDATE.

    Returns:
        tuple: (row, None) on success, where row is (price, quantity,
        version), or (None, (response, status)) on failure.
    """
    # Books are never deleted, so an unknown ID can be rejected without
    # creating a lock for it.
    if read_book(item_id) is None:
        print(f"{tag()} Book {item_id} not found", flush=True)
        return None, (jsonify({"error": "Book not found"}), 404)

    started = time.perf_counter()

    with book_lock(item_id):
        lock_ms = elapsed_ms(started)
        price, quantity, _ = read_book(item_id)

        error = check(price, quantity)
        if error is not None:
            print(f"{tag()} Book {item_id} rejected: {error}", flush=True)
            return None, (jsonify({"error": error}), 409)

        # The lab requires the cache to be invalidated before the write.
        step = time.perf_counter()
        failed_before = invalidate_caches(item_id, INVALIDATE_ATTEMPTS_BEFORE)
        invalidate_before_ms = elapsed_ms(step)
        if failed_before:
            # The second invalidation below still covers this frontend.
            print(
                f"{tag()} WARNING book {item_id}: invalidation before write "
                f"failed for {failed_before}",
                flush=True
            )

        step = time.perf_counter()
        try:
            row = commit_write(item_id, sql, params)
        except sqlite3.Error:
            app.logger.exception("Catalog database update failed")
            return None, (jsonify({"error": "Database operation failed"}), 500)
        write_ms = elapsed_ms(step)

        if row is None:
            print(f"{tag()} Book {item_id} rejected by the stock guard", flush=True)
            return None, (jsonify({"error": "Insufficient stock"}), 409)

        step = time.perf_counter()
        failed_push = push_to_backups(item_id, *row)
        sync_ms = elapsed_ms(step)

        # A read that missed after the first invalidation may have fetched
        # the old row from a backup and cached it. This second round
        # removes such an entry, and the frontend's generation counter
        # stops a read that is still in flight from storing it later.
        step = time.perf_counter()
        failed_after = invalidate_caches(item_id, INVALIDATE_ATTEMPTS_AFTER)
        invalidate_after_ms = elapsed_ms(step)

        # The write is committed on the primary, so it is not undone.
        # The repair thread makes the backups and caches catch up.
        if failed_push:
            mark_pending(item_id, f"push not applied by {failed_push}")
        if failed_after:
            mark_pending(item_id, f"invalidation failed for {failed_after}")

    print(
        f"{tag()} WRITE book {item_id} | price {row[0]} | quantity {row[1]} | "
        f"version {row[2]} | lock {lock_ms}ms | invalidate {invalidate_before_ms}ms | "
        f"write {write_ms}ms | sync {sync_ms}ms | "
        f"invalidate again {invalidate_after_ms}ms | total {elapsed_ms(started)}ms",
        flush=True
    )
    return row, None


def forward_to_primary(method, endpoint, body=None):
    """
    Send a write to the primary and return its answer unchanged.

    A backup never applies a write itself, so there is only one order of
    writes. The call is never retried: after a timeout the primary may
    already have applied it.

    Args:
        method: HTTP method, "PUT" or "POST".
        endpoint: Catalog path, e.g. "/decrement/2".
        body: Optional JSON body.

    Returns:
        tuple: (JSON response, status). 503 if the primary cannot be reached.
    """
    if not PRIMARY_URL:
        print(f"{tag()} ERROR: no CATALOG_PRIMARY_URL to forward to", flush=True)
        return jsonify({"error": "Catalog primary unavailable"}), 503

    url = f"{PRIMARY_URL}{endpoint}"
    started = time.perf_counter()
    reply = call_many(method, [url], FORWARD_TIMEOUT, body)[url]

    try:
        if reply is None:
            raise ValueError("no reply")
        payload = reply.json()
    except ValueError:
        print(
            f"{tag()} Forward {method} {endpoint} to primary FAILED "
            f"after {elapsed_ms(started)}ms",
            flush=True
        )
        return jsonify({"error": "Catalog primary unavailable"}), 503

    print(
        f"{tag()} Forwarded {method} {endpoint} to primary | "
        f"status {reply.status_code} | {elapsed_ms(started)}ms",
        flush=True
    )
    return jsonify(payload), reply.status_code


def sync_pending():
    """
    Run one repair pass over the books waiting for sync.

    For each book it takes the book lock, reads the current row, pushes it
    and invalidates the caches. A book leaves the set only if all of that
    worked. The pass stops at the first failure, so a backup that is down
    costs one timeout per pass instead of one per book.

    The repair thread calls this every SYNC_INTERVAL seconds. Tests call
    it directly.

    Returns:
        list: Book IDs still pending after the pass.
    """
    for item_id in pending_books():
        with book_lock(item_id):
            row = read_book(item_id)

            reason = None
            if row is not None:
                failed = push_to_backups(item_id, *row)
                if failed:
                    reason = f"push not applied by {failed}"
                else:
                    failed = invalidate_caches(
                        item_id, INVALIDATE_ATTEMPTS_AFTER
                    )
                    if failed:
                        reason = f"invalidation failed for {failed}"

            if reason is not None:
                # Also reports books queued at startup, whose failure
                # was not logged yet.
                mark_pending(item_id, reason)
                break

            with _pending_guard:
                _pending.discard(item_id)
                was_reported = item_id in _reported
                _reported.discard(item_id)

        # Books queued at startup that sync at once were never failures.
        if was_reported:
            print(f"{tag()} SYNC RECOVERED book {item_id}", flush=True)

    return pending_books()


def sync_forever():
    """Repair thread: call sync_pending() every SYNC_INTERVAL seconds."""
    while True:
        time.sleep(SYNC_INTERVAL)
        try:
            sync_pending()
        except Exception:
            app.logger.exception("Catalog sync pass failed")


def start_primary_sync():
    """
    Prepare the primary at startup and start the repair thread.

    The primary may have crashed between a commit and its push, so every
    book is treated as pending once. Pushing an unchanged row is harmless.
    """
    if not BACKUP_URLS and not FRONTEND_URLS:
        return

    with closing(sqlite3.connect(DB_PATH, timeout=10)) as conn:
        ids = [row[0] for row in conn.execute("SELECT id FROM books")]

    with _pending_guard:
        _pending.update(ids)

    print(
        f"{tag()} Startup: {len(ids)} books scheduled for resync | "
        f"backups {BACKUP_URLS} | frontends {FRONTEND_URLS}",
        flush=True
    )
    threading.Thread(target=sync_forever, daemon=True).start()


def apply_snapshot(books):
    """
    Overwrite the local table with the primary's rows.

    Used only at backup startup, where the primary is the source of truth,
    so versions are not compared here.

    Args:
        books: List of dicts with id, title, topic, price, quantity,
            version and source.

    Returns:
        int: Number of rows written.
    """
    with closing(sqlite3.connect(DB_PATH, timeout=10)) as conn:
        conn.executemany(
            """
            INSERT INTO books (id, title, topic, price, quantity, version, source)
            VALUES (:id, :title, :topic, :price, :quantity, :version, :source)
            ON CONFLICT(id) DO UPDATE SET
                title = excluded.title,
                topic = excluded.topic,
                price = excluded.price,
                quantity = excluded.quantity,
                version = excluded.version,
                source = excluded.source
            """,
            books
        )
        conn.commit()

    return len(books)


def pull_snapshot():
    """
    Copy the primary's table before this backup starts listening.

    No push can arrive while the backup is not listening, so an old
    snapshot can never overwrite a newer push. If the primary stays
    unreachable the backup starts with its own data, and the primary's
    repair thread brings it up to date later.

    Returns:
        bool: True if the snapshot was applied.
    """
    url = f"{PRIMARY_URL}/internal/snapshot"

    for attempt in range(1, SNAPSHOT_ATTEMPTS + 1):
        started = time.perf_counter()
        reply = call_many("GET", [url], SNAPSHOT_TIMEOUT)[url]

        try:
            if reply is not None and reply.status_code == 200:
                count = apply_snapshot(reply.json())
                print(
                    f"{tag()} Startup snapshot from primary applied | "
                    f"{count} books | {elapsed_ms(started)}ms",
                    flush=True
                )
                return True
        except (ValueError, KeyError, TypeError, sqlite3.Error):
            app.logger.exception("Snapshot from primary could not be applied")

        if attempt < SNAPSHOT_ATTEMPTS:
            time.sleep(SNAPSHOT_RETRY_DELAY)

    print(
        f"{tag()} ERROR: primary {PRIMARY_URL} unreachable, starting with "
        f"local data. The primary will push changes when it can.",
        flush=True
    )
    return False


def valid_price(price):
    """
    Check that a value is a usable price.

    Args:
        price: Value from a JSON body.

    Returns:
        bool: True for a finite, non-negative number (not a bool).
    """
    return (
        not isinstance(price, bool)
        and isinstance(price, (int, float))
        and math.isfinite(price)
        and price >= 0
    )


def validate_update_body(data):
    """
    Check the JSON body of PUT /update/<id>.

    Args:
        data: Parsed JSON body, or None.

    Returns:
        str: Error message, or None if the body is valid.
    """
    if not isinstance(data, dict) or not data:
        return "Invalid JSON body"

    if set(data) - {"price", "quantity_delta"}:
        return "Unsupported update field"

    if "price" in data and not valid_price(data["price"]):
        return "Invalid price"

    if "quantity_delta" in data:
        delta = data["quantity_delta"]
        if isinstance(delta, bool) or not isinstance(delta, int):
            return "Invalid quantity_delta"

    return None


@app.route("/health", methods=["GET"])
def health():
    """
    Check that the service is running.

    Returns:
        200: {"service", "status"}.
    """
    return jsonify({
        "service": "catalog",
        "status": "running"
    }), 200


@app.route("/search/<topic>", methods=["GET"])
def search_books(topic):
    """
    List the books of one topic from this replica's copy.

    Args:
        topic: Topic name, compared without case.

    Returns:
        200: [{"id", "title"}, ...], empty if nothing matches.
    """
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT id, title FROM books WHERE LOWER(topic) = LOWER(?)",
            (topic,)
        ).fetchall()

    books = [
        {"id": row[0], "title": row[1]}
        for row in rows
    ]

    print(f"{tag()} Search topic: {topic} | Results: {len(books)}", flush=True)

    return jsonify(books), 200


@app.route("/info/<int:item_id>", methods=["GET"])
def book_info(item_id):
    """
    Return one book from this replica's copy.

    Args:
        item_id: ID of the book.

    Returns:
        200: {"title", "quantity", "price"}.
        404: book not found.
    """
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT title, quantity, price FROM books WHERE id = ?",
            (item_id,)
        ).fetchone()

    # Return 404 if the requested book does not exist.
    if row is None:
        print(f"{tag()} Book {item_id} not found", flush=True)
        return jsonify({"error": "Book not found"}), 404

    book = {
        "title": row[0],
        "quantity": row[1],
        "price": row[2]
    }

    print(f"{tag()} Info requested for book {item_id}", flush=True)

    return jsonify(book), 200


@app.route("/update/<int:item_id>", methods=["PUT"])
def update_book(item_id):
    """
    Change the price and/or the stock of a book.

    A backup checks the body and forwards valid writes to the primary.

    Args:
        item_id: ID of the book.

    Returns:
        200: {"id", "price", "quantity"}.
        400: invalid body.
        404: book not found.
        409: the stock would become negative.
        500: database error.
        503: (backup only) the primary cannot be reached.
    """
    data = request.get_json(silent=True)

    error = validate_update_body(data)
    if error is not None:
        print(f"{tag()} Update book {item_id} rejected: {error}", flush=True)
        return jsonify({"error": error}), 400

    if ROLE == "backup":
        return forward_to_primary("PUT", f"/update/{item_id}", data)

    delta = data.get("quantity_delta", 0)

    def check(price, quantity):
        return "Insufficient stock" if quantity + delta < 0 else None

    # COALESCE keeps the current price when the body has no price.
    row, failure = replicated_write(
        item_id,
        check,
        """
        UPDATE books
        SET price = COALESCE(?, price),
            quantity = quantity + ?,
            version = version + 1
        WHERE id = ? AND quantity + ? >= 0
        """,
        (data.get("price"), delta, item_id, delta)
    )
    if failure is not None:
        return failure

    return jsonify({
        "id": item_id,
        "price": row[0],
        "quantity": row[1]
    }), 200


@app.route("/decrement/<int:item_id>", methods=["POST"])
def decrement_stock(item_id):
    """
    Take one copy of a book from the stock.

    A backup forwards the request to the primary.

    Args:
        item_id: ID of the book.

    Returns:
        200: {"id", "quantity"} with the remaining stock.
        404: book not found.
        409: no copies left.
        500: database error.
        503: (backup only) the primary cannot be reached.
    """
    if ROLE == "backup":
        return forward_to_primary("POST", f"/decrement/{item_id}")

    def check(price, quantity):
        return "Insufficient stock" if quantity <= 0 else None

    # The book lock already prevents overselling. The condition in the
    # UPDATE stays as a second guard at the database level.
    row, failure = replicated_write(
        item_id,
        check,
        """
        UPDATE books
        SET quantity = quantity - 1, version = version + 1
        WHERE id = ? AND quantity > 0
        """,
        (item_id,)
    )
    if failure is not None:
        return failure

    return jsonify({
        "id": item_id,
        "quantity": row[1]
    }), 200


@app.route("/internal/replicate/<int:item_id>", methods=["PUT"])
def replicate_book(item_id):
    """
    Store a row pushed by the primary (backup only).

    The push is applied if it comes from a newer primary database (a
    larger source), or from the same database with a version that is not
    older. Otherwise it is ignored and answered with "applied": false. That
    happens when a push that timed out on the primary arrives after a newer
    one. A local row with an empty source was never synced and accepts any
    push.

    Args:
        item_id: ID of the book.

    Returns:
        200: {"id", "applied", "version", "source"} with the local row.
        400: invalid body.
        404: book not found.
        409: this replica is the primary.
    """
    if ROLE != "backup":
        return jsonify({"error": "Only a backup accepts replicated writes"}), 409

    data = request.get_json(silent=True)
    if (
        not isinstance(data, dict)
        or not valid_price(data.get("price"))
        or isinstance(data.get("quantity"), bool)
        or not isinstance(data.get("quantity"), int)
        or data["quantity"] < 0
        or isinstance(data.get("version"), bool)
        or not isinstance(data.get("version"), int)
        or not isinstance(data.get("source"), str)
        or not data["source"]
    ):
        return jsonify({"error": "Invalid replication body"}), 400

    started = time.perf_counter()

    with closing(sqlite3.connect(DB_PATH, timeout=10)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            """
            UPDATE books SET price = ?, quantity = ?, version = ?, source = ?
            WHERE id = ?
              AND (source < ? OR (source = ? AND version <= ?))
            """,
            (data["price"], data["quantity"], data["version"], data["source"],
             item_id, data["source"], data["source"], data["version"])
        )
        current = conn.execute(
            "SELECT version, source FROM books WHERE id = ?", (item_id,)
        ).fetchone()
        conn.commit()

    if current is None:
        print(f"{tag()} Replicate: book {item_id} not found", flush=True)
        return jsonify({"error": "Book not found"}), 404

    applied = cursor.rowcount == 1
    print(
        f"{tag()} REPLICATE book {item_id} | price {data['price']} | "
        f"quantity {data['quantity']} | version {data['version']} | "
        f"{'applied' if applied else f'IGNORED (local row is newer: version {current[0]})'} | "
        f"{elapsed_ms(started)}ms",
        flush=True
    )

    return jsonify({
        "id": item_id,
        "applied": applied,
        "version": current[0],
        "source": current[1]
    }), 200


@app.route("/internal/snapshot", methods=["GET"])
def snapshot():
    """
    Return every book with its version and source.

    A backup pulls this at startup. Tests and the smoke test also use it
    to compare replicas.

    An empty source means the row was written by this database (always
    the case on the primary), so this database's ID is reported instead.

    Returns:
        200: [{"id", "title", "topic", "price", "quantity", "version",
        "source"}, ...].
    """
    own_id = db_id()
    with closing(sqlite3.connect(DB_PATH, timeout=10)) as conn:
        rows = conn.execute(
            "SELECT id, title, topic, price, quantity, version, source "
            "FROM books ORDER BY id"
        ).fetchall()

    print(f"{tag()} Snapshot requested | {len(rows)} books", flush=True)

    return jsonify([
        {
            "id": row[0], "title": row[1], "topic": row[2],
            "price": row[3], "quantity": row[4], "version": row[5],
            "source": row[6] or own_id
        }
        for row in rows
    ]), 200


if __name__ == "__main__":
    # Sync work starts only here, never at import, so tests that import
    # this module do not get background threads or network calls.
    if ROLE == "backup":
        pull_snapshot()
    else:
        start_primary_sync()

    port = int(os.getenv("PORT", "5001"))
    app.run(host="0.0.0.0", port=port, threaded=True)
