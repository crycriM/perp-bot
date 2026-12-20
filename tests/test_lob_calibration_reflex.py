import pytest

from perp_bot import lob_calibration
from perp_bot.backtest import BacktestBook
from perp_bot.hl_lob import LobReplayData


@pytest.mark.asyncio
async def test_replay_candidate_forwards_reflex_options_and_keeps_defaults(monkeypatch):
    calls = []

    class FakeBacktest:
        def __init__(self, config, **kwargs):
            calls.append(kwargs)

        def set_strategy(self, strategy):
            pass

        def add_book(self, book):
            pass

        def load_trades(self, trades):
            pass

        def load_funding(self, funding):
            pass

        async def run(self, **kwargs):
            pass

        def metrics(self):
            return {}

    monkeypatch.setattr(lob_calibration, "Backtest", FakeBacktest)
    data = LobReplayData(
        snapshots=(),
        books=(BacktestBook(1.0, ((99.0, 1.0),), ((101.0, 1.0),)),),
        trades=(),
    )
    common = dict(
        coin="ETH", gamma=0.02, kappa=1.0, quote_size=0.01, price_tick=0.01,
        start_equity=300.0, tick_s=0.25, decision_interval_s=1.0,
        quote_refresh_s=5.0, max_position_multiple=5.0,
    )
    await lob_calibration.replay_candidate(
        data, **common, reflex_trigger="touch", reflex_tau_s=0.02,
        reflex_venue_cancel_delay_s=0.3,
    )
    await lob_calibration.replay_candidate(data, **common)

    assert calls[0]["reflex_trigger"] == "touch"
    assert calls[0]["reflex_tau_s"] == 0.02
    assert calls[0]["reflex_venue_cancel_delay_s"] == 0.3
    assert calls[1]["reflex_trigger"] is None
    assert calls[1]["reflex_tau_s"] == 0.0
    assert calls[1]["reflex_venue_cancel_delay_s"] == 0.0
