"""Runs an analytical holdout corpus through the product's own answer path
and scores it (plan item 2.8; TAL-GAP-004 §2-3). Format and scoring:
scripts/_holdout.py.

    uv run python -m scripts.run_holdout <tasks.jsonl> --account-id <uuid> --principal-id <uuid>
        [--out results.json] [--examples]

- The task file must live outside this repository: the holdout is QA-held
  and withheld from tuning. --examples allows the in-repo format examples
  (tests/fixtures/holdout_examples.jsonl), whose result never qualifies.
- Each task is asked as the given principal - a dedicated test principal,
  never a customer's - in a new conversation, through
  compose_and_persist_research_answer: the function POST /api/v1/research
  and the research worker both call, AI composition included. Rights, PDP
  and evidence checks are that principal's, exactly as in the app.
- A critical task runs 5 times; every attempt is kept in --out.
- A question with more than one part goes to a research run in the chat;
  that path is not wired in here yet, so such a task is BLOCKED and says so
  (never quietly asked as a single question).

Exit 0 only for a qualifying corpus that passes every gate; 1 otherwise.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import datetime as dt
import json
import sys
import uuid
from pathlib import Path

from scripts import _holdout as holdout

REPO_ROOT = Path(__file__).resolve().parents[2]


def _inside_repo(path: Path) -> bool:
    try:
        path.resolve().relative_to(REPO_ROOT)
    except ValueError:
        return False
    return True


async def _ask(
    task: holdout.HoldoutTask, *, account_id: uuid.UUID, principal_id: uuid.UUID
) -> holdout.Answer:
    from app.core.db import get_session_factory
    from app.core.http_client import get_http_client
    from app.modules.api.v1.research import compose_and_persist_research_answer
    from app.modules.identity.service import apply_rls_context
    from app.modules.research.keys import get_key_wrapper
    from app.modules.research.service import account_dek, create_conversation

    factory = get_session_factory()
    async with factory() as session:
        await apply_rls_context(session, account_id=account_id, principal_id=principal_id)
        dek = await account_dek(session, account_id=account_id, wrapper=get_key_wrapper())
        conversation = await create_conversation(
            session,
            account_id=account_id,
            principal_id=principal_id,
            model="talvrin-go",
            title=f"Holdout {task.task_id}",
            dek=dek,
        )
        out = await compose_and_persist_research_answer(
            session,
            account_id=account_id,
            principal_id=principal_id,
            conversation_id=conversation.id,
            query=task.question,
            model=None,
            dek=dek,
            http=get_http_client(),
            request_id=f"holdout-{task.task_id}-{uuid.uuid4().hex[:8]}",
        )
        await session.commit()
    return holdout.Answer(
        text=out.text,
        fact_rows=tuple((str(a), str(b)) for a, b in (out.facts.rows if out.facts else [])),
        citation_count=len(out.citations),
    )


async def run(
    tasks: list[holdout.HoldoutTask],
    *,
    account_id: uuid.UUID,
    principal_id: uuid.UUID,
    answers: dict[tuple[str, int], dict[str, object]] | None = None,
) -> list[holdout.Attempt]:
    """`answers`, when given, receives every attempt's answer as shown in the
    chat, so reviewers judge exactly what was produced (all attempts kept)."""
    from app.modules.research.runs.planner import split_question

    attempts: list[holdout.Attempt] = []
    for task in tasks:
        repeats = holdout.CRITICAL_REPEATS if task.critical else 1
        for attempt in range(1, repeats + 1):
            if len(split_question(task.question)) > 1:
                attempts.append(
                    holdout.grade(
                        task,
                        None,
                        attempt,
                        error="a multi-part question goes to a research run, not wired in yet",
                    )
                )
                continue
            try:
                answer = await asyncio.wait_for(
                    _ask(task, account_id=account_id, principal_id=principal_id), timeout=180
                )
            except Exception as exc:  # noqa: BLE001 - one task must not stop the corpus
                attempts.append(
                    holdout.grade(task, None, attempt, error=f"{type(exc).__name__}: {exc}"[:300])
                )
                continue
            attempts.append(holdout.grade(task, answer, attempt))
            if answers is not None:
                answers[(task.task_id, attempt)] = {
                    "text": answer.text,
                    "fact_rows": [list(row) for row in answer.fact_rows],
                    "citation_count": answer.citation_count,
                }
            print(
                f"[{attempts[-1].status}] {task.task_id} #{attempt}"
                + (f": {'; '.join(attempts[-1].reasons)}" if attempts[-1].reasons else "")
            )
    return attempts


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("tasks", type=Path)
    parser.add_argument("--account-id", type=uuid.UUID, required=True)
    parser.add_argument("--principal-id", type=uuid.UUID, required=True)
    parser.add_argument("--out", type=Path)
    parser.add_argument(
        "--examples",
        action="store_true",
        help="allow a task file inside the repository (format examples only)",
    )
    args = parser.parse_args()

    if _inside_repo(args.tasks) and not args.examples:
        print(
            "The holdout must be kept outside this repository (it is withheld from "
            "tuning). Pass --examples only to run the format examples."
        )
        sys.exit(2)
    with args.tasks.open(encoding="utf-8") as handle:
        try:
            tasks = holdout.load_tasks(handle)
        except holdout.TaskError as exc:
            print(f"Task file rejected: {exc}")
            sys.exit(2)

    digest = holdout.corpus_hash(args.tasks)
    started = dt.datetime.now(dt.UTC)
    print(f"Corpus {digest[:16]}: {len(tasks)} tasks, started {started.isoformat()}")
    answers: dict[tuple[str, int], dict[str, object]] = {}
    attempts = asyncio.run(
        run(tasks, account_id=args.account_id, principal_id=args.principal_id, answers=answers)
    )
    report = holdout.score(tasks, attempts)
    print()
    print(holdout.render(report))

    if args.out:
        args.out.write_text(
            json.dumps(
                {
                    "corpus_sha256": digest,
                    "started_at": started.isoformat(),
                    "finished_at": dt.datetime.now(dt.UTC).isoformat(),
                    "attempts": [
                        {**dataclasses.asdict(a), "answer": answers.get((a.task_id, a.attempt))}
                        for a in attempts
                    ],
                    "gates": report.gates,
                    "qualifying_corpus": report.qualifying_corpus,
                    "corpus_shortfalls": list(report.corpus_shortfalls),
                    "passed": report.passed,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    sys.exit(0 if report.passed else 1)


if __name__ == "__main__":
    main()
