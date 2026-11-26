"""Observe → reason → recommend. This service has no write/action tools."""

import json
import time
from typing import Literal

from pydantic import Field, ValidationError, model_validator

from services.agentic_fitness.observation import observe
from services.coaching.assistant_policy import BASE_POLICY, groq_client
from services.models import Goal, StrictModel, WorkoutItem, WorkoutPlan

Category = Literal["consistency", "form", "progression", "nutrition", "recovery"]
CATEGORIES = {
    "consistency": "Workout consistency",
    "form": "Posture and exercise form",
    "progression": "Workout progression",
    "nutrition": "Nutrition",
    "recovery": "Rest and recovery",
}


class RecommendationItem(WorkoutItem):
    reason: str = Field(min_length=1, max_length=250)
    evidence: list[str] = Field(max_length=4)


class SuggestedPlan(StrictModel):
    title: str = Field(min_length=1, max_length=80)
    items: list[RecommendationItem] = Field(min_length=1, max_length=5)

    def workout(self):
        return WorkoutPlan(
            title=self.title,
            items=[
                WorkoutItem.model_validate(i.model_dump(exclude={"reason", "evidence"}), strict=True)
                for i in self.items
            ],
        )


class Advice(StrictModel):
    category: Category
    improvement: str = Field(min_length=1, max_length=160)
    reason: str = Field(min_length=1, max_length=300)
    next_step: str = Field(min_length=1, max_length=250)
    basis: Literal["recorded history", "general guidance"]
    evidence: list[str] = Field(max_length=4)


class Recommendation(StrictModel):
    goal: Goal | None
    experience: Literal["Beginner", "Intermediate", "Experienced"] | None
    summary: str = Field(min_length=1, max_length=500)
    history_evidence: list[str] = Field(max_length=8)
    plan: SuggestedPlan
    advice: list[Advice] = Field(min_length=5, max_length=5)
    next_steps: list[Category] = Field(min_length=3, max_length=5)
    limitations: list[str] = Field(max_length=5)

    @model_validator(mode="after")
    def categories(self):
        if {a.category for a in self.advice} != set(CATEGORIES) or len(set(self.next_steps)) != len(
            self.next_steps
        ):
            raise ValueError("Provide each advice category once and distinct next steps")
        return self


class PlanningUnavailable(Exception):
    """Safe user message plus bounded diagnostic metadata; no raw provider body."""

    def __init__(self, message, *, status=None, code=None):
        super().__init__(message)
        self.status, self.code = status, code


def validate_result(raw, observation):
    result = Recommendation.model_validate_json(raw, strict=True)
    profile, facts = observation["profile"], observation["facts"]
    if result.goal != profile["goal"] or result.experience != profile["experience"]:
        raise ValueError("Use the exact saved goal and experience, or null when absent")
    refs = (
        [result.history_evidence]
        + [i.evidence for i in result.plan.items]
        + [a.evidence for a in result.advice]
    )
    if any(ref not in facts for group in refs for ref in group):
        raise ValueError("Reference only supplied evidence keys")
    for advice in result.advice:
        if advice.basis == "recorded history" and not advice.evidence:
            raise ValueError("Recorded-history advice requires evidence")
        if (
            advice.category == "form"
            and advice.basis == "recorded history"
            and not any(r.startswith("form:") for r in advice.evidence)
        ):
            raise ValueError("Personal form advice requires saved form evidence")
        if advice.category == "nutrition" and advice.basis != "general guidance":
            raise ValueError("No measured dietary history is available")
        if (
            advice.category == "progression"
            and advice.basis == "recorded history"
            and advice.reason not in [facts[r] for r in advice.evidence if r.startswith("progress:")]
        ):
            raise ValueError(
                "Copy the referenced progress fact exactly as the progression reason; recorded volume cannot establish readiness"
            )
    result.plan.workout()  # Only the existing exercise IDs and target ranges cross the editor boundary.
    if profile["experience"] in (None, "Beginner") and (
        sum(i.sets for i in result.plan.items) > 12
        or any(i.sets > 3 or max(i.targets) > 12 or i.rest_seconds < 45 for i in result.plan.items)
    ):
        raise ValueError(
            "Beginner proposals: at most 3 sets/exercise, 12 reps/set, 12 total sets and at least 45 seconds rest"
        )
    return result


def _complete(client, request, deadline):
    from groq import RateLimitError

    for attempt in range(3):
        try:
            return client.chat.completions.create(**request)
        except RateLimitError as exc:
            try:
                delay = max(1, float(exc.response.headers.get("retry-after", 2**attempt))) + 0.25
            except (ValueError, TypeError):
                delay = 2**attempt + 0.25
            if attempt == 2 or delay > 30 or time.monotonic() + delay + 10 >= deadline:
                raise
            time.sleep(delay)


def analyze(repo, settings, *, previous=None, client=None, now=None):
    observation = observe(repo, now, previous)
    if not settings.groq_key and client is None:
        raise PlanningUnavailable(
            "Agentic AI is unavailable because Groq is not configured. Your current values are unchanged."
        )
    owned = client is None
    client = client or groq_client(settings)
    schema = json.dumps(Recommendation.model_json_schema(), separators=(",", ":"))
    policy = (
        BASE_POLICY
        + (
            " Return one JSON object matching the supplied schema, with concise plain text strings. "
            "Observe supplied facts, reason about realistic next steps, recommend an editable workout, and evaluate later activity only when the evaluation fact supports it. "
            "No tools/actions are available. Never approve, start, save, schedule, change profile or award rewards. "
            "Use the exact saved goal/experience (null when absent). Each evidence list contains only keys from facts. "
            "Each of the five advice categories appears exactly once. Label general tips as general guidance. "
            "Use measured facts for personal claims; do not invent exercise avoidance, progression, injury, dietary needs or overtraining. "
            "Missing records/rest days/cancelled appointments are not skipped workouts. Missed appointments never justify catch-up volume. "
            "Only form:* facts justify personal posture observations; otherwise explicitly say historical posture evidence is unavailable and give general tips. "
            "Compare progression only from progress:* facts; volume changes alone do not prove improved strength. "
            "For progression advice labeled recorded history, copy the referenced progress:* fact verbatim into reason. Do not add a readiness or fitness inference. Otherwise label it general guidance. "
            "A higher recorded rep total does NOT demonstrate capacity for a higher target. Suggest keeping manageable targets or optionally trying one extra rep only after comfortable, consistent completion and recovery, with user approval; never prescribe automatic increases every session. "
            "weekly_sessions is a user preference, not proof that those sessions were scheduled. Do not refer to missing days or blame gaps in records; offer a realistic optional routine around that preference. "
            "Nutrition is general guidance: practical Indian choices such as dal, roti, rice, vegetables, curd, eggs or paneer as options, not assumed preferences. "
            "Never assume allergies, medical conditions or precise calorie needs. For under-18 accounts do not recommend weight loss, dieting or calorie restriction; focus on balanced habits. "
            "Workout order is the items list order. Use only declared exercises. Sets/reps/rest_seconds are integers. "
            "Use set_reps=null for uniform targets or one integer per set. Beginner/unknown experience: 1–3 sets per exercise, 1–12 reps, at most 12 total sets, rest 45–120 seconds. "
            "Prefer 2–3 exercises and manageable volume appropriate to daily_minutes, recent activity and saved goal. "
            "Keep every reason brief. All recommendations are optional and require review. Schema: "
        )
        + schema
    )
    messages = [
        {"role": "system", "content": policy},
        {"role": "user", "content": json.dumps(observation, ensure_ascii=False)},
    ]
    deadline = time.monotonic() + 65
    try:
        for attempt in range(2):
            reasoning = (
                {"reasoning_effort": "low"}
                if settings.groq_model in {"openai/gpt-oss-120b", "openai/gpt-oss-20b"}
                else {}
            )
            response = _complete(
                client,
                {
                    "model": settings.groq_model,
                    "messages": messages,
                    "response_format": {"type": "json_object"},
                    "max_completion_tokens": 3000,
                    **reasoning,
                },
                deadline,
            )
            choice = response.choices[0]
            if choice.finish_reason != "stop" or choice.message.tool_calls:
                raise ValueError("Incomplete model recommendation")
            try:
                recommendation = validate_result(choice.message.content or "", observation)
                return {**observation, "recommendation": recommendation, "model": settings.groq_model}
            except (ValueError, ValidationError) as exc:
                if attempt or time.monotonic() + 10 >= deadline:
                    raise
                detail = (
                    "Use all required fields with their declared types and bounds."
                    if isinstance(exc, ValidationError)
                    else str(exc)
                )
                messages.append(
                    {
                        "role": "system",
                        "content": "The result failed validation: "
                        + detail
                        + ". Regenerate exactly the schema: all five advice categories, valid evidence keys, exact saved goal/experience, integer targets and conservative beginner limits. For recorded-history progression, copy the progress fact exactly. No extra keys or actions. Return JSON only.",
                    }
                )
    except Exception as exc:  # noqa: BLE001 - Provider details may contain private request bodies.
        status = getattr(exc, "status_code", None)
        code = (
            "rate_limit"
            if status == 429
            else "invalid_result"
            if isinstance(exc, ValueError)
            else "provider_error"
        )
        message = (
            "Groq is temporarily rate-limited. "
            if status == 429
            else "Agentic AI could not produce a valid recommendation. "
        )
        raise PlanningUnavailable(
            message
            + "Your current values are unchanged. Try selecting the AI option again later, or use the normal editor.",
            status=status,
            code=code,
        ) from None
    finally:
        if owned:
            client.close()
