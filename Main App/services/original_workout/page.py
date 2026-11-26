
"""Original workout presentation with small external orchestration hooks."""

import copy
import json
import math
import time
from types import SimpleNamespace

import pandas as pd
import streamlit as st
from groq import Groq
from streamlit_webrtc import WebRtcMode, webrtc_streamer

from services.agentic_fitness.bridge import (
    AI_OPTION,
    restore_handoff,
    save_workout_edits,
    selection,
    workout_selection,
)
from services.config.settings import APP_DIR
from services.config.workout_config import EXERCISE_OPTIONS, METRICS_FIELDS
from services.original_workout.llm import LLMCoach
from services.original_workout.metrics import sync_metrics_update
from services.original_workout.persistence import get_users_exercises
from services.original_workout.style_loader import inject_local_font, inject_webrtc_styles, load_css
from services.original_workout.tts import TextToSpeech
from services.original_workout.voice_pipeline import VoicePipeline, autoplay_audio
from services.state.session_defaults import initial_session_defaults
from services.workout_extension.progression import Progression, WorkoutCapture
from services.workout_extension.storage import WorkoutStore, normalize

LABELS = {
    "knee_angle": "Knee Angle",
    "back_angle": "Back Angle",
    "depth_status": "Depth Status",
    "elbow_angle": "Elbow Angle",
    "body_alignment": "Body Alignment",
    "hip_status": "Hip Position",
    "shoulder_status": "Shoulder Stability",
    "swing_status": "Swing Detection",
    "extension_status": "Arm Extension",
    "back_arch_status": "Back Arch",
    "front_knee_angle": "Front Knee Angle",
    "torso_angle": "Torso Angle",
    "balance_status": "Balance Status",
}


def _default():
    return {"exercise": "Squats", "sets": 3, "reps": 10, "set_reps": [10] * 3, "rest_seconds": 60}


def _replace(items):
    st.session_state.extension_items = items
    st.session_state.extension_edit_version = st.session_state.get("extension_edit_version", 0) + 1


def setup(store, settings=None):
    restore_handoff(store.repo, "workout")
    choices = store.choices()
    choices[AI_OPTION] = {"label": "Agentic AI workout", "items": None}
    if st.session_state.get("extension_source", "quick") not in choices:
        st.session_state.extension_source = "quick"
    source = st.selectbox(
        "Workout", list(choices), format_func=lambda key: choices[key]["label"], key="extension_source"
    )
    if source == AI_OPTION:
        workout_selection(store.repo, settings)
    else:
        selection(store.repo, settings, "workout", False)
    if source != AI_OPTION and st.session_state.get("extension_loaded") != source:
        st.session_state.extension_items = copy.deepcopy(choices[source]["items"] or [_default()])
        st.session_state.extension_loaded = source
        st.session_state.extension_schedule_revision = choices[source].get("schedule_revision")
        st.session_state.extension_edit_version = st.session_state.get("extension_edit_version", 0) + 1
    if source not in ("quick", AI_OPTION):
        st.caption("Edits apply to this workout only. Your saved plan stays unchanged.")
    items = st.session_state.extension_items
    version = st.session_state.extension_edit_version
    for i, entry in enumerate(items):
        st.markdown(f"**Exercise {i + 1}**")
        a, b, c, d = st.columns([2.6, 1, 1, 1.2])
        prefix = f"plan_{version}_{i}"
        entry["exercise"] = a.selectbox(
            "Exercise",
            EXERCISE_OPTIONS,
            index=EXERCISE_OPTIONS.index(entry["exercise"]),
            key=prefix + "_exercise",
        )
        sets = b.number_input(
            "Sets", min_value=1, max_value=50, value=entry["sets"], step=1, key=prefix + "_sets"
        )
        reps = c.number_input(
            "Reps per Set", min_value=1, max_value=50, value=entry["reps"], step=1, key=prefix + "_reps"
        )
        entry["rest_seconds"] = d.number_input(
            "Rest seconds",
            min_value=0,
            max_value=300,
            value=entry["rest_seconds"],
            step=5,
            key=prefix + "_rest",
        )
        if sets != entry["sets"] or reps != entry["reps"]:
            entry["set_reps"] = [reps] * sets
        entry.update(sets=sets, reps=reps)
        if len(set(entry["set_reps"])) > 1:
            st.caption("Saved per-set targets: " + ", ".join(map(str, entry["set_reps"])))
        if len(items) > 1:
            up, down, remove = st.columns(3)
            above = copy.deepcopy(items)
            below = copy.deepcopy(items)
            if i > 0:
                above[i - 1], above[i] = above[i], above[i - 1]
            if i + 1 < len(items):
                below[i + 1], below[i] = below[i], below[i + 1]
            up.button("↑ Move up", key=prefix + "_up", disabled=i == 0, on_click=_replace, args=(above,))
            down.button(
                "↓ Move down",
                key=prefix + "_down",
                disabled=i == len(items) - 1,
                on_click=_replace,
                args=(below,),
            )
            remove.button(
                "Remove exercise",
                key=prefix + "_remove",
                on_click=_replace,
                args=(items[:i] + items[i + 1 :],),
            )
    if source == AI_OPTION:
        save_workout_edits(store.repo, items)
    add, start = st.columns(2)
    add.button(
        "Add Exercise",
        disabled=len(items) >= 5,
        on_click=_replace,
        args=(copy.deepcopy(items) + [_default()],),
    )

    def begin():
        progress = Progression(normalize(items))
        try:
            row = store.start(
                items,
                progress.snapshot(),
                source_key="quick" if source == AI_OPTION else source,
                expected_schedule_revision=st.session_state.get("extension_schedule_revision"),
            )
        except (ValueError, PermissionError) as exc:
            st.session_state.extension_setup_error = str(exc)
            st.session_state.extension_loaded = None
            return
        st.session_state.extension_progress = progress
        st.session_state.extension_run = row
        st.session_state.workout_started = True

    start.button("Start Workout", width="stretch", key="start_session_button", on_click=begin)
    if st.session_state.get("extension_setup_error"):
        st.error(st.session_state.pop("extension_setup_error"))


def detach_workout(repo):
    """Page departure ends only this run, retaining every recorded result."""
    progress = st.session_state.get("extension_progress")
    row = st.session_state.get("extension_run")
    if progress and row and row["status"] == "active":
        progress.cancel()
        if progress.capture:
            progress.capture.close()
        st.session_state.extension_run = WorkoutStore(repo).flush(
            row["id"], progress.snapshot(), row["revision"]
        )
        st.session_state.workout_started = False


def _voice(store, row, notices):
    pipeline = st.session_state.get("voice_pipeline")
    for notice in notices:
        if not store.claim_notice(row["id"], notice["key"]):
            continue
        st.session_state.coach_feedback = notice["text"]
        if pipeline:
            try:
                result = pipeline.process_event(
                    notice["event"], st.session_state.exercise_type, {"issue": notice["text"]}
                )
                if result:
                    st.session_state.audio_to_play, st.session_state.coach_feedback = result
            except Exception:  # noqa: BLE001 - Keep provider errors separate from camera operation.
                st.session_state.coach_feedback = notice["text"] + " Voice service unavailable."


def _live(store, row, progress):
    st.button("End Workout", key="end_session_button", on_click=detach_workout, args=(store.repo,))
    camera_col, info_col = st.columns([1.65, 1], gap="medium")
    with camera_col:
        context = webrtc_streamer(
            key="exercise-analysis",
            mode=WebRtcMode.SENDRECV,
            video_processor_factory=lambda: WorkoutCapture(progress),
            rtc_configuration={"iceServers": [{"urls": ["stun:stun.l.google.com:19302"]}]},
            media_stream_constraints={"video": True, "audio": False},
            async_processing=True,
            # Display sizing only; camera capture and inference settings are unchanged.
            video_html_attrs={
                "autoPlay": True,
                "controls": False,
                "muted": True,
                "style": {"width": "100%", "maxHeight": "390px", "objectFit": "contain"},
            },
        )
        inject_webrtc_styles()
    with progress.lock:
        progress.advance(time.time())
        snapshot = progress.snapshot()
        capture = progress.capture
        current = capture.current_metrics() if capture and not capture.closed else {}
        if capture and capture.token != (snapshot["index"], snapshot["set_index"]):
            current = {}
    if json.dumps(snapshot) != row["state_json"]:
        row = store.flush(row["id"], snapshot, row["revision"])
        st.session_state.extension_run = row
    entry = progress.items[snapshot["index"]]
    st.session_state.exercise_type = entry["exercise"]
    st.session_state._extension_run_id = row["id"]
    token = (row["id"], snapshot["index"], snapshot["set_index"])
    if st.session_state.get("extension_metrics_token") != token:
        st.session_state.extension_metrics_token = token
        st.session_state.last_saved_sets_completed = 0
        st.session_state.set_cycle_started_at = time.time()
    st.session_state.target_sets = 1
    st.session_state.reps_per_set = entry["set_reps"][snapshot["set_index"]]
    st.session_state.last_notified_workout_complete = True
    # This view freezes already-observed original metrics for the existing display
    # function. Its set_exercise call must not undo a concurrent rest boundary.
    if current:
        pipeline = st.session_state.voice_pipeline
        if snapshot["phase"] != "exercise":
            st.session_state.voice_pipeline = None
        try:
            view = SimpleNamespace(
                state=SimpleNamespace(playing=True),
                video_processor=SimpleNamespace(
                    set_exercise=lambda _: None, get_latest_metrics=lambda: current
                ),
            )
            sync_metrics_update(view)
        except Exception:  # noqa: BLE001 - Speech service errors cannot alter original counts.
            st.session_state.coach_feedback = (
                "Voice service unavailable. Live movement feedback remains visible."
            )
        finally:
            st.session_state.voice_pipeline = pipeline
    _voice(store, row, snapshot["notices"])
    with info_col:
        st.markdown(f"### {entry['exercise']}")
        st.caption(f"Exercise {snapshot['index'] + 1} of {len(progress.items)}")
        a, b = st.columns(2)
        a.metric("Current Set Reps", f"{snapshot['reps']} / {progress.target}")
        b.metric("Set", f"{snapshot['set_index'] + 1} / {entry['sets']}")
        completed = sum(r["index"] == snapshot["index"] for r in snapshot["results"])
        st.caption(
            f"{completed} completed sets · {sum(r['reps'] for r in snapshot['results'])} completed-set reps this workout"
        )
        if snapshot["phase"] in ("rest", "prepare"):
            remaining = max(0, math.ceil(snapshot["deadline"] - time.time()))
            st.metric(
                "Rest" if snapshot["phase"] == "rest" else "Get ready",
                f"{remaining // 60:02}:{remaining % 60:02}",
            )
        else:
            st.write("Movement stage: " + str(current.get("stage") or "Ready"))
        for field in METRICS_FIELDS[entry["exercise"]]:
            value = current.get(field, "—")
            st.write(
                f"**{LABELS[field]}:** {value}" + ("°" if field.endswith("angle") and value != "—" else "")
            )
        if snapshot["index"] + 1 < len(progress.items):
            st.caption("Next exercise: " + progress.items[snapshot["index"] + 1]["exercise"])
        if st.session_state.get("coach_feedback"):
            st.success("🤖 Coach: " + st.session_state.coach_feedback)
    if st.session_state.get("audio_to_play"):
        autoplay_audio(st.session_state.audio_to_play)
    if row["status"] != "active":
        if capture:
            capture.close()
        st.session_state.workout_started = False
        st.rerun()
    if getattr(getattr(context, "state", None), "playing", False) or snapshot["phase"] in ("rest", "prepare"):
        time.sleep(0.25)
        st.rerun()


def render_workout(repo, settings):
    st.session_state._original_workout_repo = repo
    st.session_state.user_id = repo.uid
    load_css(str(APP_DIR / "static" / "style.css"))
    inject_local_font(str(APP_DIR / "static" / "AdobeClean.otf"), "AdobeClean")
    load_css(str(APP_DIR / "static" / "workout-extension.css"))
    initial_session_defaults()
    if "voice_pipeline" not in st.session_state:
        try:
            if not settings.groq_key:
                raise ValueError("No configured voice key")
            st.session_state.voice_pipeline = VoicePipeline(
                LLMCoach(Groq(api_key=settings.groq_key)), TextToSpeech()
            )
        except Exception:  # noqa: BLE001 - Original optional voice initialization.
            st.session_state.voice_pipeline = None
    store = WorkoutStore(repo)
    row = st.session_state.get("extension_run")
    if row is None:
        row = store.active()
        if row:
            st.session_state.extension_run = row
            st.session_state.extension_progress = Progression(
                json.loads(row["items_json"]), json.loads(row["state_json"])
            )
    st.title("SmartFit: An AI-Based Real-Time Fitness Coaching System")
    st.markdown("#### Real-time pose detection with proactive AI voice coaching")
    if row and row["status"] == "active":
        st.session_state.workout_started = True
        try:
            _live(store, row, st.session_state.extension_progress)
        except (ValueError, PermissionError) as exc:
            st.error(str(exc))
        return
    st.session_state.workout_started = False
    st.session_state.pop("_extension_run_id", None)
    if row:
        st.session_state.exercise_type = json.loads(row["items_json"])[
            json.loads(row["state_json"])["index"]
        ]["exercise"]
        _voice(store, row, json.loads(row["state_json"])["notices"])
        st.success(
            "Workout complete!"
            if row["status"] == "completed"
            else "Workout ended. Your recorded work is saved."
        )
        if st.session_state.get("audio_to_play"):
            autoplay_audio(st.session_state.audio_to_play)
    setup(store, settings)
    st.divider()
    st.markdown("#### Workout History")
    history_rows = get_users_exercises(repo.uid)
    if history_rows:
        df = pd.DataFrame(
            [
                {
                    "Exercise": r["exercise_name"],
                    "Reps": r["reps"],
                    "Sets": r["sets"],
                    "Date": r["created_at"],
                }
                for r in history_rows
            ]
        )
        zone = repo.profile()["preferences"]["timezone"]
        df["Date"] = pd.to_datetime(df["Date"], utc=True, format="mixed").dt.tz_convert(zone).dt.date
        grouped = df.groupby(["Exercise", "Date"])[["Reps", "Sets"]].sum().reset_index()
        grouped.index += 1
        st.table(grouped, border="horizontal")
    else:
        st.info("No workout history found.")
