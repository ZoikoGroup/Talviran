"""evidence/service.py::_prefer_prose - which retrieved chunk a document
answer is built from."""

from app.modules.evidence.models import DocumentChunk
from app.modules.evidence.service import _prefer_prose

_TABLE = "Scenario 1 2 3 4\n8% 2015 07-Jun-99 103.42 5.6215 0.9876 182 31 4.250 2.0192"
_PROSE = "This paper sets out the DMO's formulae for calculating gilt prices from yields."


def _chunk(text: str) -> DocumentChunk:
    return DocumentChunk(text_content=text)


def test_nearby_prose_is_preferred_over_a_closer_table() -> None:
    table, prose = _chunk(_TABLE), _chunk(_PROSE)
    assert _prefer_prose([(table, 0.249), (prose, 0.262)]) is prose


def test_distant_prose_does_not_replace_the_closest_table() -> None:
    # Production before the formulae paper loaded: four yield tables, then
    # an unrelated Guidebook page 0.074 further away.
    tables = [_chunk(_TABLE) for _ in range(4)]
    unrelated = _chunk(_PROSE)
    scored = [(tables[0], 0.249), (tables[1], 0.259), (tables[2], 0.274), (tables[3], 0.276),
              (unrelated, 0.323)]
    assert _prefer_prose(scored) is tables[0]


def test_closest_prose_is_kept() -> None:
    prose, table = _chunk(_PROSE), _chunk(_TABLE)
    assert _prefer_prose([(prose, 0.229), (table, 0.249)]) is prose
