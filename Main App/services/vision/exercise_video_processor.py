"""Bounded, timestamped pose analysis, independent of WebRTC's event loop.

VIDEO mode runs only on one worker. One replaceable pending image retains the
newest input; an in-flight inference is never cancelled or used on another image.
The preview uses a complete annotated source image only while younger than the
configured age limit, otherwise the current raw image. No pose is extrapolated.
"""

import threading
import time
from collections import deque
from pathlib import Path

import av
import cv2
import mediapipe as mp
import numpy as np
import psutil
from detectors.biceps_curl import BicepsCurlDetector
from detectors.lunges import LungesDetector
from detectors.pushup import PushUpDetector
from detectors.shoulder_press import ShoulderPressDetector
from detectors.squat import SquatDetector
from mediapipe.tasks import python
from mediapipe.tasks.python import vision
from streamlit_webrtc import VideoProcessorBase

from services.config.workout_config import POSE_CONNECTIONS
from services.tracking.detector_evidence import DetectorEvidence, counting_visibility, form_metrics

QUALITY = {
    "Balanced": (640, 480, 250),
    "Performance": (480, 360, 200),
    "Detail": (960, 720, 300),
}


class VideoProcessorClass(VideoProcessorBase):
    def __init__(self, exercise="Squats", engine=None, quality="Balanced", landmarker_factory=None):
        self._lock = threading.RLock()  # Movement state only; never held during inference or I/O.
        self._condition = threading.Condition()
        self.engine = engine or DetectorEvidence(exercise, 8, 3)
        self.generation = 0
        self.engine.reset_motion()
        self.closed = False
        self._failed = False
        self.quality = quality if quality in QUALITY else "Balanced"
        self.width, self.height, self.max_age_ms = QUALITY[self.quality]
        self._exercise_type = exercise
        self._latest_metrics = None
        self._pending = self._output = None
        self._last_preview = None
        self._busy = True
        self._last_media = self._origin_media = None
        self._origin_clock = self._origin_epoch = None
        self._last_evidence_time = None
        self._frame_timestamps_ms = -1
        self._counts = dict(
            received=0,
            processed=0,
            replaced=0,
            stale_input=0,
            stale_result=0,
            duplicate=0,
            queue_high_water=0,
            raw_preview=0,
            annotated_preview=0,
        )
        self._samples = {
            k: deque(maxlen=240) for k in ("callback_ms", "inference_ms", "input_age_ms", "result_age_ms")
        }
        self._incoming = deque(maxlen=240)
        self._processed = deque(maxlen=240)
        self._display_age = 0.0
        self._status = "Starting pose model"
        self._detectors = {
            "Squats": SquatDetector(),
            "Push-ups": PushUpDetector(),
            "Biceps Curls (Dumbbell)": BicepsCurlDetector(),
            "Shoulder Press": ShoulderPressDetector(),
            "Lunges": LungesDetector(),
        }
        self._process = psutil.Process()
        self._process.cpu_percent(None)
        self._resources = {}
        self._resource_at = 0
        self._thread = threading.Thread(
            target=self._worker, args=(landmarker_factory,), name="smartfit-pose", daemon=True
        )
        self._thread.start()

    @staticmethod
    def _create_landmarker():
        return vision.PoseLandmarker.create_from_options(
            vision.PoseLandmarkerOptions(
                base_options=python.BaseOptions(
                    model_asset_path=str(
                        Path(__file__).resolve().parents[2] / "ml_models" / "pose_landmarker_full.task"
                    )
                ),
                running_mode=vision.RunningMode.VIDEO,
                min_pose_detection_confidence=0.7,
                min_pose_presence_confidence=0.7,
                min_tracking_confidence=0.7,
                output_segmentation_masks=False,
            )
        )

    def get_latest_metrics(self):
        with self._lock:
            metrics = dict(self._latest_metrics) if self._latest_metrics else None
        if metrics:
            metrics["pose_detected"] = (
                metrics["pose_detected"]
                and not self.closed
                and not self._failed
                and time.perf_counter() - metrics["observed_clock"] < 0.5
            )
        return metrics

    def analysis_error(self):
        return self._status if self._failed else None

    def get_exercise(self):
        return self._exercise_type

    def set_exercise(self, exercise_type):
        # Kept for the original metrics helper. Active sessions select exercise at setup.
        with self._lock:
            if exercise_type != self._exercise_type:
                self.engine = DetectorEvidence(
                    exercise_type, self.engine.reps_per_set, self.engine.target // self.engine.reps_per_set
                )
                self._detectors[exercise_type].reset()
                self._exercise_type = exercise_type
                self._last_evidence_time = None

    def switch_session(self, exercise, engine):
        """Change detector identity, including repeated exercises, without replacing capture/model."""
        with self._lock:
            self.generation += 1
            self._exercise_type, self.engine = exercise, engine
            self._detectors[exercise].reset()
            self._detectors[exercise].reps = engine.reps
            self._last_evidence_time = self._latest_metrics = None
            with self._condition:
                self._pending = self._output = None

    def set_counting(self, enabled):
        with self._lock:
            if self.engine.enabled != enabled:
                self.engine.enabled = enabled
                self.engine.reset_motion()
                self._detectors[self._exercise_type].stage = None

    def close(self, wait=True):
        with self._lock:
            with self._condition:
                self.closed = True
                self._pending = self._output = None
                self._last_preview = None
                self._condition.notify_all()
        # The worker owns and closes MediaPipe. Never close it during native inference.
        if wait and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)

    def on_ended(self):
        # streamlit-webrtc calls this on its shared asyncio loop. Native teardown
        # must finish on the owning worker without delaying other streams.
        self.close(wait=False)

    def wait_idle(self, timeout=5):
        """Test/shutdown synchronization; never called from recv or polling UI."""
        with self._condition:
            return self._condition.wait_for(lambda: not self._busy and self._pending is None, timeout)

    def diagnostics(self):
        now = time.perf_counter()
        with self._condition:
            result = dict(self._counts)
            samples = {key: list(value) for key, value in self._samples.items()}
            incoming, processed = list(self._incoming), list(self._processed)
            result.update(
                status=self._status,
                quality=self.quality,
                queue_depth=int(self._pending is not None),
                inference_active=self._busy,
                display_source_age_ms=round(self._display_age, 2),
            )
        for key, values in samples.items():
            result[key] = (
                {"mean": round(float(np.mean(values)), 2), "p95": round(float(np.percentile(values, 95)), 2)}
                if values
                else None
            )
        for key, times in (("incoming_fps", incoming), ("pose_fps", processed)):
            recent = [stamp for stamp in times if now - stamp <= 5]
            result[key] = round((len(recent) - 1) / (recent[-1] - recent[0]), 2) if len(recent) > 1 else 0
        # Process-wide, sampled only by diagnostics, never by the camera callback.
        if now - self._resource_at >= 2:
            self._resources = {
                "cpu_percent_one_core_100": self._process.cpu_percent(None),
                "process_rss_mb": round(self._process.memory_info().rss / 1048576, 1),
            }
            self._resource_at = now
        result.update(self._resources)
        result["dropped_frames"] = sum(result[k] for k in ("replaced", "stale_input", "duplicate"))
        result["browser_display_delay_ms"] = None
        return result

    def recv(self, frame):
        began = time.perf_counter()
        if self.closed:
            return frame
        media = float(frame.pts * frame.time_base) if frame.pts is not None and frame.time_base else began
        with self._condition:
            self._counts["received"] += 1
            self._incoming.append(began)
            if self._last_media is not None and media <= self._last_media:
                self._counts["duplicate"] += 1
                # Never render an old incoming image or count it a second time.
                if self._last_preview is not None:
                    duplicate = av.VideoFrame.from_ndarray(self._last_preview, format="bgr24")
                    duplicate.pts, duplicate.time_base = frame.pts, frame.time_base
                    return duplicate
                return frame
            self._last_media = media
            if self._origin_media is None:
                self._origin_media, self._origin_clock, self._origin_epoch = media, began, time.time()
            source_clock = self._origin_clock + media - self._origin_media
            source_epoch = self._origin_epoch + media - self._origin_media
        # Resize before conversions/drawing. Immutable pending images are owned by the worker.
        scale = min(1.0, self.width / frame.width, self.height / frame.height)
        current = frame.to_ndarray(format="bgr24")
        if scale < 1:
            current = cv2.resize(
                current, (max(2, int(frame.width * scale)), max(2, int(frame.height * scale)))
            )
        current = cv2.flip(current, 1)
        now = time.perf_counter()
        input_age = max(0, now - source_clock) * 1000
        with self._condition:
            self._samples["input_age_ms"].append(input_age)
            if self.closed:
                return frame
            if self._failed:
                pass  # Keep raw video available; there is no inference consumer.
            elif input_age > self.max_age_ms:
                self._counts["stale_input"] += 1
            else:
                if self._pending is not None:
                    self._counts["replaced"] += 1
                self._pending = (current, source_clock, source_epoch, media)
                self._counts["queue_high_water"] = 1
                self._condition.notify()
            output = self._output
            if output and 0 <= (now - output[1]) * 1000 <= self.max_age_ms:
                display, display_clock = output
                self._counts["annotated_preview"] += 1
            else:
                display, display_clock = current, source_clock
                self._counts["raw_preview"] += 1
        result = av.VideoFrame.from_ndarray(display, format="bgr24")
        result.pts, result.time_base = frame.pts, frame.time_base
        with self._condition:
            self._last_preview = display
            self._display_age = max(0, time.perf_counter() - display_clock) * 1000
            self._samples["callback_ms"].append((time.perf_counter() - began) * 1000)
        return result

    def _worker(self, factory):
        model = None
        try:
            model = (factory or self._create_landmarker)()
            while True:
                with self._condition:
                    self._busy = False
                    self._condition.notify_all()
                    self._condition.wait_for(lambda: self.closed or self._pending is not None)
                    if self.closed:
                        return
                    image, source_clock, source_epoch, media = self._pending
                    self._pending = None
                    self._busy = True
                if (time.perf_counter() - source_clock) * 1000 > self.max_age_ms:
                    with self._condition:
                        self._counts["stale_input"] += 1
                    continue
                mp_image = mp.Image(
                    image_format=mp.ImageFormat.SRGB, data=cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
                )
                self._frame_timestamps_ms = max(self._frame_timestamps_ms + 1, int(media * 1000))
                with self._lock:
                    generation = self.generation
                began = time.perf_counter()
                result = model.detect_for_video(mp_image, self._frame_timestamps_ms)
                ended = time.perf_counter()
                with self._condition:
                    self._samples["inference_ms"].append((ended - began) * 1000)
                    self._samples["result_age_ms"].append(max(0, ended - source_clock) * 1000)
                    self._counts["processed"] += 1
                    self._processed.append(ended)
                    if self.closed:
                        return
                    if (ended - source_clock) * 1000 > self.max_age_ms:
                        self._counts["stale_result"] += 1
                        self._status = "Analysis late; showing current camera without landmarks"
                        continue
                self._apply_result(
                    result, image, source_clock, source_epoch, (ended - began) * 1000, generation
                )
        except Exception:  # noqa: BLE001 - Preview survives native model failure; never leak provider paths.
            with self._condition:
                self._failed = True
                self._status = "Pose analysis unavailable. Stop and restart the camera."
                self._pending = self._output = None
        finally:
            try:
                if model:
                    model.close()
            finally:
                with self._condition:
                    self._busy = False
                    self._condition.notify_all()

    def _apply_result(self, result, source, source_clock, source_epoch, inference_ms, generation=None):
        image = source.copy()  # Draw only on the exact source of this result.
        with self._lock:
            if self.closed or (generation is not None and generation != self.generation):
                return
            if self.engine.editing:
                # A brief target commit must not erase a movement already in progress.
                return
            detector = self._detectors[self._exercise_type]
            # A sparse stream cannot establish a continuous movement cycle.
            if self._last_evidence_time is not None and source_epoch - self._last_evidence_time > 0.5:
                self.engine.ingest(None, 0, source_epoch - 0.000001)
                detector.stage = None
            self._last_evidence_time = source_epoch
            if result.pose_landmarks:
                landmarks = result.pose_landmarks[0]
                detector.reps = self.engine.reps
                counting = getattr(self.engine, "counting", not self.engine.editing)
                if not counting:
                    detector.stage = None
                metrics = detector.process(landmarks)
                visibility = counting_visibility(self._exercise_type, landmarks, detector)
                if visibility < 0.7:
                    detector.stage = None
                self.engine.ingest(
                    form_metrics(self._exercise_type, metrics, landmarks), visibility, source_epoch
                )
                if not counting:
                    detector.reps, detector.stage = self.engine.reps, None
                metrics.update(
                    reps=self.engine.reps,
                    stage=detector.stage,
                    visibility=visibility,
                    pose_detected=visibility >= 0.7,
                )
            else:
                self.engine.ingest(None, 0, source_epoch)
                detector.stage = None
                metrics = {"pose_detected": False, "reps": self.engine.reps}
            metrics.update(
                processing_ms=round(inference_ms, 2),
                observed_clock=source_clock,
                source_timestamp=source_epoch,
            )
            self._latest_metrics = metrics
        if result.pose_landmarks:
            self._draw_skeleton(image, result.pose_landmarks[0])
            self._draw_overlays(image, metrics, self._exercise_type)
        else:
            self._draw_no_pose_warnings(image)
        cv2.putText(image, "ANALYZED FRAME", (12, 18), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 1)
        with self._condition:
            if not self.closed:
                self._output = (image, source_clock)
                self._status = "Tracking"

    def _draw_skeleton(self, img, landmarks):
        h, w = img.shape[:2]

        for start_idx, end_idx in POSE_CONNECTIONS:
            p1 = landmarks[start_idx]
            p2 = landmarks[end_idx]

            if p1.visibility > 0.7 and p2.visibility > 0.7:
                cv2.line(img, (int(p1.x * w), int(p1.y * h)), (int(p2.x * w), int(p2.y * h)), (0, 255, 0), 8)

        for lm in landmarks:
            if lm.visibility > 0.7:
                cv2.circle(img, (int(lm.x * w), int(lm.y * h)), 8, (255, 0, 0), -1)

    def _draw_no_pose_warnings(self, img):
        cv2.putText(
            img,
            "NO POSE DETECTED",
            (30, 50),
            cv2.FONT_HERSHEY_SIMPLEX,
            1,
            (0, 255, 0),
            2,
            cv2.LINE_AA,
        )

        cv2.putText(
            img,
            "PLEASE FACE THE CAMERA",
            (30, 100),
            cv2.FONT_HERSHEY_SIMPLEX,
            1,
            (0, 255, 0),
            2,
            cv2.LINE_AA,
        )

    def _draw_overlays(self, img, metrics, ex_type):
        if ex_type == "Squats":
            self._draw_squats_overlays(img, metrics)
        elif ex_type == "Push-ups":
            self._draw_pushup_overlays(img, metrics)
        elif ex_type == "Biceps Curls (Dumbbell)":
            self._draw_curl_overlays(img, metrics)
        elif ex_type == "Shoulder Press":
            self._draw_press_overlays(img, metrics)
        elif ex_type == "Lunges":
            self._draw_lunge_overlays(img, metrics)

    def _draw_squats_overlays(self, img, metrics):
        h, _ = img.shape[:2]

        cv2.putText(
            img,
            f"DEPTH: {metrics['depth_status']}",
            (20, h - 20),
            cv2.FONT_HERSHEY_SIMPLEX,
            1,
            (0, 255, 0),
            2,
        )

    def _draw_pushup_overlays(self, img, metrics):
        h, _ = img.shape[:2]

        cv2.putText(
            img,
            f"BODY: {metrics['body_alignment']} | HIP: {metrics['hip_status']}",
            (20, h - 20),
            cv2.FONT_HERSHEY_SIMPLEX,
            1,
            (0, 255, 0),
            2,
        )

    def _draw_curl_overlays(self, img, metrics):
        h, _ = img.shape[:2]

        cv2.putText(
            img,
            f"SWING: {metrics['swing_status']}",
            (20, h - 20),
            cv2.FONT_HERSHEY_SIMPLEX,
            1,
            (0, 255, 0),
            2,
        )

    def _draw_press_overlays(self, img, metrics):
        h, _ = img.shape[:2]

        cv2.putText(
            img,
            f"EXT: {metrics['extension_status']} | BACK: {metrics['back_arch_status']}",
            (20, h - 20),
            cv2.FONT_HERSHEY_SIMPLEX,
            1,
            (0, 255, 0),
            2,
        )

    def _draw_lunge_overlays(self, img, metrics):
        h, _ = img.shape[:2]

        cv2.putText(
            img,
            f"BALANCE: {metrics['balance_status']}",
            (20, h - 20),
            cv2.FONT_HERSHEY_SIMPLEX,
            1,
            (0, 255, 0),
            2,
        )
