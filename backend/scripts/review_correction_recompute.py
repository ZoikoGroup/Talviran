"""Review calculations a correction could not recompute (plan item 2.3).

After a material correction the ingestion worker recomputes every
calculation it reached (calculation/correction_recompute.py). One that
stops (its method is not approved, it has no recompute path) or is
blocked by one that stopped is retried on every run, and warned about,
until it goes through or a person reviews it here and keeps the original.
Approving the method (scripts/approve_calculation_spec.py) is the other
way out: the next run then recomputes it.

    uv run python -m scripts.review_correction_recompute list
    uv run python -m scripts.review_correction_recompute keep EVENT_ID RESULT_ID \\
        --reviewer "A. Person" --note "Past spread: no recompute path; original kept."

`keep` is recorded in the audit log, with the reviewer and the note, and
an answer citing the calculation then says it was reviewed.
"""

import argparse
import asyncio
import uuid

from app.core.db import get_session_factory
from app.modules.calculation import correction_recompute
from app.modules.calculation.models import CalculationResult


async def _list() -> None:
    factory = get_session_factory()
    async with factory() as session:
        rows = await correction_recompute.needing_review(session)
        if not rows:
            print("Nothing needs review.")
            return
        for row in rows:
            result = await session.get(CalculationResult, row.calculation_result_id)
            metric = result.metric_id if result is not None else "?"
            print(
                f"{row.correction_event_id} {row.calculation_result_id} {metric} "
                f"{row.outcome} after {row.attempts} attempt(s): {row.reason}"
            )


async def _keep(event_id: uuid.UUID, result_id: uuid.UUID, reviewer: str, note: str) -> None:
    factory = get_session_factory()
    async with factory() as session:
        try:
            await correction_recompute.mark_reviewed(
                session, correction_event_id=event_id, calculation_result_id=result_id,
                note=note, reviewer=reviewer,
            )
        except correction_recompute.NotReviewable as exc:
            raise SystemExit(f"Not reviewed: {exc}") from exc
        await session.commit()
    print(f"Reviewed: {result_id} kept as originally calculated.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="calculations waiting for review")
    keep = sub.add_parser("keep", help="keep the original calculation, with a note")
    keep.add_argument("event_id", type=uuid.UUID)
    keep.add_argument("result_id", type=uuid.UUID)
    keep.add_argument("--reviewer", required=True)
    keep.add_argument("--note", required=True)
    args = parser.parse_args()
    if args.command == "list":
        asyncio.run(_list())
    else:
        asyncio.run(_keep(args.event_id, args.result_id, args.reviewer, args.note))


if __name__ == "__main__":
    main()
