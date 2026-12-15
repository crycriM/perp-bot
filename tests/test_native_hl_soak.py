"""Offline tests for scripts/run_native_hl_soak.py against a mock OPMS server (P4)."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import aiohttp
from aiohttp import web
import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


class MockOpmsServer:
    """In-process aiohttp mock OPMS HTTP + WS server for soak tests."""

    def __init__(
        self,
        *,
        account_id: str = "e2_mm1",
        is_testnet: bool = False,
        equity: float = 350.0,
        positions: dict[str, float] | None = None,
        open_orders: dict[str, list[dict]] | None = None,
        strategies: list[dict] | None = None,
        on_intent=None,
        on_cancel_all=None,
    ):
        self.account_id = account_id
        self.is_testnet = is_testnet
        self.equity = equity
        self.positions: dict[str, float] = dict(positions or {"ETH": 0.0, "SOL": 0.0})
        self.open_orders: dict[str, list[dict]] = {
            coin: [dict(o) for o in orders]
            for coin, orders in (open_orders or {"ETH": [], "SOL": []}).items()
        }
        self.strategies: list[dict] = list(strategies or [])
        self.on_intent = on_intent
        self.on_cancel_all = on_cancel_all
        self.intents: list[dict] = []
        self.stopped_strategy_ids: list[str] = []
        self.http_calls: list[tuple[str, str]] = []
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self.base_url: str = ""
        self.ws_base_url: str = ""

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/health", self._health)
        app.router.add_get("/api/v1/accounts/hyperliquid/{account_id}", self._account_info)
        app.router.add_get("/api/v1/accounts/hyperliquid/{account_id}/equity", self._account_equity)
        app.router.add_get("/api/v1/positions/hyperliquid/{symbol}", self._position)
        app.router.add_get("/api/v1/orders/hyperliquid/{symbol}", self._get_orders)
        app.router.add_post("/api/v1/orders/hyperliquid/{symbol}/cancel-all", self._cancel_all_orders)
        app.router.add_get("/api/v1/strategies", self._list_strategies)
        app.router.add_post("/api/v1/strategies/{strategy_id}/stop", self._stop_strategy)
        app.router.add_post("/api/v1/intents", self._post_intent)
        app.router.add_get("/ws/md/hyperliquid/{symbol}", self._ws_md)
        app.router.add_get("/ws/fills/hyperliquid", self._ws_fills)

        self._runner = web.AppRunner(app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await self._site.start()
        port = self._site._server.sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self.ws_base_url = f"ws://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    async def _health(self, request: web.Request) -> web.Response:
        self.http_calls.append(("GET", request.path))
        return web.json_response({"status": "ok"})

    async def _account_info(self, request: web.Request) -> web.Response:
        self.http_calls.append(("GET", request.path))
        account_id = request.match_info["account_id"]
        if account_id != self.account_id:
            return web.json_response({"detail": f"Account not found: {account_id}"}, status=404)
        return web.json_response({
            "exchange": "hyperliquid",
            "account_id": account_id,
            "is_testnet": self.is_testnet,
            "has_credentials": True,
        })

    async def _account_equity(self, request: web.Request) -> web.Response:
        self.http_calls.append(("GET", request.path))
        return web.json_response({
            "exchange": "hyperliquid",
            "account_id": request.match_info["account_id"],
            "equity": str(self.equity),
        })

    async def _position(self, request: web.Request) -> web.Response:
        self.http_calls.append(("GET", request.path))
        symbol = request.match_info["symbol"]
        coin = symbol[:-4] if symbol.endswith("-USD") else symbol
        qty = float(self.positions.get(coin, 0.0))
        side = "long" if qty >= 0 else "short"
        return web.json_response({
            "venue": "hyperliquid",
            "coin": symbol,
            "side": side,
            "quantity": str(abs(qty)),
            "entry_price": "0",
            "unrealized_pnl": "0",
            "margin_available": str(self.equity),
        })

    async def _get_orders(self, request: web.Request) -> web.Response:
        self.http_calls.append(("GET", request.path))
        symbol = request.match_info["symbol"]
        coin = symbol[:-4] if symbol.endswith("-USD") else symbol
        account_id = request.query.get("account_id", self.account_id)
        orders = [dict(o) for o in self.open_orders.get(coin, [])]
        return web.json_response({
            "exchange": "hyperliquid",
            "symbol": symbol,
            "account_id": account_id,
            "orders": orders,
        })

    async def _cancel_all_orders(self, request: web.Request) -> web.Response:
        self.http_calls.append(("POST", request.path))
        symbol = request.match_info["symbol"]
        coin = symbol[:-4] if symbol.endswith("-USD") else symbol
        account_id = request.query.get("account_id", self.account_id)
        if self.on_cancel_all is not None:
            result = self.on_cancel_all(self, coin, symbol, account_id)
            if isinstance(result, tuple):
                status, body = result
                return web.json_response(body, status=status)
        existing = self.open_orders.get(coin, [])
        cancelled = [o["order_id"] for o in existing]
        self.open_orders[coin] = []
        return web.json_response({
            "exchange": "hyperliquid",
            "symbol": symbol,
            "account_id": account_id,
            "cancelled": cancelled,
            "failed": [],
            "remaining": [],
        })

    async def _list_strategies(self, request: web.Request) -> web.Response:
        self.http_calls.append(("GET", request.path))
        return web.json_response({"strategies": self.strategies, "total": len(self.strategies)})

    async def _stop_strategy(self, request: web.Request) -> web.Response:
        self.http_calls.append(("POST", request.path))
        sid = request.match_info["strategy_id"]
        self.stopped_strategy_ids.append(sid)
        for strat in self.strategies:
            if strat.get("strategy_id") == sid:
                strat["status"] = "cancelled"
        return web.json_response({"strategy_id": sid, "status": "cancelled"})

    async def _post_intent(self, request: web.Request) -> web.Response:
        self.http_calls.append(("POST", request.path))
        payload = await request.json()
        self.intents.append(payload)
        if self.on_intent is not None:
            result = self.on_intent(self, payload)
            if isinstance(result, tuple):
                status, body = result
                return web.json_response(body, status=status)
        return web.json_response({"status": "accepted", "strategy_id": f"strat-{len(self.intents)}"})

    async def _ws_md(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        symbol = request.match_info["symbol"]
        coin = symbol[:-4] if symbol.endswith("-USD") else symbol
        mid = 1462.0 if coin == "ETH" else 57.93
        try:
            for i in range(5):
                await ws.send_json({
                    "type": "market_data",
                    "data": {"ts": time.time() + i * 0.01, "mid": mid + i * 0.01},
                })
            async for _ in ws:
                pass
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        return ws

    async def _ws_fills(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        try:
            async for _ in ws:
                pass
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        return ws


@pytest.mark.asyncio
async def test_live_mode_refused_without_both_env_confirmations(tmp_path, monkeypatch):
    import run_native_hl_soak as soak

    server = MockOpmsServer()
    await server.start()
    try:
        spawned = False

        def fail_if_spawned(*args, **kwargs):
            nonlocal spawned
            spawned = True
            raise AssertionError("OPMS subprocess should not spawn before safety gate passes")

        monkeypatch.setattr(soak.subprocess, "Popen", fail_if_spawned)

        # Missing both env vars
        monkeypatch.delenv("OPMS_NATIVE_MAINNET", raising=False)
        monkeypatch.delenv("OPMS_NATIVE_PLACE_ORDERS", raising=False)
        rc = await soak.run_soak(soak.parse_args([
            "--live", "--base-url", server.base_url, "--artifact-dir", str(tmp_path / "run1"),
        ]))
        assert rc != 0
        assert not spawned
        assert server.http_calls == []

        # Only OPMS_NATIVE_MAINNET set
        monkeypatch.setenv("OPMS_NATIVE_MAINNET", "confirm")
        rc = await soak.run_soak(soak.parse_args([
            "--live", "--base-url", server.base_url, "--artifact-dir", str(tmp_path / "run2"),
        ]))
        assert rc != 0
        assert server.http_calls == []

        # Only OPMS_NATIVE_PLACE_ORDERS set (mainnet still needs OPMS_NATIVE_MAINNET)
        monkeypatch.delenv("OPMS_NATIVE_MAINNET", raising=False)
        monkeypatch.setenv("OPMS_NATIVE_PLACE_ORDERS", "confirm")
        rc = await soak.run_soak(soak.parse_args([
            "--live", "--base-url", server.base_url, "--artifact-dir", str(tmp_path / "run3"),
        ]))
        assert rc != 0
        assert server.http_calls == []
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_dry_run_preflight_passes_writes_artifact_and_sends_zero_intents(tmp_path):
    import run_native_hl_soak as soak

    server = MockOpmsServer(equity=349.0, positions={"ETH": 0.0, "SOL": 0.0})
    await server.start()
    artifact_dir = tmp_path / "dry_run"
    try:
        rc = await soak.run_soak(soak.parse_args([
            "--dry-run",
            "--no-spawn",
            "--base-url", server.base_url,
            "--artifact-dir", str(artifact_dir),
            "--min-collateral", "300.0",
        ]))
        assert rc == 0
        assert server.intents == []

        preflight = json.loads((artifact_dir / "preflight.json").read_text(encoding="utf-8"))
        assert preflight["passed"] is True
        assert preflight["equity"] == pytest.approx(349.0)
        assert preflight["positions"] == {"ETH": 0.0, "SOL": 0.0}
        assert preflight["open_orders"] == {"ETH": [], "SOL": []}
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_drawdown_breach_stops_keepers_and_flattens_residual_position(tmp_path, monkeypatch):
    import run_native_hl_soak as soak

    monkeypatch.setenv("OPMS_NATIVE_MAINNET", "confirm")
    monkeypatch.setenv("OPMS_NATIVE_PLACE_ORDERS", "confirm")

    def on_intent(srv: MockOpmsServer, payload: dict):
        if payload.get("urgency") == "emergency":
            # Emergency flatten closes the residual ETH position
            srv.positions[payload["coin"]] = 0.0
            return 200, {"status": "completed", "strategy_id": "strat-flatten"}

        # First quote intent opens a running strategy, leaves a residual ETH position,
        # and drops equity by > 1% to breach drawdown.
        if not any(s.get("strategy_id") == "strat-eth-1" for s in srv.strategies):
            srv.strategies.append({
                "strategy_id": "strat-eth-1",
                "account_id": srv.account_id,
                "status": "running",
            })
        srv.positions["ETH"] = 0.015
        srv.equity = 340.0  # (350 - 340) / 350 = 2.86% > 1.0%
        return 200, {"status": "accepted", "strategy_id": "strat-eth-1"}

    server = MockOpmsServer(equity=350.0, positions={"ETH": 0.0, "SOL": 0.0}, on_intent=on_intent)
    await server.start()
    artifact_dir = tmp_path / "drawdown"
    try:
        await asyncio.wait_for(
            soak.run_soak(soak.parse_args([
                "--live",
                "--no-spawn",
                "--base-url", server.base_url,
                "--ws-base-url", server.ws_base_url,
                "--artifact-dir", str(artifact_dir),
                "--duration-s", "10.0",
                "--tick-s", "0.05",
                "--monitor-s", "0.05",
                "--max-drawdown-pct", "1.0",
                "--flatten-wait-s", "0.02",
            ])),
            timeout=5.0,
        )

        assert "strat-eth-1" in server.stopped_strategy_ids
        emergency_intents = [
            i for i in server.intents
            if i.get("urgency") == "emergency" and i.get("coin") == "ETH"
        ]
        assert len(emergency_intents) >= 1
        assert emergency_intents[0]["target_inventory"] == 0.0
        assert emergency_intents[0]["quote"] is None

        monitor_lines = [
            json.loads(line)
            for line in (artifact_dir / "monitor.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert any(row["drawdown_pct"] > 1.0 for row in monitor_lines)

        postflight = json.loads((artifact_dir / "postflight.json").read_text(encoding="utf-8"))
        assert postflight["passed"] is True
        assert postflight["positions"] == {"ETH": 0.0, "SOL": 0.0}
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_keeper_409_unreconciled_halts_immediately_and_triggers_teardown(tmp_path, monkeypatch):
    import run_native_hl_soak as soak

    monkeypatch.setenv("OPMS_NATIVE_MAINNET", "confirm")
    monkeypatch.setenv("OPMS_NATIVE_PLACE_ORDERS", "confirm")

    def on_intent(srv: MockOpmsServer, payload: dict):
        return 409, {"detail": "stop_unconfirmed"}

    server = MockOpmsServer(
        equity=350.0,
        positions={"ETH": 0.0, "SOL": 0.0},
        strategies=[{"strategy_id": "strat-409-1", "account_id": "e2_mm1", "status": "running"}],
        on_intent=on_intent,
    )
    # Wait: preflight requires 0 running strategies; simulate strategy appearing when intent is sent
    server.strategies.clear()

    def on_intent_with_strategy(srv: MockOpmsServer, payload: dict):
        if not srv.strategies:
            srv.strategies.append({"strategy_id": "strat-409-1", "account_id": srv.account_id, "status": "running"})
        return 409, {"detail": "stop_unconfirmed"}

    server.on_intent = on_intent_with_strategy
    await server.start()
    artifact_dir = tmp_path / "halt_409"
    try:
        t0 = time.monotonic()
        await asyncio.wait_for(
            soak.run_soak(soak.parse_args([
                "--live",
                "--no-spawn",
                "--base-url", server.base_url,
                "--ws-base-url", server.ws_base_url,
                "--artifact-dir", str(artifact_dir),
                "--duration-s", "10.0",
                "--tick-s", "0.5",
                "--monitor-s", "1.0",
            ])),
            timeout=3.0,
        )
        elapsed = time.monotonic() - t0
        assert elapsed < 1.5  # halted on first 409 without burning 5 * tick_s (2.5s) or duration_s

        # No retries (5 ticks) and no extra quote-pull intent on 409
        assert len(server.intents) <= 2  # at most 1 per coin (ETH, SOL)
        assert all(i.get("quote") is not None for i in server.intents)
        assert "strat-409-1" in server.stopped_strategy_ids

        postflight = json.loads((artifact_dir / "postflight.json").read_text(encoding="utf-8"))
        assert postflight["passed"] is True
        assert postflight["halt_reasons"]
        assert any("stop_unconfirmed" in reason for reason in postflight["halt_reasons"].values())
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_shadow_mode_writes_decision_logs_and_sends_zero_intents(tmp_path):
    import run_native_hl_soak as soak

    server = MockOpmsServer(equity=350.0, positions={"ETH": 0.0, "SOL": 0.0})
    await server.start()
    artifact_dir = tmp_path / "shadow"
    try:
        rc = await asyncio.wait_for(
            soak.run_soak(soak.parse_args([
                "--shadow",
                "--no-spawn",
                "--base-url", server.base_url,
                "--ws-base-url", server.ws_base_url,
                "--artifact-dir", str(artifact_dir),
                "--duration-s", "0.25",
                "--tick-s", "0.05",
                "--monitor-s", "0.1",
            ])),
            timeout=3.0,
        )
        assert rc == 0
        assert server.intents == []
        assert (artifact_dir / "eth.decisions.jsonl").exists()
        assert (artifact_dir / "sol.decisions.jsonl").exists()
        assert (artifact_dir / "monitor.jsonl").exists()
        postflight = json.loads((artifact_dir / "postflight.json").read_text(encoding="utf-8"))
        assert postflight["passed"] is True
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_non_flat_postflight_exits_nonzero(tmp_path, monkeypatch):
    import run_native_hl_soak as soak

    monkeypatch.setenv("OPMS_NATIVE_MAINNET", "confirm")
    monkeypatch.setenv("OPMS_NATIVE_PLACE_ORDERS", "confirm")

    def on_intent(srv: MockOpmsServer, payload: dict):
        if payload.get("urgency") == "emergency":
            # Emergency flatten fails to flatten residual ETH
            return 200, {"status": "failed"}
        srv.positions["ETH"] = 0.015
        srv.equity = 340.0
        return 200, {"status": "accepted", "strategy_id": "strat-stuck"}

    server = MockOpmsServer(equity=350.0, positions={"ETH": 0.0, "SOL": 0.0}, on_intent=on_intent)
    await server.start()
    artifact_dir = tmp_path / "non_flat"
    try:
        rc = await asyncio.wait_for(
            soak.run_soak(soak.parse_args([
                "--live",
                "--no-spawn",
                "--base-url", server.base_url,
                "--ws-base-url", server.ws_base_url,
                "--artifact-dir", str(artifact_dir),
                "--duration-s", "5.0",
                "--tick-s", "0.05",
                "--monitor-s", "0.05",
                "--flatten-wait-s", "0.01",
            ])),
            timeout=3.0,
        )
        assert rc != 0
        # 1 initial emergency flatten + 1 bounded retry = 2 emergency intents for ETH
        eth_emergencies = [
            i for i in server.intents
            if i.get("urgency") == "emergency" and i.get("coin") == "ETH"
        ]
        assert len(eth_emergencies) == 2
        postflight = json.loads((artifact_dir / "postflight.json").read_text(encoding="utf-8"))
        assert postflight["passed"] is False
    finally:
        await server.stop()


def test_parse_args_and_build_soak_configs_override_half_spread():
    import run_native_hl_soak as soak

    args = soak.parse_args(["--dry-run", "--fixed-half-spread-bps", "15.0"])
    assert args.fixed_half_spread_bps == pytest.approx(15.0)

    configs = soak.build_soak_configs(
        args.account_id, args.coins, fixed_half_spread_bps=args.fixed_half_spread_bps,
    )
    assert all(cfg.pricing_model == "fixed" for cfg in configs)
    assert all(cfg.fixed_half_spread_bps == pytest.approx(15.0) for cfg in configs)


@pytest.mark.asyncio
@pytest.mark.parametrize("coin,order_id", [("ETH", "orphan-eth-1"), ("SOL", "orphan-sol-1")])
async def test_preflight_fails_when_open_orders_exist(tmp_path, coin, order_id):
    import run_native_hl_soak as soak

    open_orders = {"ETH": [], "SOL": []}
    open_orders[coin] = [{"order_id": order_id, "side": "buy", "price": "1460.0", "size": "0.015"}]
    server = MockOpmsServer(
        equity=350.0,
        positions={"ETH": 0.0, "SOL": 0.0},
        open_orders=open_orders,
    )
    await server.start()
    artifact_dir = tmp_path / f"preflight_open_{coin.lower()}"
    try:
        rc = await soak.run_soak(soak.parse_args([
            "--dry-run",
            "--no-spawn",
            "--base-url", server.base_url,
            "--artifact-dir", str(artifact_dir),
        ]))
        assert rc != 0
        assert server.intents == []

        preflight = json.loads((artifact_dir / "preflight.json").read_text(encoding="utf-8"))
        assert preflight["passed"] is False
        assert preflight["open_orders"][coin] == [order_id]
        assert any(coin in err for err in preflight["errors"])
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_teardown_cancels_orphan_orders_even_without_running_strategies(tmp_path, monkeypatch):
    import run_native_hl_soak as soak

    monkeypatch.setenv("OPMS_NATIVE_MAINNET", "confirm")
    monkeypatch.setenv("OPMS_NATIVE_PLACE_ORDERS", "confirm")

    def on_intent(srv: MockOpmsServer, payload: dict):
        # Simulate strategy entering FAILED on cancel timeout while 2 ETH orders remain resting
        coin = payload["coin"]
        if coin == "ETH" and not srv.open_orders["ETH"]:
            srv.strategies = [{
                "strategy_id": "strat-eth-failed",
                "account_id": srv.account_id,
                "status": "failed",
            }]
            srv.open_orders["ETH"] = [
                {"order_id": "eth-orphan-1"},
                {"order_id": "eth-orphan-2"},
            ]
        return 200, {"status": "accepted", "strategy_id": f"strat-{coin.lower()}"}

    server = MockOpmsServer(equity=350.0, positions={"ETH": 0.0, "SOL": 0.0}, on_intent=on_intent)
    await server.start()
    artifact_dir = tmp_path / "orphan_cancel"
    try:
        rc = await asyncio.wait_for(
            soak.run_soak(soak.parse_args([
                "--live",
                "--no-spawn",
                "--base-url", server.base_url,
                "--ws-base-url", server.ws_base_url,
                "--artifact-dir", str(artifact_dir),
                "--duration-s", "0.2",
                "--tick-s", "0.05",
                "--monitor-s", "0.5",
                "--flatten-wait-s", "0.01",
            ])),
            timeout=3.0,
        )
        assert rc == 0
        assert server.stopped_strategy_ids == []

        # Verify cancel-all ran after strategy stop check and before teardown position check
        cancel_calls = [
            idx for idx, call in enumerate(server.http_calls)
            if call == ("POST", "/api/v1/orders/hyperliquid/ETH-USD/cancel-all")
        ]
        assert len(cancel_calls) == 1
        last_stop_list_idx = max(
            idx for idx, call in enumerate(server.http_calls)
            if call == ("GET", "/api/v1/strategies")
        )
        last_eth_pos_idx = max(
            idx for idx, call in enumerate(server.http_calls)
            if call == ("GET", "/api/v1/positions/hyperliquid/ETH-USD")
        )
        assert last_stop_list_idx < cancel_calls[0] < last_eth_pos_idx

        postflight = json.loads((artifact_dir / "postflight.json").read_text(encoding="utf-8"))
        assert postflight["passed"] is True
        assert postflight["open_orders"] == {"ETH": [], "SOL": []}
        assert postflight["positions"] == {"ETH": 0.0, "SOL": 0.0}
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_teardown_fails_postflight_when_orphan_order_survives_cancel_retry(tmp_path, monkeypatch):
    import run_native_hl_soak as soak

    monkeypatch.setenv("OPMS_NATIVE_MAINNET", "confirm")
    monkeypatch.setenv("OPMS_NATIVE_PLACE_ORDERS", "confirm")

    def on_intent(srv: MockOpmsServer, payload: dict):
        if payload["coin"] == "ETH" and not srv.open_orders["ETH"]:
            srv.open_orders["ETH"] = [{"order_id": "stuck-eth-1"}]
        return 200, {"status": "accepted", "strategy_id": f"strat-{payload['coin'].lower()}"}

    def on_cancel_all(srv: MockOpmsServer, coin: str, symbol: str, account_id: str):
        if coin == "ETH":
            # Venue rejects cancel on ETH; order remains open after both attempts
            return 200, {
                "exchange": "hyperliquid",
                "symbol": symbol,
                "account_id": account_id,
                "cancelled": [],
                "failed": ["stuck-eth-1"],
                "remaining": ["stuck-eth-1"],
            }
        return None

    server = MockOpmsServer(
        equity=350.0,
        positions={"ETH": 0.0, "SOL": 0.0},
        on_intent=on_intent,
        on_cancel_all=on_cancel_all,
    )
    await server.start()
    artifact_dir = tmp_path / "stuck_order"
    try:
        rc = await asyncio.wait_for(
            soak.run_soak(soak.parse_args([
                "--live",
                "--no-spawn",
                "--base-url", server.base_url,
                "--ws-base-url", server.ws_base_url,
                "--artifact-dir", str(artifact_dir),
                "--duration-s", "0.2",
                "--tick-s", "0.05",
                "--monitor-s", "0.5",
                "--flatten-wait-s", "0.01",
            ])),
            timeout=3.0,
        )
        assert rc != 0

        eth_cancels = [
            call for call in server.http_calls
            if call == ("POST", "/api/v1/orders/hyperliquid/ETH-USD/cancel-all")
        ]
        assert len(eth_cancels) == 2

        postflight = json.loads((artifact_dir / "postflight.json").read_text(encoding="utf-8"))
        assert postflight["passed"] is False
        assert postflight["positions"] == {"ETH": 0.0, "SOL": 0.0}
        assert postflight["open_orders"]["ETH"] == ["stuck-eth-1"]
        assert postflight["open_orders"]["SOL"] == []
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_teardown_retries_cancel_all_on_transient_429_and_passes(tmp_path, monkeypatch):
    import run_native_hl_soak as soak

    monkeypatch.setenv("OPMS_NATIVE_MAINNET", "confirm")
    monkeypatch.setenv("OPMS_NATIVE_PLACE_ORDERS", "confirm")

    cancel_attempts = {"ETH": 0}

    def on_intent(srv: MockOpmsServer, payload: dict):
        if payload["coin"] == "ETH" and not srv.open_orders["ETH"]:
            srv.open_orders["ETH"] = [{"order_id": "eth-429-1"}]
        return 200, {"status": "accepted", "strategy_id": f"strat-{payload['coin'].lower()}"}

    def on_cancel_all(srv: MockOpmsServer, coin: str, symbol: str, account_id: str):
        if coin == "ETH":
            cancel_attempts["ETH"] += 1
            if cancel_attempts["ETH"] == 1:
                return 429, {"detail": "rate_limit_circuit_open"}
        return None

    server = MockOpmsServer(
        equity=350.0,
        positions={"ETH": 0.0, "SOL": 0.0},
        on_intent=on_intent,
        on_cancel_all=on_cancel_all,
    )
    await server.start()
    artifact_dir = tmp_path / "retry_429"
    try:
        rc = await asyncio.wait_for(
            soak.run_soak(soak.parse_args([
                "--live",
                "--no-spawn",
                "--base-url", server.base_url,
                "--ws-base-url", server.ws_base_url,
                "--artifact-dir", str(artifact_dir),
                "--duration-s", "0.2",
                "--tick-s", "0.05",
                "--monitor-s", "0.5",
                "--flatten-wait-s", "0.01",
            ])),
            timeout=3.0,
        )
        assert rc == 0
        assert cancel_attempts["ETH"] == 2

        postflight = json.loads((artifact_dir / "postflight.json").read_text(encoding="utf-8"))
        assert postflight["passed"] is True
        assert postflight["open_orders"] == {"ETH": [], "SOL": []}
    finally:
        await server.stop()
