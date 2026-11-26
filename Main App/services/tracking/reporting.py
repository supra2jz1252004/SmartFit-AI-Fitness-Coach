"""Read-only presentation of measured activity and scheduled outcomes."""

from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


def duration_summary(rows, today):
    active = [r for r in rows if r["reps"] or r["sets"]]
    daily = [r for r in active if r["local_date"] == today.isoformat()]
    return {
        "today_unknown": sum(not r["duration_known"] for r in daily),
        "today_measured": sum(r["duration_known"] for r in daily),
        "total_unknown": sum(not r["duration_known"] for r in active),
    }


def trend_rows(repo, today, days):
    """Daily bars; retain true completion times in local tooltip text.

    Legacy aggregates have no reliable event timestamps, so never assign an hour.
    Only the new bridge or actual rep records provide timed events.
    """
    events = []
    with repo.connection() as c:
        for r in c.execute(
            "SELECT p.ended_at,s.timezone FROM reps p JOIN sessions s ON s.id=p.session_id WHERE p.user_id=? AND p.counted=1 AND s.status!='active'",
            (repo.uid,),
        ):
            stamp = datetime.fromisoformat(r["ended_at"]).astimezone(ZoneInfo(r["timezone"]))
            events.append((stamp.date().isoformat(), 1, stamp.strftime("%H:%M:%S %Z")))
        for r in c.execute(
            """SELECT t.reps,t.ended_at,r.ended_at run_end,r.timezone FROM original_workout_sets t
            JOIN original_workout_runs r ON r.id=t.run_id WHERE r.user_id=? AND r.status!='active'""",
            (repo.uid,),
        ):
            stamp = datetime.fromisoformat(r["ended_at"] or r["run_end"]).astimezone(ZoneInfo(r["timezone"]))
            events.append((stamp.date().isoformat(), r["reps"], stamp.strftime("%H:%M:%S %Z")))
    from services.workout_extension.activity import activity_rows

    for row in activity_rows(repo):
        if row["historical"]:
            events.append((row["local_date"], row["reps"], "Historical exercise totals — date only"))
    daily = defaultdict(lambda: {"reps": 0, "times": set()})
    for day, reps, stamp in events:
        daily[day]["reps"] += reps
        if reps:
            daily[day]["times"].add(stamp)
    result = []
    for n in range(days):
        day = (today - timedelta(days=days - 1 - n)).isoformat()
        result.append(
            {
                "date": day,
                "reps": daily[day]["reps"],
                "Recorded at": "; ".join(sorted(daily[day]["times"])) or "No recorded repetitions",
            }
        )
    return result


def schedule_history(repo):
    import json

    results = []
    for plan in repo.plans():
        if plan["status"] not in ("missed", "cancelled", "done"):
            continue
        # Verified completion is already represented by actual workout records.
        with repo.connection() as c:
            verified = c.execute(
                "SELECT 1 FROM original_workout_runs WHERE user_id=? AND schedule_id=? AND status='completed'",
                (repo.uid, plan["id"]),
            ).fetchone()
            if not verified:
                verified = c.execute(
                    "SELECT 1 FROM sessions WHERE user_id=? AND plan_id=? AND status='completed'",
                    (repo.uid, plan["id"]),
                ).fetchone()
        if plan["status"] == "done" and verified:
            continue
        results.append(
            {
                "Schedule ID": plan["id"],
                "Workout": plan["title"],
                "Scheduled local time": datetime.fromisoformat(plan["starts_at"])
                .astimezone(ZoneInfo(plan["timezone"]))
                .strftime("%Y-%m-%d %H:%M %Z"),
                "Planned exercises": ", ".join(i["exercise"] for i in json.loads(plan["items_json"])),
                "Status": {
                    "missed": "Not performed",
                    "cancelled": "Cancelled",
                    "done": "Historical completion status — movement unverified",
                }[plan["status"]],
                "Actual reps / sets": "Not recorded by this schedule",
            }
        )
    return results
