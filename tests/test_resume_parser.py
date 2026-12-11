"""Offline resume parsing on a synthetic PDF (generated in tmp) + the optional Gemini path (mocked)."""
import json
from datetime import date

import httpx
import pytest

from conftest import SAMPLE_RESUME_LINES, make_pdf
from core import resume_parser as rp


@pytest.fixture(scope="module")
def parsed(tmp_path_factory):
    pdf = make_pdf(tmp_path_factory.mktemp("resume") / "resume.pdf", SAMPLE_RESUME_LINES)
    return rp.parse_resume(pdf, today=date(2026, 12, 8))


def test_extracts_text(parsed):
    assert len(parsed["raw_text"]) > 500 and "Java" in parsed["raw_text"]


def test_contact(parsed):
    assert parsed["contact"] == {
        "name": "Jane Doe", "email": "jane.doe@example.com", "phone": "+919876543210",
        "linkedin": "https://www.linkedin.com/in/jane-doe-example",
        "github": "https://github.com/janedoe-example", "portfolio": None}


def test_skills_core_first(parsed):
    names = [s["name"] for s in parsed["skills"]]
    assert names[:2] == ["Java", "Spring Boot"]
    assert {"Microservices", "MySQL", "REST APIs", "Apache Kafka", "Docker / Compose", "Git"} <= set(names)
    weights = [s["weight"] for s in parsed["skills"]]
    assert weights == sorted(weights, reverse=True) and set(weights) <= {1, 2, 3}


def test_experience_and_queries(parsed):
    assert parsed["experience_years"] == 2.0                      # the stated "2 years of experience" wins
    assert "Java Developer" in parsed["suggested_queries"]
    assert any("Spring Boot" in q for q in parsed["suggested_queries"])


@pytest.mark.parametrize("text, years", [
    ("I have 3+ years of experience in Java", 3.0),
    ("Software Engineer  Jan 2024 - Present", 2.9),
    ("Intern Jun 2023 - Aug 2023\nEngineer Jan 2024 - Dec 2024", 1.3),
    ("No dates here", None),
])
def test_experience_years(text, years):
    result = rp.extract_experience_years(text, today=date(2026, 12, 8))
    assert result == (pytest.approx(years, abs=0.15) if years is not None else None)


def test_save_upload_keeps_pdf_on_disk(tmp_path):
    path = rp.save_upload(b"%PDF-1.4 test", "My Resume (final).pdf", tmp_path)
    assert path.parent == tmp_path and path.suffix == ".pdf" and path.read_bytes() == b"%PDF-1.4 test"
    assert " " not in path.name and "(" not in path.name


def test_gemini_is_optional(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert rp.gemini_available() is False


def test_gemini_parse_and_merge_with_mock_transport(parsed):
    ai_json = {"skills": [{"name": "Kubernetes", "weight": 2}, {"name": "Java", "weight": 3}],
               "experience_years": 2, "roles": ["Java Microservices Developer"]}

    def handler(request):
        assert "generateContent" in str(request.url) and request.url.params["key"] == "k"
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(ai_json)}]}}]})

    ai = rp.parse_with_gemini("resume text", api_key="k", transport=httpx.MockTransport(handler))
    merged = rp.merge_ai_result(dict(parsed), ai)
    names = [s["name"] for s in merged["skills"]]
    assert "Kubernetes" in names and names.count("Java") == 1
    assert "Java Microservices Developer" in merged["suggested_queries"]
