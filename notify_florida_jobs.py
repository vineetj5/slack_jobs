#!/usr/bin/env python3
"""
notify_florida_jobs.py
----------------------
Standalone runner for the Florida-only GitHub Actions workflow.

Scans ALL companies from both existing workflows:
  - notify_jobs.py sources:
      * Greenhouse (greenhouse_boards.txt)
      * SmartRecruiters (smartrecruiters_boards.txt)
      * Lever (lever_boards.txt)
      * Ashby (ashby_boards.txt)
      * Workday (workday_companies.yaml)
      * Amazon, Google, Meta
  - notify_target_companies.py sources (target_companies.yaml):
      * Workday (Cisco, PayPal, Micron, Red Hat, eBay main, Humana main)
      * Oracle Cloud HCM (JP Morgan, Oracle, Ford Motors, Navy Federal, Pearson, BDO USA)
      * Eightfold AI (Microsoft, Qualcomm, Lam Research, New York Life)
      * Apple Careers
      * Avature (Deloitte US, Kyndryl, Slalom)
      * SAP SuccessFactors (EY)
      * Jobvite (Nutanix)
      * TalentBrew (Arm, Optum)

Applies the exact same role/experience filters as the existing extractors,
then restricts results strictly to Florida, USA.

Persists:
  - last_run_florida.txt     (incremental time window for timestamped APIs)
  - seen_florida_jobs.json   (deduplication cache for date-only/HTML boards)
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml

ROOT_DIR = Path(__file__).parent
sys.path.insert(0, str(ROOT_DIR / "src"))

from job_resume_agent.amazon import AmazonJobExtractor
from job_resume_agent.ashby import AshbyJobExtractor
from job_resume_agent.enterprise_boards import (
    AppleJobExtractor,
    AvatureJobExtractor,
    EightfoldJobExtractor,
    JobviteJobExtractor,
    OracleCloudJobExtractor,
    SuccessFactorsJobExtractor,
    TalentBrewJobExtractor,
)
from job_resume_agent.google import GoogleJobExtractor
from job_resume_agent.greenhouse import GreenhouseJobExtractor, get_target_region
from job_resume_agent.lever import LeverJobExtractor
from job_resume_agent.meta import MetaJobExtractor
from job_resume_agent.models import JobPosting
from job_resume_agent.slack_notifier import send_slack_notification
from job_resume_agent.smartrecruiters import SmartRecruitersJobExtractor
from run_workday_jobs import WorkdayUrlScanner, load_feeds, parse_workday_url

SLACK_FLORIDA_WEBHOOK_URL = os.environ.get("SLACK_FLORIDA_WEBHOOK_URL", "").strip()
WORKDAY_COMPANIES_YAML = Path(
    os.environ.get("WORKDAY_COMPANIES_YAML", ROOT_DIR / "workday_companies.yaml")
)
TARGET_COMPANIES_YAML = Path(
    os.environ.get("TARGET_COMPANIES_YAML", ROOT_DIR / "target_companies.yaml")
)
LAST_RUN_FILE = ROOT_DIR / "last_run_florida.txt"
SEEN_JOBS_FILE = ROOT_DIR / "seen_florida_jobs.json"
DEFAULT_HOURS = 1.0
MAX_WORKERS = 20
MAX_SEEN_URLS = 20000
NOTIFY_ON_EMPTY = False

_FLORIDA_WORD_RE = re.compile(r"\bflorida\b", re.IGNORECASE)
_FLORIDA_ABBR_RE = re.compile(r"(?:^|[\s,/\-])FL(?:$|[\s,/\-.\d])")
_FLORIDA_COMMA_LOWER_RE = re.compile(
    r",\s*fl(?:\s*,|\s*$|\s+us\b|\s+usa\b|\s+united states\b|\s+\d{5}\b)",
    re.IGNORECASE,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
)
log = logging.getLogger(__name__)


_USA_PREFIX_RE = re.compile(r"(?:^|[\s,/\-])(?:US|USA|United States)(?:$|[\s,/\-])", re.IGNORECASE)


def is_florida_location(location: str | None) -> bool:
    """Return True only when *location* explicitly refers to Florida, USA."""
    if not location:
        return False
    text = location.strip()
    if not text:
        return False
    region = get_target_region(text)
    if region == "INDIA":
        return False
    has_usa_signal = region == "USA" or bool(_USA_PREFIX_RE.search(text))
    if not has_usa_signal:
        return False
    return bool(
        _FLORIDA_WORD_RE.search(text)
        or _FLORIDA_ABBR_RE.search(text)
        or _FLORIDA_COMMA_LOWER_RE.search(text)
    )


def load_boards(filename: str) -> list[str]:
    path = ROOT_DIR / filename
    if not path.exists():
        log.warning("Could not find %s", filename)
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return sorted({line.strip() for line in lines if line.strip()})


def load_target_config(path: Path) -> dict:
    if not path.exists():
        log.warning("Could not find %s", path)
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def load_all_workday_feeds() -> list:
    feeds = []
    if WORKDAY_COMPANIES_YAML.exists():
        feeds.extend(load_feeds(WORKDAY_COMPANIES_YAML))
    cfg = load_target_config(TARGET_COMPANIES_YAML)
    for entry in cfg.get("workday") or []:
        if entry and entry.get("enabled", True) is not False and entry.get("name") and entry.get("url"):
            feeds.append(parse_workday_url(entry["name"], entry["url"]))
    # Deduplicate by API base + facets + search_text
    unique = []
    seen_keys = set()
    for feed in feeds:
        key = (feed.api_base, feed.search_text, json.dumps(feed.applied_facets or {}, sort_keys=True))
        if key not in seen_keys:
            seen_keys.add(key)
            unique.append(feed)
    return unique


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
    deduped = list(dict.fromkeys(seen))[-MAX_SEEN_URLS:]
    SEEN_JOBS_FILE.write_text(json.dumps(deduped, indent=2), encoding="utf-8")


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
    target_cfg = load_target_config(TARGET_COMPANIES_YAML)

    gh_boards = load_boards("greenhouse_boards.txt")
    sr_boards = load_boards("smartrecruiters_boards.txt")
    lv_boards = load_boards("lever_boards.txt")
    as_boards = load_boards("ashby_boards.txt")
    wd_feeds = load_all_workday_feeds()

    log.info("=== Florida job scan started at %s UTC ===", run_at.strftime("%Y-%m-%d %H:%M:%S"))
    log.info(
        "Scrape window: %.2fh | GH=%d SR=%d LV=%d AS=%d WD=%d | Seen=%d | First run=%s",
        hours,
        len(gh_boards),
        len(sr_boards),
        len(lv_boards),
        len(as_boards),
        len(wd_feeds),
        len(seen_urls),
        is_first_run,
    )

    if not SLACK_FLORIDA_WEBHOOK_URL:
        log.warning("SLACK_FLORIDA_WEBHOOK_URL is not set. Florida Slack notifications will be skipped.")

    # (label, notify_on_first_run, callable)
    tasks: list[tuple[str, bool, callable]] = []

    for board in gh_boards:
        tasks.append((f"GH:{board}", True, lambda b=board: GreenhouseJobExtractor(posted_within_hours=hours).collect([b])))
    for board in sr_boards:
        tasks.append((f"SR:{board}", True, lambda b=board: SmartRecruitersJobExtractor(posted_within_hours=hours).collect([b])))
    for board in lv_boards:
        tasks.append((f"LV:{board}", True, lambda b=board: LeverJobExtractor(posted_within_hours=hours).collect([b])))
    for board in as_boards:
        tasks.append((f"AS:{board}", True, lambda b=board: AshbyJobExtractor(posted_within_hours=hours).collect([b])))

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

    tasks.append(("amazon", True, lambda: AmazonJobExtractor(posted_within_hours=hours).collect()))
    tasks.append(("google", True, lambda: GoogleJobExtractor(posted_within_hours=hours).collect()))
    tasks.append(("meta", True, lambda: MetaJobExtractor(posted_within_hours=hours).collect()))

    for entry in target_cfg.get("oracle_cloud") or []:
        if not entry or entry.get("enabled", True) is False:
            continue
        name = entry["name"]
        ex = OracleCloudJobExtractor(name, entry["host"], entry["site_number"], posted_within_hours=hours)
        tasks.append((f"ORC:{name}", False, lambda e=ex: e.collect(seen_urls=seen_urls)))

    for entry in target_cfg.get("eightfold") or []:
        if not entry or entry.get("enabled", True) is False:
            continue
        name = entry["name"]
        ex = EightfoldJobExtractor(name, entry["base_url"], entry["domain"], posted_within_hours=hours)
        tasks.append((f"EF:{name}", True, lambda e=ex: e.collect(seen_urls=seen_urls)))

    apple_cfg = target_cfg.get("apple") or {}
    if apple_cfg.get("enabled", False):
        apple_ex = AppleJobExtractor(posted_within_hours=hours, max_pages=int(apple_cfg.get("max_pages", 5)))
        tasks.append(("APPLE:Apple", True, lambda e=apple_ex: e.collect(seen_urls=seen_urls)))

    for entry in target_cfg.get("avature") or []:
        if not entry or entry.get("enabled", True) is False:
            continue
        name = entry["name"]
        ex = AvatureJobExtractor(name, entry["search_url"], max_pages=int(entry.get("max_pages", 3)))
        tasks.append((f"AV:{name}", False, lambda e=ex: e.collect(seen_urls=seen_urls)))

    for entry in target_cfg.get("successfactors") or []:
        if not entry or entry.get("enabled", True) is False:
            continue
        name = entry["name"]
        ex = SuccessFactorsJobExtractor(name, entry["search_url"], max_pages=int(entry.get("max_pages", 4)))
        tasks.append((f"SF:{name}", False, lambda e=ex: e.collect(seen_urls=seen_urls)))

    for entry in target_cfg.get("jobvite") or []:
        if not entry or entry.get("enabled", True) is False:
            continue
        name = entry["name"]
        ex = JobviteJobExtractor(name, entry["jobs_url"])
        tasks.append((f"JV:{name}", False, lambda e=ex: e.collect(seen_urls=seen_urls)))

    for entry in target_cfg.get("talentbrew") or []:
        if not entry or entry.get("enabled", True) is False:
            continue
        name = entry["name"]
        ex = TalentBrewJobExtractor(
            name,
            entry["search_url"],
            entry["base_url"],
            max_pages=int(entry.get("max_pages", 3)),
        )
        tasks.append((f"TB:{name}", False, lambda e=ex: e.collect(seen_urls=seen_urls)))

    florida_jobs: list[JobPosting] = []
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

            fl_matches = [j for j in found if is_florida_location(j.location)]
            if not fl_matches:
                continue

            for job in fl_matches:
                if job.url:
                    all_seen_list.append(job.url)

            if is_first_run and not notify_on_first_run:
                log.info("  •  %-22s  →  seeded %d Florida URL(s) (first run)", label, len(fl_matches))
            else:
                new_fl = [j for j in fl_matches if not (j.url and j.url in seen_urls)]
                if new_fl:
                    log.info("  ✓  %-22s  →  %d Florida job(s)", label, len(new_fl))
                    florida_jobs.extend(new_fl)

    florida_jobs = dedupe_jobs(florida_jobs)
    log.info(
        "Total new Florida jobs: %d | Errors: %d",
        len(florida_jobs),
        len(failures),
    )

    out_dir = ROOT_DIR / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "florida_jobs.json"
    json_path.write_text(
        json.dumps([j.model_dump() for j in florida_jobs], indent=2, default=str),
        encoding="utf-8",
    )
    csv_path = out_dir / "florida_jobs.csv"
    GreenhouseJobExtractor(posted_within_hours=hours).write_csv(florida_jobs, csv_path)
    log.info("Saved JSON → %s", json_path.resolve())
    log.info("Saved CSV  → %s", csv_path.resolve())

    if SLACK_FLORIDA_WEBHOOK_URL:
        log.info("Sending Florida Slack notification (%d jobs)...", len(florida_jobs))
        ok = send_slack_notification(
            florida_jobs,
            SLACK_FLORIDA_WEBHOOK_URL,
            notify_on_empty=NOTIFY_ON_EMPTY,
        )
        if ok:
            log.info("✅ Florida Slack notification sent successfully.")
        else:
            log.error("❌ Florida Slack notification failed.")
    else:
        log.info("Skipping Florida Slack notification because SLACK_FLORIDA_WEBHOOK_URL is not set.")

    save_seen_urls(all_seen_list)
    LAST_RUN_FILE.write_text(run_at.isoformat(), encoding="utf-8")
    log.info("Saved %s and %s", LAST_RUN_FILE.name, SEEN_JOBS_FILE.name)
    log.info("=== Florida job scan complete ===")


if __name__ == "__main__":
    main()
