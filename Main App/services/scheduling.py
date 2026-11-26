from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from services.messaging.mail import deliver_pending
from services.models import utcnow
from services.persistence.schedule_lifecycle import queue_reminder, reconcile
from services.persistence.store import Principal


def local_start(day, clock, tz, fold=None):
    naive = datetime.combine(day, clock).replace(tzinfo=None)
    zone = ZoneInfo(tz)
    aware = naive.replace(tzinfo=zone, fold=fold or 0)
    if aware.astimezone(UTC).astimezone(ZoneInfo(tz)).replace(tzinfo=None) != naive:
        raise ValueError("That local time does not exist because of a daylight-saving clock change.")
    if fold is None and aware.utcoffset() != naive.replace(tzinfo=zone, fold=1).utcoffset():
        raise ValueError(
            "That local time occurs twice during a clock change. Choose a time outside the repeated hour."
        )
    return aware


def worker_ready(store, now=None):
    now = now or utcnow()
    with store.connection() as c:
        row = c.execute("SELECT heartbeat FROM worker_state WHERE name='reminders'").fetchone()
    return bool(row and timedelta(0) <= now - datetime.fromisoformat(row[0]) < timedelta(minutes=3))


def worker_once(store, settings, transport=None, now=None):
    now = now or utcnow()
    with store.connection(True) as c:
        if settings.reminders_enabled:
            c.execute("INSERT OR REPLACE INTO worker_state VALUES('reminders',?)", (now.isoformat(),))
        for user in c.execute("SELECT id FROM users WHERE google_sub IS NOT NULL").fetchall():
            reconcile(c, user["id"], now)
        if settings.reminders_enabled:
            for plan in c.execute(
                "SELECT * FROM plans WHERE status='planned' AND reminder_opt_in=1"
            ).fetchall():
                queue_reminder(c, plan, now)
        users = c.execute(
            "SELECT id,google_sub FROM users WHERE google_sub IS NOT NULL AND onboarded_at IS NOT NULL"
        ).fetchall()
    results = []
    for user in users:
        repo = store.for_user(Principal(user["id"], user["google_sub"]))
        results.append(deliver_pending(repo, settings, transport, now=now))
        if settings.reminders_enabled:
            results.append(deliver_pending(repo, settings, transport, kind="reminder", now=now))
    return results
