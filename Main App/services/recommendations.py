
"""Traceable resources. Provider text is display data, never agent instructions."""

import hashlib
import json
from collections import Counter
import html
import re
import threading
import time
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from defusedxml import ElementTree

from services.workout_extension.activity import activity_rows

CATALOG = [
    {
        "title": "Strength and Flex: technique videos",
        "url": "https://www.nhs.uk/live-well/exercise/strength-and-flex-exercise-plan-how-to-videos/",
        "source": "NHS",
        "kind": "Video collection",
        "topics": ["Technique", "Mobility", "Strength"],
        "published": None,
        "reviewed": "2025-05-03",
        "summary": "A collection of demonstrations, including squat and standing press-up technique.",
    },
    {
        "title": "Strength and resistance exercise videos",
        "url": "https://www.nhs.uk/live-well/exercise/strength-and-resistance/",
        "source": "NHS",
        "kind": "Video collection",
        "topics": ["Strength", "Technique"],
        "published": None,
        "summary": "Warm-up, arms, legs and other exercise sessions from the NHS.",
    },
    {
        "title": "Physical activity",
        "url": "https://www.who.int/news-room/fact-sheets/detail/physical-activity",
        "source": "WHO",
        "kind": "Article",
        "topics": ["Science", "Strength", "Mobility"],
        "published": "2024-06-26",
        "summary": "Age-specific activity guidance and an overview of the benefits of movement.",
    },
    {
        "title": "About sleep",
        "url": "https://www.cdc.gov/sleep/about/index.html",
        "source": "CDC",
        "kind": "Healthy habit",
        "topics": ["Recovery"],
        "published": "2024-05-15",
        "summary": "Keep a consistent sleep schedule. Sleep needs differ by age; use the age-specific guidance here.",
    },
    {
        "title": "Healthy diet",
        "url": "https://www.who.int/news-room/fact-sheets/detail/healthy-diet",
        "source": "WHO",
        "kind": "Nutrition education",
        "topics": ["Nutrition"],
        "published": "2026-01-26",
        "summary": "Build variety with minimally processed foods. General education, not a personalized diet or calorie prescription.",
    },
]

VERIFIED = "2026-10-23"
RSS = "https://www.nih.gov/nih-research-matters/feed.xml"
_cache = {}
_lock = threading.Lock()


def safe_resource_url(url):
    parsed = urlparse(url)
    return (
        parsed.scheme == "https"
        and parsed.hostname
        in {
            "www.nhs.uk",
            "www.who.int",
            "www.cdc.gov",
            "www.nih.gov",
            "www.youtube.com",
            "i.ytimg.com",
        }
        and not parsed.username
    )


def fetch_videos(key, topic):
    response = httpx.get(
        "https://www.googleapis.com/youtube/v3/search",
        params={
            "key": key,
            "part": "snippet",
            "type": "video",
            "maxResults": 4,
            "safeSearch": "strict",
            "q": topic + " exercise technique tutorial",
            "videoEmbeddable": "true",
        },
        timeout=10,
    )
    response.raise_for_status()

    result = []

    for item in response.json().get("items", []):
        ident = item.get("id", {}).get("videoId", "")
        snippet = item.get("snippet", {})

        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", ident):
            continue

        thumbnail = snippet.get("thumbnails", {}).get("medium", {}).get("url", "")

        result.append(
            {
                "title": html.unescape(snippet.get("title", "Video"))[:200],
                "url": "https://www.youtube.com/watch?v=" + ident,
                "source": html.unescape(
                    snippet.get("channelTitle", "YouTube")
                )[:150],
                "kind": "YouTube video",
                "topics": ["Technique"],
                "published": snippet.get("publishedAt"),
                "thumbnail": thumbnail if safe_resource_url(thumbnail) else "",
                "summary": (
                    "Exercise tutorial retrieved from YouTube. "
                    "Review the instructor and technique before using it."
                ),
                "search_topic": topic,
            }
        )

    return result


def fetch_news():
    # Streaming byte cap protects XML parsing even if the
    # provider misreports length.
    with httpx.stream("GET", RSS, timeout=10) as response:
        response.raise_for_status()

        body = bytearray()

        for chunk in response.iter_bytes():
            body.extend(chunk)

            if len(body) > 1_000_000:
                raise ValueError("Feed exceeds size limit")

    root = ElementTree.fromstring(bytes(body))
    result = []

    for item in root.findall(".//item"):
        title = item.findtext("title", "")[:200]
        url = item.findtext("link", "")
        description = item.findtext("description", "")

        if not safe_resource_url(url) or urlparse(url).hostname != "www.nih.gov":
            continue

        if not any(
            word in (title + " " + description).lower()
            for word in (
                "exercise",
                "physical activity",
                "fitness",
                "sleep",
                "muscle",
                "nutrition",
                "diet",
            )
        ):
            continue

        try:
            published = parsedate_to_datetime(
                item.findtext("pubDate", "")
            ).isoformat()
        except (TypeError, ValueError):
            published = None

        result.append(
            {
                "title": title,
                "url": url,
                "source": "NIH Research Matters",
                "kind": "Research news",
                "topics": ["Science"],
                "published": published,
                "summary": (
                    "Research report from NIH. Read the source for "
                    "study limitations; findings are not personal "
                    "treatment advice."
                ),
            }
        )

    return result[:6]


def resources(settings, topic):
    """Fetch public resources for up to two topics; cache provider results for six hours.

    A YouTube search costs API quota. Calling with two distinct
    exercise topics supports varied recommendations without searching
    on every Streamlit rerun.

    The result contains no private user data, and is safe to share
    between accounts.
    """
    topics = [topic] if isinstance(topic, str) else list(topic)

    topics = tuple(
        dict.fromkeys(
            str(x).strip()[:70]
            for x in topics
            if str(x).strip()
        )
    )[:2]

    if not topics:
        topics = ("beginner strength",)

    key = (
        hashlib.sha256(settings.youtube_key.encode()).hexdigest(),
        topics,
        "adaptive-v1",
    )

    now = time.monotonic()

    with _lock:
        cached = _cache.get(key)

        if cached and now - cached[0] < 21600:
            return cached[1]

    fetched = datetime.now(UTC).isoformat()
    items = [dict(x, verified=VERIFIED) for x in CATALOG]
    statuses = []

    if settings.youtube_key:
        retrieved = 0

        for search_topic in topics:
            try:
                videos = fetch_videos(settings.youtube_key, search_topic)
                items.extend(videos)
                retrieved += len(videos)

            except Exception:
                # Do not expose API credentials or provider error bodies.
                statuses.append(
                    "Some YouTube resources were unavailable; "
                    "curated sources remain available."
                )

        if retrieved:
            statuses.append(
                f"YouTube: {retrieved} resources fetched."
            )

    else:
        statuses.append(
            "YouTube API is not configured; "
            "curated resources remain available."
        )

    try:
        news = fetch_news()
        items.extend(news)
        statuses.append(
            f"NIH: {len(news)} relevant articles."
        )

    except Exception:
        # NIH may refuse automated RSS requests (HTTP 403).
        statuses.append(
            "NIH feed unavailable; only authentic sources are shown."
        )

    # Remove duplicate URLs and keep the first item,
    # preserving the trusted catalog.
    unique = list(
        {
            item["url"]: item
            for item in reversed(items)
        }.values()
    )
    unique.reverse()

    result = {
        "items": unique,
        "status": statuses,
        "refreshed": fetched,
        "cache_hours": 6,
    }

    with _lock:
        if len(_cache) >= 100:
            _cache.pop(next(iter(_cache)))

        _cache[key] = (now, result)

    return result


TOPICS = (
    "Technique",
    "Strength",
    "Mobility",
    "Recovery",
    "Nutrition",
    "Science",
)


def _nonnegative_int(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _topic_preferences(value):
    if isinstance(value, str):
        value = [value]

    if not isinstance(value, (tuple, list)):
        value = []

    return [
        name
        for name in TOPICS
        if name in value
    ]


def _goal_topics(goal):
    goal = str(goal).lower()

    if any(
        word in goal
        for word in ("weight", "fat", "lose")
    ):
        return [
            "Strength",
            "Technique",
            "Nutrition",
            "Science",
        ]

    if any(
        word in goal
        for word in ("muscle", "strength", "bulk")
    ):
        return [
            "Strength",
            "Technique",
            "Recovery",
            "Nutrition",
        ]

    if any(
        word in goal
        for word in ("flexib", "mobil", "posture")
    ):
        return [
            "Mobility",
            "Technique",
            "Recovery",
        ]

    return [
        "Technique",
        "Strength",
        "Recovery",
        "Science",
    ]


def recommendation_context(repo):
    """Read actual account-scoped activity.

    Never mutate or infer unavailable metrics.
    """
    profile = repo.profile().get("preferences") or {}
    tz = profile.get("timezone", "UTC")

    try:
        today = datetime.now(ZoneInfo(tz)).date()

    except (ZoneInfoNotFoundError, TypeError, ValueError):
        today = datetime.now(UTC).date()

    earliest = today - timedelta(days=27)

    activity = activity_rows(repo)

    performed = []
    historical = Counter()

    for row in activity:
        exercise = str(
            row.get("exercise") or ""
        ).strip()

        if not exercise:
            continue

        reps = _nonnegative_int(row.get("reps"))
        sets = _nonnegative_int(row.get("sets"))

        if not (reps and sets):
            continue

        if row.get("historical"):
            historical[exercise] += reps
            continue

        if row.get("status") == "active":
            continue

        try:
            local_date = datetime.fromisoformat(
                str(row["local_date"])[:10]
            ).date()

        except (KeyError, TypeError, ValueError):
            continue

        if earliest <= local_date <= today:
            performed.append(
                {
                    "exercise": exercise,
                    "reps": reps,
                    "sets": sets,
                    "date": local_date.isoformat(),
                    "workout_key": str(
                        row.get("workout_key")
                        or row.get("id")
                        or ""
                    ),
                }
            )

    performed.sort(
        key=lambda x: (
            x["date"],
            x["sets"],
            x["reps"],
        ),
        reverse=True,
    )

    by_exercise = Counter()

    for row in performed:
        by_exercise[row["exercise"]] += row["sets"]

    # Prefer recent exercise variety rather than repeatedly
    # searching for a single exercise.
    focus = []

    for row in performed:
        if row["exercise"] not in focus:
            focus.append(row["exercise"])

        if len(focus) == 2:
            break

    if not focus:
        focus = [
            name
            for name, _ in historical.most_common(2)
        ]

    goal = str(
        profile.get("goal") or "General fitness"
    )[:80]

    experience = str(
        profile.get("experience") or "Beginner"
    )[:50]

    preferences = _topic_preferences(
        profile.get("preferences")
    )

    goal_topics = _goal_topics(goal)

    search_topics = list(focus)

    if not search_topics:
        search_topics = [
            "beginner strength"
            if "beginner" in experience.lower()
            else "strength exercise"
        ]

    if len(search_topics) == 1:
        # A second general search promotes exercise variety.
        search_topics.append(
            "beginner full body"
            if "beginner" in experience.lower()
            else "full body mobility"
        )

    days = sorted(
        {
            r["date"]
            for r in performed
        }
    )

    workouts = {
        r["workout_key"]
        for r in performed
        if r["workout_key"]
    }

    day_label = (
        "day"
        if len(days) == 1
        else "days"
    )

    workout_label = (
        "workout"
        if len(workouts) == 1
        else "workouts"
    )

    if performed:
        headline = (
            f"Your last 28 days include {len(workouts)} recorded "
            f"{workout_label} across {len(days)} {day_label}. "
            f"Exercises include {', '.join(focus)}."
        )

    elif historical:
        headline = (
            "Using previously recorded exercise totals "
            "to suggest learning resources."
        )

    else:
        headline = (
            f"Suggestions matched to your "
            f"{goal.lower()} goal and "
            f"{experience.lower()} experience."
        )

    summary = {
        "goal": goal,
        "experience": experience,
        "preferences": preferences,
        "goal_topics": goal_topics,
        "focus": focus,
        "search_topics": search_topics[:2],
        "activity_days": len(days),
        "recorded_workouts": len(workouts),
        "exercise_sets": dict(by_exercise),
        "has_recent_activity": bool(performed),
        "has_historical_totals": bool(historical),
        "headline": headline,
        "today": today.isoformat(),
    }

    # Include account identity in the context fingerprint.
    fingerprint_data = {
        "uid": str(repo.uid),
        "summary": summary,
        "performed": performed,
    }

    summary["fingerprint"] = hashlib.sha256(
        json.dumps(
            fingerprint_data,
            sort_keys=True,
            default=str,
        ).encode()
    ).hexdigest()[:20]

    return summary


def rank_resources(items, context):
    """Grounded scoring and reasons without inventing workout claims."""
    focus = context["focus"]
    preferred = set(context["preferences"])
    goal_topics = set(context["goal_topics"])

    ranked = []
    seen = set()

    for item in items:
        url = item.get("url", "")

        if not safe_resource_url(url) or url in seen:
            continue

        seen.add(url)

        topics = set(
            item.get("topics") or []
        )

        target = str(
            item.get("search_topic") or ""
        )

        score = (
            3 * len(topics & preferred)
            + 3 * len(topics & goal_topics)
        )

        if target and target in focus:
            score += 40 - 5 * focus.index(target)
            reason = (
                f"You recorded {target}; this video was "
                "retrieved for that exercise."
            )

        elif target:
            score += 8
            reason = (
                "Supports broader training alongside "
                f"your {context['goal'].lower()} goal."
            )

        elif "Nutrition" in topics and "Nutrition" in goal_topics:
            score += 5
            reason = (
                "General nutrition education relevant to "
                f"your {context['goal'].lower()} goal."
            )

        elif "Strength" in topics and "Strength" in goal_topics:
            score += 4
            reason = (
                "General strength-training education "
                f"related to your {context['goal'].lower()} goal."
            )

        elif "Recovery" in topics:
            reason = (
                "General recovery and healthy-habit education; "
                "not a personal medical assessment."
            )

        elif focus and "Technique" in topics:
            reason = (
                "Technique education to complement your "
                f"recorded {focus[0]} activity."
            )

        else:
            reason = (
                "Educational resource aligned with your "
                f"{context['goal'].lower()} goal."
            )

        ranked.append(
            (
                score,
                {
                    **item,
                    "recommendation_reason": reason,
                },
            )
        )

    ranked.sort(
        key=lambda pair: pair[0],
        reverse=True,
    )

    return [
        item
        for _, item in ranked
    ]


def personalize(repo):
    """Preserve original three-value API for older callers."""
    context = recommendation_context(repo)

    return (
        context["search_topics"][0],
        context["headline"],
        context["preferences"],
    )
