from zoneinfo import available_timezones

import streamlit as st
from pydantic import ValidationError
from services.models import Profile

GOALS = ["General fitness", "Building muscle", "Strength", "Endurance", "Flexibility", "Weight loss"]
EXPERIENCE = ["Beginner", "Intermediate", "Experienced"]
PREFERENCES = ["Technique", "Strength", "Mobility", "Recovery", "Nutrition", "Science"]


def profile_form(repo, first_time=False):
    current = repo.profile()
    pref = current["preferences"]
    st.subheader("Make this space yours" if first_time else "My profile")
    if first_time:
        st.write("A few details help us choose useful coaching and keep your activity dates consistent.")
    with st.form("onboarding" if first_time else "profile_edit"):
        name = st.text_input("Preferred name", value=current["display_name"] or "", max_chars=60)
        age = st.number_input("Age", min_value=13, max_value=100, value=int(pref.get("age", 18)))
        goal = st.selectbox(
            "Primary fitness goal", GOALS, index=GOALS.index(pref.get("goal", "General fitness"))
        )
        experience = st.selectbox(
            "Experience", EXPERIENCE, index=EXPERIENCE.index(pref.get("experience", "Beginner"))
        )
        zones = sorted(available_timezones())
        zone = st.selectbox("Your timezone", zones, index=zones.index(pref.get("timezone", "Asia/Calcutta")))
        minutes = st.number_input(
            "Daily movement-minute target",
            min_value=5,
            max_value=120,
            value=int(pref.get("daily_minutes", 20)),
        )
        weekly = st.number_input(
            "Weekly workout target", min_value=1, max_value=7, value=int(pref.get("weekly_sessions", 3))
        )
        preferences = st.multiselect(
            "Topics you want to see", PREFERENCES, default=pref.get("preferences", [])
        )
        st.caption(
            "SmartFit is for ages 13+. Younger members receive safe movement and healthy-habit advice, never dieting or calorie restriction. We store your profile and movement summaries, not raw camera footage."
        )
        agreed = st.checkbox(
            "I am at least 13 and agree to save these details for my private fitness account.",
            value=not first_time,
        )
        submitted = st.form_submit_button(
            "Create my training space" if first_time else "Save profile", type="primary"
        )
    if submitted:
        if not agreed:
            st.error("Please confirm the age and data notice to continue.")
            return False
        try:
            repo.save_profile(
                Profile(
                    display_name=name,
                    age=int(age),
                    goal=goal,
                    experience=experience,
                    timezone=zone,
                    daily_minutes=int(minutes),
                    weekly_sessions=int(weekly),
                    preferences=preferences,
                )
            )
        except ValidationError:
            st.error("Check your name, age and profile choices.")
            return False
        st.success("Profile saved.")
        st.rerun()
    return bool(current["onboarded_at"])
