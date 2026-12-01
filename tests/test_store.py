import threading
import time

from store import MAX_ATTEMPTS, Store


def make(tmp_path):
    return Store(tmp_path / "library.db")


def lesson(s):
    course = s.course_for("C", "c")
    return s.create_lesson(course["id"], "L", "l", "", 1.0, "ur", "2024-01-01 10:00")


def test_schema_created(tmp_path):
    s = make(tmp_path)
    names = {r[0] for r in s.conn().execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"courses", "lessons", "sessions", "jobs", "settings"} <= names
    assert s.conn().execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_claim_is_atomic(tmp_path):
    s = make(tmp_path)
    lid = lesson(s)
    s.create_job(lid, "transcribe")
    results = []

    def grab():
        results.append(s.claim_job("transcribe"))

    threads = [threading.Thread(target=grab) for _ in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    claimed = [r for r in results if r is not None]
    assert len(claimed) == 1
    assert claimed[0]["state"] == "running"
    assert s.claim_job("transcribe") is None


def test_claim_takes_oldest_and_only_its_kind(tmp_path):
    s = make(tmp_path)
    lid = lesson(s)
    first = s.create_job(lid, "transcribe")
    s.create_job(lid, "transcribe")
    s.create_job(lid, "notes")
    assert s.claim_job("transcribe")["id"] == first
    assert s.claim_job("notes")["kind"] == "notes"


def test_requeue_running(tmp_path):
    s = make(tmp_path)
    lid = lesson(s)
    job = s.create_job(lid, "transcribe")
    s.claim_job("transcribe")
    assert s.requeue_running() == (1, 0)
    row = s.get_job(job)
    assert row["state"] == "queued" and row["attempts"] == 1


def test_attempts_limit(tmp_path):
    s = make(tmp_path)
    lid = lesson(s)
    job = s.create_job(lid, "transcribe")
    for _ in range(MAX_ATTEMPTS - 1):
        s.claim_job("transcribe")
        assert s.requeue_running() == (1, 0)
    s.claim_job("transcribe")
    assert s.requeue_running() == (0, 1)
    row = s.get_job(job)
    assert row["state"] == "error" and row["attempts"] == MAX_ATTEMPTS
    assert s.claim_job("transcribe") is None


OLD_LESSONS = """CREATE TABLE lessons(id INTEGER PRIMARY KEY, course_id INTEGER, number INTEGER, title TEXT, slug TEXT,
  url TEXT, source TEXT DEFAULT 'v2', audio_path TEXT, md_path TEXT, json_path TEXT, notes_path TEXT,
  duration REAL, speed REAL DEFAULT 1, language TEXT, recorded_at TEXT, status TEXT, quality TEXT,
  created_at REAL, updated_at REAL)"""


def test_old_lessons_table_gets_section_and_teacher(tmp_path):
    import sqlite3
    path = tmp_path / "library.db"
    old = sqlite3.connect(path)
    old.execute(OLD_LESSONS)
    old.execute("INSERT INTO lessons(id, course_id, title, slug, status, created_at) VALUES(1, 1, 'Old lesson', 'old', 'done', 1)")
    old.commit()
    old.close()

    def columns(s):
        return [r["name"] for r in s.conn().execute("PRAGMA table_info(lessons)")]

    s = Store(path)
    assert {"section", "teacher"} <= set(columns(s))
    row = s.get_lesson(1)
    assert row["title"] == "Old lesson" and row["section"] == "" and row["teacher"] == ""
    before = columns(s)
    again = Store(path)
    assert columns(again) == before and again.get_lesson(1)["title"] == "Old lesson"


def test_courses_list_sections_and_teachers_newest_first(tmp_path):
    s = make(tmp_path)
    course = s.course_for("C", "c")
    other = s.course_for("D", "d")
    for title, section, teacher in [("a", "Link building", "Sample Teacher"), ("b", "", ""),
                                    ("c", "Keyword research", "Sample Teacher"), ("d", " Link building ", "Second Teacher")]:
        lid = s.create_lesson(course["id"], title, title, "", 1.0, "ur", "2024-01-01 10:00", section=section, teacher=teacher)
        s.update_lesson(lid, status="done")
        time.sleep(0.01)
    hidden = s.create_lesson(course["id"], "e", "e", "", 1.0, "ur", "2024-01-01 10:00", section="Hidden", teacher="Hidden Teacher")
    s.update_lesson(hidden, status="empty")
    found = {c["name"]: c for c in s.courses()}
    assert found["C"]["sections"] == ["Link building", "Keyword research"]
    assert found["C"]["teachers"] == ["Second Teacher", "Sample Teacher"]
    assert found["D"]["sections"] == [] and found["D"]["teachers"] == [] and found["C"]["lessons"] == 4
    assert other["id"] != course["id"]
