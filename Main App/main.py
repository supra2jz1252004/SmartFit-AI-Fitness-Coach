import streamlit as st
from services.auth.login_wall import configure_auth_paths, render_login_wall
from services.coaching.runtime import Runtime
from services.config.settings import APP_DIR, TITLE, Settings
from services.messaging.mail import deliver_pending
from services.original_workout.page import detach_workout, render_workout
from services.persistence.store import Store
from services.ui.chat import remember_guest_action, render_chat
from services.ui.dashboard import render_dashboard
from services.ui.profile import profile_form
from services.ui.schedule import render_schedule
from services.ui.settings_page import logout, render_settings


@st.cache_resource
def database(path):
    store = Store(path)
    store.migrate()
    return store


def appearance():
    light = st.session_state.get("appearance") == "Light"
    colors = (
        ("#f2f7f5", "#ffffff", "#19352e", "#cfded8", "#526b62")
        if light
        else ("#08131d", "#112330", "#ecf4f7", "#28414b", "#a6c2bc")
    )
    variables = ";".join(
        f"--sf-{key}:{value}" for key, value in zip(("bg", "panel", "text", "border", "muted"), colors)
    )
    st.markdown(
        "<style>:root{"
        + variables
        + "}"
        + (APP_DIR / "static" / "app.css").read_text(encoding="utf-8")
        + "</style>",
        unsafe_allow_html=True,
    )


def background_notice(repo, runtime):
    # Delivery remains durable; routine pages do not repeat service warnings.
    runtime.result("welcome")


def main():
    st.session_state["app_render_count"] = st.session_state.get("app_render_count", 0) + 1
    st.set_page_config(
        page_title=TITLE,
        page_icon=str(APP_DIR / "static" / "smartfit-logo.png"),
        layout="wide",
        initial_sidebar_state="expanded",
    )
    configure_auth_paths()
    if st.session_state.get("navigation") != "Workout":
        appearance()
    try:
        settings = Settings.load()
        store = database(settings.db_path)
    except (ValueError, OSError):
        st.error(
            "Server configuration could not be loaded. Check the documented environment and database settings."
        )
        return
    remember_guest_action()
    repo = render_login_wall(store)
    if repo is None:
        return
    if not repo.profile()["onboarded_at"]:
        st.title("Welcome to SmartFit")
        st.caption("Tell us what you want to work toward. You can change these choices later.")
        profile_form(repo, first_time=True)
        if st.button("Log out of Google"):
            st.logout()
        return
    if "workout_runtime" not in st.session_state:
        st.session_state.workout_runtime = Runtime(repo, settings)
    runtime = st.session_state.workout_runtime
    if not st.session_state.get("welcome_attempted"):
        runtime.submit("welcome", deliver_pending, repo, settings)
        st.session_state.welcome_attempted = True
    with st.sidebar:
        st.image(str(APP_DIR / "static" / "smartfit-logo.png"), width=96)
        st.markdown("## SmartFit")
        st.caption("YOUR PERSONAL FITNESS COACH")
        st.write(repo.profile()["display_name"])
        if st.session_state.get("navigation") == "Agentic AI":
            st.session_state.navigation = "Dashboard / Profile"
        page = st.radio(
            "Navigate",
            [
                "Dashboard / Profile",
                "Workout",
                "My Plan / Schedule",
                "Suggestions",
                "Settings / Logout",
            ],
            label_visibility="collapsed",
            key="navigation",
        )
        st.divider()
        active = repo.active_session()
        if active and page != "Workout":
            st.caption("Active workout: " + active["exercise"])
        st.caption("Verified Google account · private workout history")
        if st.button("Log out", key="sidebar_logout"):
            detach_workout(repo)
            logout(repo, runtime)
    if page != "Workout":
        detach_workout(repo)
    background_notice(repo, runtime)
    # Mount the independent assistant before the original quarter-second rerun.
    if page == "Workout":
        render_chat(repo, runtime)
    # Route-scoped mounting releases browser capture when leaving Workout.
    with st.container():
        if page == "Dashboard / Profile":
            render_dashboard(repo)
        elif page == "Workout":
            render_workout(repo, settings)
        elif page == "My Plan / Schedule":
            render_schedule(repo, settings)
        elif page == "Suggestions":
            from services.ui.suggestions import render_suggestions

            render_suggestions(repo, runtime)
        else:
            render_settings(repo, runtime)
    if page != "Workout":
        render_chat(repo, runtime)


if __name__ == "__main__":
    main()
