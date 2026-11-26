"""Original set totals, bound to the existing verified account and database.

No synthetic per-repetition evidence, new migrations, or updates to old records.
The original page aggregates these set-completion rows into its history table.
"""

import streamlit as st


def _account(user_id):
    repo = st.session_state.get("_original_workout_repo")
    if repo is None or user_id != repo.uid:
        raise PermissionError("Verified workout account required")
    return repo


def add_exercise(user_id, exercise_name, reps, sets, time):
    repo = _account(user_id)
    if st.session_state.get("_extension_run_id"):
        # The external observer already committed the same original counter
        # through its idempotent aggregate bridge before metrics synchronization.
        return
    with repo.connection(True) as connection:
        connection.execute(
            "INSERT INTO exercises(user_id,exercise_name,reps,sets,time) VALUES(?,?,?,?,?)",
            (repo.uid, exercise_name, reps, sets, time),
        )


def get_users_exercises(user_id):
    repo = _account(user_id)
    with repo.connection() as connection:
        return [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM exercises WHERE user_id=? ORDER BY created_at,id", (repo.uid,)
            )
        ]
