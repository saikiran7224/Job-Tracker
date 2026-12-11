"""Resume parsing for non-developer roles (SAP, QA, Data), multi-column PDFs, custom skill
sections, and the dynamic MatchRules built from such resumes. All data is fictional."""
from datetime import date

import pytest

from conftest import make_pdf, make_pdf_blocks
from core import resume_parser
from core.matcher import MatchRules, match_resume, title_skip_reason

TODAY = date(2026, 12, 1)

SAP_LINES = [
    "Priya Example", "SAP FICO Consultant | S/4HANA Finance", "priya@example.com | +91 98765 43210",
    "Summary", "6+ years of SAP experience in FI/CO implementations, rollouts and support.",
    "Technical Skills", "SAP FICO, S/4HANA, Asset Accounting, Bank Reconciliation, GST Configuration",
    "Experience", "Senior SAP FICO Consultant, Example Ltd   Jan 2021 - Present",
    "SAP FI Consultant at Sample Corp   Jun 2018 - Dec 2020", "Education", "B.Com, Example University",
]
SAP_FUNCTIONAL_LINES = [
    "Arjun Example", "SAP Functional Consultant (SD / MM)", "arjun@example.com",
    "Profile", "Functional consultant with 4 years in SAP SD and SAP MM on S/4HANA.",
    "Core Competencies", "Order to Cash | Procure to Pay | Pricing | Requirements Gathering | UAT",
    "Work Experience", "SAP SD Consultant - Example Systems   Aug 2022 - Present",
]
QA_LINES = [
    "Ravi Example", "QA Automation Engineer", "ravi@example.com",
    "Skills: Selenium, TestNG, Java, API Testing, Postman, Manual Testing, Katalon Studio",
    "Experience", "QA Engineer - Example Tech   03/2020 - Present",
    "Wrote regression test cases and automated 400+ test scripts with Selenium WebDriver.",
]
DATA_LINES = [
    "Anita Example", "Data Analyst", "anita@example.com",
    "4 years of experience in data analytics with Power BI, SQL, Excel and Tableau.",
    "Key Skills", "Power BI | DAX | SQL | Excel | Tableau | Python | Alteryx",
    "Experience", "Data Analyst, Example Inc   Feb 2021 - Present",
]


def parse(tmp_path, lines, name="cv.pdf"):
    return resume_parser.parse_resume(make_pdf(tmp_path / name, lines), today=TODAY)


def names(parsed):
    return [s["name"] for s in parsed["skills"]]


def rules_for(parsed):
    return MatchRules(skills=parsed["skills"], target_titles=parsed["suggested_queries"])


# ------------------------------------------------------------------ SAP

def test_sap_fico_resume(tmp_path):
    parsed = parse(tmp_path, SAP_LINES)
    assert names(parsed)[0] == "SAP FICO"                        # specific module ranks above generic SAP
    assert {"SAP FICO", "SAP S/4HANA", "SAP"} <= set(names(parsed))
    custom = {s["name"]: s for s in parsed["skills"] if s["pattern"] is None}
    assert {"Asset Accounting", "Bank Reconciliation", "GST Configuration"} <= set(custom)   # section fallback
    assert all(s["weight"] == 2 for s in custom.values())
    assert parsed["experience_years"] == 6.0
    assert parsed["suggested_queries"][0] == "SAP FICO Consultant"
    assert "Senior SAP FICO Consultant" in parsed["suggested_queries"]
    assert not any("Developer" in q for q in parsed["suggested_queries"])


def test_sap_functional_resume(tmp_path):
    parsed = parse(tmp_path, SAP_FUNCTIONAL_LINES)
    assert {"SAP SD", "SAP MM", "SAP Functional", "Requirements Gathering", "UAT"} <= set(names(parsed))
    assert {"Order to Cash", "Procure to Pay", "Pricing"} <= set(names(parsed))
    assert "SAP Functional Consultant" in parsed["suggested_queries"]
    assert "SAP SD Consultant" in parsed["suggested_queries"]


def test_sap_profile_never_blocks_sap_titles(tmp_path):
    rules = rules_for(parse(tmp_path, SAP_LINES))
    for title in ("SAP FICO Consultant", "SAP Functional Consultant", "SAP S/4HANA Finance Consultant"):
        assert title_skip_reason(title, rules=rules) is None, title
    assert title_skip_reason("Android Developer", rules=rules)
    fit, score, matched = match_resume("SAP FICO Consultant", "S/4HANA FICO, asset accounting, bank reconciliation",
                                       rules)
    assert fit == "STRONG_MATCH" and "SAP FICO" in matched and "Asset Accounting" in matched


# ------------------------------------------------------------------ QA

def test_qa_resume(tmp_path):
    parsed = parse(tmp_path, QA_LINES)
    assert {"QA / Quality Assurance", "Selenium", "TestNG", "API Testing", "Manual Testing"} <= set(names(parsed))
    assert "Katalon Studio" in names(parsed)
    assert parsed["experience_years"] == pytest.approx(6.8)
    assert parsed["suggested_queries"][0] == "QA Automation Engineer"
    assert {"QA Engineer", "Automation Test Engineer"} <= set(parsed["suggested_queries"])
    assert 4 <= len(parsed["suggested_queries"]) <= 6


def test_qa_profile_keeps_qa_and_testing_titles(tmp_path):
    rules = rules_for(parse(tmp_path, QA_LINES))
    for title in ("QA Automation Engineer", "SDET", "Software Test Engineer", "Manual Testing Engineer"):
        assert title_skip_reason(title, rules=rules) is None, title
    fit, _, _ = match_resume("QA Automation Engineer", "Selenium WebDriver, TestNG, API testing with Postman", rules)
    assert fit == "STRONG_MATCH"


# ------------------------------------------------------------------ Data

def test_data_analyst_resume(tmp_path):
    parsed = parse(tmp_path, DATA_LINES)
    assert names(parsed)[:2] == ["Data Analysis", "Power BI"]
    assert {"Tableau", "SQL", "Excel", "DAX", "Alteryx"} <= set(names(parsed))
    assert parsed["experience_years"] == 4.0
    assert parsed["suggested_queries"][:2] == ["Data Analyst", "Power BI Developer"]


def test_data_profile_keeps_data_analyst_titles(tmp_path):
    rules = rules_for(parse(tmp_path, DATA_LINES))
    assert title_skip_reason("Data Analyst", rules=rules) is None
    assert title_skip_reason("Power BI Developer", rules=rules) is None
    assert title_skip_reason("Python Data Analyst", rules=rules) is None


def test_java_profile_still_blocks_other_stacks():
    rules = MatchRules(skills=[{"name": "Java", "weight": 3}, {"name": "Spring Boot", "weight": 3}],
                       target_titles=["Java Developer"])
    for title in ("SAP FICO Consultant", "QA Engineer", "Data Analyst", "Dot NET Core Developer"):
        assert title_skip_reason(title, rules=rules), title


def test_target_titles_protect_seniority_words():
    rules = MatchRules(skills=[{"name": "Selenium", "weight": 3}], target_titles=["QA Lead"])
    assert title_skip_reason("QA Lead", rules=rules) is None
    assert title_skip_reason("Senior QA Engineer", rules=rules)          # "senior" still excluded


# ------------------------------------------------------------------ layout + sections

def test_two_column_resume_reads_each_column_in_order(tmp_path):
    pdf = make_pdf_blocks(tmp_path / "two_col.pdf", [
        (40, 770, ["Kiran Example", "DevOps Engineer"]),                              # full-width header
        (40, 700, ["SKILLS", "Terraform", "Ansible", "Kubernetes", "Jenkins", "AWS", "Linux"]),
        (230, 700, ["EXPERIENCE", "DevOps Engineer, Example Cloud", "Mar 2022 - Present",
                    "Built CI/CD pipelines and Terraform modules for 30 services."]),
        (230, 560, ["EDUCATION", "B.Tech, Example Institute"]),
    ])
    text = resume_parser.extract_text(pdf)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    assert lines[0] == "Kiran Example"
    assert lines.index("Linux") < lines.index("EXPERIENCE")           # left column fully before the right
    assert "DevOps Engineer, Example Cloud" in lines                  # columns not interleaved line by line
    parsed = resume_parser.parse_text(text, today=TODAY)
    assert {"Terraform", "Ansible", "Kubernetes", "CI/CD"} <= set(names(parsed))
    assert parsed["suggested_queries"][0] == "DevOps Engineer"


def test_reading_order_single_column_is_top_to_bottom():
    blocks = [(50, 100, 500, 120, "B"), (50, 50, 500, 70, "A"), (50, 150, 500, 170, "C")]
    assert [b[4] for b in resume_parser._reading_order(blocks, 600)] == ["A", "B", "C"]


def test_custom_section_skills_are_cleaned():
    text = "\n".join([
        "Sam Example", "Business Analyst",
        "Tools & Technologies",
        "• Languages: Visio, Balsamiq (wireframes); Lucidchart",
        "• Domain - Insurance | Claims Processing | etc.",
        "Education", "MBA 2019",
    ])
    skills = names(resume_parser.parse_text(text))
    assert {"Visio", "Balsamiq", "Lucidchart", "Insurance", "Claims Processing"} <= set(skills)
    assert not {"etc", "Education", "MBA 2019", "wireframes"} & set(skills)       # wireframes -> lexicon skill
    assert "Wireframing / Prototyping" in skills


def test_pypdf_fallback_when_pymupdf_fails(tmp_path, monkeypatch):
    pdf = make_pdf(tmp_path / "cv.pdf", QA_LINES)

    def broken(path):
        raise RuntimeError("cannot open")

    monkeypatch.setattr(resume_parser, "_extract_with_pymupdf", broken)
    assert "QA Automation Engineer" in resume_parser.extract_text(pdf)


@pytest.mark.parametrize("text, years", [
    ("5+ yrs of SAP experience", 5.0),
    ("Experience of over 7 years in testing", 7.0),
    ("Worked 04/2021 - 03/2023 at Example", 2.0),
    ("Jun'21 - May'23 Example Ltd", 2.0),
])
def test_experience_forms(text, years):
    assert resume_parser.extract_experience_years(text, TODAY) == years
