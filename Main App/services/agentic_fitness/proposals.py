"""Reviewed assistant proposals using existing account-scoped storage and actions."""

from datetime import date, time

from services.agentic_fitness.generation import generate_plan
from services.persistence.store import packed, unpack


def proposal(repo, key):
    if not key.startswith("proposal:"):
        return None
    with repo.connection() as c:
        row = c.execute("SELECT * FROM proposals WHERE id=? AND user_id=?", (key[9:], repo.uid)).fetchone()
    return dict(row) if row else None


def prepare(repo, settings, request, purpose="workout", local_date=None, local_time=None, client=None):
    # Date/time are an uncommitted local-time interpretation, never scheduler actions.
    day = date.fromisoformat(local_date).isoformat() if local_date else None
    clock = time.fromisoformat(local_time).isoformat(timespec="minutes") if local_time else None
    bundle = generate_plan(repo, settings, request=request, client=client)
    plan = bundle["plan"]
    payload = plan.model_dump(mode="json") | {
        "agentic": True,
        "destination": purpose,
        "reason": " ".join(r for r in bundle["explanations"] if r)[:500],
        "schedule_fields": {
            "date": day,
            "time": clock,
            "zone": bundle["profile"]["timezone"],
            "mail": "Off",
            "lead": 15,
        },
    }
    pid = repo.propose("schedule" if purpose == "schedule" else "workout", payload)
    repo.editor("proposal:" + pid, plan.model_dump(), original=plan.model_dump(), source_id=pid)
    lines = [plan.title]
    for n, item in enumerate(plan.items):
        lines.append(
            f"{n + 1}. {item.exercise}: {item.sets} sets, {', '.join(map(str, item.targets))} reps per set, {item.rest_seconds} seconds rest."
            + (" " + bundle["explanations"][n] if bundle["explanations"][n] else "")
        )
    if purpose == "schedule":
        lines.append(
            f"Proposed time: {day or 'choose a date'} at {clock or 'choose a time'} ({bundle['profile']['timezone']}). Review in My Plan / Schedule, edit anything, and use Confirm and save schedule. Nothing has been scheduled yet."
        )
    else:
        lines.append(
            "Choose Edit in Workout to change any target, or Approve workout to select this plan. The camera starts only when you press Start Workout."
        )
    return {"proposal_id": pid, "status": "draft", "plan": plan.model_dump(), "reply": "\n\n".join(lines)}


def persist_schedule_fields(repo, key, fields):
    row = proposal(repo, key)
    if not row or row["status"] != "proposed" or row["kind"] != "schedule":
        return
    payload = unpack(row["payload_json"])
    if not payload.get("agentic"):
        return
    serial = {k: v.isoformat() if isinstance(v, (date, time)) else v for k, v in fields.items()}
    if payload.get("schedule_fields") == serial:
        return
    payload["schedule_fields"] = serial
    with repo.connection(True) as c:
        if not c.execute(
            "UPDATE proposals SET payload_json=? WHERE id=? AND user_id=? AND status='proposed' AND payload_json=?",
            (packed(payload), row["id"], repo.uid, row["payload_json"]),
        ).rowcount:
            raise ValueError("This draft changed in another tab. Review it again.")


def confirm_schedule(repo, key, plan):
    row = proposal(repo, key)
    if not row or row["kind"] != "schedule" or row["status"] != "proposed":
        raise ValueError("This draft was already handled. Check Upcoming workouts.")
    pid = repo.confirm_schedule(row["id"], repo.confirmation(row["id"]), plan)
    saved = next((p for p in repo.plans() if p["id"] == pid), None)
    if not saved:
        raise ValueError("Schedule confirmation could not be verified. Check Upcoming workouts.")
    return pid
