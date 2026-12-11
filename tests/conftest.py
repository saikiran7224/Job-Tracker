"""Shared fixtures: a fresh SQLite database per test and a synthetic resume PDF.

Nothing here reads personal files: the resume PDF is generated in tmp_path.
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import storage  # noqa: E402

# A fictional candidate, used only by the tests.
SAMPLE_RESUME_LINES = [
    "JANE DOE",
    "Java Backend Developer | Spring Boot | Microservices",
    "jane.doe@example.com | +91 98765 43210 | linkedin.com/in/jane-doe-example | github.com/janedoe-example",
    "",
    "SUMMARY",
    "Backend developer with 2 years of experience building REST APIs with Java and Spring Boot.",
    "",
    "EXPERIENCE",
    "Software Engineer, Example Corp    Jan 2024 - Present",
    "Built Spring Boot microservices with Apache Kafka, MySQL and Redis; deployed with Docker on AWS.",
    "Secured REST APIs with Spring Security and JWT; wrote JUnit tests; used Git and Maven.",
    "",
    "SKILLS",
    "Java, Spring Boot, Microservices, REST APIs, Hibernate, MySQL, Kafka, Docker, AWS, Git, Agile",
]

# Java backend skill set used by matcher/scraper tests (any stack works the same way).
JAVA_SKILLS = [
    {"name": "Java", "pattern": r"\bjava(?:\s*(?:8|11|17|21))?\b", "weight": 3},
    {"name": "Spring Boot", "pattern": r"\bspring\s*boot\b", "weight": 3},
    {"name": "Microservices", "pattern": r"\bmicroservices?\b", "weight": 3},
    {"name": "REST APIs", "pattern": r"\brest(?:ful)?\s*(?:apis?|services?)?\b", "weight": 3},
    {"name": "Kafka", "pattern": r"\bkafka\b", "weight": 3},
    {"name": "SQL", "pattern": r"\b(?:mysql|sql)\b", "weight": 3},
    {"name": "Hibernate / JPA", "pattern": r"\b(?:hibernate|jpa)\b", "weight": 2},
    {"name": "Redis", "pattern": r"\bredis\b", "weight": 2},
    {"name": "Docker", "pattern": r"\bdocker\b", "weight": 2},
    {"name": "AWS", "pattern": r"\baws\b", "weight": 2},
    {"name": "Git", "pattern": r"\bgit\b", "weight": 1},
    {"name": "JUnit", "pattern": r"\bjunit\b", "weight": 1},
]


def make_pdf(path, lines):
    """Write a minimal, valid one-page text PDF (Helvetica) that pypdf can extract."""
    return make_pdf_blocks(path, [(50, 760, lines)])


def make_pdf_blocks(path, blocks):
    """One-page PDF with text blocks placed at (x, y_top, lines), e.g. a two-column resume."""
    def esc(text):
        return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    stream = " ".join(f"BT /F1 10 Tf {x} {y} Td 14 TL " + " ".join(f"({esc(line)}) Tj T*" for line in lines)
                      + " ET" for x, y, lines in blocks)
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        "/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(stream.encode('latin-1'))} >>\nstream\n{stream}\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("latin-1")
    out += "".join(f"{offset:010d} 00000 n \n" for offset in offsets).encode("latin-1")
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("latin-1")
    Path(path).write_bytes(bytes(out))
    return Path(path)


@pytest.fixture
def resume_pdf(tmp_path):
    return make_pdf(tmp_path / "sample_resume.pdf", SAMPLE_RESUME_LINES)


@pytest.fixture
def engine(tmp_path):
    """Empty, schema-ready DB without seeding (fast)."""
    return storage.connect(f"sqlite:///{(tmp_path / 'jobs.db').as_posix()}", seed=False)


@pytest.fixture
def conn(engine):
    """Alias used by the older tests (storage functions take the engine as `conn`)."""
    return engine


def sql(engine, query, *params):
    """Run raw SQL in tests and return all rows."""
    return [tuple(row.values()) for row in engine.fetchall(query, params)]


def make_job(**overrides):
    job = {
        "source": "linkedin", "title": "Java Developer", "company": "Acme", "location": "Pune, India",
        "job_url": "https://jobs.example.com/acme/123", "search_query": "q",
        "experience_decision": "SCRAPE_ELIGIBLE", "experience_evidence": "0-2 years of experience",
        "resume_fit": "STRONG_MATCH", "match_score": 80, "matched_skills": "Java, Spring Boot",
        "description": "Java Spring Boot", "posted_text": "2 hours ago", "apply_type": "Easy Apply",
    }
    job.update(overrides)
    return job
