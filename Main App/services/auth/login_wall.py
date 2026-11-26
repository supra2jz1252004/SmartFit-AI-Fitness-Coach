from urllib.parse import urlparse

import streamlit as st
from services.auth.identity import GoogleIdentity
from services.config.settings import APP_DIR


def configure_auth_paths():
    """Align native OIDC with the app's file when launched from the repo root.

    Never replace an existing auth section or modify a secret on disk. Streamlit
    1.54 caches its secrets singleton, so a missing section needs one reload.
    """
    from streamlit import config

    try:
        if st.secrets.get("auth"):
            return
    except (FileNotFoundError, st.errors.StreamlitSecretNotFoundError):
        pass
    path = str(APP_DIR / ".streamlit" / "secrets.toml")
    paths = list(config.get_option("secrets.files"))
    if path not in paths and (APP_DIR / ".streamlit" / "secrets.toml").is_file():
        config.set_option("secrets.files", [path, *paths])
        st.secrets._reset()


def google_provider(auth):
    metadata = "https://accounts.google.com/.well-known/openid-configuration"
    if auth.get("server_metadata_url") == metadata:
        return "default", auth
    for key, value in auth.items():
        if hasattr(value, "get") and value.get("server_metadata_url") == metadata:
            return key, value
    return None, {}


def oidc_configured():
    try:
        auth = st.secrets.get("auth", {})
        provider, credentials = google_provider(auth)
        redirect = urlparse(str(auth.get("redirect_uri", "")))
        return (
            bool(provider)
            and bool(auth.get("cookie_secret"))
            and all(credentials.get(k) for k in ("client_id", "client_secret"))
            and redirect.scheme in ("http", "https")
            and bool(redirect.netloc)
            and redirect.path == "/oauth2callback"
        )
    except (FileNotFoundError, st.errors.StreamlitSecretNotFoundError):
        return False


def google_login():
    provider, _ = google_provider(st.secrets.get("auth", {}))
    st.login(None if provider == "default" else provider)


def render_login_wall(store):
    if getattr(st.user, "is_logged_in", False):
        try:
            identity = GoogleIdentity.from_verified_claims(st.user.to_dict(), logged_in=True)
            principal = store.resolve_identity(identity)
            if st.session_state.get("account_subject") not in (None, principal.subject):
                runtime = st.session_state.get("workout_runtime")
                if runtime:
                    runtime.close()
                st.session_state.clear()
            st.session_state.account_subject = principal.subject
            return store.for_user(principal)
        except PermissionError:
            st.error("This Google identity could not be verified. Please sign out and try again.")
            st.button("Sign out", on_click=st.logout)
            return None
    if st.session_state.get("account_subject"):
        runtime = st.session_state.get("workout_runtime")
        if runtime:
            runtime.close()
        st.session_state.clear()
    st.caption("SMARTFIT / YOUR PERSONAL TRAINING SPACE")
    st.title("Move with purpose. Improve with evidence.")
    st.write("Your workouts, your progress, and a coach that learns which cues help you.")
    ready = oidc_configured()
    st.button("Continue with Google", type="primary", disabled=not ready, on_click=google_login)
    st.caption(
        "We use your verified Google identity for your private account. Signing in does not grant access to your Gmail inbox or permission to send from your account."
    )
    if not ready:
        st.info(
            "Google sign-in is not configured on this deployment yet. The owner must complete the OAuth setup in README before accounts can be accessed."
        )
    st.caption("Camera and microphone start only when you choose. Raw camera footage is not stored.")
    return None
