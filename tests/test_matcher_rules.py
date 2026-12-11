"""Configurable title filters (DB-driven MatchRules) and the tighter Step 1 noise defaults."""
import re

import pytest

from conftest import JAVA_SKILLS
from core.matcher import (
    DEFAULT_IGNORED_GOOGLE_BOARDS, MatchRules, keyword_pattern, match_resume, title_skip_reason,
)

JAVA = MatchRules(skills=JAVA_SKILLS)


@pytest.mark.parametrize("title", [
    "AVP - Java Developer", "Java Trainer", "Faculty - Java Full Stack", "Java Instructor",
    "Online Java Tutor", "Walk-in Drive: Java Developer", "Walk in for Java Developer", "Walkin Java Developer",
])
def test_noise_titles_are_excluded(title):
    assert title_skip_reason(title).startswith("excluded title")


@pytest.mark.parametrize("title", [
    "MERN Stack Developer", "MEAN Stack Developer", "WordPress Developer", "Node.js Developer",
    "Node Developer", "ServiceNow Developer", "Pega Developer", "Guidewire Developer", "Avaloq Developer",
])
def test_off_stack_titles_are_skipped(title):
    assert title_skip_reason(title).startswith("off-stack")


@pytest.mark.parametrize("title", [
    "Java Developer (Node.js a plus)", "Java Full Stack Developer - MEAN/Spring", "Spring Boot + Pega Integration",
    "Software Engineer - Java", "Backend Engineer", "Graduate Engineer Trainee - Java",
])
def test_stack_titles_survive(title):
    assert title_skip_reason(title, rules=JAVA) is None      # your top skills (Java, Spring Boot) protect titles


def test_words_inside_other_words_do_not_match():
    # word boundaries: "mean" must not match "meaningful", "avp" not "savvy"
    assert title_skip_reason("Meaningful Backend Engineer") is None
    assert title_skip_reason("Backend Engineer - Savvy Payments") is None


def test_keyword_pattern_plain_and_regex():
    assert re.search(keyword_pattern("head of"), "Head  of Engineering", re.I)
    assert not re.search(keyword_pattern("lead"), "Leading platform", re.I)
    assert re.search(keyword_pattern(".net"), "Senior .NET Developer", re.I)
    assert re.search(keyword_pattern("c#"), "C# Developer", re.I)
    assert keyword_pattern(r"\bnode(?:\.js)?\b") == r"\bnode(?:\.js)?\b"     # regex passes through


def test_ignored_google_boards_default_and_custom():
    assert DEFAULT_IGNORED_GOOGLE_BOARDS == ["jobrapido", "jobleads", "bebee"]
    rules = MatchRules()
    assert rules.is_ignored_board("Jobrapido.com") and rules.is_ignored_board("JobLeads")
    assert rules.is_ignored_board("BeBee") and not rules.is_ignored_board("LinkedIn")
    assert not MatchRules(ignored_google_boards=[]).is_ignored_board("Jobrapido")


def test_custom_rules_from_config():
    rules = MatchRules.from_config({"skip_title_keywords": ["consultant"], "off_stack_keywords": ["cobol"],
                                    "stack_title_keywords": ["java"]}, None, False)
    assert title_skip_reason("SAP Consultant", rules=rules).startswith("excluded title")
    assert title_skip_reason("Senior Java Developer", rules=rules) is None     # user removed "senior"
    assert title_skip_reason("COBOL Developer", rules=rules).startswith("off-stack")
    assert title_skip_reason("Java COBOL Migration Developer", rules=rules) is None


def test_off_stack_follows_your_resume():
    python = MatchRules(skills=[{"name": "Python", "weight": 3}, {"name": "Django", "weight": 3},
                                {"name": "SQL", "weight": 2}])
    assert title_skip_reason("Python Developer", rules=python) is None            # your own stack
    assert title_skip_reason("Django Backend Engineer", rules=python) is None
    assert title_skip_reason("Node.js Developer", rules=python).startswith("off-stack")
    assert title_skip_reason("Python Developer", rules=JAVA).startswith("off-stack")
    assert title_skip_reason("Java Developer", rules=python).startswith("off-stack")   # Java is not your stack
    assert title_skip_reason("Java Developer", rules=JAVA) is None


def test_custom_skills_drive_matching():
    skills = [{"name": "Go", "pattern": r"\b(?:go|golang)\b", "weight": 3},
              {"name": "gRPC", "pattern": None, "weight": 2}, {"name": "Kafka", "weight": 2}]
    rules = MatchRules(skills=skills)
    fit, score, matched = match_resume("Go Engineer", "Golang services with gRPC and Kafka", rules=rules)
    assert fit == "STRONG_MATCH" and matched == "Go, gRPC, Kafka" and score == 100
    fit, _, _ = match_resume("Java Developer", "Java and Spring", rules=rules)
    assert fit == "LOW_MATCH"


@pytest.mark.parametrize("title", ["Dot NET Core Developer", "DotNet Developer", "Dot Net Full Stack Engineer",
                                   ".NET Developer", "ASP.NET MVC Developer"])
def test_dot_net_titles_are_off_stack_for_other_stacks(title):
    assert title_skip_reason(title, rules=JAVA).startswith("off-stack")


def test_dot_net_titles_kept_for_a_dot_net_resume():
    from core.resume_parser import SKILL_LEXICON
    lexicon = {name: pattern for name, pattern, _ in SKILL_LEXICON}
    dotnet = MatchRules(skills=[{"name": "C#", "pattern": lexicon["C#"], "weight": 3},
                                {"name": ".NET", "pattern": lexicon[".NET"], "weight": 3}])
    for title in ("Dot NET Core Developer", "DotNet Developer", ".NET Developer"):
        assert title_skip_reason(title, rules=dotnet) is None
    assert title_skip_reason("Doting Network Engineer", rules=JAVA) is None      # word boundaries
