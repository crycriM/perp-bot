import json
import time
from unittest.mock import MagicMock

import pytest

from mm_core.contracts import ExecIntent, QuoteSpec
from mm_core.inventory import Caps
from mm_core.risk_policy import Decision

from perp_bot.config import PerpPairConfig
from perp_bot.keeper import Keeper, build_intent
from perp_bot.opms_client import OpmsClient, Position

from .test_opms_client import json_response


_MARGIN_NOT_SET = object()


class FakeOpmsClient:
    """Fake OPMS client with canned snapshots + configurable position."""

    def __init__(
        self,
        snapshots=None,
        position=0.0,
        equity=1000.0,
        margin_available=_MARGIN_NOT_SET,
    ):
        self.snapshots = snapshots or []
        self.sends: list[ExecIntent] = []
        self.position = position
        self.equity = equity
        self.margin_available = equity if margin_available is _MARGIN_NOT_SET else margin_available
        self.resnapshot_calls = 0
        self._on_snapshot_cb = None
        self._on_fill_cb = None
        self._on_error_cb = None

    def on_snapshot(self, cb):
        self._on_snapshot_cb = cb

    def on_fill(self, cb):
        self._on_fill_cb = cb

    def on_error(self, cb):
        self._on_error_cb = cb

    async def start(self):
        for snap in self.snapshots:
            if self._on_snapshot_cb:
                await self._on_snapshot_cb(snap)
        return self

    async def stop(self):
        pass

    async def send_intent(self, intent):
        self.sends.append(intent)

    async def get_positions(self):
        return {
            "BTC": Position(
                coin="BTC", position=self.position, equity=self.equity,
                margin_available=self.margin_available,
            ),
        }

    async def resnapshot_positions(self):
        self.resnapshot_calls += 1
        return await self.get_positions()


def make_keeper(client, config=None, **kwargs):
    config = config or PerpPairConfig(coin="BTC", gamma=1.0, kappa=0.5)
    if config.max_market_data_age_s is None and not kwargs.get("shadow_mode", False):
        config.max_market_data_age_s = 15.0
    keeper = Keeper(client, config, tick_s=0.01, **kwargs)
    client.on_snapshot(keeper._on_snapshot)
    client.on_fill(keeper._on_fill)
    client.on_error(keeper._on_error)
    return keeper


def snapshots(n=20, mid=50000.0, drift=0.0):
    t0 = time.time()
    return [
        {"ts": t0 + i, "mid": mid + i * drift, "funding_rate": None}
        for i in range(n)
    ]


@pytest.mark.asyncio
async def test_keeper_normal_quote():
    client = FakeOpmsClient(snapshots(drift=10.0))
    keeper = make_keeper(client)
    await client.start()

    for _ in range(5):
        await keeper._tick()

    assert keeper._equity > 0
    assert keeper._inventory.position == 0
    quote_intents = [s for s in client.sends if s.quote is not None]
    assert quote_intents, "keeper should quote in a calm regime"
    q = quote_intents[-1].quote
    assert q.bid_price < q.ask_price
    assert quote_intents[-1].current_inventory == 0.0


def test_quote_builder_is_price_scale_invariant_and_uses_venue_grid():
    low_config = PerpPairConfig(
        coin="ENA", gamma=10.0, kappa=1000.0,
        quote_size=40.0, price_tick=0.00001,
        caps=Caps(max_position=400.0, critical_position=500.0),
    )
    high_config = PerpPairConfig(
        coin="ENA", gamma=10.0, kappa=1000.0,
        quote_size=40.0, price_tick=0.01,
        caps=Caps(max_position=400.0, critical_position=500.0),
    )

    low = build_intent(
        low_config, Decision.QUOTE, "passive", 0.25, 0.0,
        [(0.0, 0.24), (900.0, 0.25), (1800.0, 0.25)],
        low_config.caps.max_position,
    ).quote
    high = build_intent(
        high_config, Decision.QUOTE, "passive", 250.0, 0.0,
        [(0.0, 240.0), (900.0, 250.0), (1800.0, 250.0)],
        high_config.caps.max_position,
    ).quote

    assert high.bid_price / low.bid_price == pytest.approx(1000.0)
    assert high.ask_price / low.ask_price == pytest.approx(1000.0)
    assert low.bid_size == low.ask_size == 40.0
    assert low.bid_price / low_config.price_tick == pytest.approx(
        round(low.bid_price / low_config.price_tick)
    )
    assert low.ask_price / low_config.price_tick == pytest.approx(
        round(low.ask_price / low_config.price_tick)
    )


def test_quote_builder_normalizes_inventory_by_cap():
    low_config = PerpPairConfig(
        coin="ENA", gamma=10.0, kappa=1000.0,
        quote_size=40.0, price_tick=0.00001,
        caps=Caps(max_position=400.0, critical_position=500.0),
    )
    high_config = PerpPairConfig(
        coin="ENA", gamma=10.0, kappa=1000.0,
        quote_size=0.04, price_tick=0.01,
        caps=Caps(max_position=0.4, critical_position=0.5),
    )

    low = build_intent(
        low_config, Decision.QUOTE, "passive", 0.25, 40.0,
        [(0.0, 0.24), (900.0, 0.25), (1800.0, 0.25)], 400.0,
    ).quote
    high = build_intent(
        high_config, Decision.QUOTE, "passive", 250.0, 0.04,
        [(0.0, 240.0), (900.0, 250.0), (1800.0, 250.0)], 0.4,
    ).quote

    assert high.bid_price / low.bid_price == pytest.approx(1000.0)
    assert high.ask_price / low.ask_price == pytest.approx(1000.0)


@pytest.mark.asyncio
async def test_keeper_intents_use_configured_exchange_as_venue():
    """ExecIntent.venue must be a real AdapterRegistry/AccountRegistry key
    ("hyperliquid"), not the display label "hl" — OPMS routes strategies by
    this field, so a mismatch would 500 at strategy-creation time."""
    config = PerpPairConfig(
        coin="BTC", gamma=1.0, kappa=0.5, exchange="hyperliquid", account_id="mm-a"
    )
    client = FakeOpmsClient(snapshots(drift=10.0))
    keeper = make_keeper(client, config)
    await client.start()

    for _ in range(5):
        await keeper._tick()

    assert client.sends, "keeper should have sent at least one intent"
    assert all(s.venue == "hyperliquid" for s in client.sends)
    assert all(s.account_id == "mm-a" for s in client.sends)


@pytest.mark.asyncio
async def test_keeper_de_risk_on_critical_inventory():
    config = PerpPairConfig(coin="BTC", gamma=1.0, kappa=0.5)
    config.caps = Caps(max_position=5.0, critical_position=8.0)
    client = FakeOpmsClient(snapshots(), position=9.0)  # OPMS says 9 > critical 8
    keeper = make_keeper(client, config)
    await client.start()

    for _ in range(3):
        await keeper._tick()

    de_risk = [
        s for s in client.sends
        if s.quote is None and s.target_inventory == 0.0 and s.urgency != "emergency"
    ]
    assert de_risk, f"expected a de-risk intent, got {client.sends}"
    assert de_risk[-1].current_inventory == pytest.approx(9.0)


@pytest.mark.asyncio
async def test_keeper_target_inventory_avoids_false_de_risk():
    """A tilted instance must not de-risk just for sitting near its own q*."""
    config = PerpPairConfig(coin="BTC", gamma=1.0, kappa=0.5, target_inventory=9.0)
    config.caps = Caps(max_position=5.0, critical_position=8.0)
    client = FakeOpmsClient(snapshots(drift=10.0), position=9.0)  # == target -> gap 0
    keeper = make_keeper(client, config)
    await client.start()

    for _ in range(5):
        await keeper._tick()

    assert client.sends, "keeper should have sent at least one intent"
    assert all(s.quote is not None for s in client.sends), "should keep quoting, not de-risk"


@pytest.mark.asyncio
async def test_keeper_de_risk_targets_structural_tilt_not_zero():
    """DE_RISK on a tilted instance aims back at q*, not a full flatten to zero."""
    config = PerpPairConfig(coin="BTC", gamma=1.0, kappa=0.5, target_inventory=9.0)
    config.caps = Caps(max_position=5.0, critical_position=8.0)
    client = FakeOpmsClient(snapshots(), position=20.0)  # far beyond q*=9 + critical=8
    keeper = make_keeper(client, config)
    await client.start()

    for _ in range(3):
        await keeper._tick()

    de_risk = [s for s in client.sends if s.quote is None and s.urgency != "emergency"]
    assert de_risk, f"expected a de-risk intent, got {client.sends}"
    assert de_risk[-1].target_inventory == pytest.approx(9.0)


@pytest.mark.asyncio
async def test_keeper_quote_stop_cancels_without_per_leg_flatten():
    """Only the basket coordinator may turn a quote stop into a close."""
    config = PerpPairConfig(
        coin="BTC", gamma=1.0, kappa=0.5, target_inventory=4.0,
        caps=Caps(max_position=10.0, critical_position=20.0),
    )
    client = FakeOpmsClient(snapshots(), position=-2.0)
    keeper = make_keeper(client, config)
    await client.start()
    keeper._inventory.position = -2.0

    intent = keeper._actuate(
        Decision.STOP_QUOTING, "immediate", time.time(), 50_000.0, None
    )

    assert intent.quote is None
    assert intent.current_inventory == pytest.approx(-2.0)
    assert intent.target_inventory == pytest.approx(-2.0)
    assert intent.urgency == "immediate"
    assert intent.strategy_hint == "passive_aggressive"


@pytest.mark.asyncio
async def test_transformed_portfolio_intent_is_sent_and_logged(tmp_path):
    client = FakeOpmsClient(snapshots(), position=1.0)
    log = tmp_path / "decisions.jsonl"
    keeper = make_keeper(client, decision_log_path=str(log))
    keeper.intent_transform = lambda decision, intent, pos, mid: ExecIntent(
        venue="hyperliquid", coin="BTC", target_inventory=0.75,
        current_inventory=pos, quote=None, urgency="immediate",
    )
    await client.start()
    await keeper._tick()
    await keeper.stop()
    record = json.loads(log.read_text().splitlines()[-1])
    assert client.sends[-1].target_inventory == 0.75
    assert record["intent"]["target_inventory"] == 0.75


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target", "position", "expected_bid", "expected_ask"),
    [
        # A buy moving a long structural leg toward q*=0.4 lands at q*, not beyond it.
        (0.4, 0.35, 0.05, 0.10),
        # The symmetric short case caps the sell that moves toward q*=-4.
        (-4.0, -3.95, 1.0, 0.05),
        # An inventory-reducing ask cannot flip a long structural leg short.
        (0.4, 0.0769, 0.10, 0.0769),
        # Nor can an inventory-reducing bid flip a short structural leg long.
        (-4.0, -0.25, 0.25, 1.0),
        # If a long structural leg is already short, only quote back toward flat.
        (0.4, -0.05, 0.05, 0.0),
        # Symmetric protection for a short structural leg that is currently long.
        (-4.0, 0.25, 0.0, 0.25),
    ],
)
async def test_keeper_quote_sizes_cannot_cross_structural_boundaries(
    target, position, expected_bid, expected_ask
):
    config = PerpPairConfig(
        coin="BTC", gamma=1.0, kappa=0.5, target_inventory=target,
        caps=Caps(max_position=1.0 if abs(target) < 1 else 10.0, critical_position=20.0),
    )
    client = FakeOpmsClient(snapshots(drift=1.0), position=position)
    keeper = make_keeper(client, config)
    await client.start()
    keeper._inventory.position = position

    intent = keeper._actuate(Decision.QUOTE, "passive", time.time(), 50_000.0, None)

    assert intent.target_inventory == pytest.approx(target)
    assert intent.quote.bid_size == pytest.approx(expected_bid)
    assert intent.quote.ask_size == pytest.approx(expected_ask)


@pytest.mark.asyncio
async def test_keeper_emergency_exit_on_drawdown():
    client = FakeOpmsClient(snapshots(), equity=1000.0)
    keeper = make_keeper(client)
    await client.start()

    keeper._risk._peak_equity = 10000.0

    for _ in range(3):
        await keeper._tick()

    assert any(s.urgency == "emergency" for s in client.sends)


@pytest.mark.asyncio
async def test_keeper_emergency_exit_on_margin_health_breach():
    """HL publishes tokenToAvailableAfterMaintenance (spot total − cross
    maintenance margin used). A hard breach of the margin-health ratio must
    escalate to emergency exit with a full flatten (target 0, not q*)."""
    config = PerpPairConfig(coin="BTC", gamma=1.0, kappa=0.5, target_inventory=2.0)
    client = FakeOpmsClient(snapshots(), position=2.0, equity=300.0, margin_available=15.0)  # 5% < 10%
    keeper = make_keeper(client, config)
    await client.start()

    for _ in range(3):
        await keeper._tick()

    emergency = [s for s in client.sends if s.urgency == "emergency"]
    assert emergency, f"expected an emergency intent, got {client.sends}"
    assert emergency[-1].target_inventory == 0.0  # full flatten overrides the tilt


@pytest.mark.asyncio
async def test_keeper_de_risk_on_soft_margin_health_breach():
    """A soft margin-health breach de-risks back toward the structural tilt."""
    config = PerpPairConfig(coin="BTC", gamma=1.0, kappa=0.5, target_inventory=2.0)
    client = FakeOpmsClient(snapshots(), position=2.0, equity=300.0, margin_available=45.0)  # 15% < 20%
    keeper = make_keeper(client, config)
    await client.start()

    for _ in range(3):
        await keeper._tick()

    de_risk = [s for s in client.sends if s.quote is None and s.urgency != "emergency"]
    assert de_risk, f"expected a de-risk intent, got {client.sends}"
    assert de_risk[-1].target_inventory == pytest.approx(2.0)


@pytest.mark.asyncio
async def test_keeper_margin_health_absent_fails_closed(caplog):
    """A missing safety input must cancel quotes and request a full flatten."""
    config = PerpPairConfig(coin="BTC", gamma=1.0, kappa=0.5)
    client = FakeOpmsClient(snapshots(drift=10.0), position=0.0, equity=1000.0, margin_available=None)
    keeper = make_keeper(client, config)
    await client.start()

    for _ in range(5):
        await keeper._tick()

    assert client.sends
    assert all(s.quote is None for s in client.sends)
    assert all(s.urgency == "emergency" for s in client.sends)
    assert "failing closed" in caplog.text


@pytest.mark.parametrize("margin_available", ["not-a-number", float("nan"), float("inf"), float("-inf")])
def test_position_bad_margin_health_fails_closed(margin_available, caplog):
    pos = Position(
        coin="BTC",
        position=1.0,
        equity=1000.0,
        margin_available=margin_available,
    )

    assert pos.margin_available == 0.0
    assert "failing closed" in caplog.text


@pytest.mark.asyncio
async def test_keeper_reconciles_inventory_from_opms():
    """Local inventory drift is corrected by the authoritative snapshot."""
    client = FakeOpmsClient(snapshots(), position=2.5)
    keeper = make_keeper(client)
    await client.start()

    keeper._inventory.position = 0.0  # local drifted view
    await keeper._tick()

    assert keeper._inventory.position == pytest.approx(2.5)


@pytest.mark.asyncio
async def test_keeper_resnapshot_on_error_applies_positions():
    client = FakeOpmsClient(snapshots(), position=1.5)
    keeper = make_keeper(client)
    await client.start()

    keeper._inventory.position = 0.0
    await keeper._on_error(RuntimeError("ws dropped"))

    assert client.resnapshot_calls == 1
    assert keeper._inventory.position == pytest.approx(1.5)


@pytest.mark.asyncio
async def test_keeper_on_error_survives_resnapshot_failure():
    """If the server is still down when _on_error fires (the common case
    right after a disconnect), resnapshot_positions() itself raises. This
    must not propagate: _on_error is invoked from inside OpmsClient's own
    except block with no protection there, so an uncaught exception here
    silently kills the whole WS reconnect loop task -- no further reconnect
    attempts ever happen again."""
    client = FakeOpmsClient(snapshots(), position=1.5)

    async def failing_resnapshot():
        client.resnapshot_calls += 1
        raise RuntimeError("Cannot connect to the local OPMS service")

    client.resnapshot_positions = failing_resnapshot
    keeper = make_keeper(client)
    await client.start()

    keeper._inventory.position = 0.0
    await keeper._on_error(RuntimeError("ws dropped"))  # must not raise

    assert client.resnapshot_calls == 1
    assert keeper._inventory.position == 0.0  # unchanged: reconciliation was skipped


@pytest.mark.asyncio
async def test_keeper_nan_equity_stops_quoting_and_logs(tmp_path):
    """Producers signal "no equity reading" as NaN: cancel quotes, don't crash the tick or the log."""
    log_path = tmp_path / "decisions.jsonl"
    client = FakeOpmsClient(snapshots(drift=10.0), equity=float("nan"), margin_available=100.0)
    keeper = make_keeper(client, decision_log_path=str(log_path))
    await client.start()

    await keeper._tick()
    await keeper.stop()

    assert keeper._last_decision is Decision.STOP_QUOTING
    assert json.loads(log_path.read_text().splitlines()[0])["decision"] == "stop_quoting"


@pytest.mark.asyncio
async def test_keeper_writes_jsonl_decision_log(tmp_path):
    """Every tick appends one parseable JSON line — the shadow artifact."""
    log_path = tmp_path / "decisions.jsonl"
    client = FakeOpmsClient(snapshots(drift=10.0))
    keeper = make_keeper(client, decision_log_path=str(log_path))
    await client.start()

    for _ in range(3):
        await keeper._tick()
    await keeper.stop()

    lines = log_path.read_text().strip().splitlines()
    assert len(lines) == 3
    rec = json.loads(lines[0])
    assert {"ts", "mid", "regime", "decision", "urgency",
            "inventory", "equity", "margin_available", "total_pnl"} <= rec.keys()
    assert rec["margin_available"] == pytest.approx(1000.0)
    assert rec["source"] == "live"
    assert rec["intent_sent"] is True


@pytest.mark.asyncio
async def test_keeper_shadow_mode_logs_without_sending(tmp_path):
    log_path = tmp_path / "shadow-decisions.jsonl"
    client = FakeOpmsClient(snapshots(drift=10.0))
    keeper = make_keeper(client, decision_log_path=str(log_path), shadow_mode=True)
    await client.start()

    for _ in range(3):
        await keeper._tick()
    await keeper.stop()

    assert client.sends == []
    records = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert records
    assert all(rec["source"] == "shadow" for rec in records)
    assert all(rec["intent_sent"] is False for rec in records)
    assert any(rec["intent"] is not None for rec in records)


@pytest.mark.asyncio
async def test_keeper_pnl_explain_tracks_fill_with_mid_at_fill():
    """A fill's mid_at_fill must come from the last snapshot, not the fill
    price itself, so spread capture is measurable."""
    client = FakeOpmsClient(snapshots(mid=50000.0, drift=0.0))
    keeper = make_keeper(client)
    await client.start()
    await keeper._tick()

    await keeper._on_fill({"ts": time.time(), "side": "buy", "price": 49990.0, "size": 1.0})

    b = keeper.pnl_explain()
    assert b.n_fills == 1
    assert b.fills[0].mid_at_fill == pytest.approx(50000.0)
    assert b.spread_capture == pytest.approx(10.0)  # bought 10 below mid
    assert b.position == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_keeper_pnl_explain_reflects_fee():
    client = FakeOpmsClient(snapshots())
    keeper = make_keeper(client)
    await client.start()

    await keeper._on_fill({"ts": time.time(), "side": "buy", "price": 50000.0,
                            "size": 1.0, "fee": 2.5})

    b = keeper.pnl_explain()
    assert b.fee_pnl == pytest.approx(-2.5)


@pytest.mark.asyncio
async def test_keeper_funding_accrues_pro_rata_not_per_tick():
    """funding_rate on every snapshot must accrue proportional to elapsed
    time, not the full rate on every tick (which would massively overcount)."""
    config = PerpPairConfig(coin="BTC", gamma=1.0, kappa=0.5, funding_interval_s=3600.0)
    t0 = time.time()
    snaps = [{"ts": t0 + i, "mid": 50000.0, "funding_rate": 0.0003} for i in range(5)]
    client = FakeOpmsClient(snaps)
    keeper = make_keeper(client, config)

    await keeper._on_fill({"ts": t0, "side": "buy", "price": 50000.0, "size": 1.0})
    await client.start()  # feeds all 5 snapshots through _on_snapshot

    b = keeper.pnl_explain()
    # 4 intervals of 1s each, position=1 long, rate=0.0003 over 3600s cadence
    expected = -1.0 * 50000.0 * 0.0003 * (4 * 1.0 / 3600.0)
    assert b.funding_pnl == pytest.approx(expected, rel=1e-6)


@pytest.mark.asyncio
async def test_keeper_reconciles_pnl_ledger_position_on_drift():
    """A missed fill must not leave the ledger's position silently wrong —
    it gets a synthetic reconciling fill so subsequent PnL math is honest."""
    client = FakeOpmsClient(snapshots(mid=50000.0), position=3.0)
    keeper = make_keeper(client)
    await client.start()  # primes _mid_history

    assert keeper._pnl.position == 0.0  # no fills seen yet
    await keeper._tick()  # fetches OPMS position=3.0, ledger never saw the fill

    assert keeper._pnl.position == pytest.approx(3.0)
    b = keeper.pnl_explain()
    assert any(f.label == "adoption" for f in b.fills)


def test_widen_size_keeps_venue_minimum_notional():
    config = PerpPairConfig(
        coin="ENA", quote_size=39.0, price_tick=0.00001, min_quote_notional=10.0,
        caps=Caps(max_position=195.0, critical_position=390.0),
    )
    hist = [(0.0, 0.26), (900.0, 0.26), (1800.0, 0.26)]
    q = build_intent(
        config, Decision.WIDEN, "passive", 0.26, 0.0, hist, config.caps.max_position,
    ).quote
    assert q.bid_size * 0.26 >= 10.0  # was 19.5 ENA (~$5): silently dropped
    assert q.bid_size <= 39.0
    config.min_quote_notional = 0.0
    q = build_intent(
        config, Decision.WIDEN, "passive", 0.26, 0.0, hist, config.caps.max_position,
    ).quote
    assert q.bid_size == 19.5


@pytest.mark.asyncio
async def test_keeper_drops_unusable_mid_and_malformed_fill():
    client = FakeOpmsClient(snapshots(drift=10.0))
    keeper = make_keeper(client)
    await client.start()
    n = len(keeper._mid_history)
    for bad in ({"ts": 1.0}, {"ts": 1.0, "mid": 0.0}, {"ts": 1.0, "mid": float("nan")}):
        await keeper._on_snapshot(bad)
    assert len(keeper._mid_history) == n  # nothing poisoned the history

    for bad in ({"side": None, "price": 1.0, "size": 1.0}, {"side": "buy", "price": 0.0, "size": 1.0},
                {"side": "buy", "price": 1.0, "size": float("nan")}, {"price": 1.0, "size": 1.0}):
        await keeper._on_fill({"ts": 1.0, **bad})
    assert keeper._inventory.position == 0 and not keeper._pnl.fills


@pytest.mark.asyncio
async def test_keeper_stale_market_data_pulls_quotes_without_flattening():
    client = FakeOpmsClient(snapshots(drift=10.0))
    client.position = 2.0
    keeper = make_keeper(client, PerpPairConfig(coin="BTC", gamma=1.0, kappa=0.5, max_market_data_age_s=2.0))
    await client.start()
    await keeper._tick()
    assert client.sends[-1].quote is not None  # fresh data -> quotes

    keeper._last_md_rx -= 60  # feed went silent
    await keeper._tick()
    stale = client.sends[-1]
    assert stale.quote is None and stale.target_inventory == 2.0 == stale.current_inventory


@pytest.mark.asyncio
async def test_keeper_pulls_quotes_after_repeated_tick_errors():
    from perp_bot.keeper import MAX_TICK_ERRORS

    client = FakeOpmsClient(snapshots(drift=10.0))
    keeper = make_keeper(client)
    await client.start()

    async def boom():
        raise RuntimeError("opms down")
    client.get_positions = boom
    for _ in range(MAX_TICK_ERRORS):
        await keeper._tick()
    assert len(client.sends) == 1 and client.sends[0].quote is None


@pytest.mark.parametrize("decision", [Decision.QUOTE, Decision.WIDEN])
def test_build_intent_passes_post_only_required_explicitly(decision, monkeypatch):
    """QuoteSpec already defaults to True, so only the constructor call shows
    that the keeper itself states the requirement."""
    calls = []

    def capture(*args, **kwargs):
        calls.append(kwargs)
        return QuoteSpec(*args, **kwargs)

    monkeypatch.setattr("perp_bot.keeper.QuoteSpec", capture)
    config = PerpPairConfig(coin="BTC", gamma=1.0, kappa=0.5)

    build_intent(config, decision, "passive", 100.0, 0.0, [], config.caps.max_position)

    assert len(calls) == 1
    assert calls[0].get("post_only_required") is True, "keeper relies on the QuoteSpec default"


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [Decision.QUOTE, Decision.WIDEN])
async def test_keeper_quote_payload_carries_post_only_required(decision):
    config = PerpPairConfig(coin="BTC", gamma=1.0, kappa=0.5)
    intent = build_intent(config, decision, "passive", 100.0, 0.0, [], config.caps.max_position)
    assert intent.quote.post_only_required is True

    session = MagicMock(closed=False)
    session.post.return_value = json_response({"status": "accepted"})
    client = OpmsClient("http://opms.invalid", "ws://opms.invalid", "hyperliquid", "BTC", config)
    client._session = session

    await client.send_intent(intent)

    assert session.post.call_args.kwargs["json"]["quote"]["post_only_required"] is True


@pytest.mark.asyncio
async def test_keeper_halts_immediately_on_409_unreconciled(caplog):
    import asyncio
    import logging
    from perp_bot.opms_client import OpmsUnreconciledError

    client = FakeOpmsClient(snapshots(drift=10.0))
    keeper = make_keeper(client)
    keeper.tick_s = 10.0  # ensure start() exits immediately without waiting tick_s
    assert keeper.halted is False
    assert keeper.halt_reason is None

    async def fail_409(intent):
        client.sends.append(intent)
        raise OpmsUnreconciledError("OPMS rejected intent (409): stop_unconfirmed")

    client.send_intent = fail_409
    with caplog.at_level(logging.CRITICAL):
        await asyncio.wait_for(keeper.start(), timeout=1.0)

    assert keeper.halted is True
    assert "stop_unconfirmed" in (keeper.halt_reason or "")
    assert keeper._running is False
    assert keeper._tick_errors == 0
    # Only the single failed intent was attempted; no retries and no _pull_quotes() intent
    assert len(client.sends) == 1
    assert client.sends[0].quote is not None
    assert any(r.levelno == logging.CRITICAL for r in caplog.records)


@pytest.mark.asyncio
async def test_keeper_halts_immediately_on_422_intent_rejected(caplog):
    import asyncio
    import logging
    from perp_bot.opms_client import OpmsIntentRejectedError

    client = FakeOpmsClient(snapshots(drift=10.0))
    keeper = make_keeper(client)
    keeper.tick_s = 10.0

    attempted = []

    async def fail_422(intent):
        attempted.append(intent)
        if intent.quote is not None:
            raise OpmsIntentRejectedError("OPMS rejected intent (422): post_only_unsupported")

    client.send_intent = fail_422
    with caplog.at_level(logging.CRITICAL):
        await asyncio.wait_for(keeper.start(), timeout=1.0)

    assert keeper.halted is True
    assert "post_only_unsupported" in (keeper.halt_reason or "")
    assert keeper._running is False
    assert keeper._tick_errors == 0
    assert sum(1 for i in attempted if i.quote is not None) == 1
    assert any(r.levelno == logging.CRITICAL for r in caplog.records)


def test_apply_positions_ignores_float_rounding_drift_warning(caplog):
    import logging

    client = FakeOpmsClient(snapshots(drift=10.0))
    keeper = make_keeper(client)
    coin = keeper.config.coin

    # Float rounding noise (e.g. 0.3 + 0.3 + 0.3 = 0.8999999999999999 vs 0.9)
    keeper._inventory.position = 0.3 + 0.3 + 0.3
    with caplog.at_level(logging.WARNING, logger="perp_bot.keeper"):
        keeper._apply_positions(
            {coin: Position(coin=coin, position=0.9, equity=350.0, margin_available=340.0)}
        )
    assert keeper._inventory.position == 0.9
    assert not any("Inventory drift" in r.getMessage() for r in caplog.records)

    # Genuine drift still warns
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="perp_bot.keeper"):
        keeper._apply_positions(
            {coin: Position(coin=coin, position=1.2, equity=350.0, margin_available=340.0)}
        )
    assert keeper._inventory.position == 1.2
    assert any("Inventory drift" in r.getMessage() for r in caplog.records)

