import json
import math
import time
import uuid

import streamlit as st
from services.coaching.agent import CoachAgent
from services.models import WorkoutItem, WorkoutPlan
from services.persistence.store import unpack
from services.ui.plan_editor import INSTRUCTIONS, LABELS, plan_editor, summary


def workout_setup(repo, runtime):
    st.title("Workout")
    if repo.active_session():
        return
    run = repo.active_run()
    if run:
        st.info("Your saved workout has unfinished exercises.")
        if st.button("Continue saved workout"):
            sid = repo.continue_run(run["id"])
            runtime.start(repo.session(sid))
            st.rerun()
        if st.button("Finish unfinished workout"):
            repo.end_run(run["id"])
            st.rerun()
        return
    st.subheader("Workout Setup")
    st.caption("Choose your exercises and targets. The floating coach can propose a plan for you to review.")
    with st.expander("Saved Plans"):
        rows = [r for r in repo.saved_workouts() if r["approved_json"]]
        if rows:
            choices = {
                r["editor_key"]: json.loads(r["approved_json"])["title"]
                + " · "
                + r["updated_at"][:16].replace("T", " ")
                + " · "
                + r["id"][:8]
                for r in rows
            }
            chosen = st.selectbox("Saved workout", list(choices), format_func=choices.get)
            if st.button("Load saved plan"):
                repo.select_workout(chosen)
                st.rerun()
        else:
            st.caption("Saved plans will appear here.")
        if st.button("New workout plan"):
            key = "manual:" + str(uuid.uuid4())
            st.session_state.new_workout_key = key
            st.session_state.pop("first_exercise", None)
            st.rerun()
    with st.expander("Scheduled workouts"):
        scheduled = [r for r in repo.plans() if r["status"] == "planned"]
        if not scheduled:
            st.caption("Your confirmed workouts from My Plan / Schedule will appear here.")
        for saved in scheduled:
            st.write(saved["title"] + " · " + saved["starts_at"][:16].replace("T", " "))
            if st.button("Load scheduled workout", key="load_schedule_" + saved["id"]):
                key = "schedule:" + saved["id"]
                repo.editor(key, {"title": saved["title"], "items": unpack(saved["items_json"])})
                repo.select_workout(key)
                st.rerun()
    key = st.session_state.get("new_workout_key") or repo.selected_workout()
    try:
        saved = repo.editor(key)
        initial = json.loads(saved["draft_json"])
    except PermissionError:
        from services.tracking.rep_engine import EXERCISES

        exercise = st.selectbox(
            "Choose your exercise",
            EXERCISES,
            index=None,
            format_func=LABELS.get,
            placeholder="Select an exercise to begin",
            key="first_exercise",
        )
        if exercise is None:
            st.info("Choose an exercise to build your plan.")
            return
        initial = WorkoutPlan(items=[WorkoutItem(exercise=exercise)]).model_dump()
        repo.editor(key, initial)
        repo.select_workout(key)
        st.session_state.pop("new_workout_key", None)
        st.rerun()
    row, plan = plan_editor(repo, key, initial)
    if key.startswith("schedule:"):
        st.caption("Confirm changes in My Plan / Schedule before starting an edited schedule.")
    with st.expander("Camera options"):
        st.selectbox("Camera quality", ["Balanced", "Performance", "Detail"], key="camera_quality")

    def start():
        try:
            pending = next(
                (p for p in repo.proposals() if key == "proposal:" + p["id"] and p["kind"] == "workout"), None
            )
            if pending:
                repo.approve_workout_proposal(pending["id"], row["revision"])
            else:
                repo.save_editor(key, plan, row["revision"], approve=True)
            sid = repo.start_plan(key, schedule_id=key[9:] if key.startswith("schedule:") else None)
            runtime.camera_quality = st.session_state.get("camera_quality", "Balanced")
            runtime.start(repo.session(sid))
        except (ValueError, PermissionError) as exc:
            st.session_state["plan_notice_" + key] = str(exc)

    st.button("Start Workout", type="primary", on_click=start)


def target_editor(repo, runtime, session, progress):
    targets = repo.targets(session["id"])
    complete = progress["sets"]
    counted = progress["reps"] - sum(t["reps"] for t in targets[:complete])
    locked = min(
        len(targets),
        complete
        + int(
            counted > 0
            or (
                runtime.camera_enabled
                and not (repo.flow(session["id"]) and repo.flow(session["id"])["phase"] == "PAUSED")
            )
        ),
    )
    prefix = f"live_{session['id']}_{session['target_revision']}_{locked}"
    with st.expander("Adjust upcoming sets"):
        st.caption(
            "Completed and in-progress sets are locked. Pause to edit an unstarted current set. Changes apply only after Save upcoming targets; the camera stays connected."
        )
        with st.form(prefix):
            count = st.number_input(
                "Total sets", max(1, locked), 10, value=len(targets), key=prefix + "count"
            )
            st.caption(
                "Change the total and save to add or remove future sets. New sets use the last target."
            )
            values = []
            for i, target in enumerate(targets):
                a, b = st.columns(2)
                reps = a.number_input(
                    f"Set {i + 1} reps",
                    1,
                    30,
                    value=target["reps"],
                    disabled=i < locked,
                    key=f"{prefix}_{i}_reps",
                )
                rest = b.number_input(
                    f"Set {i + 1} rest seconds",
                    15,
                    300,
                    value=target["rest_seconds"],
                    disabled=i < locked,
                    key=f"{prefix}_{i}_rest",
                )
                values.append({"reps": reps, "rest_seconds": rest})
            save = st.form_submit_button("Save upcoming targets")
        if save:
            values = values[:count] + [dict(values[-1]) for _ in range(max(0, count - len(values)))]
            try:
                runtime.update_targets(session, values, session["target_revision"])
                st.rerun()
            except (ValueError, PermissionError) as exc:
                st.error(str(exc))
    with st.expander("Optional target suggestions"):
        live_suggestions(repo, runtime, session)


def live_suggestions(repo, runtime, session):
    if st.button("Ask AI about my next set", key="ask_live_" + session["id"]):
        result = CoachAgent(repo, runtime.settings).propose_live_adjustment(session["id"])
        st.info(result["reason"])
    for row in repo.proposals():
        if row["kind"] != "adjustment":
            continue
        p = unpack(row["payload_json"])
        if p["session_id"] != session["id"]:
            continue
        with st.container(border=True):
            st.write(p["reason"])
            stale = p["revision"] != session["target_revision"]
            if stale:
                st.caption("Outdated suggestion: your manual changes take priority.")
            a, b, c = st.columns(3)
            if a.button("Accept", key="live_accept_" + row["id"], disabled=stale):
                targets = repo.targets(session["id"])
                targets[p["number"] - 1]["reps"] = p["reps"]
                try:
                    runtime.update_targets(session, targets, p["revision"], proposal_id=row["id"])
                    st.rerun()
                except ValueError as exc:
                    st.error(str(exc))
            if b.button("Modify", key="live_modify_" + row["id"]):
                repo.reject_proposal(row["id"])
                st.info("Use Adjust upcoming sets to choose and save your own targets.")
            if c.button("Reject", key="live_reject_" + row["id"]):
                repo.reject_proposal(row["id"])
                st.rerun()


def live_workout(repo, runtime):
    from streamlit_webrtc import WebRtcMode, webrtc_streamer

    session = repo.active_session()
    if not session:
        sid = runtime.last_finished
        if not sid:
            with repo.connection() as c:
                row = c.execute(
                    "SELECT session_id FROM workout_flow WHERE user_id=? AND phase IN ('COMPLETED','CANCELLED') ORDER BY rowid DESC LIMIT 1",
                    (repo.uid,),
                ).fetchone()
                sid = row[0] if row else None
        if sid:
            finished = repo.session(sid)
            rows = [
                r
                for r in repo.sessions()
                if (r["run_id"] == finished["run_id"] if finished["run_id"] else r["id"] == sid)
            ]
            flow = repo.flow(sid)
            st.success("Workout complete!" if flow and flow["phase"] == "COMPLETED" else "Workout saved")
            st.dataframe(
                [
                    {
                        "Exercise": f"{(r['item_index'] or 0) + 1}. {LABELS[r['exercise']]}",
                        "Reps": r["reps"],
                        "Sets": f"{r['sets']} / {r['target_sets']}",
                        "Status": r["status"],
                    }
                    for r in sorted(rows, key=lambda r: r["item_index"] or 0)
                ],
                hide_index=True,
            )
            st.caption("Your recorded workout, history and XP are saved.")
        return
    st.subheader("Live Exercise · " + LABELS[session["exercise"]])
    st.caption(INSTRUCTIONS[session["exercise"]])
    if session["run_id"]:
        run = repo.run(session["run_id"])
        items = unpack(run["items_json"])
        st.caption(f"Exercise {session['item_index'] + 1} of {len(items)} · {run['title']}")
        if session["item_index"] + 1 < len(items):
            st.caption("Next: " + summary([items[session["item_index"] + 1]]))
    flow = repo.flow(session["id"])
    paused = not runtime.camera_enabled or (flow and flow["phase"] == "PAUSED")
    a, b = st.columns(2)
    if paused:
        if a.button("Resume workout"):
            runtime.resume(session)
            st.rerun()
    elif a.button("Pause workout"):
        runtime.pause(session, release_camera=False)
        st.rerun()
    if b.button("Stop / Finish workout"):
        runtime.finish(session)
        st.rerun()
    servers = [{"urls": ["stun:stun.l.google.com:19302"]}]
    settings = runtime.settings
    if settings.turn_url:
        servers.append(
            {
                "urls": [settings.turn_url],
                "username": settings.turn_username,
                "credential": settings.turn_credential,
            }
        )
    from services.vision.exercise_video_processor import QUALITY

    width, height, _ = QUALITY[runtime.camera_quality]
    webrtc_streamer(
        key="camera_" + (session["run_id"] or session["id"]),
        desired_playing_state=runtime.camera_enabled,
        mode=WebRtcMode.SENDRECV,
        video_processor_factory=lambda: runtime.attach(
            repo.active_session() or session, require_enabled=True
        ),
        rtc_configuration={"iceServers": servers},
        media_stream_constraints={
            "video": {
                "width": {"ideal": width},
                "height": {"ideal": height},
                "frameRate": {"ideal": 30, "max": 30},
            },
            "audio": False,
        },
        async_processing=False,
        video_html_attrs={
            "autoPlay": True,
            "controls": False,
            "muted": True,
            "style": {"width": "100%", "borderRadius": "18px"},
        },
    )
    workout_updates(repo, runtime, session)


METRICS = {
    "Squats": [("Knee Angle", "knee_angle"), ("Back Angle", "back_angle"), ("Depth Status", "depth_status")],
    "Push-ups": [
        ("Elbow Angle", "elbow_angle"),
        ("Body Alignment", "body_alignment"),
        ("Hip Position", "hip_status"),
    ],
    "Biceps Curls (Dumbbell)": [
        ("Elbow Angle", "elbow_angle"),
        ("Shoulder Stability", "shoulder_status"),
        ("Swing Detection", "swing_status"),
    ],
    "Shoulder Press": [
        ("Elbow Angle", "elbow_angle"),
        ("Arm Extension", "extension_status"),
        ("Back Arch", "back_arch_status"),
    ],
    "Lunges": [
        ("Front Knee Angle", "front_knee_angle"),
        ("Torso Angle", "torso_angle"),
        ("Balance Status", "balance_status"),
    ],
}


def live_coaching(repo, runtime, session):
    st.subheader("SmartFit AI Coaching")
    runtime.result("coach")
    cues = [r for r in repo.interventions() if r["session_id"] == session["id"]]
    if not cues:
        st.caption("Your coach checks measured movements for recurring form issues while you train.")
        return
    cue = cues[0]
    st.info("SmartFit Coach: " + cue["cue"])
    repo.acknowledge_cue(cue["id"])
    repo.workout_event(session["id"], "cue:" + cue["id"], cue["cue"])
    if cue["outcome"] == "improved":
        text = "Nice improvement! The measured issue appeared less often in your follow-up movements."
        st.success(text)
        repo.workout_event(session["id"], "outcome:" + cue["id"], text)
    elif cue["outcome"] in ("pending", "not enough evidence"):
        st.caption("I'll check your next movements before judging whether this helped.")
    else:
        st.caption("Measured follow-up: " + cue["outcome"])


@st.fragment(run_every=1)
def workout_updates(repo, runtime, session):
    st.session_state["workout_update_count"] = st.session_state.get("workout_update_count", 0) + 1
    before = repo.flow(session["id"])
    try:
        flow = runtime.tick(session)
    except (ValueError, PermissionError):
        if runtime.processor:
            runtime.processor.set_counting(False)
        st.error("Workout paused: a movement could not be saved. Your completed work remains available.")
        return
    if flow and (
        flow["session_id"] != session["id"]
        or flow["phase"] in ("COMPLETED", "CANCELLED")
        or (flow["phase"] == "PAUSED" and before and before["phase"] != "PAUSED")
    ):
        st.rerun(scope="app")
    session = repo.session(session["id"])
    progress = repo.progress(session["id"])
    targets = repo.targets(session["id"])
    complete = progress["sets"]
    current = min(complete, len(targets) - 1)
    a, b, c = st.columns(3)
    a.metric("Counted reps", progress["reps"])
    b.metric(
        "Current set reps",
        "Complete"
        if complete == len(targets)
        else f"{progress['reps'] - sum(t['reps'] for t in targets[:complete])} / {targets[current]['reps']}",
    )
    c.metric("Sets completed", f"{complete} / {len(targets)}")
    st.progress(min(1.0, progress["reps"] / sum(t["reps"] for t in targets)))
    metrics = runtime.processor.get_latest_metrics() if runtime.processor else None
    visible = metrics and metrics.get("pose_detected")
    st.caption(
        "Stage: " + str(metrics.get("stage") or "Ready") if visible else "Tracking: waiting / reposition"
    )
    for col, (label, key) in zip(st.columns(3), METRICS[session["exercise"]]):
        value = metrics.get(key, "—") if visible else "—"
        col.metric(label, str(value) + ("°" if key.endswith("_angle") and value != "—" else ""))
    if flow:
        phase = flow["phase"]
        seconds = max(0, math.ceil((flow["deadline"] or time.time()) - time.time()))
        if phase.startswith("RESTING"):
            st.info(f"Rest · {seconds} seconds remaining. Repetition counting is paused.")
        elif phase == "PREPARING":
            st.info(f"Get ready · {seconds} seconds. Begin when the countdown finishes.")
        elif phase in ("PAUSED", "READY"):
            st.info(flow["reason"] or "Waiting for camera tracking. Completed work is preserved.")
        else:
            st.success(f"Set {complete + 1} · Aim for {targets[current]['reps']} repetitions.")
    if runtime.processor and runtime.processor.analysis_error():
        st.error(runtime.processor.analysis_error())
    live_coaching(repo, runtime, session)
    target_editor(repo, runtime, session, progress)
    with st.expander("Developer Diagnostics"):
        if runtime.processor:
            st.json(runtime.processor.diagnostics(), expanded=False)
        for r in [r for r in repo.timeline(10) if r["session_id"] == session["id"]]:
            st.caption(r["tool"])
            st.json(unpack(r["result_json"]), expanded=False)
        st.json([r["evidence"] for r in repo.evidence(session["id"], limit=10)], expanded=False)
