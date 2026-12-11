import sqlite3
from datetime import date, timedelta

import pytest
from openpyxl import load_workbook

from conftest import make_job, sql
from core import db, storage

# ------------------------------------------------------------------ engine / URL resolution


def test_sqlite_default_url():
    assert db.resolve_db_url({}).startswith("sqlite:///")
    assert db.resolve_db_url({}).endswith("output/jobs.db")


def test_mysql_url_from_env_vars():
    url = db.resolve_db_url({"MYSQL_HOST": "db.local", "MYSQL_USER": "me", "MYSQL_PASSWORD": "p@ss word",
                             "MYSQL_DATABASE": "jobs"})
    assert url == "mysql+pymysql://me:p%40ss+word@db.local:3306/jobs?charset=utf8mb4"
    assert db.resolve_db_url({"DB_URL": "mysql+pymysql://a:b@h/x", "MYSQL_HOST": "ignored"}) == \
        "mysql+pymysql://a:b@h/x"


def test_plain_path_means_sqlite_file(tmp_path):
    engine = storage.connect(tmp_path / "x.db", seed=False)
    assert db.backend_name(engine) == "SQLite" and (tmp_path / "x.db").exists()
    assert db.describe(engine)["healthy"] is True


def test_schema_and_indexes(engine):
    assert {"jobs", "resumes", "app_config", "scrape_runs"} <= engine.tables()
    assert "run_id" in engine.columns("jobs") and "file_path" in engine.columns("resumes")
    assert {"idx_jobs_date_status_score", "idx_jobs_source_date", "idx_jobs_title_company"} <= engine.indexes("jobs")


# ------------------------------------------------------------------ keys / dedupe

def test_insert_and_no_duplicates(conn):
    assert storage.save_job(conn, make_job()) is True
    assert storage.save_job(conn, make_job()) is False
    assert storage.save_job(conn, make_job(job_url="https://jobs.example.com/acme/123/?utm_source=x")) is False
    assert sql(conn, "SELECT COUNT(*) FROM jobs")[0][0] == 1


def test_id_query_params_keep_jobs_distinct(conn):
    assert storage.save_job(conn, make_job(job_url="https://careers.example.com/jobs/search?gh_jid=1"))
    assert storage.save_job(conn, make_job(job_url="https://careers.example.com/jobs/search?gh_jid=2"))


def test_explicit_job_key_wins(conn):
    assert storage.save_job(conn, make_job(job_key="google:ABC==", job_url="https://www.google.com/goto?url=1"))
    assert not storage.save_job(conn, make_job(job_key="google:ABC==", job_url="https://www.google.com/goto?url=2"))
    assert storage.key_exists(conn, "google:ABC==")


def test_fallback_hash_key_without_url(conn):
    assert storage.save_job(conn, make_job(job_url=""))
    assert not storage.save_job(conn, make_job(job_url="", title="  java developer "))
    assert storage.save_job(conn, make_job(job_url="", location="Remote"))


def test_job_exists(conn):
    storage.save_job(conn, make_job())
    assert storage.job_exists(conn, job_url="https://jobs.example.com/acme/123?x=1")
    assert storage.job_exists(conn, title="JAVA developer", company="acme")
    assert not storage.job_exists(conn, job_url="https://jobs.example.com/acme/999")


def test_long_strings_are_truncated_not_rejected(conn):
    assert storage.save_job(conn, make_job(title="Java " * 300, company="C" * 400))
    title, company = sql(conn, "SELECT title, company FROM jobs")[0]
    assert len(title) <= 500 and len(company) <= 255


# ------------------------------------------------------------------ SeenCache (one query per run)

def test_seen_cache_loads_once_and_tracks_new_jobs(conn):
    storage.save_job(conn, make_job(job_url="https://jobs.example.com/acme/1"))
    storage.save_job(conn, make_job(job_key="google:XYZ", title="Backend Dev", company="Beta"))
    seen = storage.SeenCache.load(conn)
    assert len(seen) == 2
    assert seen.seen(job_url="https://jobs.example.com/acme/1/?utm=x")       # normalized URL
    assert seen.seen(key="google:XYZ")
    assert seen.seen(title="  JAVA developer", company="acme")             # title + company pair
    assert not seen.seen(job_url="https://jobs.example.com/acme/2", title="Other", company="Other")
    seen.add(make_job(job_url="https://jobs.example.com/acme/2", title="Other", company="Other"))
    assert seen.seen(job_url="https://jobs.example.com/acme/2") and seen.seen(title="other", company="OTHER")


# ------------------------------------------------------------------ memory of rejected jobs

def test_save_evaluated_marks_new_or_filtered(conn):
    assert storage.save_evaluated(conn, make_job(job_url="a")) is True
    assert storage.save_evaluated(conn, make_job(job_url="b", experience_decision="SKIP_EXPERIENCED")) is False
    assert storage.save_evaluated(conn, make_job(job_url="c", resume_fit="LOW_MATCH")) is False
    assert storage.save_evaluated(conn, make_job(job_url="a")) is False          # duplicate
    statuses = dict(sql(conn, "SELECT job_key, apply_status FROM jobs"))
    assert statuses == {"a": "NEW", "b": "FILTERED", "c": "FILTERED"}
    assert storage.job_exists(conn, job_url="b")       # rejected jobs are remembered


def test_rescrape_never_overwrites_apply_status(conn):
    storage.save_job(conn, make_job())
    storage.set_apply_status(conn, 1, "APPLIED", "done")
    storage.save_job(conn, make_job(match_score=10))
    status, applied_at, score = sql(conn, "SELECT apply_status, applied_at, match_score FROM jobs")[0]
    assert status == "APPLIED" and applied_at and score == 80


def test_invalid_status_rejected(conn):
    storage.save_job(conn, make_job())
    with pytest.raises(ValueError):
        storage.set_apply_status(conn, 1, "MAYBE")


def test_update_job_status_and_notes(conn):
    storage.save_job(conn, make_job())
    job = storage.update_job(conn, 1, apply_status="SKIPPED", notes="not now")
    assert job["apply_status"] == "SKIPPED" and job["notes"] == "not now"
    assert storage.update_job(conn, 999, apply_status="NEW") is None


def test_scraped_date_filled(conn):
    storage.save_job(conn, make_job())
    assert sql(conn, "SELECT scraped_date FROM jobs")[0][0] == date.today().isoformat()


# ------------------------------------------------------------------ migration of the old SQLite file

OLD_SCHEMA = """
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, job_key TEXT NOT NULL UNIQUE, source TEXT NOT NULL,
    title TEXT NOT NULL, company TEXT, location TEXT, job_url TEXT, search_query TEXT,
    experience_decision TEXT, experience_evidence TEXT, resume_fit TEXT, match_score INTEGER DEFAULT 0,
    matched_skills TEXT, description TEXT, apply_status TEXT NOT NULL DEFAULT 'NEW',
    applied_at TEXT, notes TEXT, scraped_at TEXT NOT NULL);
INSERT INTO jobs (job_key, source, title, company, apply_status, scraped_at, experience_decision, resume_fit)
VALUES ('k1', 'naukri', 'Java Dev', 'Acme', 'APPLIED', '2026-12-01 10:00:00', 'SCRAPE_ELIGIBLE', 'GOOD_MATCH'),
       ('k2', 'naukri', 'Java Dev', 'B', 'NEW', '2026-12-01 10:00:00', 'SKIP_EXPERIENCED', 'STRONG_MATCH'),
       ('k3', 'naukri', 'Java Dev', 'C', 'NEW', '2026-12-01 10:00:00', 'SCRAPE_ELIGIBLE', 'GOOD_MATCH');
"""


def test_migrates_old_database_without_losing_rows(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(OLD_SCHEMA)
    old.close()

    engine = storage.connect(path, seed=False)
    columns = engine.columns("jobs")
    assert {"scraped_date", "posted_text", "apply_type", "run_id"} <= columns
    rows = [tuple(r) for r in sql(engine, "SELECT job_key, scraped_date, apply_status FROM jobs ORDER BY id")]
    assert rows == [("k1", "2026-12-01", "APPLIED"),     # user status untouched
                    ("k2", "2026-12-01", "FILTERED"),    # stale NEW but too senior
                    ("k3", "2026-12-01", "NEW")]
    assert storage.save_job(engine, make_job())           # new rows work after migration
    db.create_schema(engine)                              # migrating twice is a no-op
    assert sql(engine, "SELECT COUNT(*) FROM jobs")[0][0] == 4


# ------------------------------------------------------------------ seeding (fresh clone = neutral defaults)

def test_fresh_install_seeds_neutral_defaults_and_no_resume(engine, monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "PROFILE_FILE", tmp_path / "missing_profile.json")
    storage.seed_defaults(engine)
    config = storage.get_all_config(engine)
    assert {"search", "filters", "candidate", "skills"} <= set(config)
    assert config["search"] == storage.STARTER_SEARCH
    assert config["search"]["queries"] == [] and config["skills"] == []   # nothing made up before a resume
    assert config["search"]["strict_experience"] is False
    assert config["candidate"] == {}                                     # no personal data
    assert "avp" in config["filters"]["skip_title_keywords"]
    assert config["filters"]["ignored_google_boards"] == ["jobrapido", "jobleads", "bebee"]
    assert storage.active_resume(engine) is None and storage.list_resumes(engine) == []
    storage.set_config(engine, "search", {**config["search"], "total_jobs": 20})
    storage.seed_defaults(engine)                                        # re-seeding keeps user edits
    assert storage.get_config(engine, "search")["total_jobs"] == 20


def test_optional_local_profile_overrides_search_defaults(engine, monkeypatch, tmp_path):
    profile = tmp_path / "profile.json"
    profile.write_text('{"search": {"queries": ["Data Engineer"], "location": "Remote", "sources": ["naukri", "ats"]}}')
    monkeypatch.setattr(storage, "PROFILE_FILE", profile)
    storage.seed_defaults(engine)
    search = storage.get_config(engine, "search")
    assert search["queries"] == ["Data Engineer"] and search["location"] == "Remote"
    assert search["sources"] == ["naukri"] and search["total_jobs"] == 50       # unknown sources dropped


def test_seed_with_explicit_resume_pdf(engine, resume_pdf):
    storage.seed_defaults(engine, resume_pdf)
    resume = storage.active_resume(engine)
    assert resume["filename"] == resume_pdf.name and resume["file_path"] == str(resume_pdf)
    assert resume["experience_years"] == 2.0 and "Java" in [s["name"] for s in resume["skills"]]
    assert "raw_text" in resume and "%PDF" not in resume["raw_text"]     # text, never the PDF bytes
    storage.seed_defaults(engine, resume_pdf)
    assert len(storage.list_resumes(engine)) == 1


def test_load_rules_reads_db_filters_and_skills(engine):
    storage.set_config(engine, "filters", {"skip_title_keywords": ["intern"], "off_stack_keywords": ["cobol"],
                                           "stack_title_keywords": ["java"], "ignored_google_boards": ["spam"]})
    storage.set_config(engine, "skills", [{"name": "Go", "pattern": r"\bgolang\b", "weight": 3}])
    rules = storage.load_rules(engine)
    assert rules.is_ignored_board("Spam Jobs") and not rules.is_ignored_board("LinkedIn")
    assert [s[0] for s in rules.skills] == ["Go"]


# ------------------------------------------------------------------ UI queries: filters + pagination

def seed_jobs(conn):
    today, yesterday = date.today(), date.today() - timedelta(days=1)
    for i in range(120):
        storage.save_evaluated(conn, make_job(job_url=f"u{i}", match_score=i % 100, title=f"Java Dev {i}",
                                              source="naukri" if i % 2 else "google:linkedin",
                                              scraped_at=f"{yesterday if i < 20 else today} 10:00:00"))
    storage.save_evaluated(conn, make_job(job_url="filtered", resume_fit="LOW_MATCH"))


def test_query_jobs_paginates_20_per_page_by_default(conn):
    seed_jobs(conn)
    assert storage.PAGE_SIZE == 20
    page1 = storage.query_jobs(conn, {}, page=1)
    assert page1["total"] == 120 and page1["pages"] == 6 and len(page1["items"]) == 20
    assert "description" not in page1["items"][0]                          # light rows for the table
    ids = {j["id"] for p in range(1, 7) for j in storage.query_jobs(conn, {}, page=p)["items"]}
    assert len(ids) == 120


def test_query_jobs_page_size(conn):
    seed_jobs(conn)
    page1 = storage.query_jobs(conn, {}, page=1, page_size=50)
    assert page1["pages"] == 3 and len(page1["items"]) == 50 and page1["page_size"] == 50
    assert len(storage.query_jobs(conn, {}, page=3, page_size=50)["items"]) == 20
    assert storage.query_jobs(conn, {}, page=1, page_size=100)["pages"] == 2


def test_query_jobs_clamps_page_past_the_end(conn):
    seed_jobs(conn)
    result = storage.query_jobs(conn, {"date": "yesterday"}, page=2)      # only 20 rows -> 1 page
    assert result["page"] == 1 and result["pages"] == 1 and len(result["items"]) == 20
    result = storage.query_jobs(conn, {}, page=99, page_size=50)
    assert result["page"] == 3 and len(result["items"]) == 20
    empty = storage.query_jobs(conn, {"q": "no such job"}, page=5)
    assert empty["page"] == 1 and empty["pages"] == 1 and empty["items"] == []


def test_configure_from_resume_senior_profile(engine):
    storage.seed_defaults(engine)
    changes = storage.configure_from_resume(engine, [{"name": "SAP FICO", "pattern": None, "weight": 3}],
                                            ["SAP FICO Consultant"], 6.2)
    assert changes["queries"] == ["SAP FICO Consultant"] and changes["max_experience_years"] == 6
    search = storage.get_config(engine, "search")
    assert search["queries"] == ["SAP FICO Consultant"] and search["max_experience_years"] == 6
    skip = storage.get_config(engine, "filters")["skip_title_keywords"]
    assert not {"senior", "sr", "lead"} & set(skip) and "manager" in skip and "trainer" in skip
    assert storage.get_config(engine, "skills")[0]["name"] == "SAP FICO"
    # a junior resume afterwards puts the seniority filter back
    storage.configure_from_resume(engine, None, [], 1.2)
    skip = storage.get_config(engine, "filters")["skip_title_keywords"]
    assert {"senior", "sr", "lead"} <= set(skip)
    search = storage.get_config(engine, "search")
    assert search["max_experience_years"] == 1 and search["queries"] == ["SAP FICO Consultant"]


def test_configure_from_resume_unknown_experience_changes_nothing_else(engine):
    storage.seed_defaults(engine)
    before = storage.get_config(engine, "search")
    assert storage.configure_from_resume(engine, None, [], None) == {}
    assert storage.get_config(engine, "search") == before


def test_query_jobs_filters(conn):
    seed_jobs(conn)
    assert storage.query_jobs(conn, {"date": "yesterday"})["total"] == 20
    assert storage.query_jobs(conn, {"date": "today"})["total"] == 100
    assert storage.query_jobs(conn, {"date": date.today().isoformat()})["total"] == 100
    assert storage.query_jobs(conn, {"source": "google"})["total"] == 60     # prefix match google:*
    assert storage.query_jobs(conn, {"source": "naukri"})["total"] == 60
    assert storage.query_jobs(conn, {"q": "java dev 11"})["total"] == 11     # 11, 110..119
    assert storage.query_jobs(conn, {"view": "all"})["total"] == 121          # includes FILTERED
    assert storage.query_jobs(conn, {"status": "FILTERED", "view": "all"})["total"] == 1
    first = storage.query_jobs(conn, {"date": "today"})["items"][0]
    assert first["match_score"] == 99                                         # best first


def test_kpis(conn):
    storage.save_evaluated(conn, make_job(job_url="a"))
    storage.save_evaluated(conn, make_job(job_url="b", resume_fit="GOOD_MATCH"))
    storage.save_evaluated(conn, make_job(job_url="c", resume_fit="LOW_MATCH"))
    storage.save_evaluated(conn, make_job(job_url="d"))
    storage.set_apply_status(conn, 4, "APPLIED")
    k = storage.kpis(conn)
    assert (k["today_new"], k["strong_new"], k["ready"], k["applied"], k["total"]) == (2, 1, 2, 1, 4)


# ------------------------------------------------------------------ runs

def test_scrape_run_lifecycle(conn):
    run_id = storage.create_run(conn, ["naukri"], {"total": 5, "queries": ["Java"]}, 5)
    storage.save_evaluated(conn, make_job(run_id=run_id))
    storage.finish_run(conn, run_id, "COMPLETED", 1, 3)
    run = storage.list_runs(conn)[0]
    assert run["status"] == "COMPLETED" and run["sources"] == ["naukri"] and run["params"]["total"] == 5
    assert (run["total_saved"], run["total_filtered"], run["total_target"]) == (1, 3, 5) and run["finished_at"]
    assert sql(conn, "SELECT run_id FROM jobs")[0][0] == run_id


def test_stale_running_runs_are_closed(conn):
    run_id = storage.create_run(conn, ["linkedin"], {}, 10)
    storage.mark_stale_runs(conn)
    assert storage.list_runs(conn)[0]["status"] == "FAILED" and run_id


# ------------------------------------------------------------------ queue / counts (Step 2 compatibility)

def test_apply_queue_filters_and_orders(conn):
    storage.save_job(conn, make_job(job_url="u1", match_score=60, source="naukri"))
    storage.save_job(conn, make_job(job_url="u2", match_score=90))
    storage.save_job(conn, make_job(job_url="u3", resume_fit="PARTIAL_MATCH"))
    storage.save_job(conn, make_job(job_url="u4", experience_decision="SKIP_EXPERIENCED"))
    storage.save_job(conn, make_job(job_url="u5", match_score=95))
    storage.set_apply_status(conn, 5, "SKIPPED")
    storage.save_job(conn, make_job(job_url="u6", match_score=70, source="google:linkedin"))

    assert [j["match_score"] for j in storage.apply_queue(conn, limit=10)] == [90, 70, 60]
    assert [j["source"] for j in storage.apply_queue(conn, ["naukri"], 10)] == ["naukri"]
    assert [j["source"] for j in storage.apply_queue(conn, ["google"], 10)] == ["google:linkedin"]


def test_status_counts(conn):
    storage.save_evaluated(conn, make_job(job_url="a"))
    storage.save_evaluated(conn, make_job(job_url="b", source="naukri", resume_fit="LOW_MATCH"))
    counts = storage.status_counts(conn)
    assert counts["total"] == 2 and counts["today_total"] == 2 and counts["today_new"] == 1
    assert counts["sheet_rows"] == 1
    assert dict(counts["apply_status"]) == {"NEW": 1, "FILTERED": 1}


# ------------------------------------------------------------------ single-sheet Excel

def test_sheet_rows_filter_and_sort(conn):
    storage.save_evaluated(conn, make_job(job_url="old", scraped_at="2026-12-01 09:00:00", match_score=99))
    storage.save_evaluated(conn, make_job(job_url="lo", match_score=40, resume_fit="GOOD_MATCH"))
    storage.save_evaluated(conn, make_job(job_url="hi", match_score=90))
    storage.save_evaluated(conn, make_job(job_url="rev", experience_decision="REVIEW_UNKNOWN", match_score=70))
    storage.save_evaluated(conn, make_job(job_url="senior", experience_decision="SKIP_EXPERIENCED"))
    storage.save_evaluated(conn, make_job(job_url="weak", resume_fit="PARTIAL_MATCH"))
    storage.save_evaluated(conn, make_job(job_url="applied", match_score=50,
                                          experience_decision="SKIP_EXPERIENCED"))
    applied_id = sql(conn, "SELECT id FROM jobs WHERE job_key='applied'")[0][0]
    storage.set_apply_status(conn, applied_id, "APPLIED")

    keys = [row["job_key"] for row in storage.sheet_rows(conn)]
    # today first; NEW before APPLIED; score desc; senior/weak excluded; older date last
    assert keys == ["hi", "rev", "lo", "applied", "old"]


def test_export_single_formatted_sheet(conn, tmp_path):
    storage.save_evaluated(conn, make_job(job_url="https://example.com/job/1", match_score=90))
    storage.save_evaluated(conn, make_job(job_url="https://example.com/job/2", resume_fit="GOOD_MATCH",
                                          match_score=40, apply_type="External"))
    storage.save_evaluated(conn, make_job(job_url="https://example.com/job/3", resume_fit="LOW_MATCH"))

    path = tmp_path / "jobs.xlsx"
    assert storage.export_excel(conn, path) == 2
    wb = load_workbook(path)
    assert wb.sheetnames == ["Jobs"]
    ws = wb["Jobs"]
    headers = [c.value for c in ws[1]]
    assert headers == [h for h, _ in storage.SHEET_COLUMNS] and len(headers) == 14
    assert ws.freeze_panes == "A2"
    assert ws.auto_filter.ref == "A1:N3"
    assert ws.max_row == 3
    first = {h: c for h, c in zip(headers, ws[2])}
    assert first["Match %"].value == 90 and first["Fit"].value == "STRONG_MATCH"
    assert first["Experience"].value == "Eligible" and first["Posted"].value == "2 hours ago"
    assert first["Apply Link"].hyperlink.target == "https://example.com/job/1"
    assert first["Fit"].fill.fgColor.rgb.endswith("C6EFCE")
    assert "Description" not in headers                    # no raw JD dumps


def test_filtered_export_bytes(conn, tmp_path):
    seed_jobs(conn)
    data, count = storage.export_excel_bytes(conn, {"source": "naukri", "date": "today"})
    assert count == 50
    path = tmp_path / "f.xlsx"
    path.write_bytes(data)
    ws = load_workbook(path)["Jobs"]
    assert ws.max_row == 51 and {ws.cell(r, 8).value for r in range(2, 52)} == {"naukri"}


def test_export_empty_db(conn, tmp_path):
    assert storage.export_excel(conn, tmp_path / "e.xlsx") == 0
    assert load_workbook(tmp_path / "e.xlsx").sheetnames == ["Jobs"]
