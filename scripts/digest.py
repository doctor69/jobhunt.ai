#!/usr/bin/env python3
from __future__ import annotations
"""
Daily digest of new strong matches, written as Markdown for a GitHub issue.

Prints nothing and exits 0 when there is nothing new, so the workflow can skip
opening an issue. Usage: python scripts/digest.py <output.md> [hours]
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from scan import FINAL_STATUSES, JOBS_PATH, load_config, parse_date  # noqa: E402


def main():
    out = Path(sys.argv[1])
    hours = int(sys.argv[2]) if len(sys.argv) > 2 else 24
    config = load_config()
    min_score = config.get("digest_min_score", 70)
    since = datetime.now(timezone.utc) - timedelta(hours=hours)

    jobs = json.loads(JOBS_PATH.read_text()) if JOBS_PATH.exists() else []
    fresh = [j for j in jobs
             if j.get("score", 0) >= min_score
             and j.get("status") not in FINAL_STATUSES
             and (parse_date(j.get("found_at")) or since) > since]
    fresh.sort(key=lambda j: -j.get("score", 0))
    if not fresh:
        print("No new matches")
        return

    def esc(s):
        return str(s or "").replace("|", "\\|").replace("\n", " ").strip()

    lines = [f"**{len(fresh)} new match{'es' if len(fresh) != 1 else ''}** in the last {hours} hours.", "",
             "| Fit | Role | Company | Where | Pay |", "| --- | --- | --- | --- | --- |"]
    for j in fresh[:30]:
        pay = ""
        lo, hi = j.get("salary_min") or j.get("salary_parsed"), j.get("salary_max")
        if lo and hi and hi > lo:
            pay = f"${round(lo/1000)}k–${round(hi/1000)}k"
        elif lo or hi:
            pay = f"${round((lo or hi)/1000)}k"
        kind = " (contract)" if j.get("work_type") == "contract" else ""
        lines.append(f"| {j.get('score', 0)} | [{esc(j.get('title'))[:90]}]({j.get('url')}){kind} | "
                     f"{esc(j.get('company'))[:40]} | {esc(j.get('location'))[:40]} | {pay} |")
    if len(fresh) > 30:
        lines.append(f"\n…and {len(fresh) - 30} more on the dashboard.")
    lines += ["", "Cover-letter drafts for the strongest matches are on the dashboard under **Draft**.",
              "Use the dashboard's tracking buttons once you apply, so the list stays current."]
    out.write_text("\n".join(lines) + "\n")
    print(f"Digest written: {len(fresh)} jobs")


if __name__ == "__main__":
    main()
