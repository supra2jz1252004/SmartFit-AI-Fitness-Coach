"""Transactional workout lifecycle and deduplicated spoken events, scoped to one account."""

import json
from datetime import UTC, datetime

from services.models import WorkoutItem, utcnow

PREP_SECONDS = 3
TERMINAL = {"COMPLETED", "CANCELLED"}
RESTING = {"RESTING_BETWEEN_SETS", "RESTING_BETWEEN_EXERCISES"}


def migrate_flow(c):
    c.execute("""CREATE TABLE IF NOT EXISTS workout_selection(
        user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        editor_key TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS workout_flow(
        id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        phase TEXT NOT NULL, deadline REAL, remaining REAL NOT NULL DEFAULT 0,
        resume_phase TEXT, handled_sets INTEGER NOT NULL DEFAULT 0,
        revision INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '')""")
    c.execute("""CREATE TABLE IF NOT EXISTS workout_events(
        id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        flow_id TEXT NOT NULL REFERENCES workout_flow(id) ON DELETE CASCADE,
        event_key TEXT NOT NULL, text TEXT NOT NULL, created_at TEXT NOT NULL, delivered_at TEXT,
        UNIQUE(flow_id,event_key))""")
    c.execute("INSERT OR IGNORE INTO schema_migrations VALUES(6,?)", (utcnow().isoformat(),))


class FlowStore:
    def flow(self, session_id, c=None):
        if c is None:
            with self.connection() as db:
                return self.flow(session_id, db)
        s = self.session(session_id, c)
        row = c.execute(
            "SELECT * FROM workout_flow WHERE id=? AND user_id=?", (s["run_id"] or s["id"], self.uid)
        ).fetchone()
        return dict(row) if row else None

    def _event(self, c, flow_id, key, text, now):
        c.execute(
            "INSERT OR IGNORE INTO workout_events(user_id,flow_id,event_key,text,created_at) VALUES(?,?,?,?,?)",
            (self.uid, flow_id, key, text, datetime.fromtimestamp(now, UTC).isoformat()),
        )

    def workout_event(self, session_id, key, text):
        with self.connection(True) as c:
            flow = self.flow(session_id, c)
            if flow:
                self._event(c, flow["id"], key, text, utcnow().timestamp())

    def workout_events(self, session_id):
        with self.connection() as c:
            flow = self.flow(session_id, c)
            if not flow:
                return []
            return [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM workout_events WHERE user_id=? AND flow_id=? ORDER BY id",
                    (self.uid, flow["id"]),
                )
            ]

    def acknowledge_workout_events(self, session_id, ids):
        with self.connection(True) as c:
            flow = self.flow(session_id, c)
            if flow:
                for event_id in ids[:100]:
                    c.execute(
                        "UPDATE workout_events SET delivered_at=COALESCE(delivered_at,?) WHERE id=? AND user_id=? AND flow_id=?",
                        (utcnow().isoformat(), event_id, self.uid, flow["id"]),
                    )

    def _flow_owner(self, c, session_id, owner, now):
        lease = c.execute("SELECT * FROM session_leases WHERE session_id=?", (session_id,)).fetchone()
        if (
            lease
            and lease["owner"] != owner
            and datetime.fromisoformat(lease["expires_at"]).timestamp() > now
        ):
            raise ValueError("This workout is active in another browser")

    def start_flow(self, session_id, owner, now=None):
        now = now if now is not None else utcnow().timestamp()
        with self.connection(True) as c:
            s = self.session(session_id, c)
            self._flow_owner(c, session_id, owner, now)
            if s["status"] != "active":
                raise ValueError("Workout has ended")
            fid = s["run_id"] or session_id
            prior = self.flow(session_id, c)
            if prior and prior["session_id"] != session_id:
                raise ValueError("Resume the currently active exercise")
            c.execute(
                "INSERT OR IGNORE INTO workout_flow(id,user_id,session_id,phase,reason) VALUES(?,?,?,'READY','Waiting for camera tracking')",
                (fid, self.uid, session_id),
            )
            self._event(
                c,
                fid,
                "start",
                f"Let's start your workout with {s['exercise']}. Get into position for set 1.",
                now,
            )
            return self.flow(session_id, c)

    def pause_flow(self, session_id, owner, reason="Workout paused", now=None):
        now = now if now is not None else utcnow().timestamp()
        with self.connection(True) as c:
            flow = self.flow(session_id, c)
            if not flow or flow["phase"] in TERMINAL | {"PAUSED"}:
                return flow
            self._flow_owner(c, flow["session_id"], owner, now)
            remaining = max(0, (flow["deadline"] or now) - now)
            c.execute(
                "UPDATE workout_flow SET resume_phase=phase,phase='PAUSED',remaining=?,deadline=NULL,reason=?,revision=revision+1 WHERE id=? AND user_id=?",
                (remaining, reason, flow["id"], self.uid),
            )
            self._event(
                c,
                flow["id"],
                f"pause:{flow['revision']}",
                reason + ". Your completed repetitions are saved.",
                now,
            )
            return self.flow(session_id, c)

    def resume_flow(self, session_id, owner, now=None):
        now = now if now is not None else utcnow().timestamp()
        with self.connection(True) as c:
            flow = self.flow(session_id, c)
            if not flow:
                return None
            self._flow_owner(c, flow["session_id"], owner, now)
            if flow["phase"] == "PAUSED":
                # Await actual tracking before resuming a frozen timer or preparing a set.
                c.execute(
                    "UPDATE workout_flow SET phase='READY',deadline=NULL,reason='Waiting for camera tracking',revision=revision+1 WHERE id=? AND user_id=?",
                    (flow["id"], self.uid),
                )
            return self.flow(session_id, c)

    def advance_flow(self, session_id, owner, *, tracking, now=None):
        now = now if now is not None else utcnow().timestamp()
        with self.connection(True) as c:
            f = self.flow(session_id, c)
            if not f or f["phase"] in TERMINAL | {"PAUSED"}:
                return f
            s = self.session(f["session_id"], c)
            self._flow_owner(c, s["id"], owner, now)
            targets = self.targets(s["id"], c)
            sets = c.execute("SELECT COUNT(*) FROM sets WHERE session_id=?", (s["id"],)).fetchone()[0]
            phase, deadline, handled = f["phase"], f["deadline"], f["handled_sets"]
            # Persist a just-completed boundary even if capture ended at the same instant.
            if sets > handled:
                handled = sets
                run = self.run(s["run_id"], c) if s["run_id"] else None
                items = json.loads(run["items_json"]) if run else []
                final_exercise = not run or s["item_index"] == len(items) - 1
                final_set = sets == len(targets)
                if final_set and final_exercise:
                    self.finish_session(s["id"], now=datetime.fromtimestamp(now, UTC), c=c)
                    if run:
                        c.execute(
                            "UPDATE workout_runs SET status='completed' WHERE id=? AND user_id=?",
                            (run["id"], self.uid),
                        )
                    phase, deadline = "COMPLETED", None
                    self._event(
                        c,
                        f["id"],
                        "complete",
                        "Excellent work! You've completed your workout. Great job!",
                        now,
                    )
                else:
                    rest = targets[sets - 1]["rest_seconds"]
                    phase = "RESTING_BETWEEN_EXERCISES" if final_set else "RESTING_BETWEEN_SETS"
                    deadline = now + rest
                    next_text = (
                        f"Next is {items[s['item_index'] + 1]['exercise']}."
                        if final_set
                        else f"Then start set {sets + 1}."
                    )
                    self._event(
                        c,
                        f["id"],
                        f"set:{s['id']}:{sets}",
                        f"Set {sets} complete. Rest for {rest} seconds. {next_text}",
                        now,
                    )
            elif not tracking:
                if phase != "READY":
                    remaining = max(0, (deadline or now) - now)
                    c.execute(
                        "UPDATE workout_flow SET resume_phase=phase,phase='PAUSED',remaining=?,deadline=NULL,reason='Tracking unavailable; reposition and resume',revision=revision+1 WHERE id=? AND user_id=?",
                        (remaining, f["id"], self.uid),
                    )
                    self._event(
                        c,
                        f["id"],
                        f"tracking:{f['revision']}",
                        "Tracking is unavailable. Workout paused. Reposition, then press Resume workout.",
                        now,
                    )
                return self.flow(session_id, c)
            elif phase == "READY":
                if f["resume_phase"] in RESTING:
                    phase, deadline = f["resume_phase"], now + f["remaining"]
                else:
                    phase, deadline = "PREPARING", now + PREP_SECONDS
                    self._event(
                        c,
                        f["id"],
                        f"prepare:{s['id']}:{sets}:{f['revision']}",
                        f"Get ready for {s['exercise']}, set {sets + 1}. Start in {PREP_SECONDS} seconds.",
                        now,
                    )
            elif deadline is not None and now >= deadline:
                if phase in RESTING:
                    if phase == "RESTING_BETWEEN_EXERCISES":
                        self.finish_session(s["id"], now=datetime.fromtimestamp(now, UTC), c=c)
                        run = self.run(s["run_id"], c)
                        index = s["item_index"] + 1
                        item = WorkoutItem.model_validate(json.loads(run["items_json"])[index])
                        sid = self.start_session(
                            item, run["schedule_id"], run_id=run["id"], item_index=index, c=c
                        )
                        c.execute(
                            "UPDATE workout_runs SET current_index=? WHERE id=? AND user_id=?",
                            (index, run["id"], self.uid),
                        )
                        s = self.session(sid, c)
                        handled = sets = 0
                    phase, deadline = "PREPARING", now + PREP_SECONDS
                    self._event(
                        c,
                        f["id"],
                        f"rest-finished:{s['id']}:{sets}",
                        f"Rest is over. Get ready for {s['exercise']}, set {sets + 1}. Start in {PREP_SECONDS} seconds.",
                        now,
                    )
                elif phase == "PREPARING":
                    phase, deadline = "EXERCISING", None
                    self._event(
                        c,
                        f["id"],
                        f"go:{s['id']}:{sets}:{f['revision']}",
                        f"Begin set {sets + 1}. Your target is {targets[sets]['reps']} repetitions.",
                        now,
                    )
            if (phase, deadline, handled, s["id"]) != (
                f["phase"],
                f["deadline"],
                f["handled_sets"],
                f["session_id"],
            ):
                c.execute(
                    "UPDATE workout_flow SET session_id=?,phase=?,deadline=?,handled_sets=?,reason='',revision=revision+1 WHERE id=? AND user_id=?",
                    (s["id"], phase, deadline, handled, f["id"], self.uid),
                )
            return self.flow(session_id, c)

    def cancel_flow(self, session_id, owner, difficulty="As planned", feedback="", now=None):
        now = now if now is not None else utcnow().timestamp()
        with self.connection(True) as c:
            f = self.flow(session_id, c)
            if not f or f["phase"] in TERMINAL:
                return f
            self._flow_owner(c, f["session_id"], owner, now)
            s = self.session(f["session_id"], c)
            self.finish_session(s["id"], difficulty, feedback, now=datetime.fromtimestamp(now, UTC), c=c)
            if s["run_id"]:
                c.execute(
                    "UPDATE workout_runs SET status='partial' WHERE id=? AND user_id=?",
                    (s["run_id"], self.uid),
                )
            c.execute(
                "UPDATE workout_flow SET phase='CANCELLED',deadline=NULL,revision=revision+1 WHERE id=? AND user_id=?",
                (f["id"], self.uid),
            )
            self._event(c, f["id"], "cancelled", "Workout stopped. Your completed work has been saved.", now)
            return self.flow(session_id, c)
