"""Anonymous, read-only landing assistant. Deliberately has no database import."""

import asyncio
import hashlib
import json
import secrets
import time
from collections import OrderedDict, deque

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import Field
from services.coaching.assistant_policy import (
    BASE_POLICY,
    fitness_knowledge,
    general_fallback,
    groq_client,
    personal_intent,
    safety_response,
)
from services.config.settings import Settings
from services.models import StrictModel


class ChatRequest(StrictModel):
    message: str = Field(min_length=1, max_length=1000)
    session: str | None = Field(default=None, min_length=20, max_length=100)


class AnonymousMemory:
    def __init__(self):
        self.sessions = OrderedDict()
        self.limits = OrderedDict()

    def allow(self, ip, now=None):
        now = time.monotonic() if now is None else now
        key = hashlib.sha256(ip.encode()).hexdigest()
        while self.limits and next(iter(self.limits.values()))["last"] < now - 86400:
            self.limits.popitem(last=False)
        state = self.limits.setdefault(key, {"minute": deque(), "day": deque(), "last": now})
        self.limits.move_to_end(key)
        state["last"] = now
        for bucket, seconds in [("minute", 60), ("day", 86400)]:
            while state[bucket] and state[bucket][0] <= now - seconds:
                state[bucket].popleft()
        if len(state["minute"]) >= 10 or len(state["day"]) >= 60:
            return False
        if len(self.limits) > 5000:
            self.limits.popitem(last=False)
        state["minute"].append(now)
        state["day"].append(now)
        return True

    def history(self, token):
        now = time.monotonic()
        for key in list(self.sessions):
            if self.sessions[key][0] < now - 1800:
                del self.sessions[key]
        if not token or token not in self.sessions:
            token = secrets.token_urlsafe(32)
            self.sessions[token] = (now, [])
        self.sessions.move_to_end(token)
        while len(self.sessions) > 500:
            self.sessions.popitem(last=False)
        _, history = self.sessions[token]
        self.sessions[token] = (now, history)
        return token, history


def public_answer(message, history, settings):
    safety = safety_response(message)
    if safety:
        return safety, "public rules"
    if personal_intent(message):
        return (
            "For personal history, coaching and schedules, open SmartFit and sign in with Google. Review and explicitly confirm schedules inside the app. This public assistant cannot access accounts or save workouts.",
            "public rules",
        )
    if settings.groq_key:
        try:
            client = groq_client(settings)
            messages = (
                [
                    {
                        "role": "system",
                        "content": BASE_POLICY
                        + " You are in GUEST mode. You have NO account/database/scheduling tools. Never claim private access or saved actions. Discuss general routines and scheduling freely; personal actions require Google sign-in and review. Keep answers under 150 words. Shared general fitness knowledge: "
                        + json.dumps(fitness_knowledge(message)),
                    }
                ]
                + history[-6:]
                + [{"role": "user", "content": message}]
            )
            result = client.chat.completions.create(
                model=settings.groq_model, messages=messages, max_completion_tokens=400
            )
            return (result.choices[0].message.content or general_fallback(message))[:3000], "language model"
        except Exception:  # noqa: BLE001 - Provider bodies may contain credentials; only a safe fallback is returned.
            return "The language model is unavailable. " + general_fallback(message), "fallback"
    return general_fallback(message), "public rules"


def create_app(settings=None):
    settings = settings or Settings.load()
    app = FastAPI(title="SmartFit public assistant", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_credentials=False,
        allow_methods=["POST", "GET"],
        allow_headers=["Content-Type"],
    )
    memory = AnonymousMemory()
    gate = asyncio.Semaphore(4)
    app.state.memory = memory

    @app.middleware("http")
    async def boundaries(request: Request, call_next):
        origin = request.headers.get("origin")
        if origin and origin not in settings.cors_origins:
            return JSONResponse({"detail": "Origin not allowed"}, status_code=403)
        if request.method == "POST":
            if "application/json" not in request.headers.get("content-type", ""):
                return JSONResponse({"detail": "JSON required"}, status_code=415)
            size = 0
            chunks = []
            async for chunk in request.stream():
                size += len(chunk)
                if size > 8192:
                    return JSONResponse({"detail": "Request too large"}, status_code=413)
                chunks.append(chunk)
            request._body = b"".join(chunks)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/health")
    def health():
        return {"status": "ok", "scope": "anonymous public assistant"}

    @app.post("/chat")
    async def chat(body: ChatRequest, request: Request):
        if not body.message.strip():
            raise HTTPException(422, "Message cannot be blank")
        if not memory.allow(request.client.host if request.client else "unknown"):
            raise HTTPException(429, "Message limit reached. Try again later.")
        token, history = memory.history(body.session)
        try:
            await asyncio.wait_for(gate.acquire(), timeout=0.2)
        except TimeoutError:
            raise HTTPException(503, "Assistant busy. Try again shortly.") from None
        try:
            answer, mode = await asyncio.wait_for(
                asyncio.to_thread(public_answer, body.message, list(history), settings), timeout=15
            )
        except TimeoutError:
            raise HTTPException(504, "Assistant timed out. Try again shortly.") from None
        finally:
            gate.release()
        history.extend([{"role": "user", "content": body.message}, {"role": "assistant", "content": answer}])
        del history[:-6]
        return {
            "reply": answer,
            "mode": mode,
            "session": token,
            "app_url": settings.app_url,
            "intent": personal_intent(body.message),
        }

    return app


app = create_app()
