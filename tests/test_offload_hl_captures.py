"""Offload: finished HL daily segments (those with DONE) move to hl_lob/; open segments stay."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "offload_hl_captures.sh"
REMOTE = "apps/perp-bot/data/hl_daily"


def _stub(path: Path, body: str):
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(0o755)


@pytest.mark.skipif(not shutil.which("rsync") or os.geteuid() == 0, reason="needs rsync and a non-root user")
def test_hl_offload_moves_only_done_segments(tmp_path):
    assert SCRIPT.exists(), f"missing {SCRIPT}"
    text = SCRIPT.read_text()
    assert "HL_MOUNT" in text and "HL_OFFLOAD_LOCK" in text, "refusing to run against the real mount"

    remote, mount, stubs = tmp_path / "remote", tmp_path / "mount", tmp_path / "bin"
    stubs.mkdir()
    mount.mkdir()

    done_seg = remote / REMOTE / "hl_lob_20261217T000000"
    (done_seg / "rules").mkdir(parents=True)
    for f in (
        "events.jsonl.gz",
        "summary.json",
        "rules/funding_summary.json",
        "rules/xyz:GOLD_funding.csv",
        "DONE",
    ):
        (done_seg / f).write_text("x")

    open_seg = remote / REMOTE / "hl_lob_20261218T000000"
    open_seg.mkdir(parents=True)
    (open_seg / "events.jsonl.gz").write_text("live")

    _stub(stubs / "mountpoint", "exit 0\n")
    _stub(stubs / "ssh", f'cd "{remote}" && exec bash -c "${{@: -1}}"\n')
    _stub(
        stubs / "rsync",
        f'args=(); for a in "$@"; do args+=("${{a/#info-gw2:/{remote}/}}"); done\n'
        f'exec {shutil.which("rsync")} "${{args[@]}}"\n',
    )
    env = {
        **os.environ,
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "HL_MOUNT": str(mount),
        "HL_OFFLOAD_LOCK": str(tmp_path / "lock"),
    }
    run = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    assert (mount / "hl_lob" / "hl_lob_20261217T000000" / "summary.json").read_text() == "x"
    assert (mount / "hl_lob" / "hl_lob_20261217T000000" / "DONE").read_text() == "x"
    assert not done_seg.exists()
    # Open segment without DONE must stay untouched on remote
    assert open_seg.exists() and (open_seg / "events.jsonl.gz").read_text() == "live"
    assert not (mount / "hl_lob" / "hl_lob_20261218T000000").exists()
