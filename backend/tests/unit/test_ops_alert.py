"""scripts/_ops_alert.py: the email a scheduled job sends when it finds a
problem, and who it goes to."""

import datetime as dt

import pytest
from pydantic import SecretStr

from app.core.config import Settings
from scripts import _ops_alert
from scripts._ops_alert import alert_recipient, build_alert_email, send_ops_alert

_FINISHED = dt.datetime(2026, 12, 8, 12, 16, tzinfo=dt.UTC)


def _settings(**overrides: object) -> Settings:
    base = Settings()
    return base.model_copy(
        update={"ops_alert_email": None, "smtp_from": None, "smtp_user": None, **overrides}
    )


def test_recipient_prefers_ops_alert_email_then_the_smtp_mailbox() -> None:
    assert alert_recipient(_settings(ops_alert_email="ops@example.com",
                                     smtp_user=SecretStr("info@example.com"))) == "ops@example.com"
    assert alert_recipient(_settings(smtp_from="from@example.com",
                                     smtp_user=SecretStr("info@example.com"))) == "from@example.com"
    assert alert_recipient(_settings(smtp_user=SecretStr("info@example.com"))) == "info@example.com"
    assert alert_recipient(_settings()) is None


def test_email_lists_every_problem_and_warning_escaped() -> None:
    email = build_alert_email(
        job="Market-data refresh",
        problems=["Twelve Data BP: HTTPStatusError <429>", "NYSE:BP close: stale"],
        warnings=["DBnomics: ReadTimeout"],
        finished_at=_FINISHED,
        host="talvrin-backend-platform",
        how_to_check="sudo journalctl -u talvrin-ingestion.service",
    )
    assert email.subject == "[Talvrin] Market-data refresh: 2 problems"
    assert "HTTPStatusError &lt;429&gt;" in email.html_body
    assert "<429>" not in email.html_body
    assert "NYSE:BP close: stale" in email.html_body
    assert "DBnomics: ReadTimeout" in email.html_body
    assert "2026-12-08 12:16 UTC" in email.html_body
    assert "talvrin-backend-platform" in email.html_body
    assert "journalctl -u talvrin-ingestion.service" in email.html_body


def test_one_problem_reads_singular() -> None:
    email = build_alert_email(
        job="Market-data refresh", problems=["x"], finished_at=_FINISHED, host="h",
        how_to_check="c",
    )
    assert email.subject == "[Talvrin] Market-data refresh: 1 problem"
    assert "Warnings" not in email.html_body


async def test_send_goes_to_the_recipient_and_reports_failure_without_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, str]] = []

    def fake_send(to_email: str, subject: str, html_content: str) -> bool:
        sent.append((to_email, subject))
        return False  # SMTP down: must be reported, not raised

    monkeypatch.setattr(_ops_alert, "get_settings",
                        lambda: _settings(ops_alert_email="ops@example.com"))
    monkeypatch.setattr(_ops_alert, "send_transactional_email", fake_send)
    assert await send_ops_alert(job="Job", problems=["p"], how_to_check="c") is False
    assert sent == [("ops@example.com", "[Talvrin] Job: 1 problem")]


async def test_no_recipient_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_ops_alert, "get_settings", lambda: _settings())
    monkeypatch.setattr(_ops_alert, "send_transactional_email",
                        lambda *a: pytest.fail("must not send without a recipient"))
    assert await send_ops_alert(job="Job", problems=["p"], how_to_check="c") is False


def test_a_test_alert_does_not_say_problem_in_its_subject() -> None:
    email = build_alert_email(
        job="Market-data refresh", problems=["test"], finished_at=_FINISHED, host="h",
        how_to_check="c", test=True,
    )
    assert email.subject == "[Talvrin] Market-data refresh: test alert, nothing is wrong"
    assert "nothing is wrong" in email.html_body
    assert "problem" not in email.html_body.split("To see")[0]
