"""Checks a restored Talvrin against itself (V35, TAL-GAP-003 §4-8).

Run it on the recovery machine after restoring the database and the stored
source files, before anyone is let back in:

    uv run python -m scripts.verify_restore
    uv run python -m scripts.verify_restore --hash \\
        --incident-at 2027-01-05T09:00Z --restore-started-at 2027-01-05T09:20Z

It only reads; it never repairs. It checks:

- the schema is at the newest migration this code ships (a restore from an
  older dump would run new code against an old schema);
- every market.source_artifact row stored on disk (local-fs://) finds its
  file, of the recorded size (and with --hash, the recorded sha256). Rows
  recorded without a stored copy (market ingestion keeps only the hash and
  size of what it fetched) are counted, since there is nothing to restore.
  Rows and files are backed up separately, so a file missing for a row
  means the file backup was taken before the database dump - the evidence
  behind those rows is gone. A spare file with no row is harmless and not
  reported;
- the job queues (scripts/_job_health.py): quarantined jobs and questions
  nobody is answering;
- the checkpoint: the newest time Talvrin recorded anything. With
  --incident-at it prints the data lost (achieved RPO); with
  --restore-started-at the time the restore has taken so far (achieved RTO).
  Both are measured, never judged here: the targets are an owner's decision.

Exit 0 when nothing is wrong, 1 with one PROBLEM: line per finding.
Database integrity inside Postgres (facts, calculations, evidence, rights,
revisions) is held by its own foreign keys and constraints, which a restore
cannot bypass; this script covers what crosses the database's boundary.
"""

import argparse
import asyncio
import datetime as dt
import hashlib
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import get_settings
from app.core.db import get_session_factory
from app.modules.market.models import SourceArtifact
from scripts._job_health import check_job_health

_LOCAL_SCHEME = "local-fs://"
_ALEMBIC_INI = Path(__file__).resolve().parent.parent / "alembic.ini"


@dataclass(frozen=True)
class ArtifactRow:
    id: object
    sha256: str
    storage_ref: str
    byte_length: int


@dataclass
class RestoreReport:
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class ArtifactCheck:
    checked: int = 0
    problems: list[str] = field(default_factory=list)
    #: Rows whose bytes were never kept, by storage_ref scheme. Market
    #: ingestion records each fetch's real sha256 and size under a label
    #: (e.g. dev-live://boe) and keeps no copy, so a restore has nothing to
    #: bring back for them: reported, not a restore failure.
    never_stored: dict[str, int] = field(default_factory=dict)


def check_artifacts(
    rows: Iterable[ArtifactRow], root: Path, *, verify_hash: bool
) -> ArtifactCheck:
    """Pure apart from reading files."""
    result = ArtifactCheck()
    problems = result.problems
    for row in rows:
        if not row.storage_ref.startswith(_LOCAL_SCHEME):
            scheme = row.storage_ref.split("://", 1)[0]
            result.never_stored[scheme] = result.never_stored.get(scheme, 0) + 1
            continue
        result.checked += 1
        path = root / row.storage_ref.removeprefix(_LOCAL_SCHEME)
        if not path.is_file():
            problems.append(f"Source artifact {row.id}: stored file {path.name} is missing")
            continue
        size = path.stat().st_size
        if size != row.byte_length:
            problems.append(
                f"Source artifact {row.id}: stored file is {size} bytes, "
                f"the database records {row.byte_length}"
            )
            continue
        if verify_hash and hashlib.sha256(path.read_bytes()).hexdigest() != row.sha256:
            problems.append(
                f"Source artifact {row.id}: stored file's sha256 does not match the database"
            )
    return result


def measure(
    checkpoint: dt.datetime | None,
    *,
    incident_at: dt.datetime | None,
    restore_started_at: dt.datetime | None,
    now: dt.datetime,
) -> list[str]:
    notes = []
    if checkpoint is None:
        notes.append("Checkpoint: the restored database has recorded nothing")
        return notes
    notes.append(f"Checkpoint (newest recorded time): {checkpoint.isoformat()}")
    if incident_at is not None:
        lost = max(incident_at - checkpoint, dt.timedelta(0))
        notes.append(f"Achieved RPO (data lost before the incident): {lost}")
    if restore_started_at is not None:
        notes.append(f"Achieved RTO so far (restore start to now): {now - restore_started_at}")
    return notes


async def _schema_problems() -> list[str]:
    """The migration table is readable only by the migration role
    (admin_database_url), not the app's restricted role."""
    head = ScriptDirectory.from_config(Config(str(_ALEMBIC_INI))).get_current_head()
    engine = create_async_engine(get_settings().admin_database_url)
    try:
        async with engine.connect() as conn:
            current = (
                await conn.execute(text("SELECT version_num FROM alembic_version"))
            ).scalars().all()
    except SQLAlchemyError as error:
        return [f"Schema: could not read the migration version ({type(error).__name__})"]
    finally:
        await engine.dispose()
    if current != [head]:
        return [f"Schema: database is at {current or 'no revision'}, this code needs {head}"]
    return []


async def _checkpoint(session: AsyncSession) -> dt.datetime | None:
    newest = (
        await session.execute(
            text(
                "SELECT greatest("
                " (SELECT max(retrieved_at) FROM market.source_artifact),"
                " (SELECT max(lower(knowledge_range)) FROM market.accepted_fact))"
            )
        )
    ).scalar_one()
    return newest if isinstance(newest, dt.datetime) else None


async def verify(
    *,
    verify_hash: bool,
    incident_at: dt.datetime | None,
    restore_started_at: dt.datetime | None,
    now: dt.datetime | None = None,
) -> RestoreReport:
    moment = now or dt.datetime.now(dt.UTC)
    report = RestoreReport()
    report.problems += await _schema_problems()
    factory = get_session_factory()
    async with factory() as session:
        rows = [
            ArtifactRow(r.id, r.sha256, r.storage_ref, r.byte_length)
            for r in (
                await session.execute(
                    select(
                        SourceArtifact.id,
                        SourceArtifact.sha256,
                        SourceArtifact.storage_ref,
                        SourceArtifact.byte_length,
                    )
                )
            ).all()
        ]
        checkpoint = await _checkpoint(session)
        facts = (
            await session.execute(text("SELECT count(*) FROM market.accepted_fact"))
        ).scalar_one()
        await session.commit()
    artifacts = check_artifacts(
        rows, Path(get_settings().artifact_storage_root), verify_hash=verify_hash
    )
    report.problems += artifacts.problems
    report.notes.append(
        f"Stored source files checked: {artifacts.checked} "
        f"({'size and sha256' if verify_hash else 'size'})"
    )
    if artifacts.never_stored:
        kinds = ", ".join(f"{k} {v}" for k, v in sorted(artifacts.never_stored.items()))
        report.notes.append(
            f"Source artifacts recorded without a stored copy (nothing to restore): {kinds}"
        )
    report.notes.append(f"Accepted facts: {facts}")
    report.problems += (
        await check_job_health(factory, lookback=dt.timedelta(days=7), now=moment)
    ).problems
    report.notes += measure(
        checkpoint, incident_at=incident_at, restore_started_at=restore_started_at, now=moment
    )
    return report


def _when(value: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError("give a time zone, e.g. 2027-01-05T09:00Z")
    return parsed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--hash", action="store_true", help="also check every file's sha256")
    parser.add_argument("--incident-at", type=_when, help="when the failure happened")
    parser.add_argument("--restore-started-at", type=_when, help="when the restore began")
    args = parser.parse_args()
    report = asyncio.run(
        verify(
            verify_hash=args.hash,
            incident_at=args.incident_at,
            restore_started_at=args.restore_started_at,
        )
    )
    for note in report.notes:
        print(note)
    for problem in report.problems:
        print(f"PROBLEM: {problem}", file=sys.stderr)
    if report.problems:
        sys.exit(1)
    print("Restore check passed.")


if __name__ == "__main__":
    main()
