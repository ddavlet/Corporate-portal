"""Hints for speech recognition. All names are invented."""
import json
import re
from pathlib import Path

import pytest

from assistant import Assistant
from fakes import FakeTools, message_update, voice_update
from portal_assistant.portal.mcp_client import ToolResult
from portal_assistant.voice import keyterms as module
from portal_assistant.voice.keyterms import MAX_TERMS, choose, clean_term

BACKEND = Path(__file__).resolve().parents[2] / "backend_v2" / "apps"
COMPANIES = [{"id": 1, "subdomain": "romashka", "name": 'ООО "Ромашка"'}, {"id": 2, "subdomain": "vasilek", "name": "Василёк"}]
PEOPLE = [{"name": "Петров Пётр", "uses": 9}, {"name": "Сидорова Анна", "uses": 1}]
EMPLOYEES = [{"name": "Тестов Тест", "uses": 4}, {"name": "петров пётр", "uses": 2}]
VENDORS = [{"name": "MCHJ «Бумага»", "uses": 7}, {"name": "Склад [1]", "uses": 2}]


class Sql(FakeTools):
    """postgres-mcp: the text of a Python list."""

    def __init__(self):
        super().__init__()
        self.rows = {module.PEOPLE_SQL: PEOPLE, module.EMPLOYEES_SQL: EMPLOYEES, module.VENDORS_SQL: VENDORS}

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        rows = self.rows[arguments["sql"]]
        return rows if isinstance(rows, ToolResult) else ToolResult(str(rows))


@pytest.fixture
def assistant(db, clock, tmp_path):
    # A list comes as one JSON value per item.
    companies = ToolResult("\n".join(json.dumps(item, ensure_ascii=False) for item in COMPANIES))
    portal = FakeTools(results={"list_my_companies": companies})
    return Assistant(db, clock, tmp_path, portal=portal, sql={"portal_db": Sql()})


@pytest.mark.parametrize(
    ("name", "term"),
    [
        ('ООО "Ромашка"', "Ромашка"),
        ("«Василёк» MCHJ", "Василёк"),
        ("ИП Петров П.", "Петров П"),
        ("Склад [1] {a}\\<b>", "Склад 1 a b"),
        ("Ромашка\nплюс", "Ромашка плюс"),
        ("Кооператив", "Кооператив"),
        ("один два три четыре пять шесть", None),
        ("а-б-в-г-д-е", None),
        ("я" * 51, None),
        ("ООО", None),
        ("12345", None),
        ("", None),
    ],
)
def test_names_fit_the_limits_of_the_provider(name, term):
    assert clean_term(name, is_organization=True) == term


def test_name_of_a_person_is_kept():
    assert clean_term("Ип Анна") == "Ип Анна"


def test_no_more_than_a_hundred_and_every_group_has_a_place():
    people, vendors = [f"Имя {n}" for n in range(300)], [f"Фирма {n}" for n in range(300)]
    terms = choose(["Ромашка", "ромашка"], people, vendors)
    assert len(terms) == MAX_TERMS
    assert [source for _, source in terms] == ["company"] + ["person"] * 50 + ["vendor"] * 49
    assert len(choose([], people, vendors[:3])) == MAX_TERMS
    assert [source for _, source in choose([], people, vendors[:3])].count("person") == MAX_TERMS - 3
    assert len(choose([f"Компания {n}" for n in range(150)], people, vendors)) == MAX_TERMS


async def test_order_of_the_portal(assistant):
    assert await assistant.keyterms.refresh_if_due() is True
    assert assistant.keyterms.current() == [
        "Ромашка", "Василёк", "Петров Пётр", "Сидорова Анна", "Тестов Тест", "Бумага", "Склад 1",
    ]  # fmt: skip
    # Nothing but the fixed queries reaches the database.
    calls = assistant.registry._sql["portal_db"].calls
    assert [arguments["sql"] for _, arguments in calls] == [module.PEOPLE_SQL, module.EMPLOYEES_SQL, module.VENDORS_SQL]


async def test_mentioned_by_the_owner_go_first(assistant):
    await assistant.receive(
        message_update(1, "где василёк"),
        message_update(2, "спроси Сидорову про склад 1"),
        # Not his words.
        message_update(3, "ромашка ромашка", forward_origin={"type": "user"}),
        message_update(4, "ромашка", forward_origin={"type": "user"}),
    )
    await assistant.keyterms.refresh()
    assert assistant.keyterms.current() == [
        "Василёк", "Ромашка", "Сидорова Анна", "Петров Пётр", "Тестов Тест", "Склад 1", "Бумага",
    ]  # fmt: skip


async def test_old_mentions_do_not_count(assistant, clock):
    await assistant.receive(message_update(1, "где василёк"))
    clock.advance(days=91)
    await assistant.keyterms.refresh()
    assert assistant.keyterms.current()[0] == "Ромашка"


async def test_refresh_once_a_day_and_after_the_login(assistant, clock):
    sql = assistant.registry._sql["portal_db"]
    assistant.keyterms._is_ready = lambda: False
    assert await assistant.keyterms.refresh_if_due() is None
    assert sql.calls == []
    assistant.keyterms._is_ready = lambda: True
    assert await assistant.keyterms.refresh_if_due() is True
    clock.advance(hours=23)
    assert await assistant.keyterms.refresh_if_due() is None
    clock.advance(hours=1)
    sql.rows[module.VENDORS_SQL] = []
    assert await assistant.keyterms.refresh_if_due() is True
    # A term that has left the list is not sent any more.
    assert "Бумага" not in assistant.keyterms.current()


@pytest.mark.parametrize(
    "broken",
    [ToolResult("Error: canceled", True), ToolResult("Error: relation does not exist"), RuntimeError("no network")],
    ids=["refused", "text", "raised"],
)
async def test_failed_refresh_keeps_the_list_and_the_recognition(assistant, clock, broken):
    await assistant.keyterms.refresh()
    before = assistant.keyterms.current()
    clock.advance(days=1)
    assistant.portal.results["list_my_companies"] = broken
    assert await assistant.keyterms.refresh_if_due() is False
    assert assistant.keyterms.current() == before
    await assistant.receive(voice_update(1))
    await assistant.listen()
    assert assistant.speech.requests[0].content.decode().count('name="keyterms"') == len(before)


async def test_empty_answer_of_the_database(assistant):
    assistant.registry._sql["portal_db"].rows[module.VENDORS_SQL] = ToolResult("No results")
    await assistant.keyterms.refresh()
    assert "Ромашка" in assistant.keyterms.current()


def test_queries_only_read_known_tables():
    models = "\n".join(
        (BACKEND / path).read_text("utf-8")
        for path in ("modules/requests/models.py", "modules/vendors/models.py", "modules/payroll/models.py")
    )
    known = {*re.findall(r'db_table = "(\w+)"', models), "accounts_user", "tenants_tenant"}
    for sql in (module.PEOPLE_SQL, module.EMPLOYEES_SQL, module.VENDORS_SQL):
        assert sql.startswith("SELECT ")
        assert re.search(r"LIMIT \d+$", sql)
        assert set(re.findall(r"(?:FROM|JOIN) (\w+)", sql)) <= known
