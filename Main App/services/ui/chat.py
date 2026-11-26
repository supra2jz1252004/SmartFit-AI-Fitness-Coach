"""A stable, fragment-scoped floating assistant; browser events carry no identity."""

import hashlib
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import streamlit as st
from pydantic import Field
from services.agentic_fitness.bridge import queue_handoff
from services.coaching.agent import CoachAgent
from services.coaching.assistant_policy import HANDOFFS
from services.models import Plan, StrictModel, WorkoutPlan
from services.persistence.store import packed, unpack
from services.ui.plan_editor import summary
from streamlit.components.v2 import component

ASSETS = Path(__file__).resolve().parents[3] / "LandingPage"
_page = (ASSETS / "index.html").read_text(encoding="utf-8")
_markup = _page[_page.index('<button id="sf-chat-toggle"') : _page.index('<script src="config.js"')]
# Authenticated markup must not flash a guest prompt before JS initializes.
_guest_start = _markup.index('<p id="sf-guest"')
_guest_end = _markup.index("</p>", _guest_start) + 4
_markup = _markup[:_guest_start] + '<p id="sf-guest" hidden></p>' + _markup[_guest_end:]
_script = (
    (ASSETS / "chat-widget.js").read_text(encoding="utf-8")
    + """
export default function({parentElement, data, setTriggerValue}) {
  const widget = window.SmartFitChat(parentElement, {...data,
    send: action => setTriggerValue('action', action),
    poll: () => setTriggerValue('poll', crypto.randomUUID())});
  // Only a real unmount should dispose the persistent browser controller.
  return () => setTimeout(() => {
    const host = parentElement.host || parentElement;
    if (!host.isConnected) widget.destroy();
  }, 0);
}
"""
)
chat_component = component(
    "smartfit_unified_chat",
    html=_markup,
    css=(ASSETS / "chat.css").read_text(encoding="utf-8"),
    js=_script,
)

_handoff_script = """export default function({data}) {
      if (['schedule','progress','workout'].includes(data.action)) {
        try { sessionStorage.setItem('smartfit-guest-action', JSON.stringify({action:data.action, at:Date.now()})); } catch {}
      }
    }"""
handoff_component = component("smartfit_guest_action", js=_handoff_script)


def remember_guest_action():
    """Store only a generic same-tab intent across Google's redirect, not chat."""
    action = st.query_params.get("smartfit_action", "")
    handoff_component(
        key="smartfit_guest_action", data={"action": action if action in HANDOFFS else ""}, height=0
    )


class ChatAction(StrictModel):
    type: str = Field(pattern="^(message|clear|confirm|reject|edit)$")
    id: uuid.UUID
    message: str = Field(default="", max_length=2000)
    proposal_id: str = Field(default="", max_length=64)
    revision: str = Field(default="", max_length=64)


def revision(proposal):
    return hashlib.sha256(proposal["payload_json"].encode()).hexdigest()


def reviewed_proposal(repo, row):
    editor = next((e for e in repo.saved_workouts() if e["editor_key"] == "proposal:" + row["id"]), None)
    if not editor:
        return row
    payload = unpack(row["payload_json"])
    payload.update(unpack(editor["draft_json"]))
    return row | {"payload_json": packed(payload), "editor_revision": editor["revision"]}


def draft_cards(repo):
    cards = []
    for row in repo.proposals():
        if row["kind"] not in ("schedule", "workout"):
            continue
        if row["kind"] == "workout":
            original = unpack(row["payload_json"])
            plan = {
                "title": original.get("title", "Coach workout"),
                "items": original.get("items") or [original["item"]],
            }
            repo.editor("proposal:" + row["id"], plan, original=plan, source_id=row["id"])
        row = reviewed_proposal(repo, row)
        data = unpack(row["payload_json"])
        if row["kind"] == "schedule" and data.get("agentic"):
            fields = data.get("schedule_fields", {})
            cards.append(
                {
                    "id": row["id"],
                    "kind": "schedule",
                    "revision": revision(row),
                    "title": data["title"],
                    "review_schedule": True,
                    "summary": summary(data["items"])
                    + "\n"
                    + (fields.get("date") or "Choose a date")
                    + " · "
                    + (fields.get("time") or "Choose a time")
                    + " · "
                    + str(fields.get("zone", ""))
                    + "\nReview and edit in My Plan / Schedule. Nothing has been scheduled yet.",
                }
            )
            continue
        if row["kind"] == "workout":
            plan = WorkoutPlan.model_validate(
                {k: v for k, v in data.items() if k in WorkoutPlan.model_fields}
            )
            cards.append(
                {
                    "id": row["id"],
                    "kind": "workout",
                    "revision": revision(row),
                    "title": plan.title,
                    "summary": summary(data["items"])
                    + "\n"
                    + data.get("reason", "Review and approve your targets."),
                    "edit": False,
                }
            )
            continue
        plan = Plan.model_validate({k: v for k, v in data.items() if k in Plan.model_fields})
        when = datetime.fromisoformat(data["starts_at"]).astimezone(ZoneInfo(plan.timezone))
        routine = summary([i.model_dump() for i in plan.items])
        cards.append(
            {
                "id": row["id"],
                "revision": revision(row),
                "title": plan.title,
                "edit": bool(data.get("edit_id")),
                "summary": when.strftime("%a %d %b %Y, %H:%M")
                + " · "
                + plan.timezone
                + "\n"
                + routine
                + "\n"
                + plan.reason
                + "\nNo email reminder. Edit details or opt in from My Plan / Schedule before confirming.",
            }
        )
    return cards


def handle_action(repo, runtime, raw):
    """Explicit UI actions only; deliberately absent from the LLM tool registry."""
    action = ChatAction.model_validate(raw)
    if action.type == "message":
        if not action.message.strip():
            raise ValueError("Please enter a message")
        if not runtime.submit(
            "chat", CoachAgent(repo, runtime.settings).chat, action.message, str(action.id)
        ):
            return "A reply is still being prepared. Please wait."
        return "SmartFit is using your coaching tools…"
    if action.type == "clear":
        if "chat" in runtime.tasks:
            return "Wait for the current reply before clearing."
        repo.clear_chat()
        return "Your chat history is cleared. Workouts, coaching memory and schedule drafts are retained."
    row = next(
        (
            p
            for p in repo.proposals()
            if p["id"] == action.proposal_id and p["kind"] in ("schedule", "workout")
        ),
        None,
    )
    if not row:
        return "This draft was already handled or is unavailable. Check your schedule."
    if action.type == "reject":
        repo.reject_proposal(row["id"])
        return "Draft discarded. Your saved calendar is unchanged."
    if action.type == "edit" and row["kind"] == "workout":
        queue_handoff(repo, "proposal:" + row["id"])
        return "Open Workout to edit this proposal. Start Workout uses your reviewed targets."
    row = reviewed_proposal(repo, row)
    if action.revision != revision(row):
        raise ValueError("The draft changed. Review its latest details before confirming.")
    data = unpack(row["payload_json"])
    if row["kind"] == "schedule" and data.get("agentic"):
        queue_handoff(repo, "proposal:" + row["id"])
        return "Open My Plan / Schedule to review the exercises, date, time and optional reminder. Confirm and save schedule is still required."
    if row["kind"] == "workout":
        repo.approve_workout_proposal(row["id"], row["editor_revision"])
        queue_handoff(repo, "proposal:" + row["id"])
        repo.add_chat(
            "assistant",
            "Workout approved: " + data["title"] + ". Open Workout to edit or start your confirmed plan.",
        )
        return "Workout saved. Open Workout when you are ready to start."
    plan = Plan.model_validate({k: v for k, v in data.items() if k in Plan.model_fields})
    # Only the immutable server-held preview is committed. Browser text is never a plan.
    repo.confirm_schedule(row["id"], repo.confirmation(row["id"]), plan, edit_id=data.get("edit_id"))
    repo.add_chat(
        "assistant",
        "Schedule "
        + ("updated" if data.get("edit_id") else "saved")
        + ": "
        + plan.title
        + ". You explicitly confirmed the reviewed draft. See My Plan / Schedule for your calendar.",
    )
    return "Schedule saved to your account."


@st.fragment
def render_chat(repo, runtime, expanded=False):
    st.session_state["chat_render_count"] = st.session_state.get("chat_render_count", 0) + 1
    result = runtime.result("chat")
    if result:
        st.session_state.chat_notice = "Reply ready." if result["ok"] else result["error"]
    # A whitelisted action only prefills an editable request, never imports history.
    intent = st.query_params.get("smartfit_action", "")
    offered = st.session_state.get("chat_intent_offered")
    handoff = HANDOFFS.get(intent, "") if offered != intent else ""
    if handoff:
        st.session_state.chat_intent_offered = intent
    state = chat_component(
        key="smartfit_chat",
        data={
            "authenticated": True,
            "uiKey": runtime.owner,
            "messages": repo.chat(),
            "drafts": draft_cards(repo),
            "busy": "chat" in runtime.tasks,
            "ack": st.session_state.get("chat_last_event"),
            "mode": "Personal AI coach" if runtime.settings.groq_key else "Personal coach · guided mode",
            "expanded": False,
            "status": st.session_state.get(
                "chat_notice",
                "Voice is optional. Review a transcript before sending. Browser speech may use an external service.",
            ),
            "intent": handoff,
            "handoffs": HANDOFFS,
        },
        on_action_change=lambda: None,
        on_poll_change=lambda: None,
    )
    action = state.get("action")
    if action:
        # Trigger values reset automatically; retain recent event IDs for delayed duplicate deliveries.
        handled = st.session_state.setdefault("chat_ui_events", [])
        event_id = action.get("id") if isinstance(action, dict) else None
        if event_id not in handled:
            try:
                st.session_state.chat_notice = handle_action(repo, runtime, action)
            except (ValueError, PermissionError):
                st.session_state.chat_notice = "The request could not be accepted. Review the current draft, future date and account access."
            st.session_state.chat_last_event = event_id
            handled.append(event_id)
            del handled[:-100]
            if action.get("type") in ("confirm", "edit", "reject"):
                # Show newly approved/selected targets immediately in Workout.
                st.rerun(scope="app")
