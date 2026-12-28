"""scripts/verify_restore.py (V35): the cross-store checks a restore drill
relies on - rows whose stored file is missing, cut short or altered."""

import datetime as dt
import hashlib
from pathlib import Path

from scripts.verify_restore import ArtifactRow, check_artifacts, measure


def _row(content: bytes, name: str | None = None, *, length: int | None = None) -> ArtifactRow:
    sha = hashlib.sha256(content).hexdigest()
    return ArtifactRow(
        id=name or sha[:8],
        sha256=sha,
        storage_ref=f"local-fs://{sha}",
        byte_length=len(content) if length is None else length,
    )


def test_a_restore_with_every_file_present_passes(tmp_path: Path) -> None:
    rows = [_row(b"one"), _row(b"two")]
    for content in (b"one", b"two"):
        (tmp_path / hashlib.sha256(content).hexdigest()).write_bytes(content)

    result = check_artifacts(rows, tmp_path, verify_hash=True)
    assert (result.checked, result.problems) == (2, [])


def test_a_missing_or_cut_short_file_is_named(tmp_path: Path) -> None:
    present = _row(b"present")
    (tmp_path / present.sha256).write_bytes(b"present")
    missing = _row(b"missing", "row-missing")
    short = _row(b"full content", "row-short")
    (tmp_path / short.sha256).write_bytes(b"full")

    result = check_artifacts([present, missing, short], tmp_path, verify_hash=False)
    problems = result.problems

    assert result.checked == 3
    assert len(problems) == 2
    assert "row-missing" in problems[0] and "missing" in problems[0]
    assert "row-short" in problems[1] and "4 bytes" in problems[1]


def test_a_same_size_altered_file_is_caught_only_with_hash(tmp_path: Path) -> None:
    row = _row(b"abc", "row-altered")
    (tmp_path / row.sha256).write_bytes(b"xyz")

    assert check_artifacts([row], tmp_path, verify_hash=False).problems == []
    problems = check_artifacts([row], tmp_path, verify_hash=True).problems
    assert len(problems) == 1 and "sha256" in problems[0]


def test_rows_recorded_without_a_stored_copy_are_counted_not_failed(tmp_path: Path) -> None:
    rows = [
        ArtifactRow(id="a", sha256="0" * 64, storage_ref="dev-live://boe", byte_length=1),
        ArtifactRow(id="b", sha256="1" * 64, storage_ref="dev-live://fedinvest", byte_length=1),
        ArtifactRow(id="c", sha256="2" * 64, storage_ref="dev-fixture://dmo", byte_length=1),
    ]

    result = check_artifacts(rows, tmp_path, verify_hash=True)

    assert result.problems == [] and result.checked == 0
    assert result.never_stored == {"dev-live": 2, "dev-fixture": 1}


def test_rpo_and_rto_are_measured_from_the_checkpoint() -> None:
    checkpoint = dt.datetime(2027, 1, 5, 1, 0, tzinfo=dt.UTC)
    notes = measure(
        checkpoint,
        incident_at=dt.datetime(2027, 1, 5, 9, 0, tzinfo=dt.UTC),
        restore_started_at=dt.datetime(2027, 1, 5, 9, 20, tzinfo=dt.UTC),
        now=dt.datetime(2027, 1, 5, 11, 50, tzinfo=dt.UTC),
    )

    assert "8:00:00" in notes[1]
    assert "2:30:00" in notes[2]


def test_an_empty_restore_says_so() -> None:
    notes = measure(
        None, incident_at=None, restore_started_at=None, now=dt.datetime.now(dt.UTC)
    )
    assert notes == ["Checkpoint: the restored database has recorded nothing"]
