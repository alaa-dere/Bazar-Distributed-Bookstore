# Bazar Lab 2 performance

## Method

Run `7d3a9c21`. Two fresh five-service Compose projects, cache on then off (verified with printenv and cache counters). Each ran one priming read, 5 excluded warm-up cycles and 3 sequential rounds of 20 cycles. Book 2 started at 70 copies.

Each cycle repeated GET /info/2, searched for distributed systems, invalidated book 2, read it again, bought one copy via the Frontend and read it again. All info pools these three reads. With caching on, the repeated read hit and both post-event reads missed. Disabled reads bypassed the cache. Counter checks, stock checks and order history checks were timed separately and excluded.

## Results

Pooled milliseconds, nearest-rank p95. Order rows group Frontend purchase latency by logged destination. Subgroups overlap totals.

| Cache | Case | n | Mean | Median | p95 | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| on | repeated_info | 60 | 11.603 | 4.840 | 32.995 | 2.615 | 38.540 |
| on | all_info | 180 | 14.143 | 8.200 | 32.542 | 2.615 | 44.054 |
| on | hits | 60 | 11.603 | 4.840 | 32.995 | 2.615 | 38.540 |
| on | search | 60 | 15.426 | 9.437 | 35.681 | 5.800 | 39.136 |
| on | invalidate | 60 | 10.378 | 4.720 | 25.353 | 2.765 | 32.504 |
| on | after_invalidation | 60 | 16.833 | 13.684 | 34.362 | 5.849 | 38.896 |
| on | misses | 120 | 15.413 | 9.138 | 31.738 | 5.849 | 44.054 |
| on | purchase | 60 | 67.140 | 64.817 | 83.774 | 48.814 | 104.568 |
| on | order2 | 30 | 69.752 | 69.184 | 87.497 | 53.456 | 104.568 |
| on | after_purchase | 60 | 13.992 | 7.511 | 31.154 | 5.875 | 44.054 |
| on | order1 | 30 | 64.528 | 61.302 | 82.919 | 48.814 | 98.330 |
| off | repeated_info | 60 | 19.759 | 20.014 | 35.601 | 7.098 | 39.475 |
| off | all_info | 180 | 17.312 | 18.424 | 35.601 | 6.226 | 42.066 |
| off | search | 60 | 18.398 | 20.050 | 36.169 | 6.223 | 38.125 |
| off | invalidate | 60 | 14.511 | 15.677 | 31.944 | 3.178 | 32.489 |
| off | after_invalidation | 60 | 15.796 | 10.870 | 35.691 | 6.268 | 42.066 |
| off | purchase | 60 | 68.409 | 67.273 | 92.754 | 45.989 | 103.706 |
| off | order2 | 30 | 69.077 | 67.744 | 87.221 | 50.456 | 103.706 |
| off | after_purchase | 60 | 16.382 | 11.162 | 33.630 | 6.226 | 38.187 |
| off | order1 | 30 | 67.741 | 65.577 | 94.312 | 45.989 | 96.727 |

## Comparison

Mean reduction = 100 × (off − on) / off. Speedup = off / on. Negative reductions indicate slower responses with caching.

| Case | Reduction | Speedup |
|---|---:|---:|
| all_info | 18.31% | 1.22× |
| repeated_info | 41.28% | 1.70× |
| search | 16.15% | 1.19× |
| invalidate | 28.48% | 1.40× |
| after_invalidation | -6.57% | 0.94× |
| purchase | 1.86% | 1.02× |
| after_purchase | 14.59% | 1.17× |

![Reads and invalidation](reads.svg)

![Purchases](purchases.svg)

## Observations and limits

Repeated reads ran at 1.70× the uncached rate by mean latency. Including both refills gave 1.22×. Every purchase alternated between Order services. Both catalogs showed the expected decrement, the first Frontend book read returned fresh stock and both order histories contained the same new successful order at check time.

Client timings include loopback TCP connection through response body, Docker and service work. They do not isolate replication overhead. Fixed mode order, host load, verification traffic and the one-book hit fraction limit generalization. Sequential checks cannot establish strong consistency, concurrent throughput or behavior during failures. See summary.json for individual rounds and raw_*.csv for request status and timing. Round zero covers setup and warm-up.
