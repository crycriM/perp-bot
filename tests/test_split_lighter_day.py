import gzip
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from perp_bot.hl_lob import load_lob_capture


def _make_segment(archive: Path, stamp: str, lines: list[str], funding: dict[str, list[tuple[int, float]]] | None = None, *, done: bool = True) -> Path:
    seg = archive / f"lighter_lob_{stamp}"
    seg.mkdir(parents=True)
    if done:
        (seg / "DONE").write_text("capture_rc=0 funding_rc=0\n")
    events_path = seg / "events.jsonl.gz"
    with gzip.open(events_path, "wt", encoding="utf-8") as f:
        for line in lines:
            f.write(line + "\n")
    if funding:
        rules = seg / "rules"
        rules.mkdir()
        for coin, rows in funding.items():
            body = ["ts,rate"] + [f"{ts},{rate}" for ts, rate in rows]
            (rules / f"{coin}_funding.csv").write_text("\n".join(body) + "\n")
    return seg


def _book_line(coin: str, ts_ms: int, bid: float, ask: float, received_ms: int | None = None) -> str:
    rec = {
        "received_at_ms": received_ms if received_ms is not None else ts_ms + 5,
        "channel": "l2Book",
        "data": {
            "coin": coin,
            "time": ts_ms,
            "levels": [
                [{"px": str(bid), "sz": "2.0"}],
                [{"px": str(ask), "sz": "2.0"}],
            ],
        },
    }
    return json.dumps(rec, separators=(",", ":"))


def _bbo_line(coin: str, ts_ms: int, bid: float, ask: float) -> str:
    rec = {
        "received_at_ms": ts_ms + 3,
        "channel": "bbo",
        "data": {
            "coin": coin,
            "time": ts_ms,
            "bbo": [{"px": str(bid), "sz": "1.5"}, {"px": str(ask), "sz": "1.5"}],
        },
    }
    return json.dumps(rec, separators=(",", ":"))


def _trades_line(rows: list[tuple[str, str, float, float, int, int]]) -> str:
    rec = {
        "received_at_ms": rows[-1][4] + 4,
        "channel": "trades",
        "data": [
            {"coin": coin, "side": side, "px": px, "sz": sz, "time": ts_ms, "tid": tid}
            for coin, side, px, sz, ts_ms, tid in rows
        ],
    }
    return json.dumps(rec, separators=(",", ":"))


def test_split_day_concatenates_segments_preserves_lines_and_matches_load_lob_capture(tmp_path):
    import split_lighter_day as splitter

    archive = tmp_path / "archive"
    cache = tmp_path / "cache"
    archive.mkdir()

    seg1_lines = [
        _book_line("ETH", 1_700_000_000_000, 2000.0, 2001.0),
        _book_line("BTC", 1_700_000_000_100, 50000.0, 50010.0),
        _bbo_line("ETH", 1_700_000_000_200, 2000.1, 2000.9),
        _trades_line([("ETH", "B", 2000.9, 0.5, 1_700_000_000_250, 1)]),
        json.dumps({"channel": "pong", "data": {"ok": True}}),
    ]
    seg2_lines = [
        _book_line("ETH", 1_700_000_001_000, 2000.2, 2001.2),
        _trades_line([("ETH", "A", 2000.2, 0.2, 1_700_000_001_100, 2),
                      ("BTC", "B", 50010.0, 0.01, 1_700_000_001_100, 3)]),
        _book_line("BTC", 1_700_000_001_200, 50005.0, 50015.0),
    ]
    # Intentionally create seg2 first on disk to verify time-order sorting by segment timestamp.
    seg2 = _make_segment(archive, "20261115T120000", seg2_lines,
                         funding={"ETH": [(1700002800, -0.0001)], "BTC": [(1700002800, 0.0002)]})
    seg1 = _make_segment(archive, "20261115T000005", seg1_lines,
                         funding={"ETH": [(1699999200, 0.0001)], "BTC": [(1699999200, 0.0003)]})
    # Non-DONE segment on the same day must be ignored; different day DONE segment must be ignored.
    _make_segment(archive, "20261115T230000", [_book_line("ETH", 1_700_000_009_000, 1.0, 2.0)], done=False)
    _make_segment(archive, "20261116T000000", [_book_line("ETH", 1_700_086_400_000, 3.0, 4.0)], done=True)

    rc = splitter.main(["2026-11-15", "--archive", str(archive), "--cache", str(cache)])
    assert rc == 0

    day_dir = cache / "2026-11-15"
    assert day_dir.is_dir()

    # Exact original lines preserved unmodified for ETH.
    with gzip.open(day_dir / "ETH.jsonl.gz", "rt", encoding="utf-8") as f:
        eth_lines = [line.rstrip("\n") for line in f]
    assert eth_lines == [
        seg1_lines[0], seg1_lines[2], seg1_lines[3],
        seg2_lines[0], seg2_lines[1],
    ]

    # Concatenated raw stream parity check for both ETH and BTC.
    raw_combined = tmp_path / "raw_combined.jsonl"
    raw_combined.write_text("\n".join(seg1_lines + seg2_lines) + "\n")
    for coin in ("ETH", "BTC"):
        assert load_lob_capture(day_dir / f"{coin}.jsonl.gz", coin) == load_lob_capture(raw_combined, coin)

    # Funding merged in time order.
    assert (day_dir / "ETH_funding.csv").read_text().splitlines() == [
        "ts,rate",
        "1699999200,0.0001",
        "1700002800,-0.0001",
    ]
    assert (day_dir / "BTC_funding.csv").read_text().splitlines() == [
        "ts,rate",
        "1699999200,0.0003",
        "1700002800,0.0002",
    ]

    # Manifest checks.
    manifest = json.loads((day_dir / "manifest.json").read_text())
    assert manifest["day"] == "2026-11-15"
    assert [s["name"] for s in manifest["segments"]] == [seg1.name, seg2.name]
    assert manifest["segments"][0]["sha256"] == hashlib.sha256((seg1 / "events.jsonl.gz").read_bytes()).hexdigest()
    assert manifest["segments"][1]["sha256"] == hashlib.sha256((seg2 / "events.jsonl.gz").read_bytes()).hexdigest()
    assert manifest["line_counts"] == {"ETH": 5, "BTC": 3}


def test_refuses_overwrite_and_writing_inside_archive(tmp_path):
    import split_lighter_day as splitter

    archive = tmp_path / "archive"
    cache = tmp_path / "cache"
    archive.mkdir()
    _make_segment(archive, "20261115T000000", [_book_line("ETH", 1_700_000_000_000, 10.0, 11.0)])

    with pytest.raises(ValueError, match="archive"):
        splitter.split_day("2026-11-15", archive=archive, cache=archive / "cache")

    splitter.split_day("2026-11-15", archive=archive, cache=cache)
    with pytest.raises(FileExistsError):
        splitter.split_day("2026-11-15", archive=archive, cache=cache)


def test_atomic_cleanup_on_failure(tmp_path):
    import split_lighter_day as splitter

    archive = tmp_path / "archive"
    cache = tmp_path / "cache"
    archive.mkdir()
    _make_segment(archive, "20261115T000000", ["{not valid json"])

    with pytest.raises(Exception):
        splitter.split_day("2026-11-15", archive=archive, cache=cache)

    assert not (cache / "2026-11-15").exists()
    if cache.exists():
        assert list(cache.iterdir()) == []


def test_holdout_day_requires_clean_committed_freeze_record(tmp_path):
    import split_lighter_day as splitter

    archive = tmp_path / "archive"
    cache = tmp_path / "cache"
    repo = tmp_path / "repo"
    archive.mkdir()
    repo.mkdir()
    _make_segment(archive, "20261204T000000", [_book_line("ETH", 1_700_000_000_000, 10.0, 11.0)])

    # Missing --freeze-record fails.
    with pytest.raises(ValueError, match="freeze"):
        splitter.split_day("2026-12-04", archive=archive, cache=cache)

    # Not a git repo fails.
    freeze = repo / "freeze.json"
    freeze.write_text("{}\n")
    with pytest.raises(ValueError, match="git|freeze|commit"):
        splitter.split_day("2026-12-04", archive=archive, cache=cache, freeze_record=freeze)

    # Tracked/staged but not committed fails; then commit succeeds.
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "add", "freeze.json"], cwd=repo, check=True)
    with pytest.raises(ValueError, match="commit|clean"):
        splitter.split_day("2026-12-04", archive=archive, cache=cache, freeze_record=freeze)

    subprocess.run(["git", "commit", "-m", "freeze"], cwd=repo, check=True, capture_output=True)

    # Dirty (modified) freeze record fails.
    freeze.write_text('{"edited": true}\n')
    with pytest.raises(ValueError, match="clean"):
        splitter.split_day("2026-12-04", archive=archive, cache=cache, freeze_record=freeze)

    # Restore clean committed freeze record -> succeeds.
    subprocess.run(["git", "checkout", "--", "freeze.json"], cwd=repo, check=True)
    manifest = splitter.split_day("2026-12-04", archive=archive, cache=cache, freeze_record=freeze)
    assert manifest["day"] == "2026-12-04"
    assert (cache / "2026-12-04" / "ETH.jsonl.gz").is_file()
