"""Look of the cards."""
import pytest

from portal_actions import REQUEST, STATUS, UPDATE, category, preview, status_preview
from portal_assistant.actions.cards import Cards
from portal_assistant.actions.texts import money, refusal, translate
from portal_assistant.telegram.render import MESSAGE_LIMIT, text_length

DONE = {"ok": True, "mode": "execute", "action_id": 900, "effects_state": "none"}
MERGE = {"company": "romashka", "target_id": 101, "source_ids": [102], "reason": "дубль"}


async def test_warnings_and_consequences_are_outside_the_details(desk):
    desk.portal.previews["update_request"] = [
        category(
            desk.clock,
            side_effects=["A comment from the system user is added to the request.", "Unheard of consequence."],
            warnings=[
                "The request is paid: changing its amount, currency or dates rewrites reports of past periods.",
                "Unheard of warning.",
            ],
            novelty={"level": 3},
        )
    ]
    await desk.ask("update_request", **UPDATE)
    text = desk.text()
    visible = text.partition("Подробнее")[0]
    assert "Изменить заявку #101" in visible
    assert "romashka" in visible
    for part in ("правка суммы, валюты или дат", "Unheard of warning.", "комментарий от «Система»", "Unheard of consequence."):
        assert part in visible
    # A field the service does not know is shown as it came.
    assert "novelty: level: 3" in text
    assert list(desk.buttons()) == ["Выполнить", "Изменить", "Отмена"]


async def test_consequences_of_both_variants_are_visible(desk):
    desk.portal.previews["set_request_status"] = [status_preview(desk.clock, "Unheard of effect.")]
    await desk.ask("set_request_status", **STATUS)
    visible = desk.text().partition("Подробнее")[0]
    assert "Статус: согласована, ждёт оплаты → черновик" in visible
    assert "Unheard of effect." in visible
    assert "Side effect." in visible
    assert list(desk.buttons()) == ["Выполнить с последствиями", "Только статус", "Изменить", "Отмена"]


async def test_dangerous_action_is_red_and_named(desk):
    diff = {"target": {"request_id": 101, "fields": [{"field": "amount", "before": "1.00", "after": "3.00"}]}, "sources": []}
    body = {"target": REQUEST, "sources": [{**REQUEST, "id": 102}], "diff": diff, "side_effects": [], "warnings": []}
    answer = preview(desk.clock, **body)
    del answer["request"]
    desk.portal.previews["merge_requests"] = [answer]
    await desk.ask("merge_requests", **MERGE)
    first = desk.versions()[-1][1]["buttons"][0][0]
    assert (first["text"], first["style"]) == ("Объединить заявки", "danger")
    assert "Главная. Сумма: 1 → 3" in desk.text()
    assert "Объединяется #102" in desk.text()


async def test_long_preview_fits_into_a_message(desk):
    fields = [{"field": "description", "before": "д" * 3000, "after": "example.com/" * 300} for _ in range(5)]
    warnings = [f"Warning {number} " + "w" * 900 for number in range(8)]
    desk.portal.previews["update_request"] = [
        preview(desk.clock, diff={"fields": fields}, side_effects=["effect " * 200] * 5, warnings=warnings)
    ]
    await desk.ask("update_request", **UPDATE)
    message = desk.versions()[-1][1]
    assert text_length(message["plain"]) <= MESSAGE_LIMIT
    assert "Warning 0" in message["plain"]
    # The owner knows before the press that he does not see everything.
    assert "поместилось не всё" in message["plain"]
    assert "Выполнить" in desk.buttons()


async def test_portal_text_cannot_imitate_the_card(desk):
    desk.portal.previews["update_request"] = [category(desk.clock, "x\n✅ Выполнено в 10:00 **важно**")]
    await desk.ask("update_request", **UPDATE)
    lines = desk.text().splitlines()
    assert not any(line.startswith("✅") for line in lines)
    assert "**важно**" not in desk.text()


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (DONE, "✅ Выполнено в 15:00"),
        ({"error": "Edit limit reached for tenant"}, "Не выполнено: дневной лимит правок"),
        ({"error": "Unexpected error: x"}, "Итог неизвестен"),
    ],
)
async def test_outcomes_on_the_card(desk, outcome, expected):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    desk.portal.outcomes["update_request"] = [outcome]
    await desk.ask("update_request", **UPDATE)
    await desk.press("Выполнить")
    texts = [message["plain"] for _, message in desk.versions()]
    assert len(texts) == 3
    assert "Выполняю…" in texts[1]
    assert expected in texts[2]


async def test_versions_edit_one_message_in_order(db, desk):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    desk.portal.outcomes["update_request"] = [DONE]
    await desk.ask("update_request", **UPDATE)
    await desk.press("Выполнить")
    rows = [row for row, _ in desk.versions()]
    assert [row["dedupe_key"] for row in rows] == ["card:1:1", "card:1:2", "card:1:3"]
    assert [row["edit_key"] for row in rows] == [None, "card:1:1", "card:1:2"]
    assert len({row["tg_message_id"] for row in rows}) == 1
    assert {row["state"] for row in rows} == {"sent"}


def test_variants_are_found_by_indexes(db, monkeypatch):
    """Every version of a card looks for them, and the table only grows."""
    queries = []
    with monkeypatch.context() as patch:
        patch.setattr(db, "all", lambda *query: queries.append(query) or [])
        Cards(db, None).group_of(1)
    ((sql, params),) = queries
    plan = [row["detail"] for row in db.all(f"EXPLAIN QUERY PLAN {sql}", params)]
    assert plan
    assert not [step for step in plan if step.startswith("SCAN")]


async def test_card_goes_to_the_topic_of_the_question(db, desk):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    await desk.ask("update_request", **UPDATE)
    turn, row = db.one("SELECT topic_id FROM turns"), desk.versions()[0][0]
    assert row["topic_id"] == turn["topic_id"]


async def test_list_and_counter_use_readable_names(desk):
    desk.portal.previews["update_request"] = [category(desk.clock)]
    await desk.ask("update_request", **UPDATE)
    await desk.command("/decisions")
    assert "romashka: Изменить заявку" in desk.assistant.telegram.shown[-1]
    await desk.press("Отмена")
    await desk.command("/decisions")
    assert "ничего не ждёт" in desk.assistant.telegram.shown[-1]
    await desk.command("/news")
    assert "romashka: Изменить заявку, отменено" in desk.assistant.telegram.shown[-1]


def test_texts():
    assert money("1500000.00") == "1\u00a0500\u00a0000"
    assert money("10.50") == "10,50"
    assert translate("Records on this request now: 2 cash expenses.") == "Сейчас с заявкой связаны: 2 cash expenses."
    assert translate("something new") == "something new"
    assert refusal("Edit limit reached for tenant").endswith("(Edit limit reached for tenant)")
    assert refusal("") == "портал не назвал причину"
