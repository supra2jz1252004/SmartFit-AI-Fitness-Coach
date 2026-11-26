"""One durable, account-scoped editor shared by Workout and Schedule."""

import json

import streamlit as st
from services.models import WorkoutItem, WorkoutPlan
from services.tracking.rep_engine import EXERCISES

LABELS = {
    "Squats": "Squats",
    "Push-ups": "Push-ups",
    "Biceps Curls (Dumbbell)": "Dumbbell Biceps Curls",
    "Shoulder Press": "Shoulder Presses",
    "Lunges": "Lunges",
}
INSTRUCTIONS = {
    "Squats": "Keep your full body in view. Begin standing, lower with control, then return to standing.",
    "Push-ups": "Use a side view with shoulders, hips and ankles visible. Lower and extend your arms with control.",
    "Biceps Curls (Dumbbell)": "Keep your elbows beside your torso. Curl and lower the dumbbells without swinging.",
    "Shoulder Press": "Start with bent elbows. Press through a comfortable range and return with control.",
    "Lunges": "Keep both legs in frame. Step into a controlled lunge and return to your starting position.",
}


def summary(items):
    return " · ".join(
        f"{LABELS[i.exercise]}: {i.sets} sets ({', '.join(map(str, i.targets))} reps), {i.rest_seconds}s rest"
        for i in (WorkoutItem.model_validate(raw) for raw in items)
    )


def change_plan(repo, key, revision, action, index=None, field=None, widget_key=None):
    try:
        row = repo.editor(key)
        plan = json.loads(row["draft_json"])
        if action == "field":
            value = st.session_state[widget_key]
            if index is None:
                plan["title"] = value.strip() or "My workout"
            else:
                item = WorkoutItem.model_validate(plan["items"][index])
                raw = item.model_dump()
                targets = item.targets
                if field == "sets":
                    targets = targets[:value] + [item.reps] * max(0, value - item.sets)
                elif field == "reps":
                    targets = [value] * item.sets
                elif isinstance(field, int):
                    targets[field] = value
                if not isinstance(field, int):
                    raw[field] = value
                raw["set_reps"] = targets
                plan["items"][index] = raw
        elif action in ("up", "down"):
            target = index + (-1 if action == "up" else 1)
            plan["items"][index], plan["items"][target] = plan["items"][target], plan["items"][index]
        elif action == "remove":
            plan["items"].pop(index)
        elif action == "add":
            exercise = st.session_state.get("add_exercise_" + key, EXERCISES[0])
            plan["items"].append(WorkoutItem(exercise=exercise).model_dump())
        elif action == "reset":
            repo.reset_editor(key, revision)
            return
        pending = next(
            (p for p in repo.proposals() if key == "proposal:" + p["id"] and p["kind"] == "workout"), None
        )
        if action == "approve" and pending:
            repo.approve_workout_proposal(pending["id"], revision)
        else:
            repo.save_editor(key, plan, revision, approve=action == "approve")
        st.session_state["plan_notice_" + key] = (
            "Workout plan saved." if action == "approve" else "Draft saved."
        )
    except (ValueError, PermissionError) as exc:
        st.session_state["plan_notice_" + key] = str(exc)


def plan_editor(repo, key, initial, *, original=None, source_id=None, transient=False):
    row = repo.editor(key, initial, original, source_id)
    plan = WorkoutPlan.model_validate_json(row["draft_json"])
    prefix = f"editor_{key}_{row['revision']}"
    base = (repo, key, row["revision"])
    st.text_input(
        "Workout name",
        value=plan.title,
        max_chars=80,
        key=prefix + "title",
        on_change=change_plan,
        args=(*base, "field", None, "title", prefix + "title"),
    )
    for index, item in enumerate(plan.items):
        with st.container(border=True):
            st.markdown(f"**{index + 1:02d} / {LABELS[item.exercise]}**")
            widget = f"{prefix}_{index}_exercise"
            st.selectbox(
                "Choose your exercise",
                EXERCISES,
                index=EXERCISES.index(item.exercise),
                format_func=LABELS.get,
                key=widget,
                on_change=change_plan,
                args=(*base, "field", index, "exercise", widget),
            )
            st.caption(INSTRUCTIONS[item.exercise])
            cols = st.columns(3)
            for col, label, field, low, high, step in zip(
                cols,
                ("Sets", "Reps per set", "Rest seconds"),
                ("sets", "reps", "rest_seconds"),
                (1, 1, 15),
                (10, 30, 300),
                (1, 1, 5),
            ):
                widget = f"{prefix}_{index}_{field}"
                col.number_input(
                    label,
                    low,
                    high,
                    value=getattr(item, field),
                    step=step,
                    key=widget,
                    on_change=change_plan,
                    args=(*base, "field", index, field, widget),
                )
            with st.expander("Customize individual set targets"):
                st.caption("Changing Reps per set above applies to every set in this exercise.")
                for n, target in enumerate(item.targets):
                    widget = f"{prefix}_{index}_set_{n}"
                    st.number_input(
                        f"Set {n + 1} reps",
                        1,
                        30,
                        value=target,
                        key=widget,
                        on_change=change_plan,
                        args=(*base, "field", index, n, widget),
                    )
            a, b, c = st.columns(3)
            a.button(
                "Move up",
                key=f"{prefix}_{index}_up",
                disabled=index == 0,
                on_click=change_plan,
                args=(*base, "up", index),
            )
            b.button(
                "Move down",
                key=f"{prefix}_{index}_down",
                disabled=index == len(plan.items) - 1,
                on_click=change_plan,
                args=(*base, "down", index),
            )
            c.button(
                "Remove exercise",
                key=f"{prefix}_{index}_remove",
                disabled=len(plan.items) == 1,
                on_click=change_plan,
                args=(*base, "remove", index),
            )
    st.selectbox(
        "Exercise to add",
        EXERCISES,
        format_func=LABELS.get,
        key="add_exercise_" + key,
        help="You can add the same exercise more than once. Each entry keeps its own targets.",
    )
    st.button(
        "Add exercise",
        key=prefix + "add",
        disabled=len(plan.items) >= 5,
        on_click=change_plan,
        args=(*base, "add"),
    )
    if row["original_json"]:
        with st.expander("Original AI recommendation"):
            st.write(summary(json.loads(row["original_json"])["items"]))
        st.button(
            "Reset to AI Recommendation", key=prefix + "reset", on_click=change_plan, args=(*base, "reset")
        )
    st.caption(
        "AI draft changes stay in this session. Confirm and save schedule saves the edited targets to your account."
        if transient
        else "Draft changes save automatically to your account. Save Workout Plan approves these targets."
    )
    st.button("Save Workout Plan", key=prefix + "save", on_click=change_plan, args=(*base, "approve"))
    if notice := st.session_state.get("plan_notice_" + key):
        st.caption(notice)
    return row, plan
