#!/usr/bin/env python
"""Split one UTC day's DONE Lighter LOB segments into per-coin replay files."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import hashlib
import io
import json
import re
import shutil
import subprocess
import tempfile
from contextlib import ExitStack
from pathlib import Path
from typing import Any

DEFAULT_ARCHIVE = Path("/media/christian/Data2/lighter_lob")
HOLDOUT_START_DAY = "2026-12-04"
DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
SEGMENT_RE = re.compile(r"lighter_lob_(\d{4})(\d{2})(\d{2})T(\d{6})")
REPLAY_CHANNELS = {"l2Book", "bbo", "trades"}


class _HashingReader(io.RawIOBase):
    """Stream reader that hashes raw compressed/plain bytes in one pass."""

    def __init__(self, raw: io.BufferedReader) -> None:
        self._raw = raw
        self._hasher = hashlib.sha256()

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        chunk = self._raw.read(size)
        if chunk:
            self._hasher.update(chunk)
        return chunk

    def readinto(self, buffer: bytearray | memoryview) -> int:
        n = self._raw.readinto(buffer)
        if n:
            self._hasher.update(memoryview(buffer)[:n])
        return n

    def hexdigest(self) -> str:
        while self._raw.read(1 << 20):
            pass
        return self._hasher.hexdigest()


def _validate_day(day: str) -> str:
    if not DAY_RE.fullmatch(day):
        raise ValueError(f"day must be YYYY-MM-DD, got {day!r}")
    dt.date.fromisoformat(day)
    return day


def _verify_freeze_record(freeze_record: Path | None) -> Path:
    if freeze_record is None:
        raise ValueError(f"days >= {HOLDOUT_START_DAY} require --freeze-record")
    resolved = freeze_record.resolve()
    if not resolved.is_file():
        raise ValueError(f"freeze record does not exist: {freeze_record}")
    top = subprocess.run(
        ["git", "-C", str(resolved.parent), "rev-parse", "--show-toplevel"],
        capture_output=True, text=True, check=False,
    )
    if top.returncode != 0:
        raise ValueError(f"freeze record is not inside a git repo: {freeze_record}")
    repo_root = Path(top.stdout.strip()).resolve()
    rel = resolved.relative_to(repo_root).as_posix()

    committed = subprocess.run(
        ["git", "-C", str(repo_root), "cat-file", "-e", f"HEAD:{rel}"],
        capture_output=True, text=True, check=False,
    )
    if committed.returncode != 0:
        raise ValueError(f"freeze record is not committed in HEAD: {freeze_record}")

    status = subprocess.run(
        ["git", "-C", str(repo_root), "status", "--porcelain", "--", rel],
        capture_output=True, text=True, check=False,
    )
    if status.returncode != 0 or status.stdout.strip():
        raise ValueError(f"freeze record is not clean in git: {freeze_record}")
    return resolved


def _find_day_segments(archive: Path, day: str) -> list[Path]:
    if not archive.is_dir():
        raise FileNotFoundError(f"archive directory not found: {archive}")
    segments: list[tuple[str, Path]] = []
    for entry in archive.iterdir():
        match = SEGMENT_RE.fullmatch(entry.name)
        if not match or not entry.is_dir():
            continue
        seg_day = f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
        if seg_day == day and (entry / "DONE").is_file():
            segments.append((match.group(4), entry))
    if not segments:
        raise ValueError(f"no DONE segments found for {day} in {archive}")
    segments.sort(key=lambda item: (item[0], item[1].name))
    return [seg for _, seg in segments]


def _segment_events_path(segment: Path) -> Path:
    for name in ("events.jsonl.gz", "events.jsonl"):
        candidate = segment / name
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"no events.jsonl.gz or events.jsonl in {segment}")


def _line_coins(record: dict[str, Any]) -> list[str]:
    channel = record.get("channel")
    if channel not in REPLAY_CHANNELS:
        return []
    data = record.get("data")
    if channel in ("l2Book", "bbo") and isinstance(data, dict):
        coin = data.get("coin")
        return [coin] if isinstance(coin, str) and coin else []
    if channel == "trades" and isinstance(data, list):
        coins: list[str] = []
        seen: set[str] = set()
        for row in data:
            if isinstance(row, dict):
                coin = row.get("coin")
                if isinstance(coin, str) and coin and coin not in seen:
                    seen.add(coin)
                    coins.append(coin)
        return coins
    return []


def _merge_funding(segments: list[Path], out_dir: Path) -> list[str]:
    by_coin: dict[str, dict[int, tuple[str, str]]] = {}
    for segment in segments:
        rules_dir = segment / "rules"
        if not rules_dir.is_dir():
            continue
        for csv_path in sorted(rules_dir.glob("*_funding.csv")):
            coin = csv_path.name.removesuffix("_funding.csv")
            coin_rows = by_coin.setdefault(coin, {})
            with csv_path.open("r", newline="", encoding="utf-8") as stream:
                for row in csv.DictReader(stream):
                    ts_raw, rate_raw = row["ts"], row["rate"]
                    ts_key = int(float(ts_raw))
                    if ts_key in coin_rows and float(coin_rows[ts_key][1]) != float(rate_raw):
                        raise ValueError(f"conflicting funding rate for {coin} at ts={ts_key}")
                    coin_rows[ts_key] = (ts_raw, rate_raw)

    written: list[str] = []
    for coin, coin_rows in sorted(by_coin.items()):
        filename = f"{coin}_funding.csv"
        with (out_dir / filename).open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(["ts", "rate"])
            for _, (ts_raw, rate_raw) in sorted(coin_rows.items()):
                writer.writerow([ts_raw, rate_raw])
        written.append(filename)
    return written


def split_day(
    day: str,
    *,
    archive: Path = DEFAULT_ARCHIVE,
    cache: Path,
    freeze_record: Path | None = None,
) -> dict[str, Any]:
    day = _validate_day(day)
    if day >= HOLDOUT_START_DAY:
        verified_freeze = _verify_freeze_record(freeze_record)
    else:
        verified_freeze = freeze_record.resolve() if freeze_record is not None else None

    archive_resolved = archive.resolve()
    cache_resolved = cache.resolve()
    out_dir = cache_resolved / day
    if out_dir == archive_resolved or out_dir.is_relative_to(archive_resolved):
        raise ValueError(f"cache directory must not be inside archive: {out_dir}")
    if out_dir.exists():
        raise FileExistsError(f"output directory already exists: {out_dir}")

    segments = _find_day_segments(archive_resolved, day)
    cache_resolved.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=f".{day}.tmp-", dir=cache_resolved))

    try:
        total_counts: dict[str, int] = {}
        segment_manifests: list[dict[str, Any]] = []

        with ExitStack() as stack:
            writers: dict[str, Any] = {}

            def get_writer(coin: str):
                if coin not in writers:
                    writers[coin] = stack.enter_context(
                        gzip.open(tmp_dir / f"{coin}.jsonl.gz", "wt", encoding="utf-8", compresslevel=6)
                    )
                return writers[coin]

            for segment in segments:
                events_path = _segment_events_path(segment)
                seg_counts: dict[str, int] = {}
                with events_path.open("rb") as raw_fh:
                    reader = _HashingReader(raw_fh)
                    byte_stream: Any = (
                        gzip.GzipFile(fileobj=reader, mode="rb")
                        if events_path.suffix == ".gz"
                        else reader
                    )
                    with io.TextIOWrapper(byte_stream, encoding="utf-8") as text_stream:
                        for line in text_stream:
                            record = json.loads(line)
                            coins = _line_coins(record)
                            if not coins:
                                continue
                            out_line = line if line.endswith("\n") else line + "\n"
                            for coin in coins:
                                get_writer(coin).write(out_line)
                                seg_counts[coin] = seg_counts.get(coin, 0) + 1
                                total_counts[coin] = total_counts.get(coin, 0) + 1
                    seg_sha256 = reader.hexdigest()

                segment_manifests.append({
                    "name": segment.name,
                    "events_file": events_path.name,
                    "sha256": seg_sha256,
                    "line_counts": dict(sorted(seg_counts.items())),
                })

        funding_files = _merge_funding(segments, tmp_dir)
        manifest: dict[str, Any] = {
            "day": day,
            "archive": str(archive_resolved),
            "segments": segment_manifests,
            "line_counts": dict(sorted(total_counts.items())),
            "funding_files": funding_files,
        }
        if verified_freeze is not None:
            manifest["freeze_record"] = str(verified_freeze)
        (tmp_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")

        if out_dir.exists():
            raise FileExistsError(f"output directory already exists: {out_dir}")
        tmp_dir.rename(out_dir)
        return manifest
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day", help="UTC day YYYY-MM-DD")
    parser.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--freeze-record", type=Path, default=None)
    args = parser.parse_args(argv)

    manifest = split_day(
        args.day,
        archive=args.archive,
        cache=args.cache,
        freeze_record=args.freeze_record,
    )
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
