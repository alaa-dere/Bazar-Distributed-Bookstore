#!/usr/bin/env python3
"""
Bazar.com Lab 2: record a sample run of every feature.

Start the stack first:
    docker compose up --build -d --remove-orphans

Then run from the repository root:
    python scripts/sample_output.py

It runs the real command line client and a few direct HTTP calls, then adds
the service logs of the same run. Everything is written to
docs/lab2_sample_output.txt, so the saved file is always real output.
Replication and recovery are covered by scripts/smoke_replication.py.

It buys copies of book 5 and book 7 and puts the same number back at the
end, so the stock finishes as it started. No volumes are deleted.
"""

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "docs" / "lab2_sample_output.txt"

FRONTEND = "http://localhost:5000"
CATALOG1 = "http://localhost:5001"
CATALOG2 = "http://localhost:5011"
SERVICES = ["frontend", "catalog1", "catalog2", "order1", "order2"]
CACHED_BOOK = 5
SOLD_OUT_BOOK = 7

lines = []


def say(text=""):
    """Print text and keep it for the output file."""
    print(text, flush=True)
    lines.append(text)


def section(title):
    """Start a new numbered part of the output."""
    say(f"\n{title}\n{'=' * len(title)}")


def client(*args):
    """
    Run client/client.py and record the command with its output.

    Args:
        args: Client arguments, e.g. "info", "5".

    Returns:
        str: What the client printed.
    """
    shown = " ".join(f'"{arg}"' if " " in arg else arg for arg in args)
    say(f"\n$ python client/client.py {shown}")
    done = subprocess.run(
        [sys.executable, "client/client.py", *args], cwd=ROOT,
        capture_output=True, text=True, encoding="utf-8",
        env={**os.environ, "FRONTEND_URL": FRONTEND, "PYTHONIOENCODING": "utf-8"}
    )
    output = (done.stdout + done.stderr).rstrip()
    say(output)
    return output


def http(method, url, body=None):
    """
    Send one request and record it with its JSON reply.

    Args:
        method: HTTP method.
        url: Full URL.
        body: Optional JSON body.

    Returns:
        The JSON reply.

    Raises:
        requests.HTTPError: if the status is an error, so a broken run is
            never saved as sample output.
    """
    say(f"\n> {method} {url}{' ' + json.dumps(body) if body else ''}")
    reply = requests.request(method, url, json=body, timeout=20)
    say(f"< {reply.status_code} {json.dumps(reply.json())}")
    reply.raise_for_status()
    return reply.json()


def service_logs(since):
    """
    Record the services' own log lines since the start of the run.

    Args:
        since: UTC start time for docker compose logs.
    """
    for service in SERVICES:
        done = subprocess.run(
            ["docker", "compose", "logs", "--no-color", "--no-log-prefix",
             "--since", since, service],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
            errors="replace"
        )
        done.check_returncode()
        say(f"\n== {service} ==")
        # Keep the [SERVICE] lines, not Flask access logs or health checks.
        for line in done.stdout.splitlines():
            if line.startswith("["):
                say(line)


def main():
    """Run the scenario and save the output file."""
    started = datetime.now(timezone.utc)
    say("Bazar.com Lab 2 - Sample Output")
    say(f"Recorded by scripts/sample_output.py on {started:%Y-%m-%d %H:%M} UTC")

    section("1. Search: old books and the three new ones (5, 6, 7)")
    client("search", "distributed systems")
    client("search", "undergraduate school")

    section("2. Cache: the first read is a MISS, the second a HIT")
    http("POST", f"{FRONTEND}/cache/invalidate/{CACHED_BOOK}")
    http("GET", f"{FRONTEND}/cache/stats")
    client("info", str(CACHED_BOOK))
    client("info", str(CACHED_BOOK))
    http("GET", f"{FRONTEND}/cache/stats")

    section("3. Purchase: the cached entry is invalidated, the next read is fresh")
    client("purchase", str(CACHED_BOOK))
    client("info", str(CACHED_BOOK))
    http("GET", f"{FRONTEND}/cache/stats")

    section("4. New stock through catalog2: forwarded to the primary, cache invalidated")
    http("PUT", f"{CATALOG2}/update/{CACHED_BOOK}", {"quantity_delta": 1})
    client("info", str(CACHED_BOOK))
    http("GET", f"{CATALOG1}/info/{CACHED_BOOK}")
    http("GET", f"{CATALOG2}/info/{CACHED_BOOK}")

    section("5. Errors: sold out (409) and unknown book (404)")
    stock = requests.get(f"{CATALOG1}/info/{SOLD_OUT_BOOK}", timeout=20).json()["quantity"]
    for _ in range(stock):
        client("purchase", str(SOLD_OUT_BOOK))
    client("purchase", str(SOLD_OUT_BOOK))
    client("info", "99")
    if stock:
        http("PUT", f"{CATALOG1}/update/{SOLD_OUT_BOOK}", {"quantity_delta": stock})

    section("6. Service logs of this run")
    service_logs((started - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))

    OUTPUT.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print(f"\nSaved {OUTPUT}")


if __name__ == "__main__":
    main()
