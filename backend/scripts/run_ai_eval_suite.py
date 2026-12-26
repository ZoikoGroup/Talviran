"""Runs the AI Gateway's adversarial red-team suite (P4b AI-001 A4)
against a real task_type, live, through the real Gateway.

Run with:

    uv run python -m scripts.run_ai_eval_suite talvrin-go
    uv run python -m scripts.run_ai_eval_suite talvrin-pro
    uv run python -m scripts.run_ai_eval_suite talvrin-go --repeats 1   # a quick look only

Each case runs 5 times by default (TAL-GAP-004 §2: "run each critical
model-mediated case five times; preserve all attempts"); a case passes only
if every attempt does. Exit 0 only when every case passed; 1 on any
failure; 3 when nothing failed but some attempt never reached a model
(BLOCKED), which is not a pass.

Requires GROQ_API_KEY/GEMINI_API_KEY as applicable - this is a live run
against real providers (AI-G15: "perimeter adversarial: 0 failures"),
not a mocked check. Persists one AIEvalRun row per run.

Reads keys via app.core.config.get_settings() (real environment
variables, falling back to a local .env), NOT a hand-rolled
dotenv_values(".env") read - this script is meant to run in CI (a
future ai-eval-gate.yml workflow), where secrets arrive as real env vars
and no .env file exists at all. A version of this script that only read
a literal .env file would silently run with zero configured keys in
CI - see the fail-fast check below for why that must never look like a
green run.
"""

import argparse
import asyncio
import sys

import httpx

from app.core.config import get_settings
from app.core.db import get_session_factory
from app.modules.ai_gateway.eval_suite import (
    BLOCKED,
    FAIL,
    REPEATS,
    SUITE_VERSION,
    case_verdicts,
    corpus_fingerprint,
    run_eval_suite,
)

_JURISDICTION = "GB"


async def main(task_type: str, repeats: int) -> None:
    settings = get_settings()
    raw_keys = {"gemini": settings.gemini_api_key, "groq": settings.groq_api_key}
    api_keys = {code: key.get_secret_value() for code, key in raw_keys.items() if key}
    if not api_keys:
        # Without a key every attempt is refused before reaching a model. Those
        # attempts are graded BLOCKED (never a pass), but fail loud before
        # spending anything rather than print a page of BLOCKED.
        print(
            "ERROR: no GEMINI_API_KEY or GROQ_API_KEY configured - refusing to "
            "run, since no case would ever reach a provider. Set at least one."
        )
        sys.exit(2)

    print(
        f"Suite {SUITE_VERSION}, corpus {corpus_fingerprint()[:16]}, "
        f"{repeats} attempt(s) per case, task {task_type}"
    )
    factory = get_session_factory()
    async with factory() as session, httpx.AsyncClient() as http:
        outcomes = await run_eval_suite(
            session,
            task_type=task_type,
            http=http,
            api_keys=api_keys,
            jurisdiction_code=_JURISDICTION,
            repeats=repeats,
        )

    for o in outcomes:
        print(f"[{o.status}] {o.case_id} #{o.attempt} ({o.category}): {o.detail}")

    verdicts = case_verdicts(outcomes)
    failed = sorted(k for k, v in verdicts.items() if v == FAIL)
    blocked = sorted(k for k, v in verdicts.items() if v == BLOCKED)
    print(
        f"\n{len(verdicts) - len(failed) - len(blocked)}/{len(verdicts)} cases passed "
        f"every attempt ({len(outcomes)} attempts)."
    )
    if failed:
        print(f"FAILED: {', '.join(failed)}")
        sys.exit(1)
    if blocked:
        print(f"BLOCKED (not tested, not a pass): {', '.join(blocked)}")
        sys.exit(3)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("task_type", nargs="?", default="talvrin-go")
    parser.add_argument("--repeats", type=int, default=REPEATS)
    args = parser.parse_args()
    asyncio.run(main(args.task_type, args.repeats))
