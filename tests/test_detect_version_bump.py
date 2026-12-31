"""Tests for the ``files`` step of .github/scripts/detect_version_bump.py.

Run from the repository root with: python -m pytest tests
"""

from __future__ import annotations

import argparse
import importlib.util
import subprocess
from pathlib import Path

import pytest

# .github/scripts is not a package, so load the script by path.
SCRIPT = Path(__file__).parents[1] / ".github/scripts/detect_version_bump.py"
spec = importlib.util.spec_from_file_location("detect_version_bump", SCRIPT)
detect = importlib.util.module_from_spec(spec)
spec.loader.exec_module(detect)

RECORD = "model/framework/fit/training_data/training_data.json"
CODE = "model/framework/code/main.py"


def git(*args: str) -> str:
    """Run git in the current directory with a fixed identity."""
    return subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def write(path: str, text: str) -> None:
    """Write a file, creating its folders."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text)


@pytest.fixture
def model_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """A model repository with one base commit; returns the base commit."""
    monkeypatch.chdir(tmp_path)
    git("init", "-q")
    write("metadata.yml", "Source: Local\nOutput Consistency: Fixed\n")
    write(RECORD, '{"status": "extracted"}\n')
    write(CODE, "print('hello')\n")
    git("add", ".")
    git("commit", "-q", "-m", "base")
    return git("rev-parse", "HEAD")


def classify(base: str) -> dict:
    """Run the ``files`` step against ``base``."""
    return detect.cmd_files(argparse.Namespace(base=base))


def test_record_only_needs_no_release(model_repo: str) -> None:
    write(RECORD, '{"status": "partial"}\n')
    git("commit", "-q", "-am", "update the record")
    result = classify(model_repo)
    assert result["bump"] == "none"
    assert result["needs_run"] is False
    assert result["reasons"] == []


def test_record_with_code_is_still_minor(model_repo: str) -> None:
    write(RECORD, '{"status": "partial"}\n')
    write(CODE, "print('hello again')\n")
    git("commit", "-q", "-am", "update the record and the code")
    result = classify(model_repo)
    assert result["bump"] == "minor"
    assert result["needs_run"] is True
    assert result["reasons"] == [f"minor: {CODE} (code, dependencies or checkpoints)"]
