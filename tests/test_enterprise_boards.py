from datetime import datetime, timezone
from pathlib import Path

from job_resume_agent.enterprise_boards import (
    AppleJobExtractor,
    AvatureJobExtractor,
    EightfoldJobExtractor,
    JobviteJobExtractor,
    OracleCloudJobExtractor,
    SuccessFactorsJobExtractor,
    TalentBrewJobExtractor,
)
from notify_target_companies import load_config


def test_target_companies_yaml_has_expected_sections() -> None:
    cfg = load_config(Path(__file__).parent.parent / "target_companies.yaml")
    assert len(cfg["workday"]) == 6
    assert len(cfg["oracle_cloud"]) == 7  # 6 companies (BDO has Entry + Experienced)
    assert len(cfg["eightfold"]) == 4
    assert cfg["apple"]["enabled"] is True
    assert len(cfg["avature"]) == 3
    assert len(cfg["successfactors"]) == 1
    assert len(cfg["jobvite"]) == 1
    assert len(cfg["talentbrew"]) == 2


def test_oracle_cloud_parse_requisition(monkeypatch) -> None:
    ex = OracleCloudJobExtractor("JP Morgan", "jpmc.fa.oraclecloud.com", "CX_1001")
    monkeypatch.setattr(ex, "_fetch_detail", lambda req_id: "Python and SQL required. 0-2 years experience.")
    today = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")

    job = ex.parse_requisition({
        "Id": "210587260",
        "Title": "Software Engineer II",
        "PrimaryLocation": "Jersey City, NJ, United States",
        "PostedDate": today,
        "JobFamily": "Software Engineering",
    })

    assert job is not None
    assert job.company == "JP Morgan"
    assert job.region == "USA"
    assert job.url == "https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/210587260"


def test_eightfold_parse_position(monkeypatch) -> None:
    ex = EightfoldJobExtractor("Microsoft", "https://apply.careers.microsoft.com", "microsoft.com")
    monkeypatch.setattr(ex, "_fetch_detail", lambda pid: "Bachelor degree. New grad software role.")
    now_ts = datetime.now(tz=timezone.utc).timestamp()

    job = ex.parse_position({
        "id": 1970393557140580,
        "name": "Software Engineer",
        "standardizedLocations": ["Redmond, Washington, United States"],
        "postedTs": now_ts,
        "positionUrl": "/careers/job/1970393557140580",
        "department": "Engineering",
    })

    assert job is not None
    assert job.company == "Microsoft"
    assert job.region == "USA"
    assert job.url == "https://apply.careers.microsoft.com/careers/job/1970393557140580"


def test_apple_parse_result() -> None:
    ex = AppleJobExtractor(posted_within_hours=24.0)
    now_iso = datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z")

    job = ex.parse_result({
        "positionId": "200693720",
        "postingTitle": "Software Engineer, Platform",
        "transformedPostingTitle": "software-engineer-platform",
        "postDateInGMT": now_iso,
        "jobSummary": "Entry level software engineering role.",
        "locations": [{"name": "Cupertino", "countryName": "United States of America"}],
        "team": {"teamName": "Software and Services"},
    })

    assert job is not None
    assert job.company == "Apple"
    assert job.region == "USA"
    assert job.url == "https://jobs.apple.com/en-us/details/200693720/software-engineer-platform"


def test_avature_parse_html_article_and_fallback() -> None:
    ex = AvatureJobExtractor("Deloitte US", "https://apply.deloitte.com/en_US/careers/SearchJobs")
    html = """
    <article class="article--result">
      <h3><a class="link" href="https://apply.deloitte.com/en_US/careers/JobDetail/Software-Engineer/123">Software Engineer</a></h3>
      <div class="article__header__text__subtitle"><span>Atlanta, Georgia, United States</span></div>
    </article>
    """
    rows = ex.parse_html(html, "https://apply.deloitte.com/en_US/careers/SearchJobs")
    assert rows == [("Software Engineer", "https://apply.deloitte.com/en_US/careers/JobDetail/Software-Engineer/123", "Atlanta, Georgia, United States")]

    fallback_html = '<a href="/en_US/careersmarketplace/JobDetail/Data-Engineer/456">Data Engineer</a>'
    rows_fb = ex.parse_html(fallback_html, "https://kyndryl.avature.net/en_US/careersmarketplace/SearchJobs")
    assert rows_fb == [("Data Engineer", "https://kyndryl.avature.net/en_US/careersmarketplace/JobDetail/Data-Engineer/456", "United States")]


def test_successfactors_parse_html() -> None:
    ex = SuccessFactorsJobExtractor("EY", "https://careers.ey.com/ey/search/")
    html = """
    <table><tr class="data-row">
      <td class="colTitle"><a class="jobTitle-link" href="/ey/job/New-York-Data-Engineer/999/">Data Engineer</a></td>
      <td class="colLocation">New York, US, 10001</td>
    </tr></table>
    """
    rows = ex.parse_html(html, "https://careers.ey.com/ey/search/")
    assert rows == [("Data Engineer", "https://careers.ey.com/ey/job/New-York-Data-Engineer/999/", "New York, US, 10001")]


def test_jobvite_parse_html() -> None:
    ex = JobviteJobExtractor("Nutanix", "https://jobs.jobvite.com/nutanix/jobs")
    html = """
    <table><tr>
      <td><a href="/nutanix/job/obXPzfwg">Software Engineer</a></td>
      <td class="jv-job-list-location">San Jose, CA</td>
    </tr></table>
    """
    rows = ex.parse_html(html, "https://jobs.jobvite.com/nutanix/jobs")
    assert rows == [("Software Engineer", "https://jobs.jobvite.com/nutanix/job/obXPzfwg", "San Jose, CA")]


def test_talentbrew_parse_html() -> None:
    ex = TalentBrewJobExtractor("Arm", "https://careers.arm.com/search-jobs?k=software&p={page}", "https://careers.arm.com")
    html = """
    <div id="search-results-list"><ul><li>
      <a href="/job/austin/software-engineer/33099/12345"><h2>Software Engineer</h2></a>
      <span class="job-location">Austin, Texas</span>
    </li></ul></div>
    """
    rows = ex.parse_html(html)
    assert rows == [("Software Engineer", "https://careers.arm.com/job/austin/software-engineer/33099/12345", "Austin, Texas")]
