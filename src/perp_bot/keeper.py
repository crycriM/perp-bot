import asyncio
import dataclasses
import json
import logging
import math
import time
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Callable

from mm_core.contracts import ExecIntent, MarketSnapshot, QuoteSpec
from mm_core.inventory import PerpInventory
from mm_core.markout import MarkoutTracker
from mm_core.pnl import Fill, PnLLedger
from mm_core.risk_policy import Decision, RiskPolicy, URGENCY
from mm_core.regime import evaluate_regime
from mm_core.as_core import gueant_quote_prices, glft_quote_prices
from mm_core.vol import VOLATILITY_MODELS

from perp_bot.config import PerpPairConfig
from perp_bot.margin_health import fail_closed_margin_available
from perp_bot.opms_client import OpmsClient, OpmsIntentRejectedError, OpmsUnreconciledError

logger = logging.getLogger(__name__)

MID_HISTORY_LEN = 200  # regime/vol window; the backtest slices to the same length
MAX_TICK_ERRORS = 5  # consecutive failed ticks before resting quotes are pulled
# Venue poll interval (~15 s) + fill-lag bound (30 s): reconciles older than this
# cannot represent an in-flight fill still lagging behind a position snapshot.
RECONCILE_WATERMARK_TTL_S = 45.0
FAILED_EMERGENCY_RETRY_INITIAL_S = 30.0
FAILED_EMERGENCY_RETRY_MAX_S = 300.0


def _is_untradeable_minimum_failure(response: object) -> bool:
    """Recognize explicit base/lot-size failures; price-dependent notional stays retryable."""
    if not isinstance(response, dict):
        return False
    reason = str(response.get("error_message") or response.get("message") or "").lower()
    return (
        "min_base_amount" in reason
        or "min_size" in reason
        or "below min size" in reason
        or ("below minimum" in reason and "size" in reason)
    )


def _quote_price(
    price: float, size: float, tick: float | None, *, round_up: bool,
) -> float | None:
    if size <= 0 or not math.isfinite(price) or price <= 0:
        return None
    if tick is not None:
        units = price / tick
        price = (math.ceil(units - 1e-12) if round_up
                 else math.floor(units + 1e-12)) * tick
    return price if price > 0 else None

@dataclass
class DecisionRecord:
    source: str
    ts: float
    mid: float
    regime: str
    decision: str
    urgency: str
    inventory: float
    equity: float
    margin_available: float
    total_pnl: float
    intent_sent: bool
    intent: ExecIntent | None
    regime_state: str = "unknown"
    regime_transition: str | None = None
    regime_raw_open: bool | None = None
    regime_provisional: bool = False
    regime_half_life: float | None = None
    regime_hurst: float | None = None
    regime_trending: bool | None = None
    regime_sample_count: int | None = None
    regime_sample_interval_s: float | None = None
    regime_history_span_s: float | None = None

class Keeper:
    """Keeper loop: ingest, evaluate, actuate via intents."""

    def __init__(
        self,
        client: OpmsClient,
        config: PerpPairConfig,
        tick_s: float = 1.0,
        decision_log_path: str | None = None,
        shadow_mode: bool = False,
    ):
        self.client = client
        self.config = config
        self.tick_s = tick_s
        self.shadow_mode = shadow_mode
        if not shadow_mode and config.max_market_data_age_s is None:
            raise ValueError("max_market_data_age_s is required for a live Keeper")
        self._risk = RiskPolicy(cfg=config.risk)
        self.intent_transform: Callable[[Decision, ExecIntent | None, float, float], ExecIntent | None] | None = None
        self._markout = MarkoutTracker(horizons=(10.0, 30.0, 60.0))
        self._pnl = PnLLedger(venue=config.exchange, symbol=config.coin)
        self._seen_fill_ids: set[str] = set()
        self._recorded_fills: list[Fill] = []
        self._reconcile_offset: float = 0.0
        self._reconcile_offsets: list[tuple[float, float, float, int, bool]] = []
        self._reconcile_receipts: list[tuple[float, float, bool]] = []
        self._fill_sequence = 0
        self._position_snapshot_seen = False
        self._reconcile_observer = None
        self._inventory = PerpInventory(position=0.0, _caps=config.caps)
        self._equity = 0.0
        self._seen_positive_equity = False
        self._margin_available: float | None = None
        self._mid_history: deque = deque(maxlen=MID_HISTORY_LEN)
        self._running = False
        self.halted: bool = False
        self.halt_reason: str | None = None
        self._last_funding_ts: float | None = None
        self._last_md_rx = time.monotonic()  # local receipt time of the last usable snapshot
        self._tick_errors = 0
        self._last_decision: Decision | None = None
        self._execution_intent_signature: tuple | None = None
        self._execution_intent_id: str | None = None
        self._failed_emergency_signature: tuple | None = None
        self._failed_emergency_retry_at: float | None = None
        self._failed_emergency_retry_delay_s = 0.0
        self._untradeable_emergency_signature: tuple | None = None
        # JSON-lines decision record — the shadow-mode artifact
        self._decision_log = open(decision_log_path, "a") if decision_log_path else None

    async def _on_snapshot(self, data):
        ts = data.get("ts", time.time())
        mid = data.get("mid")
        if not (isinstance(mid, (int, float)) and math.isfinite(mid) and mid > 0):
            logger.warning(f"Dropping snapshot with unusable mid={mid!r}")
            return
        self._last_md_rx = time.monotonic()
        self._mid_history.append((ts, mid))
        self._markout.on_mid(ts, mid)
        self._pnl.mark(ts, mid)
        rate = data.get("funding_rate")
        if rate is not None:
            self._accrue_funding(ts, rate, mid)

    def _accrue_funding(self, ts: float, rate: float, mid: float) -> None:
        """Funding is a continuously-quoted rate paid once per interval —
        accrue it pro-rata over elapsed time rather than applying the full
        rate on every tick (which would massively overcount)."""
        if self._last_funding_ts is not None:
            dt = ts - self._last_funding_ts
            fraction = dt / self.config.funding_interval_s
            self._pnl.on_funding(ts, rate, mid, dt=fraction)
        self._last_funding_ts = ts

    def _rebuild_pnl_ledger(self) -> None:
        """Rebuild fill attribution while retaining already-accrued cash events."""
        fresh = PnLLedger(venue=self.config.exchange, symbol=self.config.coin)
        fills = list(self._recorded_fills)
        fills.extend(
            Fill(ts=ts, side="buy" if signed > 0 else "sell", price=mid,
                 size=abs(signed), mid_at_fill=mid,
                 label="adoption" if baseline else "reconcile")
            for ts, mid, signed, _, baseline in self._reconcile_offsets
            if abs(signed) >= 1e-12
        )
        for fill in sorted(fills, key=lambda item: item.ts):
            replay = Fill(ts=fill.ts, side=fill.side, price=fill.price, size=fill.size,
                          mid_at_fill=fill.mid_at_fill, label=fill.label)
            fresh.on_fill(replay)
            fresh.fills[-1].fee = fill.fee
        # Cash events already reflect the position observed at each snapshot.
        # Reuse their history and totals; fill fees are represented by fills above.
        fresh.cash_flows = self._pnl.cash_flows
        fresh._cash_totals.update(self._pnl._cash_totals)
        if self._mid_history:
            ts, mid = self._mid_history[-1]
            fresh.mark(ts, mid)
        self._pnl = fresh

    async def _on_fill(self, data):
        ts = data.get("ts", time.time())
        side = data.get("side")
        price = data.get("price")
        size = data.get("size")
        fee = data.get("fee")
        fee = 0.0 if fee is None else fee
        # Position is re-read from OPMS every tick, so dropping a bad fill is safe;
        # guessing its side/price/size is not.
        if (side not in ("buy", "sell")
                or not all(isinstance(x, (int, float)) and math.isfinite(x) for x in (price, size, fee))
                or price <= 0 or size <= 0):
            logger.error(f"Dropping malformed fill: {data!r}")
            return
        fill_id = data.get("fill_id") or data.get("trade_id") or data.get("id")
        if fill_id is not None:
            key = str(fill_id)
            if key in self._seen_fill_ids:
                logger.debug(f"Ignoring duplicate fill {key}")
                return
            self._seen_fill_ids.add(key)

        self._fill_sequence += 1

        mid_at_fill = self._mid_history[-1][1] if self._mid_history else price
        self._markout.on_fill(ts, side, price, size)
        fill_obj = Fill(ts=ts, side=side, price=price, size=size,
                        fee=fee, mid_at_fill=mid_at_fill)
        self._recorded_fills.append(fill_obj)
        delta = size if side == "buy" else -size
        # A reconciliation later than the fill timestamp can represent a snapshot
        # that won the race. Older/equal startup adoption or an expired reconcile
        # watermark is not a pending fill.
        now_mono = time.monotonic()
        now_wall = time.time()
        latest_snap_ts = self._mid_history[-1][0] if self._mid_history else None
        remaining = delta
        absorbed = 0.0
        reconciles = []
        receipts = []
        for entry, receipt in zip(self._reconcile_offsets, self._reconcile_receipts):
            reconcile_ts, reconcile_mid, signed, reconcile_sequence, baseline = entry
            receipt_mono, receipt_wall, expired = receipt
            is_expired = (
                expired
                or (now_mono - receipt_mono) > RECONCILE_WATERMARK_TTL_S
                or (now_wall - receipt_wall) > RECONCILE_WATERMARK_TTL_S
                or (latest_snap_ts is not None
                    and (latest_snap_ts - reconcile_ts) > RECONCILE_WATERMARK_TTL_S)
            )
            if (not baseline and not is_expired and reconcile_sequence < self._fill_sequence
                    and (remaining * signed > 0) and abs(remaining) > 1e-12):
                amount = min(abs(remaining), abs(signed))
                applied = amount if signed > 0 else -amount
                signed -= applied
                remaining -= applied
                absorbed += applied
            if abs(signed) >= 1e-12:
                reconciles.append((reconcile_ts, reconcile_mid, signed,
                                   reconcile_sequence, baseline))
                receipts.append((receipt_mono, receipt_wall, is_expired))
        self._reconcile_offsets = reconciles
        self._reconcile_receipts = receipts
        self._reconcile_offset = sum(signed for _, _, signed, _, _ in reconciles)
        if abs(absorbed) >= 1e-12:
            self._inventory.position += (delta - absorbed)
            self._rebuild_pnl_ledger()
            if fee:
                self._pnl.on_cash_flow("fee", ts, -fee, label="fee")
        else:
            self._pnl.on_fill(fill_obj)
            # Keep fills reflected between ticks; OPMS resnapshot remains authoritative,
            # while the HB controller uses this as its last-known fallback on errors.
            self._inventory.position += delta
        logger.info(f"Fill: {side} {size} @ {price}, pos={self._inventory.position}")

    async def _on_error(self, error):
        logger.error(f"OPMS error: {error}")
        try:
            positions = await self.client.resnapshot_positions()
        except Exception as e:
            # Best-effort reconciliation: the server may still be down right
            # after a disconnect. This is called from inside OpmsClient's own
            # except block with no protection there, so letting this raise
            # kills the WS loop's task outright — no further reconnect
            # attempts ever happen. Skip and let the next reconnect retry.
            logger.warning(f"Resnapshot after error failed, will retry on next reconnect: {e}")
            return
        self._apply_positions(positions)

    def _apply_positions(self, positions: dict) -> None:
        """Reconcile local inventory with the authoritative OPMS snapshot."""
        pos = positions.get(self.config.coin) if positions else None
        if pos is not None:
            if abs(pos.position - self._inventory.position) >= 1e-12:
                logger.warning(
                    f"Inventory drift: local={self._inventory.position} "
                    f"opms={pos.position} — adopting OPMS value"
                )
            self._reconcile_pnl_position(pos.position)
            self._inventory.position = pos.position
            self._equity = pos.equity
            self._margin_available = pos.margin_available

    def _reconcile_pnl_position(self, opms_position: float) -> None:
        """A missed fill (dropped websocket message, restart) leaves the
        ledger's own position tracker out of sync with OPMS truth. Rather
        than let every PnL figure silently drift, inject a synthetic
        reconciling fill sized to close the gap, priced at the last known
        mid — an honest "we don't know what we actually paid" assumption
        that carries zero spread/markout impact of its own."""
        baseline = not self._position_snapshot_seen and not self._recorded_fills
        self._position_snapshot_seen = True
        gap = opms_position - self._pnl.position
        if abs(gap) < 1e-12 or not self._mid_history:
            return
        ts, mid = self._mid_history[-1]
        logger.warning(f"PnL ledger position drift: local={self._pnl.position} "
                        f"opms={opms_position} — reconciling {gap:+.6f} at mid={mid}")
        side = "buy" if gap > 0 else "sell"
        self._reconcile_offset += gap
        self._reconcile_offsets.append((ts, mid, gap, self._fill_sequence, baseline))
        self._reconcile_receipts.append((time.monotonic(), time.time(), False))
        reconcile_fill = Fill(
            ts=ts, side=side, price=mid, size=abs(gap), mid_at_fill=mid,
            label="adoption" if baseline else "reconcile",
        )
        self._pnl.on_fill(reconcile_fill)
        observer = self._reconcile_observer
        if observer is not None:
            observer.note_position_reconcile(reconcile_fill, startup=baseline)

    async def start(self):
        coin = self.config.coin
        client = self.client
        client.on_snapshot(self._on_snapshot)
        client.on_fill(self._on_fill)
        client.on_error(self._on_error)
        await client.start()
        self._running = True
        while self._running:
            await self._tick()
            if not self._running:
                break
            await asyncio.sleep(self.tick_s)

    async def stop(self):
        self._running = False
        await self.client.stop()
        if self._decision_log is not None:
            self._decision_log.close()
            self._decision_log = None

    def pnl_explain(self):
        """Full PnL breakdown as of the last snapshot mid, with every
        fill/funding event that produced it."""
        return self._pnl.explain()

    async def _tick(self):
        coin = self.config.coin
        try:
            if not self._mid_history:
                return

            positions = await self.client.get_positions()
            self._apply_positions(positions)
            if not positions or positions.get(coin) is None:
                raise RuntimeError(
                    f"Missing authoritative OPMS position snapshot for {coin}"
                )

            # Read latest market snapshot and its receipt timestamp coherently
            # *after* REST awaits so price and freshness provenance match.
            ts, mid = self._mid_history[-1]
            md_rx = self._last_md_rx

            prices = [p for _, p in self._mid_history]
            regime = evaluate_regime(list(self._mid_history))

            avg_markout = self._markout.avg_markout_bps(30.0)
            if math.isfinite(self._equity) and self._equity > 0:
                self._seen_positive_equity = True
            startup_equity_stop = (
                (not math.isfinite(self._equity) or self._equity <= 0)
                and not self._seen_positive_equity
            )
            if startup_equity_stop:
                decision = Decision.STOP_QUOTING
                urgency = URGENCY[Decision.STOP_QUOTING]
                gate = self._risk.last_regime_gate
                reason = f"non-positive startup equity {self._equity}"
            else:
                decision, urgency = self._risk.evaluate(
                    ts=ts, mid=mid, equity=self._equity,
                    inventory=self._inventory, regime=regime,
                    avg_markout_bps=avg_markout,
                    target_inventory=self.config.target_inventory,
                    margin_available=self._margin_available,
                )
                gate = self._risk.last_regime_gate
                reason = self._risk.last_reason

            # Same gate as the backtest/HB controller: quotes priced off a stale mid are
            # free options for the market. Cancel-only (target = current, no flatten).
            stale_s = time.monotonic() - md_rx
            source_age_s = (time.time() - ts) if ts > 1_000_000_000 else 0.0
            effective_age_s = max(stale_s, source_age_s)
            max_age = self.config.max_market_data_age_s
            stale = (max_age is not None and effective_age_s > max_age
                     and decision in (Decision.QUOTE, Decision.WIDEN))
            if stale:
                decision, urgency = Decision.STOP_QUOTING, URGENCY[Decision.STOP_QUOTING]
                reason = f"stale market data {effective_age_s:.1f}s > {max_age}s"

            intent = self._actuate(decision, urgency, ts, mid, regime)
            if (stale or startup_equity_stop) and intent is not None:
                intent = dataclasses.replace(intent, target_inventory=self._inventory.position)
            if self.intent_transform is not None:
                intent = self.intent_transform(decision, intent, self._inventory.position, mid)
            failed_emergency_signature = None
            suppress_failed_emergency = False
            if intent is not None and intent.quote is None:
                signature = (decision, intent.target_inventory, intent.urgency, intent.strategy_hint)
                failed_emergency_signature = (
                    signature + (self._inventory.position,)
                    if intent.urgency == "emergency" else None
                )
                suppress_failed_emergency = (
                    failed_emergency_signature is not None
                    and (
                        failed_emergency_signature == self._untradeable_emergency_signature
                        or failed_emergency_signature == self._failed_emergency_signature
                        and self._failed_emergency_retry_at is not None
                        and time.monotonic() < self._failed_emergency_retry_at
                    )
                )
                if (failed_emergency_signature is not None
                        and failed_emergency_signature != self._failed_emergency_signature):
                    self._failed_emergency_signature = None
                    self._failed_emergency_retry_at = None
                    self._failed_emergency_retry_delay_s = 0.0
                if (self._untradeable_emergency_signature is not None
                        and failed_emergency_signature != self._untradeable_emergency_signature):
                    self._untradeable_emergency_signature = None
                if signature != self._execution_intent_signature or (
                        self._execution_intent_id is None and not suppress_failed_emergency):
                    self._execution_intent_signature = signature
                    self._execution_intent_id = f"keeper:{coin}:{uuid.uuid4().hex[:12]}"
                intent = dataclasses.replace(intent, client_id=self._execution_intent_id)
            else:
                self._execution_intent_signature = None
                self._execution_intent_id = None
                self._failed_emergency_signature = None
                self._failed_emergency_retry_at = None
                self._failed_emergency_retry_delay_s = 0.0
                self._untradeable_emergency_signature = None
            intent_sent = False
            if intent:
                if self.shadow_mode:
                    logger.info("Shadow mode: logging intent without sending to OPMS")
                elif not suppress_failed_emergency:
                    response = await self.client.send_intent(intent)
                    intent_sent = True
                    if (isinstance(response, dict) and response.get("status") == "failed"
                            and failed_emergency_signature is not None):
                        if _is_untradeable_minimum_failure(response):
                            self._untradeable_emergency_signature = failed_emergency_signature
                            self._failed_emergency_signature = None
                            self._failed_emergency_retry_at = None
                            self._failed_emergency_retry_delay_s = 0.0
                        else:
                            if self._failed_emergency_signature == failed_emergency_signature:
                                delay = min(
                                    max(self._failed_emergency_retry_delay_s,
                                        FAILED_EMERGENCY_RETRY_INITIAL_S) * 2,
                                    FAILED_EMERGENCY_RETRY_MAX_S,
                                )
                            else:
                                delay = FAILED_EMERGENCY_RETRY_INITIAL_S
                            self._failed_emergency_signature = failed_emergency_signature
                            self._failed_emergency_retry_delay_s = delay
                            self._failed_emergency_retry_at = time.monotonic() + delay
                    elif (failed_emergency_signature is not None
                          and failed_emergency_signature in {
                              self._failed_emergency_signature,
                              self._untradeable_emergency_signature,
                          }):
                        self._failed_emergency_signature = None
                        self._failed_emergency_retry_at = None
                        self._failed_emergency_retry_delay_s = 0.0
                        self._untradeable_emergency_signature = None
                    if (isinstance(response, dict)
                            and response.get("status") in {"completed", "failed", "cancelled"}):
                        self._execution_intent_id = None

            total_pnl = self._pnl.explain(ts, mid, include_events=False).total_pnl
            record = DecisionRecord(
                source="shadow" if self.shadow_mode else "live",
                ts=ts, mid=mid,
                regime=f"hl={regime.half_life:.0f},h={regime.hurst:.2f}",
                decision=decision.value, urgency=urgency,
                inventory=self._inventory.position,
                equity=self._equity,
                margin_available=self._margin_available,
                total_pnl=total_pnl,
                intent_sent=intent_sent,
                intent=intent,
                regime_state=gate.state.value if gate else "unknown",
                regime_transition=gate.transition if gate else None,
                regime_raw_open=gate.raw_open if gate else None,
                regime_provisional=gate.provisional if gate else False,
                regime_half_life=regime.half_life,
                regime_hurst=regime.hurst,
                regime_trending=regime.trending,
                regime_sample_count=regime.sample_count,
                regime_sample_interval_s=regime.sample_interval_s,
                regime_history_span_s=regime.history_span_s,
            )
            self._log_decision(record)
            # Decision changes are the audit trail: log them in full. Steady ticks stay at DEBUG
            # (the JSONL decision log already has every one).
            changed = decision is not self._last_decision
            self._last_decision = decision
            logger.log(
                logging.WARNING if changed and decision is not Decision.QUOTE else
                logging.INFO if changed else logging.DEBUG,
                f"tick t={ts:.0f} mid={mid:.2f} dec={decision.value} urg={urgency} "
                f"reason=[{reason}] inv={self._inventory.position:.4g} eq={self._equity:.2f} "
                f"margin={self._margin_available} regime={record.regime}/{record.regime_state}"
                f"{' (changed)' if changed else ''}"
            )
            self._tick_errors = 0
        except (OpmsUnreconciledError, OpmsIntentRejectedError) as exc:
            logger.critical(f"OPMS fatal intent error — halting keeper: {exc}")
            self.halted = True
            self.halt_reason = str(exc)
            self._running = False
            if not isinstance(exc, OpmsUnreconciledError):
                await self._pull_quotes()
        except Exception:
            self._tick_errors += 1
            logger.exception(f"Tick error ({self._tick_errors} consecutive)")
            if self._tick_errors % MAX_TICK_ERRORS == 0:
                await self._pull_quotes()

    async def _pull_quotes(self) -> None:
        """Best-effort cancel-only intent: a tick that keeps failing must not leave quotes
        resting at prices nobody is updating any more."""
        logger.critical(f"{MAX_TICK_ERRORS} consecutive tick errors — pulling resting quotes")
        cfg, pos = self.config, self._inventory.position
        if self.shadow_mode:
            return
        try:
            await self.client.send_intent(ExecIntent(
                venue=cfg.exchange, coin=cfg.coin, account_id=cfg.account_id,
                target_inventory=pos, current_inventory=pos, quote=None,
                urgency="immediate", strategy_hint="passive_aggressive",
            ))
        except Exception:
            logger.exception("Could not send quote-pull intent")

    def _log_decision(self, record: DecisionRecord) -> None:
        """Append the per-cycle decision record as a JSON line (shadow artifact)."""
        if self._decision_log is None:
            return
        d = dataclasses.asdict(record)
        self._decision_log.write(json.dumps(d) + "\n")
        self._decision_log.flush()

    def _actuate(self, decision: Decision, urgency: str, ts: float, mid: float, regime) -> ExecIntent | None:
        return build_intent(
            self.config, decision, urgency, mid, self._inventory.position,
            list(self._mid_history), self._inventory.caps().max_position,
        )


def compute_fair_value(
    mid: float,
    predicted_total_bp: float,
    base_half_spread_bps: float,
) -> float:
    """Shift mid by predicted_total_bp clipped to +/- 0.5 * base_half_spread_bps."""
    if isinstance(mid, bool) or not (isinstance(mid, (int, float)) and math.isfinite(mid) and mid > 0):
        raise ValueError(f"mid must be finite and > 0, got {mid!r}")
    if (
        isinstance(predicted_total_bp, bool)
        or isinstance(base_half_spread_bps, bool)
        or not (
            isinstance(predicted_total_bp, (int, float))
            and isinstance(base_half_spread_bps, (int, float))
            and math.isfinite(predicted_total_bp)
            and math.isfinite(base_half_spread_bps)
        )
    ):
        raise ValueError("predicted_total_bp and base_half_spread_bps must be finite")
    if base_half_spread_bps < 0:
        raise ValueError(f"base_half_spread_bps must be >= 0, got {base_half_spread_bps!r}")
    cap_bp = 0.5 * base_half_spread_bps
    clipped_bp = max(-cap_bp, min(cap_bp, float(predicted_total_bp)))
    return float(mid) * math.exp(clipped_bp / 1e4)


def build_pause_hold_intent(
    config: PerpPairConfig,
    pos: float,
    *,
    urgency: str = "normal",
) -> ExecIntent:
    """Cancel resting quotes and hold existing inventory without flattening."""
    return ExecIntent(
        venue=config.exchange,
        coin=config.coin,
        account_id=config.account_id,
        target_inventory=pos,
        current_inventory=pos,
        quote=None,
        urgency=urgency,
        strategy_hint="passive_aggressive",
    )


def build_intent(
    config: PerpPairConfig, decision: Decision, urgency: str, mid: float,
    pos: float, mid_history: list, max_position: float,
    *,
    fair_value: float | None = None,
) -> ExecIntent | None:
    """Decision -> ExecIntent. Pure, so the live keeper and the backtest
    actuate through the exact same code."""
    coin = config.coin
    gamma = config.gamma
    sigma = VOLATILITY_MODELS["close_to_close"](mid_history)
    kappa = config.kappa

    q_target = config.target_inventory
    normalized_inventory = (pos - q_target) / max_position
    nominal_size = config.quote_size or max_position * 0.1

    if decision in {Decision.QUOTE, Decision.WIDEN}:
        if fair_value is not None:
            if (
                isinstance(fair_value, bool)
                or not (isinstance(fair_value, (int, float)) and math.isfinite(fair_value) and fair_value > 0)
            ):
                raise ValueError(f"fair_value must be finite and > 0, got {fair_value!r}")
            center = float(fair_value)
        else:
            center = mid
        multiplier = config.widen_factor if decision == Decision.WIDEN else 1.0
        if config.pricing_model == "glft":
            bid_price, ask_price = glft_quote_prices(
                center, (pos - q_target) / nominal_size, gamma,
                config.sigma_bps_sqrt_s, kappa, config.arrival_rate_per_s,
                spread_multiplier=multiplier,
            )
        elif config.pricing_model == "fixed":
            half = config.fixed_half_spread_bps * multiplier / 1e4
            bid_price, ask_price = center * (1 - half), center * (1 + half)
        else:
            bid_price, ask_price = gueant_quote_prices(
                center, normalized_inventory, gamma, sigma, kappa,
                spread_multiplier=multiplier,
            )
        if config.pricing_model != "legacy":
            floor = max(0.0, config.maker_fee_bps + config.min_edge_bps) / 1e4
            bid_price = min(bid_price, center * (1 - floor))
            ask_price = max(ask_price, center * (1 + floor))
        # Halved quotes below the venue minimum are dropped by the executor,
        # leaving no quotes at all; keep the floor (never above nominal).
        # GLFT's A and inventory unit were estimated for this nominal lot.
        widen_size = nominal_size * (0.5 if decision == Decision.WIDEN and config.pricing_model == "legacy" else 1)
        if config.min_quote_notional > 0 and mid > 0:
            widen_size = max(widen_size, min(nominal_size, config.min_quote_notional * 1.1 / mid))
        bid_size, ask_size = bounded_quote_sizes(
            pos, q_target, max_position, widen_size,
            min_size=(config.min_quote_notional * 1.1 / min(bid_price, ask_price)
                      if config.min_quote_notional and config.pricing_model != "legacy" else 0.0),
        )
        if config.size_step:
            bid_size = math.floor(bid_size / config.size_step + 1e-10) * config.size_step
            ask_size = math.floor(ask_size / config.size_step + 1e-10) * config.size_step
        return ExecIntent(
            venue=config.exchange, coin=coin, account_id=config.account_id,
            target_inventory=q_target,
            current_inventory=pos,
            quote=QuoteSpec(
                bid_price=_quote_price(
                    bid_price, bid_size, config.price_tick, round_up=False,
                ),
                ask_price=_quote_price(
                    ask_price, ask_size, config.price_tick, round_up=True,
                ),
                bid_size=bid_size,
                ask_size=ask_size,
                post_only_required=True,
            ),
            urgency=urgency,
        )
    elif decision == Decision.STOP_QUOTING:
        # Cancel this leg's quotes. Only the portfolio coordinator may set a
        # nontrivial stop target: zero net USDC is a basket, not a leg, goal.
        return ExecIntent(
            venue=config.exchange, coin=coin, account_id=config.account_id,
            target_inventory=0.0 if q_target == 0 else pos,
            current_inventory=pos,
            quote=None,
            urgency=urgency,
            strategy_hint="passive_aggressive",
        )
    elif decision == Decision.DE_RISK:
        return ExecIntent(
            venue=config.exchange, coin=coin, account_id=config.account_id,
            target_inventory=q_target,
            current_inventory=pos,
            quote=None,
            urgency=urgency,
            strategy_hint="passive_aggressive",
        )
    elif decision == Decision.EMERGENCY_EXIT:
        return ExecIntent(
            venue=config.exchange, coin=coin, account_id=config.account_id,
            target_inventory=0.0,  # full flatten always overrides any structural tilt
            current_inventory=pos,
            quote=None,
            urgency="emergency",
            strategy_hint="twap",
        )
    return None

def bounded_quote_sizes(
    position: float, target: float, cap: float, nominal_size: float, *, min_size: float = 0.0,
) -> tuple[float, float]:
    """Return quote sizes whose *single full fill* stays inside safety bounds.

    Inventory is capped relative to the structural target.  The quote that
    moves inventory toward that target may cross it by a minimum executable
    lot, but can never cross flat or a hard cap. For a directional leg, the
    opposite quote is clipped at flat as well; the execution layer also
    marks that side reduce-only to protect against stale overlapping
    orders and position-cache lag.
    """
    lower = target - cap
    upper = target + cap
    bid_size = min(nominal_size, max(upper - position, 0.0))
    ask_size = min(nominal_size, max(position - lower, 0.0))

    if position < target:
        bid_size = min(bid_size, max(target - position, min_size))
    elif position > target:
        ask_size = min(ask_size, max(position - target, min_size))

    # An inventory-reducing maker order is sent reduce-only by the
    # execution layer. Cap it to the position it can actually close, both
    # to avoid venue rejection and to preserve the current sign. This
    # closed a live-soak failure where a Buy orde was followed by a
    # larger ask fill, leaving an unintended short position.
    if position > 0:
        ask_size = min(ask_size, position)
    elif position < 0:
        bid_size = min(bid_size, -position)
    if target > 0 and position <= 0:
        ask_size = 0.0
    elif target < 0 and position >= 0:
        bid_size = 0.0

    epsilon = 1e-12
    return (
        0.0 if bid_size < max(epsilon, min_size) else bid_size,
        0.0 if ask_size < max(epsilon, min_size) else ask_size,
    )
