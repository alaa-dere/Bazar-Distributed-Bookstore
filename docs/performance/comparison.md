# Bazar Lab 2: Cache Benchmark

## Experimental conditions

| Setting | Cache enabled | Cache disabled |
|---|---|---|
| Requests per case | 100 | 100 |
| Book ID | 2 | 2 |
| Base URL | http://localhost:5000 | http://localhost:5000 |

## Response times

| Request | Cache enabled avg (ms) | Cache disabled avg (ms) | Speedup (disabled/enabled) |
|---|---:|---:|---:|
| repeated_info | 7.977 | 16.942 | 2.12x |
| invalidated_info | 12.472 | 9.587 | 0.77x |
| search | 12.400 | 9.850 | 0.79x |

## Methodology and limitations

- `repeated_info`: repeated GET /info/<book_id> after priming (HITs when caching is enabled).
- `invalidated_info`: POST invalidate before each GET; only the GET latency is included in this column.
- `search`: GET /search/<topic>; not cached by the current frontend implementation.
- Invalidation overhead is reported separately in each mode summary JSON.
- Tests are sequential and client-side; these measurements exclude concurrent-load and buy-request benchmarks.
- The runner cannot verify the actual Docker CACHE_ENABLED setting. Confirm the container configuration and cache logs.
- Runs happen at different times and can be influenced by system load, warm-up, OS/Docker scheduling and network noise.
- Run several trials, report variability, and use synchronized replicas for later purchase/consistency experiments.
