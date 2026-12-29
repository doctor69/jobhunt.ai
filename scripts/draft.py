#!/usr/bin/env python3
from __future__ import annotations
"""
Free application drafts for strong matches (no paid API).

For every listed job scoring at least config["draft_min_score"] this writes
data/drafts/<job id>.json with:
  - cover_letter   : a short letter built only from the facts in
                     config["candidate"] and the job posting itself
  - lead_with      : the candidate's skills the posting asks for, to put
                     first on the resume
  - gaps           : tools the posting names that the candidate profile
                     doesn't list (worth a line if true, otherwise skip)
  - questions      : things the form is likely to ask that only the
                     candidate can answer (work authorization, sponsorship,
                     salary, clearance, relocation, demographics)

Drafts never contain phone numbers or email addresses, because this repo and
its Pages site are public. Runs right after scan.py in the Scan workflow.
"""

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from scan import (  # noqa: E402
    DATA_DIR, FINAL_STATUSES, JOBS_PATH, _has_term, load_config, to_plain,
)

DRAFTS_DIR = DATA_DIR / "drafts"

# Tools and practices worth comparing between a posting and the profile
TECH_TERMS = [
    "java", "spring boot", "spring", "kotlin", "scala", "groovy", "python", "go", "golang",
    "node.js", "typescript", "javascript", "react", "angular", "vue", "c#", ".net", "ruby",
    "rails", "php", "rust", "c++", "sql", "postgresql", "mysql", "oracle", "mongodb",
    "dynamodb", "cassandra", "redis", "elasticsearch", "kafka", "rabbitmq", "sqs", "kinesis",
    "spark", "flink", "airflow", "snowflake", "aws", "gcp", "azure", "lambda", "docker",
    "kubernetes", "terraform", "helm", "jenkins", "github actions", "ci/cd", "grpc",
    "graphql", "rest", "microservices", "event-driven", "distributed systems", "datadog",
    "splunk", "prometheus", "grafana", "opentelemetry", "hibernate", "jpa", "maven", "gradle",
    "junit", "linux", "oauth", "payments", "pci", "ledger", "fintech", "banking", "trading",
]

QUESTION_HINTS = [
    (r"sponsor|visa", "Whether you need visa sponsorship"),
    (r"authori[sz]ed to work|work authori[sz]ation|eligible to work|right to work",
     "Whether you're authorized to work in the US"),
    (r"clearance|polygraph|ts/sci|public trust", "Security clearance"),
    (r"relocat", "Whether you'd relocate"),
    (r"on-?site|in[- ]office|hybrid|days a week in", "Whether you can come into an office"),
    (r"salary expectation|desired salary|compensation expectation|expected compensation",
     "Your salary expectation"),
    (r"background check|drug (test|screen)", "Consent to a background check or drug screen"),
    (r"equal opportunity|eeo|veteran|disability|gender|race|ethnicity",
     "Voluntary demographic (EEO) questions, which you can decline"),
    (r"time ?zone|overlap with|core hours|est\b|pst\b|cst\b", "Which hours you can work"),
]

DOMAIN_HOOKS = [
    (r"payment|card|acquir|issuing|merchant", "payments and card networks"),
    (r"bank|lend|credit|loan|ledger|financial services|fintech", "financial services"),
    (r"trading|brokerage|exchange|market data|securities|crypto", "brokerage and trading systems"),
    (r"\bsaas\b|b2b|enterprise", "enterprise SaaS"),
]


def _join(items: list[str]) -> str:
    items = [i for i in items if i]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def build_draft(job: dict, cand: dict) -> dict:
    title = job.get("title", "")
    company = job.get("company", "") or "your team"
    text = " ".join([title, to_plain(job.get("description")), job.get("tags", "") or ""]).lower()

    cand_skills = [s.lower() for s in cand.get("skills", [])]
    asked = [t for t in TECH_TERMS if _has_term(text, t)]
    lead_with = [s for s in cand.get("skills", []) if _has_term(text, s.lower())]
    known = cand_skills + [d.lower() for d in cand.get("domains", [])]
    gaps = [t for t in asked if not any(t in k or k in t for k in known)][:10]

    domains = []
    for pat, dom in DOMAIN_HOOKS:
        if re.search(pat, text) and dom in cand.get("domains", []) and dom not in domains:
            domains.append(dom)

    questions = [label for pat, label in QUESTION_HINTS if re.search(pat, text)]

    companies = _join(cand.get("companies", []))
    top = _join(lead_with[:4]) if lead_with else "backend services in Java and Spring Boot"

    paras = [f"Hi {company} hiring team,"]
    paras.append(
        f"I'm applying for the {title} role. I'm a {cand.get('headline', 'senior backend engineer')}"
        + (f", and I've built backend systems at {companies}." if companies else ".")
    )
    verb = "are" if len(lead_with) > 1 else "is"
    paras.append(f"Your posting asks for {top}, which {verb} the core of the work I do every day.")
    if domains:
        paras.append(f"The role's focus also lines up with my background in {_join(domains)}.")
    if job.get("remote"):
        paras.append(f"I work remotely from {cand.get('location', 'the US')}.")
    tail = "I'd be glad to talk about how I can help."
    if cand.get("portfolio_url"):
        tail = f"You can see more of my work at {cand['portfolio_url']}. " + tail
    paras.append(tail)
    paras.append(f"Thanks,\n{cand.get('name', '')}".strip())

    return {
        "id": job["id"],
        "title": title,
        "company": job.get("company", ""),
        "url": job.get("url", ""),
        "score": job.get("score", 0),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "lead_with": lead_with,
        "gaps": gaps,
        "questions": questions,
        "cover_letter": "\n\n".join(paras),
    }


def main():
    config = load_config()
    cand = config.get("candidate") or {}
    min_score = config.get("draft_min_score", 75)
    if not JOBS_PATH.exists():
        print("No jobs.json yet")
        return
    jobs = json.loads(JOBS_PATH.read_text())
    DRAFTS_DIR.mkdir(parents=True, exist_ok=True)

    listed = {j["id"]: j for j in jobs}
    made = kept = removed = 0
    for j in jobs:
        if j.get("status") in FINAL_STATUSES and (DRAFTS_DIR / f"{j['id']}.json").exists():
            j["draft"] = True
            kept += 1
            continue
        if j.get("score", 0) < min_score or j.get("status") in FINAL_STATUSES:
            j.pop("draft", None)
            continue
        path = DRAFTS_DIR / f"{j['id']}.json"
        if not path.exists():
            path.write_text(json.dumps(build_draft(j, cand), indent=1))
            made += 1
        else:
            kept += 1
        j["draft"] = True

    # Remove drafts for jobs that dropped off the list
    for f in DRAFTS_DIR.glob("*.json"):
        if f.stem not in listed:
            f.unlink()
            removed += 1

    JOBS_PATH.write_text(json.dumps(jobs, indent=1))
    print(f"=== Drafts: {made} new | {kept} kept | {removed} removed ===")


if __name__ == "__main__":
    main()
