"""Alert delivery (MON-001 §14) - transports: IN_APP and EMAIL.

IN_APP and EMAIL are separate steps with a commit between them (the worker
does this): an alert is durable and visible in-app before any external
provider is called, so an email outage can never lose or block it (V24).

EMAIL is at-least-once with a bounded retry: a failed send is retried on
later sweeps after an exponential backoff (5, 10, 20, 40 minutes), and the
last permitted failure is recorded as DEAD_LETTER rather than retried
forever. Every send of one alert carries the same delivery identity
(email_identity): SMTP gets a fixed Message-ID and Resend a fixed
Idempotency-Key, so a retry after a crash between "provider accepted it"
and "attempt row committed" is recognisable as the same message, not a
second alert.
"""

import datetime as dt
import json
import logging
import smtplib
import ssl
import urllib.request
import uuid
from dataclasses import dataclass
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.modules.monitoring.models import (
    ALERT_TYPE_CROSSING,
    DELIVERY_ATTEMPT_DEAD_LETTER,
    DELIVERY_ATTEMPT_DELIVERED,
    DELIVERY_ATTEMPT_FAILED,
    STATUS_ALERT_DELIVERED,
    STATUS_ALERT_SUPPRESSED,
    TRANSPORT_EMAIL,
    TRANSPORT_IN_APP,
    Alert,
    AlertDeliveryAttempt,
)

logger = logging.getLogger(__name__)

EMAIL_MAX_ATTEMPTS = 5
EMAIL_RETRY_BASE_DELAY = dt.timedelta(minutes=5)
# Only alerts this recent are ever (re)tried. Covers the whole retry
# schedule (5+10+20+40 minutes) many times over, and keeps a deploy from
# suddenly emailing alerts that are days old.
EMAIL_RETRY_WINDOW = dt.timedelta(days=1)

EMAIL_STATE_DELIVERED = "DELIVERED"
EMAIL_STATE_RETRYING = "RETRYING"
EMAIL_STATE_DEAD_LETTER = "DEAD_LETTER"

_EMAIL_TERMINAL = (DELIVERY_ATTEMPT_DELIVERED, DELIVERY_ATTEMPT_DEAD_LETTER)


def email_identity(alert_id: uuid.UUID) -> str:
    """The one delivery identity every email attempt for this alert shares."""
    return f"talvrin-alert-{alert_id}"


@dataclass(frozen=True)
class DeliverySkipped:
    reason: str


@dataclass(frozen=True)
class Delivered:
    alert_id: uuid.UUID


async def _next_attempt_number(
    session: AsyncSession, *, alert_id: uuid.UUID, transport: str
) -> int:
    """Computes the sequential attempt number for (alert_id, transport)."""
    current_max = (
        await session.execute(
            select(func.max(AlertDeliveryAttempt.attempt_number)).where(
                AlertDeliveryAttempt.alert_id == alert_id,
                AlertDeliveryAttempt.transport == transport,
            )
        )
    ).scalar_one_or_none()
    return (current_max or 0) + 1


def _send_resend_email(
    to_email: str,
    subject: str,
    html_content: str,
    api_key: str,
    from_email: str,
    attachments: list[dict[str, str]] | None = None,
    idempotency_key: str | None = None,
) -> bool:
    """Dispatches transactional email via Resend API."""
    try:
        url = "https://api.resend.com/emails"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "Talvrin-Alert-Engine/1.0",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        payload: dict[str, object] = {
            "from": from_email,
            "to": [to_email],
            "subject": subject,
            "html": html_content,
        }
        if attachments:
            payload["attachments"] = attachments
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status in (200, 201)
    except Exception as exc:
        logger.warning("Failed to dispatch alert via Resend: %s", exc)
        return False


def _send_smtp_email(
    to_email: str,
    subject: str,
    html_content: str,
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    from_email: str,
    message_id: str | None = None,
) -> bool:
    """Dispatches transactional email via a direct SMTP connection to a real
    hosted mailbox (e.g. GoDaddy's smtpout.secureserver.net). Port 465 is
    implicit TLS (SMTP_SSL); anything else is plain SMTP upgraded with
    STARTTLS - the two connection modes a hosted mailbox actually offers.
    """
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = from_email
        msg["To"] = to_email
        if message_id:
            msg["Message-ID"] = message_id
        msg.attach(MIMEText(html_content, "html"))

        context = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=10, context=context) as server:
                server.login(user, password)
                server.sendmail(from_email, [to_email], msg.as_string())
        else:
            with smtplib.SMTP(host, port, timeout=10) as server:
                server.starttls(context=context)
                server.login(user, password)
                server.sendmail(from_email, [to_email], msg.as_string())
        return True
    except Exception as exc:
        logger.warning("Failed to dispatch email via SMTP to %s: %s", to_email, exc)
        return False


def send_transactional_email(
    to_email: str, subject: str, html_content: str, *, idempotency_key: str | None = None
) -> bool:
    """Single entry point for transactional email (ticket receipts, desk
    notifications, etc.): a configured SMTP mailbox is used in preference to
    Resend, so callers never need to know or care which transport is
    actually wired up in this environment. Logs and returns False rather
    than raising when neither transport is configured.
    """
    settings = get_settings()

    if settings.smtp_host and settings.smtp_user and settings.smtp_pass:
        return _send_smtp_email(
            to_email,
            subject,
            html_content,
            host=settings.smtp_host,
            port=settings.smtp_port,
            user=settings.smtp_user.get_secret_value(),
            password=settings.smtp_pass.get_secret_value(),
            from_email=settings.smtp_from or settings.smtp_user.get_secret_value(),
            message_id=f"<{idempotency_key}@talvrin.com>" if idempotency_key else None,
        )

    if settings.resend_api_key:
        return _send_resend_email(
            to_email=to_email,
            subject=subject,
            html_content=html_content,
            api_key=settings.resend_api_key.get_secret_value(),
            from_email=settings.support_from_email or settings.alerts_from_email,
            idempotency_key=idempotency_key,
        )

    logger.info("No email transport configured; skipping send to %s", to_email)
    return False


# send_market_alert_email used to live here: a caller-controlled email
# dispatcher with no verification against any real Alert/MonitoringRule row
# (removed alongside its only caller, api/v1/alerts.py's POST /trigger
# endpoint - see that module's docstring, 2026-11-10 UAT gap analysis G11
# remediation). deliver_alert below, driven entirely by a real persisted
# Alert row, remains the only path that ever sends an alert email.


async def _email_attempts(
    session: AsyncSession, *, alert_id: uuid.UUID
) -> list[AlertDeliveryAttempt]:
    return list(
        (
            await session.execute(
                select(AlertDeliveryAttempt)
                .where(
                    AlertDeliveryAttempt.alert_id == alert_id,
                    AlertDeliveryAttempt.transport == TRANSPORT_EMAIL,
                )
                .order_by(AlertDeliveryAttempt.attempt_number)
            )
        ).scalars().all()
    )


def email_delivery_state(attempts: list[AlertDeliveryAttempt]) -> str | None:
    """None when no email was ever attempted for the alert."""
    emails = [a for a in attempts if a.transport == TRANSPORT_EMAIL]
    if not emails:
        return None
    statuses = {a.status for a in emails}
    if DELIVERY_ATTEMPT_DELIVERED in statuses:
        return EMAIL_STATE_DELIVERED
    if DELIVERY_ATTEMPT_DEAD_LETTER in statuses:
        return EMAIL_STATE_DEAD_LETTER
    return EMAIL_STATE_RETRYING


def _email_due(attempts: list[AlertDeliveryAttempt], now: dt.datetime) -> bool:
    if not attempts:
        return True
    if any(a.status in _EMAIL_TERMINAL for a in attempts):
        return False
    last = attempts[-1]
    wait: dt.timedelta = EMAIL_RETRY_BASE_DELAY * 2 ** (len(attempts) - 1)
    elapsed: dt.timedelta = now - last.attempted_at
    return elapsed >= wait


async def deliver_in_app(
    session: AsyncSession, *, alert_id: uuid.UUID
) -> Delivered | DeliverySkipped:
    """Makes the alert visible in-app (GET /api/v1/alerts). Needs no
    external provider, so it either succeeds with the transaction or not
    at all. Idempotent.
    """
    alert = await session.get(Alert, alert_id)
    if alert is None:
        return DeliverySkipped(reason=f"no alert {alert_id}")

    if alert.status == STATUS_ALERT_DELIVERED:
        return Delivered(alert_id=alert.id)
    if alert.status == STATUS_ALERT_SUPPRESSED:
        return DeliverySkipped(reason=f"alert {alert_id} is suppressed, not deliverable")

    existing_in_app = (
        await session.execute(
            select(AlertDeliveryAttempt).where(
                AlertDeliveryAttempt.alert_id == alert.id,
                AlertDeliveryAttempt.transport == TRANSPORT_IN_APP,
                AlertDeliveryAttempt.status == DELIVERY_ATTEMPT_DELIVERED,
            )
        )
    ).scalar_one_or_none()

    if existing_in_app is None:
        in_app_attempt = await _next_attempt_number(
            session, alert_id=alert.id, transport=TRANSPORT_IN_APP
        )
        session.add(
            AlertDeliveryAttempt(
                account_id=alert.account_id,
                alert_id=alert.id,
                transport=TRANSPORT_IN_APP,
                attempt_number=in_app_attempt,
                status=DELIVERY_ATTEMPT_DELIVERED,
            )
        )

    alert.status = STATUS_ALERT_DELIVERED
    await session.flush()
    return Delivered(alert_id=alert.id)


def _render_alert_email(alert: Alert) -> tuple[str, str]:
    subject = f"[Talvrin Alert] {alert.metric_id} threshold crossed"
    metric_str = alert.metric_id
    thresh_str = str(alert.threshold_value)
    obs_str = str(alert.observed_value)
    time_str = alert.knowledge_time.strftime("%Y-%m-%d %H:%M:%S") + " UTC"

    from app.core.email_templates.engine import render_talvrin_email_html

    body_text = (
        f"An automated surveillance trigger on your Talvrin account has executed.\n\n"
        f"Asset / Metric: {metric_str}\n"
        f"Target Threshold: {thresh_str}\n"
        f"Observed Value: {obs_str}\n"
        f"Trigger Reference Time: {time_str}\n\n"
        f"This delivery is an objective record generated against approved accepted facts and canonical pricing methodology."
    )

    html = render_talvrin_email_html(
        subject=subject,
        preheader=f"Automated surveillance trigger: {metric_str} observed {obs_str} against target {thresh_str}.",
        body_text=body_text,
        cta_label="Inspect Market Alert",
        action_url="https://app.talvrin.com",
        badge_label="Objective Alert",
        notice_reference="TAL-EML-MO-MONITOR_MATCH",
    )
    return subject, html


async def deliver_email(
    session: AsyncSession,
    *,
    alert_id: uuid.UUID,
    recipient_email: str | None,
    now: dt.datetime | None = None,
) -> str | None:
    """One EMAIL attempt for an alert, if one is due; returns the alert's
    email state afterwards (None: no email applies).

    Only threshold CROSSING alerts are emailed (INITIAL_STATE is the
    baseline when a rule is first evaluated, not a crossing), only once the
    alert is durable in-app, and never again once it was delivered or
    dead-lettered. Goes through send_transactional_email - the same
    SMTP-preferred, Resend-fallback entry point every other transactional
    mail uses - never a bespoke second mail path.
    """
    alert = await session.get(Alert, alert_id)
    if (
        alert is None
        or not recipient_email
        or alert.alert_type != ALERT_TYPE_CROSSING
        or alert.status != STATUS_ALERT_DELIVERED
    ):
        return None

    attempts = await _email_attempts(session, alert_id=alert.id)
    moment = now or dt.datetime.now(dt.UTC)
    if not _email_due(attempts, moment):
        return email_delivery_state(attempts)

    subject, html = _render_alert_email(alert)
    success = send_transactional_email(
        recipient_email, subject, html, idempotency_key=email_identity(alert.id)
    )

    attempt_number = len(attempts) + 1
    if success:
        status = DELIVERY_ATTEMPT_DELIVERED
        error = None
    elif attempt_number >= EMAIL_MAX_ATTEMPTS:
        status = DELIVERY_ATTEMPT_DEAD_LETTER
        error = f"email provider failed {attempt_number} times; no further retries"
        # Loud on purpose: a dead letter needs a person to look at the mail
        # setup. The worker's own stdout/stderr is what ops already watches.
        logger.error("PAGE: alert %s email dead-lettered after %d attempts",
                     alert.id, attempt_number)
    else:
        status = DELIVERY_ATTEMPT_FAILED
        error = "email provider rejected or unreachable; will retry"
    attempt = AlertDeliveryAttempt(
        account_id=alert.account_id,
        alert_id=alert.id,
        transport=TRANSPORT_EMAIL,
        attempt_number=attempt_number,
        status=status,
        error=error,
        attempted_at=moment,
    )
    session.add(attempt)
    await session.flush()
    return email_delivery_state([*attempts, attempt])


async def alerts_awaiting_email(
    session: AsyncSession, *, now: dt.datetime | None = None
) -> list[Alert]:
    """CROSSING alerts (in the current RLS account) that are durable in-app
    but whose email is neither delivered nor dead-lettered: a failed
    attempt waiting for its retry, or an alert whose email was never
    attempted because the process stopped between the two commits.
    """
    moment = now or dt.datetime.now(dt.UTC)
    finished = (
        select(AlertDeliveryAttempt.alert_id)
        .where(
            AlertDeliveryAttempt.transport == TRANSPORT_EMAIL,
            AlertDeliveryAttempt.status.in_(_EMAIL_TERMINAL),
        )
    )
    return list(
        (
            await session.execute(
                select(Alert).where(
                    Alert.alert_type == ALERT_TYPE_CROSSING,
                    Alert.status == STATUS_ALERT_DELIVERED,
                    Alert.created_at >= moment - EMAIL_RETRY_WINDOW,
                    Alert.id.not_in(finished),
                )
            )
        ).scalars().all()
    )


async def deliver_alert(
    session: AsyncSession, *, alert_id: uuid.UUID, recipient_email: str | None = None
) -> Delivered | DeliverySkipped:
    """In-app delivery, then one EMAIL attempt when a recipient is given.
    The worker calls the two halves itself with a commit in between; this
    combined form is kept for callers that don't need that boundary.
    """
    result = await deliver_in_app(session, alert_id=alert_id)
    if isinstance(result, Delivered) and recipient_email:
        await deliver_email(session, alert_id=alert_id, recipient_email=recipient_email)
    return result
