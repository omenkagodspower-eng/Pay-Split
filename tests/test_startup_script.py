"""``scripts/start.sh`` must never reach Uvicorn after a failed step.

The guarantee lives in the shell script, not in Python, so the only honest test runs
the real script. ``alembic``, ``python`` and ``uvicorn`` are replaced with PATH shims
that record what they were asked to do and exit with a code the test chooses; nothing
connects to a database and no server is started.

The shim distinguishes the two ``python -m`` calls, so a failure in the target guard
is told apart from a failure in the identity check rather than collapsing both into
"python exited non-zero".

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

GUARD = "python app.db.target_guard"
IDENTITY = "python app.db.migration_identity"

_SHIM = """#!/bin/sh
if [ "{name}" = "python" ]; then
  echo "{name} $2" >> "$SHIM_LOG"
  case "$2" in
    app.db.target_guard) exit "${{SHIM_GUARD_EXIT:-0}}" ;;
    app.db.migration_identity) exit "${{SHIM_IDENTITY_EXIT:-0}}" ;;
  esac
  exit 0
fi
echo "{name}" >> "$SHIM_LOG"
exit "${{SHIM_{upper}_EXIT:-0}}"
"""

_EXIT_VARS = {
    "alembic": "SHIM_ALEMBIC_EXIT",
    "uvicorn": "SHIM_UVICORN_EXIT",
    "guard": "SHIM_GUARD_EXIT",
    "identity": "SHIM_IDENTITY_EXIT",
}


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
        environment[_EXIT_VARS[name]] = str(code)
    result = subprocess.run(
        ["sh", str(SCRIPT)], env=environment, capture_output=True, text=True, timeout=60
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return result, calls


def test_a_failed_target_guard_never_reaches_alembic(shims):
    """The whole point of the guard: Alembic must not run on the wrong database."""
    result, calls = _run(shims, guard=2)
    assert result.returncode != 0
    assert calls == [GUARD]


def test_a_failed_migration_stops_the_identity_check_and_uvicorn(shims):
    result, calls = _run(shims, alembic=1)
    assert result.returncode != 0
    assert calls == [GUARD, "alembic"]


def test_a_failed_identity_check_stops_uvicorn(shims):
    result, calls = _run(shims, identity=1)
    assert result.returncode != 0
    assert calls == [GUARD, "alembic", IDENTITY]


def test_a_clean_boot_reaches_uvicorn(shims):
    result, calls = _run(shims)
    assert result.returncode == 0
    assert calls == [GUARD, "alembic", IDENTITY, "uvicorn"]
