"""Run one worker per deployment: python worker.py [--once]."""

import argparse
import time

from services.config.settings import Settings
from services.persistence.store import Store
from services.scheduling import worker_once


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    settings = Settings.load()
    store = Store(settings.db_path)
    store.migrate()
    while True:
        result = worker_once(store, settings)
        print("Worker cycle complete:", {status: result.count(status) for status in set(result)}, flush=True)
        if args.once:
            break
        time.sleep(60)


if __name__ == "__main__":
    main()
