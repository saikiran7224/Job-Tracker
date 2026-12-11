"""The pure-Python database layer (stdlib sqlite3 / PyMySQL), with no compiled extensions."""
import re
import threading
from pathlib import Path

import pytest

from conftest import make_job
from core import db, storage

ROOT = Path(__file__).resolve().parent.parent


# ------------------------------------------------------------------ URLs

def test_mysql_url_parsing_and_lazy_pool():
    engine = db.make_engine("mysql+pymysql://u:p%40ss+word@127.0.0.1:3307/jobs?charset=utf8mb4")
    assert engine.settings == {"backend": "mysql", "host": "127.0.0.1", "port": 3307, "user": "u",
                               "password": "p@ss word", "database": "jobs", "charset": "utf8mb4"}
    assert db.backend_name(engine) == "MySQL" and engine.pool_size == 5
    assert engine._created == 0                                     # no connection opened yet
    assert "p@ss" not in repr(engine) and "p@ss" not in engine.display_url()


def test_mysql_url_from_env_round_trips():
    url = db.resolve_db_url({"MYSQL_HOST": "db.local", "MYSQL_USER": "me", "MYSQL_PASSWORD": "p@ss word"})
    settings = db.parse_url(url)
    assert (settings["host"], settings["port"], settings["user"], settings["password"], settings["database"]) == \
        ("db.local", 3306, "me", "p@ss word", "jobs")


def test_mysql_sql_placeholders():
    engine = db.make_engine("mysql://u:p@h/jobs")
    assert engine.sql("SELECT * FROM jobs WHERE source = ? AND source LIKE 'google:%'") == \
        "SELECT * FROM jobs WHERE source = %s AND source LIKE 'google:%%'"
    assert engine.insert_ignore == "INSERT IGNORE"
    sqlite = db.make_engine("sqlite://")
    assert sqlite.sql("x = ?") == "x = ?" and sqlite.insert_ignore == "INSERT OR IGNORE"


def test_sqlite_url_forms():
    assert db.parse_url("sqlite:///C:/data/jobs.db")["path"] == "C:/data/jobs.db"
    assert db.parse_url("sqlite:////home/me/jobs.db")["path"] == "/home/me/jobs.db"
    assert db.parse_url("sqlite:///relative.db")["path"] == "relative.db"
    assert db.parse_url("sqlite://")["path"] == ":memory:"
    with pytest.raises(ValueError):
        db.parse_url("postgres://x")


# ------------------------------------------------------------------ MySQL pool (fake connections)

class FakeCursor:
    rowcount, lastrowid = 1, 7

    def execute(self, sql, params):
        self.sql, self.params = sql, params

    def fetchall(self):
        return [{"n": 1}]


class FakeConnection:
    def __init__(self):
        self.pings = self.commits = self.rollbacks = 0

    def ping(self, reconnect):
        assert reconnect is True
        self.pings += 1

    def cursor(self):
        self.last = FakeCursor()
        return self.last

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass


def test_mysql_pool_reuses_pings_commits_and_rolls_back(monkeypatch):
    engine = db.make_engine("mysql+pymysql://u:p@h/jobs")
    made = []
    monkeypatch.setattr(engine, "_mysql_connect", lambda: made.append(FakeConnection()) or made[-1])

    assert engine.scalar("SELECT COUNT(*) AS n FROM jobs WHERE source = ?", ("x",)) == 1
    assert made[0].last.sql == "SELECT COUNT(*) AS n FROM jobs WHERE source = %s" and made[0].last.params == ("x",)
    assert engine.execute("UPDATE jobs SET notes = ?", ("a",)) == (1, 7)
    assert len(made) == 1 and made[0].pings == 1 and made[0].commits == 2    # reused; pinged when reused
    with pytest.raises(RuntimeError):
        with engine.transaction():
            raise RuntimeError("boom")
    assert made[0].rollbacks == 1 and len(made) == 1


def test_mysql_pool_never_exceeds_its_size(monkeypatch):
    engine = db.Database("mysql://u:p@h/jobs", pool_size=2)
    made = []
    monkeypatch.setattr(engine, "_mysql_connect", lambda: made.append(FakeConnection()) or made[-1])
    first, second = engine._checkout(), engine._checkout()
    releaser = threading.Timer(0.2, lambda: engine._release(first))
    releaser.start()
    third = engine._checkout()                         # waits for a free connection instead of opening a 3rd
    assert third is first and len(made) == 2
    engine._release(second)
    engine._release(third)


# ------------------------------------------------------------------ SQLite

def test_sqlite_wal_and_threads(tmp_path):
    engine = storage.connect(tmp_path / "t.db", seed=False)
    assert engine.scalar("PRAGMA journal_mode") == "wal"
    errors = []

    def worker(n):
        try:
            for i in range(25):
                storage.save_job(engine, make_job(job_url=f"https://x/{n}/{i}"))
                storage.query_jobs(engine, {"view": "all"})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors and engine.scalar("SELECT COUNT(*) FROM jobs") == 100


def test_transaction_rolls_back_on_error(engine):
    with pytest.raises(RuntimeError):
        with engine.transaction() as tx:
            tx.execute("INSERT INTO app_config (config_key, value_json, updated_at) VALUES ('k', '1', 'now')")
            raise RuntimeError("boom")
    assert engine.scalar("SELECT COUNT(*) FROM app_config") == 0


def test_rows_are_dicts(engine):
    storage.save_job(engine, make_job())
    row = engine.fetchone("SELECT title, company FROM jobs")
    assert row == {"title": "Java Developer", "company": "Acme"}


def test_long_values_are_truncated_to_column_size(engine):
    assert storage.save_job(engine, make_job(title="T" * 900, company="C" * 400))
    row = engine.fetchone("SELECT title, company FROM jobs")
    assert len(row["title"]) == 500 and len(row["company"]) == 255


# ------------------------------------------------------------------ no compiled ORM

def test_sqlalchemy_is_gone():
    name = "sql" + "alchemy"                       # spelled in two parts so this file does not match itself
    importing = re.compile(rf"^\s*(?:import|from)\s+{name}\b", re.MULTILINE)
    assert name not in (ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
    for folder in ("core", "web", "scrapers", "apply", "tests"):
        for path in (ROOT / folder).glob("*.py"):
            assert not importing.search(path.read_text(encoding="utf-8")), path
    for script in ("start.bat", "start.sh"):
        assert name not in (ROOT / script).read_text(encoding="utf-8").lower(), script
