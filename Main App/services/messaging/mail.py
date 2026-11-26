"""Durable delivery. Ambiguous provider responses never trigger automatic resends.

Exactly-once delivery cannot be guaranteed by Gmail/SMTP across a crash after
acceptance. A sending/unknown record requires operator reconciliation.
"""

import base64
import smtplib
import ssl
from datetime import datetime, timedelta
from email.message import EmailMessage
from html import escape
from zoneinfo import ZoneInfo

import httpx
from services.config.settings import SENDER
from services.models import utcnow
from services.persistence.schedule_lifecycle import valid_reminder


class KnownMailFailure(Exception):
    """Explicit refusal or an error before message submission."""


class MailTransport:
    def __init__(self, settings):
        self.settings = settings

    @property
    def configured(self):
        s = self.settings
        return (
            s.mail_transport == "gmail"
            and bool(s.sender_client_id and s.sender_client_secret and s.sender_refresh_token)
        ) or (s.mail_transport == "smtp" and bool(s.gmail_password))

    def send(self, message):
        s = self.settings
        if s.mail_transport == "gmail":
            try:
                token = httpx.post(
                    "https://oauth2.googleapis.com/token",
                    data={
                        "client_id": s.sender_client_id,
                        "client_secret": s.sender_client_secret,
                        "refresh_token": s.sender_refresh_token,
                        "grant_type": "refresh_token",
                    },
                    timeout=10,
                )
                token.raise_for_status()
                access = token.json()["access_token"]
            except Exception:  # noqa: BLE001 - Isolate provider/task failures and redact sensitive error bodies.
                raise KnownMailFailure("sender_authorization_failed") from None
            response = httpx.post(
                "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
                headers={"Authorization": "Bearer " + access},
                json={"raw": base64.urlsafe_b64encode(message.as_bytes()).decode()},
                timeout=15,
            )
            if 400 <= response.status_code < 500:
                raise KnownMailFailure("provider_refused")
            response.raise_for_status()
            provider_id = response.json().get("id")
            if not provider_id:
                raise RuntimeError("unconfirmed_delivery")
            return provider_id
        try:
            client = smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=15)
            client.login(SENDER, s.gmail_password)
        except Exception:  # noqa: BLE001 - Isolate provider/task failures and redact sensitive error bodies.
            raise KnownMailFailure("sender_authorization_failed") from None
        try:
            if client.send_message(message):
                raise KnownMailFailure("recipient_refused")
            return str(message["Message-ID"])
        finally:
            client.close()


def build_message(user, settings, outbox, plan=None):
    name = user["display_name"] or "there"
    goal = user["preferences"].get("goal", "general fitness")
    message = EmailMessage()
    message["From"] = f"SmartFit <{SENDER}>"
    message["To"] = user["verified_email"]
    message["Message-ID"] = f"<smartfit-{outbox['id']}@gmail.com>"
    if outbox["kind"] == "welcome":
        message["Subject"] = "Welcome to SmartFit"
        body = f"Hi {name},\n\nWelcome to SmartFit! Your goal is {goal}. Start at your own pace and build a routine that feels right for you.\n\nOpen your training space: {settings.app_url}\n\nHelp and privacy: {SENDER}\nYou received this one-time message after completing your verified Google account onboarding."
    else:
        message["Subject"] = "Your SmartFit workout reminder"
        local = (
            datetime.fromisoformat(plan["starts_at"])
            .astimezone(ZoneInfo(plan["timezone"]))
            .strftime("%d %b %Y, %H:%M %Z")
        )
        body = f"Hi {name},\n\nYour workout '{plan['title']}' is coming up at {local} ({plan['timezone']}).\n{settings.app_url}\n\nYou opted in to this reminder. Disable reminders or cancel the workout in My Plan / Schedule.\nHelp and privacy: {SENDER}"
    message.set_content(body)
    message.add_alternative(
        '<html><body style="font-family:Arial,sans-serif;background:#f7faf9;padding:28px;color:#16342d"><h1 style="color:#167862">SmartFit</h1>'
        + "".join(f"<p>{escape(p)}</p>" for p in body.split("\n\n"))
        + "</body></html>",
        subtype="html",
    )
    return message


def deliver_pending(repo, settings, transport=None, kind="welcome", now=None):
    transport = transport or MailTransport(settings)
    now = now or utcnow()
    user = repo.profile()
    if not user["verified_email"] or not repo.principal.subject:
        return "verified_email_required"
    if not user["onboarded_at"]:
        return "not_onboarded"
    with repo.connection(True) as c:
        row = c.execute(
            "SELECT * FROM outbox WHERE user_id=? AND kind=? AND status IN ('pending','failed','unconfigured') AND attempts<3 AND (next_attempt_at IS NULL OR next_attempt_at<=?) ORDER BY updated_at LIMIT 1",
            (repo.uid, kind, now.isoformat()),
        ).fetchone()
        if not row:
            return "no_pending_delivery"
        row = dict(row)
        plan = None
        if kind == "reminder":
            if not settings.reminders_enabled:
                return "worker_disabled"
            plan = valid_reminder(c, repo.uid, row["reference"], now)
            if not plan:
                c.execute("UPDATE outbox SET status='cancelled' WHERE id=?", (row["id"],))
                return "cancelled"
        if not transport.configured:
            c.execute(
                "UPDATE outbox SET status='unconfigured',updated_at=? WHERE id=?",
                (now.isoformat(), row["id"]),
            )
            if kind == "welcome":
                c.execute("UPDATE users SET welcome_email_status='unconfigured' WHERE id=?", (repo.uid,))
            return "unconfigured"
        c.execute(
            "UPDATE outbox SET status='sending',attempts=attempts+1,updated_at=? WHERE id=?",
            (now.isoformat(), row["id"]),
        )
        if kind == "welcome":
            c.execute("UPDATE users SET welcome_email_status='sending' WHERE id=?", (repo.uid,))
    try:
        if kind == "reminder":
            # Recheck the revision immediately before committing to provider handoff.
            # Never hold the SQLite writer lock across network I/O: workout saves
            # must remain available. An in-flight message cannot be recalled.
            with repo.connection(True) as c:
                current = c.execute("SELECT status FROM outbox WHERE id=?", (row["id"],)).fetchone()
                plan = valid_reminder(c, repo.uid, row["reference"], now)
                if not plan or current["status"] != "sending":
                    c.execute(
                        "UPDATE outbox SET status='cancelled' WHERE id=? AND status='sending'", (row["id"],)
                    )
                    return "cancelled"
            provider_id = transport.send(build_message(user, settings, row, plan))
        else:
            provider_id = transport.send(build_message(user, settings, row))
        if not provider_id:
            raise RuntimeError("provider_did_not_confirm")
        status, error = "sent", None
    except KnownMailFailure:
        provider_id, status, error = None, "failed", "provider_refused_or_authentication_failed"
    except Exception:  # noqa: BLE001 - Isolate provider/task failures and redact sensitive error bodies.
        provider_id, status, error = None, "unknown", "delivery_ambiguous_no_automatic_retry"
    with repo.connection(True) as c:
        sent = now.isoformat() if status == "sent" else None
        c.execute(
            "UPDATE outbox SET status=?,provider_id=?,error_code=?,sent_at=?,next_attempt_at=?,updated_at=? WHERE id=? AND user_id=? AND status='sending'",
            (
                status,
                provider_id,
                error,
                sent,
                (now + timedelta(hours=1)).isoformat(),
                now.isoformat(),
                row["id"],
                repo.uid,
            ),
        )
        if kind == "welcome":
            c.execute(
                "UPDATE users SET welcome_email_status=?,welcome_email_sent_at=? WHERE id=?",
                (status, sent, repo.uid),
            )
    return status
