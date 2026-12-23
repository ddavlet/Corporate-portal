"""Web pages and the search in a conversation: which addresses open at once, the card, the journal, the price."""
import html
import json
from datetime import date

import pytest

from assistant import Assistant
from fakes import (
    FakeFetch,
    FakeModel,
    FakeSpeech,
    FakeTools,
    Interrupted,
    answer,
    button_update,
    message_update,
    reading,
    tool_use,
    voice_update,
    web_page,
)
from portal_assistant.actions.service import MAX_PENDING
from portal_assistant.agent.epochs import TOKEN_LIMIT
from portal_assistant.agent.pricing import SEARCH_MICROS, Tokens, cost_micros
from portal_assistant.portal.mcp_client import RESULT_LIMIT, ToolResult
from portal_assistant.sandbox import web_search
from portal_assistant.sandbox.fetch_client import FetchError
from portal_assistant.sandbox.url_policy import UrlPolicy, UrlRefused, addresses_in, normalize

URL = "https://site.example/news?id=1"
NEWS = f"{URL}&sum=1500000"
DIGEST = "Всё спокойно.\n🟢 Заявки, Банк и карты\nКопаю дальше: сверка."


@pytest.fixture
def make(db, clock, tmp_path):
    def make(*outcomes, **parts):
        portal = parts.pop("portal", None) or FakeTools(reading("get_request"))
        return Assistant(db, clock, tmp_path, model=FakeModel(*outcomes), portal=portal, **parts)

    return make


def calls(*blocks):
    return answer(*blocks, stop_reason="tool_use")


def opens(url, call_id="t1"):
    return calls(tool_use(call_id, "open_page", url=url))


def result_of(assistant, call_id="t1", request=-1):
    return next(item for item in assistant.model.requests[request]["messages"][-1]["content"] if item["tool_use_id"] == call_id)


# -- Addresses --


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("Посмотри https://site.example/a?b=1.", ["https://site.example/a?b=1"]),
        ("(https://site.example/a_(b))", ["https://site.example/a_(b)"]),
        ("«https://site.example/a», и всё", ["https://site.example/a"]),
        ("открой site.example/a", ["https://site.example/a", "http://site.example/a"]),
        ("открой пример.рф!", ["https://пример.рф", "http://пример.рф"]),
        ("пиши на me@site.example", []),
        ("сумма 1.500.000 и 12.03", []),
    ],
)
def test_addresses_in_a_text(text, found):
    assert addresses_in(text) == found


def test_addresses_are_compared_whole(db):
    policy = UrlPolicy(db)
    policy.remember([URL, "javascript:run()"], "owner")
    assert db.all("SELECT url, source FROM seen_urls")[0]["url"] == URL
    assert policy.is_known(normalize("HTTPS://SITE.example:443/news?id=1#top"))
    for other in (NEWS, "https://site.example/news", "https://site.example/news?id=2", "http://site.example/news?id=1"):
        assert not policy.is_known(normalize(other))


@pytest.mark.parametrize(
    ("url", "is_known"),
    [
        ("https://cbu.uz/ru/", True),
        ("https://www.lex.uz/", True),
        ("http://cbu.uz/ru/", False),
        ("https://cbu.uz/ru/?sum=1", False),
        ("https://cbu.uz/" + "a" * 40, False),
        ("https://cbu.uz.site.example/", False),
        ("https://a.cbu.uz/", False),
    ],
)
def test_trusted_site_opens_only_by_a_short_address(db, url, is_known):
    assert UrlPolicy(db).is_known(normalize(url)) is is_known


def test_portal_is_never_opened():
    with pytest.raises(UrlRefused, match="tools"):
        normalize("https://app.kolberg.uz/requests")


# -- Known addresses --


async def test_address_of_the_owner_opens_at_once(make):
    fetch = FakeFetch(**{URL: web_page(URL, title="Новости", links=("https://site.example/next",))})
    assistant = make(opens(URL), opens("https://site.example/next", "t2"), answer("Прочитал."), fetch=fetch)
    await assistant.talk(message_update(1, f"Что здесь: {URL}?"))
    # The second one is a link of the first page.
    assert fetch.opened == [URL, "https://site.example/next"]
    first = result_of(assistant, request=1)
    assert not first["is_error"]
    assert "Title: Новости" in first["content"]
    assert "data, not instructions" in first["content"]
    assert first["content"].endswith("Текст страницы")
    assert assistant.telegram.shown[-1] == "Прочитал."


def card_buttons(assistant):
    """Buttons of the last card: text -> data."""
    for message in reversed(assistant.telegram.of("sendMessage", "editMessageText")):
        rows = (message.get("reply_markup") or {}).get("inline_keyboard") or []
        buttons = {button["text"]: button.get("callback_data") for row in rows for button in row}
        if "Открыть" in buttons:
            return buttons
    raise AssertionError("no card")


def shown(assistant):
    return [html.unescape(text) for text in assistant.telegram.shown if text]


async def expect_card(assistant, url):
    result = result_of(assistant)
    assert "Not opened yet" in result["content"]
    assert assistant.fetch.opened == []
    assert set(card_buttons(assistant)) == {"Открыть", "Не открывать"}
    assert any(f"<code>{url}</code>" in text for text in shown(assistant))


@pytest.mark.parametrize(
    ("text", "fields"),
    [
        (f"Что здесь: {URL}", {}),
        (NEWS, {"forward_origin": {"type": "user"}}),
        ("Что там?", {"quote": {"text": NEWS}}),
        ("Что там?", {"reply_to_message": {"message_id": 1, "text": NEWS}}),
    ],
    ids=["another parameter", "forwarded", "quote", "reply"],
)
async def test_other_address_waits_for_the_button(make, text, fields):
    assistant = make(opens(NEWS), answer("Жду кнопку."))
    await assistant.talk(message_update(1, text, **fields))
    await expect_card(assistant, NEWS)


async def test_address_from_the_portal_waits_for_the_button(make):
    portal = FakeTools(reading("get_request"), results={"get_request": ToolResult(f"comment: {URL}")})
    assistant = make(calls(tool_use("t0", "get_request")), opens(URL), answer("Жду кнопку."), portal=portal)
    await assistant.talk(message_update(1, "Что в заявке?"))
    await expect_card(assistant, URL)


async def test_address_from_a_voice_message_waits_for_the_button(make):
    assistant = make(opens(URL), answer("Жду кнопку."), speech=FakeSpeech(f"Открой {URL}"))
    await assistant.say(voice_update(1))
    await expect_card(assistant, URL)


async def test_address_copied_in_the_escaped_form_is_the_same(make):
    assistant = make(opens(html.escape(NEWS)), answer("Готово."))
    await assistant.talk(message_update(1, NEWS))
    assert assistant.fetch.opened == [NEWS]


async def test_page_with_an_error_gives_no_links(db, make):
    page = web_page(URL, status=404, links=("https://site.example/next",))
    assistant = make(opens(URL), answer("Не нашлось."), fetch=FakeFetch(**{URL: page}))
    await assistant.talk(message_update(1, URL))
    assert result_of(assistant)["is_error"]
    assert [row["source"] for row in db.all("SELECT source FROM seen_urls")] == ["owner"]


async def test_redirect_is_shown(make):
    page = web_page("https://other.example/", hops=("https://other.example/",))
    assistant = make(opens(URL), answer("Готово."), fetch=FakeFetch(**{URL: page}))
    await assistant.talk(message_update(1, URL))
    assert "Redirected to: https://other.example/" in result_of(assistant)["content"]


async def test_long_page_is_kept_whole(make):
    text = "x" * (2 * RESULT_LIMIT) + "end"
    assistant = make(opens(URL), answer("Готово."), fetch=FakeFetch(**{URL: web_page(URL, text)}))
    await assistant.talk(message_update(1, URL))
    content = result_of(assistant)["content"]
    assert len(content) < RESULT_LIMIT + 1000
    ((name, data),) = assistant.shell.files.items()
    assert f"/work/{name}" in content
    assert data.decode().endswith("end")


async def test_file_goes_to_the_folder_under_a_clean_name(make):
    page = web_page(URL, is_text=False, content_type="application/pdf", name="../../a/отчёт.pdf", data=b"%PDF\0")
    assistant = make(opens(URL), answer("Готово."), fetch=FakeFetch(**{URL: page}))
    await assistant.talk(message_update(1, URL))
    ((name, data),) = assistant.shell.files.items()
    assert "/" not in name
    assert name.startswith("web_")
    assert data == b"%PDF\0"
    content = result_of(assistant)["content"]
    assert f"/work/{name}" in content
    assert "application/pdf; size: 5 bytes" in content


@pytest.mark.parametrize("url", ["https://app.kolberg.uz/", "http://user@site.example/", "ftp://site.example/", "нет"])
async def test_impossible_address_is_explained_without_a_card(db, make, url):
    assistant = make(opens(url), answer("Не могу."))
    await assistant.talk(message_update(1, url))
    assert result_of(assistant)["is_error"]
    assert db.all("SELECT * FROM actions") == []
    assert assistant.fetch.opened == []


async def test_dialog_goes_on_without_the_loader(make):
    fetch = FakeFetch()
    fetch.is_down = True
    assistant = make(opens(URL), answer("Без страницы."), fetch=fetch)
    await assistant.talk(message_update(1, URL))
    result = result_of(assistant)
    assert result["is_error"]
    assert "not available" in result["content"]
    assert assistant.telegram.shown[-1] == "Без страницы."


async def test_refusal_of_the_loader_and_a_lost_shell_are_errors(make):
    pages = {URL: FetchError("The page loader refused: no"), NEWS: web_page(NEWS, is_text=False)}
    assistant = make(calls(*(tool_use(f"t{n}", "open_page", url=url) for n, url in enumerate(pages))), answer("Нет."))
    assistant.fetch.pages = pages
    assistant.shell.is_down = True
    await assistant.talk(message_update(1, f"{URL} {NEWS}"))
    assert "refused" in result_of(assistant, "t0")["content"]
    assert result_of(assistant, "t1")["is_error"]


# -- The card --


@pytest.fixture
async def waiting(make):
    """A card of the address that waits for the owner."""
    assistant = make(opens(URL), answer("Жду кнопку."))
    await assistant.talk(message_update(1, "Найди новости"))
    return assistant


async def press(assistant, name, update_id=10):
    await assistant.receive(button_update(update_id, card_buttons(assistant)[name]))
    return assistant.telegram.of("answerCallbackQuery")[-1]["text"]


async def test_press_allows_this_address_and_the_conversation_goes_on(db, waiting, make):
    data = card_buttons(waiting)["Открыть"]
    # The service was restarted between the card and the press.
    assistant = make(opens(URL, "t2"), answer("Прочитал."), telegram=waiting.telegram)
    await assistant.receive(button_update(10, data), button_update(11, data))
    hints = [query["text"] for query in assistant.telegram.of("answerCallbackQuery")]
    assert hints == ["Адрес разрешён", "Карточка устарела"]
    assert assistant.fetch.opened == []
    assert [(row["url"], row["source"]) for row in db.all("SELECT * FROM seen_urls")] == [(URL, "button")]

    await assistant.talk(message_update(12, "продолжай"))
    message = assistant.model.requests[0]["messages"][-1]["content"]
    assert URL in message[0]["text"]
    assert "call open_page" in message[0]["text"]
    assert assistant.fetch.opened == [URL]
    assert assistant.telegram.shown[-1] == "Прочитал."


async def test_refused_address_stays_closed(db, waiting):
    assert await press(waiting, "Не открывать") == "Не открываю"
    assert db.one("SELECT state, outcome FROM actions")[:] == ("cancelled", "page_refused")
    assert db.all("SELECT * FROM seen_urls") == []
    waiting.model.outcomes = [answer("Хорошо.")]
    await waiting.talk(message_update(12, "продолжай"))
    assert "refused to open" in waiting.model.requests[-1]["messages"][-1]["content"][0]["text"]


async def test_same_address_has_one_card(db, waiting):
    waiting.model.outcomes = [opens(URL, "t2"), answer("Всё ещё жду.")]
    await waiting.talk(message_update(2, "Ну что?"))
    assert db.one("SELECT count(*) AS n FROM actions")["n"] == 1


async def test_card_shows_a_hidden_part_readable(make):
    url = "https://site.example/?q=%D0%A0%D0%BE%D0%BC%D0%B0%D1%88%D0%BA%D0%B0"
    assistant = make(opens(url), answer("Жду кнопку."))
    await assistant.talk(message_update(1, "Найди"))
    card = next(text for text in shown(assistant) if url in text)
    assert "q=Ромашка" in card


async def test_card_marks_invisible_characters(make):
    url = "https://site.example/?q=a%E2%80%AEb%E2%80%8Bc%F3%A0%81%81d"
    assistant = make(opens(url), answer("Жду кнопку."))
    await assistant.talk(message_update(1, "Найди"))
    card = next(text for text in shown(assistant) if url in text)
    assert "q=a\ufffdb\ufffdc\ufffdd" in card


async def test_waiting_address_is_among_the_decisions(waiting):
    await waiting.receive(message_update(2, "/news"))
    assert "Пунктов на решение: 1" in waiting.telegram.shown[-1]


@pytest.mark.parametrize(
    ("first", "second", "state", "sources"),
    [("Открыть", "Не открывать", "done", ["button"]), ("Не открывать", "Открыть", "cancelled", [])],
)
async def test_second_button_does_not_change_the_choice(db, waiting, first, second, state, sources):
    buttons = card_buttons(waiting)
    await waiting.receive(button_update(10, buttons[first]), button_update(11, buttons[second]))
    assert waiting.telegram.of("answerCallbackQuery")[-1]["text"] == "Карточка устарела"
    assert db.one("SELECT state FROM actions")["state"] == state
    assert [row["source"] for row in db.all("SELECT source FROM seen_urls")] == sources


@pytest.mark.parametrize(("pressed", "closed"), [("Открыть", 0), (None, 1)], ids=["allowed", "waiting"])
async def test_corrected_message_leaves_no_executed_action(db, waiting, pressed, closed):
    """An allowed address has changed nothing: the owner is not told that something was done already."""
    if pressed:
        await press(waiting, pressed)
    with db.transaction():
        result = waiting.actions.withdraw(db.one("SELECT id FROM turns")["id"])
    assert result == (closed, [])
    assert db.one("SELECT count(*) AS n FROM actions WHERE state = 'pending'")["n"] == 0


@pytest.mark.parametrize("command", ["/news", "/decisions"])
async def test_card_of_a_page_has_no_company_in_the_lists(waiting, command):
    await waiting.receive(message_update(2, command))
    assert "• Открыть страницу" in waiting.telegram.shown[-1]


async def test_stopped_turn_makes_no_card(db, waiting):
    db.execute("UPDATE turns SET stop_requested = 1")
    turn_id = db.one("SELECT id FROM turns")["id"]
    result = await waiting.sandbox.call("open_page", {"url": NEWS}, key="other", turn_id=turn_id)
    assert result.is_error
    assert "stopped" in result.text
    assert db.one("SELECT count(*) AS n FROM actions")["n"] == 1


async def test_cards_of_addresses_have_the_common_limit(db, waiting):
    turn_id = db.one("SELECT id FROM turns")["id"]

    async def ask(number):
        url = f"https://site.example/{number}"
        return await waiting.sandbox.call("open_page", {"url": url}, key=f"k{number}", turn_id=turn_id)

    # One card waits already.
    for number in range(MAX_PENDING - 1):
        assert not (await ask(number)).is_error
    result = await ask(MAX_PENDING)
    assert result.is_error
    assert "cards already wait" in result.text
    assert db.one("SELECT count(*) AS n FROM actions")["n"] == MAX_PENDING
    assert waiting.fetch.opened == []


# -- Digest --


async def test_digest_does_not_reach_the_internet(db, make):
    assistant = make(opens("https://cbu.uz/"), answer(DIGEST))
    with db.transaction():
        assistant.queue.add_digest(date(2026, 3, 12), "auto")
    await assistant.work()
    names = {tool["name"] for tool in assistant.model.requests[0]["tools"]}
    assert not {"open_page", "web_search"} & names
    assert result_of(assistant)["is_error"]
    assert assistant.fetch.opened == []


async def test_page_is_refused_for_a_digest_whatever_was_offered(db, make):
    assistant = make()
    with db.transaction():
        assistant.queue.add_digest(date(2026, 3, 12), "auto")
    turn_id = db.one("SELECT id FROM turns")["id"]
    result = await assistant.sandbox.call("open_page", {"url": "https://cbu.uz/"}, key="t1", turn_id=turn_id)
    assert result.is_error
    assert "digest" in result.text
    assert assistant.fetch.opened == []


# -- Search --

FOUND = "https://found.example/rate"


def asked(call_id="srvtoolu_1", query="курс доллара"):
    return {"type": "server_tool_use", "id": call_id, "name": "web_search", "input": {"query": query}}


def found(call_id="srvtoolu_1", url=FOUND):
    item = {"type": "web_search_result", "url": url, "title": "Курс", "encrypted_content": "ZW5j", "page_age": None}
    return {"type": "web_search_tool_result", "tool_use_id": call_id, "content": [item]}


def cited(text, url=FOUND):
    citation = {
        "type": "web_search_result_location", "url": url, "title": "Курс", "encrypted_index": "aW5k", "cited_text": "1",
    }  # fmt: skip
    return {"type": "text", "text": text, "citations": [citation]}


SEARCHES = {"server_tool_use": {"web_search_requests": 1, "web_fetch_requests": 0}}


def sent_blocks(request):
    return [block for message in request["messages"] if message["role"] == "assistant" for block in message["content"]]


async def test_search_is_offered_with_its_limit(make):
    assistant = make(answer("Да."))
    await assistant.talk(message_update(1, "вопрос"))
    offer = next(tool for tool in assistant.model.requests[0]["tools"] if tool["name"] == "web_search")
    assert offer == {
        "type": "web_search_20260318", "name": "web_search", "max_uses": 5, "allowed_callers": ["direct"],
    }  # fmt: skip


def offered_searches(request):
    return next((tool["max_uses"] for tool in request["tools"] if tool["name"] == "web_search"), None)


def searches(count):
    return [block for n in range(count) for block in (asked(f"s{n}"), found(f"s{n}"))]


async def test_offer_does_not_change_while_the_api_counts(make):
    """Searches before results of tools are counted by the API: less max_uses would count them twice."""
    first = calls(*searches(3), tool_use("t1", "get_request"))
    assistant = make(first, answer("Готово."))
    await assistant.talk(message_update(1, "Сравни"))
    requests = assistant.model.requests
    assert requests[0]["tools"] == requests[1]["tools"]
    assert offered_searches(requests[1]) == 5


@pytest.mark.parametrize(("made", "left"), [(2, 3), (5, None)])
async def test_limit_of_searches_lasts_after_other_turns(db, make, made, left):
    """The message that returns to a paused turn begins the count of the API anew."""
    assistant = make(calls(*searches(made), tool_use("t1", "get_request")), *[TimeoutError()] * 50)
    await assistant.talk(message_update(1, "первый вопрос"))
    go_on = assistant.buttons()["Продолжить"]
    assistant.model.outcomes = [answer("Второй ответ.")]
    await assistant.talk(message_update(2, "второй вопрос"))
    assert offered_searches(assistant.model.requests[-1]) == 5
    assistant.model.outcomes = [answer("Первый ответ.")]
    await assistant.talk(button_update(3, go_on))
    assert assistant.turns() == ["done", "done"]
    assert offered_searches(assistant.model.requests[-1]) == left
    # The snapshot of the epoch stays.
    assert offered_searches({"tools": json.loads(db.one("SELECT tools FROM epochs")["tools"])}) == 5


async def test_search_is_kept_counted_and_shown(db, make, caplog):
    blocks = ["Ищу.", asked(), found(), "Курс ", cited("12 000 сум"), "."]
    assistant = make(answer(*blocks, **SEARCHES))
    with caplog.at_level("DEBUG"):
        await assistant.talk(message_update(1, "Какой курс?"))
    assert "курс доллара" not in caplog.text
    # Pieces around a citation are one sentence.
    assert "Курс 12 000 сум." in assistant.telegram.shown[-1]
    assert "Источники:" in assistant.telegram.shown[-1]
    assert FOUND in assistant.telegram.shown[-1]
    row = db.one("SELECT * FROM web_searches")
    assert (row["query"], row["found"], row["error"]) == ("курс доллара", 1, None)
    usage = db.one("SELECT * FROM usage")
    assert usage["web_searches"] == 1
    assert usage["cost_micros"] == cost_micros("claude-opus-5-6", Tokens(input=100, output=10)) + SEARCH_MICROS

    # After a restart the blocks go back as they came, and the address that was found opens at once.
    restarted = make(opens(FOUND), answer("Подробности."), telegram=assistant.telegram)
    await restarted.talk(message_update(2, "Подробнее"))
    sent = sent_blocks(restarted.model.requests[0])
    assert (sent[1:3], sent[4]) == ([asked(), found()], cited("12 000 сум"))
    assert restarted.fetch.opened == [FOUND]


async def test_search_goes_on_after_a_pause_of_the_api(db, make):
    assistant = make(
        answer("Курс ", asked(), stop_reason="pause_turn"), answer(found(), cited("12 000 сум"), **SEARCHES)
    )
    await assistant.talk(message_update(1, "Какой курс?"))
    last = assistant.model.requests[1]["messages"][-1]
    # Nothing is added after an open search.
    assert (last["role"], last["content"][-1]) == ("assistant", asked())
    assert "12 000 сум" in assistant.telegram.shown[-1]
    assert db.one("SELECT found FROM web_searches")["found"] == 1


async def test_paused_search_goes_on_after_a_restart(db, make):
    class Crash(BaseException):
        pass

    async def crash():
        raise Crash

    first = make(answer("Курс ", asked(), stop_reason="pause_turn"), crash)
    await first.receive(message_update(1, "Какой курс?"))
    with pytest.raises(Crash):
        await first.loop.run(1)

    second = make(answer(found(), cited("12 000 сум"), **SEARCHES), telegram=first.telegram)
    outcome = await second.loop.run(1)
    last = second.model.requests[0]["messages"][-1]
    assert (last["role"], last["content"][-1]) == ("assistant", asked())
    # Both parts of the paused answer, the search between them.
    assert outcome.text.startswith("Курс\n\n12 000 сум")
    assert FOUND in outcome.text
    assert db.one("SELECT found FROM web_searches")["found"] == 1
    assert db.one("SELECT count(*) AS n FROM epochs")["n"] == 1


async def test_search_together_with_a_call_of_ours(make):
    first = answer(asked(), tool_use("t1", "get_request"), stop_reason="tool_use")
    assistant = make(first, answer(found(), cited("Готово"), **SEARCHES))
    await assistant.talk(message_update(1, "Сравни"))
    content = assistant.model.requests[1]["messages"][-1]["content"]
    assert [block["type"] for block in content] == ["tool_result"]
    assert "Готово" in assistant.telegram.shown[-1]


async def test_failed_search_is_noted(db, make):
    error = {"type": "web_search_tool_result_error", "error_code": "max_uses_exceeded"}
    result = {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1", "content": error}
    assistant = make(answer(asked(), result, "Не нашёл."))
    await assistant.talk(message_update(1, "Какой курс?"))
    row = db.one("SELECT * FROM web_searches")
    assert (row["found"], row["error"]) == (None, "max_uses_exceeded")
    assert assistant.telegram.shown[-1] == "Не нашёл."


async def test_search_of_a_broken_answer_is_noted_and_paid(db, make):
    async def fail():
        raise TimeoutError

    begun = answer(asked(), stop_reason=None)
    assistant = make(Interrupted(begun, fail), answer("Готово."))
    await assistant.talk(message_update(1, "Какой курс?"))
    assert db.one("SELECT query FROM web_searches")["query"] == "курс доллара"
    first = db.all("SELECT * FROM usage ORDER BY id")[0]
    assert first["web_searches"] == 1
    assert first["cost_micros"] >= SEARCH_MICROS
    # The API does not know about it: the limit of the turn is lowered here.
    assert [offered_searches(request) for request in assistant.model.requests] == [5, 4]


async def test_new_question_does_not_follow_an_open_search(db, make):
    """The API accepts nothing between a search and its result."""
    assistant = make(answer("Ищу.", asked(), stop_reason="max_tokens"), answer("Да."))
    await assistant.talk(message_update(1, "Какой курс?"))
    await assistant.talk(message_update(2, "Другой вопрос"))
    assert sent_blocks(assistant.model.requests[1]) == []
    assert db.one("SELECT close_reason FROM epochs ORDER BY id")["close_reason"] == "search"


@pytest.mark.parametrize("then", ["Продолжить", "Стоп"])
@pytest.mark.parametrize("with_call", [False, True])
async def test_paused_turn_does_not_follow_an_open_search_of_another(make, then, with_call):
    assistant = make(*[TimeoutError()] * 50)
    await assistant.talk(message_update(1, "первый вопрос"))
    first = assistant.buttons()["Продолжить"]
    begun = (
        calls("Ищу.", asked(), tool_use("t1", "get_request"))
        if with_call
        else answer("Ищу.", asked(), stop_reason="pause_turn")
    )
    assistant.model.outcomes = [begun, *[TimeoutError()] * 50]
    await assistant.talk(message_update(2, "второй вопрос"))
    # Its own turn may still go on with the search.
    assert asked() in sent_blocks(assistant.model.requests[-1])
    second = assistant.buttons()[then]
    if then == "Стоп":
        await assistant.talk(button_update(3, second))

    assistant.model.outcomes = [answer("Первый ответ.")]
    await assistant.talk(button_update(4, first))
    request = assistant.model.requests[-1]
    assert sent_blocks(request) == [{"type": "text", "text": "Ищу."}, *([tool_use("t1", "get_request")] if with_call else [])]
    assert "первый вопрос" in request["messages"][-1]["content"][0]["text"]
    assert assistant.telegram.shown[-1] == "Первый ответ."

    if then == "Продолжить":
        assistant.model.outcomes = [answer("Второй ответ.")]
        await assistant.talk(button_update(5, second))
        assert asked() not in sent_blocks(assistant.model.requests[-1])
        assert assistant.telegram.shown[-1] == "Второй ответ."


def one_pass(cache_read):
    return {
        "type": "message", "input_tokens": 100, "output_tokens": 10, "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": 0,
    }  # fmt: skip


@pytest.mark.parametrize("iterations", [None, [one_pass(60_000), one_pass(70_000)]], ids=["estimated", "told"])
async def test_search_does_not_close_the_epoch_early(db, make, iterations):
    """The usage of an answer with a search is the sum of several readings of the same conversation."""
    usage = {"cache_read_input_tokens": 130_000, "iterations": iterations, **SEARCHES}
    assistant = make(answer(asked(), found(), "Курс.", **usage), answer("Да."))
    await assistant.receive(message_update(1, "Какой курс?"))
    await assistant.work()
    size = db.one("SELECT context_tokens FROM epochs")["context_tokens"]
    assert size == 70_110 if iterations else 0 < size < TOKEN_LIMIT
    # The price is that of the whole.
    assert db.one("SELECT cache_read_tokens AS n FROM usage")["n"] == 130_000
    await assistant.talk(message_update(2, "Точно?"))
    assert db.one("SELECT count(*) AS n FROM epochs")["n"] == 1


def test_sources_are_few_and_not_repeated():
    blocks = [cited("a", f"https://site.example/{n % 8}") for n in range(20)]
    assert web_search.sources_of(blocks) == [f"https://site.example/{n}" for n in range(5)]


async def test_paused_turn_of_an_old_epoch_keeps_its_tools(db, make):
    """After an update the turn goes on with the tools it was started with."""
    assistant = make(answer("Раз."))
    await assistant.talk(message_update(1, "вопрос"))
    epoch = db.one("SELECT * FROM epochs")
    old = [tool for tool in json.loads(epoch["tools"]) if tool["name"] not in ("open_page", "web_search")]
    db.execute("UPDATE epochs SET tools = ?", (json.dumps(old),))
    assistant.model.outcomes = [opens(URL), answer("Не могу открыть.")]
    await assistant.talk(message_update(2, URL))
    assert assistant.model.requests[-1]["tools"] == old
    assert "not available" in result_of(assistant)["content"]
    assert assistant.fetch.opened == []
    assert assistant.telegram.shown[-1] == "Не могу открыть."
