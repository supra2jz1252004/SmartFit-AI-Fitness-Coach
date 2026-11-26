
import json

import streamlit as st
from services.config.settings import SENDER
from services.ui.profile import profile_form


def logout(repo, runtime):
    active = repo.active_session()
    if active:
        runtime.finish(active)
    runtime.close()
    st.session_state.clear()
    st.logout()


def render_settings(repo, runtime):
    st.title("Settings / Logout")
    st.write("Signed in as", repo.profile()["verified_email"])

    with st.expander("Profile and personal preferences"):
        profile_form(repo)

    st.subheader("Appearance")
    st.selectbox("App appearance", ["Dark", "Light"], key="appearance")

    st.subheader("Privacy and storage")
    st.write(
        "Camera frames are processed in memory on the app server and are not recorded. We save profile choices, movement summaries, coaching decisions, chat, schedules and email status for your account. Browser speech recognition may use your browser vendor’s service. Optional Groq requests contain chat and scoped coaching summaries, not raw video or your Google credentials."
    )

    st.caption(
        "Your account data stays until you delete it. Chat is limited to the most recent 100 messages. Anonymous chat expires after 30 minutes. Deployment backups follow the operator’s retention policy; deleting the live account does not erase an offline backup immediately."
    )

    st.download_button(
        "Export my account data",
        json.dumps(repo.export(), indent=2, default=str),
        file_name="smartfit-my-data.json",
        mime="application/json",
    )

    st.subheader("Account and email service status")
    st.write("Welcome email status:", repo.profile()["welcome_email_status"])

    st.caption(
        "Outgoing mail: SmartFit <"
        + SENDER
        + ">. Missing configuration never prevents training."
    )

    with st.expander("Email delivery details"):
        with repo.connection() as c:
            rows = [
                dict(r)
                for r in c.execute(
                    "SELECT kind,status,attempts,error_code,sent_at,updated_at FROM outbox WHERE user_id=? ORDER BY updated_at DESC LIMIT 20",
                    (repo.uid,),
                )
            ]

        if rows:
            st.dataframe(rows, hide_index=True, width="stretch")
        else:
            st.caption("No delivery records.")

    if st.button("Log out"):
        logout(repo, runtime)

    with st.expander("Delete my SmartFit account data"):
        st.warning(
            "This permanently deletes this account’s local profile, workouts, plans, chat and coaching memory. It does not delete your Google account. Signing in again creates an empty SmartFit account."
        )

        confirmation = st.text_input(
            "Type DELETE to confirm",
            key="delete_confirmation",
        )

        busy = any(
            not f.done()
            for f in runtime.tasks.values()
        )

        if busy:
            st.caption(
                "Wait for current background operations to finish before deleting."
            )

        if st.button(
            "Permanently delete my data",
            disabled=confirmation != "DELETE" or busy,
        ):
            runtime.close()
            repo.delete_account()
            st.session_state.clear()
            st.logout()
