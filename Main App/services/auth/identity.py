"""Claims come ONLY from Streamlit's verified Google OIDC session."""

import re
from dataclasses import dataclass
from urllib.parse import urlparse


@dataclass(frozen=True)
class GoogleIdentity:
    subject: str
    email: str
    name: str
    picture: str = ""

    @classmethod
    def from_verified_claims(cls, claims, *, logged_in):
        if logged_in is not True:
            raise PermissionError("Google sign-in required")
        if claims.get("iss") not in ("https://accounts.google.com", "accounts.google.com"):
            raise PermissionError("Unexpected identity issuer")
        subject, email = claims.get("sub"), claims.get("email")
        if not isinstance(subject, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", subject):
            raise PermissionError("Missing Google subject")
        if (
            claims.get("email_verified") is not True
            or not isinstance(email, str)
            or not re.fullmatch(r"[^\s@<>\r\n]+@[^\s@<>\r\n]+\.[^\s@<>\r\n]+", email)
        ):
            raise PermissionError("A verified Google email is required")
        picture = str(claims.get("picture", ""))
        host = urlparse(picture).hostname or ""
        if urlparse(picture).scheme != "https" or not (
            host.endswith(".googleusercontent.com") or host == "googleusercontent.com"
        ):
            picture = ""
        return cls(subject, email, str(claims.get("name") or "Member")[:60], picture)
