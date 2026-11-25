"""Offload: holdout days (12-04..12-10) land sealed in lighter_lob_holdout/, others in lighter_lob/."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "offload_lighter_captures.sh"
REMOTE = "apps/perp-bot/data/lighter_daily"


def _stub(path: Path, body: str):
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(0o755)


@pytest.mark.skipif(not shutil.which("rsync") or os.geteuid() == 0, reason="needs rsync and a non-root user")
def test_holdout_segments_are_sealed(tmp_path):
    # Without the overrides the script would write the fake segments into the real archive.
    text = SCRIPT.read_text()
    assert "LIGHTER_MOUNT" in text and "LIGHTER_OFFLOAD_LOCK" in text, "refusing to run against the real mount"
    remote, mount, stubs = tmp_path / "remote", tmp_path / "mount", tmp_path / "bin"
    stubs.mkdir()
    mount.mkdir()
    names = [f"lighter_lob_{d}T000001" for d in ("20261203", "20261204", "20261210", "20261211")]
    for name in names:
        seg = remote / REMOTE / name
        (seg / "rules").mkdir(parents=True)
        for f in ("events.jsonl.gz", "summary.json", "rules/funding_summary.json", "DONE"):
            (seg / f).write_text("x")
    _stub(stubs / "mountpoint", "exit 0\n")
    _stub(stubs / "ssh", f'cd "{remote}" && exec bash -c "${{@: -1}}"\n')
    _stub(stubs / "rsync", f'args=(); for a in "$@"; do args+=("${{a/#info-gw2:/{remote}/}}"); done\n'
                           f'exec {shutil.which("rsync")} "${{args[@]}}"\n')
    env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "LIGHTER_MOUNT": str(mount),
           "LIGHTER_OFFLOAD_LOCK": str(tmp_path / "lock")}
    try:
        run = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)
        assert run.returncode == 0, run.stderr
        for name in (names[0], names[3]):
            assert (mount / "lighter_lob" / name / "summary.json").read_text() == "x"
        for name in names[1:3]:
            seg = mount / "lighter_lob_holdout" / name
            assert not (mount / "lighter_lob" / name).exists()
            assert not os.access(seg, os.R_OK)
            for f in ("events.jsonl.gz", "summary.json", "rules/funding_summary.json", "DONE"):
                assert (seg / f).exists() and not os.access(seg / f, os.R_OK)
        assert list((remote / REMOTE).iterdir()) == []
        assert run.stdout.count("sealed") == 2
    finally:
        subprocess.run(["chmod", "-R", "u+rwX", str(tmp_path)], check=False)
