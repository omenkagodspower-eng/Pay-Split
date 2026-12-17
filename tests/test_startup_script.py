"""``scripts/start.sh`` must never reach Uvicorn after a failed step.

The guarantee lives in the shell script, not in Python, so the only honest test runs
the real script. ``alembic``, ``python`` and ``uvicorn`` are replaced with PATH shims
that record their name and exit with a code the test chooses; nothing connects to a
database and no server is started.

The script is run exactly as deployed, so ``set -eu`` is exercised rather than
assumed, and the production startup sequence is not modified to make this easier.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "start.sh"

_SHIM = """#!/bin/sh
echo "{name}" >> "$SHIM_LOG"
exit "${{SHIM_{upper}_EXIT:-0}}"
"""


@pytest.fixture
def shims(tmp_path: Path):
    """A bin directory holding controllable stand-ins for the three commands."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "calls.log"
    for name in ("alembic", "python", "uvicorn"):
        path = bindir / name
        path.write_text(_SHIM.format(name=name, upper=name.upper()), encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bindir, log


def _run(shims, **exits: int) -> tuple[subprocess.CompletedProcess, list[str]]:
    bindir, log = shims
    environment = {
        "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
        "SHIM_LOG": str(log),
        "HOME": os.environ.get("HOME", "/tmp"),
    }
    for name, code in exits.items():
        environment[f"SHIM_{name.upper()}_EXIT"] = str(code)
    result = subprocess.run(
        ["sh", str(SCRIPT)], env=environment, capture_output=True, text=True, timeout=60
    )
    calls = log.read_text(encoding="utf-8").split() if log.exists() else []
    return result, calls


def test_a_failed_migration_stops_the_identity_check_and_uvicorn(shims):
    result, calls = _run(shims, alembic=1)
    assert result.returncode != 0
    assert calls == ["alembic"]


def test_a_failed_identity_check_stops_uvicorn(shims):
    result, calls = _run(shims, python=1)
    assert result.returncode != 0
    assert calls == ["alembic", "python"]


def test_a_clean_boot_reaches_uvicorn(shims):
    result, calls = _run(shims)
    assert result.returncode == 0
    assert calls == ["alembic", "python", "uvicorn"]
