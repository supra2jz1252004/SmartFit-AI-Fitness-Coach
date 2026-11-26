"""Read aggregate workout activity without inserting sensor evidence or history."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo


def activity_rows(repo):
    with repo.connection() as c:
        rows = [
            dict(r)
            for r in c.execute(
                "SELECT s.*, (SELECT COUNT(*) FROM reps p WHERE p.session_id=s.id AND p.counted=1) reps, (SELECT COUNT(*) FROM sets t WHERE t.session_id=s.id) sets FROM sessions s WHERE s.user_id=? AND s.status!='active' ORDER BY s.started_at DESC",
                (repo.uid,),
            )
        ]
    for row in rows:
        row.update(workout_key=row.get("run_id") or row["id"], duration_known=True, historical=False)
    with repo.connection() as c:
        totals = c.execute(
            """SELECT r.id,r.title,r.started_at,r.ended_at,r.local_date,r.status,
            t.entry_index,t.exercise,SUM(t.reps) reps,SUM(t.completed) sets,
            SUM(t.active_seconds) active_seconds
            FROM original_workout_runs r JOIN original_workout_sets t ON t.run_id=r.id
            WHERE r.user_id=? AND r.status!='active'
            GROUP BY r.id,t.entry_index ORDER BY r.started_at DESC,t.entry_index""",
            (repo.uid,),
        ).fetchall()
        for row in totals:
            item = dict(row)
            item.update(
                workout_key=item["id"],
                duration_known=item["active_seconds"] is not None,
                active_seconds=item["active_seconds"] or 0,
                historical=False,
                difficulty="As planned",
            )
            rows.append(item)
        historical = c.execute(
            """SELECT e.* FROM exercises e
            WHERE (e.user_id=? OR e.user_id IN (SELECT legacy_user_id FROM legacy_claims WHERE user_id=?))
            AND NOT EXISTS(SELECT 1 FROM original_workout_sets t WHERE t.legacy_id=e.id)
            ORDER BY e.created_at DESC""",
            (repo.uid, repo.uid),
        ).fetchall()
    zone = ZoneInfo(repo.profile()["preferences"]["timezone"])
    for row in historical:
        # The old repository used SQLite CURRENT_TIMESTAMP (UTC), with no saved
        # account timezone. Display in the account's current timezone; no XP backfill.
        when = datetime.fromisoformat(row["created_at"])
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        rows.append(
            {
                "id": f"history:{row['id']}",
                "exercise": row["exercise_name"],
                "started_at": when.isoformat(),
                "ended_at": when.isoformat(),
                "local_date": when.astimezone(zone).date().isoformat(),
                "status": "historical totals",
                "reps": row["reps"],
                "sets": row["sets"],
                "active_seconds": 0,
                "duration_known": False,
                "historical": True,
                "workout_key": None,
                "difficulty": "Not recorded",
            }
        )
    return rows
