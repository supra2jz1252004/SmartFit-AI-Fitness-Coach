"""Session-cached fitness insights; all analysis is read-only."""

import streamlit as st
from services.agentic_fitness import service
from services.agentic_fitness.bridge import state
from services.agentic_fitness.observation import observe


def render_agentic_insights(repo, settings):
    st.title("Agentic AI — Your Personal Fitness Coach")
    st.caption("Personalized training insights based on your fitness goals, workout history and progress.")
    current = state(repo)
    if st.button("Analyze My Progress", type="primary"):
        try:
            with st.spinner("Analyzing your recorded activity…"):
                current["latest"] = service.analyze(repo, settings, previous=current["latest"])
            current.pop("analysis_error", None)
        except service.PlanningUnavailable as exc:
            current["analysis_error"] = str(exc)
    if current.get("analysis_error"):
        st.warning(current["analysis_error"])
    bundle = current["latest"]
    data = bundle or observe(repo)
    profile, summary = data["profile"], data["summary"]
    st.subheader("Fitness Profile")
    a, b = st.columns(2)
    a.metric("Fitness objective", profile.get("goal") or "Not provided")
    b.metric("Experience level", profile.get("experience") or "Not provided")
    st.caption(
        f"{summary['completed_workouts']} completed workouts · {summary['sets']} recorded sets · {summary['reps']} reps in the last 28 days"
    )
    for label, key in (
        ("Preferred sessions per week", "weekly_sessions"),
        ("Minutes available per session", "daily_minutes"),
        ("Timezone", "timezone"),
    ):
        if profile.get(key) is not None:
            st.write(f"{label}: {profile[key]}")
    if profile.get("preferences"):
        st.write("Interests: " + ", ".join(profile["preferences"]))
    st.subheader("Workout History Analysis")
    if bundle:
        # Historical totals come from observations, not a model's paraphrase:
        # preferred session minutes must never become invented measured duration.
        st.caption(
            "Analysis from "
            + data["observed_at"][:16].replace("T", " ")
            + " UTC. Analyze again to include new activity."
        )
    for key, text in data["facts"].items():
        if key != "profile" and not key.startswith("form:") and key != "evaluation":
            st.write(text)
    for limitation in data["limitations"]:
        st.caption(limitation)
    st.subheader("Areas for Improvement")
    if not bundle:
        st.info(
            "Choose Analyze My Progress for personalized recommendations. Your workout and schedule remain under your control."
        )
        return
    result = bundle["recommendation"]
    for advice in result.advice:
        st.markdown("**" + service.CATEGORIES[advice.category] + "**")
        st.write(advice.improvement + " " + advice.reason)
        st.write("Next step: " + advice.next_step)
        st.caption("Based on " + advice.basis + ".")
        if advice.basis == "recorded history":
            for ref in advice.evidence:
                st.caption(data["facts"][ref])
    st.subheader("Recommended Next Steps")
    by_category = {a.category: a for a in result.advice}
    for number, category in enumerate(result.next_steps, 1):
        advice = by_category[category]
        st.write(f"{number}. {advice.next_step}")
        st.caption(advice.reason + " · " + advice.basis)
    st.subheader("Agentic AI Analysis")
    st.caption("Observe → Reason → Recommend → Your approval → Evaluate")
    st.write(data["evaluation"])
    for limitation in result.limitations:
        st.caption(limitation)
    st.caption(
        "Use Agentic AI workout in Workout, or Let Agentic AI plan my workout in My Plan / Schedule, to review an editable plan."
    )
