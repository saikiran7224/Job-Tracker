"""Pure (no-browser) checks of the Step 2 rule engine against profile.example.json + fictional details."""
import pytest

from apply.assistant import answer_for, load_profile, pick_option, question_to_pattern
from conftest import ROOT

PROFILE = load_profile(ROOT / "profile.example.json")
PROFILE["personal"].update({
    "first_name": "Jane", "last_name": "Doe", "full_name": "Jane Doe", "email": "jane.doe@example.com",
    "phone": "9876543210", "linkedin_url": "https://www.linkedin.com/in/jane-doe-example",
    "current_company": "Example Corp", "city": "Pune",
})
PROFILE["answers"].update({"total_experience": "2", "java_experience": "2", "spring_boot_experience": "2"})


@pytest.mark.parametrize("question, expected", [
    ("First Name", "Jane"),
    ("Last name *", "Doe"),
    ("Full Name", "Jane Doe"),
    ("Name", "Jane Doe"),
    ("Current company name", "Example Corp"),
    ("Email address", "jane.doe@example.com"),
    ("Mobile phone number", "9876543210"),
    ("LinkedIn Profile", "https://www.linkedin.com/in/jane-doe-example"),
    ("How many years of work experience do you have with Java?", "2"),
    ("Years of experience in Spring Boot", "2"),
    ("Total experience (years)", "2"),
    ("Are you willing to relocate?", "Yes"),
    ("Current city", "Pune"),
])
def test_known_answers(question, expected):
    assert answer_for(question, PROFILE) == expected


@pytest.mark.parametrize("question", [
    "Current CTC", "Expected CTC", "What is your notice period?",   # TODO placeholders -> ask user
    "What is your CGPA?",
    "Are you legally authorized to work in the United States?",       # never guess
    "What is your favourite colour?",
])
def test_unknown_or_placeholder_returns_none(question):
    assert answer_for(question, PROFILE) is None


def test_pick_option():
    assert pick_option(["Select", "Yes", "No"], "yes") == "Yes"
    assert pick_option(["0-1 years", "2 years", "3+ years"], "2") == "2 years"
    assert pick_option(["A", "B"], "zzz") is None


def test_learned_pattern_matches_question():
    import re
    pattern = question_to_pattern("Do you have a valid passport? *")
    assert re.search(pattern, "do you have a valid   passport?", re.IGNORECASE)
