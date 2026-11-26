
"""Transactional SQLite storage with mandatory verified-account scope.

Each operation uses its own connection. No cross-thread shared SQLite connection.
Legacy users/exercises survive migration and are never matched by name or email.
"""

import hashlib
import json
import secrets
import sqlite3
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from services.models import Plan, Profile, RepEvidence, WorkoutItem, utcnow
from services.persistence import schedule_lifecycle as schedules
from services.persistence.planning import PlanningStore, migrate_planning
from services.persistence.workout_flow import FlowStore, migrate_flow
from services.workout_extension.storage import migrate as migrate_original_workouts


def packed(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def unpack(value, default=None):
    return json.loads(value) if value else default


@dataclass(frozen=True)
class Principal:
    user_id: int
    subject: str


SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS idx_google_subject ON users(google_sub) WHERE google_sub IS NOT NULL;
CREATE TABLE IF NOT EXISTS sessions(
 id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 exercise TEXT NOT NULL, target_sets INTEGER NOT NULL CHECK(target_sets BETWEEN 1 AND 10),
 reps_per_set INTEGER NOT NULL CHECK(reps_per_set BETWEEN 1 AND 30), started_at TEXT NOT NULL,
 ended_at TEXT, timezone TEXT NOT NULL, local_date TEXT, status TEXT NOT NULL DEFAULT 'active',
 active_seconds REAL NOT NULL DEFAULT 0, plan_id TEXT, difficulty TEXT, feedback TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_sessions_user_date ON sessions(user_id,local_date);
CREATE TABLE IF NOT EXISTS reps(
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE, attempt INTEGER NOT NULL,
 rep_number INTEGER NOT NULL, set_number INTEGER NOT NULL, counted INTEGER NOT NULL,
 assessment TEXT NOT NULL, ended_at TEXT NOT NULL, evidence_json TEXT NOT NULL,
 UNIQUE(session_id,attempt));
CREATE INDEX IF NOT EXISTS idx_reps_user_session ON reps(user_id,session_id,id);
CREATE TABLE IF NOT EXISTS sets(
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE, number INTEGER NOT NULL,
 completed_at TEXT NOT NULL, UNIQUE(session_id,number));
CREATE TABLE IF NOT EXISTS decisions(
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 session_id TEXT, created_at TEXT NOT NULL, source TEXT NOT NULL, tool TEXT NOT NULL,
 observation_json TEXT NOT NULL, result_json TEXT NOT NULL, reason TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_decisions_user ON decisions(user_id,id);
CREATE TABLE IF NOT EXISTS interventions(
 id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE, exercise TEXT NOT NULL,
 issue TEXT NOT NULL, cue_key TEXT NOT NULL, cue TEXT NOT NULL, created_at TEXT NOT NULL,
 baseline_json TEXT NOT NULL, after_rep_id INTEGER NOT NULL, outcome TEXT NOT NULL DEFAULT 'pending',
 outcome_json TEXT, evaluated_at TEXT, user_feedback TEXT,
 UNIQUE(session_id,issue,after_rep_id));
CREATE INDEX IF NOT EXISTS idx_interventions_memory ON interventions(user_id,exercise,issue,created_at);
CREATE TABLE IF NOT EXISTS proposals(
 id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 kind TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'proposed', confirmation_hash TEXT, expires_at TEXT);
CREATE TABLE IF NOT EXISTS plans(
 id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 title TEXT NOT NULL, items_json TEXT NOT NULL, starts_at TEXT NOT NULL, timezone TEXT NOT NULL,
 reminder_opt_in INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'planned',
 reason TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_plans_user_time ON plans(user_id,starts_at);
CREATE TABLE IF NOT EXISTS xp_ledger(
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 kind TEXT NOT NULL, reference TEXT NOT NULL, local_date TEXT NOT NULL, points INTEGER NOT NULL CHECK(points BETWEEN 0 AND 50),
 created_at TEXT NOT NULL, UNIQUE(user_id,kind,reference));
CREATE TABLE IF NOT EXISTS badges(
 user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, name TEXT NOT NULL,
 earned_at TEXT NOT NULL, PRIMARY KEY(user_id,name));
CREATE TABLE IF NOT EXISTS outbox(
 id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 kind TEXT NOT NULL, reference TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
 attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT, provider_id TEXT,
 error_code TEXT, sent_at TEXT, updated_at TEXT NOT NULL, UNIQUE(user_id,kind,reference));
CREATE TABLE IF NOT EXISTS chat_messages(
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 role TEXT NOT NULL CHECK(role IN ('user','assistant')), content TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bookmarks(
 user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, url TEXT NOT NULL,
 item_json TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(user_id,url));
"""


class Store:
    def __init__(self, path):
        self.path = str(Path(path).resolve())

    @contextmanager
    def connection(self, write=False):
        connection = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=15000")
        try:
            if write:
                connection.execute("BEGIN IMMEDIATE")
            yield connection
            if write:
                connection.commit()
        except BaseException:
            if write:
                connection.rollback()
            raise
        finally:
            connection.close()

    def migrate(self):
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as c:
            c.execute("PRAGMA journal_mode=WAL")
        with self.connection(True) as c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT,username TEXT UNIQUE NOT NULL,created_at TEXT DEFAULT CURRENT_TIMESTAMP)"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS exercises(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL REFERENCES users(id),exercise_name TEXT NOT NULL,reps INTEGER NOT NULL DEFAULT 0,sets INTEGER NOT NULL DEFAULT 0,time REAL NOT NULL DEFAULT 0,created_at TEXT DEFAULT CURRENT_TIMESTAMP)"
            )
            columns = {r[1] for r in c.execute("PRAGMA table_info(users)")}
            additions = {
                "google_sub": "TEXT",
                "verified_email": "TEXT",
                "display_name": "TEXT",
                "avatar_url": "TEXT",
                "profile_json": "TEXT",
                "onboarded_at": "TEXT",
                "welcome_email_status": "TEXT DEFAULT 'pending'",
                "welcome_email_sent_at": "TEXT",
            }
            for name, sql_type in additions.items():
                if name not in columns:
                    c.execute(f"ALTER TABLE users ADD COLUMN {name} {sql_type}")
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    c.execute(statement)
            c.execute("INSERT OR IGNORE INTO schema_migrations VALUES(1,?)", (utcnow().isoformat(),))
            if "delivered_at" not in {r[1] for r in c.execute("PRAGMA table_info(interventions)")}:
                c.execute("ALTER TABLE interventions ADD COLUMN delivered_at TEXT")
            c.execute(
                "CREATE TABLE IF NOT EXISTS worker_state(name TEXT PRIMARY KEY, heartbeat TEXT NOT NULL)"
            )
            c.execute("INSERT OR IGNORE INTO schema_migrations VALUES(2,?)", (utcnow().isoformat(),))
            c.execute(
                "CREATE TABLE IF NOT EXISTS session_leases(session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,owner TEXT NOT NULL,expires_at TEXT NOT NULL)"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS legacy_claims(legacy_user_id INTEGER PRIMARY KEY REFERENCES users(id),user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,claimed_at TEXT NOT NULL)"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS request_limits(user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,kind TEXT NOT NULL,day TEXT NOT NULL,count INTEGER NOT NULL,PRIMARY KEY(user_id,kind,day))"
            )
            if "rest_seconds" not in {r[1] for r in c.execute("PRAGMA table_info(sessions)")}:
                c.execute("ALTER TABLE sessions ADD COLUMN rest_seconds INTEGER NOT NULL DEFAULT 60")
            c.execute("INSERT OR IGNORE INTO schema_migrations VALUES(3,?)", (utcnow().isoformat(),))
            if "event_id" not in {r[1] for r in c.execute("PRAGMA table_info(chat_messages)")}:
                c.execute("ALTER TABLE chat_messages ADD COLUMN event_id TEXT")
                c.execute("UPDATE chat_messages SET event_id='legacy-' || id WHERE event_id IS NULL")
            c.execute(
                "CREATE TABLE IF NOT EXISTS chat_requests(user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,request_id TEXT NOT NULL,message_hash TEXT NOT NULL,status TEXT NOT NULL,reply TEXT NOT NULL DEFAULT '',created_at TEXT NOT NULL,PRIMARY KEY(user_id,request_id))"
            )
            c.execute("INSERT OR IGNORE INTO schema_migrations VALUES(4,?)", (utcnow().isoformat(),))
            migrate_planning(c)
            migrate_flow(c)
            migrate_original_workouts(c)
            schedules.migrate(c)

    def resolve_identity(self, identity):
        """Only the OIDC adapter calls this with a validated Google Identity."""
        with self.connection(True) as c:
            c.execute(
                "INSERT OR IGNORE INTO users(username,google_sub,verified_email,display_name,avatar_url) VALUES(?,?,?,?,?)",
                (
                    "google:" + identity.subject,
                    identity.subject,
                    identity.email,
                    identity.name,
                    identity.picture,
                ),
            )
            row = c.execute("SELECT id FROM users WHERE google_sub=?", (identity.subject,)).fetchone()
            if row is None:
                raise PermissionError("Identity could not be resolved")
            c.execute(
                "UPDATE users SET verified_email=?,avatar_url=? WHERE id=?",
                (identity.email, identity.picture, row["id"]),
            )
            return Principal(row["id"], identity.subject)

    def for_user(self, principal):
        with self.connection() as c:
            if not c.execute(
                "SELECT 1 FROM users WHERE id=? AND google_sub=?", (principal.user_id, principal.subject)
            ).fetchone():
                raise PermissionError("Verified account required")
        return UserStore(self, principal)


class UserStore(PlanningStore, FlowStore):
    def __init__(self, store, principal):
        self.store, self.principal = store, principal
        self.uid = principal.user_id

    @contextmanager
    def connection(self, write=False):
        with self.store.connection(write) as c:
            if not c.execute(
                "SELECT 1 FROM users WHERE id=? AND google_sub=?", (self.uid, self.principal.subject)
            ).fetchone():
                raise PermissionError("Account is no longer available")
            yield c

    def profile(self):
        with self.connection() as c:
            row = dict(
                c.execute(
                    "SELECT id,display_name,verified_email,avatar_url,profile_json,onboarded_at,welcome_email_status,welcome_email_sent_at FROM users WHERE id=?",
                    (self.uid,),
                ).fetchone()
            )
        row["preferences"] = unpack(row.pop("profile_json"), {})
        return row

    def save_profile(self, profile: Profile):
        with self.connection(True) as c:
            now = utcnow().isoformat()
            c.execute(
                "UPDATE users SET display_name=?,profile_json=?,onboarded_at=COALESCE(onboarded_at,?) WHERE id=?",
                (profile.display_name, profile.model_dump_json(), now, self.uid),
            )
            c.execute(
                "INSERT OR IGNORE INTO outbox(id,user_id,kind,reference,updated_at) VALUES(?,?,'welcome','account',?)",
                (str(uuid.uuid4()), self.uid, now),
            )

    def session(self, session_id, c=None):
        if c is None:
            with self.connection() as db:
                return self.session(session_id, db)
        row = c.execute("SELECT * FROM sessions WHERE id=? AND user_id=?", (session_id, self.uid)).fetchone()
        if not row:
            raise PermissionError("Workout is not available for this account")
        return dict(row)

    def start_session(
        self, item: WorkoutItem, plan_id=None, now=None, *, run_id=None, item_index=None, c=None
    ):
        now = now or utcnow()
        profile = self.profile()
        if not profile["onboarded_at"]:
            raise ValueError("Complete onboarding first")
        if c is None:
            with self.connection(True) as db:
                return self.start_session(item, plan_id, now, run_id=run_id, item_index=item_index, c=db)
        if c is not None:
            if run_id:
                self.run(run_id, c)
            if (
                plan_id
                and not c.execute(
                    "SELECT 1 FROM plans WHERE id=? AND user_id=? AND status='planned'", (plan_id, self.uid)
                ).fetchone()
            ):
                raise PermissionError("Plan is unavailable")
            active = c.execute(
                "SELECT id FROM sessions WHERE user_id=? AND status='active'", (self.uid,)
            ).fetchone()
            if active:
                raise ValueError("Finish or abandon the active workout before starting another")
            sid = str(uuid.uuid4())
            c.execute(
                "INSERT INTO sessions(id,user_id,exercise,target_sets,reps_per_set,started_at,timezone,plan_id) VALUES(?,?,?,?,?,?,?,?)",
                (
                    sid,
                    self.uid,
                    item.exercise,
                    item.sets,
                    item.reps,
                    now.isoformat(),
                    profile["preferences"].get("timezone", "UTC"),
                    plan_id,
                ),
            )
            c.execute("UPDATE sessions SET rest_seconds=? WHERE id=?", (item.rest_seconds, sid))
            c.execute(
                "UPDATE sessions SET run_id=?,item_index=?,original_item_json=? WHERE id=?",
                (run_id, item_index, item.model_dump_json(), sid),
            )
            for number, target in enumerate(item.targets, 1):
                c.execute(
                    "INSERT INTO session_targets VALUES(?,?,?,?,?,'approved')",
                    (sid, self.uid, number, target, item.rest_seconds),
                )
            return sid

    def camera_lease(self, session_id, owner, release=False):
        with self.connection(True) as c:
            self.session(session_id, c)
            if release:
                c.execute("DELETE FROM session_leases WHERE session_id=? AND owner=?", (session_id, owner))
                return True
            now = utcnow()
            existing = c.execute(
                "SELECT owner,expires_at FROM session_leases WHERE session_id=?", (session_id,)
            ).fetchone()
            if existing and existing["owner"] != owner and existing["expires_at"] > now.isoformat():
                return False
            c.execute(
                "INSERT OR REPLACE INTO session_leases VALUES(?,?,?)",
                (session_id, owner, (now + timedelta(seconds=30)).isoformat()),
            )
            return True

    def consume_request(self, kind, limit=60):
        if kind not in ("chat", "event"):
            raise ValueError("Unknown request budget")
        day = utcnow().date().isoformat()
        with self.connection(True) as c:
            row = c.execute(
                "SELECT count FROM request_limits WHERE user_id=? AND kind=? AND day=?", (self.uid, kind, day)
            ).fetchone()
            if row and row[0] >= limit:
                return False
            c.execute(
                "INSERT INTO request_limits VALUES(?,?,?,1) ON CONFLICT(user_id,kind,day) DO UPDATE SET count=count+1",
                (self.uid, kind, day),
            )
            c.execute(
                "DELETE FROM request_limits WHERE user_id=? AND day<?",
                (self.uid, (utcnow() - timedelta(days=7)).date().isoformat()),
            )
            return True

    def legacy_history(self):
        with self.connection() as c:
            return [
                dict(r)
                for r in c.execute(
                    "SELECT e.* FROM exercises e JOIN legacy_claims l ON l.legacy_user_id=e.user_id WHERE l.user_id=? ORDER BY e.created_at DESC",
                    (self.uid,),
                )
            ]

    def active_session(self):
        with self.connection() as c:
            row = c.execute(
                "SELECT * FROM sessions WHERE user_id=? AND status='active' ORDER BY started_at DESC LIMIT 1",
                (self.uid,),
            ).fetchone()
            return dict(row) if row else None

    def record_rep(self, session_id, evidence: RepEvidence):
        if (
            evidence.ended_at <= evidence.started_at
            or (evidence.ended_at - evidence.started_at).total_seconds() > 60
        ):
            raise ValueError("Invalid movement duration")
        with self.connection(True) as c:
            session = self.session(session_id, c)
            if session["status"] != "active":
                return False
            if evidence.exercise != session["exercise"]:
                raise ValueError("Evidence exercise does not match session")
            if c.execute(
                "SELECT 1 FROM reps WHERE session_id=? AND attempt=?", (session_id, evidence.attempt)
            ).fetchone():
                return False
            count = c.execute(
                "SELECT COUNT(*) FROM reps WHERE session_id=? AND counted=1", (session_id,)
            ).fetchone()[0]
            targets = self.targets(session_id, c)
            boundaries = self.boundaries(targets)
            if count >= sum(t["reps"] for t in targets):
                return False
            current_set = next(i + 1 for i, end in enumerate(boundaries) if count < end)
            if evidence.counted and (
                evidence.assessment != "observed"
                or evidence.visibility < 0.7
                or evidence.observed_fraction < 0.8
            ):
                raise ValueError("Insufficient evidence to count a rep")
            expected = count + int(evidence.counted)
            if evidence.rep_number != expected or evidence.set_number != current_set:
                raise ValueError("Out-of-sequence rep evidence")
            c.execute(
                "INSERT INTO reps(user_id,session_id,attempt,rep_number,set_number,counted,assessment,ended_at,evidence_json) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    self.uid,
                    session_id,
                    evidence.attempt,
                    evidence.rep_number,
                    evidence.set_number,
                    int(evidence.counted),
                    evidence.assessment,
                    evidence.ended_at.isoformat(),
                    evidence.model_dump_json(),
                ),
            )
            duration = (
                min((evidence.ended_at - evidence.started_at).total_seconds(), 30)
                if evidence.assessment == "observed"
                else 0
            )
            c.execute(
                "UPDATE sessions SET active_seconds=active_seconds+? WHERE id=?", (duration, session_id)
            )
            if evidence.counted and expected == boundaries[current_set - 1]:
                c.execute(
                    "INSERT OR IGNORE INTO sets(user_id,session_id,number,completed_at) VALUES(?,?,?,?)",
                    (
                        self.uid,
                        session_id,
                        current_set,
                        evidence.ended_at.isoformat(),
                    ),
                )
            return True

    def progress(self, session_id):
        with self.connection() as c:
            self.session(session_id, c)
            return {
                "reps": c.execute(
                    "SELECT COUNT(*) FROM reps WHERE session_id=? AND counted=1", (session_id,)
                ).fetchone()[0],
                "sets": c.execute("SELECT COUNT(*) FROM sets WHERE session_id=?", (session_id,)).fetchone()[
                    0
                ],
            }

    def _award(self, c, kind, reference, day, points, cap):
        used = c.execute(
            "SELECT COALESCE(SUM(points),0) FROM xp_ledger WHERE user_id=? AND local_date=? AND kind=?",
            (self.uid, day, kind),
        ).fetchone()[0]
        points = max(0, min(points, cap - used))
        c.execute(
            "INSERT OR IGNORE INTO xp_ledger(user_id,kind,reference,local_date,points,created_at) VALUES(?,?,?,?,?,?)",
            (self.uid, kind, reference, day, points, utcnow().isoformat()),
        )

    def finish_session(self, session_id, difficulty="As planned", feedback="", now=None, c=None):
        if difficulty not in ("Too easy", "As planned", "Too hard") or len(feedback) > 500:
            raise ValueError("Invalid workout feedback")
        now = now or utcnow()
        with self.connection(True) if c is None else nullcontext(c) as c:
            session = self.session(session_id, c)
            if session["status"] != "active":
                return session
            nsets = c.execute("SELECT COUNT(*) FROM sets WHERE session_id=?", (session_id,)).fetchone()[0]
            status = "completed" if nsets >= session["target_sets"] else "partial"
            day = now.astimezone(ZoneInfo(session["timezone"])).date().isoformat()
            c.execute(
                "UPDATE sessions SET ended_at=?,local_date=?,status=?,difficulty=?,feedback=? WHERE id=? AND user_id=?",
                (now.isoformat(), day, status, difficulty, feedback, session_id, self.uid),
            )
            if nsets:
                self._award(c, "sets", session_id, day, nsets * 5, 100)
            if status == "completed":
                self._award(c, "daily_session", day, day, 20, 20)
            if session["plan_id"]:
                plan = c.execute(
                    "SELECT * FROM plans WHERE id=? AND user_id=?", (session["plan_id"], self.uid)
                ).fetchone()
                if plan and plan["status"] == "planned" and self.schedule_completed(c, plan, session):
                    c.execute(
                        "UPDATE plans SET status='done',updated_at=? WHERE id=? AND user_id=?",
                        (now.isoformat(), plan["id"], self.uid),
                    )
            return self.session(session_id, c)

    def sessions(self, limit=500):
        with self.connection() as c:
            return [
                dict(r)
                for r in c.execute(
                    "SELECT s.*, (SELECT COUNT(*) FROM reps r WHERE r.session_id=s.id AND r.counted=1) reps,(SELECT COUNT(*) FROM sets t WHERE t.session_id=s.id) sets FROM sessions s WHERE s.user_id=? ORDER BY s.started_at DESC LIMIT ?",
                    (self.uid, min(max(limit, 1), 2000)),
                )
            ]

    def evidence(self, session_id=None, exercise=None, after=0, limit=500):
        with self.connection() as c:
            if session_id:
                self.session(session_id, c)
            rows = c.execute(
                "SELECT r.* FROM reps r JOIN sessions s ON s.id=r.session_id WHERE r.user_id=? AND r.id>? AND (? IS NULL OR r.session_id=?) AND (? IS NULL OR s.exercise=?) ORDER BY r.id DESC LIMIT ?",
                (self.uid, after, session_id, session_id, exercise, exercise, min(limit, 1000)),
            ).fetchall()
            return [{**dict(r), "evidence": unpack(r["evidence_json"])} for r in reversed(rows)]

    def log_decision(self, source, tool, observation, result, reason, session_id=None):
        with self.connection(True) as c:
            if session_id:
                self.session(session_id, c)
            c.execute(
                "INSERT INTO decisions(user_id,session_id,created_at,source,tool,observation_json,result_json,reason) VALUES(?,?,?,?,?,?,?,?)",
                (
                    self.uid,
                    session_id,
                    utcnow().isoformat(),
                    source,
                    tool,
                    packed(observation),
                    packed(result),
                    reason[:1500],
                ),
            )

    def timeline(self, limit=50):
        with self.connection() as c:
            return [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM decisions WHERE user_id=? ORDER BY id DESC LIMIT ?",
                    (self.uid, min(limit, 200)),
                )
            ]

    def interventions(self, exercise=None, issue=None):
        with self.connection() as c:
            return [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM interventions WHERE user_id=? AND (? IS NULL OR exercise=?) AND (? IS NULL OR issue=?) ORDER BY created_at DESC LIMIT 100",
                    (self.uid, exercise, exercise, issue, issue),
                )
            ]

    def save_intervention(self, session_id, issue, cue_key, cue, baseline):
        with self.connection(True) as c:
            session = self.session(session_id, c)
            if session["status"] != "active":
                raise ValueError("Workout ended before the cue could be delivered")
            if not baseline.get("ids"):
                raise ValueError("Measured baseline required")
            iid = str(uuid.uuid4())
            after = max(baseline["ids"])
            c.execute(
                "INSERT OR IGNORE INTO interventions(id,user_id,session_id,exercise,issue,cue_key,cue,created_at,baseline_json,after_rep_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    iid,
                    self.uid,
                    session_id,
                    session["exercise"],
                    issue,
                    cue_key,
                    cue,
                    utcnow().isoformat(),
                    packed(baseline),
                    after,
                ),
            )
            return dict(
                c.execute(
                    "SELECT * FROM interventions WHERE user_id=? AND session_id=? AND issue=? AND after_rep_id=?",
                    (self.uid, session_id, issue, after),
                ).fetchone()
            )

    def intervention_outcome(self, iid, outcome, measurement):
        if outcome not in ("improved", "unchanged", "worse", "not enough evidence"):
            raise ValueError("Invalid outcome")
        with self.connection(True) as c:
            row = c.execute(
                "SELECT * FROM interventions WHERE id=? AND user_id=?", (iid, self.uid)
            ).fetchone()
            if not row:
                raise PermissionError("Intervention is unavailable")
            if row["outcome"] in ("improved", "unchanged", "worse"):
                return
            now = utcnow()
            c.execute(
                "UPDATE interventions SET outcome=?,outcome_json=?,evaluated_at=? WHERE id=? AND user_id=?",
                (outcome, packed(measurement), now.isoformat(), iid, self.uid),
            )
            if outcome == "improved":
                profile = unpack(
                    c.execute("SELECT profile_json FROM users WHERE id=?", (self.uid,)).fetchone()[0], {}
                )
                day = now.astimezone(ZoneInfo(profile.get("timezone", "UTC"))).date().isoformat()
                self._award(c, "improvement", iid, day, 10, 10)

    def acknowledge_cue(self, iid):
        with self.connection(True) as c:
            c.execute(
                "UPDATE interventions SET delivered_at=COALESCE(delivered_at,?) WHERE id=? AND user_id=?",
                (utcnow().isoformat(), iid, self.uid),
            )

    def feedback(self, iid, value):
        if value not in ("Helpful", "Not helpful", "Uncomfortable"):
            raise ValueError("Invalid feedback")
        with self.connection(True) as c:
            if not c.execute(
                "UPDATE interventions SET user_feedback=? WHERE id=? AND user_id=?", (value, iid, self.uid)
            ).rowcount:
                raise PermissionError("Intervention is unavailable")

    
    def propose(self, kind, payload):
        if kind not in ("workout", "schedule", "adjustment"):
            raise ValueError("Invalid proposal")

        with self.connection(True) as c:
            pid = str(uuid.uuid4())

            c.execute(
                "INSERT INTO proposals(id,user_id,kind,payload_json,created_at) VALUES(?,?,?,?,?)",
                (pid, self.uid, kind, packed(payload), utcnow().isoformat()),
            )

            return pid


    def proposals(self):
        with self.connection() as c:
            return [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM proposals WHERE user_id=? AND status='proposed' ORDER BY created_at DESC LIMIT 20",
                    (self.uid,),
                )
            ]

    def reject_proposal(self, pid):
        with self.connection(True) as c:
            if not c.execute(
                "UPDATE proposals SET status='rejected' WHERE id=? AND user_id=? AND status='proposed'",
                (pid, self.uid),
            ).rowcount:
                raise PermissionError("Proposal unavailable")

    def accept_workout_proposal(self, pid):
        with self.connection(True) as c:
            if not c.execute(
                "UPDATE proposals SET status='accepted' WHERE id=? AND user_id=? AND kind='workout' AND status='proposed'",
                (pid, self.uid),
            ).rowcount:
                raise PermissionError("Workout proposal unavailable")

    def confirmation(self, pid):
        """Called only by the explicit UI confirmation handler, never an LLM tool."""
        token = secrets.token_urlsafe(32)
        with self.connection(True) as c:
            if not c.execute(
                "UPDATE proposals SET confirmation_hash=?,expires_at=? WHERE id=? AND user_id=? AND status='proposed'",
                (
                    hashlib.sha256(token.encode()).hexdigest(),
                    (utcnow() + timedelta(minutes=5)).isoformat(),
                    pid,
                    self.uid,
                ),
            ).rowcount:
                raise PermissionError("Proposal unavailable")
        return token

    def confirm_schedule(self, pid, token, plan: Plan, edit_id=None):
        with self.connection(True) as c:
            schedules.reconcile(c, self.uid)
            proposal = c.execute(
                "SELECT * FROM proposals WHERE id=? AND user_id=? AND kind='schedule' AND status='proposed'",
                (pid, self.uid),
            ).fetchone()
            if (
                not proposal
                or not proposal["confirmation_hash"]
                or not secrets.compare_digest(
                    proposal["confirmation_hash"], hashlib.sha256(token.encode()).hexdigest()
                )
                or proposal["expires_at"] < utcnow().isoformat()
            ):
                raise PermissionError("Explicit, current confirmation is required")
            payload = unpack(proposal["payload_json"], {})
            if edit_id and not payload.get("edit_id"):
                raise ValueError("A current schedule revision is required for editing")
            if payload.get("edit_id"):
                if edit_id != payload["edit_id"]:
                    raise PermissionError("This draft updates a specific plan")
                current = c.execute(
                    "SELECT updated_at,status,starts_at FROM plans WHERE id=? AND user_id=?",
                    (edit_id, self.uid),
                ).fetchone()
                if (
                    not current
                    or current["status"] != "planned"
                    or current["updated_at"] != payload["edit_updated_at"]
                ):
                    raise ValueError("The schedule changed after this draft. Request a new draft.")
            if (
                edit_id
                and not c.execute(
                    "SELECT 1 FROM plans WHERE id=? AND user_id=?", (edit_id, self.uid)
                ).fetchone()
            ):
                raise PermissionError("Plan unavailable")
            plan_id = edit_id or str(uuid.uuid4())
            now = utcnow().isoformat()
            if edit_id and now <= current["updated_at"]:
                now = (datetime.fromisoformat(current["updated_at"]) + timedelta(microseconds=1)).isoformat()
            # A due schedule may keep its existing start during the grace window.
            # Creating a backdated appointment is still prohibited.
            if plan.starts_at < utcnow() and not (
                edit_id
                and plan.starts_at.isoformat() == current["starts_at"]
                and utcnow() <= plan.starts_at + schedules.LATE_START_GRACE
            ):
                raise ValueError("Choose a future start time")
            due = plan.starts_at - timedelta(minutes=plan.reminder_lead_minutes)
            if plan.reminder_opt_in and due <= utcnow():
                raise ValueError(
                    "The reminder would be in the past. Choose a later workout or shorter lead time."
                )
            if edit_id:
                c.execute(
                    "UPDATE plans SET title=?,items_json=?,starts_at=?,timezone=?,reminder_opt_in=?,reason=?,updated_at=? WHERE id=? AND user_id=?",
                    (
                        plan.title,
                        packed([i.model_dump() for i in plan.items]),
                        plan.starts_at.isoformat(),
                        plan.timezone,
                        int(plan.reminder_opt_in),
                        plan.reason,
                        now,
                        plan_id,
                        self.uid,
                    ),
                )
                c.execute(
                    "UPDATE outbox SET status='cancelled' WHERE user_id=? AND kind='reminder' AND reference LIKE ? AND status IN ('pending','failed','unconfigured')",
                    (self.uid, plan_id + ":%"),
                )
            else:
                c.execute(
                    "INSERT INTO plans(id,user_id,title,items_json,starts_at,timezone,reminder_opt_in,status,reason,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'planned',?,?,?)",
                    (
                        plan_id,
                        self.uid,
                        plan.title,
                        packed([i.model_dump() for i in plan.items]),
                        plan.starts_at.isoformat(),
                        plan.timezone,
                        int(plan.reminder_opt_in),
                        plan.reason,
                        now,
                        now,
                    ),
                )
            c.execute(
                "UPDATE plans SET reminder_lead_minutes=?,reminder_due_at=? WHERE id=? AND user_id=?",
                (
                    plan.reminder_lead_minutes,
                    due.isoformat() if plan.reminder_opt_in else None,
                    plan_id,
                    self.uid,
                ),
            )
            schedules.queue_reminder(c, c.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone())
            c.execute(
                "UPDATE plans SET original_items_json=COALESCE(original_items_json,?) WHERE id=? AND user_id=?",
                (
                    packed(
                        payload.get(
                            "original_items", payload.get("items", [i.model_dump() for i in plan.items])
                        )
                    ),
                    plan_id,
                    self.uid,
                ),
            )
            c.execute(
                "UPDATE proposals SET status='accepted',confirmation_hash=NULL WHERE id=? AND user_id=?",
                (pid, self.uid),
            )
            return plan_id

    def plans(self, now=None):
        with self.connection(True) as c:
            schedules.reconcile(c, self.uid, now)
            return [
                dict(r)
                for r in c.execute("SELECT * FROM plans WHERE user_id=? ORDER BY starts_at DESC", (self.uid,))
            ]

    def plan_status(self, pid, status):
        if status != "cancelled":
            raise ValueError("Completion requires a verified workout; schedules can only be cancelled here")
        with self.connection(True) as c:
            row = c.execute("SELECT status FROM plans WHERE id=? AND user_id=?", (pid, self.uid)).fetchone()
            if not row:
                raise PermissionError("Plan unavailable")
            if row["status"] == "cancelled":
                return
            if row["status"] != "planned":
                raise ValueError("Only an upcoming workout can be deleted")
            c.execute(
                "UPDATE plans SET status='cancelled',updated_at=? WHERE id=? AND user_id=?",
                (utcnow().isoformat(), pid, self.uid),
            )
            schedules.cancel_reminders(c, self.uid, pid)

    def _insert_chat(self, c, role, text):
        c.execute(
            "INSERT INTO chat_messages(user_id,role,content,created_at,event_id) VALUES(?,?,?,?,?)",
            (self.uid, role, text, utcnow().isoformat(), str(uuid.uuid4())),
        )
        c.execute(
            "DELETE FROM chat_messages WHERE user_id=? AND id NOT IN (SELECT id FROM chat_messages WHERE user_id=? ORDER BY id DESC LIMIT 100)",
            (self.uid, self.uid),
        )

    def begin_chat(self, request_id, message):
        """Claim once before running any tools, including across browser sessions.

        Interrupted requests are never replayed: a tool may already have acted.
        Cleared request tombstones prevent delayed browser events restoring history.
        """
        uuid.UUID(request_id)
        if not message.strip() or len(message) > 2000:
            raise ValueError("Use a message between 1 and 2,000 characters")
        digest = hashlib.sha256(message.encode()).hexdigest()
        with self.connection(True) as c:
            row = c.execute(
                "SELECT * FROM chat_requests WHERE user_id=? AND request_id=?", (self.uid, request_id)
            ).fetchone()
            if row:
                if row["message_hash"] != digest:
                    raise ValueError("Request ID already used for a different message")
                return {"claimed": False, "reply": row["reply"], "status": row["status"]}
            c.execute(
                "UPDATE chat_requests SET status='interrupted' WHERE user_id=? AND status='pending' AND created_at<?",
                (self.uid, (utcnow() - timedelta(minutes=2)).isoformat()),
            )
            if c.execute(
                "SELECT 1 FROM chat_requests WHERE user_id=? AND status='pending'", (self.uid,)
            ).fetchone():
                raise ValueError("A reply is still being prepared. Please wait.")
            c.execute(
                "INSERT INTO chat_requests(user_id,request_id,message_hash,status,created_at) VALUES(?,?,?,'pending',?)",
                (self.uid, request_id, digest, utcnow().isoformat()),
            )
            self._insert_chat(c, "user", message)
            return {"claimed": True}

    def finish_chat(self, request_id, reply):
        with self.connection(True) as c:
            if c.execute(
                "UPDATE chat_requests SET status='complete',reply=? WHERE user_id=? AND request_id=? AND status='pending'",
                (reply[:6000], self.uid, request_id),
            ).rowcount:
                self._insert_chat(c, "assistant", reply[:6000])
                c.execute(
                    "UPDATE chat_requests SET reply='' WHERE user_id=? AND request_id NOT IN (SELECT request_id FROM chat_requests WHERE user_id=? ORDER BY created_at DESC LIMIT 50)",
                    (self.uid, self.uid),
                )

    def add_chat(self, role, text):
        if role not in ("user", "assistant") or not 0 < len(text) <= 6000:
            raise ValueError("Invalid message")
        with self.connection(True) as c:
            self._insert_chat(c, role, text)

    def chat(self):
        with self.connection() as c:
            return [
                dict(r)
                for r in c.execute(
                    "SELECT event_id,role,content,created_at FROM chat_messages WHERE user_id=? ORDER BY id",
                    (self.uid,),
                )
            ]

    def clear_chat(self):
        with self.connection(True) as c:
            c.execute("DELETE FROM chat_messages WHERE user_id=?", (self.uid,))
            c.execute("UPDATE chat_requests SET status='cleared',reply='' WHERE user_id=?", (self.uid,))

    def bookmark(self, item):
        from services.recommendations import safe_resource_url

        if not safe_resource_url(str(item.get("url", ""))):
            raise ValueError("A supported resource destination is required")
        with self.connection(True) as c:
            c.execute(
                "INSERT OR REPLACE INTO bookmarks VALUES(?,?,?,?)",
                (self.uid, item["url"], packed(item), utcnow().isoformat()),
            )

    def bookmarks(self):
        with self.connection() as c:
            return [
                unpack(r[0])
                for r in c.execute("SELECT item_json FROM bookmarks WHERE user_id=?", (self.uid,))
            ]

    def remove_bookmark(self, url):
        """Remove only this signed-in account's saved resource."""
        if not isinstance(url, str) or not url:
            return False

        with self.connection(True) as c:
            result = c.execute(
                "DELETE FROM bookmarks WHERE user_id=? AND url=?",
                (self.uid, url),
            )
            return result.rowcount > 0

    def xp(self):
        with self.connection() as c:
            return {
                "points": c.execute(
                    "SELECT COALESCE(SUM(points),0) FROM xp_ledger WHERE user_id=?", (self.uid,)
                ).fetchone()[0],
                "badges": [
                    dict(r)
                    for r in c.execute("SELECT name,earned_at FROM badges WHERE user_id=?", (self.uid,))
                ],
            }

    def export(self):
        tables = (
            "sessions",
            "session_targets",
            "workout_plans",
            "workout_runs",
            "workout_flow",
            "workout_events",
            "original_workout_runs",
            "original_workout_sets",
            "workout_selection",
            "reps",
            "sets",
            "decisions",
            "interventions",
            "plans",
            "proposals",
            "xp_ledger",
            "badges",
            "chat_messages",
            "chat_requests",
            "bookmarks",
            "outbox",
        )
        with self.connection() as c:
            data = {
                table: [dict(r) for r in c.execute(f"SELECT * FROM {table} WHERE user_id=?", (self.uid,))]
                for table in tables
            }
            data["profile"] = dict(
                c.execute(
                    "SELECT display_name,verified_email,profile_json,onboarded_at FROM users WHERE id=?",
                    (self.uid,),
                ).fetchone()
            )
            for proposal in data["proposals"]:
                proposal.pop("confirmation_hash", None)
        data["legacy_history"] = self.legacy_history()
        return data

    def delete_account(self):
        with self.connection(True) as c:
            c.execute("DELETE FROM exercises WHERE user_id=?", (self.uid,))
            c.execute("DELETE FROM users WHERE id=? AND google_sub=?", (self.uid, self.principal.subject))
