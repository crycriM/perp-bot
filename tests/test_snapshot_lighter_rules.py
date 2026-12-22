import hashlib
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import capture_lighter_lob

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "lighter_order_book_details_sample.json"
EXPECTED_MARKETS = tuple(sym for sym in capture_lighter_lob.DEFAULT_SYMBOLS if sym != "NATGAS")


def _load_fixture() -> dict:
    return json.loads(FIXTURE_PATH.read_text())


def test_snapshot_parses_fixture_and_warns_on_below_4x(tmp_path, capsys):
    import snapshot_lighter_rules as snap

    out_path = tmp_path / "lighter_rules_snapshot.json"
    rc = snap.main([
        "--input", str(FIXTURE_PATH),
        "--fetched-at", "2026-12-06T23:44:45Z",
        "--out", str(out_path),
    ])
    assert rc == 0

    captured = capsys.readouterr()
    assert "AERO" in captured.err
    assert "4x" in captured.err

    data = json.loads(out_path.read_text())
    assert data["fetched_at"] == "2026-12-06T23:44:45Z"
    assert data["input_sha256"] == hashlib.sha256(FIXTURE_PATH.read_bytes()).hexdigest()
    assert set(data["markets"]) == set(EXPECTED_MARKETS)
    assert "NATGAS" not in data["markets"]

    eth = data["markets"]["ETH"]
    assert eth["market_id"] == 0
    assert eth["price_tick"] == pytest.approx(0.01)
    assert eth["size_step"] == pytest.approx(0.0001)
    assert eth["min_base_amount"] == pytest.approx(0.002)
    assert eth["min_notional"] == pytest.approx(10.0)
    assert eth["maker_fee"] == "0.0000"
    assert eth["taker_fee"] == "0.0000"
    assert eth["maker_fee_bps"] == pytest.approx(0.0)
    assert eth["taker_fee_bps"] == pytest.approx(0.0)
    assert eth["min_initial_margin_fraction"] == 200
    assert eth["max_leverage"] == pytest.approx(50.0)
    assert eth["supports_4x"] is True

    aero = data["markets"]["AERO"]
    assert aero["market_id"] == 65
    assert aero["min_initial_margin_fraction"] == 3333
    assert aero["max_leverage"] == pytest.approx(10000.0 / 3333.0)
    assert aero["supports_4x"] is False


def test_fee_percent_strings_convert_to_bps(tmp_path):
    import snapshot_lighter_rules as snap

    payload = _load_fixture()
    for row in payload["order_book_details"]:
        if row["symbol"] == "ETH":
            row["maker_fee"] = "0.0040"
            row["taker_fee"] = "0.0280"
    raw = json.dumps(payload).encode("utf-8")
    result = snap.build_snapshot(raw, fetched_at="2026-12-06T23:44:45Z", source="test")
    eth = result["markets"]["ETH"]
    assert eth["maker_fee"] == "0.0040"
    assert eth["taker_fee"] == "0.0280"
    assert eth["maker_fee_bps"] == pytest.approx(0.4)
    assert eth["taker_fee_bps"] == pytest.approx(2.8)


def test_fails_on_missing_market():
    import snapshot_lighter_rules as snap

    payload = _load_fixture()
    payload["order_book_details"] = [
        row for row in payload["order_book_details"] if row["symbol"] != "SOL"
    ]
    with pytest.raises(ValueError, match="SOL"):
        snap.build_snapshot(json.dumps(payload).encode("utf-8"), fetched_at="2026-12-06T23:44:45Z")


def test_fails_on_missing_field():
    import snapshot_lighter_rules as snap

    payload = _load_fixture()
    for row in payload["order_book_details"]:
        if row["symbol"] == "ETH":
            del row["min_quote_amount"]
            break
    with pytest.raises(ValueError, match="min_quote_amount"):
        snap.build_snapshot(json.dumps(payload).encode("utf-8"), fetched_at="2026-12-06T23:44:45Z")


def test_fails_on_non_active_status():
    import snapshot_lighter_rules as snap

    payload = _load_fixture()
    for row in payload["order_book_details"]:
        if row["symbol"] == "BTC":
            row["status"] = "inactive"
            break
    with pytest.raises(ValueError, match="active"):
        snap.build_snapshot(json.dumps(payload).encode("utf-8"), fetched_at="2026-12-06T23:44:45Z")


def test_fails_when_market_is_not_perp():
    import snapshot_lighter_rules as snap

    payload = _load_fixture()
    for row in payload["order_book_details"]:
        if row["symbol"] == "ETH":
            row["market_type"] = "spot"
            break
    with pytest.raises(ValueError, match="ETH"):
        snap.build_snapshot(json.dumps(payload).encode("utf-8"), fetched_at="2026-12-06T23:44:45Z")


def test_ignores_duplicate_non_target_markets():
    import snapshot_lighter_rules as snap

    payload = _load_fixture()
    payload["order_book_details"].extend([
        {"symbol": "ASELS", "market_id": 10635, "market_type": "perp", "status": "active"},
        {"symbol": "ASELS", "market_id": 8286, "market_type": "perp", "status": "inactive"},
    ])
    result = snap.build_snapshot(json.dumps(payload).encode("utf-8"), fetched_at="2026-12-06T23:44:45Z")
    assert set(result["markets"]) == set(EXPECTED_MARKETS)


def test_fetches_from_mainnet_rest_when_input_absent(tmp_path, monkeypatch):
    import snapshot_lighter_rules as snap

    seen = {}
    raw_bytes = FIXTURE_PATH.read_bytes()

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url if hasattr(req, "full_url") else str(req)
        return _Resp(raw_bytes)

    monkeypatch.setattr(snap.urllib.request, "urlopen", fake_urlopen)
    out_path = tmp_path / "out.json"
    rc = snap.main(["--fetched-at", "2026-12-06T23:44:45Z", "--out", str(out_path)])
    assert rc == 0
    assert seen["url"] == f"{capture_lighter_lob.MAINNET_REST}/api/v1/orderBookDetails"
    assert json.loads(out_path.read_text())["input_sha256"] == hashlib.sha256(raw_bytes).hexdigest()
