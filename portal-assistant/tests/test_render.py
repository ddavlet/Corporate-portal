import pytest

from portal_assistant.telegram.render import (
    CHUNK_LIMIT,
    FORM_HTML,
    FORM_PLAIN,
    FORM_RICH,
    MESSAGE_LIMIT,
    Button,
    Details,
    Outgoing,
    Paragraph,
    Table,
    compose,
    draft_text,
    note,
    parse_blocks,
    render_answer,
    render_transcript,
    request_params,
    text_length,
)

TABLE = Table(("Компания", "Сумма", "Срок"), (("Ромашка", "100", "3 дня"), ("Василёк", "200", "")))


def test_data_is_escaped():
    message = note('<b>ООО "A&B"</b> **<i>** `x<y`')
    assert message.html == '&lt;b&gt;ООО "A&amp;B"&lt;/b&gt; <b>&lt;i&gt;</b> <code>x&lt;y</code>'
    assert message.plain == '<b>ООО "A&B"</b> <i> x<y'


def test_table_has_an_html_form():
    message = compose([TABLE])
    assert message.html == "<b>Ромашка</b>: Сумма: 100; Срок: 3 дня\n<b>Василёк</b>: Сумма: 200"
    method, params = request_params(message, FORM_RICH)
    assert method == "sendRichMessage"
    assert params["rich_message"]["blocks"][0]["type"] == "table"


def test_details_have_an_html_form():
    message = compose([Details("Подробнее", (Paragraph("строка"),))])
    assert message.html == "Подробнее\n<blockquote expandable>строка</blockquote>"
    assert message.rich[0]["type"] == "details"


def test_buttons_in_all_forms():
    message = note("текст", [[Button("Да", data="yes", style="success"), Button("Готово", disabled=True)]])
    full = request_params(message, FORM_HTML)[1]["reply_markup"]["inline_keyboard"]
    assert full == [[{"text": "Да", "callback_data": "yes", "style": "success"}, {"text": "Готово", "disabled": {}}]]
    simple = request_params(message, FORM_PLAIN)[1]["reply_markup"]["inline_keyboard"]
    assert simple == [[{"text": "✅ Да", "callback_data": "yes"}]]


def test_message_survives_the_database():
    message = compose([Paragraph("текст"), TABLE], [[Button("Да", data="yes")]])
    assert Outgoing.from_dict(message.to_dict()) == message


@pytest.mark.parametrize(
    ("text", "html"),
    [
        ("см. https://evil.example/a?b=1&c=2 тут", "см. <code>https://evil.example/a?b=1&amp;c=2</code> тут"),
        ("адрес evil.example/x", "адрес <code>evil.example/x</code>"),
        ("**см. evil.example**", "<b>см. </b><code>evil.example</code>"),
        ("https://**evil**.example", "<code>https://</code><code>evil</code><code>.example</code>"),
        ("`evil.example`", "<code>evil.example</code>"),
        ("12.03.2026 — 1.5 млн, т.е. много", "12.03.2026 — 1.5 млн, т.е. много"),
    ],
)
def test_addresses_in_the_text_are_not_links(text, html):
    [message] = render_answer(text)
    assert message.rich is None
    assert message.html == html
    for address in ("://", "evil.example"):
        assert address not in message.plain
        assert address not in draft_text(text)
    # Only invisible characters are added.
    assert message.plain.replace("\u200b", "") == text.replace("**", "").replace("`", "")


def test_copy_button_and_forced_reply():
    buttons = [[Button("Скопировать", copy="текст")]]
    [row] = request_params(note("текст", buttons), FORM_HTML)[1]["reply_markup"]["inline_keyboard"]
    assert row == [{"text": "Скопировать", "copy_text": {"text": "текст"}}]
    asking = Outgoing.from_dict({**note("Пришлите").to_dict(), "ask": "Текст"})
    assert request_params(asking, FORM_HTML)[1]["reply_markup"] == {"force_reply": True, "input_field_placeholder": "Текст"}
    # Only a new message can ask for a reply.
    assert request_params(asking, FORM_HTML, edit=True)[1]["reply_markup"] is None


def test_message_saved_by_an_older_version_is_read():
    saved = note("текст", [[Button("Да", data="yes")]]).to_dict()
    del saved["ask"]
    del saved["buttons"][0][0]["copy"]
    assert Outgoing.from_dict(saved) == note("текст", [[Button("Да", data="yes")]])


@pytest.mark.parametrize("text", ["коротко", "слово " * 3000, "**а** `б` " * 900])
def test_transcript_is_shown_whole(text):
    messages = render_transcript(text, [[Button("Исправить", data="x")]])
    assert all(text_length(message.plain) <= CHUNK_LIMIT for message in messages)
    joined = "".join("".join(message.plain for message in messages).split())
    assert "".join(text.replace("**", "").replace("`", "'").split()) in joined
    assert [bool(message.buttons) for message in messages] == [False] * (len(messages) - 1) + [True]
    # The buttons of the last part change without the others.
    assert [message.plain for message in render_transcript(text)] == [message.plain for message in messages]


def test_button_keeps_its_address():
    message = note("Откройте страницу", [[Button("Открыть", url="https://app.kolberg.uz/login")]])
    for form in (FORM_HTML, FORM_PLAIN):
        assert request_params(message, form)[1]["reply_markup"]["inline_keyboard"][0][0]["url"] == "https://app.kolberg.uz/login"


@pytest.mark.parametrize("text", ["a.bc " * 2000, "https://a" + "." * 9000])
def test_broken_addresses_fit_into_a_message(text):
    messages = render_answer(text)
    assert all(text_length(message.plain) <= CHUNK_LIMIT for message in messages)


def test_edit_uses_one_method():
    assert request_params(compose([TABLE]), FORM_RICH, edit=True)[0] == "editMessageText"
    assert request_params(note("текст"), FORM_HTML, edit=True)[0] == "editMessageText"


def test_answer_markup():
    blocks = parse_blocks("## Итог\n- раз\n- два\n\n| Компания | Сумма |\n|---|---|\n| Ромашка | 100 |\n\nконец")
    assert blocks == [
        Paragraph("**Итог**\n• раз\n• два"),
        Table(("Компания", "Сумма"), (("Ромашка", "100"),)),
        Paragraph("конец"),
    ]


@pytest.mark.parametrize("text", ["слово " * 3000, "а" * 9000, "😀" * 5000, "\n\n".join(["абзац " * 50] * 40)])
def test_long_answer_is_split_within_the_limit(text):
    messages = render_answer(text, [[Button("Да", data="yes")]])
    assert len(messages) > 1
    assert all(text_length(message.plain) <= CHUNK_LIMIT for message in messages)
    joined = "".join(message.plain for message in messages)
    assert "".join(joined.split()) == "".join(text.split())
    assert [bool(message.buttons) for message in messages] == [False] * (len(messages) - 1) + [True]


def test_long_table_keeps_all_rows():
    rows = "\n".join(f"| Строка {number} | {'x' * 40} |" for number in range(300))
    messages = render_answer(f"| Имя | Значение |\n|---|---|\n{rows}")
    text = "\n".join(message.plain for message in messages)
    assert all(f"Строка {number}:" in text for number in range(300))
    assert all(message.rich for message in messages)


def test_draft_shows_the_tail():
    draft = draft_text("начало " + "слово " * 2000 + "**конец**")
    assert draft.endswith("конец")
    assert text_length(draft) <= MESSAGE_LIMIT
    assert draft_text("  ") == ""
