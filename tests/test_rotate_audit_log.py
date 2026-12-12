"""Tests for scripts/rotate_audit_log.py.

The live audit log is committed to git several times a day. The
rotator keeps the newest `--target-mb` bytes live and moves older rows
into immutable monthly .csv.gz archives so repo history stops growing.
These tests pin the safety properties: byte-exact partitions, monthly
bucketing, idempotent re-runs, archive merging, and fail-closed
behaviour (nothing is touched when a row is malformed).
"""

import gzip
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import rotate_audit_log as rot  # noqa: E402

HEADER = b'action,symbol,logged_at_utc\n'


def _row(action, symbol, ts):
    return f"{action},{symbol},{ts}\n".encode()


def _write(tmp_path, rows):
    active = tmp_path / "paper_trade_log.csv"
    active.write_bytes(HEADER + b"".join(rows))
    return active


def _rows_2026():
    rows = []
    for day, month in [(15, "11"), (20, "11"), (25, "11"), (5, "12"), (10, "12")]:
        rows.append(_row("heartbeat", f"S{day:02d}", f"2026-{month}-{day:02d}T10:00:00+00:00"))
    return rows


def test_nothing_to_archive_when_under_target(tmp_path):
    active = _write(tmp_path, _rows_2026())
    rc = rot.rotate(active, tmp_path / "arc", 1024 * 1024, apply=True)
    assert rc == 0
    assert active.read_bytes().startswith(HEADER)
    assert not (tmp_path / "arc").exists()


def test_partition_is_byte_exact_and_month_bucketed(tmp_path):
    rows = _rows_2026()
    active = _write(tmp_path, rows)
    original = active.read_bytes()
    target = len(HEADER) + sum(len(r) for r in rows[-2:])
    rc = rot.rotate(active, tmp_path / "arc", target, apply=True)
    assert rc == 0

    arc_dir = tmp_path / "arc"
    assert (arc_dir / "2026-11.csv.gz").exists()
    archived = b""
    with gzip.open(arc_dir / "2026-11.csv.gz", "rb") as f:
        archived += f.read()
    kept = active.read_bytes()
    assert archived + kept[len(HEADER):] == original
    assert kept == HEADER + b"".join(rows[-2:])
    # Archive carries its own copy of the header for standalone readability.
    assert archived.startswith(HEADER)


def test_round_trip_row_counts_preserved(tmp_path):
    rows = _rows_2026()
    active = _write(tmp_path, rows)
    target = len(HEADER) + len(rows[-1])
    rot.rotate(active, tmp_path / "arc", target, apply=True)
    n_archived = 0
    for gz in (tmp_path / "arc").glob("*.csv.gz"):
        with gzip.open(gz, "rb") as f:
            data = f.read()
        n_archived += data.count(b"\n") - 1
    n_kept = active.read_bytes().count(b"\n") - 1
    assert n_archived + n_kept == len(rows)


def test_rerun_is_noop_and_idempotent(tmp_path):
    rows = _rows_2026()
    active = _write(tmp_path, rows)
    target = len(HEADER) + sum(len(r) for r in rows[-2:])
    rot.rotate(active, tmp_path / "arc", target, apply=True)
    first = active.read_bytes()
    archive_before = (tmp_path / "arc" / "2026-11.csv.gz").read_bytes()
    rc = rot.rotate(active, tmp_path / "arc", target, apply=True)
    assert rc == 0
    assert active.read_bytes() == first
    assert (tmp_path / "arc" / "2026-11.csv.gz").read_bytes() == archive_before


def test_malformed_timestamp_fails_closed(tmp_path):
    rows = _rows_2026()
    rows[0] = _row("heartbeat", "BROKEN", "not-a-date")
    active = _write(tmp_path, rows)
    before = active.read_bytes()
    rc = rot.rotate(active, tmp_path / "arc", 10, apply=True)
    assert rc == 1
    assert active.read_bytes() == before
    assert not (tmp_path / "arc").exists()


def test_existing_archive_is_merged_not_overwritten(tmp_path):
    rows = _rows_2026()
    active = _write(tmp_path, rows)
    arc_dir = tmp_path / "arc"
    arc_dir.mkdir()
    pre = gzip.compress(HEADER + b"historic,OLDER,2026-10-31T10:00:00+00:00\n", mtime=0)
    (arc_dir / "2026-11.csv.gz").write_bytes(pre)
    target = len(HEADER) + len(rows[-1])
    rc = rot.rotate(active, arc_dir, target, apply=True)
    assert rc == 0
    with gzip.open(arc_dir / "2026-11.csv.gz", "rb") as f:
        merged = f.read()
    assert merged.startswith(HEADER + b"historic,OLDER,2026-10-31T10:00:00+00:00\n")
    assert _row("heartbeat", "S15", "2026-11-15T10:00:00+00:00") in merged
