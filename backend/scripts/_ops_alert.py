"""The operations alert email: how a scheduled job tells a person that it
found a problem.

The ingestion worker's PAGE: lines and exit code 1 only reach the server's
journal, and nobody reads that unprompted - five weeks of stale production
data went unnoticed before 2026-12-05 for exactly that reason. This sends
the same problems by email through monitoring.delivery's
send_transactional_email (the SMTP mailbox configured in .env, Resend as
the fallback), the path support emails already use.

The recipient is OPS_ALERT_EMAIL, else the SMTP mailbox itself
(SMTP_FROM, else SMTP_USER). A failed send is printed, never raised: an
alert that can't be emailed must not change the job's own result, and the
journal still has the PAGE: lines.

Every failing run emails, with no de-duplication: at four runs a day that
is at most four emails while a source stays down, which is a reminder
rather than noise, and it needs no state kept between runs.
"""

import asyncio
import datetime as dt
import html
import socket
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from app.core.config import Settings, get_settings
from app.modules.monitoring.delivery import send_transactional_email


@dataclass(frozen=True)
class AlertEmail:
    subject: str
    html_body: str


def alert_recipient(settings: Settings) -> str | None:
    if settings.ops_alert_email:
        return settings.ops_alert_email
    if settings.smtp_from:
        return settings.smtp_from
    if settings.smtp_user:
        return settings.smtp_user.get_secret_value()
    return None


def build_alert_email(
    *,
    job: str,
    problems: Sequence[str],
    warnings: Sequence[str] = (),
    finished_at: dt.datetime,
    host: str,
    how_to_check: str,
    test: bool = False,
) -> AlertEmail:
    count = len(problems)
    subject = (
        f"[Talvrin] {job}: test alert, nothing is wrong"
        if test
        else f"[Talvrin] {job}: {count} problem{'s' if count != 1 else ''}"
    )

    def items(lines: Sequence[str]) -> str:
        return "".join(f"<li>{html.escape(line)}</li>" for line in lines)

    warnings_html = (
        f"<p>Warnings (not paged):</p><ul>{items(warnings)}</ul>" if warnings else ""
    )
    where = f"<b>{html.escape(host)}</b> at {finished_at:%Y-%m-%d %H:%M} UTC"
    opening = (
        f"<p>Test alert for {html.escape(job)}, sent from {where}. "
        "Alert email delivery works; nothing is wrong.</p>"
        if test
        else f"<p>{html.escape(job)} finished on {where} with {count} problem"
        f"{'s' if count != 1 else ''}:</p><ul>{items(problems)}</ul>"
    )
    body = (
        f"{opening}"
        f"{warnings_html}"
        f"<p>To see the full run log on the server:</p>"
        f"<pre>{html.escape(how_to_check)}</pre>"
        "<p>Sent automatically by Talvrin. One email per failing run.</p>"
    )
    return AlertEmail(subject=subject, html_body=body)


async def send_ops_alert(
    *,
    job: str,
    problems: Sequence[str],
    warnings: Sequence[str] = (),
    how_to_check: str,
    test: bool = False,
) -> bool:
    settings = get_settings()
    recipient = alert_recipient(settings)
    if recipient is None:
        print(
            "ALERT EMAIL NOT SENT: no recipient (set OPS_ALERT_EMAIL or SMTP_USER).",
            file=sys.stderr,
        )
        return False
    email = build_alert_email(
        job=job,
        problems=problems,
        warnings=warnings,
        finished_at=dt.datetime.now(dt.UTC),
        host=socket.gethostname(),
        how_to_check=how_to_check,
        test=test,
    )
    # smtplib blocks; keep it off the event loop.
    sent = await asyncio.to_thread(
        send_transactional_email, recipient, email.subject, email.html_body
    )
    if sent:
        print(f"Alert email sent to {recipient}.")
    else:
        print(
            f"ALERT EMAIL FAILED to {recipient}: check the SMTP settings in .env.",
            file=sys.stderr,
        )
    return sent
