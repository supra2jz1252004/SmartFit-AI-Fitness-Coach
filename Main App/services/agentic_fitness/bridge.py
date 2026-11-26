"""Shared generator shortcuts and durable, reviewed handoffs to existing editors."""

import copy
import json
import uuid
from datetime import date, time

import streamlit as st

from services.agentic_fitness import service
from services.agentic_fitness.generation import generate_plan
from services.agentic_fitness.proposals import persist_schedule_fields, proposal
from services.models import WorkoutPlan
from services.workout_extension.storage import normalize

AI_OPTION = "agentic"


def state(repo):
    owner = (str(repo.store.path), repo.uid, repo.principal.subject)
    current = st.session_state.get("_agentic_fitness")
    if not current or current["owner"] != owner:
        current = {"owner": owner, "selected": {}, "attempts": {}, "editors": {}, "latest": None}
        st.session_state["_agentic_fitness"] = current
    return current


def selection(repo, settings, surface, selected):
    current = state(repo)
    if not selected:
        current["selected"][surface] = False
        current.pop(surface + "_key", None)
        return None
    if not current["selected"].get(surface):
        # Mark the attempt before network I/O, including failures. Reruns never retry.
        current["selected"][surface] = True
        entry = {"key": "agentic-" + surface + ":" + str(uuid.uuid4()), "bundle": None, "error": None}
        current["attempts"][surface] = entry
        try:
            with st.spinner("Analyzing your recorded activity…"):
                entry["bundle"] = generate_plan(repo, settings)
            current["latest"] = entry["bundle"]
        except service.PlanningUnavailable as exc:
            entry["error"] = str(exc)
    return current["attempts"][surface]


def explain(entry):
    if entry["error"]:
        st.warning(entry["error"])
    elif entry["bundle"]:
        result = entry["bundle"]
        st.caption(
            "Agentic AI recommendation · "
            + (result["profile"]["goal"] or "Goal not provided")
            + " · "
            + (result["profile"]["experience"] or "Experience not provided")
        )
        st.caption(entry["bundle"]["facts"]["activity"])
        for item, reason in zip(result["plan"].items, result["explanations"]):
            if reason:
                st.caption(item.exercise + ": " + reason)


def queue_handoff(repo, key):
    row = proposal(repo, key)
    if not row or row["status"] not in ("proposed", "accepted"):
        raise PermissionError("Proposal unavailable")
    repo.select_workout(key)
    current = state(repo)
    current.pop("consumed_selection", None)
    if row["kind"] == "workout":
        st.session_state.pop("_agentic_workout_loaded", None)


def restore_handoff(repo, surface):
    """Before widgets render, consume an explicit, durable selection once."""
    current = state(repo)
    key = repo.selected_workout()
    row = proposal(repo, key)
    if not row or row["status"] not in ("proposed", "accepted"):
        return
    destination = "schedule" if row["kind"] == "schedule" else "workout"
    if destination != surface or (destination == "schedule" and row["status"] != "proposed"):
        return
    if current.get("consumed_selection") == key:
        return
    if destination == "schedule" and not json.loads(row["payload_json"]).get("agentic"):
        return
    current["consumed_selection"] = key
    current[surface + "_key"] = key
    current["selected"][surface] = True
    st.session_state["extension_source" if surface == "workout" else "schedule_mode"] = AI_OPTION


def save_workout_edits(repo, items):
    current = state(repo)
    key = current.get("workout_key")
    if not key:
        return
    row = repo.editor(key)
    plan = json.loads(row["draft_json"])
    if normalize(plan["items"]) == normalize(items):
        return
    if row["revision"] != current.get("workout_revision"):
        st.warning(
            "This plan changed in another tab. Reopen the reviewed proposal before saving further changes."
        )
        return
    try:
        updated = repo.save_editor(key, {**plan, "items": items}, row["revision"])
        current["workout_revision"] = updated["revision"]
    except ValueError:
        st.caption(
            "These targets remain in this workout. Saved assistant plans support up to 10 sets and 30 reps per set."
        )


class MemoryEditor:
    """The same editor protocol, with session-only draft/approval storage."""

    def __init__(self, rows):
        self.rows = rows

    def editor(self, key, initial=None, original=None, source_id=None):
        if key not in self.rows:
            if initial is None:
                raise PermissionError("Draft unavailable in this session")
            plan = WorkoutPlan.model_validate(initial)
            self.rows[key] = {
                "draft_json": plan.model_dump_json(),
                "revision": 0,
                "original_json": WorkoutPlan.model_validate(original).model_dump_json() if original else None,
                "approved_json": None,
            }
        return self.rows[key].copy()

    def save_editor(self, key, plan, revision, approve=False):
        row = self.editor(key)
        if row["revision"] != revision:
            raise ValueError("Draft changed; use the current controls")
        row.update(draft_json=WorkoutPlan.model_validate(plan).model_dump_json(), revision=revision + 1)
        row["approved_json"] = row["draft_json"] if approve else None
        self.rows[key] = row
        return row.copy()

    def reset_editor(self, key, revision):
        row = self.editor(key)
        return self.save_editor(key, json.loads(row["original_json"] or row["draft_json"]), revision)

    def proposals(self):
        return []


def schedule_editor(repo, settings, initial):
    current = state(repo)
    if key := current.get("schedule_key"):
        row = proposal(repo, key)
        if row and row["status"] == "proposed":
            editor = repo.editor(key)
            fields = json.loads(row["payload_json"]).get("schedule_fields", {})
            for name, value in fields.items():
                if key + ":" + name not in st.session_state:
                    if name == "date" and value:
                        value = date.fromisoformat(value)
                    if name == "time" and value:
                        value = time.fromisoformat(value)
                    st.session_state[key + ":" + name] = value
            st.caption("Review your assistant's draft. Nothing is scheduled until you confirm below.")
            return (
                repo,
                key,
                json.loads(editor["draft_json"]),
                json.loads(editor["original_json"]) if editor["original_json"] else None,
            )
        current.pop("schedule_key", None)
    entry = selection(repo, settings, "schedule", True)
    previous = current.get("schedule_previous", {})
    model_plan = entry["bundle"]["plan"].model_dump() if entry["bundle"] else None
    initial = model_plan or previous.get("plan") or initial
    key = entry["key"]
    # Seed date/time/reminder controls once. Current values always take priority.
    for name, value in previous.get("fields", {}).items():
        if key + ":" + name not in st.session_state:
            st.session_state[key + ":" + name] = value
    explain(entry)
    return MemoryEditor(current["editors"]), key, initial, model_plan


def remember_schedule(repo, plan, **fields):
    state(repo)["schedule_previous"] = {"plan": plan.model_dump(), "fields": fields}
    if key := state(repo).get("schedule_key"):
        persist_schedule_fields(repo, key, fields)


def workout_selection(repo, settings):
    current = state(repo)
    if key := current.get("workout_key"):
        row = repo.editor(key)
        if st.session_state.get("_agentic_workout_loaded") != key:
            st.session_state.extension_items = normalize(json.loads(row["draft_json"])["items"])
            st.session_state.extension_edit_version = st.session_state.get("extension_edit_version", 0) + 1
            st.session_state._agentic_workout_loaded = key
            st.session_state.extension_loaded = AI_OPTION
            st.session_state.extension_schedule_revision = None
            current["workout_revision"] = row["revision"]
        st.caption("Your reviewed assistant plan. Edit any target before Start Workout.")
        return copy.deepcopy(st.session_state.extension_items)
    entry = selection(repo, settings, "workout", True)
    if st.session_state.get("_agentic_workout_loaded") != entry["key"]:
        if entry["bundle"]:
            plan = entry["bundle"]["plan"]
            st.session_state.extension_items = normalize([i.model_dump() for i in plan.items])
        elif "extension_items" not in st.session_state:
            st.session_state.extension_items = normalize(
                [{"exercise": "Squats", "sets": 3, "reps": 10, "rest_seconds": 60}]
            )
        st.session_state.extension_edit_version = st.session_state.get("extension_edit_version", 0) + 1
        st.session_state._agentic_workout_loaded = entry["key"]
        st.session_state.extension_loaded = AI_OPTION
        st.session_state.extension_schedule_revision = None
    explain(entry)
    # The existing Start Workout callback receives these edited items as an
    # ordinary manual configuration; the AI cannot invoke the callback.
    return copy.deepcopy(st.session_state.extension_items)
