"""Per-browser/account runtime. Camera callbacks never call the LLM or TTS."""

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext

from services.coaching.agent import CoachAgent
from services.tracking.detector_evidence import DetectorEvidence


class Runtime:
    def __init__(self, repo, settings):
        self.repo, self.settings = repo, settings
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="smartfit-coach")
        self.tasks = {}
        self.engine = self.processor = self.session_id = None
        self.last_coached = 0
        self.last_set = 0
        self.closed = False
        self.camera_enabled = False
        self.last_finished = None
        self.owner = str(uuid.uuid4())
        self.camera_quality = "Balanced"
        self._persist_lock = threading.Lock()

    def submit(self, key, fn, *args):
        if self.closed or key in self.tasks:
            return False
        self.tasks[key] = self.pool.submit(fn, *args)
        return True

    def result(self, key):
        future = self.tasks.get(key)
        if not future or not future.done():
            return None
        del self.tasks[key]
        try:
            return {"ok": True, "value": future.result()}
        except Exception:  # noqa: BLE001 - Isolate provider/task failures and redact sensitive error bodies.
            return {
                "ok": False,
                "error": "The operation could not be completed. Your saved data remains available.",
            }

    def attach(self, session, *, require_enabled=False):
        from services.vision.exercise_video_processor import VideoProcessorClass

        if require_enabled and not self.camera_enabled:
            raise ValueError("Workout is paused. Resume before starting the camera.")
        session = self.repo.session(session["id"])
        if session["status"] != "active":
            raise ValueError("This workout has already finished")
        if not self.repo.camera_lease(session["id"], self.owner):
            raise ValueError(
                "This workout camera is active in another browser. Stop it there or wait 30 seconds after closing that tab."
            )
        if self.session_id != session["id"] or not self.engine:
            evidence = self.repo.evidence(session["id"])
            targets = self.repo.targets(session["id"])
            self.engine = DetectorEvidence(
                session["exercise"],
                session["reps_per_set"],
                session["target_sets"],
                attempt=max((r["attempt"] for r in evidence), default=0),
                reps=self.repo.progress(session["id"])["reps"],
                targets=[t["reps"] for t in targets],
            )
            self.engine.update_targets([t["reps"] for t in targets], [t["rest_seconds"] for t in targets])
            self.session_id = session["id"]
            self.last_coached = self.engine.attempt
            self.last_set = self.engine.completed_sets
            flow = self.repo.flow(session["id"])
            self.engine.managed = flow is not None
            self.engine.enabled = not flow or flow["phase"] == "EXERCISING"
            if self.processor and not self.processor.closed:
                self.processor.switch_session(session["exercise"], self.engine)
        if self.processor and not self.processor.closed:
            return self.processor
        if not self.engine.events:
            self.engine.reps = self.repo.progress(session["id"])["reps"]
            self.engine.attempt = max((r["attempt"] for r in self.repo.evidence(session["id"])), default=0)
        self.processor = VideoProcessorClass(session["exercise"], self.engine, quality=self.camera_quality)
        return self.processor

    def start(self, session):
        self.repo.start_flow(session["id"], self.owner)
        self.camera_enabled = True
        self.last_finished = None

    def resume(self, session):
        flow = self.repo.flow(session["id"])
        if not flow:
            self.repo.start_flow(session["id"], self.owner)
        elif not self.camera_enabled and flow["phase"] not in ("READY", "PAUSED"):
            # A new browser runtime cannot reuse an old EXERCISING permission.
            self.repo.pause_flow(session["id"], self.owner, "Capture was disconnected")
        self.repo.resume_flow(session["id"], self.owner)
        if self.processor and self.processor.analysis_error():
            self.processor.close()
        if self.engine:
            self.engine.managed = True
            if self.processor:
                self.processor.set_counting(False)
        self.camera_enabled = True

    def tick(self, session, *, advance=True, now=None, tracking=None):
        processor = self.processor
        if processor and self.session_id == session["id"]:
            if not processor.closed and not self.repo.camera_lease(session["id"], self.owner):
                processor.close()
                raise ValueError("Another browser owns this workout camera")
            # Snapshot/ack are brief. SQLite must never hold the inference state lock.
            with self._persist_lock:
                with processor._lock:
                    events = tuple(self.engine.events)
                    attempt = self.engine.attempt
                for event in events:
                    self.repo.record_rep(session["id"], event)
                    with processor._lock:
                        if self.engine.events and self.engine.events[0] is event:
                            self.engine.events.popleft()
            if attempt > self.last_coached and "coach" not in self.tasks:
                sets = self.repo.progress(session["id"])["sets"]
                review = sets > self.last_set or (attempt - self.last_coached >= 3)
                # Persistent issues can arise without a completed set (e.g. shallow attempts).
                if attempt % 3 == 0:
                    recent = self.repo.evidence(session["id"], limit=3)
                    review = review or sum(bool(r["evidence"]["issues"]) for r in recent) >= 3
                self.last_set = sets
                self.last_coached = attempt
                self.submit(
                    "coach", CoachAgent(self.repo, self.settings).coaching_event, session["id"], review
                )

        flow = self.repo.flow(session["id"])
        if advance and flow and self.camera_enabled:
            metrics = processor.get_latest_metrics() if processor and not processor.closed else None
            healthy = bool(metrics and metrics.get("pose_detected")) if tracking is None else tracking
            flow = self.repo.advance_flow(session["id"], self.owner, tracking=healthy, now=now)
            if flow["phase"] in ("COMPLETED", "CANCELLED"):
                if processor:
                    processor.set_counting(False)
                    processor.close()
                self.repo.camera_lease(flow["session_id"], self.owner, release=True)
                self.camera_enabled = False
                self.last_finished = flow["session_id"]
            elif flow["session_id"] != session["id"]:
                self.repo.camera_lease(session["id"], self.owner, release=True)
                self.attach(self.repo.session(flow["session_id"]))
            elif processor and not processor.closed:
                processor.set_counting(flow["phase"] == "EXERCISING")
        return flow

    def pause(self, session, *, release_camera=True):
        if self.processor:
            self.processor.set_counting(False)
        self.tick(session, advance=False)
        self.repo.pause_flow(session["id"], self.owner)
        if release_camera:
            self.camera_enabled = False
            if self.processor:
                self.processor.close()
            self.repo.camera_lease(session["id"], self.owner, release=True)

    def update_targets(self, session, targets, revision, proposal_id=None):
        processor = self.processor if self.session_id == session["id"] else None
        engine = self.engine if self.session_id == session["id"] else None
        lock = processor._lock if processor else nullcontext()
        # Freeze counting briefly, drain old-target evidence, commit outside the
        # movement lock, then update the same engine/model/stream in place.
        with lock:
            if engine:
                engine.editing = True
        try:
            if processor:
                self.tick(session, advance=False)
            result = self.repo.update_targets(
                session["id"],
                targets,
                revision,
                allow_current=not self.camera_enabled
                or bool(self.repo.flow(session["id"]) and self.repo.flow(session["id"])["phase"] == "PAUSED"),
                owner=self.owner,
                proposal_id=proposal_id,
            )
            with lock:
                if engine:
                    engine.update_targets([t["reps"] for t in result], [t["rest_seconds"] for t in result])
            return result
        finally:
            with lock:
                if engine:
                    engine.editing = False

    def finish(self, session, difficulty="As planned", feedback="", *, continue_plan=False):
        if self.processor:
            self.processor.set_counting(False)
            self.processor.close()
        self.tick(session, advance=False)
        if self.repo.flow(session["id"]):
            self.repo.cancel_flow(session["id"], self.owner, difficulty, feedback)
        else:
            self.repo.finish_session(session["id"], difficulty, feedback)
            if session.get("run_id"):
                if continue_plan:
                    self.repo.continue_run(session["run_id"])
                else:
                    self.repo.end_run(session["run_id"])
        self.repo.camera_lease(session["id"], self.owner, release=True)
        self.camera_enabled = False
        self.last_finished = session["id"]
        self.processor = self.engine = self.session_id = None

    def close(self):
        if self.processor:
            self.processor.close()
        if self.session_id:
            try:
                self.repo.camera_lease(self.session_id, self.owner, release=True)
            except PermissionError:
                pass
        # Browser/tab departure cannot reliably call this; persisted active sessions
        # are recovered explicitly on the next login, never silently discarded.
        self.closed = True
        self.pool.shutdown(wait=False, cancel_futures=True)
