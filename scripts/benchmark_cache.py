#!/usr/bin/env python3
"""Bazar.com Lab 2: read-only HTTP cache benchmark (stdlib only).

Run separately with frontend CACHE_ENABLED=true and CACHE_ENABLED=false.
Do not run while other clients are writing: benchmark is not a consistency test.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from xml.sax.saxutils import escape


def call(base: str, path: str, method: str = 'GET', timeout: float = 8.0):
    req = Request(base.rstrip('/') + path, method=method)
    start = time.perf_counter_ns()
    try:
        with urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
            status = resp.status
    except HTTPError as exc:
        raise RuntimeError(f'{method} {path} returned HTTP {exc.code}: {exc.read()[:200]!r}') from exc
    except URLError as exc:
        raise RuntimeError(f'{method} {path} failed: {exc}') from exc
    elapsed_ms = (time.perf_counter_ns() - start) / 1_000_000
    if status != 200:
        raise RuntimeError(f'{method} {path} returned unexpected HTTP {status}')
    return elapsed_ms, json.loads(payload)


def stats(values):
    ordered = sorted(values)
    return {
        'n': len(values),
        'avg_ms': round(statistics.mean(values), 3),
        'median_ms': round(statistics.median(values), 3),
        'p95_ms': round(ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)], 3),
        'min_ms': round(ordered[0], 3),
        'max_ms': round(ordered[-1], 3),
    }


def render_comparison(output: Path):
    summaries = {}
    for mode in ('enabled', 'disabled'):
        file = output / f'summary_{mode}.json'
        if file.exists():
            summaries[mode] = json.loads(file.read_text(encoding='utf-8'))
    if len(summaries) != 2:
        return

    modes = ('enabled', 'disabled')
    kinds = ('repeated_info', 'invalidated_info', 'search')
    lines = [
        '# Bazar Lab 2: Cache Benchmark', '',
        '## Experimental conditions',
        '',
        '| Setting | Cache enabled | Cache disabled |',
        '|---|---|---|',
    ]
    for label, key in [('Requests per case', 'requests'), ('Book ID', 'book_id'), ('Base URL', 'base_url')]:
        lines.append(f'| {label} | {summaries["enabled"][key]} | {summaries["disabled"][key]} |')
    lines.extend(['', '## Response times', '', '| Request | Cache enabled avg (ms) | Cache disabled avg (ms) | Speedup (disabled/enabled) |', '|---|---:|---:|---:|'])
    for kind in kinds:
        on = summaries['enabled']['cases'][kind]['avg_ms']
        off = summaries['disabled']['cases'][kind]['avg_ms']
        lines.append(f'| {kind} | {on:.3f} | {off:.3f} | {off / on:.2f}x |' if on > 0 else f'| {kind} | {on:.3f} | {off:.3f} | N/A |')
    lines += [
        '',
        '## Methodology and limitations',
        '',
        '- `repeated_info`: repeated GET /info/<book_id> after priming (HITs when caching is enabled).',
        '- `invalidated_info`: POST invalidate before each GET; only the GET latency is included in this column.',
        '- `search`: GET /search/<topic>; not cached by the current frontend implementation.',
        '- Invalidation overhead is reported separately in each mode summary JSON.',
        '- Tests are sequential and client-side; these measurements exclude concurrent-load and buy-request benchmarks.',
        '- The runner cannot verify the actual Docker CACHE_ENABLED setting. Confirm the container configuration and cache logs.',
        '- Runs happen at different times and can be influenced by system load, warm-up, OS/Docker scheduling and network noise.',
        '- Run several trials, report variability, and use synchronized replicas for later purchase/consistency experiments.',
    ]
    (output / 'comparison.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    palette = ('#2563eb', '#d97706')
    labels = [('repeated_info', 'Repeated info'), ('invalidated_info', 'Info after invalidation'), ('search', 'Search')]
    maximum = max(summaries[m]['cases'][k]['avg_ms'] for m in modes for k, _ in labels)
    maximum = max(0.001, maximum)
    w, h, left, chart_w = 860, 320, 220, 580
    svg = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">',
           '<rect width="100%" height="100%" fill="white"/>',
           '<text x="24" y="28" font-size="18" font-family="Arial" fill="#111827">Bazar.com — average GET latency (ms)</text>']
    for i, (key, label) in enumerate(labels):
        y = 67 + i * 78
        svg.append(f'<text x="12" y="{y+20}" font-family="Arial" font-size="13" fill="#111827">{escape(label)}</text>')
        for j, mode in enumerate(modes):
            value = summaries[mode]['cases'][key]['avg_ms']
            bar_w = max(1, chart_w * value / maximum)
            yy = y + j * 29
            svg.extend([f'<rect x="{left}" y="{yy}" width="{bar_w:.1f}" height="20" fill="{palette[j]}" rx="3"/>',
                        f'<text x="{min(left+bar_w+7, w-62):.1f}" y="{yy+15}" font-family="Arial" font-size="12" fill="#111827">{value:.2f}</text>'])
    svg.extend(['<rect x="220" y="294" width="13" height="13" fill="#2563eb"/>',
                '<text x="239" y="305" font-family="Arial" font-size="12">Cache enabled</text>',
                '<rect x="365" y="294" width="13" height="13" fill="#d97706"/>',
                '<text x="384" y="305" font-family="Arial" font-size="12">Cache disabled</text>', '</svg>'])
    (output / 'comparison.svg').write_text('\n'.join(svg), encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description='Benchmark Bazar frontend caching using only read requests')
    parser.add_argument('--base-url', default='http://localhost:5000')
    parser.add_argument('--mode', choices=('enabled', 'disabled'), required=True,
                        help='Label for the Docker CACHE_ENABLED setting; this script cannot change it')
    parser.add_argument('--requests', type=int, default=100)
    parser.add_argument('--book-id', type=int, default=2)
    parser.add_argument('--topic', default='distributed systems')
    parser.add_argument('--output', default='docs/performance')
    args = parser.parse_args()
    if args.requests < 5 or args.book_id < 1:
        parser.error('--requests must be >=5 and --book-id must be >=1')
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    from urllib.parse import quote
    info = f'/info/{args.book_id}'
    invalid = f'/cache/invalidate/{args.book_id}'
    search = '/search/' + quote(args.topic, safe='')
    base = args.base_url.rstrip('/')

    call(base, '/health')
    _, book = call(base, info)
    if not isinstance(book, dict) or 'title' not in book:
        raise RuntimeError('Unexpected /info JSON; refusing benchmark')
    call(base, search)
    print(f'Book: {book["title"]} | Mode label: {args.mode} | Requests/case: {args.requests}')
    print('IMPORTANT: verify Docker frontend CACHE_ENABLED matches the mode label.')

    # Warm-up requests are excluded from measurements.
    for _ in range(8):
        call(base, info)
        call(base, search)

    rows = []
    cases = {}
    for kind in ('repeated_info', 'invalidated_info', 'search'):
        latencies = []
        invalidation_latencies = []
        for i in range(args.requests):
            if kind == 'invalidated_info':
                cost, _ = call(base, invalid, method='POST')
                invalidation_latencies.append(cost)
            path = search if kind == 'search' else info
            elapsed, result = call(base, path)
            if kind == 'repeated_info' and result.get('title') != book['title']:
                raise RuntimeError('Unexpected book data during benchmark')
            latencies.append(elapsed)
            rows.append({'mode': args.mode, 'case': kind, 'request': i+1, 'latency_ms': f'{elapsed:.4f}'})
        cases[kind] = stats(latencies)
        if invalidation_latencies:
            cases[kind]['invalidation_overhead_ms'] = stats(invalidation_latencies)
        print(f'  {kind}: avg={cases[kind]["avg_ms"]:.3f} ms, p95={cases[kind]["p95_ms"]:.3f} ms')
    summary = {
        'timestamp_utc': datetime.now(timezone.utc).isoformat(),
        'mode_label': args.mode,
        'base_url': base,
        'book_id': args.book_id,
        'requests': args.requests,
        'cases': cases,
    }
    with (output / f'raw_{args.mode}.csv').open('w', newline='', encoding='utf-8') as handle:
        writer = csv.DictWriter(handle, fieldnames=['mode', 'case', 'request', 'latency_ms'])
        writer.writeheader()
        writer.writerows(rows)
    (output / f'summary_{args.mode}.json').write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')
    render_comparison(output)
    print(f'Wrote results to {output.resolve()}')
    if (output / 'comparison.md').exists():
        print('Comparison written: comparison.md and comparison.svg')


if __name__ == '__main__':
    main()
