from pathlib import Path

import streamlit as st
import streamlit.components.v1 as components

_voice = components.declare_component("smartfit_voice", path=str(Path(__file__).parent / "voice_component"))
_workout_voice = components.declare_component(
    "smartfit_workout_voice", path=str(Path(__file__).parent / "workout_voice")
)


@st.fragment(run_every=1)
def workout_audio(repo, runtime):
    session = repo.active_session()
    session_id = session["id"] if session else runtime.last_finished
    if not session_id:
        with repo.connection() as c:
            row = c.execute(
                "SELECT session_id FROM workout_flow WHERE user_id=? ORDER BY rowid DESC LIMIT 1", (repo.uid,)
            ).fetchone()
            session_id = row[0] if row else None
    events = repo.workout_events(session_id) if session_id else []
    ack = _workout_voice(
        account=str(repo.uid), events=events, key="workout_speech_" + str(repo.uid), default=None
    )
    if session_id and isinstance(ack, dict) and isinstance(ack.get("ids"), list):
        repo.acknowledge_workout_events(session_id, [i for i in ack["ids"] if type(i) is int])
    if events:
        st.caption(events[-1]["text"])
        with st.expander("Audio fallback"):
            server_audio_fallback(runtime, events[-1]["text"], str(events[-1]["id"]), "workout")


def voice_input(key, text="", event_id="", speak=False):
    return _voice(text=text, event_id=event_id, speak=speak, instance_key=key, key=key, default=None)


def server_audio_fallback(runtime, text, event_id, key):
    """Optional original gTTS path, executed off the camera/UI thread."""
    import streamlit as st
    from services.coaching.tts import TextToSpeech

    task = "audio_" + key
    result_key = task + "_result"
    if st.button("Generate audio fallback", key=task, disabled=task in runtime.tasks or not text):
        runtime.submit(task, TextToSpeech().speak, text)
    if task in runtime.tasks and key == "coach":
        st.caption(
            "Audio is being prepared in the background. Use Refresh text history and decisions to retrieve it."
        )
    result = runtime.result(task)
    if result:
        if result["ok"]:
            st.session_state[result_key] = (event_id, result["value"])
        else:
            st.caption("Audio service unavailable. Captions and browser speech remain available.")
    saved = st.session_state.get(result_key)
    if saved and saved[0] == event_id:
        st.audio(saved[1], format="audio/mp3", autoplay=False)
    st.caption(
        "Optional fallback sends the displayed text to Google’s speech service. Audio stays in memory; use the player to start or stop it."
    )
