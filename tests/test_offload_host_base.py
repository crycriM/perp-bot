"""Offload: PERP_OFFLOAD_HOST / PERP_OFFLOAD_BASE pick the source host and remote data root."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
BASE = "prod/perp-bot/data"

# script, env prefix, remote root, segment prefix, archive dir
CASES = [
    ("offload_lighter_captures.sh", "LIGHTER", "lighter_daily", "lighter_lob_", "lighter_lob"),
    ("offload_hl_captures.sh", "HL", "hl_daily", "hl_lob_", "hl_lob"),
    ("offload_aster_captures.sh", "ASTER", "aster_daily", "aster_lob_", "aster_lob"),
    ("offload_external_leaders.sh", "EXTERNAL", "external_leaders_daily", "ext_leaders_", "external_leaders"),
]


def _stub(path: Path, body: str):
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(0o755)


@pytest.mark.skipif(not shutil.which("rsync") or os.geteuid() == 0, reason="needs rsync and a non-root user")
@pytest.mark.parametrize("script,prefix,root,pat,archive", CASES)
def test_offload_uses_perp_host_and_base(tmp_path, script, prefix, root, pat, archive):
    text = (SCRIPTS / script).read_text()
    assert f"{prefix}_MOUNT" in text and f"{prefix}_OFFLOAD_LOCK" in text, "refusing to run against the real mount"

    remote, mount, stubs = tmp_path / "remote", tmp_path / "mount", tmp_path / "bin"
    stubs.mkdir()
    mount.mkdir()
    seg = f"{pat}20261217T000000"
    done_seg = remote / BASE / root / seg
    done_seg.mkdir(parents=True)
    for f in ("events.jsonl.gz", "DONE"):
        (done_seg / f).write_text("x")
    open_seg = remote / BASE / root / f"{pat}20261218T000000"
    open_seg.mkdir(parents=True)
    (open_seg / "events.jsonl.gz").write_text("live")

    _stub(stubs / "mountpoint", "exit 0\n")
    # Only host m5 answers; anything else behaves like an unreachable host.
    _stub(stubs / "ssh", f'[ "${{@: -2:1}}" = m5 ] || exit 255\ncd "{remote}" && exec bash -c "${{@: -1}}"\n')
    _stub(
        stubs / "rsync",
        f'args=(); for a in "$@"; do case "$a" in *:*/*) [[ $a == m5:* ]] || exit 23;; esac; '
        f'args+=("${{a/#m5:/{remote}/}}"); done\n'
        f'exec {shutil.which("rsync")} "${{args[@]}}"\n',
    )
    env = {k: v for k, v in os.environ.items() if k != "EXTERNAL_OFFLOAD_HOST"}
    env |= {
        "PATH": f"{stubs}:{os.environ['PATH']}",
        f"{prefix}_MOUNT": str(mount),
        f"{prefix}_OFFLOAD_LOCK": str(tmp_path / "lock"),
        "PERP_OFFLOAD_HOST": "m5",
        "PERP_OFFLOAD_BASE": BASE,
    }
    run = subprocess.run(["bash", str(SCRIPTS / script)], env=env, capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    assert (mount / archive / seg / "events.jsonl.gz").read_text() == "x"
    assert (mount / archive / seg / "DONE").read_text() == "x"
    assert not done_seg.exists()
    assert (open_seg / "events.jsonl.gz").read_text() == "live"
