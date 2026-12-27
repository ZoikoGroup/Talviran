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
- A question with more than one part (runs/planner.split_question, which
  the chat's questionParts.ts mirrors) is asked as a research run, as the
  chat does: runs.create_run (model planning only when
  RESEARCH_RUN_MODEL_PLANNING is on, as in POST /research/runs), driven to
  a finished state in this process by the worker's own planning and
  executor code, and graded on the messages the run wrote, read by the
  message ids its finish event records - never by position. The monthly
  research-run quota is not applied: it is commercial, not analytical.

Exit 0 only for a qualifying corpus that passes every gate; 1 otherwise.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import datetime as dt
import json
import re
import sys
import uuid
from pathlib import Path
from typing import Any

from scripts import _holdout as holdout

REPO_ROOT = Path(__file__).resolve().parents[2]


def _inside_repo(path: Path) -> bool:
    try:
        path.resolve().relative_to(REPO_ROOT)
    except ValueError:
        return False
    return True


_METADATA = re.compile(r"\n*<!--METADATA\n(.*?)\n-->\s*$", re.S)


def message_answer(content: str) -> tuple[str, list[tuple[str, str]], int]:
    """A stored assistant message as the chat shows it: its text, its facts
    rows and its number of citations (research.service.answer_message_content
    keeps the last two in a trailing METADATA comment)."""
    match = _METADATA.search(content)
    if match is None:
        return content, [], 0
    metadata = json.loads(match.group(1))
    rows = [(str(a), str(b)) for a, b in (metadata.get("facts") or {}).get("rows", [])]
    return content[: match.start()], rows, len(metadata.get("citations") or [])


def run_answer(contents: list[str]) -> holdout.Answer:
    """One answer from a run's part messages, in the run's own order."""
    texts: list[str] = []
    rows: list[tuple[str, str]] = []
    citations = 0
    for content in contents:
        text, part_rows, part_citations = message_answer(content)
        texts.append(text)
        rows.extend(part_rows)
        citations += part_citations
    return holdout.Answer(
        text="\n\n".join(texts), fact_rows=tuple(rows), citation_count=citations
    )


async def _ask_as_run(
    session: Any,
    task: holdout.HoldoutTask,
    *,
    account_id: uuid.UUID,
    principal_id: uuid.UUID,
    conversation_id: uuid.UUID,
    dek: bytes,
) -> holdout.Answer:
    from app.core.config import get_settings
    from app.core.http_client import get_http_client
    from app.modules.ai_gateway.gateway import configured_api_keys
    from app.modules.identity.service import apply_rls_context
    from app.modules.research.runs import executor
    from app.modules.research.runs import service as runs
    from app.modules.research.runs.planning import plan_received_run
    from app.modules.research.service import list_messages

    run = await runs.create_run(
        session,
        account_id=account_id,
        principal_id=principal_id,
        conversation_id=conversation_id,
        question=task.question,
        dek=dek,
        idempotency_key=f"holdout-{task.task_id}-{uuid.uuid4().hex}",
        defer_planning=get_settings().research_run_model_planning,
    )
    await session.commit()
    if run.state == runs.RECEIVED:
        await apply_rls_context(session, account_id=account_id, principal_id=principal_id)
        await plan_received_run(
            session,
            run_id=run.id,
            account_id=account_id,
            principal_id=principal_id,
            dek=dek,
            http=get_http_client(),
            api_keys=configured_api_keys(),
        )
    while True:
        await executor.drive_run(
            session,
            run_id=run.id,
            account_id=account_id,
            principal_id=principal_id,
            dek=dek,
            http=get_http_client(),
        )
        await apply_rls_context(session, account_id=account_id, principal_id=principal_id)
        current = await runs.get_run(session, run_id=run.id)
        await session.commit()
        if current is None:
            raise RuntimeError(f"research run {run.id} disappeared")
        if current.state in runs.TERMINAL_STATES:
            break
        await asyncio.sleep(1)  # a retry waiting out its backoff

    await apply_rls_context(session, account_id=account_id, principal_id=principal_id)
    events = await runs.list_events(session, run_id=run.id, limit=10_000)
    finish = next((e for e in reversed(events) if e.kind == f"RUN_{current.state}"), None)
    message_ids = [m for m in (finish.detail.get("message_ids") or []) if m] if finish else []
    if not message_ids:
        reason = current.reason_code or "no reason recorded"
        return holdout.Answer(text=f"The research run ended {current.state} ({reason}).")
    by_id = {
        str(m.id): m.content
        for m in await list_messages(session, conversation_id=conversation_id, dek=dek)
    }
    await session.commit()
    return run_answer([by_id[m] for m in message_ids if m in by_id])


async def _ask(
    task: holdout.HoldoutTask, *, account_id: uuid.UUID, principal_id: uuid.UUID
) -> holdout.Answer:
    from app.core.db import get_session_factory
    from app.core.http_client import get_http_client
    from app.modules.api.v1.research import compose_and_persist_research_answer
    from app.modules.identity.service import apply_rls_context
    from app.modules.research.keys import get_key_wrapper
    from app.modules.research.runs.planner import split_question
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
        if len(split_question(task.question)) > 1:
            return await _ask_as_run(
                session,
                task,
                account_id=account_id,
                principal_id=principal_id,
                conversation_id=conversation.id,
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
    attempts: list[holdout.Attempt] = []
    for task in tasks:
        repeats = holdout.CRITICAL_REPEATS if task.critical else 1
        for attempt in range(1, repeats + 1):
            try:
                # A run's own deadline is 180 s; allow for planning around it.
                answer = await asyncio.wait_for(
                    _ask(task, account_id=account_id, principal_id=principal_id), timeout=240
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
