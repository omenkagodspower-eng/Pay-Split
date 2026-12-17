"""The scheduler workflow must fail loudly, and must not leak its secret.

A missing secret used to exit 0, so every run was green while no tick was ever
delivered. These tests execute the workflow's own ``run`` script, extracted from the
YAML, rather than restating it: a copy of the logic would pass even after the real
script regressed.

Nothing here contacts GitHub or the deployed service. ``curl`` is replaced with a
shim that records its arguments.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "scheduler.yml"
SECRET = "test-internal-job-secret-value"
BASE_URL = "https://paysplit.example.test"

_CURL_SHIM = """#!/bin/sh
printf '%s\\n' "$@" > "$CURL_ARGS"
exit 0
"""


def _workflow() -> dict:
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return document


def _on(document: dict) -> dict:
    # PyYAML reads the unquoted key ``on`` as the boolean True.
    return document.get("on") or document.get(True)


def _step() -> dict:
    return _workflow()["jobs"]["tick"]["steps"][0]


@pytest.fixture
def curl_shim(tmp_path: Path) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    shim = bindir / "curl"
    shim.write_text(_CURL_SHIM, encoding="utf-8")
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bindir


def _run(tmp_path: Path, curl_bindir: Path, **env: str):
    script = tmp_path / "tick.sh"
    script.write_text(_step()["run"], encoding="utf-8")
    args_log = tmp_path / "curl-args.txt"
    environment = {
        "PATH": f"{curl_bindir}{os.pathsep}{os.environ['PATH']}",
        "HOME": os.environ.get("HOME", "/tmp"),
        "CURL_ARGS": str(args_log),
        **env,
    }
    result = subprocess.run(
        ["sh", str(script)], env=environment, capture_output=True, text=True, timeout=60
    )
    args = args_log.read_text(encoding="utf-8").splitlines() if args_log.exists() else []
    return result, args


def test_a_missing_base_url_fails_the_run(tmp_path, curl_shim):
    result, args = _run(tmp_path, curl_shim, INTERNAL_JOB_SECRET=SECRET)
    assert result.returncode != 0
    assert "must both be set" in result.stdout + result.stderr
    assert args == []


def test_a_missing_internal_secret_fails_the_run(tmp_path, curl_shim):
    result, args = _run(tmp_path, curl_shim, BASE_URL=BASE_URL)
    assert result.returncode != 0
    assert "must both be set" in result.stdout + result.stderr
    assert args == []


def test_configured_secrets_drive_one_authenticated_tick(tmp_path, curl_shim):
    result, args = _run(tmp_path, curl_shim, BASE_URL=BASE_URL, INTERNAL_JOB_SECRET=SECRET)
    assert result.returncode == 0
    joined = "\n".join(args)
    assert f"{BASE_URL}/api/v1/internal/jobs/tick" in joined
    assert "-X" in joined and "POST" in joined
    assert f"X-Internal-Secret: {SECRET}" in joined


def test_the_secret_is_never_printed(tmp_path, curl_shim):
    """Passed as a header argument, never echoed to the log."""
    result, _ = _run(tmp_path, curl_shim, BASE_URL=BASE_URL, INTERNAL_JOB_SECRET=SECRET)
    assert SECRET not in result.stdout
    assert SECRET not in result.stderr


def test_the_run_is_bounded_and_retried():
    script = _step()["run"]
    assert "--retry 4" in script
    assert "--retry-delay 15" in script
    assert "--retry-connrefused" in script
    assert "--max-time 120" in script
    assert "set -eu" in script


def test_the_schedule_and_concurrency_are_configured():
    document = _workflow()
    schedule = _on(document)["schedule"]
    assert schedule == [{"cron": "*/10 * * * *"}]
    assert document["concurrency"]["group"] == "scheduler-tick"
    assert document["concurrency"]["cancel-in-progress"] is False
    assert document["jobs"]["tick"]["timeout-minutes"] == 15


def test_the_workflow_reads_the_two_documented_secrets():
    env = _step()["env"]
    assert env["BASE_URL"] == "${{ secrets.PAYSPLIT_BASE_URL }}"
    assert env["INTERNAL_JOB_SECRET"] == "${{ secrets.INTERNAL_JOB_SECRET }}"


def test_the_job_timeout_covers_the_retry_budget():
    """A job that dies before curl finishes reports nothing useful."""
    script = _step()["run"]
    retries = int(re.search(r"--retry (\d+)", script).group(1))
    delay = int(re.search(r"--retry-delay (\d+)", script).group(1))
    per_attempt = int(re.search(r"--max-time (\d+)", script).group(1))
    attempts = retries + 1
    worst_case = attempts * per_attempt + retries * delay
    job_seconds = _workflow()["jobs"]["tick"]["timeout-minutes"] * 60
    assert (
        job_seconds > worst_case
    ), f"job timeout {job_seconds}s does not exceed the {worst_case}s retry budget"
