"""CLI command: python -m scripts.seed"""

from __future__ import annotations

import json
import sys

from app.config import Settings
from app.store import Database, seed_database


def main() -> int:
    force = "--force" in sys.argv[1:]
    settings = Settings()
    db = Database(settings.database_url)
    try:
        db.create_schema()
        stats = seed_database(db, settings.dataset_dir, force=force)
        print(json.dumps(stats, indent=2))
        return 0
    finally:
        db.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
