import sqlite3

import pytest

from portal_assistant.storage import db as db_module
from portal_assistant.storage.db import Database, StorageError, from_iso, to_iso
from portal_assistant.storage.stemming import fts_query, stem_text

TABLES = {
    "schema_migrations", "settings", "updates", "topics", "messages", "messages_fts", "epochs", "turns",
    "steps", "tool_calls", "actions", "cards", "decision_items", "outbox", "memory_docs", "memory_notes",
    "memory_notes_fts", "digest_runs", "usage", "budget_days", "keyterms", "provider_cleanup", "seen_urls", "files",
    "voice_jobs", "voice_corrections", "web_searches",
}  # fmt: skip


def schema(db):
    return [tuple(row) for row in db.all("SELECT type, name, sql FROM sqlite_master ORDER BY type, name")]


def add_message(db, text):
    return db.insert(
        "INSERT INTO messages (direction, text, text_stem, created_at) VALUES ('in', ?, ?, ?)",
        (text, stem_text(text), db.now_iso()),
    )


def search(db, query):
    return [
        row["id"]
        for row in db.all(
            "SELECT m.id FROM messages_fts f JOIN messages m ON m.id = f.rowid WHERE messages_fts MATCH ? ORDER BY m.id",
            (fts_query(query),),
        )
    ]


def test_fleeting_vowel_is_the_same_word(db):
    ids = [add_message(db, text) for text in ("Сколько заявок", "Одна заявка", "Пять карточек", "Срок оплаты")]
    assert search(db, "заявка") == search(db, "заявок") == ids[:2]
    assert search(db, "карточка") == [ids[2]]
    assert search(db, "сроки") == [ids[3]]


def test_migrations_from_scratch(db):
    assert TABLES <= {row["name"] for row in db.all("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert db.one("PRAGMA journal_mode")[0] == "wal"
    assert db.one("PRAGMA foreign_keys")[0] == 1


def test_second_start_changes_nothing(tmp_path, clock):
    first = Database(tmp_path / "a.db", now=clock)
    first.set_setting("key", "value")
    before = schema(first), [tuple(row) for row in first.all("SELECT * FROM schema_migrations")]
    first.close()
    clock.advance(days=1)
    second = Database(tmp_path / "a.db", now=clock)
    assert (schema(second), [tuple(row) for row in second.all("SELECT * FROM schema_migrations")]) == before
    assert second.get_setting("key") == "value"
    second.close()


def test_failed_migration_leaves_no_traces(tmp_path, clock, monkeypatch):
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "0001_broken.sql").write_text("CREATE TABLE a (id INTEGER); CREATE TABLE a (id INTEGER);")
    monkeypatch.setattr(db_module, "MIGRATIONS_DIR", migrations)
    with pytest.raises(sqlite3.Error):
        Database(tmp_path / "b.db", now=clock)
    raw = sqlite3.connect(tmp_path / "b.db")
    assert raw.execute("SELECT count(*) FROM sqlite_master WHERE name = 'a'").fetchone()[0] == 0
    assert raw.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] == 0
    raw.close()


def test_older_code_opens_a_newer_database(tmp_path, clock):
    first = Database(tmp_path / "a.db", now=clock)
    first.execute("INSERT INTO schema_migrations VALUES (9999, '9999_future', 'x')")
    first.close()
    Database(tmp_path / "a.db", now=clock).close()


def test_second_process_is_refused(db, tmp_path, clock):
    with pytest.raises(StorageError):
        Database(tmp_path / "assistant.db", now=clock)


def test_transaction_rolls_back_with_nested_part(db):
    with pytest.raises(RuntimeError):
        with db.transaction():
            db.set_setting("a", "1")
            with db.transaction():
                db.set_setting("b", "1")
            raise RuntimeError
    assert db.get_setting("a") is None and db.get_setting("b") is None
    db.set_setting("a", "2")
    assert db.get_setting("a") == "2"


NOW = "2026-03-12T10:00:00.000000+00:00"
UNIQUE_ROWS = {
    "update": ("INSERT INTO updates (update_id, payload, received_at) VALUES (1, '{}', ?)", (NOW,)),
    "main_topic": ("INSERT INTO topics (kind, title, created_at) VALUES ('digests', 'Сводки', ?)", (NOW,)),
    "outbox": ("INSERT INTO outbox (dedupe_key, payload, created_at) VALUES ('k', '{}', ?)", (NOW,)),
    "decision": (
        "INSERT INTO decision_items (tag, step_key, company, title, created_at) VALUES ('t', '1', 'c', 'x', ?)",
        (NOW,),
    ),
    "auto_digest": (
        "INSERT INTO digest_runs (day, trigger, state, created_at) VALUES ('2026-03-12', 'auto', 'done', ?)",
        (NOW,),
    ),
    "memory_call": (
        "INSERT INTO memory_notes (note_date, text, source, call_key, created_at) VALUES ('2026-03-12', 'x', 'assistant', 'k', ?)",
        (NOW,),
    ),
    "memory_version": (
        "INSERT INTO memory_docs (name, kind, version, content, created_at) VALUES ('n', 'journal', 1, '', ?)",
        (NOW,),
    ),
}


@pytest.mark.parametrize("sql,params", UNIQUE_ROWS.values(), ids=UNIQUE_ROWS)
def test_unique_rows(db, sql, params):
    db.execute(sql, params)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(sql, params)


def test_steps_and_tool_calls_are_unique(db):
    epoch = db.insert(
        "INSERT INTO epochs (kind, model, system_prompt, tools, opened_at, last_used_at) "
        "VALUES ('dialog', 'm', 'p', '[]', ?, ?)",
        (NOW, NOW),
    )
    turn = db.insert("INSERT INTO turns (created_at) VALUES (?)", (NOW,))
    step_sql = "INSERT INTO steps (turn_id, epoch_id, seq, kind, content, created_at) VALUES (?, ?, 0, 'user', '[]', ?)"
    step = db.insert(step_sql, (turn, epoch, NOW))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(step_sql, (turn, epoch, NOW))
    call_sql = (
        "INSERT INTO tool_calls (turn_id, step_id, tool_use_id, name, arguments, read_only, created_at) "
        "VALUES (?, ?, 'toolu_1', 'x', '{}', 1, ?)"
    )
    db.execute(call_sql, (turn, step, NOW))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(call_sql, (turn, step, NOW))


def test_manual_digest_and_case_topics_may_repeat(db):
    for _ in range(2):
        db.execute(
            "INSERT INTO digest_runs (day, trigger, state, created_at) VALUES ('2026-03-12', 'manual', 'done', ?)", (NOW,)
        )
        db.execute("INSERT INTO topics (kind, title, created_at) VALUES ('case', 'Дело', ?)", (NOW,))


def test_search_finds_another_word_form(db):
    rent = add_message(db, "Оплатили аренду офиса по заявке №1003")
    add_message(db, "Зарплата за март")
    assert search(db, "аренда офисов") == [rent]
    assert search(db, "заявки 1003") == [rent]


def test_search_treats_input_as_words(db):
    message = add_message(db, "Счёт «Ромашка»")
    assert search(db, 'ромашки" OR (счет*') == []
    assert search(db, 'ромашки (счет*') == [message]


def test_search_follows_an_edited_message(db):
    message = add_message(db, "Смотрю")
    db.execute("UPDATE messages SET text_stem = ? WHERE id = ?", (stem_text("Нашёл два платежа"), message))
    assert search(db, "платёж") == [message]
    assert search(db, "смотрю") == []


def test_iso_times_sort_as_text(clock):
    first = to_iso(clock())
    clock.advance(microseconds=1)
    assert first < to_iso(clock())
    assert from_iso(first).utcoffset().total_seconds() == 0
