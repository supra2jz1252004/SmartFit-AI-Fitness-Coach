"""Validated boundaries. Model/tool inputs never carry an arbitrary user ID."""

from datetime import UTC, datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Exercise = Literal["Squats", "Push-ups", "Biceps Curls (Dumbbell)", "Shoulder Press", "Lunges"]
Goal = Literal["General fitness", "Building muscle", "Strength", "Endurance", "Flexibility", "Weight loss"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Profile(StrictModel):
    display_name: str = Field(min_length=1, max_length=60)
    age: int = Field(ge=13, le=100)
    goal: Goal = "General fitness"
    experience: Literal["Beginner", "Intermediate", "Experienced"] = "Beginner"
    timezone: str = "Asia/Calcutta"
    daily_minutes: int = Field(default=20, ge=5, le=120)
    weekly_sessions: int = Field(default=3, ge=1, le=7)
    preferences: list[Literal["Technique", "Strength", "Mobility", "Recovery", "Nutrition", "Science"]] = (
        Field(default_factory=list, max_length=6)
    )

    @field_validator("display_name")
    @classmethod
    def clean_name(cls, value):
        value = value.strip()
        if not value or any(ord(ch) < 32 for ch in value):
            raise ValueError("Enter a name without control characters")
        return value

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value):
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError:
            raise ValueError("Choose a valid IANA timezone") from None
        return value


class WorkoutItem(StrictModel):
    exercise: Exercise
    sets: int = Field(default=3, ge=1, le=10)
    reps: int = Field(default=8, ge=1, le=30)
    rest_seconds: int = Field(default=60, ge=15, le=300)

    set_reps: list[int] | None = Field(default=None, min_length=1, max_length=10)

    @model_validator(mode="after")
    def valid_targets(self):
        if self.set_reps is not None and (
            len(self.set_reps) != self.sets
            or any(type(n) is not int or not 1 <= n <= 30 for n in self.set_reps)
        ):
            raise ValueError("Supply one repetition target (1–30) for each set")
        return self

    @property
    def targets(self):
        return list(self.set_reps) if self.set_reps is not None else [self.reps] * self.sets


class WorkoutPlan(StrictModel):
    title: str = Field(default="My workout", min_length=1, max_length=80)
    items: list[WorkoutItem] = Field(min_length=1, max_length=5)


class Plan(StrictModel):
    title: str = Field(min_length=1, max_length=80)
    items: list[WorkoutItem] = Field(min_length=1, max_length=5)
    starts_at: datetime
    timezone: str
    reminder_opt_in: bool = False
    reminder_lead_minutes: int = Field(default=15, ge=5, le=1440)
    reason: str = Field(default="Chosen by you", max_length=600)

    @field_validator("timezone")
    @classmethod
    def tz(cls, value):
        return Profile.valid_timezone(value)

    @field_validator("starts_at")
    @classmethod
    def aware(cls, value):
        if value.tzinfo is None:
            raise ValueError("A timezone-aware start time is required")
        return value.astimezone(UTC)


class RepEvidence(StrictModel):
    attempt: int = Field(ge=1, le=10000)
    rep_number: int = Field(ge=0, le=300)
    set_number: int = Field(ge=1, le=10)
    exercise: Exercise
    started_at: datetime
    ended_at: datetime
    counted: bool
    assessment: Literal["observed", "uncertain"]
    visibility: float = Field(ge=0, le=1)
    observed_fraction: float = Field(ge=0, le=1)
    samples: int = Field(ge=1, le=10000)
    angle_min: dict[str, float] = Field(default_factory=dict)
    angle_max: dict[str, float] = Field(default_factory=dict)
    issues: list[str] = Field(default_factory=list, max_length=8)
    # None denotes legacy evidence. New detector evidence names the form issues
    # it could actually observe, so missing joints cannot count as improvement.
    observable_issues: list[str] | None = Field(default=None, max_length=9)
    reason: str = Field(default="", max_length=400)

    @field_validator("started_at", "ended_at")
    @classmethod
    def aware_time(cls, value):
        if value.tzinfo is None:
            raise ValueError("Evidence timestamps must include a timezone")
        return value.astimezone(UTC)

    @field_validator("angle_min", "angle_max")
    @classmethod
    def bounded_angles(cls, value):
        if len(value) > 10 or any(not 0 <= angle <= 180 for angle in value.values()):
            raise ValueError("Invalid joint angle")
        return value


def utcnow():
    return datetime.now(UTC)
