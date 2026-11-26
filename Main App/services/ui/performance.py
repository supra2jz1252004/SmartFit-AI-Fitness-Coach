"""Opt-in browser presentation measurements, independent of Streamlit polling."""

from services.config.settings import APP_DIR
from streamlit.components.v2 import component

video_performance = component(
    "smartfit_video_performance",
    js=(APP_DIR / "static" / "video-performance.js").read_text(encoding="utf-8"),
)
