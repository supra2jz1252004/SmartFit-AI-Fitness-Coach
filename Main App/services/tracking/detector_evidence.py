"""Evidence adapter for the original detectors. It never decides whether a rep counts.

The original detector's counter is authoritative. Lifecycle gating prevents reps
during preparation/rest and clears unfinished motion after tracking loss. Neither
timing, smoothing nor additional form joints impose a second counting threshold.
"""

from collections import Counter, deque
from datetime import UTC, datetime

from services.models import RepEvidence
from services.tracking.rep_engine import ANGLE, EXERCISES, frame_issues


def counting_visibility(exercise, landmarks, detector):
    if exercise == "Lunges":
        angles = [
            detector.calculate_angle(*(detector.get_point(landmarks, j) for j in group))
            for group in ((23, 25, 27), (24, 26, 28))
        ]
        side = int(angles[0] > angles[1])
    else:
        joint = 25 if exercise == "Squats" else 13
        side = int(landmarks[joint].visibility < landmarks[joint + 1].visibility)
    joints = (23, 25, 27) if exercise in ("Squats", "Lunges") else (11, 13, 15)
    if exercise == "Push-ups":
        joints += (23,)
    return min(float(landmarks[i + side].visibility) for i in joints)


def form_metrics(exercise, metrics, landmarks):
    """Unavailable form joints must not produce asserted coaching evidence."""
    result = dict(metrics)
    groups = {
        "back_angle": (11, 12, 23, 24, 25, 26),
        "body_alignment": (11, 12, 23, 24, 27, 28),
        "hip_status": (11, 12, 23, 24, 27, 28),
        "swing_status": (11, 12, 23, 24),
        "back_arch_status": (11, 12, 23, 24, 25, 26),
        "balance_status": (11, 12, 23, 24),
    }
    for key, indices in groups.items():
        if key in result and any(landmarks[i].visibility < 0.7 for i in indices):
            result.pop(key)
    keys = {
        "range_of_motion": ANGLE[exercise],
        "torso_lean": "back_angle",
        "hip_sag": "hip_status",
        "hip_pike": "hip_status",
        "body_alignment": "body_alignment",
        "swing": "swing_status",
        "elbow_drift": "shoulder_status",
        "back_arch": "back_arch_status",
        "balance": "balance_status",
    }
    result["_observable_issues"] = [issue for issue, key in keys.items() if key in result]
    return result


class DetectorEvidence:
    def __init__(self, exercise, reps_per_set, target_sets, attempt=0, reps=0, targets=None):
        if exercise not in EXERCISES:
            raise ValueError("Unsupported exercise")
        self.exercise = exercise
        self.reps_per_set = reps_per_set
        self.targets = list(targets or [reps_per_set] * target_sets)
        self.target = sum(self.targets)
        self.reps, self.attempt = reps, attempt
        self.events = deque()
        self.editing = self.overflow = False
        self.managed = False
        self.enabled = True
        self.rest_seconds = [0] * len(self.targets)
        self.rest_until = 0.0  # Legacy UI compatibility; the durable flow owns all timers.
        self.last_time = -1
        self.reset_motion()

    @property
    def completed_sets(self):
        total = complete = 0
        for target in self.targets:
            total += target
            complete += self.reps >= total
        return complete

    @property
    def counting(self):
        return self.enabled and not self.editing and not self.overflow and self.reps < self.target

    def update_targets(self, targets, rest_seconds=None):
        self.targets, self.target = list(targets), sum(targets)
        self.reps_per_set = targets[0]
        self.rest_seconds = list(rest_seconds or [0] * len(targets))

    def reset_motion(self):
        self.frames = []
        self.started = None

    def ingest(self, metrics, visibility, timestamp):
        if timestamp <= self.last_time:
            return None
        self.last_time = timestamp
        if not self.counting:
            self.reset_motion()
            return None
        if metrics is None or visibility < 0.7:
            result = self._emit(timestamp, False, True) if self.started is not None else None
            self.reset_motion()
            return result
        # Buffer a bounded measured movement window; count comes ONLY from the detector.
        raw = metrics.get(ANGLE[self.exercise])
        at_rest = raw is not None and (raw < 90 if self.exercise == "Shoulder Press" else raw >= 160)
        if self.started is None and not at_rest:
            self.started = timestamp
        counted = int(metrics.get("reps", self.reps)) > self.reps
        if self.started is None and not counted:
            return None
        self.frames.append((dict(metrics), visibility, timestamp))
        self.frames = [f for f in self.frames[-900:] if timestamp - f[2] <= 30]
        self.started = max(self.started or timestamp, timestamp - 30)
        if counted or at_rest:
            result = self._emit(timestamp, counted)
            self.reset_motion()
            return result
        return None

    def _emit(self, timestamp, counted, uncertain=False):
        if not self.frames:
            return None
        old_sets = self.completed_sets
        self.attempt += 1
        self.reps += int(counted)
        values = {}
        issues = Counter()
        for m, _, _ in self.frames:
            issues.update(frame_issues(self.exercise, m))
            for key, value in m.items():
                if key.endswith("_angle") and isinstance(value, (float, int)) and 0 <= value <= 180:
                    values.setdefault(key, []).append(value)
        observed_issues = [key for key, n in issues.items() if n >= 3 and n / len(self.frames) >= 0.3]
        if not counted and not uncertain:
            observed_issues.append("range_of_motion")
        observable = sorted(
            set.intersection(*[set(m.get("_observable_issues", [])) for m, _, _ in self.frames])
        )
        observed_issues = [issue for issue in observed_issues if issue in observable]
        result = RepEvidence(
            attempt=self.attempt,
            rep_number=self.reps,
            set_number=old_sets + 1,
            exercise=self.exercise,
            started_at=datetime.fromtimestamp(max(timestamp - 30, min(self.started, timestamp - 0.001)), UTC),
            ended_at=datetime.fromtimestamp(timestamp, UTC),
            counted=counted,
            assessment="uncertain" if uncertain else "observed",
            visibility=min(v for _, v, _ in self.frames),
            observed_fraction=0 if uncertain else 1,
            samples=len(self.frames),
            angle_min={k: min(v) for k, v in values.items()},
            angle_max={k: max(v) for k, v in values.items()},
            issues=[] if uncertain else observed_issues,
            observable_issues=[] if uncertain else observable,
            reason="Tracking interrupted; unfinished motion discarded."
            if uncertain
            else "Original detector completed its movement cycle."
            if counted
            else "Observed incomplete movement.",
        )
        self.events.append(result)
        if len(self.events) >= 256:
            self.overflow = True
        if self.managed and self.completed_sets > old_sets:
            self.enabled = False  # Latch immediately; only the durable flow can release the next set.
        return result
