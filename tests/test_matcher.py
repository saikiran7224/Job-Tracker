import pytest

from conftest import JAVA_SKILLS
from core.matcher import DEFAULT_RULES, MatchRules, classify_experience, evaluate_job, match_resume, title_skip_reason

JAVA = MatchRules(skills=JAVA_SKILLS)


@pytest.mark.parametrize("text, expected", [
    ("We welcome freshers to apply.", "SCRAPE_ELIGIBLE"),
    ("Required: 0-2 years of experience in Java.", "SCRAPE_ELIGIBLE"),
    ("Experience: 1-3 Yrs", "SCRAPE_ELIGIBLE"),
    ("You have 2+ years of experience with Spring Boot.", "SCRAPE_ELIGIBLE"),
    ("Minimum 3 years of experience in backend development.", "SKIP_EXPERIENCED"),
    ("5+ years of experience building microservices.", "SKIP_EXPERIENCED"),
    ("3 to 5 years of experience required.", "SKIP_EXPERIENCED"),
    ("Strong Java skills and a passion for clean code.", "REVIEW_UNKNOWN"),
    ("4+ years of experience preferred.", "REVIEW_UNKNOWN"),
])
def test_classify_experience(text, expected):
    decision, _ = classify_experience(text, max_years=2)
    assert decision == expected


def test_classify_experience_handles_unicode_dashes():
    assert classify_experience("2–4 years of experience", 2)[0] == "SCRAPE_ELIGIBLE"
    assert classify_experience("3—6 years of experience", 2)[0] == "SKIP_EXPERIENCED"


def test_classify_ignores_implausible_company_age():
    decision, _ = classify_experience("Our company has over 100 years of experience serving clients.", 2)
    assert decision == "REVIEW_UNKNOWN"


def test_mandatory_requirement_wins_over_preferred():
    text = "2 years of experience in Java.\n5+ years of experience preferred."
    assert classify_experience(text, 2)[0] == "SCRAPE_ELIGIBLE"


@pytest.mark.parametrize("title", [
    "Senior Java Developer", "Sr. Software Engineer", "Staff Engineer", "Tech Lead - Java",
    "Principal Engineer", "Solution Architect", "Engineering Manager", "Python Developer",
    ".NET Developer", "iOS Engineer", "QA Engineer", "Data Analyst", "Software Engineer III",
    "Java Intern",
])
def test_title_filter_skips_mismatched(title):
    assert title_skip_reason(title, rules=JAVA) is not None


@pytest.mark.parametrize("title", [
    "Java Backend Developer", "Spring Boot Developer", "Associate Software Engineer",
    "Junior Java Developer", "Software Engineer - Backend", "Java/Python Developer",
])
def test_title_filter_keeps_relevant(title):
    assert title_skip_reason(title, rules=JAVA) is None


def test_intern_toggle():
    assert title_skip_reason("Java Intern", allow_intern=True, rules=JAVA) is None
    assert title_skip_reason("Java Intern", rules=JAVA) == "internship title"


def test_match_resume_tiers():
    strong = match_resume(
        "Java Backend Developer",
        "Java, Spring Boot, Microservices, REST APIs, Kafka, MySQL, Docker, Redis, AWS", rules=JAVA,
    )
    assert strong[0] == "STRONG_MATCH" and strong[1] >= 50
    assert "Spring Boot" in strong[2]

    low = match_resume("Sales Executive", "Excellent communication skills.", rules=JAVA)
    assert low == ("LOW_MATCH", 0, "")


def test_match_score_capped_at_100():
    everything = "java spring boot microservices rest api kafka mysql hibernate redis docker aws git junit"
    assert match_resume("Java", everything, rules=JAVA)[1] == 100


def test_starter_skills_are_neutral():
    fit, score, matched = match_resume("Backend Engineer", "REST APIs, PostgreSQL, Docker, AWS, Git")
    assert fit == "STRONG_MATCH" and "SQL" in matched
    assert [name for name, _, _ in DEFAULT_RULES.skills][:2] == ["REST APIs", "SQL"]


def test_evaluate_job_adds_fields():
    job = evaluate_job({"title": "Java Developer", "description": "0-2 years of experience. Spring Boot."},
                       rules=JAVA)
    assert job["experience_decision"] == "SCRAPE_ELIGIBLE"
    assert job["resume_fit"] in ("STRONG_MATCH", "GOOD_MATCH", "PARTIAL_MATCH", "LOW_MATCH")
    assert isinstance(job["match_score"], int)


# ------------------------------------------------------------------ card-level helpers

from core.matcher import card_min_experience, is_fresh, is_relevant, posted_age_days  # noqa: E402,I001


@pytest.mark.parametrize("text, expected", [
    ("3-6 Yrs", 3), ("0-2 Yrs", 0), ("2+ years", 2), ("1 to 3 years", 1), ("5 Yrs", 5),
    ("", None), ("Not disclosed", None),
])
def test_card_min_experience(text, expected):
    assert card_min_experience(text) == expected


@pytest.mark.parametrize("text, expected", [
    ("33 minutes ago", 0), ("6 hours ago", 0), ("Just now", 0), ("Today", 0), ("Yesterday", 1),
    ("1 day ago", 1), ("3 days ago", 3), ("2 weeks ago", 14), ("30+ days ago", 30),
    ("1 month ago", 30), ("", None), ("Few hours ago", 0),
])
def test_posted_age_days(text, expected):
    assert posted_age_days(text) == expected


def test_is_fresh():
    assert is_fresh("6 hours ago", 1) and is_fresh("1 day ago", 1)
    assert not is_fresh("3 days ago", 1) and is_fresh("3 days ago", 3)
    assert is_fresh("", 1)          # unknown age is not rejected


def test_is_relevant():
    assert is_relevant({"experience_decision": "SCRAPE_ELIGIBLE", "resume_fit": "STRONG_MATCH"})
    assert is_relevant({"experience_decision": "REVIEW_UNKNOWN", "resume_fit": "GOOD_MATCH"})
    assert not is_relevant({"experience_decision": "SKIP_EXPERIENCED", "resume_fit": "STRONG_MATCH"})
    assert not is_relevant({"experience_decision": "SCRAPE_ELIGIBLE", "resume_fit": "PARTIAL_MATCH"})
