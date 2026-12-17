#!/usr/bin/env python3
"""
Bazar.com Lab 2: replication smoke test against the running Compose stack.

Start the stack first:
    docker compose up --build -d --remove-orphans

Then run from the repository root:
    python scripts/smoke_replication.py

Everything printed (commands, HTTP calls, replies and container logs) is
also written to docs/lab2_replication_output.txt, so the saved file is
always real output. Uses only the standard library. Stops and starts
catalog2 in step 5; it never deletes containers or volumes.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "docs" / "lab2_replication_output.txt"

FRONTEND = "http://localhost:5000"
CATALOG1 = "http://localhost:5001"
CATALOG2 = "http://localhost:5011"
ORDER1 = "http://localhost:5002"
ORDER2 = "http://localhost:5012"
SERVICES = ["frontend", "catalog1", "catalog2", "order1", "order2"]
BOOK = 2

results = []


class Tee:
    """Write everything to the console and to the output file."""

    def __init__(self, path):
        self.file = path.open("w", encoding="utf-8", newline="\n")

    def write(self, text):
        sys.__stdout__.write(text)
        self.file.write(text)

    def flush(self):
        sys.__stdout__.flush()
        self.file.flush()


def now():
    """Return a UTC timestamp for `docker compose logs --since`, 1 s early."""
    return (datetime.now(timezone.utc) - timedelta(seconds=1)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def run(*args, show=True):
    """
    Run a command from the repository root and print it with its output.

    Returns:
        str: Combined stdout and stderr.
    """
    if show:
        print(f"$ {' '.join(args)}")
    done = subprocess.run(
        args, cwd=ROOT, capture_output=True, text=True,
        encoding="utf-8", errors="replace"
    )
    output = (done.stdout + done.stderr).rstrip()
    if show and output:
        print(output)
    return output


def http(method, url, body=None, show=True):
    """
    Send one HTTP request and print it with the reply.

    Args:
        method: HTTP method.
        url: Full URL.
        body: Optional JSON body.
        show: Print the request and reply.

    Returns:
        tuple: (status, parsed JSON or None). Status 0 if unreachable.
    """
    payload = None if body is None else json.dumps(body).encode()
    request = Request(url, data=payload, method=method,
                      headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=20) as reply:
            status, raw = reply.status, reply.read()
    except HTTPError as error:
        status, raw = error.code, error.read()
    except URLError as error:
        if show:
            print(f"> {method} {url}\n< unreachable: {error.reason}")
        return 0, None

    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if show:
        sent = "" if body is None else f" {json.dumps(body)}"
        print(f"> {method} {url}{sent}\n< {status} {json.dumps(data)}")
    return status, data


def logs(since, services, needle=None):
    """
    Print the services' own log lines since a time, in time order.

    docker compose groups lines by container, so they are sorted by their
    Docker timestamp here. Flask's request lines and startup banner are
    left out because the services already log each request themselves.

    Args:
        since: Start time for `docker compose logs --since`.
        services: Compose service names.
        needle: If given, only lines containing this text.
    """
    print(f"$ docker compose logs --no-color --timestamps --since {since} "
          f"{' '.join(services)}  (sorted by time; only [SERVICE] lines"
          + (f" containing {needle!r}" if needle else "") + ")")
    output = run("docker", "compose", "logs", "--no-color", "--timestamps",
                 "--since", since, *services, show=False)

    entries = []
    for line in output.splitlines():
        container, _, rest = line.partition("|")
        stamp, _, message = rest.strip().partition(" ")
        if not message.startswith("[") or (needle and needle not in message):
            continue
        entries.append((stamp, f"{container.strip():<11}| {stamp[11:23]} {message}"))

    for _, text in sorted(entries):
        print(text)


def check(name, ok):
    """Record and print one PASS/FAIL result."""
    results.append((name, ok))
    print(f"CHECK {'PASS' if ok else 'FAIL'}: {name}")


def wait_healthy(services, limit=120):
    """
    Wait until every given service reports healthy.

    Returns:
        bool: True if all became healthy within `limit` seconds.
    """
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        output = run("docker", "compose", "ps", "--format", "json", show=False)
        states = {}
        for line in output.splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            for entry in item if isinstance(item, list) else [item]:
                states[entry.get("Service")] = entry.get("Health")
        if all(states.get(service) == "healthy" for service in services):
            return True
        time.sleep(2)
    return False


def section(title):
    """Print a section header."""
    print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")


def snapshots_equal():
    """Read both catalog snapshots and print whether they match."""
    _, first = http("GET", f"{CATALOG1}/internal/snapshot", show=False)
    _, second = http("GET", f"{CATALOG2}/internal/snapshot", show=False)
    for name, rows in (("catalog1", first), ("catalog2", second)):
        print(f"{name}: " + ", ".join(
            f"#{row['id']} qty={row['quantity']} v={row['version']}" for row in rows or []
        ))
    return first is not None and first == second


def orders_of(base):
    """Return all orders stored on one order replica."""
    _, orders = http("GET", f"{base}/internal/orders", show=False)
    return orders or []


def main():
    """Run the five smoke checks and save the output."""
    sys.stdout = Tee(OUTPUT)
    print(f"Bazar Lab 2 replication smoke test, {datetime.now(timezone.utc).isoformat(timespec='seconds')}")

    section("1. All five services are healthy")
    check("all 5 services healthy", wait_healthy(SERVICES))
    run("docker", "compose", "ps")

    section(f"2. Info for book {BOOK} twice through the frontend: MISS, then HIT")
    # Start from an empty cache entry so the first read is a real miss.
    http("POST", f"{FRONTEND}/cache/invalidate/{BOOK}")
    _, before = http("GET", f"{FRONTEND}/cache/stats")
    since = now()
    http("GET", f"{FRONTEND}/info/{BOOK}")
    http("GET", f"{FRONTEND}/info/{BOOK}")
    _, after = http("GET", f"{FRONTEND}/cache/stats")
    logs(since, ["frontend"], "CACHE")
    check("first read MISS, second read HIT",
          after["misses"] == before["misses"] + 1 and after["hits"] == before["hits"] + 1)

    section(f"3. Buy book {BOOK}, then info again: MISS with the new quantity")
    _, info = http("GET", f"{CATALOG1}/info/{BOOK}")
    if info["quantity"] < 2:
        # Earlier runs may have sold the stock; refill it through the primary.
        http("PUT", f"{CATALOG1}/update/{BOOK}", {"quantity_delta": 5})
        _, info = http("GET", f"{CATALOG1}/info/{BOOK}")
    expected = info["quantity"] - 1
    orders_before = {order["id"] for order in orders_of(ORDER1)}

    since = now()
    status, _ = http("POST", f"{FRONTEND}/purchase/{BOOK}")
    _, stats_before = http("GET", f"{FRONTEND}/cache/stats")
    _, info = http("GET", f"{FRONTEND}/info/{BOOK}")
    _, stats_after = http("GET", f"{FRONTEND}/cache/stats")
    logs(since, ["frontend", "catalog1", "catalog2", "order1", "order2"])
    check("purchase returned 200", status == 200)
    check(f"next info is a MISS with quantity {expected}",
          stats_after["misses"] == stats_before["misses"] + 1
          and info["quantity"] == expected)

    section("4. Both catalogs and both order databases agree")
    check("catalog1 and catalog2 snapshots identical", snapshots_equal())
    first, second = orders_of(ORDER1), orders_of(ORDER2)
    new = [order for order in first if order["id"] not in orders_before]
    for order in new:
        print(f"new order: {json.dumps(order)}")
    print(f"order1 has {len(first)} orders, order2 has {len(second)} orders")
    check("order1 and order2 contain the same orders (same id and created_at)",
          len(new) == 1 and first == second)

    section("5. Stop catalog2, buy once, start it again: it catches up")
    since = now()
    run("docker", "compose", "stop", "catalog2")
    # Buy through order1, which uses the primary; order2 reads from catalog2.
    status, _ = http("POST", f"{ORDER1}/purchase/{BOOK}")
    check("purchase with catalog2 stopped returned 200", status == 200)
    http("GET", f"{CATALOG2}/info/{BOOK}")
    _, primary = http("GET", f"{CATALOG1}/info/{BOOK}")
    run("docker", "compose", "start", "catalog2")
    check("catalog2 healthy again", wait_healthy(["catalog2"]))
    # Give the primary's repair thread (every 2 s) time to run once.
    time.sleep(5)
    _, backup = http("GET", f"{CATALOG2}/info/{BOOK}")
    check("catalog2 caught up", snapshots_equal() and backup == primary)
    logs(since, ["catalog1", "catalog2"])

    section("Summary")
    for name, ok in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    failed = sum(not ok for _, ok in results)
    print(f"\n{len(results) - failed} passed, {failed} failed")
    sys.stdout.flush()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
