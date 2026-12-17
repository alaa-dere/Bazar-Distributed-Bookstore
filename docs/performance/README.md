# Replicated Lab 2 experiments

From the repository root, run the following with Python 3.11 and Docker Compose supporting `!override` and `up --wait`.

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe scripts/benchmark_cache.py --warmup 5 --rounds 3 --requests 20
```

The benchmark replaces the old manually labelled read-only CLI. It runs both modes and **writes orders**. Each invocation creates a random eight-digit hexadecimal ID and an exclusive results directory here. Files directly in this directory from the earlier read-only experiment are historical.

Each mode runs the five services from docker-compose.yml with the corresponding cache overlay and scripts/benchmark.compose.yml. Leave loopback ports 15500–15504 free and avoid other client traffic. They map to frontend, catalog1, catalog2, order1 and order2 in that order. Use a local Docker daemon.

Projects are named `bazarbench_<id>_on` and `bazarbench_<id>_off`. Each creates four new volumes with its project name followed by `_catalog1_data`, `_catalog2_data`, `_order1_data` and `_order2_data`. The runner refuses existing volumes. It checks for empty order histories and five copies of book 2 before adding one copy per planned purchase, including warm-up. It tears down each scoped project in a finally block. A hard interruption can leave resources behind. Inspect the exact printed project name before any manual cleanup. Never run an unscoped volume teardown.

Open `<id>/report.md` for results. The two raw CSVs include setup, warm-up and verification requests. A failed request or check aborts the run without publishing a comparison. Inspect failure.txt and any partial CSVs. Retry with a fresh ID. The previous run is retained.
