# Lab 2 replication and backend consistency

This document describes how the Catalog and Order replicas keep their
databases and the frontend cache consistent. The public API in
[API_CONTRACT.md](API_CONTRACT.md) is unchanged: the same endpoints return the
same JSON. The frontend side is described in
[LAB2_FRONTEND_CONTRACT.md](LAB2_FRONTEND_CONTRACT.md).

## Roles

| Service | Replicas | Protocol |
| --- | --- | --- |
| Catalog | `catalog1` (primary), `catalog2` (backup) | Primary-backup. Only the primary applies writes. |
| Order | `order1`, `order2` | Both accept purchases and copy each order to the other. |

- **Catalog primary.** It applies every `PUT /update` and `POST /decrement`,
  invalidates the frontend caches and pushes each new row to the backups.
- **Catalog backup.** It answers `/search` and `/info` from its own copy. It
  checks the body of an `/update` (400 locally), then forwards every write to
  the primary and returns the primary's JSON and status unchanged.
- **Order replicas.** Orders are only added, never changed, and their IDs are
  UUIDs, so both replicas can create orders at the same time without
  conflicts. Every order is copied to the peer, and duplicates are ignored.

In Compose, `order1` uses `catalog1` and `order2` uses `catalog2`. Purchases
through `order2` therefore reach the primary through the backup's forwarding.

## Environment variables

| Service | Variable | Meaning | Default |
| --- | --- | --- | --- |
| Catalog | `CATALOG_ROLE` | `primary` or `backup` | `primary` |
| Catalog | `CATALOG_PRIMARY_URL` | Primary base URL (backup only) | none |
| Catalog | `CATALOG_BACKUPS` | Comma-separated backup base URLs (primary only) | none |
| Catalog | `FRONTEND_URLS` | Comma-separated frontend base URLs to invalidate (primary only) | none |
| Order | `CATALOG_URL` | Catalog replica this order replica talks to | `http://localhost:5001` |
| Order | `ORDER_PEERS` | Comma-separated base URLs of the other order replicas | none |
| Frontend | `CATALOG_REPLICAS`, `ORDER_REPLICAS` | Round-robin lists (see the frontend contract) | Lab 1 URLs |

With none of these set, each service runs alone as in Lab 1.

Compose host ports: frontend 5000, catalog1 5001, catalog2 5011, order1 5002,
order2 5012. Inside the network the catalogs listen on 5001 and the order
replicas on 5002.

## Internal endpoints

These endpoints are only meant for the internal network and have no
authentication.

### Catalog

| Endpoint | Where | Purpose |
| --- | --- | --- |
| `PUT /internal/replicate/<id>` | backup | Store a row pushed by the primary |
| `GET /internal/snapshot` | any | All books with their versions |

`PUT /internal/replicate/<id>` takes **absolute** values, not a delta, so a
repeated push is harmless:

```json
{"price": 50.0, "quantity": 4, "version": 7, "source": "1797451200123456789-3f9c2a1b"}
```

| Status | Meaning |
| --- | --- |
| 200 | `{"id": 2, "applied": true, "version": 7, "source": "..."}` |
| 200 | `{"id": 2, "applied": false, "version": 8, "source": "..."}`: the push was older than the local row and was ignored |
| 400 | Invalid body |
| 404 | Unknown book |
| 409 | Sent to the primary |

`GET /internal/snapshot` returns
`[{"id", "title", "topic", "price", "quantity", "version", "source"}, ...]`.

### Versions and sources

Pushes have a hard deadline (see the timeout budget below), so a push that
timed out can still arrive after a newer one. Two values stop it from
overwriting newer data:

- **version:** every write on the primary increments the book's version.
- **source:** the ID of the primary's database file. It is created once,
  together with the file, and starts with the creation time, so a newer
  database sorts after an older one.

A backup stores both values for each row and applies a push only if it comes
from a newer database (`source` is larger), or from the same database with a
version that is not lower. A row that was never synced (empty source)
accepts any push.

- A late push from the **same** primary database has a lower version and is
  ignored.
- If the primary's **database is rebuilt** (for example a new empty volume),
  its versions start again at 0. Its new source is larger, so a running
  backup still takes its rows at the primary's startup resync. A backup that
  restarts takes the snapshot anyway.
- The primary counts a push as successful only if the backup answers
  `"applied": true`. A push that was ignored means the two rows differ, so
  the book stays pending and is logged as `SYNC FAILED`, never as synced.

### Order

| Endpoint | Purpose |
| --- | --- |
| `POST /internal/orders` | Store orders from a peer. Body `{"orders": [...]}`. Returns `{"received", "inserted"}`. Known IDs are skipped. |
| `GET /internal/orders` | Every order on this replica |

An order is `{"id", "book_id", "book_title", "status", "created_at"}`. The
replica that creates the order sets `id` (UUID4) and `created_at` (UTC,
ISO 8601), so both copies are identical.

## Write sequence on the catalog primary

`PUT /update/<id>` and `POST /decrement/<id>` run this sequence while holding
**one lock per book**:

1. **Validate.** The book exists and there is enough stock. A 400, 404 or 409
   stops here: nothing is invalidated, written or pushed.
2. **Invalidate** the book in every frontend cache. The lab requires this
   step before the write.
3. **Commit** locally with `BEGIN IMMEDIATE` and a conditional `UPDATE`
   (`quantity > 0` for a decrement), which also increments the version. The
   condition is a second guard behind the lock.
4. **Push** the absolute price, quantity and version to every backup.
5. **Invalidate again.**
6. Return the response.

The SQLite transaction is closed before any HTTP call. A slow frontend or
backup only delays writes to the same book.

The lock keeps the check and the commit together, so two buyers of the last
copy cannot both succeed, even when they come through different order and
catalog replicas. It also makes the pushes for one book reach the backup in
commit order.

### Why there are two invalidations

The frontend contract explains that one invalidation before the commit is
not enough. Suppose a read misses right after step 2, reaches the backup
before step 4 and gets the old row. The read started after the invalidation,
so its generation is current and the frontend stores the old row.

The second invalidation (step 5) runs after the primary and the backups have
the new row:

- If the stale read already stored its row, step 5 removes it.
- If the stale read is still in flight, step 5 advances the generation and
  the frontend refuses to store the row.

So once a write has returned success, no frontend cache holds data older
than that write, as long as step 5 was acknowledged. A read that runs during
the write may still return the old value to its own caller. That read is
concurrent with the write, so this is allowed.

The tests `test_read_after_first_invalidation_is_removed` and
`test_slow_read_with_old_value_is_not_cached` reproduce both cases.

## Timeout budget

The Order Service waits 5 s (`CATALOG_TIMEOUT`) for every catalog call. If a
write on the primary took longer, Order would return 503 although the stock
was already taken. Each step therefore has a hard limit. The calls run in
threads that are waited for with a deadline, because `requests` applies its
timeout to the connection and to each read separately.

| Step | Attempts x limit | Worst case |
| --- | --- | --- |
| First invalidation | 2 x 0.5 s | 1.0 s |
| Push to backups | 1 x 1.0 s | 1.0 s |
| Second invalidation | 1 x 0.5 s | 0.5 s |
| **Primary write** | | **2.5 s** + commit |
| Backup forwarding a write to the primary | 1 x 4.0 s | 4.0 s, then 503 |
| Order copying an order to its peer | 1 x 1.0 s | 1.0 s |

- All frontends are contacted in parallel, and so are all backups. The
  budget does not grow with the length of the lists.
- Only the frontends that failed are retried in the first invalidation.
- Forwarding is never retried: after a timeout the primary may already have
  applied the write.
- The frontend's own timeouts (5 s for Catalog, 15 s for Order) and Order's
  5 s catalog timeout are unchanged.

The constants are at the top of `catalog/app.py` and `order/app.py`.

The `requests` timeout does not cover the DNS lookup. In Docker, looking up
the name of a stopped container took 3.8 s to 7.8 s before it failed.
Without the hard deadline, one push to a stopped backup would use up
Order's whole 5 s. With it, the smoke test measured `sync 1000.4ms` while
`catalog2` was stopped.

The calls that missed their deadline keep running in the background.
Such a call can still reach the backup a few seconds later. The smoke test
shows this: the same version 4 push arrived three times after `catalog2`
restarted. This is harmless, because a push holds absolute values and the
version check ignores older ones. Each such call lasts until its lookup or
timeout ends, about 10 s at most.

## Failure handling

A write that the primary has committed is never undone. Failures after the
commit are repaired in the background instead of failing the request.

| Failure | Effect on the request | Repair |
| --- | --- | --- |
| Frontend down or slow at step 2 | None (warning logged; step 5 covers it) | none needed |
| Backup down at step 4 | None | Book marked pending |
| Frontend down at step 5 | None | Book marked pending |
| Primary down, write sent to the backup | 503 `{"error": "Catalog primary unavailable"}`, nothing changed | none |
| Order peer down | None | Order marked pending |

**Catalog repair.** The primary keeps a thread-safe set of pending book IDs.
Every 2 s a background thread runs `sync_pending()`. For each pending book it
takes the book lock, reads the **current** row, pushes it to the backups and
invalidates the caches. The book leaves the set only if all of that worked.
The pass stops at the first failure, so a backup that is down costs one
timeout per pass instead of one per book.

**Order repair.** Each replica keeps the IDs of the orders a peer has not
received. Every 2 s `sync_peers()` sends them again and clears them only on
success.

**Startup.**

- The catalog primary marks every book as pending, in case it crashed
  between a commit and its push. Pushing an unchanged row is harmless.
- The catalog backup pulls `/internal/snapshot` **before** it starts
  listening, with up to 5 attempts. No push can arrive before the snapshot,
  so an old snapshot never overwrites a newer push. If the primary stays
  unreachable, the backup logs an `ERROR` and starts with its own data. The
  primary's repair thread then brings it up to date.
- Each order replica pulls the orders it is missing from its peer and sends
  the ones the peer is missing. Orders are never changed or deleted, so the
  union of both sets is always correct. If the peer is not up yet, the
  repair thread does the exchange later.
- Threads and startup sync run only when a service is started as a program
  (`python app.py`), never when a test imports it.

**Logging.** A failure is logged once when it starts (`SYNC FAILED`) and once
when it is repaired (`SYNC RECOVERED`), not on every retry. Every write logs
its timings. These lines come from a local run; the second write shows the
1 s push limit while the backup was stopped:

```text
[CATALOG-PRIMARY] WRITE book 2 | price 50.0 | quantity 2 | version 3 | lock 0.0ms | invalidate 2.8ms | write 62.1ms | sync 7.4ms | invalidate again 3.4ms | total 76.2ms
[CATALOG-PRIMARY] SYNC FAILED book 3: push failed for ['http://127.0.0.1:6011']. Retrying every 2s
[CATALOG-PRIMARY] WRITE book 3 | price 40.0 | quantity 4 | version 1 | lock 0.0ms | invalidate 17.0ms | write 4.7ms | sync 1010.0ms | invalidate again 25.8ms | total 1059.3ms
[CATALOG-PRIMARY] SYNC RECOVERED book 3
[CATALOG-REPLICA] Startup snapshot from primary applied | 7 books | 66.9ms
[CATALOG-REPLICA] REPLICATE book 2 | price 50.0 | quantity 2 | version 3 | applied | 4.0ms
[CATALOG-REPLICA] Forwarded POST /decrement/2 to primary | status 200 | 118.4ms
[ORDER] bought book RPCs for Noobs (order 61f4f2ce-406d-4f5a-913e-9f82a494d21f) | decrement 94.9ms | record 4.2ms | sync 32.8ms | total 157.8ms
```

## Local databases

- **Catalog.** A Lab 1 `catalog.db` gets the new `version` and `source`
  columns and a `meta` table holding the database ID at startup. This keeps
  all data, and the missing Lab 2 books are added.
- **Orders.** The `id` column is now a TEXT UUID. A Lab 1 `orders.db` with
  integer IDs is **not** migrated or deleted. The service stops with an
  `OldSchemaError` that names the file. Move or delete the file yourself, or
  set `ORDER_DB_PATH` to a new file.

Compose uses new volume names (`catalog1_data`, `catalog2_data`,
`order1_data`, `order2_data`), so the Lab 1 volumes are left as they were.

## Known limitations

- **The primary is a single point of failure for writes.** While `catalog1`
  is down, purchases and updates return 503. Reads still work from the
  backup. There is no failover or election.
- **Stale window while a backup is unreachable.** If `catalog2` misses a push
  but stays reachable for reads, it can serve the old row (and a frontend can
  cache it) until the next repair pass succeeds. This lasts about 2 s after
  the backup is reachable again. The repair also invalidates the caches.
- **Unreachable frontend.** If a frontend that is still running cannot be
  reached at step 5, it can serve a cached old row until the repair pass
  reaches it. A frontend that crashed has an empty cache.
- **Ambiguous timeout.** A timeout does not tell the caller whether the write
  happened. If many writes wait on the same book lock, a write can commit
  after Order's 5 s timeout. Order then returns 503 although the stock was
  taken and no order is saved. The same applies when a backup's 4 s
  forwarding limit runs out. Writes are not retried, so a write is never
  applied twice, but such a copy is lost until someone corrects it.
- **Clocks.** A rebuilt primary is recognized because its database ID
  starts with a later creation time. This assumes the clock does not go
  backwards between the two databases. All containers share the host clock.
  If that assumption fails, the backup ignores the new primary's pushes.
  This is logged as `SYNC FAILED` and is repaired by restarting the backup,
  which takes the snapshot.
- **No authentication** on the internal endpoints, as in the frontend
  contract.
