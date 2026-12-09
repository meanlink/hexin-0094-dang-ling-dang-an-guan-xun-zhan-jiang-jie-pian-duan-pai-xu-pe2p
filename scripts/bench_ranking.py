#!/usr/bin/env python3
"""Benchmark the season ranking pipeline at the 200k-receipt budget.

Usage:
    python3 scripts/bench_ranking.py [--rows 200000] [--db /tmp/ranking-bench.sqlite3]

The script measures ingestion, replay (aggregate + version publication) and
ranking readback, and reports peak resident memory.  It exits non-zero when
readback exceeds 2 seconds or peak RSS exceeds 512 MiB.  Standard library only.
"""
import argparse
import resource
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from domain import ranking  # noqa: E402
from runtime.storage import connect  # noqa: E402

BOARD = ranking.DEFAULT_BOARD
BATCH = "BENCH-200K"
SEGMENT_COUNT = 40


def build_rows(count):
    segments = [{"segment": f"SEG-{i:02d}", "seconds": 60 + (i % 12) * 30}
                for i in range(SEGMENT_COUNT)]
    rows = []
    for i in range(count):
        index = i % SEGMENT_COUNT
        length = 60 + (index % 12) * 30
        # ~90% full stable listens, ~10% half listens, deterministic ids.
        value = length if i % 10 else length // 2
        rows.append({"receipt_id": f"R-{i:07d}", "segment": f"SEG-{index:02d}",
                     "value": value, "listener": f"visitor-{i % 5000}"})
    return segments, rows


def rss_mib():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=200_000)
    parser.add_argument("--db", default="/tmp/ranking-bench/ranking.sqlite3")
    args = parser.parse_args()

    db = Path(args.db)
    db.parent.mkdir(parents=True, exist_ok=True)
    if db.exists():
        db.unlink()
    for suffix in ("-wal", "-shm"):
        side = db.with_name(db.name + suffix)
        if side.exists():
            side.unlink()

    segments, rows = build_rows(args.rows)
    print(f"[bench] generating {args.rows} receipts for {SEGMENT_COUNT} segments "
          f"(rows object ~{sys.getsizeof(rows) / 1e6:.1f} MiB list overhead)")

    conn = connect(db)
    started = time.perf_counter()
    ingested = ranking.ingest(conn, {"ranking": BOARD, "batch": BATCH,
                                     "unit": ranking.SECONDS, "rows": rows,
                                     "segments": segments, "now": 2_000_000_000})
    conn.commit()  # dispatch commits each command's transaction in the service
    ingest_s = time.perf_counter() - started
    print(f"[bench] ingest: {ingest_s:.3f}s -> row_count={ingested['row_count']}")

    started = time.perf_counter()
    result = ranking.replay(conn, {"ranking": BOARD, "batch": BATCH,
                                   "unit": ranking.SECONDS, "segments": segments,
                                   "now": 2_000_000_001, "replay_key": "bench-v1"})
    conn.commit()
    replay_s = time.perf_counter() - started
    print(f"[bench] replay+publish: {replay_s:.3f}s -> version={result['version']} "
          f"segments={result['segment_count']} order_head={result['order'][:3]}")

    timings = []
    for _ in range(5):
        started = time.perf_counter()
        board = ranking.read_ranking(conn, {"ranking": BOARD})
        timings.append(time.perf_counter() - started)
    read_s = min(timings)
    print(f"[bench] readback (best of 5): {read_s * 1000:.2f}ms "
          f"(all={[f'{t * 1000:.1f}ms' for t in timings]}) entries={len(board['ranking'])}")
    conn.close()

    # Cold connection read, mirroring a fresh reader process opening the store.
    cold = connect(db)
    started = time.perf_counter()
    cold_board = ranking.read_ranking(cold, {"ranking": BOARD})
    cold_read_s = time.perf_counter() - started
    cold.close()
    print(f"[bench] cold-connection readback: {cold_read_s * 1000:.2f}ms "
          f"version={cold_board['version']}")

    peak = rss_mib()
    print(f"[bench] peak RSS (this process): {peak:.1f} MiB (limit 512 MiB)")

    ok_read = read_s < 2.0 and cold_read_s < 2.0
    ok_mem = peak < 512.0
    ok_count = board["receipt_count"] == args.rows
    print(f"[bench] thresholds: read<2s={ok_read}  memory<512MiB={ok_mem}  "
          f"count={ok_count}")
    print(f"[bench] totals: ingest={ingest_s:.3f}s replay={replay_s:.3f}s "
          f"read={read_s * 1000:.1f}ms cold_read={cold_read_s * 1000:.1f}ms rss={peak:.1f}MiB")
    return 0 if (ok_read and ok_mem and ok_count) else 1


if __name__ == "__main__":
    raise SystemExit(main())
