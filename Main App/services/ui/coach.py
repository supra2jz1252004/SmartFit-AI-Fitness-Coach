import uuid

import streamlit as st
from services.coaching.agent import CoachAgent
from services.persistence.store import unpack
from services.ui.voice import server_audio_fallback


def render_coach(repo, runtime):
    st.subheader("Agentic AI coaching")
    st.caption(
        "Personal tools, saved memory and measured correction outcomes. Schedules remain drafts until you confirm them."
    )
    if not runtime.settings.groq_key:
        st.info(
            "Rule-based mode: progress lookup and workout proposals work. Configure Groq to enable open-ended conversation and model-selected tools."
        )
    st.caption("Your floating assistant and this panel share the same account history and coaching tools.")
    # Accessible text-only fallback also works when custom JavaScript is unavailable.
    with st.expander("Text-only chat and audio fallback"):
        history = repo.chat()
        for row in history[-20:]:
            with st.chat_message(row["role"]):
                st.write(row["content"])
        with st.form("coach_send", clear_on_submit=True):
            message = st.text_area(
                "Message or reviewed voice transcript", max_chars=2000, key="coach_draft", height=90
            )
            submit = st.form_submit_button("Send to coach", disabled="chat" in runtime.tasks)
        if submit and message.strip():
            runtime.submit("chat", CoachAgent(repo, runtime.settings).chat, message, str(uuid.uuid4()))
        if "chat" in runtime.tasks:
            st.caption("Coach is using your tools…")
        if st.button("Refresh text history and decisions"):
            st.rerun()
        if st.button("Clear chat history", disabled="chat" in runtime.tasks):
            repo.clear_chat()
        last = next((r for r in reversed(history) if r["role"] == "assistant"), {})
        server_audio_fallback(runtime, last.get("content", ""), last.get("event_id", ""), "coach")
    st.subheader("Correction memory")
    for row in repo.interventions()[:8]:
        with st.expander(row["exercise"] + " · " + row["issue"].replace("_", " ") + " · " + row["outcome"]):
            st.write(row["cue"])
            if row["outcome_json"]:
                st.json(unpack(row["outcome_json"]))
            st.caption(
                "Effectiveness uses later observable attempts after the cue was displayed. It does not prove that the cue caused the change."
            )
            feedback = st.selectbox(
                "Your feedback",
                ["Choose…", "Helpful", "Not helpful", "Uncomfortable"],
                key="feedback_" + row["id"],
            )
            if st.button(
                "Save cue feedback", key="save_feedback_" + row["id"], disabled=feedback == "Choose…"
            ):
                repo.feedback(row["id"], feedback)
                st.success("Feedback saved for future cue selection.")
    st.subheader("Agent decisions / Why this suggestion?")
    timeline = repo.timeline(30)
    if not timeline:
        st.caption("Your first coached workout or tool request will create a decision here.")
    for row in timeline:
        with st.expander(row["created_at"] + " · " + row["source"] + " · " + row["tool"]):
            st.write(row["reason"])
            st.json({"observation": unpack(row["observation_json"]), "result": unpack(row["result_json"])})
