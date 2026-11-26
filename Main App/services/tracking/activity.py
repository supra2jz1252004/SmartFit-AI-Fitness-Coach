"""Deterministic statistics from committed sessions; no frame-based rewards."""

from collections import defaultdict
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from services.models import utcnow
from services.tracking.calendar import calendar_positions
from services.workout_extension.activity import activity_rows


def streaks(days, today):
    ordered = sorted(set(days))
    longest = run = 0
    previous = None
    for day in ordered:
        run = run + 1 if previous and day == previous + timedelta(days=1) else 1
        longest = max(longest, run)
        previous = day
    current = 0
    cursor = today if today in ordered else today - timedelta(days=1)
    present = set(ordered)
    while cursor in present:
        current += 1
        cursor -= timedelta(days=1)
    return current, longest


def dashboard_data(repo, now=None):
    profile = repo.profile()["preferences"]
    today = (now or utcnow()).astimezone(ZoneInfo(profile.get("timezone", "UTC"))).date()
    rows = activity_rows(repo)
    daily = defaultdict(lambda: {"sessions": 0, "reps": 0, "sets": 0, "minutes": 0.0})
    best = {}
    counted_workouts = set()
    for session in rows:
        if not session["local_date"]:
            continue
        day = date.fromisoformat(session["local_date"])
        item = daily[day]
        identity = (day, session["workout_key"])
        if session["sets"] > 0 and session["workout_key"] and identity not in counted_workouts:
            item["sessions"] += 1
            counted_workouts.add(identity)
        item["reps"] += session["reps"]
        item["sets"] += session["sets"]
        item["minutes"] += session["active_seconds"] / 60
        if not session["historical"]:
            best[session["exercise"]] = max(best.get(session["exercise"], 0), session["reps"])
    days = [d for d, v in daily.items() if v["sets"] > 0 and d <= today]
    current, longest = streaks(days, today)
    start = today - timedelta(days=364)
    calendar = calendar_positions(
        [
            {
                "date": (d := start + timedelta(days=i)).isoformat(),
                **daily[d],
            }
            for i in range(365)
        ]
    )
    week_start = today - timedelta(days=today.weekday())
    weekly = {
        key: sum(v[key] for d, v in daily.items() if week_start <= d <= today)
        for key in ("sessions", "reps", "sets", "minutes")
    }
    xp = repo.xp()
    return {
        "today": today,
        "daily": dict(daily[today]),
        "weekly": weekly,
        "calendar": calendar,
        "current_streak": current,
        "longest_streak": longest,
        "total_workouts": sum(v["sessions"] for v in daily.values()),
        "total_reps": sum(s["reps"] for s in rows),
        "total_sets": sum(s["sets"] for s in rows),
        "total_minutes": sum(s["active_seconds"] for s in rows) / 60,
        "personal_bests": best,
        "sessions": rows,
        "xp": xp["points"],
        "level": 1 + xp["points"] // 200,
        "badges": xp["badges"],
        "unknown_duration_records": sum(not r["duration_known"] for r in rows),
        "historical_reps": sum(r["reps"] for r in rows if r["historical"]),
        "historical_sets": sum(r["sets"] for r in rows if r["historical"]),
    }
