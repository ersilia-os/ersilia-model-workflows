"""Tests for .github/scripts/check_training_data_sha256.py, with S3 replaced by a fake.

Run from the repository root with: python -m pytest tests
"""

from __future__ import annotations

import email.message
import importlib.util
import json
import sys
import urllib.error
from pathlib import Path

import pytest

# .github/scripts is not a package, so load the script by path.
SCRIPT = Path(__file__).parents[1] / ".github/scripts/check_training_data_sha256.py"
spec = importlib.util.spec_from_file_location("check_training_data_sha256", SCRIPT)
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

MODEL = "eos1abc"
SHA_A = "a" * 64
SHA_B = "b" * 64
PREFIX = f"{check.BUCKET_URL}/{MODEL}/model/framework/fit/training_data/"
LOCATION = f"s3://eosvc-models-public/{MODEL}/model/framework/fit/training_data/"


class FakeResponse:
    """The part of an HTTP response that the script reads."""

    def __init__(self, sha256: str | None) -> None:
        self.headers = email.message.Message()
        if sha256 is not None:
            # S3 sends header names in mixed case; the lookup must not depend on it.
            self.headers["X-Amz-Meta-Sha256"] = sha256

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


class FakeS3:
    """Stand in for urlopen, answering HEAD requests from a dictionary.

    ``objects`` maps a file path (relative to training_data/) to its sha256
    metadata, to None (no metadata), to an HTTP status code or to an exception.
    A list gives one answer per attempt. Paths not in the dictionary answer 404.
    """

    def __init__(self, objects: dict | None = None) -> None:
        self.objects = objects or {}
        self.urls: list[str] = []

    def __call__(self, request, timeout: float) -> FakeResponse:
        """Answer one request as S3 would."""
        assert request.get_method() == "HEAD"
        self.urls.append(request.full_url)
        answer = self.objects.get(request.full_url.removeprefix(PREFIX), 404)
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, int):
            headers = email.message.Message()
            raise urllib.error.HTTPError(request.full_url, answer, "", headers, None)
        return FakeResponse(answer)


@pytest.fixture(autouse=True)
def no_env_no_sleep(monkeypatch):
    monkeypatch.delenv("EVC_REPO_NAME", raising=False)
    monkeypatch.setattr(check.time, "sleep", lambda seconds: None)


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / MODEL
    (path / check.TRAINING_DATA).mkdir(parents=True)
    return path


def write(repo, record, access=None):
    text = record if isinstance(record, str) else json.dumps(record)
    (repo / check.RECORD).write_text(text)
    if access is not None:
        (repo / "access.json").write_text(json.dumps(access))


def entry(file, sha256=SHA_A, name="activity"):
    item = {"name": name, "status": "extracted", "file": file}
    if sha256 is not None:
        item["sha256"] = sha256
    return item


def record(*endpoints, libraries=(), status="extracted"):
    return {
        "eos_id": MODEL,
        "status": status,
        "endpoints": list(endpoints),
        "libraries": list(libraries),
    }


def run(monkeypatch, repo, objects=None):
    s3 = FakeS3(objects)
    monkeypatch.setattr(check.urllib.request, "urlopen", s3)
    return check.check(repo), s3.urls


def test_all_files_match(monkeypatch, repo, capsys):
    write(
        repo,
        record(
            entry("data/a.csv"),
            entry("data/a.csv", name="activity_uncertainty"),
            {"name": "rule", "status": "no_training_set"},
            libraries=[entry("data/lib.csv", SHA_B, name="library")],
        ),
        access={"checkpoints": "public", "fit": "public"},
    )
    # The S3 value is compared without surrounding spaces and case.
    objects = {"data/a.csv": SHA_A, "data/lib.csv": f" {SHA_B.upper()} "}
    problems, urls = run(monkeypatch, repo, objects)
    assert problems == []
    # A file shared by two endpoints is checked once.
    assert sorted(urls) == [PREFIX + "data/a.csv", PREFIX + "data/lib.csv"]
    assert "All 2 training data file(s) match" in capsys.readouterr().out


def test_key_is_built_as_eosvc_does(monkeypatch, repo):
    monkeypatch.setenv("EVC_REPO_NAME", " eos9xyz ")
    write(repo, record(entry("data/a b.csv")))
    _, urls = run(monkeypatch, repo)
    assert urls == [
        (
            "https://eosvc-models-public.s3.amazonaws.com/"
            "eos9xyz/model/framework/fit/training_data/data/a%20b.csv"
        )
    ]


def test_mismatch_fails_with_both_values(monkeypatch, repo):
    write(repo, record(entry("data/a.csv", SHA_A)))
    problems, _ = run(monkeypatch, repo, {"data/a.csv": SHA_B})
    assert problems == [
        f"data/a.csv: sha256 is {SHA_A} in training_data.json but {SHA_B} in eosvc"
    ]


@pytest.mark.parametrize("code", [403, 404])
def test_missing_object_fails(monkeypatch, repo, code):
    write(repo, record(entry("data/a.csv")))
    problems, urls = run(monkeypatch, repo, {"data/a.csv": code})
    assert problems == [f"data/a.csv: not found at {LOCATION}data/a.csv (HTTP {code})"]
    assert len(urls) == 1


def test_object_without_metadata_fails(monkeypatch, repo):
    write(repo, record(entry("data/a.csv")))
    problems, _ = run(monkeypatch, repo, {"data/a.csv": None})
    assert problems == ["data/a.csv: the object in eosvc has no sha256 metadata"]


def test_client_error_fails_without_retry(monkeypatch, repo):
    write(repo, record(entry("data/a.csv")))
    problems, urls = run(monkeypatch, repo, {"data/a.csv": 400})
    assert problems == [f"data/a.csv: HTTP 400 from {LOCATION}data/a.csv"]
    assert len(urls) == 1


def test_server_error_is_retried(monkeypatch, repo):
    write(repo, record(entry("data/a.csv"), entry("data/b.csv", name="b")))
    objects = {"data/a.csv": [503, SHA_A], "data/b.csv": [500, 500, 500]}
    problems, urls = run(monkeypatch, repo, objects)
    assert problems == [
        (
            f"data/b.csv: HTTP 500 from {LOCATION}data/b.csv after 3 attempts; "
            "re-run the job"
        )
    ]
    assert len(urls) == 5


@pytest.mark.parametrize(
    "error", [urllib.error.URLError("timed out"), TimeoutError("timed out")]
)
def test_network_error_is_retried_then_fails(monkeypatch, repo, error):
    write(repo, record(entry("data/a.csv")))
    problems, urls = run(monkeypatch, repo, {"data/a.csv": [error] * 3})
    assert problems == [
        (
            f"data/a.csv: could not reach {LOCATION}data/a.csv (timed out) "
            "after 3 attempts; re-run the job"
        )
    ]
    assert len(urls) == 3


def test_file_without_sha256_or_with_two_values_fails(monkeypatch, repo):
    write(
        repo,
        record(
            entry("data/a.csv", None),
            entry("data/b.csv", SHA_A, name="b"),
            entry("data/b.csv", SHA_B, name="b_uncertainty"),
        ),
    )
    problems, urls = run(monkeypatch, repo, {"data/b.csv": SHA_A})
    assert problems == [
        'data/a.csv: no "sha256" after "file" in training_data.json',
        "data/b.csv: listed twice with different sha256 values",
    ]
    # Without a sha256 there is nothing to compare, so no request is sent.
    assert urls == [PREFIX + "data/b.csv"]


@pytest.mark.parametrize(
    "content, access, notice",
    [
        (None, None, "No model/framework/fit/training_data/training_data.json"),
        ({"eos_id": MODEL, "status": "confidential"}, None, "confidential"),
        (record(entry("data/a.csv")), {"fit": " Private "}, "fit private"),
        (
            record({"name": "lib", "status": "pointer"}, status="pointers_only"),
            None,
            "lists no files",
        ),
    ],
    ids=["no record", "confidential", "private fit", "no files"],
)
def test_skips_with_a_notice(monkeypatch, repo, capsys, content, access, notice):
    if content is not None:
        write(repo, content, access)
    problems, urls = run(monkeypatch, repo)
    assert problems == []
    assert urls == []
    out = capsys.readouterr().out
    assert out.startswith("::notice ")
    assert notice in out


def test_confidential_record_with_files_fails(monkeypatch, repo):
    write(repo, record(entry("data/a.csv"), status="confidential"))
    problems, urls = run(monkeypatch, repo)
    assert problems == ["the record is confidential but lists 1 file(s)"]
    assert urls == []


def test_invalid_json_fails(monkeypatch, repo):
    write(repo, "{not json")
    problems, _ = run(monkeypatch, repo)
    assert problems[0].startswith(f"{check.RECORD} is not valid JSON")

    write(repo, record(entry("data/a.csv")))
    (repo / "access.json").write_text("{")
    problems, _ = run(monkeypatch, repo)
    assert problems[0].startswith("access.json is not valid JSON")


def test_main_exit_status_and_escaped_annotations(monkeypatch, repo, capsys):
    # A newline in a file name must not start a workflow command of its own.
    write(repo, record(entry("data/a.csv\n::warning::x")))
    monkeypatch.setattr(check.urllib.request, "urlopen", FakeS3())
    monkeypatch.setattr(sys, "argv", ["check", str(repo)])
    assert check.main() == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("::error title=Training data sha256::data/a.csv%0A")
    assert lines[1].startswith("1 problem(s). To fix a mismatch")

    (repo / check.RECORD).unlink()
    assert check.main() == 0
