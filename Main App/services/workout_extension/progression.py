"""Observe original counters; never classify, validate or reject a movement.

Only in-memory work runs with a video frame. SQLite and original speech remain
on the page thread. The original processor performs every inference and render.
"""

import copy
import threading
import time

from services.original_workout.processor import VideoProcessorClass


class Progression:
    def __init__(self, items, saved=None):
        self.items = copy.deepcopy(items)
        self.lock = threading.RLock()
        self.state = (
            copy.deepcopy(saved)
            if saved
            else {
                "index": 0,
                "set_index": 0,
                "phase": "exercise",
                "deadline": None,
                "reps": 0,
                "started_at": None,
                "results": [],
                "notices": [],
            }
        )
        self.capture = None
        if not saved:
            self.notice("start", "workout_started", f"Get ready for {items[0]['exercise']}.")

    @property
    def item(self):
        return self.items[self.state["index"]]

    @property
    def target(self):
        return self.item["set_reps"][self.state["set_index"]]

    def notice(self, key, event, text):
        if not any(n["key"] == key for n in self.state["notices"]):
            self.state["notices"].append({"key": key, "event": event, "text": text})

    def snapshot(self):
        with self.lock:
            return copy.deepcopy(self.state)

    def observe(self, reps, now):
        """The supplied total comes exclusively from the original detector."""
        s = self.state
        if s["phase"] != "exercise":
            return
        if s["started_at"] is None:
            s["started_at"] = now
        s["reps"] = reps
        if reps < self.target:
            return
        s["results"].append(
            {
                "index": s["index"],
                "set_index": s["set_index"],
                "reps": reps,
                "target": self.target,
                "started_at": s["started_at"],
                "ended_at": now,
                "completed": True,
            }
        )
        final_entry = s["index"] == len(self.items) - 1
        final_set = s["set_index"] == self.item["sets"] - 1
        key = f"set:{s['index']}:{s['set_index']}"
        if final_entry and final_set:
            s["phase"] = "completed"
            self.notice("completed", "workout_completed", "Excellent work! You've completed your workout.")
        else:
            s["phase"] = "rest"
            s["deadline"] = now + self.item["rest_seconds"]
            next_name = self.items[s["index"] + 1]["exercise"] if final_set else self.item["exercise"]
            self.notice(
                key,
                "set_completed",
                f"Great job! Take a {self.item['rest_seconds']}-second rest. Next: {next_name}.",
            )

    def advance(self, now):
        s = self.state
        if s["phase"] == "rest" and now >= s["deadline"]:
            if s["set_index"] + 1 == self.item["sets"]:
                s["index"] += 1
                s["set_index"] = 0
            else:
                s["set_index"] += 1
            s.update(phase="prepare", deadline=now + 3, reps=0, started_at=None)
            self.notice(
                f"ready:{s['index']}:{s['set_index']}",
                "workout_started",
                f"Rest complete. Get ready for {self.item['exercise']}, set {s['set_index'] + 1}.",
            )
        elif s["phase"] == "prepare" and now >= s["deadline"]:
            s.update(phase="exercise", deadline=None, started_at=now)

    def cancel(self):
        with self.lock:
            if self.state["phase"] not in ("completed", "cancelled"):
                self.state["phase"] = "cancelled"
                self.state["deadline"] = None
                self.notice("ended", "workout_completed", "Workout ended. Your completed work is saved.")


class WorkoutCapture(VideoProcessorClass):
    """Original processor plus an external counter observer and set-boundary hook.

    No confidence/angle gates and no alternative detector. An empty selection
    during rest leaves original inference/landmark drawing running, while the
    original processor does not dispatch an exercise detector. Reset uses only
    the original detector's reset(), at the beginning of the next planned set.
    """

    def __init__(self, progression, clock=time.time):
        super().__init__()
        self.progression = progression
        self.clock = clock
        self.closed = False
        self.token = None
        self.offset = 0
        with progression.lock:
            progression.capture = self
            self._select_set()

    def _select_set(self):
        p, s = self.progression, self.progression.state
        token = (s["index"], s["set_index"])
        if token != self.token:
            self._detectors[p.item["exercise"]].reset()
            self.set_latest_metrics({"reps": 0, "pose_detected": False})
            self.offset = s["reps"]  # Previously saved actual reps on reconnect, never guessed.
            self.token = token
        self.set_exercise(p.item["exercise"] if s["phase"] == "exercise" else "")

    def recv(self, frame):
        p = self.progression
        with p.lock:
            if self.closed:
                return frame
            now = self.clock()
            p.advance(now)
            self._select_set()
            output = super().recv(frame)
            if p.state["phase"] == "exercise":
                # No pose-based filter: the original counter alone is authoritative.
                total = self._detectors[p.item["exercise"]].reps + self.offset
                p.observe(total, now)
                if p.state["phase"] != "exercise":
                    self.set_exercise("")
            return output

    def current_metrics(self):
        with self.progression.lock:
            values = self.get_latest_metrics() or {}
            values["reps"] = self.progression.state["reps"]
            values["stage"] = self._detectors[self.progression.item["exercise"]].stage
            return values

    def on_ended(self):
        self.close()

    def close(self):
        with self.progression.lock:
            if not self.closed:
                self.closed = True
                self._landmarker.close()
