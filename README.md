# jobhunt.ai

Free, automatic job scanner, drafter and tracker for remote software
engineering roles that fit a senior Java / Spring Boot backend engineer
(US-remote, or near Lakeland, FL). Everything runs on GitHub Actions and
GitHub Pages; no paid APIs are needed.

| Workflow | When | What it does |
| --- | --- | --- |
| Scan Jobs (`scan.yml`) | every 6 hours | `scan.py` finds and scores jobs, `draft.py` writes free drafts for strong matches |
| Deploy Dashboard (`deploy.yml`) | after each scan / track | publishes `docs/` plus the data to GitHub Pages |
| Daily Digest (`digest.yml`) | 12:00 UTC daily | opens a GitHub issue listing new matches (closes yesterday's) |
| Track Application (`track.yml`) | when you open a `track:` issue | updates a job's status from the dashboard buttons |
| Apply to Jobs (`apply.yml`) | manual only | `apply.py` submits applications for `approved` jobs |

## Tracking from the dashboard

Each job has **I applied** / **Not interested** buttons (then **Interviewing**,
**Offer**, **Rejected**). A button opens a prefilled GitHub issue titled
`track: <job id> <status>`; press *Create* and the Track workflow records it,
commits, and closes the issue. Only issues opened by the repo owner are
processed.

## Drafts

`draft.py` writes `data/drafts/<id>.json` for jobs scoring `draft_min_score`
or more: which of your skills to lead with, tools the posting names that your
profile doesn't, questions the form is likely to ask (sponsorship, work
authorization, salary, clearance, EEO), and a short cover letter. The letter
uses only the facts in `config.json` → `candidate`, so keep that block true.
Drafts contain no phone or email because the repo and site are public.

## How a job gets listed

`scripts/scan.py` pulls from the sources in `config/config.json` (`sources`):

| Source | What it covers |
| --- | --- |
| `remotive`, `remoteok`, `jobicy`, `himalayas`, `weworkremotely` | Remote-only boards (public APIs / RSS) |
| `workingnomads` | Remote board (public API) |
| `hackernews` | Remote posts in the latest Hacker News "Who is hiring?" thread |
| `greenhouse`, `lever`, `ashby` | Company career pages listed in `greenhouse_boards` / `lever_boards` / `ashby_boards` |
| `jobot` | Jobot search (logs in with `JOBOT_EMAIL` / `JOBOT_PASSWORD` when set) |
| `arbeitnow`, `themuse`, `dice`, `ziprecruiter`, `roberthalf` | Older sources, off by default (Europe-only, blocked, or no results) |

Each job is then scored out of 100 (weights in `config.json` → `profile`):

1. **Role gate:** the title must read as a software role (backend, Java, full stack,
   platform, staff ...) and must not contain a `title_exclude` term. Fail → 0.
2. **Location gate:** remote and open to the US, or on-site/hybrid in `local_terms`
   (Tampa Bay / Orlando). Jobs limited to other countries → 0.
3. **Points:** +25 base, weighted `skills` up to `skills_cap`, +10 senior titles,
   +20 remote / +10 local, up to +10 for salary, minus `title_penalties` for
   adjacent roles and stacks (DevOps, Go, Ruby, .NET ...), which are listed but
   ranked lower. Contract / freelance roles are tagged.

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
