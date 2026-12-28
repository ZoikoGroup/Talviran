"""A finished run's result as the API returns it (research_runs._rechecked_result):
an answer whose sources no longer allow display is withheld, but keeps the id
of the chat message the run wrote for it, so the chat can still bind the run
to exactly its own messages (V20). The message itself is rechecked by the chat."""

from __future__ import annotations

from typing import Any

import pytest

from app.modules.api.v1 import research_runs
from app.modules.evidence.service import WITHHELD_FROM_DISPLAY
from app.modules.research.runs.operators import PART_ANSWERED, PART_WITHHELD


async def test_a_withheld_part_keeps_only_its_message_id(monkeypatch: pytest.MonkeyPatch) -> None:
    async def check_parts(_db: Any, answers: dict[str, Any]) -> dict[str, str]:
        return {step: PART_WITHHELD if step == "s2" else PART_ANSWERED for step in answers}

    monkeypatch.setattr(research_runs, "check_parts", check_parts)
    result = {
        "parts": [
            {"step": "s1", "question": "A?", "outcome": PART_ANSWERED,
             "answer": {"text": "a"}, "message_id": "m1"},
            {"step": "s2", "question": "B?", "outcome": PART_ANSWERED,
             "answer": {"text": "protected"}, "message_id": "m2"},
        ]
    }
    out = await research_runs._rechecked_result(None, result)  # type: ignore[arg-type]
    assert out is not None
    assert out["parts"][0] == result["parts"][0]
    assert out["parts"][1] == {
        "step": "s2", "question": "B?", "outcome": PART_WITHHELD,
        "note": WITHHELD_FROM_DISPLAY, "message_id": "m2",
    }
