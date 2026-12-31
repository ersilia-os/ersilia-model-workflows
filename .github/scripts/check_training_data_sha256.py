"""Check that the training data files in eosvc match the model's record.

Every endpoint or library of ``model/framework/fit/training_data/training_data.json``
that has a ``file`` also gives the ``sha256`` of that file. When eosvc uploads the
file, it writes the same value on the S3 object as user metadata (header
``x-amz-meta-sha256``). This script compares the two with one unsigned HEAD request
per file, so it needs no credentials and downloads no data.

It fails when a value differs, an object is missing or has no sha256 metadata, an
entry has a ``file`` but no ``sha256``, or a confidential record lists files. It
skips, with a notice, when there is no record, the record is confidential,
``access.json`` makes ``fit`` private (that bucket needs credentials) or the record
lists no files.

Usage::

    python check_training_data_sha256.py [MODEL_DIR]

MODEL_DIR is the root of a model repository (default: the current folder). As in
eosvc, the S3 prefix is ``EVC_REPO_NAME`` when set, otherwise the name of MODEL_DIR.
Exit status: 0 when every file matches or the check is skipped, 1 otherwise.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# eosvc keeps model/framework/fit here unless access.json makes it private
# (AccessPolicy.bucket_for), under the key <repo name>/<path in the repo>.
BUCKET = "eosvc-models-public"
BUCKET_URL = f"https://{BUCKET}.s3.amazonaws.com"
TRAINING_DATA = "model/framework/fit/training_data"
RECORD = f"{TRAINING_DATA}/training_data.json"
ATTEMPTS = 3
FIX_HINT = (
    "To fix a mismatch, a missing object or missing metadata, write the sha256 of "
    'the right file after its "file" in training_data.json and upload that file '
    "with a current eosvc, which writes the same value on the object."
)


def annotate(level: str, message: str) -> None:
    """Print a GitHub Actions annotation.

    Parameters
    ----------
    level : str
        ``notice``, ``warning`` or ``error``.
    message : str
        Text of the annotation.
    """
    # File names come from the record; escaping keeps a newline in one from
    # starting another workflow command.
    message = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::{level} title=Training data sha256::{message}")


def head_sha256(key: str) -> tuple[str | None, str | None]:
    """Read the sha256 metadata of one object in the public eosvc bucket.

    Parameters
    ----------
    key : str
        Full S3 key of the object.

    Returns
    -------
    tuple of (str or None, str or None)
        The x-amz-meta-sha256 value (None when the object has none) and an error
        message (None when the object could be read).
    """
    url = f"{BUCKET_URL}/{urllib.parse.quote(key)}"
    where = f"s3://{BUCKET}/{key}"
    for attempt in range(1, ATTEMPTS + 1):
        try:
            request = urllib.request.Request(url, method="HEAD")
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.headers.get("x-amz-meta-sha256"), None
        except urllib.error.HTTPError as e:
            # Anonymous users cannot list every prefix, so S3 answers 403 rather
            # than 404 for a missing key there.
            if e.code in (403, 404):
                return None, f"not found at {where} (HTTP {e.code})"
            if e.code < 500:
                return None, f"HTTP {e.code} from {where}"
            error = f"HTTP {e.code} from {where}"
        except OSError as e:  # URLError, timeouts and dropped connections
            error = f"could not reach {where} ({getattr(e, 'reason', e)})"
        # S3 and the network fail now and then; retrying avoids a red job that
        # says nothing about the record.
        if attempt < ATTEMPTS:
            time.sleep(2 * attempt)
    return None, f"{error} after {ATTEMPTS} attempts; re-run the job"


def fit_is_private(model_dir: Path) -> bool:
    """Tell whether access.json makes model/framework/fit private.

    Parameters
    ----------
    model_dir : Path
        Root of the model repository.

    Returns
    -------
    bool
        True when ``fit`` is private. As in eosvc, a missing ``fit`` is public and
        the value is read case-insensitively.

    Raises
    ------
    ValueError
        If access.json is not valid JSON.
    """
    path = model_dir / "access.json"
    if not path.exists():
        return False
    access = json.loads(path.read_text(encoding="utf-8"))
    return str(access.get("fit", "public")).strip().lower() == "private"


def check(model_dir: Path) -> list[str]:
    """Compare the sha256 values of a training data record with eosvc.

    Parameters
    ----------
    model_dir : Path
        Root of the model repository.

    Returns
    -------
    list of str
        One message per problem; empty when every file matches or the check does
        not apply (a notice then says why).
    """
    record_path = model_dir / RECORD
    if not record_path.exists():
        annotate("notice", f"No {RECORD}; nothing to check.")
        return []
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except ValueError as e:
        return [f"{RECORD} is not valid JSON: {e}"]
    if not isinstance(record, dict):
        return [f"{RECORD} must hold a JSON object"]
    entries = [
        entry
        for section in ("endpoints", "libraries")
        for entry in record.get(section) or []
        if isinstance(entry, dict) and entry.get("file")
    ]

    if record.get("status") == "confidential":
        # Nothing in a public record may describe the data of a confidential model.
        if entries:
            return [f"the record is confidential but lists {len(entries)} file(s)"]
        annotate("notice", "The record is confidential; nothing to check.")
        return []
    try:
        private = fit_is_private(model_dir)
    except ValueError as e:
        return [f"access.json is not valid JSON: {e}"]
    if private:
        annotate(
            "notice", "access.json makes fit private, which this check cannot read."
        )
        return []
    if not entries:
        annotate("notice", "The record lists no files; nothing to check.")
        return []

    problems = []
    # Several entries may share one file (a derived endpoint points at the file
    # of the one it comes from), so each file is checked once.
    expected: dict[str, str] = {}
    for entry in entries:
        file, sha256 = str(entry["file"]), entry.get("sha256")
        if not sha256:
            problems.append(f'{file}: no "sha256" after "file" in training_data.json')
        elif expected.setdefault(file, sha256) != sha256:
            problems.append(f"{file}: listed twice with different sha256 values")

    repo = os.environ.get("EVC_REPO_NAME", "").strip() or model_dir.resolve().name
    keys = [f"{repo}/{TRAINING_DATA}/{file}" for file in expected]
    # A few records list hundreds of files; parallel requests keep this to seconds.
    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(head_sha256, keys))
    for (file, sha256), (found, error) in zip(expected.items(), results, strict=True):
        if error:
            problems.append(f"{file}: {error}")
        elif not found:
            problems.append(f"{file}: the object in eosvc has no sha256 metadata")
        elif found.strip().lower() != sha256:
            problems.append(
                f"{file}: sha256 is {sha256} in training_data.json but {found} in eosvc"
            )
    if not problems:
        print(f"All {len(keys)} training data file(s) match s3://{BUCKET}/{repo}/.")
    return problems


def main() -> int:
    """Run the check on the folder given as argument (default: current folder).

    Returns
    -------
    int
        0 when every file matches or the check is skipped, 1 otherwise.
    """
    model_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
    problems = check(model_dir)
    for problem in problems:
        annotate("error", problem)
    if problems:
        print(f"{len(problems)} problem(s). {FIX_HINT}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
