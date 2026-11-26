
import altair as alt
import pandas as pd
import streamlit as st

from services.tracking.activity import dashboard_data
from services.tracking.reporting import duration_summary, schedule_history, trend_rows
from services.ui.heatmap import activity_heatmap
from services.ui.profile import profile_form
from services.workout_extension.activity import activity_rows


def ring(value, target, label, color):
    value = float(value)
    chart = (
        alt.Chart(
            pd.DataFrame(
                {
                    "part": ["Completed", "Remaining"],
                    "value": [
                        min(value, target),
                        max(0, target - value),
                    ],
                }
            )
        )
        .mark_arc(
            innerRadius=58,
            outerRadius=75,
            cornerRadius=5,
        )
        .encode(
            theta="value:Q",
            color=alt.Color(
                "part:N",
                scale=alt.Scale(
                    domain=["Completed", "Remaining"],
                    range=[color, "#263747"],
                ),
                legend=None,
            ),
            tooltip=["part", "value"],
        )
    )

    st.altair_chart(
        chart.properties(height=180),
        width="stretch",
    )

    st.markdown(f"**{label}**")

    st.caption(
        f"{value:.1f} / {target} · "
        f"{min(100, round(100 * value / target))}% of your target"
    )


def history(repo):
    rows = activity_rows(repo)

    rows = [
        r for r in rows
        if r["status"] != "active"
    ]

    if not rows:
        st.info(
            "No workouts yet. Your first completed movement will appear here."
        )
        return

    df = pd.DataFrame(rows)

    options = sorted(df.exercise.unique())

    c1, c2 = st.columns([1, 2])

    exercise = c1.multiselect(
        "Filter exercises",
        options,
        default=options,
        key="history_exercises",
    )

    dates = pd.to_datetime(df.local_date).dt.date

    period = c2.date_input(
        "History dates",
        value=(dates.min(), dates.max()),
        key="history_dates",
    )

    if len(period) != 2:
        st.caption("Select a start and end date.")
        return

    df = df[
        df.exercise.isin(exercise)
        & (dates >= period[0])
        & (dates <= period[1])
    ].copy()

    df["workout"] = df.apply(
        lambda r: (
            r.get("title")
            if isinstance(r.get("title"), str)
            else r["exercise"]
        ),
        axis=1,
    )

    df["status"] = df["status"].replace(
        {
            "completed": "Completed",
            "cancelled": "Ended early",
            "historical totals": "Historical exercise log",
            "partial": "Ended early",
        }
    )

    df["movement_minutes"] = (
        (df.active_seconds / 60)
        .round(2)
        .where(df.duration_known, None)
    )

    st.dataframe(
        df[
            [
                "local_date",
                "workout",
                "exercise",
                "reps",
                "sets",
                "movement_minutes",
                "status",
            ]
        ],
        hide_index=True,
        width="stretch",
    )


def render_dashboard(repo):
    account = repo.profile()
    pref = account["preferences"]

    data = dashboard_data(repo)

    duration = duration_summary(
        data["sessions"],
        data["today"],
    )

    # Account heading
    c1, c2 = st.columns([1, 9])

    if account["avatar_url"]:
        c1.image(
            account["avatar_url"],
            width=64,
        )

    c2.caption("YOUR MOMENTUM")

    c2.title(
        f"Good to see you, {account['display_name']}."
    )

    st.write(
        f"Working toward **{pref['goal'].lower()}** · "
        f"{pref['experience']} · {pref['timezone']}"
    )

    # Dashboard metrics
    cols = st.columns(4)

    for col, label, value in zip(
        cols,
        [
            "Workouts",
            "Measured movement minutes",
            "Current streak",
            "Experience",
        ],
        [
            data["total_workouts"],
            round(data["total_minutes"], 2)
            if data["total_minutes"] or not duration["total_unknown"]
            else "Unavailable",
            f"{data['current_streak']} days",
            f"Level {data['level']} · {data['xp']} XP",
        ],
    ):
        col.metric(label, value)

    # Activity overview
    st.subheader("Make room for movement")

    cols = st.columns(3)

    with cols[0]:
        if (
            duration["today_unknown"]
            and not duration["today_measured"]
        ):
            st.altair_chart(
                alt.Chart(
                    pd.DataFrame({"value": [1]})
                )
                .mark_arc(
                    innerRadius=58,
                    outerRadius=75,
                    color="#263747",
                )
                .encode(theta="value:Q")
                .properties(height=180),
                width="stretch",
            )

            st.markdown(
                "**Movement minutes today — unavailable**"
            )

            st.caption(
                f"Activity recorded: "
                f"{data['daily']['reps']} reps / "
                f"{data['daily']['sets']} sets. "
                "Active duration was not measured; "
                "progress cannot be calculated."
            )

        else:
            ring(
                data["daily"]["minutes"],
                pref.get("daily_minutes", 20),
                "Measured movement minutes today",
                "#38ddb0",
            )

            if duration["today_unknown"]:
                st.caption(
                    "Additional workout activity was recorded "
                    "with unmeasured duration; this ring "
                    "includes measured time only."
                )

    with cols[1]:
        ring(
            data["weekly"]["sessions"],
            pref.get("weekly_sessions", 3),
            "Workouts this week",
            "#67acff",
        )

    with cols[2]:
        st.markdown(
            "### Every completed set matters"
        )

        st.metric(
            "Reps / sets today",
            f"{data['daily']['reps']} / "
            f"{data['daily']['sets']}",
        )

        st.progress(
            (data["xp"] % 200) / 200,
            text=(
                f"{200 - data['xp'] % 200} XP "
                f"to level {data['level'] + 1}"
            ),
        )

        st.caption(
            "Movement minutes measure observed rep durations, "
            "excluding rest. A workout counts toward activity "
            "after at least one completed set."
        )

    if data["unknown_duration_records"]:
        st.caption(
            "Movement minutes include measured durations only. "
            "Original detector totals do not measure active "
            "movement time; rest and elapsed session time "
            "are not added. Historical totals contribute reps, "
            "sets and activity dates, without invented session "
            "counts or retroactive XP."
        )

    # Activity heatmap
    st.subheader("365 days of showing up")

    st.markdown(
        activity_heatmap(data["calendar"]),
        unsafe_allow_html=True,
    )

    st.caption(
        f"Longest streak: {data['longest_streak']} days. "
        "Today or yesterday may anchor the current streak; "
        "an empty intervening day breaks it. Workout dates "
        "use the timezone saved when that workout started."
    )

    # Activity trend
    period = st.radio(
        "Trend window",
        ["Week", "Month"],
        index=1,
        horizontal=True,
    )

    trend = pd.DataFrame(
        trend_rows(
            repo,
            data["today"],
            7 if period == "Week" else 30,
        )
    )

    st.altair_chart(
        alt.Chart(trend)
        .mark_bar(
            cornerRadiusTopLeft=4,
            cornerRadiusTopRight=4,
            color="#67acff",
        )
        .encode(
            x=alt.X(
                "date:O",
                title="Date",
                axis=alt.Axis(labelAngle=-45),
            ),
            y=alt.Y(
                "reps:Q",
                title="Recorded reps",
            ),
            tooltip=[
                alt.Tooltip(
                    "date:O",
                    title="Date",
                ),
                alt.Tooltip(
                    "reps:Q",
                    title="Repetitions",
                ),
                "Recorded at:N",
            ],
        )
        .properties(height=180),
        width="stretch",
    )

    # Personal bests
    st.subheader("Personal bests")

    if any(data["personal_bests"].values()):
        st.dataframe(
            [
                {
                    "Exercise": k,
                    "Most verified reps in one session": v,
                }
                for k, v in data["personal_bests"].items()
            ],
            hide_index=True,
        )
    else:
        st.caption(
            "Your first verified session starts your baseline."
        )

    # Workout history
    # Displayed below Personal bests, not beside it.
    st.subheader("Workout history")

    history(repo)

    # Schedule history
    outcomes = schedule_history(repo)

    if outcomes:
        st.caption(
            "Schedule outcomes are separate from recorded "
            "exercise activity. Not performed/cancelled "
            "schedules add no reps, sets, minutes or rewards."
        )

        st.dataframe(
            outcomes,
            hide_index=True,
            width="stretch",
        )

    # Preserved legacy history
    legacy = repo.legacy_history()

    if legacy:
        with st.expander(
            "Preserved legacy workout history"
        ):
            st.caption(
                "Explicitly linked by the account owner and "
                "operator. Historical aggregates lack rep "
                "evidence and timezone context, so they are "
                "not assigned new XP or verified-form scores."
            )

            st.dataframe(
                legacy,
                hide_index=True,
                width="stretch",
            )

    # Profile editing
    with st.expander("Edit my profile"):
        profile_form(repo)
