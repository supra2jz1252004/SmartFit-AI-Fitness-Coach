"""Local operator tools. Never exposed as chatbot tools or HTTP routes."""

import argparse
import sqlite3
from pathlib import Path

from services.config.settings import Settings
from services.models import utcnow
from services.persistence.store import Store


def claim_legacy(store, legacy_id, subject, confirmed=False):
    with store.connection(confirmed) as c:
        old = c.execute("SELECT id,google_sub FROM users WHERE id=?", (legacy_id,)).fetchone()
        new = c.execute(
            "SELECT id FROM users WHERE google_sub=? AND onboarded_at IS NOT NULL", (subject,)
        ).fetchone()
        if not old or old["google_sub"] or not new:
            raise ValueError("Use an unclaimed legacy ID and an onboarded verified Google subject")
        if c.execute("SELECT 1 FROM legacy_claims WHERE legacy_user_id=?", (legacy_id,)).fetchone():
            raise ValueError("Legacy history is already claimed")
        count = c.execute("SELECT COUNT(*) FROM exercises WHERE user_id=?", (legacy_id,)).fetchone()[0]
        if confirmed:
            c.execute("INSERT INTO legacy_claims VALUES(?,?,?)", (legacy_id, new["id"], utcnow().isoformat()))
        return {
            "legacy_user_id": legacy_id,
            "destination_user_id": new["id"],
            "rows": count,
            "committed": confirmed,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    backup = sub.add_parser("backup")
    backup.add_argument("destination")
    claim = sub.add_parser("claim-legacy")
    claim.add_argument("--legacy-id", type=int, required=True)
    claim.add_argument("--google-sub", required=True)
    claim.add_argument(
        "--confirm-owner-proof",
        action="store_true",
        help="Only after the operator independently verifies ownership; default is a dry run.",
    )
    args = parser.parse_args()
    store = Store(Settings.load().db_path)
    store.migrate()
    if args.command == "backup":
        path = Path(args.destination).resolve()
        if path.exists():
            raise ValueError("Backup destination already exists; choose a new file")
        path.parent.mkdir(parents=True, exist_ok=True)
        with store.connection() as source, sqlite3.connect(path) as target:
            source.backup(target)
        print("Consistent SQLite backup created:", path)
    else:
        print(claim_legacy(store, args.legacy_id, args.google_sub, args.confirm_owner_proof))


if __name__ == "__main__":
    main()
