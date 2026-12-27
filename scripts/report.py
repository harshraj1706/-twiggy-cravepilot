"""Regenerate reports/summary.md from reports/eval.jsonl."""

from __future__ import annotations

import json

from app.config import BASE_DIR
from scripts.eval import write_summary


def main() -> int:
    report_dir = BASE_DIR / "reports"
    jsonl_path = report_dir / "eval.jsonl"
    rows = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    intents = json.loads((BASE_DIR / "twiggy_genie_v1" / "intents.json").read_text(encoding="utf-8"))
    write_summary(rows, len({r["text"] for r in intents}), report_dir)
    print(f"Updated {report_dir / 'summary.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
