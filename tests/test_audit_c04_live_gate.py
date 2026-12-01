"""Regression tests for Audit #4: hardened live testnet gate (mocks only)."""

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import run_live_testnet_gate as gate


def _json_cm(payload: dict, status: int = 200):
    resp = AsyncMock()
    resp.status = status
    resp.json = AsyncMock(return_value=payload)
    cm = AsyncMock()
    cm.__aenter__.return_value = resp
    cm.__aexit__.return_value = None
    return cm


@pytest.mark.asyncio
async def test_check_account_rejects_mainnet_with_runtime_error_not_assert():
    http = AsyncMock()
    http.get = lambda url: _json_cm({
        "accounts": [{"account_id": gate.ACCOUNT_ID, "is_testnet": False}]
    })
    with pytest.raises(RuntimeError, match="testnet"):
        await gate.check_account(http)


@pytest.mark.asyncio
async def test_dedupe_records_first_id_even_on_mismatch():
    client = AsyncMock()
    client.send_intent.side_effect = [
        {"strategy_id": "s-first"},
        {"strategy_id": "s-second"},
    ]
    created_ids: list[str] = []
    with pytest.raises(RuntimeError, match="dedupe"):
        await gate.test_dedupe(AsyncMock(), client, created_ids)
    assert "s-first" in created_ids
    assert "s-second" in created_ids


@pytest.mark.asyncio
async def test_cleanup_only_stops_own_account_and_tracked_ids():
    stopped: list[str] = []

    def _get(url):
        return _json_cm({
            "strategies": [
                {"strategy_id": "s-own", "status": "running", "account_id": gate.ACCOUNT_ID},
                {"strategy_id": "s-main", "status": "running", "account_id": "main"},
            ]
        })

    def _post(url):
        sid = url.split("/")[-2]
        stopped.append(sid)
        return _json_cm({"status": "stopped"})

    http = AsyncMock()
    http.get = _get
    http.post = _post

    await gate.cleanup_own_strategies(http, ["s-tracked"], account_id=gate.ACCOUNT_ID)
    assert set(stopped) == {"s-tracked", "s-own"}
    assert "s-main" not in stopped


def test_venv_python_points_to_dex_executor_venv():
    assert ".venv-legacy" not in gate.VENV_PYTHON
    assert "dex_executor" in gate.VENV_PYTHON


@pytest.mark.asyncio
async def test_keeper_stops_before_gate_cleanup_can_run():
    events = []

    class KeeperStub:
        async def stop(self):
            events.append("keeper_stopped")

    async def keep_running():
        try:
            await asyncio.Future()
        finally:
            events.append("keeper_task_ended")

    task = asyncio.create_task(keep_running())
    await asyncio.sleep(0)
    await gate.stop_keeper(KeeperStub(), task)
    events.append("cleanup")

    assert events.index("keeper_stopped") < events.index("keeper_task_ended")
    assert events.index("keeper_task_ended") < events.index("cleanup")
