#!/usr/bin/env python3
from __future__ import annotations
"""
Record a tracking update from the dashboard.

The dashboard's buttons open a GitHub issue titled "track: <job id> <status>".
The Track workflow runs this with that title, updates data/jobs.json (and adds
an entry to data/applied.json for "applied"), then closes the issue.

Usage: python scripts/track.py "<issue title>"
"""

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from scan import DATA_DIR, JOBS_PATH  # noqa: E402

ALLOWED = {"applied", "interviewing", "offer", "rejected", "not_interested", "closed", "new"}
TITLE_RE = re.compile(r"^\s*track:\s*([A-Za-z0-9_]{4,40})\s+([a-z_]{2,20})\s*$")


def main() -> int:
    m = TITLE_RE.match(sys.argv[1] if len(sys.argv) > 1 else "")
    if not m:
        print("Title must look like: track: <job id> <status>")
        return 2
    job_id, status = m.group(1), m.group(2)
    if status not in ALLOWED:
        print(f"Unknown status '{status}'. Use one of: {', '.join(sorted(ALLOWED))}")
        return 2

    jobs = json.loads(JOBS_PATH.read_text())
    job = next((j for j in jobs if j.get("id") == job_id), None)
    if not job:
        print(f"No job with id {job_id} is on the list any more")
        return 3

    now = datetime.now(timezone.utc).isoformat()
    job["status"] = status
    job.setdefault("history", []).append({"status": status, "at": now})
    if status == "applied":
        job["applied_at"] = now
    JOBS_PATH.write_text(json.dumps(jobs, indent=1))

    applied_path = DATA_DIR / "applied.json"
    applied = json.loads(applied_path.read_text()) if applied_path.exists() else []
    entry = next((a for a in applied if a.get("id") == job_id and a.get("platform") == "manual"), None)
    if status in ("applied", "interviewing", "offer", "rejected") or entry:
        if not entry:
            entry = {"id": job_id, "title": job.get("title"), "company": job.get("company"),
                     "url": job.get("url"), "platform": "manual", "applied_at": now}
            applied.append(entry)
        entry["status"] = status
        entry["updated_at"] = now
        applied_path.write_text(json.dumps(applied, indent=2))

    print(f"{job.get('title')} at {job.get('company')} is now '{status}'")
    return 0


if __name__ == "__main__":
    sys.exit(main())
