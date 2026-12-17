"""
Database repository tests: save/get round-trips and ordering.
"""
import sqlite3
from datetime import datetime, timedelta

from jobhunt.db import JobHuntDB
from jobhunt.models import Job, Application, Profile, Resume


def _make_job(job_id: str, title: str, posted_date: datetime | None) -> Job:
    return Job(
        id=job_id,
        title=title,
        company="Acme",
        location="Remote",
        description="Do the thing",
        url=f"https://example.com/jobs/{job_id}",
        posted_date=posted_date,
        tags=["Engineering"],
        source="test",
        fit_score=0.8,
        fit_explanation="decent",
    )


def test_job_save_and_get_round_trip(tmp_path):
    db = JobHuntDB(str(tmp_path / "test.db"))
    job = _make_job("j1", "Engineer", datetime(2026, 8, 1, 12, 0, 0))
    assert db.save_job(job)
    retrieved = db.get_job("j1")
    assert retrieved is not None
    assert retrieved.title == "Engineer"
    assert retrieved.company == "Acme"
    assert retrieved.posted_date == job.posted_date
    assert retrieved.tags == ["Engineering"]
    assert retrieved.fit_score == 0.8
    assert retrieved.source == "test"


def test_get_jobs_orders_by_posted_date_desc(tmp_path):
    db = JobHuntDB(str(tmp_path / "test.db"))
    base = datetime(2026, 8, 1, 12, 0, 0)
    db.save_job(_make_job("old", "Old Job", base - timedelta(days=30)))
    db.save_job(_make_job("new", "New Job", base))
    db.save_job(_make_job("none", "No Date", None))
    jobs = db.get_jobs()
    assert [j.id for j in jobs] == ["new", "old", "none"]


def test_application_save_and_get_round_trip(tmp_path):
    db = JobHuntDB(str(tmp_path / "test.db"))
    db.save_job(_make_job("j1", "Engineer", None))
    app = Application(job_id="j1", status="applied", applied_date=datetime(2026, 8, 2), notes="n")
    assert db.save_application(app)
    retrieved = db.get_application("j1")
    assert retrieved is not None
    assert retrieved.status == "applied"
    assert retrieved.applied_date == app.applied_date
    assert retrieved.notes == "n"


def test_embedding_save_and_get_round_trip(tmp_path):
    db = JobHuntDB(str(tmp_path / "test.db"))
    vector = [0.1, 0.2, 0.3]
    assert db.save_embedding("job", "j1", vector)
    assert db.get_embedding("job", "j1") == vector
    assert db.get_embedding("job", "missing") is None


def test_profile_save_and_get_round_trip(tmp_path):
    db = JobHuntDB(str(tmp_path / "test.db"))
    profile = Profile(name="Ada Lovelace", email="ada@example.com", skills=["Python"])
    assert db.save_profile(profile)
    retrieved = db.get_profile()
    assert retrieved is not None
    assert retrieved.name == "Ada Lovelace"
    assert retrieved.skills == ["Python"]


def test_resume_save_and_get_round_trip(tmp_path):
    db = JobHuntDB(str(tmp_path / "test.db"))
    resume = Resume(id="r1", job_id="j1", content="content", path="/tmp/r1.docx", generated_at=datetime(2026, 8, 1))
    assert db.save_resume(resume)
    retrieved = db.get_resume("r1")
    assert retrieved is not None
    assert retrieved.path == "/tmp/r1.docx"
    assert retrieved.generated_at == resume.generated_at


def test_favourite_set_check_and_list_round_trip(tmp_path):
    db = JobHuntDB(str(tmp_path / "test.db"))
    db.save_job(_make_job("j1", "Engineer", None))
    db.save_job(_make_job("j2", "Manager", None))

    assert db.is_favourite("j1") is False
    assert db.set_favourite("j1", True) is True
    assert db.is_favourite("j1") is True
    # Marking twice is idempotent.
    assert db.set_favourite("j1", True) is True
    assert db.get_favourited_job_ids() == ["j1"]

    favourited = db.list_favourited_jobs()
    assert [job.id for job in favourited] == ["j1"]
    assert favourited[0].title == "Engineer"

    assert db.set_favourite("j1", False) is True
    assert db.is_favourite("j1") is False
    assert db.get_favourited_job_ids() == []
    assert db.list_favourited_jobs() == []


def test_favourites_survive_a_job_upsert(tmp_path):
    """save_job()'s INSERT OR REPLACE must not clear the favourite flag."""
    db = JobHuntDB(str(tmp_path / "test.db"))
    job = _make_job("j1", "Engineer", datetime(2026, 8, 1))
    db.save_job(job)
    db.set_favourite("j1", True)

    # A routine re-browse re-saves the same job with updated fields.
    job.title = "Senior Engineer"
    assert db.save_job(job) is True

    assert db.is_favourite("j1") is True
    assert [favourite.id for favourite in db.list_favourited_jobs()] == ["j1"]
    assert db.get_job("j1").title == "Senior Engineer"


def test_favourites_table_is_added_to_an_existing_database(tmp_path):
    """A database created before favourites existed keeps working: opening
    it adds the favourites table without touching the existing rows."""
    database_path = str(tmp_path / "legacy.db")
    connection = sqlite3.connect(database_path)
    connection.execute('''
        CREATE TABLE jobs (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            company TEXT NOT NULL,
            location TEXT,
            description TEXT,
            url TEXT,
            posted_date TEXT,
            salary TEXT,
            remote BOOLEAN,
            tags TEXT,
            source TEXT NOT NULL,
            fit_score REAL,
            fit_explanation TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    connection.execute(
        "INSERT INTO jobs (id, title, company, description, source) "
        "VALUES ('j1', 'Engineer', 'Acme', 'Do the thing', 'test')"
    )
    connection.commit()
    connection.close()

    db = JobHuntDB(database_path)
    # The pre-existing job is still readable ...
    assert [job.id for job in db.get_jobs()] == ["j1"]
    # ... and favourites work on it.
    assert db.is_favourite("j1") is False
    assert db.set_favourite("j1", True) is True
    assert [job.id for job in db.list_favourited_jobs()] == ["j1"]


def test_list_favourited_jobs_drops_deleted_jobs(tmp_path):
    db = JobHuntDB(str(tmp_path / "test.db"))
    db.save_job(_make_job("j1", "Engineer", None))
    db.set_favourite("j1", True)
    with sqlite3.connect(str(tmp_path / "test.db")) as connection:
        connection.execute("DELETE FROM jobs WHERE id = 'j1'")
        connection.commit()
    assert db.get_favourited_job_ids() == ["j1"]
    assert db.list_favourited_jobs() == []


def _save_search_jobs(db):
    """Seed jobs whose title, company, and location are each searchable."""
    base = datetime(2026, 8, 1, 12, 0, 0)
    for index, (job_id, title, company, location) in enumerate([
        ("j1", "Python Engineer", "Acme", "Remote"),
        ("j2", "Backend Developer", "Initech", "Berlin"),
        ("j3", "Data Scientist", "Acme Labs", "New York"),
        ("j4", "Python Trainer", "Globex", "Remote"),
    ]):
        job = Job(
            id=job_id, title=title, company=company, location=location,
            description="d", url=f"https://example.com/{job_id}",
            posted_date=base - timedelta(days=index), tags=[], source="test",
        )
        db.save_job(job)


def test_get_jobs_search_matches_title_company_location(tmp_path):
    db = JobHuntDB(str(tmp_path / "test.db"))
    _save_search_jobs(db)
    # "python" hits two titles, "acme" hits two companies,
    # "remote" hits two locations (newest first).
    assert [j.id for j in db.get_jobs(search="python")] == ["j1", "j4"]
    assert [j.id for j in db.get_jobs(search="acme")] == ["j1", "j3"]
    assert [j.id for j in db.get_jobs(search="remote")] == ["j1", "j4"]


def test_get_jobs_search_is_case_insensitive_and_trimmed(tmp_path):
    db = JobHuntDB(str(tmp_path / "test.db"))
    _save_search_jobs(db)
    assert [j.id for j in db.get_jobs(search="PYTHON")] == ["j1", "j4"]
    assert [j.id for j in db.get_jobs(search="  acme  ")] == ["j1", "j3"]


def test_get_jobs_search_no_match_returns_empty(tmp_path):
    db = JobHuntDB(str(tmp_path / "test.db"))
    _save_search_jobs(db)
    assert db.get_jobs(search="quantum blockchain") == []


def test_get_jobs_search_respects_limit_and_offset(tmp_path):
    db = JobHuntDB(str(tmp_path / "test.db"))
    _save_search_jobs(db)
    # Both "python" jobs, fetched one at a time across two pages.
    page_one = db.get_jobs(limit=1, offset=0, search="python")
    page_two = db.get_jobs(limit=1, offset=1, search="python")
    assert [j.id for j in page_one + page_two] == ["j1", "j4"]


def test_count_jobs_with_search(tmp_path):
    db = JobHuntDB(str(tmp_path / "test.db"))
    _save_search_jobs(db)
    assert db.count_jobs() == 4
    assert db.count_jobs(search="python") == 2
    assert db.count_jobs(search="acme") == 2
    assert db.count_jobs(search="quantum") == 0
    assert db.count_jobs(search="") == 4


def test_get_jobs_search_matches_like_wildcards_literally(tmp_path):
    """``%`` and ``_`` in the search text are data, not LIKE wildcards."""
    db = JobHuntDB(str(tmp_path / "test.db"))
    base = datetime(2026, 8, 1, 12, 0, 0)
    for index, (job_id, title) in enumerate([
        ("w1", "100% Remote Role"),
        ("w2", "100 Remote Role"),
        ("w3", "a_b Engineer"),
        ("w4", "axb Engineer"),
    ]):
        db.save_job(_make_job(job_id, title, base - timedelta(days=index)))
    assert [j.id for j in db.get_jobs(search="100%")] == ["w1"]
    assert [j.id for j in db.get_jobs(search="a_b")] == ["w3"]
    assert db.count_jobs(search="100%") == 1
    assert db.count_jobs(search="a_b") == 1


def test_get_jobs_search_folds_non_ascii_case(tmp_path):
    """Case-insensitive search covers accented characters, not just ASCII."""
    db = JobHuntDB(str(tmp_path / "test.db"))
    base = datetime(2026, 8, 1, 12, 0, 0)
    for index, (job_id, title) in enumerate([
        ("u1", "MÜNCHEN Engineer"),
        ("u2", "École Data Scientist"),
        ("u3", "Munchen Analyst"),
    ]):
        db.save_job(_make_job(job_id, title, base - timedelta(days=index)))
    assert [j.id for j in db.get_jobs(search="münchen")] == ["u1"]
    assert [j.id for j in db.get_jobs(search="ÉCOLE")] == ["u2"]
    # The ASCII-only spelling does not match the accented title.
    assert [j.id for j in db.get_jobs(search="munchen")] == ["u3"]
    assert db.count_jobs(search="münchen") == 1
