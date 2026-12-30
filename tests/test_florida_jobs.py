import pytest

from notify_florida_jobs import is_florida_location, load_all_workday_feeds


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("Miami, FL", True),
        ("Tampa, FL, United States", True),
        ("Orlando, Florida", True),
        ("Jacksonville, FL 32202", True),
        ("US-FL-Boca Raton", True),
        ("US, FL, St. Petersburg", True),
        ("Remote, Florida, United States", True),
        ("Miami, fl", True),
        ("New York, NY", False),
        ("San Francisco, CA", False),
        ("Austin, TX, United States", False),
        ("Florissant, MO", False),
        ("Miami, OH", False),
        ("Jacksonville, NC", False),
        ("Remote, United States", False),
        ("Remote", False),
        ("Bengaluru, India", False),
        ("Toronto, Canada", False),
        ("Unknown", False),
        ("", False),
        (None, False),
    ],
)
def test_is_florida_location(location, expected) -> None:
    assert is_florida_location(location) is expected


def test_load_all_workday_feeds_merges_both_configs() -> None:
    feeds = load_all_workday_feeds()
    companies = {f.company.lower() for f in feeds}
    # From workday_companies.yaml
    assert "nvidia" in companies
    assert "salesforce" in companies
    # From target_companies.yaml
    assert "cisco" in companies
    assert "paypal" in companies
    assert "micron technologies" in companies
    assert "red hat" in companies
