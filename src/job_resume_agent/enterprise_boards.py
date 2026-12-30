from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from typing import Iterable
from urllib.parse import quote, urljoin

import requests
from bs4 import BeautifulSoup

from .config import AppConfig
from .greenhouse import (
    GREENHOUSE_ROLE_TERMS,
    check_experience,
    get_target_region,
    role_matches_title,
    role_matches_title_india,
)
from .models import JobPosting

log = logging.getLogger(__name__)

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/html, */*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

_SEARCH_KEYWORDS: tuple[str, ...] = (
    "software engineer",
    "data engineer",
    "machine learning",
    "data scientist",
    "backend engineer",
    "full stack",
)


def _html_to_text(raw_html: str | None) -> str:
    if not raw_html:
        return ""
    return BeautifulSoup(raw_html, "html.parser").get_text(" ", strip=True)


def _title_and_region_match(
    title: str,
    location: str,
    role_terms: list[str],
) -> str | None:
    region = get_target_region(location)
    if not region:
        return None
    if region == "INDIA":
        return region if role_matches_title_india(title) else None
    return region if role_matches_title(title, role_terms) else None


def _parse_iso_date(value: str | None) -> datetime | None:
    if not value:
        return None
    cleaned = value.strip()
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d", "%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(cleaned, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _within_window(dt: datetime | None, posted_within_hours: float, *, date_only: bool = False) -> bool:
    if dt is None:
        return True
    now = datetime.now(tz=timezone.utc)
    if date_only:
        # Date-only APIs have day granularity; allow up to +24h margin when window <= 24h
        return (now - dt).total_seconds() / 3600.0 <= max(posted_within_hours, 24.0) + 24.0
    return (now - dt).total_seconds() / 3600.0 <= posted_within_hours


class OracleCloudJobExtractor:
    """Scrapes Oracle Cloud HCM Candidate Experience REST endpoints."""

    def __init__(
        self,
        company: str,
        host: str,
        site_number: str,
        *,
        config: AppConfig | None = None,
        role_terms: Iterable[str] = GREENHOUSE_ROLE_TERMS,
        posted_within_hours: float = 24.0,
        limit: int = 50,
        max_pages: int = 4,
    ) -> None:
        self.company = company
        self.host = host.strip().rstrip("/")
        self.site_number = site_number.strip()
        self.config = config or AppConfig()
        self.role_terms = list(dict.fromkeys(role_terms))
        self.posted_within_hours = posted_within_hours
        self.limit = limit
        self.max_pages = max_pages

    def _public_url(self, req_id: str) -> str:
        return (
            f"https://{self.host}/hcmUI/CandidateExperience/en/sites/"
            f"{self.site_number}/job/{req_id}"
        )

    def _fetch_detail(self, req_id: str) -> str:
        url = (
            f"https://{self.host}/hcmRestApi/resources/latest/"
            f"recruitingCEJobRequisitionDetails?onlyData=true&"
            f"finder=ById;Id=%22{req_id}%22,siteNumber={self.site_number}"
        )
        try:
            r = requests.get(
                url,
                headers={**_DEFAULT_HEADERS, "Accept": "application/json"},
                timeout=self.config.request_timeout_seconds,
            )
            if r.status_code != 200:
                return ""
            items = r.json().get("items") or []
            if not items:
                return ""
            item = items[0]
            parts = [
                item.get("ExternalDescriptionStr") or "",
                item.get("ExternalQualificationsStr") or "",
                item.get("ExternalResponsibilitiesStr") or "",
            ]
            return _html_to_text(" ".join(parts))
        except Exception:
            return ""

    def parse_requisition(self, req: dict) -> JobPosting | None:
        title = (req.get("Title") or "").strip()
        req_id = str(req.get("Id") or "").strip()
        if not title or not req_id:
            return None

        location = (req.get("PrimaryLocation") or "Unknown").strip()
        region = _title_and_region_match(title, location, self.role_terms)
        if not region:
            return None

        posted_raw = req.get("PostedDate")
        posted_dt = _parse_iso_date(posted_raw)
        if not _within_window(posted_dt, self.posted_within_hours, date_only=True):
            return None

        short_desc = _html_to_text(
            " ".join(
                str(req.get(k) or "")
                for k in (
                    "ShortDescriptionStr",
                    "ExternalQualificationsStr",
                    "ExternalResponsibilitiesStr",
                )
            )
        )
        description = self._fetch_detail(req_id) or short_desc
        if not check_experience(description, region=region, title=title):
            return None

        posted_iso = posted_dt.isoformat() if posted_dt else (posted_raw or None)
        return JobPosting(
            title=title,
            company=self.company,
            location=location,
            url=self._public_url(req_id),
            description=description,
            source=f"oracle_cloud:{self.host}/{self.site_number}",
            posted_at=posted_iso,
            tags=[req["JobFamily"]] if req.get("JobFamily") else [],
            region=region,
        )

    def collect(self, seen_urls: set[str] | None = None) -> list[JobPosting]:
        jobs: list[JobPosting] = []
        local_seen: set[str] = set()

        for page in range(self.max_pages):
            offset = page * self.limit
            url = (
                f"https://{self.host}/hcmRestApi/resources/latest/"
                f"recruitingCEJobRequisitions?onlyData=true&"
                f"expand=requisitionList.secondaryLocations&"
                f"finder=findReqs;siteNumber={self.site_number},"
                f"limit={self.limit},offset={offset},sortBy=POSTING_DATES_DESC"
            )
            try:
                r = requests.get(
                    url,
                    headers={**_DEFAULT_HEADERS, "Accept": "application/json"},
                    timeout=self.config.request_timeout_seconds,
                )
                if r.status_code != 200:
                    log.warning("%s (Oracle Cloud) returned HTTP %s", self.company, r.status_code)
                    break
                items = r.json().get("items") or []
                rows = items[0].get("requisitionList") or [] if items else []
            except Exception as exc:
                log.warning("%s (Oracle Cloud) request failed: %s", self.company, exc)
                break

            if not rows:
                break

            oldest_on_page: datetime | None = None
            for req in rows:
                req_id = str(req.get("Id") or "").strip()
                pub_url = self._public_url(req_id) if req_id else ""
                posted_dt = _parse_iso_date(req.get("PostedDate"))
                if posted_dt and (oldest_on_page is None or posted_dt < oldest_on_page):
                    oldest_on_page = posted_dt
                if not pub_url or pub_url in local_seen or (seen_urls and pub_url in seen_urls):
                    continue
                job = self.parse_requisition(req)
                if job:
                    local_seen.add(pub_url)
                    jobs.append(job)

            if oldest_on_page and not _within_window(oldest_on_page, self.posted_within_hours, date_only=True):
                break
            if len(rows) < self.limit:
                break

        return jobs


class EightfoldJobExtractor:
    """Scrapes Eightfold AI PCSX JSON search & detail endpoints."""

    def __init__(
        self,
        company: str,
        base_url: str,
        domain: str,
        *,
        config: AppConfig | None = None,
        role_terms: Iterable[str] = GREENHOUSE_ROLE_TERMS,
        posted_within_hours: float = 24.0,
        search_keywords: Iterable[str] = _SEARCH_KEYWORDS,
        max_pages: int = 2,
        request_delay_seconds: float = 1.2,
    ) -> None:
        self.company = company
        self.base_url = base_url.strip().rstrip("/")
        self.domain = domain.strip()
        self.config = config or AppConfig()
        self.role_terms = list(dict.fromkeys(role_terms))
        self.posted_within_hours = posted_within_hours
        self.search_keywords = list(search_keywords)
        self.max_pages = max_pages
        self.request_delay_seconds = request_delay_seconds

    def _get_with_retry(self, url: str, params: dict) -> requests.Response | None:
        for attempt in range(2):
            r = requests.get(
                url,
                params=params,
                headers={**_DEFAULT_HEADERS, "Accept": "application/json"},
                timeout=self.config.request_timeout_seconds,
            )
            if r.status_code != 429:
                return r
            retry_after = r.headers.get("Retry-After")
            wait_s = float(retry_after) if retry_after and retry_after.isdigit() else 2.5 * (attempt + 1)
            time.sleep(min(wait_s, 10.0))
        return r

    def _fetch_detail(self, position_id: str) -> str:
        url = f"{self.base_url}/api/pcsx/position_details"
        try:
            r = self._get_with_retry(url, {"position_id": position_id, "domain": self.domain})
            if r is None or r.status_code != 200:
                return ""
            data = r.json().get("data") or {}
            return _html_to_text(data.get("jobDescription") or "")
        except Exception:
            return ""

    def parse_position(self, pos: dict) -> JobPosting | None:
        title = (pos.get("name") or "").strip()
        pos_id = str(pos.get("id") or "").strip()
        if not title or not pos_id:
            return None

        locations = pos.get("standardizedLocations") or pos.get("locations") or []
        location = ", ".join(str(x) for x in locations[:2] if x) if locations else "Unknown"
        region = _title_and_region_match(title, location, self.role_terms)
        if not region:
            return None

        posted_ts = pos.get("postedTs") or pos.get("creationTs")
        posted_dt = (
            datetime.fromtimestamp(float(posted_ts), tz=timezone.utc)
            if posted_ts
            else None
        )
        if not _within_window(posted_dt, self.posted_within_hours):
            return None

        description = self._fetch_detail(pos_id)
        if not check_experience(description, region=region, title=title):
            return None

        rel_url = pos.get("positionUrl") or f"/careers/job/{pos_id}"
        job_url = urljoin(f"{self.base_url}/", rel_url.lstrip("/"))
        tags = [pos["department"]] if pos.get("department") else []

        return JobPosting(
            title=title,
            company=self.company,
            location=location,
            url=job_url,
            description=description,
            source=f"eightfold:{self.domain}",
            posted_at=posted_dt.isoformat() if posted_dt else None,
            tags=tags,
            region=region,
        )

    def collect(self, seen_urls: set[str] | None = None) -> list[JobPosting]:
        jobs: list[JobPosting] = []
        local_seen: set[str] = set()

        first_req = True
        for kw in self.search_keywords:
            for page in range(self.max_pages):
                if not first_req and self.request_delay_seconds > 0:
                    time.sleep(self.request_delay_seconds)
                first_req = False
                start = page * 10
                url = f"{self.base_url}/api/pcsx/search"
                try:
                    r = self._get_with_retry(
                        url,
                        {
                            "domain": self.domain,
                            "query": kw,
                            "start": start,
                            "sort_by": "timestamp",
                        },
                    )
                    if r is None or r.status_code != 200:
                        log.warning("%s (Eightfold) returned HTTP %s", self.company, r.status_code if r else "None")
                        break
                    data = r.json().get("data") or {}
                    positions = data.get("positions") or []
                except Exception as exc:
                    log.warning("%s (Eightfold) request failed: %s", self.company, exc)
                    break

                if not positions:
                    break

                all_old = True
                for pos in positions:
                    pos_id = str(pos.get("id") or "").strip()
                    rel_url = pos.get("positionUrl") or f"/careers/job/{pos_id}"
                    job_url = urljoin(f"{self.base_url}/", rel_url.lstrip("/"))
                    posted_ts = pos.get("postedTs") or pos.get("creationTs")
                    posted_dt = (
                        datetime.fromtimestamp(float(posted_ts), tz=timezone.utc)
                        if posted_ts
                        else None
                    )
                    if _within_window(posted_dt, self.posted_within_hours):
                        all_old = False
                    if job_url in local_seen or (seen_urls and job_url in seen_urls):
                        continue
                    job = self.parse_position(pos)
                    if job:
                        local_seen.add(job_url)
                        jobs.append(job)

                if all_old:
                    break

        return jobs


class AppleJobExtractor:
    """Scrapes Apple Careers (jobs.apple.com) via its CSRF + JSON search API."""

    BASE_URL = "https://jobs.apple.com"

    def __init__(
        self,
        *,
        config: AppConfig | None = None,
        role_terms: Iterable[str] = GREENHOUSE_ROLE_TERMS,
        posted_within_hours: float = 24.0,
        search_keywords: Iterable[str] = _SEARCH_KEYWORDS,
        max_pages: int = 5,
    ) -> None:
        self.config = config or AppConfig()
        self.role_terms = list(dict.fromkeys(role_terms))
        self.posted_within_hours = posted_within_hours
        self.search_keywords = list(search_keywords)
        self.max_pages = max_pages

    def _new_session(self) -> requests.Session:
        session = requests.Session()
        session.headers.update(
            {
                **_DEFAULT_HEADERS,
                "Referer": f"{self.BASE_URL}/en-us/search",
            }
        )
        r = session.get(
            f"{self.BASE_URL}/api/v1/CSRFToken",
            timeout=self.config.request_timeout_seconds,
        )
        token = r.headers.get("X-Apple-CSRF-Token") or r.cookies.get("csrf_token")
        if token:
            session.headers["X-Apple-CSRF-Token"] = token
        return session

    def _fetch_detail(self, session: requests.Session, position_id: str) -> str:
        try:
            r = session.get(
                f"{self.BASE_URL}/api/v1/jobDetails/{position_id}",
                params={"locale": "en-us"},
                timeout=self.config.request_timeout_seconds,
            )
            if r.status_code != 200:
                return ""
            res = r.json().get("res") or {}
            return _html_to_text(
                f"{res.get('jobSummary') or ''} {res.get('description') or ''}"
            )
        except Exception:
            return ""

    def parse_result(
        self,
        row: dict,
        session: requests.Session | None = None,
    ) -> JobPosting | None:
        title = (row.get("postingTitle") or "").strip()
        pos_id = str(row.get("positionId") or row.get("id") or "").strip()
        if not title or not pos_id:
            return None

        locs = row.get("locations") or []
        if locs and isinstance(locs[0], dict):
            parts = [
                locs[0].get("name") or locs[0].get("city") or "",
                locs[0].get("stateProvince") or "",
                locs[0].get("countryName") or "",
            ]
            location = ", ".join(p for p in parts if p) or "Unknown"
        else:
            location = "Unknown"

        region = _title_and_region_match(title, location, self.role_terms)
        if not region:
            return None

        posted_raw = row.get("postDateInGMT") or row.get("postingDate")
        posted_dt = _parse_iso_date(posted_raw)
        if not _within_window(posted_dt, self.posted_within_hours):
            return None

        description = (
            self._fetch_detail(session, pos_id)
            if session is not None
            else _html_to_text(row.get("jobSummary") or "")
        )
        if not check_experience(description, region=region, title=title):
            return None

        slug = row.get("transformedPostingTitle") or quote(title.lower().replace(" ", "-"))
        job_url = f"{self.BASE_URL}/en-us/details/{pos_id}/{slug}"
        team = row.get("team") or {}
        tags = [team["teamName"]] if isinstance(team, dict) and team.get("teamName") else []

        return JobPosting(
            title=title,
            company="Apple",
            location=location,
            url=job_url,
            description=description,
            source="apple",
            posted_at=posted_dt.isoformat() if posted_dt else (posted_raw or None),
            tags=tags,
            region=region,
        )

    def collect(self, seen_urls: set[str] | None = None) -> list[JobPosting]:
        jobs: list[JobPosting] = []
        local_seen: set[str] = set()

        try:
            session = self._new_session()
        except Exception as exc:
            log.warning("Apple CSRF handshake failed: %s", exc)
            return []

        for kw in self.search_keywords:
            for page in range(1, self.max_pages + 1):
                payload = {
                    "query": kw,
                    "filters": {},
                    "page": page,
                    "locale": "en-us",
                    "sort": "recent",
                    "format": {
                        "longDate": "MMMM D, YYYY",
                        "mediumDate": "MMM D, YYYY",
                    },
                }
                try:
                    r = session.post(
                        f"{self.BASE_URL}/api/v1/search",
                        json=payload,
                        headers={"Content-Type": "application/json;charset=UTF-8"},
                        timeout=self.config.request_timeout_seconds,
                    )
                    if r.status_code != 200:
                        log.warning("Apple search returned HTTP %s", r.status_code)
                        break
                    data = r.json()
                    res = data.get("res", data)
                    results = res.get("searchResults") or []
                except Exception as exc:
                    log.warning("Apple search failed: %s", exc)
                    break

                if not results:
                    break

                all_old = True
                for row in results:
                    pos_id = str(row.get("positionId") or row.get("id") or "").strip()
                    slug = row.get("transformedPostingTitle") or ""
                    job_url = f"{self.BASE_URL}/en-us/details/{pos_id}/{slug}"
                    posted_dt = _parse_iso_date(row.get("postDateInGMT") or row.get("postingDate"))
                    if _within_window(posted_dt, self.posted_within_hours):
                        all_old = False
                    if job_url in local_seen or (seen_urls and job_url in seen_urls):
                        continue
                    job = self.parse_result(row, session=session)
                    if job:
                        local_seen.add(job_url)
                        jobs.append(job)

                if all_old:
                    break

        return jobs


class AvatureJobExtractor:
    """Scrapes Avature HTML search pages (Deloitte US, Kyndryl, Slalom)."""

    def __init__(
        self,
        company: str,
        search_url: str,
        *,
        config: AppConfig | None = None,
        role_terms: Iterable[str] = GREENHOUSE_ROLE_TERMS,
        max_pages: int = 3,
    ) -> None:
        self.company = company
        self.search_url = search_url.strip()
        self.config = config or AppConfig()
        self.role_terms = list(dict.fromkeys(role_terms))
        self.max_pages = max_pages

    def parse_html(self, html: str, base_url: str) -> list[tuple[str, str, str]]:
        """Return list of (title, url, location) tuples from an Avature search page."""
        soup = BeautifulSoup(html, "html.parser")
        results: list[tuple[str, str, str]] = []
        seen: set[str] = set()

        articles = soup.select("article.article--result")
        if articles:
            for art in articles:
                link = art.select_one("h3 a, a.link[href*='JobDetail']")
                if not link or not link.get("href"):
                    continue
                title = link.get_text(" ", strip=True)
                href = urljoin(base_url, link["href"])
                if not title or href in seen:
                    continue
                seen.add(href)
                subtitle = art.select_one(".article__header__text__subtitle")
                location = subtitle.get_text(" | ", strip=True) if subtitle else "United States"
                results.append((title, href, location))
            return results

        # Fallback for Avature templates without article.article--result (e.g. Kyndryl / Slalom)
        for link in soup.select("a[href*='JobDetail']"):
            href = urljoin(base_url, link.get("href") or "")
            title = link.get_text(" ", strip=True)
            if not title or not href or href in seen or title.lower() in {"apply", "learn more", "view job"}:
                continue
            seen.add(href)
            results.append((title, href, "United States"))
        return results

    def _fetch_detail(self, url: str) -> tuple[str, str]:
        try:
            r = requests.get(
                url,
                headers={"User-Agent": _DEFAULT_HEADERS["User-Agent"]},
                timeout=self.config.request_timeout_seconds,
            )
            if r.status_code != 200:
                return "", ""
            soup = BeautifulSoup(r.text, "html.parser")
            loc_el = soup.select_one(".article__content__view__field__value--location, [data-location]")
            loc_text = loc_el.get_text(" ", strip=True) if loc_el else ""
            main = soup.select_one("main, .article__content") or soup.body
            desc = main.get_text(" ", strip=True) if main else ""
            return loc_text, desc
        except Exception:
            return "", ""

    def collect(self, seen_urls: set[str] | None = None) -> list[JobPosting]:
        jobs: list[JobPosting] = []
        local_seen: set[str] = set()

        for page in range(self.max_pages):
            sep = "&" if "?" in self.search_url else "?"
            url = f"{self.search_url}{sep}jobOffset={page * 25}"
            try:
                r = requests.get(
                    url,
                    headers={"User-Agent": _DEFAULT_HEADERS["User-Agent"]},
                    timeout=self.config.request_timeout_seconds,
                )
                if r.status_code != 200:
                    log.warning("%s (Avature) returned HTTP %s", self.company, r.status_code)
                    break
                rows = self.parse_html(r.text, r.url)
            except Exception as exc:
                log.warning("%s (Avature) failed: %s", self.company, exc)
                break

            if not rows:
                break

            for title, job_url, location in rows:
                if job_url in local_seen or (seen_urls and job_url in seen_urls):
                    continue
                if not role_matches_title(title, self.role_terms) and not role_matches_title_india(title):
                    continue
                detail_loc, description = self._fetch_detail(job_url)
                final_loc = detail_loc or location
                region = _title_and_region_match(title, final_loc, self.role_terms)
                if not region:
                    continue
                if description and not check_experience(description, region=region, title=title):
                    continue
                local_seen.add(job_url)
                jobs.append(
                    JobPosting(
                        title=title,
                        company=self.company,
                        location=final_loc,
                        url=job_url,
                        description=description,
                        source="avature",
                        posted_at=None,
                        tags=[],
                        region=region,
                    )
                )

        return jobs


class SuccessFactorsJobExtractor:
    """Scrapes SAP SuccessFactors RMK search tables (EY)."""

    def __init__(
        self,
        company: str,
        search_url: str,
        *,
        config: AppConfig | None = None,
        role_terms: Iterable[str] = GREENHOUSE_ROLE_TERMS,
        max_pages: int = 4,
    ) -> None:
        self.company = company
        self.search_url = search_url.strip()
        self.config = config or AppConfig()
        self.role_terms = list(dict.fromkeys(role_terms))
        self.max_pages = max_pages

    def parse_html(self, html: str, base_url: str) -> list[tuple[str, str, str]]:
        soup = BeautifulSoup(html, "html.parser")
        results: list[tuple[str, str, str]] = []
        for row in soup.select("tr.data-row"):
            link = row.select_one("a.jobTitle-link")
            if not link or not link.get("href"):
                continue
            title = link.get_text(" ", strip=True)
            href = urljoin(base_url, link["href"])
            loc_el = row.select_one("td.colLocation, span.jobLocation")
            location = loc_el.get_text(" ", strip=True) if loc_el else "Unknown"
            if title and href:
                results.append((title, href, location))
        return results

    def collect(self, seen_urls: set[str] | None = None) -> list[JobPosting]:
        jobs: list[JobPosting] = []
        local_seen: set[str] = set()

        for page in range(self.max_pages):
            sep = "&" if "?" in self.search_url else "?"
            url = f"{self.search_url}{sep}startrow={page * 25}"
            try:
                r = requests.get(
                    url,
                    headers={"User-Agent": _DEFAULT_HEADERS["User-Agent"]},
                    timeout=self.config.request_timeout_seconds,
                )
                if r.status_code != 200:
                    log.warning("%s (SuccessFactors) returned HTTP %s", self.company, r.status_code)
                    break
                rows = self.parse_html(r.text, r.url)
            except Exception as exc:
                log.warning("%s (SuccessFactors) failed: %s", self.company, exc)
                break

            if not rows:
                break

            for title, job_url, location in rows:
                if job_url in local_seen or (seen_urls and job_url in seen_urls):
                    continue
                region = _title_and_region_match(title, location, self.role_terms)
                if not region:
                    continue
                local_seen.add(job_url)
                jobs.append(
                    JobPosting(
                        title=title,
                        company=self.company,
                        location=location,
                        url=job_url,
                        description="",
                        source="successfactors",
                        posted_at=None,
                        tags=[],
                        region=region,
                    )
                )

        return jobs


class JobviteJobExtractor:
    """Scrapes Jobvite HTML job listings (Nutanix)."""

    def __init__(
        self,
        company: str,
        jobs_url: str,
        *,
        config: AppConfig | None = None,
        role_terms: Iterable[str] = GREENHOUSE_ROLE_TERMS,
    ) -> None:
        self.company = company
        self.jobs_url = jobs_url.strip()
        self.config = config or AppConfig()
        self.role_terms = list(dict.fromkeys(role_terms))

    def parse_html(self, html: str, base_url: str) -> list[tuple[str, str, str]]:
        soup = BeautifulSoup(html, "html.parser")
        results: list[tuple[str, str, str]] = []
        seen: set[str] = set()
        for link in soup.select("a[href*='/job/']"):
            href = urljoin(base_url, link.get("href") or "")
            title = link.get_text(" ", strip=True)
            if not title or href in seen or not re.search(r"/job/[A-Za-z0-9]+", href):
                continue
            seen.add(href)
            tr = link.find_parent("tr")
            loc_el = tr.select_one("td.jv-job-list-location") if tr else None
            location = loc_el.get_text(" ", strip=True) if loc_el else "Unknown"
            results.append((title, href, location))
        return results

    def collect(self, seen_urls: set[str] | None = None) -> list[JobPosting]:
        try:
            r = requests.get(
                self.jobs_url,
                headers={"User-Agent": _DEFAULT_HEADERS["User-Agent"]},
                timeout=self.config.request_timeout_seconds,
            )
            if r.status_code != 200:
                log.warning("%s (Jobvite) returned HTTP %s", self.company, r.status_code)
                return []
            rows = self.parse_html(r.text, r.url)
        except Exception as exc:
            log.warning("%s (Jobvite) failed: %s", self.company, exc)
            return []

        jobs: list[JobPosting] = []
        for title, job_url, location in rows:
            if seen_urls and job_url in seen_urls:
                continue
            region = _title_and_region_match(title, location, self.role_terms)
            if not region:
                continue
            jobs.append(
                JobPosting(
                    title=title,
                    company=self.company,
                    location=location,
                    url=job_url,
                    description="",
                    source="jobvite",
                    posted_at=None,
                    tags=[],
                    region=region,
                )
            )
        return jobs


class TalentBrewJobExtractor:
    """Scrapes TalentBrew / Radancy HTML search pages (Arm, Optum/UHG)."""

    def __init__(
        self,
        company: str,
        search_url: str,
        base_url: str,
        *,
        config: AppConfig | None = None,
        role_terms: Iterable[str] = GREENHOUSE_ROLE_TERMS,
        max_pages: int = 3,
    ) -> None:
        self.company = company
        self.search_url = search_url.strip()
        self.base_url = base_url.strip().rstrip("/")
        self.config = config or AppConfig()
        self.role_terms = list(dict.fromkeys(role_terms))
        self.max_pages = max_pages

    def parse_html(self, html: str) -> list[tuple[str, str, str]]:
        soup = BeautifulSoup(html, "html.parser")
        results: list[tuple[str, str, str]] = []
        seen: set[str] = set()

        for link in soup.select("#search-results-list ul li a[href*='/job/'], a[href*='/job/']"):
            href = urljoin(f"{self.base_url}/", link.get("href") or "")
            if not href or href in seen:
                continue
            # Prefer heading text if present inside link
            h_el = link.select_one("h2, h3, .job-title")
            title = h_el.get_text(" ", strip=True) if h_el else link.get_text(" ", strip=True)
            if not title or len(title) < 3:
                continue
            # Extract location from sibling/parent element or URL slug
            container = link.find_parent("li") or link.parent
            loc_el = container.select_one(".job-location, .location") if container else None
            if loc_el:
                location = loc_el.get_text(" ", strip=True)
            else:
                m = re.search(r"/job/([^/]+)/", href)
                location = m.group(1).replace("-", " ").title() if m else "Unknown"
            seen.add(href)
            results.append((title, href, location))
        return results

    def collect(self, seen_urls: set[str] | None = None) -> list[JobPosting]:
        jobs: list[JobPosting] = []
        local_seen: set[str] = set()

        for page in range(1, self.max_pages + 1):
            url = self.search_url.format(page=page)
            try:
                r = requests.get(
                    url,
                    headers={"User-Agent": _DEFAULT_HEADERS["User-Agent"]},
                    timeout=self.config.request_timeout_seconds,
                )
                if r.status_code != 200:
                    log.warning("%s (TalentBrew) returned HTTP %s", self.company, r.status_code)
                    break
                rows = self.parse_html(r.text)
            except Exception as exc:
                log.warning("%s (TalentBrew) failed: %s", self.company, exc)
                break

            if not rows:
                break

            for title, job_url, location in rows:
                if job_url in local_seen or (seen_urls and job_url in seen_urls):
                    continue
                region = _title_and_region_match(title, location, self.role_terms)
                if not region:
                    continue
                local_seen.add(job_url)
                jobs.append(
                    JobPosting(
                        title=title,
                        company=self.company,
                        location=location,
                        url=job_url,
                        description="",
                        source="talentbrew",
                        posted_at=None,
                        tags=[],
                        region=region,
                    )
                )

        return jobs
