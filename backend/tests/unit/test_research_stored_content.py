"""What the research endpoint persists as the assistant message
(app.modules.api.v1.research._stored_message_content): plain text, plus a
trailing <!--METADATA--> comment carrying facts, citations and - only
alongside those - the answer's note. Message.tsx parses that comment back
out when a chat is reloaded.
"""

import json
import re

from app.modules.api.v1.research import _stored_message_content
from app.modules.evidence.service import Citation, FactTable, ResearchAnswer
from app.modules.policy.allowed_output_type import AllowedOutputType

_METADATA = re.compile(r"\n\n<!--METADATA\n(.*)\n-->$", re.S)


def _answer(
    *,
    facts: FactTable | None = None,
    citations: list[Citation] | None = None,
    note: str | None = None,
) -> ResearchAnswer:
    return ResearchAnswer(
        text="BP p.l.c. (NYSE:BP) closed at 49.79 USD on 2026-10-29.",
        facts=facts,
        citations=citations or [],
        note=note,
        allowed_output_type=AllowedOutputType.FACTUAL_EVIDENCE,
        evidence_bundle_id=None,
    )


_FACTS = FactTable(title="BP p.l.c.", rows=[("Close", "49.79 USD"), ("Trade date", "2026-10-29")])
_CITATION = Citation(label="Twelve Data", meta="As of 2026-10-29", pill="UNAVAILABLE", kind="link")
_STALE_NOTE = "Not a current value: this is the latest Talvrin holds, recorded 2026-10-29."


def _metadata(content: str) -> dict[str, object]:
    match = _METADATA.search(content)
    assert match is not None, content
    parsed: dict[str, object] = json.loads(match.group(1))
    return parsed


def test_a_note_only_answer_is_stored_as_exactly_its_text() -> None:
    # The advice refusal: a perimeter note, no facts, no citations. Its
    # stored content must equal the text the endpoint returned.
    answer = _answer(note="Recommendations are outside Talvrin's perimeter (POL-001).")
    assert _stored_message_content(answer) == answer.text


def test_an_answer_with_nothing_extra_is_stored_as_exactly_its_text() -> None:
    answer = _answer()
    assert _stored_message_content(answer) == answer.text


def test_a_staleness_note_is_kept_with_the_facts_it_qualifies() -> None:
    content = _stored_message_content(
        _answer(facts=_FACTS, citations=[_CITATION], note=_STALE_NOTE)
    )
    assert content.startswith("BP p.l.c. (NYSE:BP) closed at 49.79 USD on 2026-10-29.")
    metadata = _metadata(content)
    assert metadata["note"] == _STALE_NOTE
    assert metadata["facts"] == {
        "title": "BP p.l.c.",
        "rows": [["Close", "49.79 USD"], ["Trade date", "2026-10-29"]],
    }
    assert metadata["citations"] == [
        {
            "label": "Twelve Data",
            "meta": "As of 2026-10-29",
            "pill": "UNAVAILABLE",
            "kind": "link",
            "url": None,
        }
    ]


def test_facts_without_a_note_carry_no_note_key() -> None:
    assert "note" not in _metadata(_stored_message_content(_answer(facts=_FACTS)))


def test_citations_alone_also_carry_the_note() -> None:
    metadata = _metadata(_stored_message_content(_answer(citations=[_CITATION], note=_STALE_NOTE)))
    assert metadata["note"] == _STALE_NOTE
    assert "facts" not in metadata
