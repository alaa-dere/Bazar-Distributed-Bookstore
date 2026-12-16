# Lab 2 frontend API

These unauthenticated endpoints are intended for the internal lab network.
The frontend runs at `http://frontend:5000` in Docker and
`http://localhost:5000` on the host. Each process owns its cache and counters.

## POST /cache/invalidate/<book_id>

Supply a positive integer book ID in the path. No body is required.

```sh
curl -X POST http://frontend:5000/cache/invalidate/2
```

HTTP 200 acknowledges local invalidation, including when the book was absent.

```json
{"status":"invalidated","book_id":2}
```

The frontend performs no Catalog lookup. Repeating the request leaves the
entry absent unless a concurrent read refills it. Each enabled invalidation
increments the counter and advances the book's generation, even on a miss.
A read started under an older generation can still return its result to its
caller but cannot store it after invalidation. With caching disabled the
request succeeds without changing counters.

| HTTP status | Cause | Response |
| --- | --- | --- |
| 400 | Zero, negative or non-integer path value | `{"error":"Book ID must be a positive integer"}` |
| 404 | Missing ID or unmatched path | Flask default error page |
| 405 | Unsupported method on a matched path | Flask default error page with Allow header |
| 500 | Cache invalidation failed | `{"error":"Cache invalidation failed"}` |

## GET /cache/stats

No body is required. HTTP 200 returns a snapshot of process-local counters
since startup. The response contains no book data or IDs.

```json
{"hits":1,"misses":2,"invalidations":1}
```

The invalidation count includes successful local purchase notifications and
repeated API calls while caching is enabled. Unsupported methods return 405.

## Backend replica integration

Backend calls are planned for integration. After a price or stock change
commits, the writer should send the POST for each affected ID to every
frontend cache process. Retry timeouts and transient failures. A single
acknowledgement covers only the receiving process.

Invalidation alone cannot guarantee strong consistency. If a writer
invalidates before committing, a read can miss after invalidation, fetch the
old quantity before commit and store it under the new generation. Even a
post-commit notification leaves a window before delivery, and a lagging
replica can still supply stale data.

Integration must coordinate reads and writes across replicas and frontend
caches. For example, gate reads for the affected book until the write is
visible on eligible replicas and all caches acknowledge invalidation.
The coordinator can use the same POST and acknowledgement within that
protocol. Phase 2 provides no such gate.

## Round-robin forwarding

Set comma-separated base URLs in the frontend environment before startup.
These example hostnames require separately deployed replicas.

```env
CATALOG_REPLICAS=http://catalog1:5001,http://catalog2:5001
ORDER_REPLICAS=http://order1:5002,http://order2:5002
```

The frontend trims whitespace and trailing slashes and ignores empty entries.
Each nonempty list overrides its Lab 1 URL. If the list is missing or empty,
the frontend uses a single address from the following table.

| Pool | Lab 1 variable | Local default | Request timeout |
| --- | --- | --- | --- |
| Catalog | `CATALOG_URL` | `http://localhost:5001` | 5 seconds |
| Order | `ORDER_URL` | `http://localhost:5002` | 15 seconds |

Each frontend process starts at the first address in each list. The pools
advance independently in list order and wrap around. Selection is synchronized
across threads. HTTP calls can overlap and finish in a different order.
Each forwarded request logs the selected replica and endpoint.

- Searches and uncached book reads share the Catalog rotation. A cache hit
  leaves the rotation unchanged. With caching disabled every read advances it.
- Every purchase uses the next Order replica. HTTP 200 still invalidates the
  local book entry. Cache management and health requests use neither pool.

Each attempt consumes one turn even if it fails. The frontend preserves backend
JSON and status codes, returns 504 on timeout and 503 for connection errors or
invalid JSON. It never retries a failed purchase on another replica. A timeout
can occur after the purchase has already been recorded.

The current Compose configuration uses one address per service. Multi-replica
integration requires deploying the replicas, configuring the lists and testing
write coordination and cache invalidation across processes. Rotation provides
no health checks, failover or replica consistency guarantees.
