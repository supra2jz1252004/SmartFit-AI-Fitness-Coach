"""Deterministic cycle evidence; no network, database, or Streamlit calls."""

from collections import Counter, deque
from datetime import UTC, datetime
from statistics import median

from services.models import RepEvidence

EXERCISES = ("Squats", "Push-ups", "Biceps Curls (Dumbbell)", "Shoulder Press", "Lunges")
ANGLE = dict(zip(EXERCISES, ("knee_angle", "elbow_angle", "elbow_angle", "elbow_angle", "front_knee_angle")))
LOW = dict(zip(EXERCISES, (100, 90, 50, 90, 100)))


def frame_issues(exercise, metrics):
    issues = []
    if exercise == "Squats" and metrics.get("back_angle", 180) < 60:
        issues.append("torso_lean")
    for key, bad, issue in [
        ("hip_status", "SAGGING", "hip_sag"),
        ("hip_status", "PIKED UP", "hip_pike"),
        ("body_alignment", "Poor Form", "body_alignment"),
        ("swing_status", "SWINGING", "swing"),
        ("shoulder_status", "ELBOW DRIFTING", "elbow_drift"),
        ("back_arch_status", "Excessive Arch", "back_arch"),
        ("balance_status", "OFF BALANCE", "balance"),
    ]:
        if metrics.get(key) == bad:
            issues.append(issue)
    return issues


def visibility_for(exercise, landmarks):
    # Include every joint used by the exercise's form heuristics, not only the bending joint.
    if exercise == "Lunges":
        return min(landmarks[i].visibility for i in (11, 12, 23, 24, 25, 26, 27, 28))
    joint = 25 if exercise == "Squats" else 13
    side = 0 if landmarks[joint].visibility >= landmarks[joint + 1].visibility else 1
    indices = (11, 23, 25, 27) if exercise == "Squats" else (11, 13, 15, 23, 27)
    if exercise == "Biceps Curls (Dumbbell)":
        indices = (11, 13, 15, 23)
    if exercise == "Shoulder Press":
        indices = (11, 13, 15, 23, 25)
    result = min(landmarks[i + side].visibility for i in indices)
    if exercise == "Biceps Curls (Dumbbell)":
        result = min(result, *(landmarks[i].visibility for i in (11, 12, 23, 24)))
    return float(result)


class RepEngine:
    def __init__(self, exercise, reps_per_set, target_sets, attempt=0, reps=0, targets=None):
        if exercise not in EXERCISES:
            raise ValueError("Unsupported exercise")
        self.exercise, self.reps_per_set = exercise, reps_per_set
        self.targets = list(targets) if targets is not None else [reps_per_set] * target_sets
        self.target = sum(self.targets)
        self.editing = False
        self.rest_seconds = [0] * len(self.targets)
        self.rest_until = 0.0
        self.attempt, self.reps = attempt, reps
        self.last_time = -1
        self.events = deque()
        self.overflow = False
        self.reset_motion()

    @property
    def completed_sets(self):
        total = 0
        completed = 0
        for target in self.targets:
            total += target
            completed += int(self.reps >= total)
        return completed

    def update_targets(self, targets, rest_seconds=None):
        # Called under the processor movement lock; motion evidence stays intact.
        self.targets = list(targets)
        self.target = sum(targets)
        self.reps_per_set = targets[0]
        if rest_seconds is not None:
            self.rest_seconds = list(rest_seconds)
        else:
            self.rest_seconds = (self.rest_seconds + [0] * len(targets))[: len(targets)]

    def reset_motion(self):
        self.angles = deque(maxlen=3)
        self.ready = False
        self.rest_frames = self.extreme_frames = 0
        self.frames = []
        self.started = None
        self.reached = False

    def ingest(self, metrics, visibility, timestamp):
        if self.editing or timestamp <= self.last_time or self.reps >= self.target or self.overflow:
            return None
        if timestamp < self.rest_until:
            self.last_time = timestamp
            return None
        gap = timestamp - self.last_time if self.last_time >= 0 else 0
        self.last_time = timestamp
        if visibility < 0.7 or metrics is None or gap > 0.8:
            evidence = self._finish(timestamp, uncertain=True, unavailable_samples=1) if self.frames else None
            self.reset_motion()
            return evidence
        raw = metrics.get(ANGLE[self.exercise])
        if raw is None or not 0 <= raw <= 180:
            return None
        self.angles.append(raw)
        angle = median(self.angles)
        press = self.exercise == "Shoulder Press"
        at_rest = angle < 90 if press else angle >= 160
        moved = angle > 110 if press else angle < 145
        extreme = angle > 160 if press else angle < LOW[self.exercise]
        self.rest_frames = self.rest_frames + 1 if at_rest else 0
        if not self.ready:
            self.ready = self.rest_frames >= 2
            return None
        if self.started is None and moved:
            self.started = timestamp
        if self.started is None:
            return None
        self.frames.append((dict(metrics), visibility))
        self.extreme_frames = self.extreme_frames + 1 if extreme else 0
        self.reached = self.reached or self.extreme_frames >= 2
        if self.exercise == "Squats":
            metrics["depth_status"] = "GOOD DEPTH" if self.reached else "DESCENDING"
        if timestamp - self.started > 30:
            result = self._finish(timestamp, uncertain=True)
            self.reset_motion()
            return result
        if self.rest_frames >= 2:
            result = self._finish(timestamp)
            self.started, self.frames, self.reached, self.extreme_frames = None, [], False, 0
            return result
        return None

    def _finish(self, timestamp, uncertain=False, unavailable_samples=0):
        if uncertain:
            timestamp = min(timestamp, self.started + 30)
        duration = timestamp - self.started
        if duration <= 0:
            return None
        uncertain = uncertain or duration < 0.4 or len(self.frames) < 4
        counted = self.reached and not uncertain
        self.attempt += 1
        set_number = self.completed_sets + 1
        self.reps += int(counted)
        if counted and self.completed_sets == set_number and self.reps < self.target:
            self.rest_until = timestamp + self.rest_seconds[set_number - 1]
            self.ready = False
            self.rest_frames = 0
        counts = Counter(issue for m, _ in self.frames for issue in frame_issues(self.exercise, m))
        issues = [issue for issue, n in counts.items() if n >= 3 and n / len(self.frames) >= 0.3]
        if not self.reached and not uncertain:
            issues.append("range_of_motion")
        angles = {}
        for m, _ in self.frames:
            for key, value in m.items():
                if key.endswith("_angle") and isinstance(value, (float, int)) and 0 <= value <= 180:
                    angles.setdefault(key, []).append(value)
        result = RepEvidence(
            attempt=self.attempt,
            rep_number=self.reps,
            set_number=set_number,
            exercise=self.exercise,
            started_at=datetime.fromtimestamp(self.started, UTC),
            ended_at=datetime.fromtimestamp(timestamp, UTC),
            counted=counted,
            assessment="uncertain" if uncertain else "observed",
            visibility=min(v for _, v in self.frames),
            # Fraction of received samples with usable landmarks, not temporal
            # coverage during a transport gap. Assessment remains uncertain on any interruption.
            observed_fraction=len(self.frames) / (len(self.frames) + unavailable_samples),
            samples=len(self.frames) + unavailable_samples,
            angle_min={k: min(v) for k, v in angles.items()},
            angle_max={k: max(v) for k, v in angles.items()},
            issues=[] if uncertain else issues,
            reason="Tracking interrupted or movement timing unreliable; sample fraction is not coverage during a gap. Reset at the starting position."
            if uncertain
            else "Complete observed cycle"
            if counted
            else "Observed incomplete range; attempt retained, rep not counted.",
        )
        if len(self.events) >= 256:
            self.overflow = True
        else:
            self.events.append(result)
        return result
