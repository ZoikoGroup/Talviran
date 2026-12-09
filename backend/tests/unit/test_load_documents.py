"""The refresh worker's "DMO documents" step pages only when chat would be
left without documents, never for a passing fetch failure."""

from typing import Any

import pytest

from scripts import load_documents


def _patch(monkeypatch: pytest.MonkeyPatch, *, problems: list[str], complete: bool) -> None:
    async def load_all() -> list[str]:
        return problems

    async def corpus_complete(session: Any) -> bool:
        return complete

    monkeypatch.setattr(load_documents, "load_all", load_all)
    monkeypatch.setattr(load_documents, "corpus_complete", corpus_complete)


async def test_a_clean_refresh_reports_no_problem(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, problems=[], complete=True)
    report = await load_documents.refresh_step(None)  # type: ignore[arg-type]
    assert report.source == "DMO documents"
    assert report.problems == []


async def test_a_failed_fetch_with_documents_already_loaded_does_not_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch(monkeypatch, problems=["GEMM Guidebook: ConnectError: timed out"], complete=True)
    report = await load_documents.refresh_step(None)  # type: ignore[arg-type]
    assert report.problems == []


async def test_documents_missing_after_the_refresh_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch(monkeypatch, problems=["GEMINI_API_KEY is not set in .env"], complete=False)
    report = await load_documents.refresh_step(None)  # type: ignore[arg-type]
    assert report.problems == ["GEMINI_API_KEY is not set in .env"]
