"""Sequential Lab 2 experiment. Only runs against fresh benchmark projects."""
import argparse
import csv
import json
import math
import re
import secrets
import statistics
import subprocess
import time
from collections import defaultdict
from http.client import HTTPConnection
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVICES = ("frontend", "catalog1", "catalog2", "order1", "order2")
PORTS = dict(zip(SERVICES, range(15500, 15505)))
INFO = "/info/2"
CASES = ("repeated_info", "search", "invalidate", "after_invalidation",
         "purchase", "after_purchase")
MODES = ("on", "off")


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def docker(*args):
    return subprocess.check_output(["docker", *args], cwd=ROOT, text=True).strip()


def validate(config, project, existing):
    require(re.fullmatch(r"bazarbench_[0-9a-f]{8}_(on|off)", project)
            and config["name"] == project, "Unsafe project")
    require(set(config["services"]) == set(SERVICES), "Unexpected services")
    volumes = config["volumes"]
    require(set(volumes) == {s + "_data" for s in SERVICES[1:]}, "Unexpected volumes")
    for key, spec in volumes.items():
        name = project + "_" + key
        require(spec == {"name": name} and name not in existing,
                f"Unsafe or existing volume {name}")
    network = config["networks"]["default"]
    require(network["name"] == project + "_default" and not network.get("external"),
            "Shared network")
    for name, service in config["services"].items():
        mounts = service.get("volumes", [])
        expected = [] if name == "frontend" else [("volume", name + "_data", "/data")]
        require([(v["type"], v["source"], v["target"]) for v in mounts] == expected,
                f"Unsafe mounts on {name}")
        require(set(service["networks"]) == {"default"}, "Unexpected network")
        port, = service["ports"]
        require(port["host_ip"] == "127.0.0.1" and int(port["published"]) == PORTS[name],
                f"Unexpected binding for {name}")


def check_orders(previous, first, second, title):
    require(first == second and len(first) == len(previous) + 1,
            "Order replicas disagree or wrong order count")
    current = {row["id"]: row for row in first}
    require(len(current) == len(first) and all(current.get(k) == v for k, v in previous.items()),
            "Duplicate or changed order")
    new_id, = current.keys() - previous.keys()
    row = current[new_id]
    require(new_id and row["status"] == "success" and row["book_id"] == 2
            and row["book_title"] == title, "Unexpected new order")
    return current, new_id


class Trial:
    def __init__(self, mode, rows):
        self.mode = mode
        self.rows = rows
        self.round = self.cycle = 0

    def request(self, case, path, method="GET", service="frontend", data=None):
        row = dict(mode=self.mode, round=self.round, cycle=self.cycle, case=case,
                   service=service, method=method, path=path, status="", ms="",
                   cache="", quantity="", order_id="", replica="", error="")
        self.rows.append(row)
        conn = HTTPConnection("127.0.0.1", PORTS[service], timeout=20)
        body = json.dumps(data) if data else None
        start = time.perf_counter_ns()
        try:
            conn.request(method, path, body, {"Content-Type": "application/json"} if body else {})
            response = conn.getresponse()
            row["status"] = response.status
            payload = response.read()
        finally:
            row["ms"] = (time.perf_counter_ns() - start) / 1e6
            conn.close()
        require(response.status == 200, f"HTTP {response.status} {payload[:200]!r}")
        result = json.loads(payload)
        if isinstance(result, dict):
            row["quantity"] = result.get("quantity", "")
        return result

    def stock(self, expected):
        books = [self.request("stock", INFO, service=s) for s in SERVICES[1:3]]
        require(books[0] == books[1] and books[0]["quantity"] == expected,
                f"Expected stock {expected}, got {books}")
        return books[0]

    def orders(self):
        return [self.request("orders", "/internal/orders", service=s) for s in SERVICES[3:]]

    def counters(self):
        return self.request("counters", "/cache/stats")

    def info(self, case, book, expected, before=None):
        if before is None:
            before = self.counters()
        result = self.request(case, INFO)
        sample = self.rows[-1]
        require(result == book, f"Stale or incorrect {case}: expected {book}, got {result}")
        after = self.counters()
        outcome = expected if self.mode == "on" else "bypass"
        for key in ("hits", "misses"):
            require(after[key] - before[key] == int(key == outcome),
                    f"Expected {outcome} for {case}, got {before} -> {after}")
        sample["cache"] = outcome

    def measure(self, warmup, rounds, requests):
        require(self.orders() == [[], []], "Nonempty order database")
        self.stock(5)
        count = warmup + rounds * requests
        self.request("prepare", "/update/2", "PUT", "catalog1", {"quantity_delta": count})
        book = self.stock(5 + count)
        self.info("prime", book, "misses")
        previous = {}
        for r in range(rounds + 1):
            self.round = r
            for i in range(warmup if r == 0 else requests):
                self.cycle = i + 1
                self.info("repeated_info", book, "hits")
                results = self.request("search", "/search/distributed%20systems")
                require({"id": 2, "title": book["title"]} in results, "Unexpected search")
                before = self.counters()
                ack = self.request("invalidate", "/cache/invalidate/2", "POST")
                require(ack == {"status": "invalidated", "book_id": 2}, "Bad invalidation")
                self.info("after_invalidation", book, "misses", before)
                before = self.counters()
                result = self.request("purchase", "/purchase/2", "POST")
                purchase = self.rows[-1]
                require(result.get("status") == "success" and result.get("book_id") == 2
                        and result.get("title") == book["title"], f"Failed purchase {result}")
                book["quantity"] -= 1
                self.info("after_purchase", book, "misses", before)
                self.stock(book["quantity"])
                previous, purchase["order_id"] = check_orders(previous, *self.orders(), book["title"])


def verify_rotation(rows, logs):
    targets = re.findall(r"Order replica: http://(order\d+):5002 endpoint: /purchase/2", logs)
    purchases = [row for row in rows if row["case"] == "purchase"]
    require(targets == [SERVICES[3 + i % 2] for i in range(len(purchases))],
            f"Order routing mismatch: {targets}")
    for row, target in zip(purchases, targets):
        row["replica"] = target


def experiment(project, mode, args, rows):
    cmd = ["compose", "-p", project, "-f", "docker-compose.yml",
           "-f", f"scripts/cache-{mode}.compose.yml", "-f", "scripts/benchmark.compose.yml"]
    config = json.loads(docker(*cmd, "config", "--format", "json"))
    validate(config, project, docker("volume", "ls", "-q").splitlines())
    require(not docker(*cmd, "ps", "-aq") and
            project + "_default" not in docker("network", "ls", "--format", "{{.Name}}").splitlines(),
            "Project already exists")
    print(project, SERVICES, [v["name"] for v in config["volumes"].values()], flush=True)
    try:
        docker(*cmd, "up", "-d", "--build", "--wait", "--wait-timeout", "150")
        actual = docker(*cmd, "exec", "-T", "frontend", "printenv", "CACHE_ENABLED")
        require(actual == ("true" if mode == "on" else "false"), "Wrong CACHE_ENABLED")
        Trial(mode, rows).measure(args.warmup, args.rounds, args.requests)
        logs = docker(*cmd, "logs", "--no-color", "frontend")
        verify_rotation(rows, logs)
    finally:
        docker(*cmd, "down", "--volumes", "--rmi", "local")


def stats(values):
    ordered = sorted(values)
    return dict(n=len(values), avg_ms=statistics.mean(values),
                median_ms=statistics.median(values),
                p95_ms=ordered[math.ceil(.95 * len(values)) - 1],
                min_ms=ordered[0], max_ms=ordered[-1])


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        if not row["round"] or row["case"] not in CASES:
            continue
        require(row["status"] == 200 and not row["error"], "Invalid sample")
        case = row["case"]
        groups[case].append(row["ms"])
        if row["cache"]:
            groups["all_info"].append(row["ms"])
            if row["cache"] != "bypass":
                groups[row["cache"]].append(row["ms"])
        if case == "purchase":
            require(row["order_id"] and row["replica"], "Unverified purchase")
            groups[row["replica"]].append(row["ms"])
    return {k: stats(v) for k, v in groups.items()}


def compare(summary):
    result = {}
    for case in ("all_info", *CASES):
        on, off = [summary[m][case] for m in MODES]
        require(on["n"] == off["n"], "Unequal workloads")
        ratio = off["avg_ms"] / on["avg_ms"]
        result[case] = dict(speedup=ratio, improvement_pct=100 * (1 - 1 / ratio))
    return result


def chart(output, summary, cases, name):
    height = 52 + 60 * len(cases)
    svg = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 760 {height}" '
           'font-family="sans-serif" font-size="14">',
           '<rect width="100%" height="100%" fill="white"/>',
           '<text x="12" y="24">Mean latency (ms)</text>',
           '<text x="220" y="24" fill="#1565c0">Cache on</text>',
           '<text x="340" y="24" fill="#b45309">Cache off</text>']
    peak = max(summary[m][c]["avg_ms"] for m in MODES for c in cases)
    for i, case in enumerate(cases):
        y = 42 + i * 60
        svg.append(f'<text x="12" y="{y+25}">{case.replace("_", " ")}</text>')
        for mode, color in zip(MODES, ("#1565c0", "#b45309")):
            value = summary[mode][case]["avg_ms"]
            width = 455 * value / peak
            svg.append(f'<rect x="220" y="{y}" width="{width:.2f}" height="17" fill="{color}"/>'
                       f'<text x="{226+width}" y="{y+14}">{value:.3f}</text>')
            y += 21
    (output / name).write_text("\n".join(svg + ["</svg>"]), encoding="utf8")


def report(output, samples, args):
    summary = {m: summarize(samples[m]) for m in MODES}
    comparison = compare(summary)
    per_round = {m: [summarize([s for s in samples[m] if s["round"] == r])
                     for r in range(1, args.rounds + 1)] for m in MODES}
    result = dict(settings=vars(args), pooled=summary, rounds=per_round, comparison=comparison)
    (output / "summary.json").write_text(json.dumps(result, indent=2), encoding="utf8")
    chart(output, summary, ["all_info", *CASES[:4], "after_purchase"], "reads.svg")
    chart(output, summary, ["purchase", "order1", "order2"], "purchases.svg")
    lines = ["# Bazar Lab 2 performance", "", "## Method", "",
             f"Run `{output.name}`. Two fresh five-service Compose projects, cache on then off "
             "(verified with printenv and cache counters). Each ran one priming read, "
             f"{args.warmup} excluded warm-up cycles and {args.rounds} sequential rounds of "
             f"{args.requests} cycles. Book 2 started at {5+args.warmup+args.rounds*args.requests} copies.",
             "", "Each cycle repeated GET /info/2, searched for distributed systems, invalidated "
             "book 2, read it again, bought one copy via the Frontend and read it again. "
             "All info pools these three reads. With caching on, the repeated read hit and both "
             "post-event reads missed. Disabled reads bypassed the cache. Counter checks, stock "
             "checks and order history checks were timed separately and excluded.",
             "", "## Results", "", "Pooled milliseconds, nearest-rank p95. Order rows group "
             "Frontend purchase latency by logged destination. Subgroups overlap totals.", "",
             "| Cache | Case | n | Mean | Median | p95 | Min | Max |",
             "|---|---|---:|---:|---:|---:|---:|---:|"]
    for mode in MODES:
        for case, values in summary[mode].items():
            lines.append(f"| {mode} | {case} | {values['n']} | " +
                         " | ".join(f"{v:.3f}" for k, v in values.items() if k != "n") + " |")
    lines += ["", "## Comparison", "", "Mean reduction = 100 × (off − on) / off. "
              "Speedup = off / on. Negative reductions indicate slower responses with caching.",
              "", "| Case | Reduction | Speedup |", "|---|---:|---:|"]
    for case, v in comparison.items():
        lines.append(f"| {case} | {v['improvement_pct']:.2f}% | {v['speedup']:.2f}× |")
    lines += ["", "![Reads and invalidation](reads.svg)", "", "![Purchases](purchases.svg)",
              "", "## Observations and limits", "",
              f"Repeated reads ran at {comparison['repeated_info']['speedup']:.2f}× the uncached rate "
              f"by mean latency. Including both refills gave {comparison['all_info']['speedup']:.2f}×. "
              "Every purchase alternated between Order services. Both catalogs showed the expected "
              "decrement, the first Frontend book read returned fresh stock and both order histories "
              "contained the same new successful order at check time.",
              "", "Client timings include loopback TCP connection through response body, Docker "
              "and service work. They do not isolate replication overhead. Fixed mode order, "
              "host load, verification traffic and the one-book hit fraction limit generalization. "
              "Sequential checks cannot establish strong consistency, concurrent throughput or "
              "behavior during failures. See summary.json for individual rounds and raw_*.csv "
              "for request status and timing. Round zero covers setup and warm-up."]
    (output / "report.md").write_text("\n".join(lines) + "\n", encoding="utf8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=20, help="cycles per round")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--warmup", type=int, default=5)
    parser.add_argument("--run-id", default=secrets.token_hex(4))
    args = parser.parse_args()
    if min(args.requests, args.rounds) < 2 or args.warmup < 1 or not re.fullmatch(
            "[0-9a-f]{8}", args.run_id):
        parser.error("Need >=2 cycles and rounds, >=1 warm-up and eight lowercase hex digits")
    output = ROOT / "docs" / "performance" / args.run_id
    output.mkdir(parents=True, exist_ok=False)
    samples = {}
    for mode in MODES:
        rows = samples[mode] = []
        try:
            experiment(f"bazarbench_{args.run_id}_{mode}", mode, args, rows)
        except Exception as exc:
            if rows:
                rows[-1]["error"] = str(exc)
            (output / "failure.txt").write_text(str(exc), encoding="utf8")
            raise
        finally:
            if rows:
                with (output / f"raw_{mode}.csv").open("x", newline="", encoding="utf8") as f:
                    writer = csv.DictWriter(f, fieldnames=rows[0].keys())
                    writer.writeheader()
                    writer.writerows(rows)
    report(output, samples, args)
    print(output / "report.md")


if __name__ == "__main__":
    main()
