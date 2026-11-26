"""User-controlled plans and immutable completed-set boundaries.

All mutations use the authenticated UserStore connection. AI tools can propose,
but only explicit UI handlers save approved plans or edit live targets.
"""

import json
import uuid
from itertools import accumulate

from services.models import WorkoutItem, WorkoutPlan, utcnow


def migrate_planning(c):
    for table, additions in {
        "sessions": {
            "run_id": "TEXT",
            "item_index": "INTEGER",
            "original_item_json": "TEXT",
            "target_revision": "INTEGER NOT NULL DEFAULT 0",
        },
        "plans": {"original_items_json": "TEXT"},
    }.items():
        columns = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
        for name, sql in additions.items():
            if name not in columns:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {sql}")
    c.execute("""CREATE TABLE IF NOT EXISTS workout_plans(
        id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        editor_key TEXT NOT NULL, draft_json TEXT NOT NULL, approved_json TEXT,
        original_json TEXT, source_id TEXT, revision INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL, UNIQUE(user_id,editor_key))""")
    c.execute("""CREATE TABLE IF NOT EXISTS workout_runs(
        id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        items_json TEXT NOT NULL, original_json TEXT, title TEXT NOT NULL,
        current_index INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'active',
        schedule_id TEXT, created_at TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS session_targets(
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        number INTEGER NOT NULL CHECK(number BETWEEN 1 AND 10),
        reps INTEGER NOT NULL CHECK(reps BETWEEN 1 AND 30),
        rest_seconds INTEGER NOT NULL CHECK(rest_seconds BETWEEN 15 AND 300),
        source TEXT NOT NULL, PRIMARY KEY(session_id,number))""")
    # Additive backfill retains original sets/reps and every existing evidence row.
    for s in c.execute(
        "SELECT * FROM sessions WHERE NOT EXISTS (SELECT 1 FROM session_targets t WHERE t.session_id=sessions.id)"
    ).fetchall():
        for number in range(1, s["target_sets"] + 1):
            c.execute(
                "INSERT INTO session_targets VALUES(?,?,?,?,?,'legacy')",
                (s["id"], s["user_id"], number, s["reps_per_set"], s["rest_seconds"]),
            )
    c.execute("INSERT OR IGNORE INTO schema_migrations VALUES(5,?)", (utcnow().isoformat(),))


class PlanningStore:
    def selected_workout(self):
        with self.connection() as c:
            row = c.execute(
                "SELECT editor_key FROM workout_selection WHERE user_id=?", (self.uid,)
            ).fetchone()
            return row[0] if row else "manual"

    def select_workout(self, key):
        self.editor(key)
        with self.connection(True) as c:
            c.execute(
                "INSERT INTO workout_selection VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET editor_key=excluded.editor_key",
                (self.uid, key),
            )

    def approve_workout_proposal(self, proposal_id, revision):
        key = "proposal:" + proposal_id
        with self.connection(True) as c:
            p = c.execute(
                "SELECT * FROM proposals WHERE id=? AND user_id=? AND kind='workout' AND status='proposed'",
                (proposal_id, self.uid),
            ).fetchone()
            row = c.execute(
                "SELECT * FROM workout_plans WHERE user_id=? AND editor_key=?", (self.uid, key)
            ).fetchone()
            if not p or not row or row["revision"] != revision:
                raise ValueError("This proposal changed. Review the current targets again.")
            WorkoutPlan.model_validate_json(row["draft_json"])
            c.execute(
                "UPDATE workout_plans SET approved_json=draft_json,revision=revision+1,updated_at=? WHERE id=? AND user_id=?",
                (utcnow().isoformat(), row["id"], self.uid),
            )
            c.execute(
                "UPDATE proposals SET status='accepted' WHERE id=? AND user_id=?", (proposal_id, self.uid)
            )
            c.execute(
                "INSERT INTO workout_selection VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET editor_key=excluded.editor_key",
                (self.uid, key),
            )
        return self.editor(key)

    def saved_workouts(self):
        with self.connection() as c:
            return [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM workout_plans WHERE user_id=? ORDER BY updated_at DESC", (self.uid,)
                )
            ]

    def editor(self, key, initial=None, original=None, source_id=None):
        with self.connection(True) as c:
            if initial is not None:
                initial = WorkoutPlan.model_validate(initial).model_dump_json()
                if original is not None:
                    original = WorkoutPlan.model_validate(original).model_dump_json()
                c.execute(
                    """INSERT OR IGNORE INTO workout_plans
                    (id,user_id,editor_key,draft_json,original_json,source_id,updated_at)
                    VALUES(?,?,?,?,?,?,?)""",
                    (str(uuid.uuid4()), self.uid, key, initial, original, source_id, utcnow().isoformat()),
                )
            row = c.execute(
                "SELECT * FROM workout_plans WHERE user_id=? AND editor_key=?", (self.uid, key)
            ).fetchone()
            if row is None:
                raise PermissionError("Workout plan unavailable")
            return dict(row)

    def save_editor(self, key, plan, revision, *, approve=False):
        plan = WorkoutPlan.model_validate(plan)
        data = plan.model_dump_json()
        with self.connection(True) as c:
            changed = c.execute(
                """UPDATE workout_plans SET draft_json=?,
                approved_json=CASE WHEN ? THEN ? ELSE approved_json END,
                revision=revision+1,updated_at=? WHERE user_id=? AND editor_key=? AND revision=?""",
                (data, approve, data, utcnow().isoformat(), self.uid, key, revision),
            ).rowcount
            if not changed:
                raise ValueError("This plan changed in another tab. Reload before editing.")
        return self.editor(key)

    def reset_editor(self, key, revision):
        row = self.editor(key)
        if not row["original_json"]:
            raise ValueError("This plan has no AI recommendation")
        return self.save_editor(key, json.loads(row["original_json"]), revision)

    def run(self, run_id, c=None):
        if c is None:
            with self.connection() as db:
                return self.run(run_id, db)
        row = c.execute("SELECT * FROM workout_runs WHERE id=? AND user_id=?", (run_id, self.uid)).fetchone()
        if not row:
            raise PermissionError("Workout unavailable")
        return dict(row)

    def active_run(self):
        with self.connection() as c:
            row = c.execute(
                "SELECT * FROM workout_runs WHERE user_id=? AND status='active'", (self.uid,)
            ).fetchone()
            return dict(row) if row else None

    def start_plan(self, key, schedule_id=None):
        row = self.editor(key)
        if not row["approved_json"] or row["draft_json"] != row["approved_json"]:
            raise ValueError("Save the edited plan before starting")
        plan = WorkoutPlan.model_validate_json(row["approved_json"])
        with self.connection(True) as c:
            current = c.execute(
                "SELECT revision FROM workout_plans WHERE id=? AND user_id=?", (row["id"], self.uid)
            ).fetchone()
            if not current or current["revision"] != row["revision"]:
                raise ValueError("This plan changed. Review it again before starting.")
            if c.execute(
                "SELECT 1 FROM workout_runs WHERE user_id=? AND status='active'", (self.uid,)
            ).fetchone():
                raise ValueError("Finish the active workout first")
            if schedule_id:
                saved = c.execute(
                    "SELECT * FROM plans WHERE id=? AND user_id=? AND status='planned'",
                    (schedule_id, self.uid),
                ).fetchone()
                if not saved or [
                    WorkoutItem.model_validate(i).model_dump() for i in json.loads(saved["items_json"])
                ] != [i.model_dump() for i in plan.items]:
                    raise ValueError("Confirm the edited schedule before starting it")
            rid = str(uuid.uuid4())
            c.execute(
                """INSERT INTO workout_runs(id,user_id,items_json,original_json,title,schedule_id,created_at)
                VALUES(?,?,?,?,?,?,?)""",
                (
                    rid,
                    self.uid,
                    json.dumps([i.model_dump() for i in plan.items]),
                    row["original_json"],
                    plan.title,
                    schedule_id,
                    utcnow().isoformat(),
                ),
            )
            return self.start_session(plan.items[0], schedule_id, run_id=rid, item_index=0, c=c)

    def continue_run(self, run_id):
        with self.connection(True) as c:
            run = self.run(run_id, c)
            if run["status"] != "active":
                raise ValueError("This workout has ended")
            items = json.loads(run["items_json"])
            current = run["current_index"]
            previous = c.execute(
                "SELECT status FROM sessions WHERE run_id=? AND item_index=? AND user_id=?",
                (run_id, current, self.uid),
            ).fetchone()
            if not previous or previous["status"] == "active" or current + 1 >= len(items):
                raise ValueError("Finish this exercise before continuing")
            current += 1
            sid = self.start_session(
                WorkoutItem.model_validate(items[current]),
                run["schedule_id"],
                run_id=run_id,
                item_index=current,
                c=c,
            )
            c.execute(
                "UPDATE workout_runs SET current_index=? WHERE id=? AND user_id=?",
                (current, run_id, self.uid),
            )
            return sid

    def end_run(self, run_id):
        with self.connection(True) as c:
            run = self.run(run_id, c)
            rows = c.execute(
                "SELECT status FROM sessions WHERE run_id=? AND user_id=?", (run_id, self.uid)
            ).fetchall()
            if any(r[0] == "active" for r in rows):
                raise ValueError("Finish the active exercise first")
            complete = len(rows) == len(json.loads(run["items_json"])) and all(
                r[0] == "completed" for r in rows
            )
            c.execute(
                "UPDATE workout_runs SET status=? WHERE id=? AND user_id=?",
                ("completed" if complete else "partial", run_id, self.uid),
            )

    def targets(self, session_id, c=None):
        if c is None:
            with self.connection() as db:
                return self.targets(session_id, db)
        self.session(session_id, c)
        return [
            dict(r)
            for r in c.execute(
                "SELECT number,reps,rest_seconds,source FROM session_targets WHERE session_id=? AND user_id=? ORDER BY number",
                (session_id, self.uid),
            )
        ]

    @staticmethod
    def boundaries(targets):
        return list(accumulate(t["reps"] for t in targets))

    def update_targets(
        self, session_id, targets, revision, *, allow_current=False, owner=None, proposal_id=None
    ):
        # Validation and all comparisons happen in one transaction.
        if not 1 <= len(targets) <= 10:
            raise ValueError("Choose 1–10 sets")
        for t in targets:
            if type(t["reps"]) is not int or type(t["rest_seconds"]) is not int:
                raise ValueError("Targets must be whole numbers")
            WorkoutItem(exercise="Squats", reps=t["reps"], rest_seconds=t["rest_seconds"])
        with self.connection(True) as c:
            s = self.session(session_id, c)
            if s["status"] != "active" or s["target_revision"] != revision:
                raise ValueError("Targets changed. Reload this workout before editing.")
            lease = c.execute("SELECT * FROM session_leases WHERE session_id=?", (session_id,)).fetchone()
            if lease and lease["expires_at"] > utcnow().isoformat() and lease["owner"] != owner:
                raise ValueError("Pause the camera in the other browser before editing")
            old = self.targets(session_id, c)
            count = c.execute(
                "SELECT COUNT(*) FROM reps WHERE session_id=? AND counted=1", (session_id,)
            ).fetchone()[0]
            boundaries = self.boundaries(old)
            complete = sum(count >= end for end in boundaries)
            in_set = count - (boundaries[complete - 1] if complete else 0)
            locked = min(len(old), complete + int(in_set > 0 or not allow_current))
            if len(targets) <= complete < len(old):
                raise ValueError("Keep at least one upcoming set, or use Stop / Finish workout to end now.")
            if len(targets) < locked or any(
                any(targets[i][k] != old[i][k] for k in ("reps", "rest_seconds")) for i in range(locked)
            ):
                raise ValueError("Completed and in-progress sets cannot be changed")
            if proposal_id:
                p = c.execute(
                    "SELECT * FROM proposals WHERE id=? AND user_id=? AND kind='adjustment' AND status='proposed'",
                    (proposal_id, self.uid),
                ).fetchone()
                if not p:
                    raise ValueError("Suggestion is no longer available")
                payload = json.loads(p["payload_json"])
                if payload["session_id"] != session_id or payload["revision"] != revision:
                    raise ValueError("Your manual edits take priority. This suggestion is outdated.")
                c.execute("UPDATE proposals SET status='accepted' WHERE id=?", (proposal_id,))
            c.execute(
                "DELETE FROM session_targets WHERE session_id=? AND user_id=? AND number>?",
                (session_id, self.uid, locked),
            )
            for i, target in enumerate(targets[locked:], locked + 1):
                c.execute(
                    "INSERT INTO session_targets VALUES(?,?,?,?,?,?)",
                    (
                        session_id,
                        self.uid,
                        i,
                        target["reps"],
                        target["rest_seconds"],
                        "accepted_ai" if proposal_id else "manual",
                    ),
                )
            c.execute(
                "UPDATE sessions SET target_sets=?,reps_per_set=?,rest_seconds=?,target_revision=target_revision+1 WHERE id=? AND user_id=?",
                (len(targets), targets[0]["reps"], targets[0]["rest_seconds"], session_id, self.uid),
            )
        return self.targets(session_id)

    def schedule_completed(self, c, plan, session):
        items = json.loads(plan["items_json"])
        if session["run_id"]:
            run = self.run(session["run_id"], c)

            def normalize(values):
                return [WorkoutItem.model_validate(i).model_dump() for i in values]

            if normalize(json.loads(run["items_json"])) != normalize(items):
                return False
            # A schedule run snapshots each confirmed item and uses its approved live targets.
            return all(
                c.execute(
                    "SELECT 1 FROM sessions WHERE user_id=? AND run_id=? AND item_index=? AND status='completed'",
                    (self.uid, session["run_id"], i),
                ).fetchone()
                for i in range(len(items))
            )
        # Preserve legacy single-exercise sessions without matching duplicates twice.
        candidates = list(
            c.execute(
                "SELECT * FROM sessions WHERE user_id=? AND plan_id=? AND status='completed'",
                (self.uid, plan["id"]),
            )
        )
        for raw in items:
            item = WorkoutItem.model_validate(raw)
            match = next(
                (
                    s
                    for s in candidates
                    if s["exercise"] == item.exercise
                    and [t["reps"] for t in self.targets(s["id"], c)] == item.targets
                ),
                None,
            )
            if match is None:
                return False
            candidates.remove(match)
        return True
