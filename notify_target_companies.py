#!/usr/bin/env python3
"""
notify_target_companies.py
--------------------------
Standalone runner for the second GitHub Actions workflow.
Scrapes the target companies listed in target_companies.yaml across:
  - Workday (Cisco, PayPal, Micron, Red Hat, eBay main, Humana main)
  - Oracle Cloud HCM (JP Morgan, Oracle, Ford Motors, Navy Federal, Pearson, BDO USA)
  - Eightfold AI (Microsoft, Qualcomm, Lam Research, New York Life)
  - Apple Careers (Apple)
  - Avature (Deloitte US, Kyndryl, Slalom)
  - SAP SuccessFactors (EY)
  - Jobvite (Nutanix)
  - TalentBrew (Arm, Optum)

Persists:
  - last_run_targets.txt       (time window for timestamped APIs)
  - seen_target_jobs.json      (deduplication cache so date-only/HTML boards never spam)

On the very first run (when seen_target_jobs.json does not exist yet),
date-only/HTML boards seed the cache without sending a flood of older jobs to Slack.
Timestamped boards (Workday, Eightfold, Apple) still notify recent postings normally.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml

ROOT_DIR = Path(__file__).parent
sys.path.insert(0, str(ROOT_DIR / "src"))

from job_resume_agent.enterprise_boards import (
    AppleJobExtractor,
    AvatureJobExtractor,
    EightfoldJobExtractor,
    JobviteJobExtractor,
    OracleCloudJobExtractor,
    SuccessFactorsJobExtractor,
    TalentBrewJobExtractor,
)
from job_resume_agent.greenhouse import GreenhouseJobExtractor, get_target_region
from job_resume_agent.models import JobPosting
from job_resume_agent.slack_notifier import send_slack_notification
from run_workday_jobs import WorkdayUrlScanner, parse_workday_url

SLACK_WEBHOOK_URL = os.environ.get("SLACK_WEBHOOK_URL", "").strip()
SLACK_INDIA_WEBHOOK_URL = os.environ.get("SLACK_INDIA_WEBHOOK_URL", "").strip()
CONFIG_FILE = Path(os.environ.get("TARGET_COMPANIES_YAML", ROOT_DIR / "target_companies.yaml"))
LAST_RUN_FILE = ROOT_DIR / "last_run_targets.txt"
SEEN_JOBS_FILE = ROOT_DIR / "seen_target_jobs.json"
DEFAULT_HOURS = 1.0
MAX_WORKERS = 12
MAX_SEEN_URLS = 20000
NOTIFY_ON_EMPTY = False

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
)
log = logging.getLogger(__name__)


def compute_hours_since_last_run() -> float:
    if not LAST_RUN_FILE.exists():
        return DEFAULT_HOURS
    try:
        raw = LAST_RUN_FILE.read_text(encoding="utf-8").strip()
        last_run = datetime.fromisoformat(raw)
        if last_run.tzinfo is None:
            last_run = last_run.replace(tzinfo=timezone.utc)
        elapsed = (datetime.now(tz=timezone.utc) - last_run).total_seconds() / 3600.0
        return max(0.25, min(elapsed, 24.0))
    except (ValueError, OSError):
        return DEFAULT_HOURS


def load_seen_urls() -> tuple[set[str], bool]:
    """Return (seen_urls, is_first_run)."""
    if not SEEN_JOBS_FILE.exists():
        return set(), True
    try:
        data = json.loads(SEEN_JOBS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {str(u) for u in data if u}, False
    except Exception as exc:
        log.warning("Could not parse %s: %s", SEEN_JOBS_FILE, exc)
    return set(), False


def save_seen_urls(seen: list[str]) -> None:
    # Keep deterministic order and cap file size
    deduped = list(dict.fromkeys(seen))[-MAX_SEEN_URLS:]
    SEEN_JOBS_FILE.write_text(json.dumps(deduped, indent=2), encoding="utf-8")


def load_config(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def dedupe_jobs(jobs: list[JobPosting]) -> list[JobPosting]:
    seen: set[str] = set()
    unique: list[JobPosting] = []
    for job in jobs:
        key = job.url or f"{job.company} | {job.title} | {job.location}"
        if key not in seen:
            seen.add(key)
            unique.append(job)
    return unique


def main() -> None:
    run_at = datetime.now(tz=timezone.utc)
    hours = compute_hours_since_last_run()
    seen_urls, is_first_run = load_seen_urls()
    cfg = load_config(CONFIG_FILE)

    log.info("=== Target companies scan started at %s UTC ===", run_at.strftime("%Y-%m-%d %H:%M:%S"))
    log.info("Scrape window: %.2f hours | Existing seen URLs: %d | First run: %s", hours, len(seen_urls), is_first_run)

    if not SLACK_WEBHOOK_URL:
        log.warning("SLACK_WEBHOOK_URL is not set. USA Slack notifications will be skipped.")
    if not SLACK_INDIA_WEBHOOK_URL:
        log.warning("SLACK_INDIA_WEBHOOK_URL is not set. India Slack notifications will be skipped.")

    tasks: list[tuple[str, bool, callable]] = []

    # 1. Workday (timestamped — safe to notify on first run)
    wd_entries = cfg.get("workday") or []
    wd_feeds = []
    for entry in wd_entries:
        if entry and entry.get("enabled", True) is not False and entry.get("name") and entry.get("url"):
            wd_feeds.append(parse_workday_url(entry["name"], entry["url"]))
    if wd_feeds:
        tasks.append((
            f"WD:{len(wd_feeds)} feeds",
            True,
            lambda feeds=wd_feeds: WorkdayUrlScanner(
                posted_within_hours=hours,
                page_size=20,
                max_pages=10,
            ).collect(feeds),
        ))

    # 2. Oracle Cloud HCM (date-only PostedDate — seed on first run)
    for entry in cfg.get("oracle_cloud") or []:
        if not entry or entry.get("enabled", True) is False:
            continue
        name = entry["name"]
        extractor = OracleCloudJobExtractor(
            name,
            entry["host"],
            entry["site_number"],
            posted_within_hours=hours,
        )
        tasks.append((f"ORC:{name}", False, lambda ex=extractor: ex.collect(seen_urls=seen_urls)))

    # 3. Eightfold AI (timestamped — safe to notify on first run)
    for entry in cfg.get("eightfold") or []:
        if not entry or entry.get("enabled", True) is False:
            continue
        name = entry["name"]
        extractor = EightfoldJobExtractor(
            name,
            entry["base_url"],
            entry["domain"],
            posted_within_hours=hours,
        )
        tasks.append((f"EF:{name}", True, lambda ex=extractor: ex.collect(seen_urls=seen_urls)))

    # 4. Apple Careers (timestamped — safe to notify on first run)
    apple_cfg = cfg.get("apple") or {}
    if apple_cfg.get("enabled", False):
        apple_ex = AppleJobExtractor(
            posted_within_hours=hours,
            max_pages=int(apple_cfg.get("max_pages", 5)),
        )
        tasks.append(("APPLE:Apple", True, lambda ex=apple_ex: ex.collect(seen_urls=seen_urls)))

    # 5. Avature (HTML — seed on first run)
    for entry in cfg.get("avature") or []:
        if not entry or entry.get("enabled", True) is False:
            continue
        name = entry["name"]
        extractor = AvatureJobExtractor(
            name,
            entry["search_url"],
            max_pages=int(entry.get("max_pages", 3)),
        )
        tasks.append((f"AV:{name}", False, lambda ex=extractor: ex.collect(seen_urls=seen_urls)))

    # 6. SAP SuccessFactors (HTML — seed on first run)
    for entry in cfg.get("successfactors") or []:
        if not entry or entry.get("enabled", True) is False:
            continue
        name = entry["name"]
        extractor = SuccessFactorsJobExtractor(
            name,
            entry["search_url"],
            max_pages=int(entry.get("max_pages", 4)),
        )
        tasks.append((f"SF:{name}", False, lambda ex=extractor: ex.collect(seen_urls=seen_urls)))

    # 7. Jobvite (HTML — seed on first run)
    for entry in cfg.get("jobvite") or []:
        if not entry or entry.get("enabled", True) is False:
            continue
        name = entry["name"]
        extractor = JobviteJobExtractor(name, entry["jobs_url"])
        tasks.append((f"JV:{name}", False, lambda ex=extractor: ex.collect(seen_urls=seen_urls)))

    # 8. TalentBrew (HTML — seed on first run)
    for entry in cfg.get("talentbrew") or []:
        if not entry or entry.get("enabled", True) is False:
            continue
        name = entry["name"]
        extractor = TalentBrewJobExtractor(
            name,
            entry["search_url"],
            entry["base_url"],
            max_pages=int(entry.get("max_pages", 3)),
        )
        tasks.append((f"TB:{name}", False, lambda ex=extractor: ex.collect(seen_urls=seen_urls)))

    jobs_to_notify: list[JobPosting] = []
    all_seen_list = list(seen_urls)
    failures: list[tuple[str, str]] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        future_meta = {
            executor.submit(fn): (label, notify_on_first_run)
            for label, notify_on_first_run, fn in tasks
        }
        for future in concurrent.futures.as_completed(future_meta):
            label, notify_on_first_run = future_meta[future]
            try:
                found = future.result()
            except Exception as exc:
                failures.append((label, str(exc)))
                log.warning("  ✗  %-22s  →  ERROR: %s", label, exc)
                continue

            if not found:
                log.info("  –  %-22s  →  0 new jobs", label)
                continue

            for job in found:
                if job.url:
                    all_seen_list.append(job.url)

            if is_first_run and not notify_on_first_run:
                log.info("  •  %-22s  →  seeded %d URL(s) (first run)", label, len(found))
            else:
                log.info("  ✓  %-22s  →  %d job(s)", label, len(found))
                jobs_to_notify.extend(found)

    jobs_to_notify = dedupe_jobs(jobs_to_notify)
    usa_jobs = [j for j in jobs_to_notify if get_target_region(j.location or "") == "USA"]
    india_jobs = [j for j in jobs_to_notify if j.region == "INDIA"]

    log.info(
        "Total new target jobs to notify: %d (%d USA, %d India) | Errors: %d",
        len(jobs_to_notify),
        len(usa_jobs),
        len(india_jobs),
        len(failures),
    )

    out_dir = ROOT_DIR / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "target_jobs.json"
    json_path.write_text(
        json.dumps([j.model_dump() for j in jobs_to_notify], indent=2, default=str),
        encoding="utf-8",
    )
    csv_path = out_dir / "target_jobs.csv"
    GreenhouseJobExtractor(posted_within_hours=hours).write_csv(jobs_to_notify, csv_path)
    log.info("Saved JSON → %s", json_path.resolve())
    log.info("Saved CSV  → %s", csv_path.resolve())

    if SLACK_WEBHOOK_URL:
        log.info("Sending USA Slack notification (%d jobs)...", len(usa_jobs))
        ok = send_slack_notification(usa_jobs, SLACK_WEBHOOK_URL, notify_on_empty=NOTIFY_ON_EMPTY)
        if ok:
            log.info("✅ USA Slack notification sent successfully.")
        else:
            log.error("❌ USA Slack notification failed.")

    if SLACK_INDIA_WEBHOOK_URL:
        log.info("Sending India Slack notification (%d jobs)...", len(india_jobs))
        ok_india = send_slack_notification(india_jobs, SLACK_INDIA_WEBHOOK_URL, notify_on_empty=NOTIFY_ON_EMPTY)
        if ok_india:
            log.info("✅ India Slack notification sent successfully.")
        else:
            log.error("❌ India Slack notification failed.")

    save_seen_urls(all_seen_list)
    LAST_RUN_FILE.write_text(run_at.isoformat(), encoding="utf-8")
    log.info("Saved %s and %s", LAST_RUN_FILE.name, SEEN_JOBS_FILE.name)
    log.info("=== Target companies scan complete ===")


if __name__ == "__main__":
    main()
