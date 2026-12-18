"""Replay the daily top-five Parquet layout written by hlda.hist.parse_l2."""

import polars as pl
import pytest

from perp_bot.backtest import BacktestBook
from perp_bot.hl_lob import load_lob_capture


def _row(time=1793232007571, **overrides):
    row = {"time": time}
    for i in range(5):
        row[f"bpx{i}"] = 100.0 - i
        row[f"bsz{i}"] = 10.0 + i
        row[f"apx{i}"] = 101.0 + i
        row[f"asz{i}"] = 20.0 + i
    return row | overrides


def _write(tmp_path, *rows):
    path = tmp_path / "SOL" / "20261029.parquet"
    path.parent.mkdir()
    pl.DataFrame(rows).write_parquet(path)
    return path


def test_daily_parquet_maps_named_levels_and_replays_in_exchange_time(tmp_path):
    first = _row()
    later = _row(1793232012345, bpx0=99.5, apx4=None, asz4=None)
    path = _write(tmp_path, later, first, first)

    data = load_lob_capture(path, "sol")

    assert len(data.books) == 2
    assert data.books[0] == BacktestBook(
        ts=1793232007.571,
        bids=((100, 10), (99, 11), (98, 12), (97, 13), (96, 14)),
        asks=((101, 20), (102, 21), (103, 22), (104, 23), (105, 24)),
    )
    assert data.books[1].asks == data.books[0].asks[:4]
    assert [(s.venue, s.coin, s.ts, s.mid) for s in data.snapshots] == [
        ("hyperliquid", "SOL", 1793232007.571, 100.5),
        ("hyperliquid", "SOL", 1793232012.345, 100.25),
    ]
    assert data.trades == ()


def test_parquet_preserves_distinct_updates_with_equal_time(tmp_path):
    path = _write(tmp_path, _row(bsz0=12.0), _row(bsz0=8.0))
    data = load_lob_capture(path, "SOL")
    assert [b.bids[0][1] for b in data.books] == [12, 8]


def test_parquet_coin_comes_from_directory(tmp_path):
    path = _write(tmp_path, _row())
    with pytest.raises(ValueError, match="SOL"):
        load_lob_capture(path, "ETH")


@pytest.mark.parametrize("changes", [
    {"time": None},
    {"bpx0": 101.0},
    {"apx2": 101.5},
    {"bsz4": 0.0},
    {"bpx1": float("nan")},
    {"asz4": None},
    {"bpx1": None, "bsz1": None},
])
def test_parquet_rejects_malformed_rows_with_file_context(tmp_path, changes):
    path = _write(tmp_path, _row(**changes))
    with pytest.raises(ValueError, match="20261029.parquet"):
        load_lob_capture(path, "SOL")


def test_parquet_rejects_missing_column(tmp_path):
    row = _row()
    del row["asz2"]
    path = _write(tmp_path, row)
    with pytest.raises(ValueError, match="asz2"):
        load_lob_capture(path, "SOL")
