from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path


CHECK_SCRIPT = Path(__file__).resolve().parents[1] / "check.sh"


def _prepare_check_script(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    script = project_dir / "check.sh"
    shutil.copyfile(CHECK_SCRIPT, script)
    script.chmod(0o755)

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    calls = tmp_path / "tool-calls.log"
    for name in ("python3", "pytest"):
        tool = fake_bin / name
        tool.write_text(
            '#!/bin/sh\nprintf "%s %s\\n" "$0" "$*" >> "$FAKE_TOOL_LOG"\nexit 0\n',
            encoding="utf-8",
        )
        tool.chmod(0o755)

    env = os.environ.copy()
    env.pop("DATA_DIR", None)
    env.pop("PYTEST_ADDOPTS", None)
    env["PATH"] = str(fake_bin) + os.pathsep + env["PATH"]
    env["FAKE_TOOL_LOG"] = str(calls)
    env["TMPDIR"] = str(tmp_path)
    return script, calls, env


def _pytest_invocation(calls: Path) -> str:
    for line in calls.read_text(encoding="utf-8").splitlines():
        if " -m pytest " in line:
            return line
    raise AssertionError("check.sh did not invoke pytest")


def test_check_exits_if_it_cannot_enter_its_project_directory(tmp_path):
    script, calls, env = _prepare_check_script(tmp_path)
    result = subprocess.run(
        [
            "bash",
            "-c",
            'cd() { return 1; }\nsource "$1"',
            "bash",
            str(script),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "==>" not in result.stdout
    assert not calls.exists()


def test_check_uses_auto_workers_by_default(tmp_path):
    script, calls, env = _prepare_check_script(tmp_path)
    result = subprocess.run(
        [str(script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "-n auto --dist=loadgroup" in _pytest_invocation(calls)


def test_check_honors_configured_worker_count(tmp_path):
    script, calls, env = _prepare_check_script(tmp_path)
    env["CHECK_WORKERS"] = "2"
    result = subprocess.run(
        [str(script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "-n 2 --dist=loadgroup" in _pytest_invocation(calls)


def test_check_can_disable_workers(tmp_path):
    script, calls, env = _prepare_check_script(tmp_path)
    env["CHECK_WORKERS"] = "0"
    result = subprocess.run(
        [str(script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    invocation = _pytest_invocation(calls)
    assert " -n " not in invocation
    assert " --dist=loadgroup" not in invocation


def test_check_exits_if_it_cannot_create_temporary_data_directory(tmp_path):
    script, calls, env = _prepare_check_script(tmp_path)
    env["TMPDIR"] = str(tmp_path / "missing-temp-root")
    result = subprocess.run(
        [str(script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "==>" not in result.stdout
    assert not calls.exists()
