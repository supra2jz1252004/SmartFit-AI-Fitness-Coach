"""One date-to-cell mapping: weeks begin Sunday, rows run Sunday to Saturday."""

from datetime import date, timedelta


def calendar_positions(rows):
    if not rows:
        return []
    rows = sorted(rows, key=lambda row: row["date"])
    first = date.fromisoformat(rows[0]["date"])
    origin = first - timedelta(days=(first.weekday() + 1) % 7)
    return [
        {
            **row,
            "week": (date.fromisoformat(row["date"]) - origin).days // 7,
            "weekday": (date.fromisoformat(row["date"]).weekday() + 1) % 7,
        }
        for row in rows
    ]
