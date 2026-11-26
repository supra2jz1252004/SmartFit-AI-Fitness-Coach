
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import streamlit as st
from services.agentic_fitness.bridge import (
    AI_OPTION,
    remember_schedule,
    restore_handoff,
    schedule_editor,
    selection,
)
from services.agentic_fitness.proposals import confirm_schedule as confirm_assistant_schedule
from services.messaging.mail import MailTransport
from services.models import Plan, WorkoutItem, utcnow
from services.persistence.schedule_lifecycle import REMINDER_LEADS, eligible
from services.persistence.store import unpack
from services.scheduling import local_start, worker_ready
from services.ui.plan_editor import plan_editor, summary


def _open_editor(pid):
    st.session_state.schedule_mode = "edit"
    st.session_state.schedule_edit_id = pid


def _delete(repo, pid):
    repo.plan_status(pid, "cancelled")
    st.session_state.pop("schedule_delete", None)
    if st.session_state.get("schedule_edit_id") == pid:
        st.session_state.schedule_mode = "new"


def _when(plan):
    return (
        datetime.fromisoformat(plan["starts_at"])
        .astimezone(ZoneInfo(plan["timezone"]))
        .strftime("%d %b %Y, %H:%M %Z")
    )


def render_schedule(repo, settings):
    st.title("My Plan / Schedule")
    st.caption("Confirm your exercises and local start time. Workouts can start up to two hours late.")
    if st.session_state.pop("schedule_ai_saved", False):
        st.session_state.schedule_mode = "new"
    restore_handoff(repo, "schedule")
    plans = [p for p in repo.plans() if eligible(p)]
    labels = {
        "new": "Create a workout plan",
        "edit": "Edit upcoming workout",
        AI_OPTION: "Let Agentic AI plan my workout",
    }
    mode = st.selectbox("Plan editor", list(labels), format_func=labels.get, key="schedule_mode")
    if mode != AI_OPTION:
        selection(repo, settings, "schedule", False)
    default = {}
    if mode == "edit":
        if not plans:
            st.info("No upcoming workouts to edit.")
            return
        choices = {p["id"]: p for p in plans}
        if st.session_state.get("schedule_edit_id") not in choices:
            st.session_state.schedule_edit_id = next(iter(choices))
        selected = st.selectbox(
            "Upcoming workout",
            list(choices),
            key="schedule_edit_id",
            format_func=lambda key: f"{choices[key]['title']} · {_when(choices[key])} · {key[:8]}",
        )
        default = choices[selected]
    tz = default.get("timezone", repo.profile()["preferences"]["timezone"])
    start = (
        datetime.fromisoformat(default["starts_at"]).astimezone(ZoneInfo(tz))
        if default
        else (utcnow() + timedelta(days=1))
        .astimezone(ZoneInfo(tz))
        .replace(hour=18, minute=0, second=0, microsecond=0)
    )
    key = (
        "schedule:" + default["id"] + ":" + default["updated_at"]
        if default
        else "schedule-new:" + str(st.session_state.get("schedule_new_version", 0))
    )
    initial = {
        "title": default.get("title", "My workout"),
        "items": unpack(default.get("items_json"), [WorkoutItem(exercise="Squats").model_dump()]),
    }
    if mode == AI_OPTION:
        editor_repo, key, initial, original = schedule_editor(repo, settings, initial)
        editor_row, workout = plan_editor(
            editor_repo, key, initial, original=original, transient=not key.startswith("proposal:")
        )
    else:
        editor_row, workout = plan_editor(repo, key, initial)
    st.subheader("Schedule this plan")
    st.write(summary([item.model_dump() for item in workout.items]))
    a, b = st.columns(2)
    day = a.date_input("Date", value=start.date(), key=key + ":date")
    clock = b.time_input("Time (24-hour)", value=start.time().replace(tzinfo=None), key=key + ":time")
    timezone = st.text_input("Timezone (IANA)", value=tz, key=key + ":zone")
    reminder = (
        st.selectbox(
            "Email reminder",
            ["Off", "On"],
            index=int(bool(default.get("reminder_opt_in"))),
            key=key + ":mail",
        )
        == "On"
    )
    leads = list(REMINDER_LEADS)
    previous = default.get("reminder_lead_minutes", 15)
    if previous not in leads:
        leads = sorted([*leads, previous])
    lead = previous
    if reminder:
        lead = st.selectbox(
            "Remind me",
            leads,
            index=leads.index(previous),
            key=key + ":lead",
            format_func=lambda n: "1 day before" if n == 1440 else f"{n} minutes before",
        )
    available = settings.reminders_enabled and MailTransport(settings).configured and worker_ready(repo.store)
    if not available:
        st.caption(
            "Email delivery is unavailable: "
            + "; ".join(
                label
                for ok, label in (
                    (settings.reminders_enabled, "reminders are disabled"),
                    (MailTransport(settings).configured, "mail is not configured"),
                    (worker_ready(repo.store), "no recent worker heartbeat"),
                )
                if not ok
            )
            + ". Preferences can be saved, but delivery is not guaranteed. Closing this page is safe only while the background worker keeps running."
        )
    error = None
    try:
        if day is None or clock is None:
            raise ValueError("Choose a date and time before confirming this workout.")
        starts_at = local_start(day, clock, timezone)
        st.caption("Workout: " + starts_at.strftime("%d %b %Y, %H:%M %Z"))
        if reminder:
            due = (starts_at.astimezone(UTC) - timedelta(minutes=lead)).astimezone(ZoneInfo(timezone))
            st.caption("Email scheduled: " + due.strftime("%d %b %Y, %H:%M %Z") + f" ({timezone})")
    except (ValueError, ZoneInfoNotFoundError) as exc:
        error = str(exc) if isinstance(exc, ValueError) else "Choose a valid IANA timezone."
        st.error(error)
    remember_schedule(
        repo, workout, date=day, time=clock, zone=timezone, mail="On" if reminder else "Off", lead=lead
    )
    if st.button("Confirm and save schedule", type="primary", disabled=bool(error)):
        try:
            plan = Plan(
                title=workout.title,
                items=workout.items,
                starts_at=starts_at,
                timezone=timezone,
                reminder_opt_in=reminder,
                reminder_lead_minutes=lead,
            )
            payload = plan.model_dump(mode="json")
            if default:
                payload.update(edit_id=default["id"], edit_updated_at=default["updated_at"])
            if mode == AI_OPTION and key.startswith("proposal:"):
                confirm_assistant_schedule(repo, key, plan)
            else:
                pid = repo.propose("schedule", payload)
                repo.confirm_schedule(pid, repo.confirmation(pid), plan, edit_id=default.get("id"))
            if not default:
                st.session_state.schedule_new_version = st.session_state.get("schedule_new_version", 0) + 1
            if mode == AI_OPTION:
                st.session_state.schedule_ai_saved = True
            st.session_state.schedule_notice = "Schedule saved."
            st.rerun()
        except (ValueError, PermissionError) as exc:
            st.error(str(exc))
    if st.session_state.get("schedule_notice"):
        st.success(st.session_state.pop("schedule_notice"))
    st.subheader("Upcoming workouts")
    if not plans:
        st.info("No upcoming workouts yet.")
    for plan in sorted(plans, key=lambda p: p["starts_at"]):
        with st.expander(plan["title"] + " · " + _when(plan)):
            st.write(summary(unpack(plan["items_json"])))
            a, b = st.columns(2)
            a.button("Edit", key="edit_" + plan["id"], on_click=_open_editor, args=(plan["id"],))
            if b.button("Delete", key="delete_" + plan["id"]):
                st.session_state.schedule_delete = plan["id"]
            if st.session_state.get("schedule_delete") == plan["id"]:
                st.warning(
                    "Delete this upcoming workout and cancel its pending reminder? Recorded activity will be kept."
                )
                yes, no = st.columns(2)
                yes.button(
                    "Confirm delete",
                    key="confirm_delete_" + plan["id"],
                    on_click=_delete,
                    args=(repo, plan["id"]),
                )
                if no.button("Keep workout", key="keep_" + plan["id"]):
                    st.session_state.pop("schedule_delete", None)
                    st.rerun()
