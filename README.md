# jobhunt.ai

Automated job scanner and dashboard for senior Java / Spring Boot backend roles
that are remote in the US or within reach of Lakeland, FL.

- **Dashboard:** GitHub Pages from `docs/` (redeployed after every scan)
- **Scan:** `.github/workflows/scan.yml`, every 6 hours, runs `scripts/scan.py`
- **Apply:** `.github/workflows/apply.yml`, manual only, runs `scripts/apply.py`
  on jobs whose status is `approved`

## How a job gets listed

`scripts/scan.py` pulls from the sources in `config/config.json` (`sources`):

| Source | What it covers |
| --- | --- |
| `remotive`, `remoteok`, `jobicy`, `himalayas`, `weworkremotely` | Remote-only boards (public APIs / RSS) |
| `greenhouse`, `lever` | Company career pages listed in `greenhouse_boards` / `lever_boards` |
| `jobot` | Jobot search (logs in with `JOBOT_EMAIL` / `JOBOT_PASSWORD` when set) |
| `arbeitnow`, `themuse`, `dice`, `ziprecruiter`, `roberthalf` | Older sources, off by default (Europe-only, blocked, or no results) |

Each job is then scored out of 100 (weights in `config.json` → `profile`):

1. **Role gate:** the title must read as a software role (backend, Java, full stack,
   platform, staff ...) and must not contain a `title_exclude` term. Fail → 0.
2. **Location gate:** remote and open to the US, or on-site/hybrid in `local_terms`
   (Tampa Bay / Orlando). Jobs limited to other countries → 0.
3. **Points:** +25 base, weighted `skills` up to `skills_cap`, +10 senior titles,
   +20 remote / +10 local, up to +10 for salary.

Jobs scoring at least `min_score` are listed; at least `auto_approve_score` are
marked `approved`, which queues them for the manual Apply workflow. Every run
re-scores the existing list, so changing `config.json` takes effect on the next
scan. Jobs older than `max_age_days` drop off; jobs you applied to or rejected
are kept as records. `data/scan_meta.json` records what each source returned.

## Run locally

```bash
pip install -r requirements.txt
playwright install chromium      # only needed for Jobot
python scripts/scan.py
python -m http.server 8000       # then open http://localhost:8000/docs/
```
