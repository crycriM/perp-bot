import asyncio
import dataclasses
import heapq
import json
import logging
import time
from bisect import bisect_right
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from mm_core.contracts import ExecIntent, MarketSnapshot, QuoteSpec
from mm_core.inventory import Caps, PerpInventory
from mm_core.markout import MarkoutTracker
from mm_core.pnl import Fill, PnLLedger
from mm_core.regime import evaluate_regime
from mm_core.risk_policy import Decision, RiskPolicy
from mm_core.quote_refresh import quote_refresh_reason

from perp_bot.keeper import MID_HISTORY_LEN, _quote_price, build_intent, build_pause_hold_intent
from perp_bot.margin_health import initial_margin_available

logger = logging.getLogger(__name__)

# rollout gates (restated in the README "The strategy, in brief")
GATE_MIN_NET_EDGE_BPS = 2.0
GATE_MAX_MARKOUT_RATIO = 0.5
GATE_MAX_DRAWDOWN = 0.05

@dataclass
class BacktestFill:
    side: str
    price: float
    size: float

@dataclass
class Backtrade:
    ts: float
    side: str
    price: float
    size: float
    venue_ts: float | None = None
    rx_ts: float | None = None

    def __post_init__(self):
        if self.venue_ts is None:
            self.venue_ts = self.ts
        if self.rx_ts is None:
            self.rx_ts = self.venue_ts


@dataclass(frozen=True)
class BacktestBook:
    """One full L2 snapshot used to model queue ahead of maker quotes."""

    ts: float
    bids: tuple[tuple[float, float], ...]
    asks: tuple[tuple[float, float], ...]
    exchange_ts: float | None = None  # ts is local availability when captured
    venue_ts: float | None = None
    rx_ts: float | None = None

    def __post_init__(self):
        if self.venue_ts is None:
            vts = self.exchange_ts if self.exchange_ts is not None else self.ts
            object.__setattr__(self, "venue_ts", vts)
        elif self.exchange_ts is None:
            object.__setattr__(self, "exchange_ts", self.venue_ts)
        if self.rx_ts is None:
            object.__setattr__(self, "rx_ts", self.ts)

    @property
    def mid(self) -> float:
        return (self.bids[0][0] + self.asks[0][0]) / 2.0


@dataclass
class BacktestDecisionRecord:
    source: str
    ts: float
    mid: float
    inventory: float
    equity: float
    intent: ExecIntent | None
    decision: str | None = None
    urgency: str | None = None
    regime: str | None = None
    regime_half_life: float | None = None
    regime_hurst: float | None = None
    regime_trending: bool | None = None
    regime_state: str | None = None
    regime_transition: str | None = None
    regime_raw_open: bool | None = None
    regime_provisional: bool = False
    regime_sample_count: int | None = None
    regime_sample_interval_s: float | None = None
    regime_history_span_s: float | None = None
    desired_bid_price: float | None = None
    desired_ask_price: float | None = None
    executable_bid_price: float | None = None
    executable_ask_price: float | None = None


@dataclass(frozen=True)
class PlannedOrder:
    """Single desired maker order emitted by the shared order planner."""

    side: str
    price: float
    size: float
    reduce_only: bool


@dataclass(frozen=True)
class QuotePlan:
    """Result of turning an ExecIntent into desired resting quotes + refresh decision."""

    desired: tuple[PlannedOrder, ...]
    needs_refresh: bool
    cancel_resting: bool
    place_orders: tuple[PlannedOrder, ...]
    deferred_by_rate_budget: bool
    cancels_needed: int
    creates_needed: int
    cancel_sides: tuple[str, ...] = ()
    desired_bid_price: float | None = None
    desired_ask_price: float | None = None
    executable_bid_price: float | None = None
    executable_ask_price: float | None = None


@dataclass(frozen=True)
class DecisionStepResult:
    """Per-decision output shared by Backtest.run and live soak loops."""

    intent: ExecIntent | None
    plan: QuotePlan | None
    decision: Decision | None
    urgency: str | None
    regime: Any = None
    regime_gate: Any = None
    reason: str | None = None


def plan_quote_orders(
    intent: ExecIntent | None,
    config: Any,
    *,
    mid: float,
    ts: float,
    last_market_ts: float,
    best_bid: float | None,
    best_ask: float | None,
    resting_orders: Sequence[Mapping[str, Any]],
    last_quote_ts: float,
    quote_refresh_s: float,
    max_creates_per_min: int | None = None,
    max_cancels_per_min: int | None = None,
    create_timestamps: Sequence[float] = (),
    cancel_timestamps: Sequence[float] = (),
    fair_value: float | None = None,
    per_side_cancel: bool = False,
) -> QuotePlan:
    """Turn a quote ExecIntent into clamped/snapped/filtered orders and decide refresh.

    Applies optional rolling-60s create/cancel caps when configured (default off).
    When per_side_cancel=True, evaluates resting orders per side so a healthy side
    keeps queue priority; when False (default), uses legacy whole-pair cancel/replace.
    Post-only buffer stays anchored to raw best_bid/best_ask; min_edge_bps and
    reprice_bps use fair_value when supplied.
    """
    uncancelled = [
        o for o in resting_orders
        if o.get("cancel_at") is None and not o.get("cancelling")
    ]
    if intent is None or intent.quote is None:
        cancel_sides = tuple(
            side for side in ("bid", "ask")
            if any(o["side"] == side for o in uncancelled)
        )
        return QuotePlan(
            desired=(),
            needs_refresh=bool(resting_orders),
            cancel_resting=bool(cancel_sides),
            place_orders=(),
            deferred_by_rate_budget=False,
            cancels_needed=len(uncancelled),
            creates_needed=0,
            cancel_sides=cancel_sides,
        )

    desired_bid_price = (
        intent.quote.bid_price
        if intent.quote.bid_price is not None and intent.quote.bid_size > 0
        else None
    )
    desired_ask_price = (
        intent.quote.ask_price
        if intent.quote.ask_price is not None and intent.quote.ask_size > 0
        else None
    )
    raw = [
        (side, getattr(intent.quote, f"{side}_price"), getattr(intent.quote, f"{side}_size"))
        for side in ("bid", "ask")
        if getattr(intent.quote, f"{side}_price") is not None
        and getattr(intent.quote, f"{side}_size") > 0
    ]
    if best_bid is not None and best_ask is not None:
        buffer = config.quote_post_only_buffer_bps / 1e4
        raw = [
            (
                side,
                min(price, best_bid * (1 - buffer))
                if side == "bid"
                else max(price, best_ask * (1 + buffer)),
                size,
            )
            for side, price, size in raw
        ]
    if config.price_tick is not None:
        rounded = []
        for side, price, size in raw:
            snapped = _quote_price(price, size, config.price_tick, round_up=(side == "ask"))
            if snapped is not None:
                rounded.append((side, snapped, size))
        raw = rounded
    raw = [
        (side, price, size)
        for side, price, size in raw
        if price * size >= config.min_quote_notional
    ]
    if (
        config.max_market_data_age_s is not None
        and ts - last_market_ts > config.max_market_data_age_s
    ):
        raw = []

    cur_inv = intent.current_inventory or 0
    desired = tuple(
        PlannedOrder(
            side=side,
            price=price,
            size=size,
            reduce_only=(cur_inv > 0 and side == "ask") or (cur_inv < 0 and side == "bid"),
        )
        for side, price, size in raw
    )
    desired_by_side = {o.side: (o.price, o.size) for o in desired}
    executable_bid_price = desired_by_side["bid"][0] if "bid" in desired_by_side else None
    executable_ask_price = desired_by_side["ask"][0] if "ask" in desired_by_side else None

    resting_sides = {o["side"] for o in resting_orders}
    if per_side_cancel:
        cancel_sides_set: set[str] = set()
        for order in resting_orders:
            side = order["side"]
            wanted = desired_by_side.get(side)
            order_age_s = ts - order.get("placed_at", last_quote_ts)
            invalid = wanted is None or (
                order["size"] > wanted[1] + 1e-12
                or quote_refresh_reason(
                    side="buy" if side == "bid" else "sell",
                    price=order["price"],
                    desired_price=wanted[0],
                    mid=mid,
                    age_s=order_age_s,
                    max_age_s=quote_refresh_s,
                    reprice_bps=config.quote_reprice_bps,
                    min_edge_bps=config.maker_fee_bps + config.min_edge_bps,
                    fair_value=fair_value,
                ) is not None
            )
            if invalid:
                cancel_sides_set.add(side)

        cancel_sides = tuple(
            side for side in ("bid", "ask")
            if side in cancel_sides_set and any(o["side"] == side for o in uncancelled)
        )
        place_orders = tuple(o for o in desired if o.side not in resting_sides)
        needs_refresh = bool(cancel_sides_set) or bool(place_orders)
        cancels_needed = sum(1 for o in uncancelled if o["side"] in cancel_sides)
        creates_needed = sum(
            1 for o in desired
            if o.side not in resting_sides or o.side in cancel_sides_set
        )
        will_act = bool(cancel_sides) or bool(place_orders)
    else:
        needs_refresh = len(resting_orders) != len(desired)
        for order in resting_orders:
            wanted = desired_by_side.get(order["side"])
            needs_refresh |= wanted is None or (
                wanted is not None
                and (
                    order["size"] > wanted[1] + 1e-12
                    or quote_refresh_reason(
                        side="buy" if order["side"] == "bid" else "sell",
                        price=order["price"],
                        desired_price=wanted[0],
                        mid=mid,
                        age_s=ts - last_quote_ts,
                        max_age_s=quote_refresh_s,
                        reprice_bps=config.quote_reprice_bps,
                        min_edge_bps=config.maker_fee_bps + config.min_edge_bps,
                        fair_value=fair_value,
                    ) is not None
                )
            )
        cancel_sides = (
            tuple(
                side for side in ("bid", "ask")
                if any(o["side"] == side for o in uncancelled)
            )
            if (needs_refresh and uncancelled)
            else ()
        )
        place_orders = desired if not resting_orders else ()
        cancels_needed = len(uncancelled) if (needs_refresh and resting_orders) else 0
        creates_needed = len(desired) if (needs_refresh or not resting_orders) else 0
        will_act = needs_refresh

    recent_cancels = sum(1 for t_ev in cancel_timestamps if ts - t_ev < 60.0)
    recent_creates = sum(1 for t_ev in create_timestamps if ts - t_ev < 60.0)

    deferred = False
    if will_act:
        if (
            max_cancels_per_min is not None
            and cancels_needed > 0
            and recent_cancels + cancels_needed > max_cancels_per_min
        ):
            deferred = True
        if (
            max_creates_per_min is not None
            and creates_needed > 0
            and recent_creates + creates_needed > max_creates_per_min
        ):
            deferred = True

    if deferred:
        return QuotePlan(
            desired=desired,
            needs_refresh=False,
            cancel_resting=False,
            place_orders=(),
            deferred_by_rate_budget=True,
            cancels_needed=cancels_needed,
            creates_needed=creates_needed,
            cancel_sides=(),
            desired_bid_price=desired_bid_price,
            desired_ask_price=desired_ask_price,
            executable_bid_price=executable_bid_price,
            executable_ask_price=executable_ask_price,
        )

    return QuotePlan(
        desired=desired,
        needs_refresh=needs_refresh,
        cancel_resting=bool(cancel_sides),
        place_orders=place_orders,
        deferred_by_rate_budget=False,
        cancels_needed=cancels_needed,
        creates_needed=creates_needed,
        cancel_sides=cancel_sides,
        desired_bid_price=desired_bid_price,
        desired_ask_price=desired_ask_price,
        executable_bid_price=executable_bid_price,
        executable_ask_price=executable_ask_price,
    )


def infer_tick_s_from_snapshots(snapshots: list[MarketSnapshot], default: float = 1.0) -> float:
    """Infer a replay step from sparse market snapshots.

    Real fetched HL datasets are candle-based, not one-snapshot-per-second.
    Replaying them with a fixed 1s loop turns a 30-day dataset into millions of
    empty iterations, so the CSV runner uses the smallest positive snapshot gap
    as the backtest step.
    """
    positive_gaps = [
        right.ts - left.ts
        for left, right in zip(snapshots, snapshots[1:])
        if right.ts > left.ts
    ]
    return min(positive_gaps) if positive_gaps else default

class Backtest:
    """Event replay backtester for HL L2 + trades + funding.

    Uses the same mm_core.pnl.PnLLedger the live keeper uses, so a
    strategy's backtest numbers and its live numbers are never computed by
    two different pieces of math that can silently drift apart.
    """

    def __init__(
        self,
        config,
        start_equity: float = 1.0,
        decision_log_path: str | None = None,
        decision_interval_s: float | None = None,
        quote_refresh_s: float | None = None,
        flatten_at_end: bool = False,
        drop_every_second_fill: bool = False,
        max_creates_per_min: int | None = None,
        max_cancels_per_min: int | None = None,
        reflex_trigger: str | None = None,
        reflex_tau_s: float = 0.0,
        reflex_venue_cancel_delay_s: float = 0.0,
        clock_uncertainty_s: float = 0.0,
        strict_trade_through: bool = False,
        per_side_cancel: bool = False,
    ):
        if decision_interval_s is not None and decision_interval_s <= 0:
            raise ValueError("decision_interval_s must be positive")
        if quote_refresh_s is not None and quote_refresh_s <= 0:
            raise ValueError("quote_refresh_s must be positive")
        if max_creates_per_min is not None and max_creates_per_min <= 0:
            raise ValueError("max_creates_per_min must be positive")
        if max_cancels_per_min is not None and max_cancels_per_min <= 0:
            raise ValueError("max_cancels_per_min must be positive")
        if reflex_trigger not in (None, "mid_k1", "mid_k2", "touch"):
            raise ValueError("reflex_trigger must be None, mid_k1, mid_k2, or touch")
        if reflex_tau_s < 0 or reflex_venue_cancel_delay_s < 0:
            raise ValueError("reflex delays must be non-negative")
        if clock_uncertainty_s < 0:
            raise ValueError("clock_uncertainty_s must be non-negative")
        self.config = config
        self.start_equity = start_equity
        self._decision_interval_s = decision_interval_s
        self._quote_refresh_s = quote_refresh_s
        self._flatten_at_end = flatten_at_end
        self._drop_every_second_fill = bool(drop_every_second_fill)
        self._max_creates_per_min = max_creates_per_min
        self._max_cancels_per_min = max_cancels_per_min
        self._reflex_trigger = reflex_trigger
        self._reflex_tau_s = reflex_tau_s
        self._reflex_venue_cancel_delay_s = reflex_venue_cancel_delay_s
        self._clock_uncertainty_s = float(clock_uncertainty_s)
        self._strict_trade_through = bool(strict_trade_through)
        self._per_side_cancel = bool(per_side_cancel)
        self._eligible_maker_fill_count = 0
        self._ambiguous_cancel_races = 0
        self._proposed_quotes_total = 0
        self._proposed_quotes_within_depth = 0
        self._trades: list[Backtrade] = []
        self._funding_events: list = []
        self._snapshots: list[MarketSnapshot] = []
        self._books: list[BacktestBook] = []
        self._current_book: BacktestBook | None = None
        self._fills: list[BacktestFill] = []
        self._history: list = []
        self._equity = start_equity
        self._pnl = PnLLedger(venue=getattr(config, "exchange", "hyperliquid"), symbol=config.coin)
        self._inventory = PerpInventory(position=0.0, _caps=config.caps)
        self._mid_history: list[tuple] = []
        self._resting_orders: list[dict] = []
        self._venue_pending_cancels: list[dict] = []
        self._pending_position_delta = 0.0
        self._create_timestamps: list[float] = []
        self._cancel_timestamps: list[float] = []
        self._strategy = None
        self._decision_log = open(decision_log_path, "a") if decision_log_path else None

    def load_trades(self, trades: list[Backtrade]):
        self._trades = trades

    def load_funding(self, events: list):
        self._funding_events = events

    def set_strategy(self, strategy: Callable):
        self._strategy = strategy

    def add_snapshot(self, snapshot: MarketSnapshot):
        self._snapshots.append(snapshot)

    def add_book(self, book: BacktestBook):
        self._books.append(book)
        self.add_snapshot(MarketSnapshot(
            venue="hyperliquid",
            coin=self.config.coin,
            ts=book.rx_ts if book.rx_ts is not None else book.ts,
            mid=book.mid,
        ))

    def ingest_book(self, book: BacktestBook) -> None:
        """Feed a live/streamed order book snapshot into decision state."""
        self._current_book = book
        self.ingest_snapshot(MarketSnapshot(
            venue=getattr(self.config, "exchange", "hyperliquid"),
            coin=self.config.coin,
            ts=book.ts,
            mid=book.mid,
        ))

    def ingest_snapshot(self, snapshot: MarketSnapshot) -> None:
        """Feed a live/streamed mid snapshot into mid_history and markout."""
        self._mid_history.append((snapshot.ts, snapshot.mid))
        if len(self._mid_history) > MID_HISTORY_LEN * 2:
            self._mid_history = self._mid_history[-MID_HISTORY_LEN:]
        markout = getattr(self._strategy, "markout", None)
        if markout is not None:
            markout.on_mid(snapshot.ts, snapshot.mid)

    def ingest_fill(self, ts: float, side: str, price: float, size: float) -> None:
        """Feed an own fill ('buy' or 'sell') into markout tracking."""
        markout = getattr(self._strategy, "markout", None)
        if markout is not None:
            markout.on_fill(ts, side, price, size)

    def step_decision(
        self,
        ts: float,
        mid: float,
        *,
        position: float | None = None,
        equity: float | None = None,
        resting_orders: Sequence[Mapping[str, Any]] | None = None,
        last_quote_ts: float = -float("inf"),
        quote_refresh_s: float | None = None,
        create_timestamps: Sequence[float] | None = None,
        cancel_timestamps: Sequence[float] | None = None,
    ) -> DecisionStepResult:
        """Execute one strategy decision and order-plan step."""
        if position is not None:
            self._inventory.position = position
        if equity is not None:
            self._equity = equity
        if not self._strategy or len(self._mid_history) <= 2:
            return DecisionStepResult(intent=None, plan=None, decision=None, urgency=None)

        intent = self._strategy(
            self.config, self._inventory, self._equity, self._mid_history, ts, mid,
        )
        regime = getattr(self._strategy, "last_regime", None)
        risk = getattr(self._strategy, "risk", None)
        gate = getattr(risk, "last_regime_gate", None)
        decision = getattr(self._strategy, "last_decision", None)
        urgency = getattr(self._strategy, "last_urgency", None)
        reason = getattr(risk, "last_reason", None)
        plan: QuotePlan | None = None
        if intent and intent.quote:
            refresh_s = quote_refresh_s or self._quote_refresh_s or self._decision_interval_s or 1.0
            plan = plan_quote_orders(
                intent,
                self.config,
                mid=mid,
                ts=ts,
                last_market_ts=self._mid_history[-1][0],
                best_bid=self._current_book.bids[0][0] if self._current_book else None,
                best_ask=self._current_book.asks[0][0] if self._current_book else None,
                resting_orders=self._resting_orders if resting_orders is None else resting_orders,
                last_quote_ts=last_quote_ts,
                quote_refresh_s=refresh_s,
                max_creates_per_min=self._max_creates_per_min,
                max_cancels_per_min=self._max_cancels_per_min,
                create_timestamps=self._create_timestamps if create_timestamps is None else create_timestamps,
                cancel_timestamps=self._cancel_timestamps if cancel_timestamps is None else cancel_timestamps,
                fair_value=getattr(self._strategy, "last_fair_value", None),
                per_side_cancel=self._per_side_cancel,
            )
        return DecisionStepResult(
            intent=intent,
            plan=plan,
            decision=decision,
            urgency=urgency,
            regime=regime,
            regime_gate=gate,
            reason=reason,
        )

    def _visible_queue(self, side: str, price: float) -> float | None:
        if self._current_book is None:
            return None
        levels = self._current_book.bids if side == "bid" else self._current_book.asks
        if not levels:
            return None
        tolerance = max(abs(price) * 1e-12, 1e-12)
        if side == "bid":
            if price < levels[-1][0] - tolerance:
                return None
        else:
            if price > levels[-1][0] + tolerance:
                return None
        return sum(size for level_price, size in levels
                   if abs(level_price - price) <= tolerance)

    def _fill_rule(self, ts: float, trade: Backtrade) -> list[BacktestFill]:
        """A resting order fills when a trade prints through its price."""
        trade = dataclasses.replace(trade)  # never consume the input capture
        filled: list[BacktestFill] = []
        remaining_resting = []
        remaining_pending = []
        u = self._clock_uncertainty_s
        earliest_match = ts - u
        latest_match = ts + u
        filled_delta = 0.0

        def _process(order: dict, target: list[dict]) -> None:
            nonlocal filled_delta
            cancel_at = order.get("cancel_at", float("inf"))
            if cancel_at is None:
                cancel_at = float("inf")
            has_cancel = cancel_at != float("inf")
            if has_cancel:
                latest_removal = cancel_at + u
                earliest_removal = cancel_at - u
                slack_eps = max(abs(ts), abs(cancel_at), 1.0) * 1e-14
                slack = earliest_match - latest_removal
                if slack > slack_eps:
                    return
                is_ambiguous = latest_match >= earliest_removal - slack_eps
            else:
                is_ambiguous = False

            active_at = order.get("active_at", -float("inf"))
            if active_at is None:
                active_at = -float("inf")
            earliest_active = active_at - u if active_at != -float("inf") else -float("inf")
            if ts < earliest_active:
                target.append(order)
                return
            if trade.size <= 0:
                target.append(order)
                return
            is_ask_hit = trade.side == "buy" and order["side"] == "ask"
            is_bid_hit = trade.side == "sell" and order["side"] == "bid"
            tolerance = max(abs(order["price"]) * 1e-12, 1e-12)
            through = (
                (is_ask_hit and trade.price > order["price"] + tolerance)
                or (is_bid_hit and trade.price < order["price"] - tolerance)
            )
            at_price = (
                (is_ask_hit or is_bid_hit)
                and abs(trade.price - order["price"]) <= tolerance
            )
            if through:
                # A later print beyond our price proves our level was swept,
                # even if the exchange reports that worse-price match in a
                # separate trade record with a smaller size.
                fill_size = order["size"]
            elif at_price:
                queue_ahead = order.get("queue_ahead")
                if self._strict_trade_through or queue_ahead is None:
                    target.append(order)
                    return
                if queue_ahead > 0:
                    consumed = min(queue_ahead, trade.size)
                    order["queue_ahead"] -= consumed
                    trade.size -= consumed
                if trade.size <= 0:
                    target.append(order)
                    return
                fill_size = min(trade.size, order["size"])
            else:
                target.append(order)
                return

            if order.get("reduce_only"):
                venue_pos = self._pnl.position + self._pending_position_delta + filled_delta
                closeable = max(0, venue_pos if is_ask_hit else -venue_pos)
                fill_size = min(fill_size, closeable)
                if fill_size <= 0:
                    return

            if fill_size <= 0:
                target.append(order)
                return

            self._eligible_maker_fill_count += 1
            if self._drop_every_second_fill and self._eligible_maker_fill_count % 2 == 0:
                trade.size -= fill_size
                target.append(order)
                return

            if is_ambiguous:
                self._ambiguous_cancel_races += 1

            if is_ask_hit:
                filled.append(BacktestFill(side="ask", price=order["price"], size=fill_size))
                order["size"] -= fill_size
                trade.size -= fill_size
                filled_delta -= fill_size
                if order["size"] > 0:
                    target.append(order)
            elif is_bid_hit:
                filled.append(BacktestFill(side="bid", price=order["price"], size=fill_size))
                order["size"] -= fill_size
                trade.size -= fill_size
                filled_delta += fill_size
                if order["size"] > 0:
                    target.append(order)
            else:
                target.append(order)

        for order in self._resting_orders:
            _process(order, remaining_resting)
        for order in self._venue_pending_cancels:
            _process(order, remaining_pending)
        self._resting_orders = remaining_resting
        self._venue_pending_cancels = remaining_pending
        return filled

    async def run(self, duration_s: float = 3600.0, tick_s: float = 1.0):
        coin = self.config.coin
        gamma = self.config.gamma
        kappa = self.config.kappa

        sorted_books = sorted(
            self._books,
            key=lambda b: b.venue_ts if b.venue_ts is not None else b.ts,
        )
        book_venue_times = [b.venue_ts if b.venue_ts is not None else b.ts for b in sorted_books]
        book_venue_mids = [b.mid for b in sorted_books]

        def _venue_mid_at(venue_ts: float, fallback_mid: float) -> float:
            idx = bisect_right(book_venue_times, venue_ts)
            return book_venue_mids[idx - 1] if idx > 0 else fallback_mid

        # Separate local visibility timeline (books/snapshots at rx_ts) from
        # target venue match timeline (trades at venue_ts).
        events = sorted(
            [(b.rx_ts if b.rx_ts is not None else b.ts, 0, b) for b in self._books]
            + [(s.ts, 1, s) for s in self._snapshots]
            + [(r.venue_ts if r.venue_ts is not None else r.ts, 2, r) for r in self._trades]
            + [(r["ts"], 3, r) for r in self._funding_events],
            key=lambda item: (item[0], item[1]),
        )
        event_index = 0
        pending_fills: list[tuple[float, int, Fill, BacktestFill]] = []
        pending_seq = 0

        t0 = self._snapshots[0].ts if self._snapshots else time.time()
        t_end = t0 + duration_s
        if tick_s <= 0:
            raise ValueError("tick_s must be > 0")
        self._peak_equity = -float("inf")
        self._max_drawdown = 0.0
        self._peak_margin_fraction = 0.0
        self._eligible_maker_fill_count = 0
        self._ambiguous_cancel_races = 0
        self._proposed_quotes_total = 0
        self._proposed_quotes_within_depth = 0
        self._venue_pending_cancels = []
        self._pending_position_delta = 0.0
        decision_interval_s = self._decision_interval_s or tick_s
        quote_refresh_s = self._quote_refresh_s or decision_interval_s
        last_decision_ts = t0 - decision_interval_s
        last_quote_ts = -float("inf")

        def _sample_risk(sample_ts: float, sample_mid: float) -> None:
            if sample_mid <= 0:
                return
            self._pnl.mark(sample_ts, sample_mid)
            eq = self.start_equity + self._pnl.explain(sample_ts, sample_mid, include_events=False).total_pnl
            self._peak_equity = max(self._peak_equity, eq)
            if self._peak_equity > 0:
                self._max_drawdown = max(self._max_drawdown, (self._peak_equity - eq) / self._peak_equity)
            mf = (
                abs(self._pnl.position) * sample_mid / (self.config.leverage * eq)
                if eq > 0 else float("inf")
            )
            self._peak_margin_fraction = max(self._peak_margin_fraction, mf)

        def _apply_fill_notification(
            notify_ts: float,
            fill_obj: Fill,
            bt_fill: BacktestFill,
            current_mid: float,
            *,
            deferred: bool,
        ) -> None:
            if deferred:
                signed = fill_obj.size if fill_obj.side == "buy" else -fill_obj.size
                self._pending_position_delta -= signed
            self._fills.append(bt_fill)
            self._pnl.on_fill(fill_obj)
            markout = getattr(self._strategy, "markout", None)
            if markout is not None:
                markout.on_fill(fill_obj.ts, fill_obj.side, fill_obj.price, fill_obj.size)
            _sample_risk(notify_ts, current_mid)

        def _prune_orders(now: float) -> None:
            u = self._clock_uncertainty_s
            still_resting = []
            for o in self._resting_orders:
                cancel_at = o.get("cancel_at", float("inf"))
                if cancel_at is None or now < cancel_at:
                    still_resting.append(o)
                elif u > 0 and now <= cancel_at + 2.0 * u:
                    self._venue_pending_cancels.append(o)
            self._resting_orders = still_resting
            if self._venue_pending_cancels:
                self._venue_pending_cancels = [
                    o for o in self._venue_pending_cancels
                    if now <= o.get("cancel_at", float("inf")) + 2.0 * u
                ]

        def _drain_events_until(cutoff: float, current_mid: float) -> tuple[float, bool]:
            nonlocal event_index, pending_seq
            markout = getattr(self._strategy, "markout", None)
            drained = False
            while True:
                next_ev_ts = events[event_index][0] if event_index < len(events) else float("inf")
                next_fill_ts = pending_fills[0][0] if pending_fills else float("inf")
                if min(next_ev_ts, next_fill_ts) > cutoff:
                    break
                drained = True
                if next_fill_ts <= next_ev_ts:
                    notify_ts, _, fill_obj, bt_fill = heapq.heappop(pending_fills)
                    _apply_fill_notification(notify_ts, fill_obj, bt_fill, current_mid, deferred=True)
                    continue
                event_ts, kind, event = events[event_index]
                event_index += 1
                if kind == 0:
                    self._current_book = event
                    if self._reflex_trigger is not None:
                        for order in self._resting_orders:
                            if order.get("cancel_at") is not None:
                                continue
                            fired = False
                            if self._reflex_trigger.startswith("mid_k"):
                                placed_mid = order.get("placed_mid")
                                if placed_mid and placed_mid > 0:
                                    threshold_bps = float(self._reflex_trigger[-1])
                                    adverse = (placed_mid - event.mid if order["side"] == "bid"
                                               else event.mid - placed_mid)
                                    fired = adverse / placed_mid * 1e4 >= threshold_bps
                            else:
                                # Exposed at the top: no strictly better resting level on our side.
                                levels = event.bids if order["side"] == "bid" else event.asks
                                tol = max(abs(order["price"]) * 1e-12, 1e-12)
                                if not levels:
                                    fired = True
                                elif order["side"] == "bid":
                                    fired = levels[0][0] <= order["price"] + tol
                                else:
                                    fired = levels[0][0] >= order["price"] - tol
                            if fired:
                                order["cancel_at"] = event_ts + self._reflex_tau_s + self._reflex_venue_cancel_delay_s
                                self._cancel_timestamps.append(event_ts)
                elif kind == 1:
                    current_mid = event.mid
                    self._mid_history.append((event.ts, current_mid))
                    if markout is not None:
                        markout.on_mid(event.ts, current_mid)
                    _sample_risk(event.ts, current_mid)
                elif kind == 2:
                    trade_rx_ts = event.rx_ts if event.rx_ts is not None else event_ts
                    fill_mid = _venue_mid_at(event_ts, current_mid)
                    for fill in self._fill_rule(event_ts, event):
                        side = "sell" if fill.side == "ask" else "buy"
                        fee = fill.price * fill.size * self.config.maker_fee_bps / 1e4
                        fill_obj = Fill(
                            ts=event_ts, side=side, price=fill.price,
                            size=fill.size, fee=fee, mid_at_fill=fill_mid, label="maker",
                        )
                        if trade_rx_ts > event_ts:
                            signed = fill.size if side == "buy" else -fill.size
                            self._pending_position_delta += signed
                            heapq.heappush(pending_fills, (trade_rx_ts, pending_seq, fill_obj, fill))
                            pending_seq += 1
                        else:
                            _apply_fill_notification(event_ts, fill_obj, fill, current_mid, deferred=False)
                else:
                    self._pnl.on_funding(event_ts, event.get("rate", 0.0), current_mid)
                    _sample_risk(event_ts, current_mid)
            return current_mid, drained

        t = t0
        mid = self._mid_history[-1][1] if self._mid_history else 0.0
        while t < t_end:
            # Process snapshots up to t
            mid = self._mid_history[-1][1] if self._mid_history else mid
            mid, _ = _drain_events_until(t, mid)
            self._inventory.position = self._pnl.position
            _prune_orders(t)

            self._pnl.mark(t, mid)
            self._equity = self.start_equity + self._pnl.explain(t, mid, include_events=False).total_pnl

            # Strategy decision every tick: cancel/replace, never stack quotes
            if t - last_decision_ts >= decision_interval_s:
                last_decision_ts = t
                if self._strategy and len(self._mid_history) > 2:
                    step = self.step_decision(
                        t, mid, last_quote_ts=last_quote_ts, quote_refresh_s=quote_refresh_s,
                    )
                    intent = step.intent
                    regime = step.regime
                    gate = step.regime_gate
                    decision = step.decision
                    self._log_decision(BacktestDecisionRecord(
                        source="backtest",
                        ts=t,
                        mid=mid,
                        inventory=self._inventory.position,
                        equity=self._equity,
                        intent=intent,
                        decision=decision.value if decision else None,
                        urgency=step.urgency,
                        regime=(
                            f"hl={regime.half_life:.0f},h={regime.hurst:.2f}"
                            if regime else None
                        ),
                        regime_half_life=regime.half_life if regime else None,
                        regime_hurst=regime.hurst if regime else None,
                        regime_trending=regime.trending if regime else None,
                        regime_state=gate.state.value if gate else None,
                        regime_transition=gate.transition if gate else None,
                        regime_raw_open=gate.raw_open if gate else None,
                        regime_provisional=gate.provisional if gate else False,
                        regime_sample_count=regime.sample_count if regime else None,
                        regime_sample_interval_s=regime.sample_interval_s if regime else None,
                        regime_history_span_s=regime.history_span_s if regime else None,
                        desired_bid_price=step.plan.desired_bid_price if step.plan else None,
                        desired_ask_price=step.plan.desired_ask_price if step.plan else None,
                        executable_bid_price=step.plan.executable_bid_price if step.plan else None,
                        executable_ask_price=step.plan.executable_ask_price if step.plan else None,
                    ))
                    if step.plan is not None:
                        plan = step.plan
                        if self._per_side_cancel:
                            cancel_sides = (
                                set(plan.cancel_sides)
                                if plan.cancel_sides
                                else ({"bid", "ask"} if plan.cancel_resting else set())
                            )
                            if cancel_sides:
                                for order in self._resting_orders:
                                    if order["side"] in cancel_sides and order.get("cancel_at") is None:
                                        order["cancel_at"] = t + self.config.cancel_latency_s
                                        self._cancel_timestamps.append(t)
                                _prune_orders(t)
                            if not plan.deferred_by_rate_budget:
                                resting_sides = {o["side"] for o in self._resting_orders}
                                to_place = [p for p in plan.desired if p.side not in resting_sides]
                                if to_place:
                                    last_quote_ts = t
                                    for planned in to_place:
                                        self._create_timestamps.append(t)
                                        queue_ahead = self._visible_queue(planned.side, planned.price)
                                        self._proposed_quotes_total += 1
                                        if queue_ahead is not None:
                                            self._proposed_quotes_within_depth += 1
                                        self._resting_orders.append(
                                            {
                                                "side": planned.side,
                                                "price": planned.price,
                                                "size": planned.size,
                                                "queue_ahead": queue_ahead,
                                                "placed_at": t,
                                                "active_at": t + self.config.place_latency_s,
                                                "placed_mid": mid,
                                                "reduce_only": planned.reduce_only,
                                            }
                                        )
                        else:
                            if plan.cancel_resting:
                                for order in self._resting_orders:
                                    if order.get("cancel_at") is None:
                                        order["cancel_at"] = t + self.config.cancel_latency_s
                                        self._cancel_timestamps.append(t)
                                _prune_orders(t)
                            if not self._resting_orders and not plan.deferred_by_rate_budget:
                                last_quote_ts = t
                                for planned in plan.desired:
                                    self._create_timestamps.append(t)
                                    queue_ahead = self._visible_queue(planned.side, planned.price)
                                    self._proposed_quotes_total += 1
                                    if queue_ahead is not None:
                                        self._proposed_quotes_within_depth += 1
                                    self._resting_orders.append(
                                        {
                                            "side": planned.side,
                                            "price": planned.price,
                                            "size": planned.size,
                                            "queue_ahead": queue_ahead,
                                            "placed_at": t,
                                            "active_at": t + self.config.place_latency_s,
                                            "placed_mid": mid,
                                            "reduce_only": planned.reduce_only,
                                        }
                                    )
                    elif intent:
                        for order in self._resting_orders:
                            if order.get("cancel_at") is None:
                                order["cancel_at"] = t + self.config.cancel_latency_s
                                self._cancel_timestamps.append(t)
                        _prune_orders(t)
                        if not self._resting_orders:
                            self._execute_close(t, mid, intent)

            self._pnl.mark(t, mid)
            self._equity = self.start_equity + self._pnl.explain(t, mid, include_events=False).total_pnl
            self._history.append({
                "ts": t, "mid": mid, "equity": self._equity,
                "position": self._inventory.position,
            })
            t += tick_s

        # Drain any remaining events in the final partial tick through t_end (inclusive)
        # without making another quoting decision.
        mid, drained_tail = _drain_events_until(t_end, mid)
        flushed_pending = False
        while pending_fills:
            notify_ts, _, fill_obj, bt_fill = heapq.heappop(pending_fills)
            _apply_fill_notification(notify_ts, fill_obj, bt_fill, mid, deferred=True)
            flushed_pending = True
        if drained_tail or flushed_pending:
            self._inventory.position = self._pnl.position
            _prune_orders(t_end)
            self._pnl.mark(t_end, mid)
            self._equity = self.start_equity + self._pnl.explain(t_end, mid, include_events=False).total_pnl
            self._history.append({
                "ts": t_end, "mid": mid, "equity": self._equity,
                "position": self._inventory.position,
            })

        if self._flatten_at_end and self._history:
            # Terminal liquidation cost, not an extra simulated trading period.
            self._resting_orders = []
            self._venue_pending_cancels = []
            self._execute_close(t, mid, ExecIntent(venue=self.config.exchange,
                                coin=coin, target_inventory=0.0, urgency="terminal"))
            self._pnl.mark(t, mid)
            self._equity = self.start_equity + self._pnl.explain(t, mid, include_events=False).total_pnl
            self._history.append(dict(ts=t, mid=mid, equity=self._equity, position=self._inventory.position))
        if self._decision_log is not None:
            self._decision_log.close()
            self._decision_log = None

        return self._history

    def _execute_close(self, t: float, mid: float, intent: ExecIntent) -> None:
        """Charge touch crossing, taker fee and configured additional slippage.

        ponytail: no full depth/market-impact model; micro-size replay only.
        """
        gap = intent.target_inventory - self._inventory.position
        if abs(gap) < 1e-12 or mid <= 0:
            return
        side = "buy" if gap > 0 else "sell"
        touch = mid if self._current_book is None else (
            self._current_book.asks[0][0] if gap > 0 else self._current_book.bids[0][0])
        price = touch * (1 + (1 if gap > 0 else -1) * self.config.close_slippage_bps / 1e4)
        fee = price * abs(gap) * self.config.taker_fee_bps / 1e4
        self._pnl.on_fill(Fill(ts=t, side=side, price=price, size=abs(gap), fee=fee,
                               mid_at_fill=mid, label=intent.urgency))
        self._inventory.position = self._pnl.position

    def _log_decision(self, record: BacktestDecisionRecord) -> None:
        if self._decision_log is None:
            return
        self._decision_log.write(json.dumps(dataclasses.asdict(record)) + "\n")
        self._decision_log.flush()

    def pnl_explain(self):
        """Full PnL breakdown (spread capture, markout, funding, fees) as
        of the last processed tick, with every fill/funding event."""
        return self._pnl.explain()

    def metrics(self) -> dict:
        """Summary stats for the rollout gates.

        ponytail: net edge + max DD + fill count only; markout ratio (beyond
        the ledger's own markout_pnl) and a liquidation model come with the
        real HL data fetcher.
        """
        breakdown = self._pnl.explain()
        gross = breakdown.gross_traded_notional
        final_equity = self._history[-1]["equity"] if self._history else self.start_equity
        net_pnl = final_equity - self.start_equity
        net_edge_bps = (net_pnl / gross) * 1e4 if gross else 0.0

        peak, max_dd = -float("inf"), 0.0
        for h in self._history:
            peak = max(peak, h["equity"])
            if peak > 0:
                max_dd = max(max_dd, (peak - h["equity"]) / peak)
        max_dd = max(max_dd, getattr(self, "_max_drawdown", 0.0))

        adverse_markout = max(-breakdown.markout_pnl, 0.0)
        captured_spread = max(breakdown.spread_capture, 0.0)
        markout_ratio = (
            adverse_markout / captured_spread
            if captured_spread else (float("inf") if adverse_markout else 0.0)
        )

        return {
            "final_equity": final_equity,
            "net_pnl": net_pnl,
            "net_edge_bps": net_edge_bps,
            "max_drawdown": max_dd,
            "n_fills": len(self._fills),
            "gross_notional": gross,
            "spread_capture": breakdown.spread_capture,
            "markout_pnl": breakdown.markout_pnl,
            "markout_ratio": markout_ratio,
            "funding_pnl": breakdown.funding_pnl,
            "fee_pnl": breakdown.fee_pnl,
            "proposed_quotes_total": self._proposed_quotes_total,
            "proposed_quotes_within_depth": self._proposed_quotes_within_depth,
            "depth_coverage_ratio": (
                self._proposed_quotes_within_depth / self._proposed_quotes_total
                if self._proposed_quotes_total > 0 else None
            ),
            "ambiguous_cancel_races": self._ambiguous_cancel_races,
            "liquidations": None,  # not modelled; never claim zero observed liquidations
            "max_initial_margin_fraction": max(
                max((abs(h["position"]) * h["mid"] /
                    (self.config.leverage * h["equity"]) if h["equity"] > 0 else float("inf")
                    for h in self._history), default=0.0),
                getattr(self, "_peak_margin_fraction", 0.0),
            ),
        }

    def gate_report(self) -> dict:
        """Pass/fail against the rollout gates before any live order."""
        m = self.metrics()
        checks = {
            "net_edge_bps": (m["net_edge_bps"] > GATE_MIN_NET_EDGE_BPS, m["net_edge_bps"], GATE_MIN_NET_EDGE_BPS),
            "markout_ratio": (m["markout_ratio"] < GATE_MAX_MARKOUT_RATIO, m["markout_ratio"], GATE_MAX_MARKOUT_RATIO),
            "max_drawdown": (m["max_drawdown"] < GATE_MAX_DRAWDOWN, m["max_drawdown"], GATE_MAX_DRAWDOWN),
            "initial_margin": (m["max_initial_margin_fraction"] < .5, m["max_initial_margin_fraction"], .5),
        }
        return {
            "passed": all(passed for passed, _, _ in checks.values()),
            "checks": {name: {"passed": passed, "value": value, "threshold": threshold}
                       for name, (passed, value, threshold) in checks.items()},
        }

@dataclass
class Strategy:
    """The live keeper's decision path: regime -> RiskPolicy -> build_intent.
    Same window, same policy, same actuation as perp_bot.keeper.Keeper."""
    config: Any = None
    risk: RiskPolicy | None = None
    markout: MarkoutTracker = field(
        default_factory=lambda: MarkoutTracker(horizons=(10.0, 30.0, 60.0)))
    pause_predicate: Callable[[float, float, list, object], bool] | None = None
    last_regime: object | None = field(default=None, init=False)
    last_decision: Decision | None = field(default=None, init=False)
    last_urgency: str | None = field(default=None, init=False)
    last_fair_value: float | None = field(default=None, init=False)

    def __post_init__(self):
        if self.risk is None and self.config is not None:
            self.risk = RiskPolicy(cfg=self.config.risk)

    def __call__(self, config, inventory, equity, mid_history, ts, mid):
        if not mid_history or len(mid_history) < 2:
            return None
        history = list(mid_history[-MID_HISTORY_LEN:])
        regime = evaluate_regime(history)
        decision, urgency = self.risk.evaluate(
            ts=ts, mid=mid, equity=equity, inventory=inventory,
            regime=regime,
            avg_markout_bps=self.markout.avg_markout_bps(30.0),
            target_inventory=config.target_inventory,
            # initial-margin proxy: replay is never less cautious than live (no liquidation model)
            margin_available=initial_margin_available(
                equity=equity, position=inventory.position, mid=mid, leverage=config.leverage),
        )
        self.last_regime = regime
        self.last_decision = decision
        if (
            decision in {Decision.QUOTE, Decision.WIDEN}
            and self.pause_predicate is not None
            and self.pause_predicate(ts, mid, history, regime)
        ):
            self.last_urgency = "normal"
            return build_pause_hold_intent(config, inventory.position, urgency="normal")
        self.last_urgency = urgency
        return build_intent(
            config, decision, urgency, mid, inventory.position,
            history, inventory.caps().max_position,
            fair_value=self.last_fair_value,
        )

@dataclass
class BaselineStrategy:
    """Symmetric fixed-spread grid — the rollout baseline the AS strategy must
    beat. Centers on mid, ignores inventory/regime entirely."""
    spread_bps: float = 50.0
    size_frac: float = 0.1
    config: Any = None

    def __call__(self, config, inventory, equity, mid_history, ts, mid):
        if not mid_history:
            return None
        half = mid * (self.spread_bps / 2.0) / 1e4
        size = config.caps.max_position * self.size_frac
        return ExecIntent(
            venue=config.exchange, coin=config.coin,
            target_inventory=inventory.position,
            quote=QuoteSpec(
                bid_price=mid - half, ask_price=mid + half,
                bid_size=size, ask_size=size,
            ),
        )
