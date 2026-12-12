#!/usr/bin/env python3
"""Rotate old rows out of the live audit log into monthly gzip archives.

Why this exists
---------------
localdata/paper_trade_log.csv is committed to git by the live-capture
workflow several times a day. Even with the 60 MB AUDIT_LOG_MAX_BYTES cap
(in paper_trade.py, which silently *drops* old rows), every committed
version of the file lands in history forever — this grew the repo
multi-GB over six months and filled Codespaces storage quotas.

This script preserves aged rows instead of dropping them. It keeps the
newest rows (up to --target-mb, default 45 MB, safely under the 60 MB
cap) in the live file and moves older rows into immutable monthly
archives:

    localdata/archive/paper_trade_log/YYYY-MM.csv.gz

Archives are written atomically, merged with any pre-existing archive
for the month (existing bytes first), and byte-verified on write. The
partition is line-based: rows are never rewritten, re-encoded or
re-ordered, so an archive always decompresses to the exact original
row bytes. Any failure aborts before any file is replaced — the live
log is never left half-rotated.

Dry-run by default; pass --apply to write.
"""

import argparse
import csv
import gzip
import io
import os
import sys
from datetime import datetime
from pathlib import Path

DEFAULT_TARGET_BYTES = 45 * 1024 * 1024
DEFAULT_ACTIVE = Path("localdata/paper_trade_log.csv")
DEFAULT_ARCHIVE_DIR = Path("localdata/archive/paper_trade_log")
ARCHIVE_HEADER = b"archive-file: localdata/paper_trade_log.csv\n"


def _month_key(ts: str) -> str:
    ts = ts.strip()
    if not ts:
        raise ValueError("row with empty logged_at_utc")
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError as e:
        raise ValueError(f"unparseable logged_at_utc: {ts!r}") from e
    return dt.strftime("%Y-%m")


def _plan(raw: bytes, target_bytes: int):
    lines = raw.splitlines(keepends=True)
    if len(lines) <= 1:
        return None, 0
    header = lines[0]
    rows = lines[1:]
    acc = len(header)
    keep_from = len(rows)
    for i in range(len(rows) - 1, -1, -1):
        size = len(rows[i])
        if acc + size > target_bytes:
            break
        acc += size
        keep_from = i
    if keep_from == 0:
        return None, len(rows)
    archive_rows = rows[:keep_from]
    kept_rows = rows[keep_from:]

    header_cols = next(csv.reader(io.StringIO(header.decode("utf-8"))))
    try:
        ts_idx = header_cols.index("logged_at_utc")
    except ValueError as e:
        raise ValueError("header has no logged_at_utc column") from e

    buckets: dict[str, list[bytes]] = {}
    for line in archive_rows:
        cols = next(csv.reader(io.StringIO(line.decode("utf-8"))))
        if ts_idx >= len(cols):
            raise ValueError("row shorter than header; refusing to rotate")
        buckets.setdefault(_month_key(cols[ts_idx]), []).append(line)

    plan = {
        "header": header,
        "kept_rows": kept_rows,
        "archive_rows": archive_rows,
        "buckets": buckets,
    }
    return plan, len(rows)


def _render_archive_bytes(existing_gz: Path | None, header: bytes, bucket_rows: list[bytes]) -> bytes:
    existing_lines: list[bytes] = []
    if existing_gz is not None and existing_gz.exists():
        with gzip.open(existing_gz, "rb") as f:
            body = f.read()
        # Existing archives store the live header on first write; rows appended after it.
        if not body.startswith(header):
            raise ValueError(f"existing archive {existing_gz} does not start with current header; refusing to merge")
        existing_lines = body.splitlines(keepends=True)[1:]
    seen = set(existing_lines)
    new_unique = [line for line in bucket_rows if line not in seen]
    return header + b"".join(existing_lines + new_unique)


def rotate(active: Path, archive_dir: Path, target_bytes: int, apply: bool) -> int:
    try:
        return _rotate(active, archive_dir, target_bytes, apply)
    except Exception as e:
        print(f"rotate: ERROR (nothing was modified unless noted): {e}", file=sys.stderr)
        return 1


def _rotate(active: Path, archive_dir: Path, target_bytes: int, apply: bool) -> int:
    if not active.exists():
        print(f"rotate: {active} does not exist; nothing to do")
        return 0
    raw = active.read_bytes()
    plan, total_rows = _plan(raw, target_bytes)
    if plan is None:
        print(f"rotate: nothing to archive (newest {total_rows} rows fit in {target_bytes} bytes)")
        return 0

    kept_bytes = len(plan["header"]) + sum(len(r) for r in plan["kept_rows"])
    arch_bytes = sum(len(r) for r in plan["archive_rows"])
    print(f"rotate: {total_rows} rows | keep {len(plan['kept_rows'])} rows ({kept_bytes} bytes) | archive {len(plan['archive_rows'])} rows ({arch_bytes} bytes raw)")
    for month in sorted(plan["buckets"]):
        print(f"  archive {month}: {len(plan['buckets'][month])} rows")

    if not apply:
        print("rotate: dry-run; re-run with --apply to write")
        return 0

    # Build everything in memory first; only touch the filesystem once fully consistent.
    new_active = plan["header"] + b"".join(plan["kept_rows"])
    archive_payloads: dict[Path, bytes] = {}
    for month, bucket_rows in plan["buckets"].items():
        target = archive_dir / f"{month}.csv.gz"
        archive_payloads[target] = _render_archive_bytes(
            target if target.exists() else None, plan["header"], bucket_rows
        )

    archive_dir.mkdir(parents=True, exist_ok=True)
    tmp_files: list[tuple[Path, Path]] = []

    def _commit():
        for target, payload in archive_payloads.items():
            tmp = target.with_name(target.name + ".tmp")
            with gzip.GzipFile(tmp, "wb", compresslevel=9, mtime=0) as f:
                f.write(payload)
            with gzip.GzipFile(tmp, "rb") as f:
                if f.read() != payload:
                    raise IOError(f"gzip verify failed for {target}")
            tmp_files.append((tmp, target))
        # Archives first, active file last: the pointer flip (active shrinking)
        # is safe only once the archived rows already exist on disk.
        for tmp, target in tmp_files:
            os.replace(tmp, target)
        active_tmp = active.with_name(active.name + ".tmp")
        with active_tmp.open("wb") as f:
            f.write(new_active)
            f.flush()
            os.fsync(f.fileno())
        os.replace(active_tmp, active)

    _commit()

    # Post-condition: every archived byte round-trips.
    archived_check = 0
    for month in plan["buckets"]:
        target = archive_dir / f"{month}.csv.gz"
        with gzip.open(target, "rb") as f:
            data = f.read()
        payload = archive_payloads[target]
        if data != payload:
            raise IOError(f"post-write verify failed for {target}")
        archived_check += data.count(b"\n")
    kept_lines = new_active.count(b"\n")
    print(f"rotate: applied. active={kept_lines} lines, archives verified ({archived_check} archived lines incl. headers)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--active", type=Path, default=DEFAULT_ACTIVE)
    ap.add_argument("--archive-dir", type=Path, default=DEFAULT_ARCHIVE_DIR)
    ap.add_argument("--target-mb", type=int, default=DEFAULT_TARGET_BYTES // (1024 * 1024))
    ap.add_argument("--apply", action="store_true", help="write files (default: dry-run)")
    args = ap.parse_args()
    return rotate(args.active, args.archive_dir, args.target_mb * 1024 * 1024, args.apply)


if __name__ == "__main__":
    sys.exit(main())
