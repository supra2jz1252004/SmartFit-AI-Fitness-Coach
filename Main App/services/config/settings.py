"""Server-only configuration shared by Streamlit, the public API and worker."""

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

APP_DIR = Path(__file__).resolve().parents[2]
TITLE = "SmartFit: Agentic AI-Powered Personal Fitness Coach"
SENDER = "supratimdas1252004@gmail.com"


def read_config():
    load_dotenv(APP_DIR / ".env", override=False)
    local = APP_DIR / ".streamlit" / "secrets.toml"
    values = {}
    if local.is_file():
        with local.open("rb") as handle:
            values.update(tomllib.load(handle).get("smartfit", {}))
    values.update(os.environ)
    return values


@dataclass(frozen=True)
class Settings:
    db_path: str = str(APP_DIR / "data.db")
    app_url: str = "http://localhost:8501"
    cors_origins: tuple[str, ...] = ("http://localhost:8000", "http://127.0.0.1:8000")
    groq_key: str = field(default="", repr=False)
    groq_model: str = "openai/gpt-oss-120b"
    youtube_key: str = field(default="", repr=False)
    mail_transport: str = "none"
    sender_client_id: str = field(default="", repr=False)
    sender_client_secret: str = field(default="", repr=False)
    sender_refresh_token: str = field(default="", repr=False)
    gmail_password: str = field(default="", repr=False)
    reminders_enabled: bool = False
    turn_url: str = ""
    turn_username: str = field(default="", repr=False)
    turn_credential: str = field(default="", repr=False)

    @classmethod
    def load(cls):
        c = read_config()
        app_url = str(c.get("SMARTFIT_APP_URL", cls.app_url)).rstrip("/")
        if urlparse(app_url).scheme not in ("http", "https"):
            raise ValueError("SMARTFIT_APP_URL must be an HTTP(S) URL")
        origins = tuple(
            x.strip().rstrip("/")
            for x in str(c.get("SMARTFIT_CORS_ORIGINS", ",".join(cls.cors_origins))).split(",")
            if x.strip()
        )
        if any(x == "*" or urlparse(x).scheme not in ("http", "https") for x in origins):
            raise ValueError("Configure explicit HTTP(S) CORS origins")
        return cls(
            db_path=str(c.get("SMARTFIT_DB_PATH") or APP_DIR / "data.db"),
            app_url=app_url,
            cors_origins=origins,
            groq_key=str(c.get("GROQ_API_KEY", "")),
            groq_model=str(c.get("GROQ_MODEL", cls.groq_model)),
            youtube_key=str(c.get("YOUTUBE_API_KEY", "")),
            mail_transport=str(c.get("SMARTFIT_MAIL_TRANSPORT", "none")),
            sender_client_id=str(c.get("GMAIL_SENDER_CLIENT_ID", "")),
            sender_client_secret=str(c.get("GMAIL_SENDER_CLIENT_SECRET", "")),
            sender_refresh_token=str(c.get("GMAIL_SENDER_REFRESH_TOKEN", "")),
            gmail_password=str(c.get("GMAIL_APP_PASSWORD", "")),
            reminders_enabled=str(c.get("SMARTFIT_REMINDERS_ENABLED", "false")).lower() == "true",
            turn_url=str(c.get("SMARTFIT_TURN_URL", "")),
            turn_username=str(c.get("SMARTFIT_TURN_USERNAME", "")),
            turn_credential=str(c.get("SMARTFIT_TURN_CREDENTIAL", "")),
        )
