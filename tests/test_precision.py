"""Section 10: empty fresh-clone defaults, strict experience parsing, wide-range rejection, strict mode,
Core-skill matching, headline-weighted resume skills, noise filtering and multi-way search titles.
All resume data is fictional."""
import pytest

from conftest import JAVA_SKILLS, make_job, make_pdf
from core import resume_parser, storage
from core.matcher import (MatchRules, card_experience_range, card_experience_skip_reason, classify_experience,
                          is_relevant, match_resume, range_too_senior)

JAVA_BACKEND = [
    "Alex Example", "Associate Software Engineer | Java Backend Developer", "alex@example.com",
    "Summary", "Backend developer building Java, Spring Boot and Kafka microservices with REST APIs and SQL.",
    "Experience", "Associate Software Engineer, Example Tech   Jan 2024 - Present",
    "Built Spring Boot microservices on Kafka; a small React.js admin screen; HTML/CSS; Git.",
    "Code reviews, performance optimization, backup & recovery and on-premises deployment.",
    "Skills",
    "Java, Spring Boot, Microservices, Apache Kafka, REST APIs, SQL, MySQL, Redis, Docker, React.js, HTML, CSS, Git,",
    "Code Reviews, Performance Optimization, Backup & recovery, Hostinger deployment, On-Premises Deployment,",
    "Agile, Stakeholder Management, Problem Solving, Swagger, Postman, JUnit, Maven, Jenkins, AWS, Linux",
]
SAP_SD = [
    "Meera Example", "SAP SD Consultant | S/4HANA", "meera@example.com",
    "Profile", "SAP SD functional consultant (3 years) on S/4HANA: order to cash, pricing and billing.",
    "Skills", "SAP SD, S/4HANA, Order to Cash, Pricing, Billing, Credit Management, Excel",
    "Experience", "SAP SD Consultant, Example Ltd   Jan 2022 - Present",
]


def parse(lines):
    return resume_parser.parse_text("\n".join(lines))


# ------------------------------------------------------------------ fresh clone

def test_fresh_database_starts_with_no_skills_and_no_queries(engine, monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "PROFILE_FILE", tmp_path / "none.json")
    storage.seed_defaults(engine)
    assert storage.get_config(engine, "skills") == []
    assert storage.get_config(engine, "search")["queries"] == []
    assert storage.list_resumes(engine) == []


def test_uploading_a_resume_fills_skills_and_queries(engine, monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "PROFILE_FILE", tmp_path / "none.json")
    storage.seed_defaults(engine)
    parsed = resume_parser.parse_resume(make_pdf(tmp_path / "cv.pdf", JAVA_BACKEND))
    storage.add_resume(engine, "cv.pdf", tmp_path / "cv.pdf", parsed)
    storage.configure_from_resume(engine, None, parsed["suggested_queries"], parsed["experience_years"])
    assert storage.get_config(engine, "skills")[0]["name"] == "Java"
    assert storage.get_config(engine, "search")["queries"][0] == "Java Backend Developer"


# ------------------------------------------------------------------ experience without the word "experience"

@pytest.mark.parametrize("text, decision", [
    ("4+ years in Java and Spring Boot.", "SKIP_EXPERIENCED"),
    ("3-5 yrs building REST APIs.", "SKIP_EXPERIENCED"),
    ("Minimum 4 years with SAP SD.", "SKIP_EXPERIENCED"),
    ("At least 3 years using Selenium.", "SKIP_EXPERIENCED"),
    ("1-2 years in Java.", "SCRAPE_ELIGIBLE"),
    ("2 yrs hands-on Python.", "SCRAPE_ELIGIBLE"),
    ("Worked on projects 2021-2025.", "REVIEW_UNKNOWN"),                       # calendar years
    ("Our company has 30 years in business.", "REVIEW_UNKNOWN"),               # company history
    ("Serving customers for 15 years with pride.", "REVIEW_UNKNOWN"),
    ("A 3 year warranty on laptops.", "REVIEW_UNKNOWN"),
    ("26+ years in banking.", "REVIEW_UNKNOWN"),                                # implausible number
    ("Build microservices in Java.", "REVIEW_UNKNOWN"),
])
def test_experience_without_the_word_experience(text, decision):
    assert classify_experience(text, max_years=2)[0] == decision


# ------------------------------------------------------------------ wide mid-senior ranges

@pytest.mark.parametrize("text, decision", [
    ("2-7 years of experience", "SKIP_EXPERIENCED"),
    ("2-10 yrs in Java", "SKIP_EXPERIENCED"),
    ("2 to 6 years", "SKIP_EXPERIENCED"),
    ("0-2 years of experience", "SCRAPE_ELIGIBLE"),
    ("1-3 years of experience", "SCRAPE_ELIGIBLE"),
    ("2-4 years of experience", "SCRAPE_ELIGIBLE"),
    ("1-4 years of experience", "SCRAPE_ELIGIBLE"),
    ("2-5 years of experience", "SCRAPE_ELIGIBLE"),
    ("0-10 years of experience", "SCRAPE_ELIGIBLE"),
])
def test_wide_ranges_for_two_years(text, decision):
    assert classify_experience(text, max_years=2)[0] == decision


def test_range_rule_scales_with_experience():
    assert range_too_senior(5, 9, 5) and not range_too_senior(5, 8, 5) and not range_too_senior(4, 12, 5)
    assert classify_experience("5-9 years of experience", max_years=5)[0] == "SKIP_EXPERIENCED"
    assert classify_experience("3-7 years of experience", max_years=5)[0] == "SCRAPE_ELIGIBLE"


def test_card_experience_labels():
    assert card_experience_range("2-7 Yrs") == (2, 7) and card_experience_range("2+ years") == (2, None)
    assert card_experience_range("4 Yrs") == (4, 4) and card_experience_range("Not disclosed") is None
    assert card_experience_skip_reason("2-7 Yrs", 2) == "experience 2-7 Yrs is a mid-senior range"
    assert card_experience_skip_reason("3-6 Yrs", 2) == "experience 3-6 Yrs > 2 yrs"
    assert card_experience_skip_reason("2+ years", 2) is None and card_experience_skip_reason("1-4 Yrs", 2) is None


# ------------------------------------------------------------------ strict experience mode

def test_strict_mode_needs_stated_experience():
    unknown = {"experience_decision": "REVIEW_UNKNOWN", "resume_fit": "STRONG_MATCH"}
    assert is_relevant(unknown) and not is_relevant(unknown, strict=True)
    assert is_relevant({"experience_decision": "SCRAPE_ELIGIBLE", "resume_fit": "GOOD_MATCH"}, strict=True)


def test_strict_mode_storage(engine):
    assert storage.save_evaluated(engine, make_job(job_url="https://a/1", experience_decision="REVIEW_UNKNOWN"),
                                  strict=True) is False                 # stored, but FILTERED
    storage.save_evaluated(engine, make_job(job_url="https://a/2", experience_decision="REVIEW_UNKNOWN"))
    storage.save_evaluated(engine, make_job(job_url="https://a/3"))
    assert storage.query_jobs(engine, {})["total"] == 2
    assert storage.query_jobs(engine, {"strict": True})["total"] == 1   # hides unstated experience
    assert storage.export_excel_bytes(engine, {"strict": True})[1] == 1


def test_scrape_context_uses_strict_setting(engine):
    from scrapers import ScrapeContext, SearchOptions

    ctx = ScrapeContext(engine=engine, opts=SearchOptions(strict_experience=True),
                        seen=storage.SeenCache.load(engine))
    assert ctx.save(make_job(job_url="https://b/1", experience_decision="REVIEW_UNKNOWN")) is False
    assert ctx.save(make_job(job_url="https://b/2")) is True


# ------------------------------------------------------------------ Core-skill matching

def test_tool_skills_alone_never_make_a_good_match():
    rules = MatchRules(skills=JAVA_SKILLS + [{"name": "Git", "weight": 1}, {"name": "Docker", "weight": 2},
                                             {"name": "Jira", "weight": 1}, {"name": "Linux", "weight": 1}])
    fit, _, matched = match_resume("Support Engineer", "Git, Docker, Jira and Linux administration.", rules)
    assert fit in ("PARTIAL_MATCH", "LOW_MATCH") and "Java" not in matched
    fit, _, _ = match_resume("Java Developer", "Java, Spring Boot, Docker, Git", rules)
    assert fit in ("GOOD_MATCH", "STRONG_MATCH")


# ------------------------------------------------------------------ resume: Core ranking, noise, cap

def test_java_backend_resume_core_skills():
    skills = parse(JAVA_BACKEND)["skills"]
    weights = {s["name"]: s["weight"] for s in skills}
    for core in ("Java", "Spring Boot", "Microservices", "Apache Kafka", "REST APIs", "SQL"):
        assert weights.get(core) == 3, core
    assert weights.get("React.js", 0) < 3 and weights.get("HTML5 / CSS3", 0) < 3 and weights.get("Git", 0) < 3
    assert [s["name"] for s in skills][:2] == ["Java", "Spring Boot"]


def test_noise_phrases_are_not_skills():
    names = {s["name"].lower() for s in parse(JAVA_BACKEND)["skills"]}
    for noise in ("code reviews", "performance optimization", "backup & recovery", "hostinger deployment",
                  "on-premises deployment", "agile / scrum", "agile", "stakeholder management", "problem solving"):
        assert noise not in names, noise


def test_skills_are_capped_at_15():
    skills = parse(JAVA_BACKEND)["skills"]
    assert len(skills) == resume_parser.MAX_SKILLS == 15
    assert [s["weight"] for s in skills] == sorted((s["weight"] for s in skills), reverse=True)


def test_sap_resume_core_and_custom_domain_skills():
    skills = parse(SAP_SD)["skills"]
    weights = {s["name"]: s["weight"] for s in skills}
    assert weights["SAP SD"] == 3 and weights["SAP S/4HANA"] == 3 and weights["SAP"] < 3
    assert {"Order to Cash", "Pricing", "Billing", "Credit Management"} <= set(weights)


# ------------------------------------------------------------------ multi-way queries

def test_java_backend_queries_are_specific_variations():
    queries = parse(JAVA_BACKEND)["suggested_queries"]
    assert 4 <= len(queries) <= 6
    assert queries[:4] == ["Java Backend Developer", "Java Developer", "Spring Boot Developer", "Backend Developer Java"]
    assert not {"Software Engineer", "Associate Software Engineer"} & set(queries)


def test_sap_sd_queries():
    queries = parse(SAP_SD)["suggested_queries"]
    assert 4 <= len(queries) <= 6
    assert {"SAP SD Consultant", "SAP SD Functional Consultant", "SAP S/4HANA Consultant"} <= set(queries)
    assert "SAP Consultant" not in queries                       # a module title says more


@pytest.mark.parametrize("title, generic", [
    ("Software Engineer", True), ("Associate Software Engineer", True), ("Analyst", True), ("Programmer", True),
    ("Java Developer", False), ("Data Analyst", False), ("SAP SD Consultant", False), ("Backend Developer", False),
])
def test_generic_titles(title, generic):
    assert resume_parser.is_generic_title(title) is generic


def test_generic_titles_kept_when_nothing_specific():
    text = "Sam Example\nSoftware Engineer\nExperience\nSoftware Engineer, Example Co  Jan 2023 - Present"
    assert resume_parser.suggest_queries(text, []) == ["Software Engineer"]
