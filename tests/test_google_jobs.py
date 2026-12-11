import pytest

from conftest import JAVA_SKILLS
from core import storage
from core.matcher import MatchRules
from scrapers import ScrapeContext, SearchOptions, google_jobs as g

# Shapes copied from the live page (2026-12-08).
RAW_CARD = {
    "id": "TGNOMiNhmAAVpTF1AAAAAA==",
    "share_url": "https://www.google.com/search?ibp=htl;jobs&htidocid=TGNOMiNhmAAVpTF1AAAAAA%3D%3D",
    "header": ["Backend Engineer (Java)", "Pallav Technologies", "Gurugram, Haryana • via LinkedIn"],
    "lines": ["Backend Engineer (Java)", "Pallav Technologies", "Gurugram, Haryana • via LinkedIn",
              "5 days ago", "Full–time"],
}


@pytest.mark.parametrize("days, phrase", [(1, "since yesterday"), (2, "in the last 3 days"),
                                          (3, "in the last 3 days"), (7, "in the last week"),
                                          (30, "in the last month")])
def test_date_phrase(days, phrase):
    assert g.date_phrase(days) == phrase


def test_search_url():
    url = g.search_url("Java Developer", SearchOptions(days=1, location="India"))
    assert url == "https://www.google.com/search?q=Java+Developer+jobs+in+India+since+yesterday&udm=8"


def test_parse_card():
    card = g.parse_card(RAW_CARD)
    assert card == {
        "id": "TGNOMiNhmAAVpTF1AAAAAA==", "title": "Backend Engineer (Java)",
        "company": "Pallav Technologies", "location": "Gurugram, Haryana", "via": "LinkedIn",
        "posted_text": "5 days ago", "share_url": RAW_CARD["share_url"],
    }


def test_parse_card_with_logo_letter_and_no_date():
    raw = dict(RAW_CARD, lines=["B", "Java Backend Developer", "BNP Paribas", "Mumbai • via Groupe BNP Paribas",
                                "Full–time"],
               header=["Java Backend Developer", "BNP Paribas", "Mumbai, Maharashtra • via Groupe BNP Paribas"])
    card = g.parse_card(raw)
    assert card["title"] == "Java Backend Developer" and card["posted_text"] == ""
    assert card["via"] == "Groupe BNP Paribas"


@pytest.mark.parametrize("via, company, label, expected", [
    ("LinkedIn", "Acme", "", "google:linkedin"),
    ("Indeed", "Acme", "", "google:indeed"),
    ("Shine", "ICE", "Apply directly on Shine", "google:shine"),
    ("Careers At Mastercard", "Mastercard", "", "google:company"),
    ("Groupe BNP Paribas", "BNP Paribas India Solutions", "", "google:company"),
    ("Xoriant Jobs", "Xoriant", "", "google:company"),
    ("SomeBoard", "Acme", "", "google:someboard"),
    ("", "Acme", "", "google"),
])
def test_source_name(via, company, label, expected):
    assert g.source_name(via, company, label) == expected


def test_card_prefilter(conn):
    card = g.parse_card(dict(RAW_CARD, lines=["Backend Engineer (Java)", "x", "y", "2 days ago"]))
    ctx = ScrapeContext(engine=conn, opts=SearchOptions(days=3), seen=storage.SeenCache.load(conn),
                        rules=MatchRules(skills=JAVA_SKILLS))
    assert g.card_skip_reason(ctx, card) is None
    assert g.card_skip_reason(ctx, dict(card, posted_text="5 days ago")) == "too old (5 days ago)"
    assert "excluded title" in g.card_skip_reason(ctx, dict(card, title="Senior Java Developer"))
    assert g.card_skip_reason(ctx, dict(card, via="Jobrapido.com")) == "ignored board (Jobrapido.com)"
    assert g.card_skip_reason(ctx, dict(card, via="BeBee")).startswith("ignored board")
    storage.save_job(conn, {"job_key": g.google_key(card["id"]), "source": "google:linkedin",
                            "title": "other", "company": "other", "job_url": "https://www.google.com/goto?x"})
    ctx.seen = storage.SeenCache.load(conn)
    assert g.card_skip_reason(ctx, card) == "already seen"


def test_build_job_prefers_direct_apply_link():
    card = g.parse_card(RAW_CARD)
    detail = {"description": "Java Spring Boot 0-2 years of experience",
              "links": [{"label": "Apply on LinkedIn", "url": "https://www.google.com/goto?url=A"},
                        {"label": "Apply directly on Shine", "url": "https://www.google.com/goto?url=B"}]}
    job = g.build_job(card, detail, "Java Developer")
    assert job["job_url"].endswith("url=B") and job["source"] == "google:linkedin"
    assert job["job_key"] == "google:TGNOMiNhmAAVpTF1AAAAAA==" and job["apply_type"] == "External"
    no_links = g.build_job(card, {"description": "x", "links": []}, "q")
    assert no_links["job_url"] == RAW_CARD["share_url"] and no_links["apply_type"] == ""
