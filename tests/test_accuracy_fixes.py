"""Section 9 accuracy fixes: Java/full-stack off-stack keywords, hyphen/space-insensitive keywords,
primary-skill titles rated at least GOOD, stop-words in skill sections, and experience rounding."""
import re

import pytest

from conftest import JAVA_SKILLS
from core import resume_parser, storage
from core.matcher import DEFAULT_OFF_STACK_KEYWORDS, MatchRules, keyword_pattern, match_resume, title_skip_reason

SAP_SD = [{"name": "SAP SD", "pattern": r"\bsap\s+sd\b", "weight": 3},
          {"name": "Order to Cash", "pattern": None, "weight": 2},
          {"name": "Pricing", "pattern": None, "weight": 2},
          {"name": "SAP S/4HANA", "pattern": r"\bs\s*/\s*4\s*hana\b", "weight": 3},
          {"name": "Billing", "pattern": None, "weight": 2},
          {"name": "Credit Management", "pattern": None, "weight": 2},
          {"name": "Excel", "pattern": None, "weight": 1}]
REACT = [{"name": "React.js", "pattern": r"\breact(?:\.js|js)?\b", "weight": 3},
         {"name": "JavaScript", "pattern": r"\bjavascript\b", "weight": 3}]


# ------------------------------------------------------------------ off-stack: Java / Spring / React / full stack

def test_new_off_stack_keywords_are_defaults():
    assert {"java", "spring", "spring boot", "react", "angular", "full stack", "fullstack"} <= \
        set(DEFAULT_OFF_STACK_KEYWORDS)


@pytest.mark.parametrize("title", ["Java Developer", "Java Full Stack Developer", "Spring Boot Developer",
                                   "React Developer", "Angular Developer", "Fullstack Engineer"])
def test_sap_profile_skips_java_and_full_stack_spam(title):
    assert title_skip_reason(title, rules=MatchRules(skills=SAP_SD)).startswith("off-stack")


def test_java_profile_keeps_java_and_spring_titles():
    rules = MatchRules(skills=JAVA_SKILLS)
    for title in ("Java Developer", "Spring Boot Developer", "Java Spring Developer", "Spring Developer",
                  "Java Full Stack Developer"):
        assert title_skip_reason(title, rules=rules) is None, title
    assert title_skip_reason("React Developer", rules=rules).startswith("off-stack")


def test_react_profile_keeps_react_titles():          # "JavaScript" must not unlock "java"
    rules = MatchRules(skills=REACT)
    assert title_skip_reason("React Developer", rules=rules) is None
    assert title_skip_reason("Java Developer", rules=rules).startswith("off-stack")


def test_existing_installs_get_new_keywords_once(engine):
    storage.seed_defaults(engine)
    filters = storage.get_config(engine, "filters")
    filters["off_stack_keywords"] = ["php", "sap"]                       # an older install's stored list
    filters.pop("version")
    storage.set_config(engine, "filters", filters)
    storage.seed_defaults(engine)
    upgraded = storage.get_config(engine, "filters")
    assert upgraded["off_stack_keywords"][:2] == ["php", "sap"] and "full stack" in upgraded["off_stack_keywords"]
    assert upgraded["version"] == storage.FILTERS_VERSION
    upgraded["off_stack_keywords"].remove("java")                        # the user removes one...
    storage.set_config(engine, "filters", upgraded)
    storage.seed_defaults(engine)                                        # ...and it stays removed
    assert "java" not in storage.get_config(engine, "filters")["off_stack_keywords"]


# ------------------------------------------------------------------ hyphens / spaces

@pytest.mark.parametrize("keyword, text", [
    ("Order-to-Cash", "Order to Cash"), ("Order to Cash", "order-to-cash"), ("Order to Cash", "Order – to – Cash"),
    ("Procure-to-Pay", "procure to pay process"), ("full stack", "Full-Stack Developer"),
    ("walk-in", "Walk In Drive"),
])
def test_keyword_pattern_ignores_hyphen_vs_space(keyword, text):
    assert re.search(keyword_pattern(keyword), text, re.IGNORECASE)


def test_keyword_pattern_still_word_bounded():
    assert not re.search(keyword_pattern("java"), "javascript developer", re.IGNORECASE)
    assert re.search(keyword_pattern(".net"), "ASP.NET Core", re.IGNORECASE)


def test_custom_skill_with_hyphen_matches_jd():
    rules = MatchRules(skills=SAP_SD)
    _, _, matched = match_resume("SAP SD Consultant", "Own the order-to-cash cycle", rules)
    assert "Order to Cash" in matched


# ------------------------------------------------------------------ title names the primary skill

def test_primary_skill_in_title_is_at_least_good():
    rules = MatchRules(skills=SAP_SD)
    fit, score, _ = match_resume("SAP SD Consultant", "Excel reports for a rollout.", rules)
    assert score < 30 and fit == "GOOD_MATCH"


def test_primary_skill_in_title_needs_a_skill_in_the_jd():
    rules = MatchRules(skills=SAP_SD)
    fit, _, _ = match_resume("SAP SD Consultant", "Great company, apply now.", rules)
    assert fit != "GOOD_MATCH"
    fit, _, _ = match_resume("Billing Analyst", "Pricing and billing", rules)       # primary not in title
    assert fit not in ("GOOD_MATCH", "STRONG_MATCH")


def test_strong_match_is_never_lowered():
    rules = MatchRules(skills=JAVA_SKILLS)
    fit, _, _ = match_resume("Java Developer", "Java, Spring Boot, Microservices, REST APIs, Kafka, MySQL", rules)
    assert fit == "STRONG_MATCH"


# ------------------------------------------------------------------ resume: stop-words

def test_skills_section_drops_generic_words():
    text = "\n".join([
        "Sam Example", "SAP SD Consultant",
        "Skills",
        "Good knowledge of Order-to-Cash, Basic, Strong communication, Experience, Knowledge",
        "Pricing basics | Credit Management | Problem Solving | Hands-on Visio",
        "Experience", "SAP SD Consultant, Example Ltd  Jan 2022 - Present",
    ])
    names = [s["name"] for s in resume_parser.parse_text(text)["skills"]]
    assert {"Order-to-Cash", "Pricing", "Credit Management", "Visio"} <= set(names)
    lowered = {n.lower() for n in names}
    for junk in ("basic", "good", "strong", "knowledge", "experience", "strong communication", "communication",
                 "problem solving", "good knowledge of order-to-cash"):
        assert junk not in lowered, junk


# ------------------------------------------------------------------ experience rounding

@pytest.mark.parametrize("years, expected", [
    (0, 1), (0.2, 1), (1.0, 1), (1.2, 1), (1.3, 2), (1.4, 2), (2.0, 2), (2.25, 2), (2.5, 3), (6.2, 6),
    (6.8, 7), (40, 15),
])
def test_rounded_experience(years, expected):
    assert resume_parser.rounded_experience(years) == expected


def test_configure_from_resume_rounds_fraction_up(engine):
    storage.seed_defaults(engine)
    assert storage.configure_from_resume(engine, None, [], 1.4)["max_experience_years"] == 2
    assert storage.get_config(engine, "search")["max_experience_years"] == 2
