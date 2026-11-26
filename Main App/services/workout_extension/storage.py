"""Actual aggregate results, never synthetic per-repetition evidence."""

import json
import uuid
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from services.config.workout_config import EXERCISE_OPTIONS


def normalize(items):
    if not 1 <= len(items) <= 5:
        raise ValueError("Choose one to five exercise entries")
    result = []
    for raw in items:
        entry = {k: raw[k] for k in ("exercise", "sets", "reps", "rest_seconds")}
        if entry["exercise"] not in EXERCISE_OPTIONS:
            raise ValueError("Choose a supported exercise")
        for key, low, high in (("sets", 1, 50), ("reps", 1, 50), ("rest_seconds", 0, 300)):
            if type(entry[key]) is not int or not low <= entry[key] <= high:
                raise ValueError(f"{key}: choose {low}–{high}")
        entry["set_reps"] = list(raw.get("set_reps") or [entry["reps"]] * entry["sets"])
        if len(entry["set_reps"]) != entry["sets"] or any(
            type(n) is not int or not 1 <= n <= 50 for n in entry["set_reps"]
        ):
            raise ValueError("Each set needs a repetition target from 1 to 50")
        result.append(entry)
    return result


def migrate(c):
    c.execute("""CREATE TABLE IF NOT EXISTS original_workout_runs(
        id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        title TEXT NOT NULL, items_json TEXT NOT NULL, source_key TEXT NOT NULL,
        schedule_id TEXT, schedule_revision TEXT, timezone TEXT NOT NULL,
        started_at TEXT NOT NULL, ended_at TEXT, local_date TEXT,
        status TEXT NOT NULL DEFAULT 'active', state_json TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 0, spoken_json TEXT NOT NULL DEFAULT '[]')""")
    c.execute("""CREATE TABLE IF NOT EXISTS original_workout_sets(
        run_id TEXT NOT NULL REFERENCES original_workout_runs(id) ON DELETE CASCADE,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        entry_index INTEGER NOT NULL, set_index INTEGER NOT NULL, exercise TEXT NOT NULL,
        target INTEGER NOT NULL, reps INTEGER NOT NULL, completed INTEGER NOT NULL,
        started_at TEXT, ended_at TEXT, active_seconds REAL,
        legacy_id INTEGER REFERENCES exercises(id) ON DELETE SET NULL, PRIMARY KEY(run_id,entry_index,set_index))""")
    c.execute("INSERT OR IGNORE INTO schema_migrations VALUES(7,?)", (datetime.now(UTC).isoformat(),))


class WorkoutStore:
    def __init__(self, repo):
        self.repo = repo

    def choices(self):
        choices = {"quick": {"label": "Quick workout", "items": None}}
        from services.persistence.schedule_lifecycle import eligible

        for row in self.repo.plans():
            if not eligible(row):
                continue
            when = datetime.fromisoformat(row["starts_at"]).astimezone(ZoneInfo(row["timezone"]))
            choices["schedule:" + row["id"]] = {
                "label": f"Scheduled · {row['title']} · {when:%d %b %Y %H:%M} {row['timezone']} · {row['id'][:8]}",
                "title": row["title"],
                "items": normalize(json.loads(row["items_json"])),
                "schedule_id": row["id"],
                "schedule_revision": row["updated_at"],
            }
        return choices

    def get(self, run_id, c=None):
        if c is None:
            with self.repo.connection() as connection:
                return self.get(run_id, connection)
        row = c.execute(
            "SELECT * FROM original_workout_runs WHERE id=? AND user_id=?", (run_id, self.repo.uid)
        ).fetchone()
        if not row:
            raise PermissionError("Workout unavailable")
        return dict(row)

    def active(self):
        with self.repo.connection() as c:
            row = c.execute(
                "SELECT * FROM original_workout_runs WHERE user_id=? AND status='active' ORDER BY started_at DESC LIMIT 1",
                (self.repo.uid,),
            ).fetchone()
            return dict(row) if row else None

    def start(self, items, state, source_key="quick", run_id=None, now=None, expected_schedule_revision=None):
        items = normalize(items)
        choices = self.choices()
        if source_key not in choices:
            raise PermissionError("Approved plan is no longer available")
        source = choices[source_key]
        if (
            expected_schedule_revision is not None
            and source.get("schedule_revision") != expected_schedule_revision
        ):
            raise ValueError("The schedule changed. Select it again to review its current targets.")
        run_id = run_id or str(uuid.uuid4())
        now = now or datetime.now(UTC)
        zone = self.repo.profile()["preferences"]["timezone"]
        with self.repo.connection(True) as c:
            existing = c.execute("SELECT user_id FROM original_workout_runs WHERE id=?", (run_id,)).fetchone()
            if existing:
                return self.get(run_id, c)
            c.execute(
                """INSERT INTO original_workout_runs
                (id,user_id,title,items_json,source_key,schedule_id,schedule_revision,timezone,started_at,state_json)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    run_id,
                    self.repo.uid,
                    source.get("title", "Quick workout"),
                    json.dumps(items),
                    source_key,
                    source.get("schedule_id"),
                    source.get("schedule_revision"),
                    zone,
                    now.isoformat(),
                    json.dumps(state),
                ),
            )
            return self.get(run_id, c)

    def flush(self, run_id, snapshot, revision, now=None):
        """Atomically commit totals, legacy display rows and existing reward rules."""
        now = now or datetime.now(UTC)
        with self.repo.connection(True) as c:
            run = self.get(run_id, c)
            if run["status"] != "active":
                return run
            if run["revision"] != revision:
                raise ValueError(
                    "This workout was updated elsewhere. Reload Workout to use its saved results."
                )
            items = json.loads(run["items_json"])
            rows = list(snapshot["results"])
            key = (snapshot["index"], snapshot["set_index"])
            if snapshot["reps"] and not any((r["index"], r["set_index"]) == key for r in rows):
                rows.append(
                    {
                        "index": key[0],
                        "set_index": key[1],
                        "target": items[key[0]]["set_reps"][key[1]],
                        "reps": snapshot["reps"],
                        "completed": False,
                        "started_at": snapshot["started_at"],
                        "ended_at": None,
                    }
                )
            for result in rows:
                index, number = result["index"], result["set_index"]
                entry = items[index]
                if not 0 <= number < entry["sets"] or result["target"] != entry["set_reps"][number]:
                    raise ValueError("Set targets do not match the started workout")
                if result["reps"] < 0 or type(result["reps"]) is not int:
                    raise ValueError("Invalid detector total")
                if result["completed"] and result["reps"] < result["target"]:
                    raise ValueError("Incomplete target cannot complete a set")
                prior = c.execute(
                    "SELECT * FROM original_workout_sets WHERE run_id=? AND entry_index=? AND set_index=?",
                    (run_id, index, number),
                ).fetchone()
                if prior and prior["completed"]:
                    if prior["reps"] != result["reps"]:
                        raise ValueError("Completed sets cannot change")
                    continue
                if prior and prior["reps"] > result["reps"]:
                    raise ValueError("Recorded repetitions cannot be removed")

                def iso(stamp):
                    return datetime.fromtimestamp(stamp, UTC).isoformat() if stamp is not None else None

                legacy_id = None
                if result["completed"] or snapshot["phase"] == "cancelled":
                    # No known movement-duration measurement: NULL in the bridge,
                    # zero in the old NOT NULL display table; UI explains the gap.
                    legacy_id = c.execute(
                        "INSERT INTO exercises(user_id,exercise_name,reps,sets,time,created_at) VALUES(?,?,?,?,0,?)",
                        (
                            self.repo.uid,
                            entry["exercise"],
                            result["reps"],
                            int(result["completed"]),
                            iso(result["ended_at"]) or now.isoformat(),
                        ),
                    ).lastrowid
                c.execute(
                    """INSERT INTO original_workout_sets
                    (run_id,user_id,entry_index,set_index,exercise,target,reps,completed,started_at,ended_at,legacy_id)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(run_id,entry_index,set_index) DO UPDATE SET
                    reps=excluded.reps,completed=excluded.completed,ended_at=excluded.ended_at,legacy_id=excluded.legacy_id""",
                    (
                        run_id,
                        self.repo.uid,
                        index,
                        number,
                        entry["exercise"],
                        result["target"],
                        result["reps"],
                        int(result["completed"]),
                        iso(result["started_at"]),
                        iso(result["ended_at"]),
                        legacy_id,
                    ),
                )
            status = snapshot["phase"] if snapshot["phase"] in ("completed", "cancelled") else "active"
            day = now.astimezone(ZoneInfo(run["timezone"])).date().isoformat()
            complete_count = c.execute(
                "SELECT COUNT(*) FROM original_workout_sets WHERE run_id=? AND completed=1", (run_id,)
            ).fetchone()[0]
            if status == "completed" and complete_count != sum(i["sets"] for i in items):
                raise ValueError("All planned sets must complete before the workout")
            c.execute(
                "UPDATE original_workout_runs SET state_json=?,revision=revision+1,status=?,ended_at=?,local_date=? WHERE id=? AND user_id=?",
                (
                    json.dumps(snapshot),
                    status,
                    now.isoformat() if status != "active" else None,
                    day,
                    run_id,
                    self.repo.uid,
                ),
            )
            if status != "active":
                if complete_count:
                    for result in c.execute(
                        "SELECT entry_index,set_index FROM original_workout_sets WHERE run_id=? AND completed=1",
                        (run_id,),
                    ).fetchall():
                        reference = f"original:{run_id}:{result['entry_index']}:{result['set_index']}"
                        self.repo._award(c, "sets", reference, day, 5, 100)
                if status == "completed":
                    self.repo._award(c, "daily_session", day, day, 20, 20)
                    if run["schedule_id"]:
                        c.execute(
                            "UPDATE plans SET status='done',updated_at=? WHERE id=? AND user_id=? AND status='planned' AND updated_at=?",
                            (now.isoformat(), run["schedule_id"], self.repo.uid, run["schedule_revision"]),
                        )
                        c.execute(
                            "UPDATE outbox SET status='cancelled' WHERE user_id=? AND kind='reminder' AND reference LIKE ? AND status IN ('pending','failed','unconfigured') AND EXISTS(SELECT 1 FROM plans WHERE id=? AND user_id=? AND status='done')",
                            (self.repo.uid, run["schedule_id"] + ":%", run["schedule_id"], self.repo.uid),
                        )
            return self.get(run_id, c)

    def claim_notice(self, run_id, key):
        with self.repo.connection(True) as c:
            run = self.get(run_id, c)
            spoken = json.loads(run["spoken_json"])
            if key in spoken:
                return False
            spoken.append(key)
            c.execute(
                "UPDATE original_workout_runs SET spoken_json=? WHERE id=? AND user_id=?",
                (json.dumps(spoken), run_id, self.repo.uid),
            )
            return True
