import asyncio

from scripts import rwa_peer_probe


def test_normalize_book_scales_contracts_and_preserves_string_levels():
    row = rwa_peer_probe.normalize_book(
        "okx:XAU-USDT-SWAP",
        {"ts": "1712345678000", "bids": [["2000", "12"]], "asks": [["2001", "3"]]},
        size_multiplier="0.001",
        started_ns=1,
        received_ns=2,
    )
    assert row["exchange_ms"] == 1712345678000
    assert row["bids"] == [["2000", "0.012"]]
    assert row["asks"] == [["2001", "0.003"]]
    assert row["error"] is None
    assert row["channel"] == "rest"


def test_failure_row_has_stable_schema_and_error():
    row = rwa_peer_probe.failure_row("lighter:XAU", "network down", started_ns=4, received_ns=9)
    assert row["symbol"] == "lighter:XAU"
    assert row["bids"] == [] and row["asks"] == []
    assert row["error"] == "network down"
    assert row["latency_ns"] == 5


def test_paired_poll_runs_all_sources_concurrently_and_emits_rows():
    async def scenario():
        events = []
        count = 0

        async def fake_poll(session, symbol):
            nonlocal count
            count += 1
            if count == 8:
                raise asyncio.CancelledError
            return {"symbol": symbol, "error": None, "channel": "rest", "recv_ns": 1,
                    "mono_ns": 1, "exchange_ms": None, "latency_ns": 0, "bids": [], "asks": []}

        original = rwa_peer_probe.poll_once
        rwa_peer_probe.poll_once = fake_poll
        try:
            try:
                await rwa_peer_probe.peers(object(), events.append, interval_s=0)
            except asyncio.CancelledError:
                pass
        finally:
            rwa_peer_probe.poll_once = original
        assert count >= 8
        assert len(events) >= 4

    asyncio.run(scenario())
