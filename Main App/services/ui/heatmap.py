"""Calendar-aligned, square activity cells using actual committed daily values."""

from datetime import date
from html import escape

from services.tracking.calendar import calendar_positions


def activity_heatmap(calendar):
    calendar = calendar_positions(calendar)
    if not calendar:
        return ""
    columns = max(row["week"] for row in calendar) + 1
    months = []
    seen = set()
    cells = []
    last_month_column = -3
    occupied = set()
    for row in calendar:
        day = date.fromisoformat(row["date"])
        month = (day.year, day.month)
        if month not in seen:
            seen.add(month)
            column = row["week"] + 1
            if column - last_month_column >= 3:
                months.append(f'<span style="grid-column:{column};grid-row:1">{day:%b}</span>')
                last_month_column = column
        sessions = int(row["sessions"])
        level = min(4, sessions) if sessions else int(row.get("sets", 0) > 0)
        occupied.add((row["week"], row["weekday"]))
        tip = f"{day.day} {day:%B %Y} — {sessions} workout sessions, {row['minutes']:.1f} movement minutes. {row.get('reps', 0)} reps / {row.get('sets', 0)} sets."
        cells.append(
            f'<span class="sf-day sf-level-{level}" tabindex="0" role="img" '
            f'aria-label="{escape(tip, quote=True)}" title="{escape(tip, quote=True)}" '
            f'data-tip="{escape(tip, quote=True)}" '
            f'style="grid-column:{row["week"] + 1};grid-row:{row["weekday"] + 1}"></span>'
        )
    for week in range(columns):
        for weekday in range(7):
            if (week, weekday) not in occupied:
                cells.append(
                    f'<span class="sf-day sf-padding" aria-hidden="true" style="grid-column:{week + 1};grid-row:{weekday + 1}"></span>'
                )
    labels = "".join(
        f'<span style="grid-row:{i + 1}">{label}</span>'
        for i, label in enumerate(("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"))
    )
    legend = "".join(
        f'<span class="sf-day sf-level-{n}" aria-label="{n} activity level"></span>' for n in range(5)
    )
    return (
        f'<div class="sf-heatmap-scroll" aria-label="Activity for the past 365 days">'
        f'<div class="sf-heatmap" style="--weeks:{columns}">'
        f'<div class="sf-months">{"".join(months)}</div><div class="sf-weekdays">{labels}</div>'
        f'<div class="sf-days">{"".join(cells)}</div></div></div>'
        f'<div class="sf-legend">Less {legend} More</div>'
    )
