"""Account-scoped, read-only observations using the existing activity/lifecycle rules."""

from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from services.models import utcnow
from services.persistence.schedule_lifecycle import eligible, linked_started
from services.persistence.store import unpack
from services.workout_extension.activity import activity_rows


def observe(repo, now=None, previous=None):
    now = now or utcnow()
    saved = repo.profile()["preferences"]
    profile = {
        k: saved.get(k)
        for k in ("goal", "experience", "preferences", "timezone", "weekly_sessions", "daily_minutes")
    }
    age = saved.get("age")
    profile["age_band"] = "not provided" if age is None else "under 18" if age < 18 else "adult"
    zone = ZoneInfo(profile.get("timezone") or "UTC")
    today = now.astimezone(zone).date()
    first = today - timedelta(days=27)
    recent = []
    for row in activity_rows(repo):
        stamp = datetime.fromisoformat(row["started_at"])
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        day = row.get("local_date") or stamp.astimezone(zone).date().isoformat()
        if first.isoformat() <= day <= today.isoformat() and stamp <= now:
            recent.append({**row, "local_date": day})
    performed = {r["workout_key"] for r in recent if r["workout_key"] and r["sets"] > 0}
    completed = {
        r["workout_key"] for r in recent if r["workout_key"] and r["sets"] > 0 and r["status"] == "completed"
    }
    days = {r["local_date"] for r in recent if r["sets"] > 0}
    summary = {
        "window_start": first.isoformat(),
        "window_end": today.isoformat(),
        "recorded_workouts": len(performed),
        "completed_workouts": len(completed),
        "active_days": len(days),
        "reps": sum(r["reps"] for r in recent),
        "sets": sum(r["sets"] for r in recent),
        "legacy_records": sum(bool(r["historical"]) for r in recent),
    }
    facts = {
        "profile": "Saved profile: " + "; ".join(f"{k}: {v}" for k, v in profile.items() if v is not None),
        "activity": f"Last 28 local calendar days: {len(performed)} recorded workouts with completed sets, {len(completed)} marked completed; {summary['reps']} recorded reps and {summary['sets']} completed sets including legacy totals.",
        "frequency": f"Activity recorded on {len(days)} of the last 28 local calendar days. Days without records are unknown or rest days, not missed workouts.",
    }
    limitations = [
        "Records may be incomplete; absence of an exercise is not evidence that it was deliberately skipped.",
        "Recorded volume alone does not establish strength or fitness improvement; load and exertion are not consistently available.",
    ]
    if not recent:
        limitations.append(
            "No workout activity is recorded in the last 28 days; use a manageable starting recommendation."
        )
    if summary["legacy_records"]:
        limitations.append(
            "Legacy aggregate records contribute reps/sets, but do not establish verified completed sessions or measured movement duration."
        )
    by_exercise = defaultdict(list)
    for row in recent:
        if row["sets"] > 0 or row["reps"] > 0:
            by_exercise[row["exercise"]].append(row)
    for exercise, rows in sorted(by_exercise.items()):
        workouts = {r["workout_key"] for r in rows if r["workout_key"] and r["sets"] > 0}
        facts["exercise:" + exercise] = (
            f"{exercise}: {sum(r['reps'] for r in rows)} recorded reps, {sum(r['sets'] for r in rows)} sets across {len(workouts)} identifiable workouts; {sum(bool(r['historical']) for r in rows)} legacy aggregate records."
        )
        grouped = {}
        for row in rows:
            if row["historical"] or row["status"] != "completed" or not row["sets"]:
                continue
            entry = grouped.setdefault(row["workout_key"], {"date": row["local_date"], "sets": 0, "reps": 0})
            entry["sets"] += row["sets"]
            entry["reps"] += row["reps"]
        pairs = sorted(grouped.values(), key=lambda r: r["date"])
        if len(pairs) >= 2 and pairs[-2]["sets"] == pairs[-1]["sets"]:
            a, b = pairs[-2:]
            facts["progress:" + exercise] = (
                f"{exercise}, latest two completed workouts with {a['sets']} sets each: {a['reps']} reps on {a['date']}, then {b['reps']} on {b['date']}. This compares recorded volume only; load, effort and form may differ."
            )
    schedules = []
    # repo.plans() reconciles and writes statuses. Analysis must remain read-only:
    # apply the same lifecycle predicates without committing reconciliation.
    with repo.connection() as c:
        for raw in c.execute("SELECT * FROM plans WHERE user_id=? ORDER BY starts_at DESC", (repo.uid,)):
            plan = dict(raw)
            when = datetime.fromisoformat(plan["starts_at"])
            if when.astimezone(zone).date() < first:
                continue
            verified = c.execute(
                "SELECT 1 FROM original_workout_runs WHERE user_id=? AND schedule_id=? AND status='completed' UNION ALL SELECT 1 FROM sessions WHERE user_id=? AND plan_id=? AND status='completed' LIMIT 1",
                (repo.uid, plan["id"], repo.uid, plan["id"]),
            ).fetchone()
            status = plan["status"]
            if status == "done":
                status = "completed" if verified else "unverified historical completion"
            elif status == "planned":
                status = (
                    "started" if linked_started(c, plan) else "upcoming" if eligible(plan, now) else "missed"
                )
            schedules.append(
                {
                    "status": status,
                    "date": when.astimezone(zone).isoformat(),
                    "exercises": [i["exercise"] for i in unpack(plan["items_json"], [])],
                }
            )
    counts = Counter(s["status"] for s in schedules)
    summary["missed_schedules"] = counts["missed"]
    facts["schedules"] = (
        "Schedules since "
        + first.isoformat()
        + ": "
        + ", ".join(
            f"{counts[k]} {k}"
            for k in (
                "upcoming",
                "started",
                "completed",
                "missed",
                "cancelled",
                "unverified historical completion",
            )
        )
        + ". Only expired scheduled appointments without a qualifying started run count as missed. Cancelled appointments are separate."
    )
    for index, row in enumerate(s for s in schedules if s["status"] == "missed"):
        if index >= 5:
            break
        facts[f"missed:{index}"] = (
            f"Missed scheduled workout at {row['date']}: {', '.join(row['exercises'])}. Do not add catch-up volume."
        )
    form = defaultdict(Counter)
    samples = Counter()
    for row in repo.evidence(limit=1000):
        evidence = row["evidence"]
        stamp = datetime.fromisoformat(evidence["ended_at"])
        if not first <= stamp.astimezone(zone).date() <= today or stamp > now:
            continue
        if evidence.get("assessment") != "observed" or evidence.get("observed_fraction", 0) < 0.6:
            continue
        observable = evidence.get("observable_issues")
        if observable is None:
            continue
        exercise = evidence["exercise"]
        samples[exercise] += 1
        form[exercise].update(set(evidence.get("issues", [])) & set(observable))
    for exercise, count in samples.items():
        if count >= 3:
            facts["form:" + exercise] = (
                f"{exercise}: {count} usable saved form observations; observed issue counts: {dict(form[exercise])}. These are limited detector observations, not a diagnosis or full posture assessment."
            )
    form_available = any(k.startswith("form:") for k in facts)
    if not form_available:
        limitations.append(
            "Detailed historical posture analysis is unavailable: insufficient saved, usable form observations. Current original counters store totals, not detailed pose history. Form advice must be general guidance."
        )
    evaluation = "No previous recommendation in this session to evaluate."
    if previous:
        since = previous["observed_at"]
        later = [
            r
            for r in recent
            if r["status"] == "completed"
            and r["sets"] > 0
            and datetime.fromisoformat(r["started_at"]) > datetime.fromisoformat(since)
        ]
        n = len({r["workout_key"] for r in later if r["workout_key"]})
        if n >= 2:
            recommended = {i.exercise for i in previous["recommendation"].plan.items}
            matched = sorted({r["exercise"] for r in later} & recommended)
            evaluation = f"Since the previous recommendation, {n} completed workouts were recorded. Recommended exercises subsequently recorded: {', '.join(matched) or 'none'}. Targets may have been edited; this does not establish adherence or a causal benefit."
            facts["evaluation"] = evaluation
        else:
            evaluation = "Not enough later activity to evaluate the previous recommendation; at least two later completed workouts are needed."
    return {
        "observed_at": now.isoformat(),
        "profile": profile,
        "summary": summary,
        "facts": facts,
        "limitations": limitations,
        "form_available": form_available,
        "evaluation": evaluation,
    }
