"""hiring_posts storage, migrations, filters, KPIs, agent-ready Excel/JSON export, and the LinkedIn
posts scraper's pure helpers. All people, emails and numbers are fictional."""
import io
import sqlite3
from datetime import date, timedelta

import pytest
from openpyxl import load_workbook

from conftest import JAVA_SKILLS
from core import db, storage
from core.matcher import MatchRules
from scrapers import ScrapeContext, SearchOptions
from scrapers import linkedin_posts as lp

TODAY = date.today().isoformat()
YESTERDAY = (date.today() - timedelta(days=1)).isoformat()


def make_post(n=1, **overrides):
    post = {
        "post_url": f"https://www.linkedin.com/feed/update/urn:li:activity:75362900000000000{n:02d}/",
        "search_query": "Java Developer", "author_name": f"Recruiter {n}",
        "author_headline": "Talent Acquisition at Example Tech", "author_url": f"https://www.linkedin.com/in/rec-{n}/",
        "detected_role": "Java Developer", "primary_email": f"hr{n}@example-tech.in",
        "all_emails": f"hr{n}@example-tech.in", "primary_phone": "", "all_phones": "",
        "has_email": True, "has_phone": False, "contact_source": "Caption",
        "experience_decision": "SCRAPE_ELIGIBLE", "experience_evidence": "1-3 years of experience",
        "resume_fit": "STRONG_MATCH", "match_score": 80, "matched_skills": "Java, Spring Boot",
        "post_text": f"We are hiring Java Developer #{n}. Mail hr{n}@example-tech.in", "image_ocr_text": "",
        "posted_text": "2h", "status": "NEW",
    }
    post.update(overrides)
    return post


# ------------------------------------------------------------------ schema + migration

def test_schema_has_hiring_posts_and_run_type(engine):
    assert "hiring_posts" in engine.tables()
    assert set(db.POST_COLUMNS) <= engine.columns("hiring_posts")
    assert {"idx_posts_date_status_score", "idx_posts_contacts"} <= engine.indexes("hiring_posts")
    assert "run_type" in engine.columns("scrape_runs")


def test_old_scrape_runs_table_is_migrated(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as old:
        old.execute("CREATE TABLE scrape_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, started_at VARCHAR(19) NOT NULL, "
                    "finished_at VARCHAR(19), sources_json TEXT, params_json TEXT, total_target INTEGER DEFAULT 0, "
                    "total_saved INTEGER DEFAULT 0, total_filtered INTEGER DEFAULT 0, "
                    "status VARCHAR(16) NOT NULL DEFAULT 'RUNNING', error_message TEXT)")
        old.execute("INSERT INTO scrape_runs (started_at, sources_json, status) VALUES ('2026-12-01 10:00:00', '[]', 'COMPLETED')")
    engine = storage.connect(path, seed=False)
    runs = storage.list_runs(engine)
    assert len(runs) == 1 and runs[0]["run_type"] == "jobs"                 # old rows default to jobs
    run_id = storage.create_run(engine, ["linkedin_posts"], {"queries": ["x"]}, 30, run_type="posts")
    assert storage.list_runs(engine)[0]["id"] == run_id and storage.list_runs(engine)[0]["run_type"] == "posts"
    assert "hiring_posts" in engine.tables()
    with pytest.raises(ValueError):
        storage.create_run(engine, [], {}, 1, run_type="other")


def test_mysql_ddl_for_hiring_posts():
    columns = dict(db.TABLES["hiring_posts"])
    assert db._column_sql("has_email", columns["has_email"], "mysql") == "has_email TINYINT(1) NOT NULL DEFAULT 0"
    assert db._column_sql("post_text", columns["post_text"], "mysql") == "post_text MEDIUMTEXT"
    assert db._column_sql("id", "PK", "mysql") == "id INT NOT NULL AUTO_INCREMENT PRIMARY KEY"
    assert "run_type" in dict(db.MIGRATIONS["scrape_runs"])


# ------------------------------------------------------------------ writes + keys

def test_save_post_dedupes_and_never_overwrites_status(engine):
    assert storage.save_post(engine, make_post(1))
    post_id = engine.scalar("SELECT id FROM hiring_posts")
    storage.update_post(engine, post_id, status="CONTACTED", notes="emailed")
    assert not storage.save_post(engine, make_post(1, status="NEW"))         # same activity id
    saved = storage.get_post(engine, post_id)
    assert saved["status"] == "CONTACTED" and saved["notes"] == "emailed"
    assert saved["post_key"] == "activity:7536290000000000001" and saved["has_email"] is True


def test_post_key_fallbacks():
    assert storage.make_post_key({"post_url": "https://x/groups/1/?highlightedUpdateUrn=urn%3Ali%3Aactivity%3A7536294742028955648"}) \
        == "activity:7536294742028955648"
    hashed = storage.make_post_key({"author_url": "https://www.linkedin.com/in/a/", "post_text": "We are hiring"})
    assert hashed.startswith("hash:")
    assert storage.make_post_key({"post_key": "custom"}) == "custom"


def test_post_status_validation(engine):
    with pytest.raises(ValueError):
        storage.save_post(engine, make_post(1, status="APPLIED"))
    storage.save_post(engine, make_post(1))
    with pytest.raises(ValueError):
        storage.update_post(engine, 1, status="BOGUS")


def test_long_values_truncated(engine):
    storage.save_post(engine, make_post(1, author_headline="x" * 900, primary_phone="+91" + "9" * 40))
    post = storage.get_post(engine, 1)
    assert len(post["author_headline"]) == 500 and len(post["primary_phone"]) == 32


def test_seen_posts_by_key_and_reposted_caption(engine):
    storage.save_post(engine, make_post(1, post_text="We are hiring Java Developers in Pune, mail hr@example-tech.in today"))
    seen = storage.SeenPosts.load(engine)
    assert len(seen) == 1 and seen.seen("activity:7536290000000000001")
    assert seen.seen("activity:999", "We are hiring  JAVA developers in Pune, mail hr@example-tech.in today!")
    assert not seen.seen("activity:999", "Totally different hiring post for SAP SD consultants in Chennai")
    seen.add(make_post(2))
    assert seen.seen(storage.make_post_key(make_post(2)))


# ------------------------------------------------------------------ reads

@pytest.fixture
def posts(engine):
    storage.save_post(engine, make_post(1, match_score=60))
    storage.save_post(engine, make_post(2, match_score=90, primary_email="", all_emails="", has_email=False,
                                        primary_phone="+919876543210", all_phones="+919876543210", has_phone=True,
                                        detected_role="SAP SD Consultant", matched_skills="SAP SD"))
    storage.save_post(engine, make_post(3, match_score=95, primary_email="", all_emails="", has_email=False,
                                        contact_source=""))
    storage.save_post(engine, make_post(4, status="FILTERED", resume_fit="LOW_MATCH", match_score=10))
    storage.save_post(engine, make_post(5, scraped_at=f"{YESTERDAY} 09:00:00", status="CONTACTED"))
    return engine


def ids(result):
    return [p["author_name"] for p in result["items"]]


def test_query_posts_sort_and_filtered_hidden(posts):
    result = storage.query_posts(posts)
    # today: NEW first; with contacts before without; then score. FILTERED hidden. Yesterday last.
    assert ids(result) == ["Recruiter 2", "Recruiter 1", "Recruiter 3", "Recruiter 5"]
    assert result["total"] == 4 and "post_text" not in result["items"][0] and result["items"][0]["snippet"]
    assert "Recruiter 4" in ids(storage.query_posts(posts, {"view": "all"}))
    assert ids(storage.query_posts(posts, {"status": "FILTERED"})) == ["Recruiter 4"]


@pytest.mark.parametrize("filters, expected", [
    ({"contact": "has_email"}, ["Recruiter 1", "Recruiter 5"]),
    ({"contact": "has_phone"}, ["Recruiter 2"]),
    ({"contact": "has_any"}, ["Recruiter 2", "Recruiter 1", "Recruiter 5"]),
    ({"status": "CONTACTED"}, ["Recruiter 5"]),
    ({"status": "new"}, ["Recruiter 2", "Recruiter 1", "Recruiter 3"]),
    ({"date": "yesterday"}, ["Recruiter 5"]),
    ({"date": "today", "contact": "has_email"}, ["Recruiter 1"]),
    ({"q": "sap sd"}, ["Recruiter 2"]),
    ({"q": "98765"}, ["Recruiter 2"]),
    ({"q": "hr1@"}, ["Recruiter 1"]),
    ({"q": "recruiter 3"}, ["Recruiter 3"]),
])
def test_query_posts_filters(posts, filters, expected):
    assert ids(storage.query_posts(posts, filters)) == expected


def test_query_posts_bad_filters(posts):
    with pytest.raises(ValueError):
        storage.query_posts(posts, {"contact": "fax"})
    with pytest.raises(ValueError):
        storage.query_posts(posts, {"status": "APPLIED"})


def test_query_posts_pagination_clamps(posts):
    result = storage.query_posts(posts, page=9, page_size=2)
    assert result["page"] == 2 and result["pages"] == 2 and len(result["items"]) == 2


def test_post_kpis(posts):
    assert storage.post_kpis(posts) == {"today_posts": 3, "with_email": 2, "with_phone": 1, "contacted": 1, "total": 4}
    assert storage.list_post_dates(posts) == [TODAY, YESTERDAY]


# ------------------------------------------------------------------ export

def test_excel_export_has_18_agent_ready_columns(posts, tmp_path):
    path = tmp_path / "posts.xlsx"
    assert storage.export_posts_excel(posts, path) == 4
    ws = load_workbook(path)["Hiring_Posts"]
    headers = [c.value for c in ws[1]]
    assert headers == ["Date", "Status", "Match %", "Fit", "Detected Role", "Primary Email", "All Emails",
                       "Primary Phone", "All Phones", "Author Name", "Author Headline / Company", "Author Profile URL",
                       "Required Experience", "Matched Skills", "Contact Source", "Posted", "Post URL",
                       "Post Description"]
    first = {h: c.value for h, c in zip(headers, ws[2])}
    assert first["Author Name"] == "Recruiter 2" and first["Primary Phone"] == "+919876543210"
    assert first["Required Experience"] == "Eligible: 1-3 years of experience"
    assert ws.cell(row=2, column=17).hyperlink.target.startswith("https://www.linkedin.com/feed/update/")
    assert ws.freeze_panes == "A2"


def test_export_description_includes_image_text_and_is_capped(engine):
    storage.save_post(engine, make_post(1, post_text="We are hiring " + "x" * 40000, image_ocr_text="Call 9876543210"))
    storage.save_post(engine, make_post(2, post_text="Short caption", image_ocr_text="Mail hr2@example-tech.in"))
    rows = {r["author_name"]: r for r in storage.export_posts_json(engine)}
    assert len(rows["Recruiter 1"]["post_description"]) == storage.EXCEL_CELL_LIMIT
    assert rows["Recruiter 2"]["post_description"] == "Short caption\n\n[Image Text]\nMail hr2@example-tech.in"
    data, count = storage.export_posts_excel_bytes(engine)
    ws = load_workbook(io.BytesIO(data))["Hiring_Posts"]
    assert count == 2 and max(len(str(c.value or "")) for c in ws["R"]) <= 32000


def test_json_export_uses_lists_for_agents(posts):
    records = storage.export_posts_json(posts, {"contact": "has_any"})
    assert [r["author_name"] for r in records] == ["Recruiter 2", "Recruiter 1", "Recruiter 5"]
    first = records[0]
    assert first["all_phones"] == ["+919876543210"] and first["all_emails"] == []
    assert first["matched_skills"] == ["SAP SD"] and first["match_percent"] == 90
    assert {"date", "status", "fit", "detected_role", "primary_email", "author_profile_url", "required_experience",
            "contact_source", "posted", "post_url", "post_description", "id"} <= set(first)


# ------------------------------------------------------------------ scraper helpers (no browser)

def test_search_url_and_keywords():
    assert lp.hiring_keywords("Java Developer") == "Java Developer hiring"
    assert lp.hiring_keywords("hiring QA") == "hiring QA"
    assert lp.search_url("Java Developer", 1) == ("https://www.linkedin.com/search/results/content/?keywords="
                                                  "Java%20Developer%20hiring&datePosted=%22past-24h%22&sortBy=%22date_posted%22")
    assert "past-week" in lp.search_url("x", 7) and "past-week" in lp.search_url("x", 3)


def test_parse_header_and_build_post():
    card = {"key": "k1", "urn": "7536294747619913728", "author_href": "https://www.linkedin.com/in/priya-example/?miniProfile=1",
            "header": ["Priya Example", "• 2nd", "Technical Recruiter at Example Tech", "4m •"],
            "text": "We are hiring!", "has_more": False, "has_image": False}
    post = lp.build_post(card, "Java Developer")
    assert post["author_name"] == "Priya Example" and post["author_headline"] == "Technical Recruiter at Example Tech"
    assert post["posted_text"] == "4m" and post["author_url"] == "https://www.linkedin.com/in/priya-example/"
    assert post["post_url"] == "https://www.linkedin.com/feed/update/urn:li:activity:7536294747619913728/"
    assert post["post_key"] == "activity:7536294747619913728"


def test_group_post_header_names_the_person():
    card = {"key": "k2", "urn": None, "text": "We are hiring QA",
            "author_href": "https://www.linkedin.com/groups/1/?q=highlightedFeedForGroups&highlightedUpdateUrn=urn%3Ali%3Aactivity%3A1",
            "header": ["Testing Jobs Group", "Arun Example • 2nd", "6m  Edited •"]}
    post = lp.build_post(card, "QA")
    assert post["author_name"] == "Arun Example" and post["author_headline"] == "Posted in group: Testing Jobs Group"
    assert post["posted_text"] == "6m Edited" and post["post_key"].startswith("hash:")


RULES = MatchRules(skills=JAVA_SKILLS, target_titles=["Java Developer"])


@pytest.mark.parametrize("text, status, reason", [
    ("We are hiring Java Developer, 1-3 years, Spring Boot microservices. Mail hr@acme.in", "NEW", None),
    ("We are hiring Java Developer with 6+ years of experience in Spring Boot. Mail hr@acme.in", "FILTERED", "experience"),
    ("We are hiring Senior Java Developer, Spring Boot, Kafka. Mail hr@acme.in", "FILTERED", "excluded title"),
    ("We are hiring an Android Developer (Kotlin). Mail hr@acme.in", "FILTERED", "off-stack"),
    ("#OpenToWork I am looking for a Java Developer role, Spring Boot, 2 years", "FILTERED", "not a hiring post"),
    ("We are hiring a Content Writer. Mail hr@acme.in", "FILTERED", "weak resume match"),
])
def test_evaluate_post(text, status, reason):
    post = lp.evaluate_post({"post_text": text, "image_ocr_text": ""}, 2, RULES, ["Java Developer"])
    assert post["status"] == status, post
    assert (post["filter_reason"] or "").startswith(reason) if reason else post["filter_reason"] is None
    assert post["primary_email"] == ("" if "OpenToWork" in text else "hr@acme.in")


def test_evaluate_post_reads_contacts_from_ocr_text():
    post = lp.evaluate_post({"post_text": "We are hiring Java Developer (Spring Boot). Details in the image.",
                             "image_ocr_text": "Apply: 9876543210 / jobs@acme.in"}, 2, RULES, ["Java Developer"])
    assert post["status"] == "NEW" and post["contact_source"] == "Image OCR"
    assert post["primary_phone"] == "+919876543210" and post["has_email"]


def test_strict_mode_filters_unstated_experience():
    text = "We are hiring Java Developer, Spring Boot microservices. Mail hr@acme.in"
    assert lp.evaluate_post({"post_text": text}, 2, RULES, ["Java Developer"])["status"] == "NEW"
    assert lp.evaluate_post({"post_text": text}, 2, RULES, ["Java Developer"], strict=True)["status"] == "FILTERED"


def test_save_counts_new_and_remembers(engine):
    ctx = ScrapeContext(engine=engine, opts=SearchOptions(), rules=RULES, seen=storage.SeenPosts())
    post = lp.evaluate_post(lp.build_post({"key": "k", "urn": "7536294747619913728", "header": ["A B"],
                                           "author_href": "https://www.linkedin.com/in/ab/",
                                           "text": "We are hiring Java Developer, Spring Boot, mail hr@acme.in"},
                                          "Java Developer"), 2, RULES, ["Java Developer"])
    post["ocr_note"] = "OCR skipped (install Tesseract or set GEMINI_API_KEY)"
    assert lp._save(ctx, dict(post)) is True and ctx.saved == 1
    assert lp._save(ctx, dict(post)) is False and ctx.filtered == 1           # duplicate never counts twice
    stored = storage.get_post(engine, 1)
    assert stored["notes"].startswith("OCR skipped") and stored["status"] == "NEW"
