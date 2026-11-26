"""Schedule policy only; never changes workout processing or awards activity."""

import uuid
from datetime import datetime, timedelta

from services.models import utcnow

# A due workout remains startable for two hours. No user-facing setting.
LATE_START_GRACE = timedelta(hours=2)
REMINDER_LEADS = (5, 10, 15, 30, 60, 120, 1440)


def migrate(c):
    columns = {r[1] for r in c.execute("PRAGMA table_info(plans)")}
    if "reminder_lead_minutes" not in columns:
        c.execute("ALTER TABLE plans ADD COLUMN reminder_lead_minutes INTEGER NOT NULL DEFAULT 15")
        c.execute("ALTER TABLE plans ADD COLUMN reminder_due_at TEXT")
        c.execute("ALTER TABLE plans ADD COLUMN completion_provenance TEXT")
        c.execute("UPDATE plans SET completion_provenance='legacy_status_unverified' WHERE status='done'")
    c.execute("INSERT OR IGNORE INTO schema_migrations VALUES(8,?)", (utcnow().isoformat(),))


def cancel_reminders(c, uid, pid):
    c.execute(
        "UPDATE outbox SET status='cancelled' WHERE user_id=? AND kind='reminder' AND reference LIKE ? AND status IN ('pending','failed','unconfigured')",
        (uid, pid + ":%"),
    )


def linked_started(c, plan):
    """Protect the same schedule revision while an actual run is in progress.

    Completed sets also establish a performed (possibly unfinished) workout.
    An abandoned zero-rep cancelled run does not make a missed appointment done.
    """
    return bool(
        c.execute(
            """SELECT 1 FROM original_workout_runs r WHERE r.user_id=? AND r.schedule_id=?
        AND r.schedule_revision=? AND r.started_at<=?
        AND (r.status IN ('active','completed') OR EXISTS(
          SELECT 1 FROM original_workout_sets t WHERE t.run_id=r.id AND t.completed=1)) LIMIT 1""",
            (
                plan["user_id"],
                plan["id"],
                plan["updated_at"],
                (datetime.fromisoformat(plan["starts_at"]) + LATE_START_GRACE).isoformat(),
            ),
        ).fetchone()
    )


def reconcile(c, uid, now=None):
    now = now or utcnow()
    for plan in c.execute("SELECT * FROM plans WHERE user_id=? AND status='planned'", (uid,)).fetchall():
        if now > datetime.fromisoformat(plan["starts_at"]) + LATE_START_GRACE and not linked_started(c, plan):
            c.execute(
                "UPDATE plans SET status='missed',updated_at=? WHERE id=? AND user_id=? AND status='planned'",
                (now.isoformat(), plan["id"], uid),
            )
            cancel_reminders(c, uid, plan["id"])


def eligible(plan, now=None):
    return (
        plan["status"] == "planned"
        and (now or utcnow()) <= datetime.fromisoformat(plan["starts_at"]) + LATE_START_GRACE
    )


def queue_reminder(c, plan, now=None):
    now = now or utcnow()
    if not plan["reminder_opt_in"] or plan["status"] != "planned" or linked_started(c, plan):
        return
    due = datetime.fromisoformat(plan["starts_at"]) - timedelta(minutes=plan["reminder_lead_minutes"])
    # Old opt-ins may have no job yet. Do not create retrospective reminders.
    if due < now and not plan["reminder_due_at"]:
        return
    if datetime.fromisoformat(plan["starts_at"]) <= now:
        return
    c.execute("UPDATE plans SET reminder_due_at=? WHERE id=?", (due.isoformat(), plan["id"]))
    c.execute(
        "INSERT OR IGNORE INTO outbox(id,user_id,kind,reference,next_attempt_at,updated_at) VALUES(?,?,'reminder',?,?,?)",
        (
            str(uuid.uuid4()),
            plan["user_id"],
            plan["id"] + ":" + plan["updated_at"],
            due.isoformat(),
            now.isoformat(),
        ),
    )


def valid_reminder(c, uid, reference, now):
    pid, _, revision = reference.partition(":")
    plan = c.execute("SELECT * FROM plans WHERE id=? AND user_id=?", (pid, uid)).fetchone()
    if (
        not plan
        or plan["status"] != "planned"
        or not plan["reminder_opt_in"]
        or revision != plan["updated_at"]
        or not plan["reminder_due_at"]
        or not datetime.fromisoformat(plan["reminder_due_at"])
        <= now
        < datetime.fromisoformat(plan["starts_at"])
        or linked_started(c, plan)
    ):
        return None
    return dict(plan)
