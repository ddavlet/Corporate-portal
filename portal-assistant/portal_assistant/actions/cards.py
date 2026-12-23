"""The card of an action: what will change, what comes with it, and the buttons.

A card is one Telegram message. Every version edits the previous one through the outbox, which keeps
their order, and gives the actions a new nonce, so the buttons of an older version do not work.
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

from ..config import TIMEZONE
from ..storage.db import Database, from_iso
from ..telegram.outbox import Outbox
from ..telegram.render import CHUNK_LIMIT, Block, Button, Details, Outgoing, Paragraph, clip, compose, size_of
from .catalog import CATALOG, OPEN_PAGE, request_id_of, title_of
from .previews import PAYMENT_WITHOUT_EXPENSE, STEP_UNKNOWN, blocked_reason
from .texts import (
    DECISIONS,
    EMPTY,
    EXPENSE_KINDS,
    FIELDS,
    compact,
    expense_link,
    field_value,
    money,
    plain,
    quoted,
    refusal,
    status,
    translate,
)

CALLBACK = "act"
EXECUTE, CHANGE, CANCEL, REFRESH, UNDO, CHECK = "x", "e", "c", "r", "u", "k"

_LINE_LIMIT = 300
_MAIN_LIMIT = 1500
_REASON_LIMIT = 700
# Kept for the changes themselves and for the frame of the message, whatever the length of the rest.
_RESERVE = 700
_QUOTE = "│"
_HIDDEN = "⚠️ Здесь поместилось не всё. Полностью смотрите в портале."

_BLOCKED = {
    PAYMENT_WITHOUT_EXPENSE: "⛔ Это подтверждение оплаты, а в заявке нет номера расхода. Отсюда я его не подтверждаю: "
    "откройте заявку, укажите расход или подтвердите оплату в портале.",
    STEP_UNKNOWN: "⛔ Не могу понять, не оплата ли это: портал не назвал вид шага. Отсюда я его не подтверждаю, "
    "проверьте заявку в портале.",
}
_ONLY_STATUS = (
    "Варианта с последствиями нет: решения по согласованиям ведут к другому статусу, и портал в этом случае меняет только "
    "сам статус. Карточки и уведомления не уйдут."
)
_ONLY_STATUS_LEFT = "Вариант с последствиями сейчас недоступен. Изменится только сам статус, карточки и уведомления не уйдут."
# Outcomes of a variant the card is not about: the owner pressed the other one, or the data have changed
# and there is no fresh preview of this one.
NOT_CHOSEN = ("other_variant", "stale_variant")
_UNRESOLVED = {"approval_id": "согласование", "user_id": "получателя", "assignee_id": "исполнителя"}
_JOURNAL_TITLES = {tool.journal: tool.title for tool in CATALOG.values() if tool.journal}
# Already on the card in another form.
_REPEATED = ("required_flags", "flags_given", "missing_flags", "previous_assignee")
_LINK_FIELDS = ("expense_id", "expense_ref_id", "expense_ref_target")

_MORE_TITLES = {
    "related": "Связанные записи",
    "expense_candidates": "Подходящие расходы",
    "attachments": "Вложения",
    "cash_revenues": "Похожие приходы в кассу",
    "target_link": "Привязка главной заявки",
    "expense_type": "Вид расхода",
}


@dataclass
class _Content:
    main: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    effects: list[str] = field(default_factory=list)
    more: list[str] = field(default_factory=list)


def button_data(verb: str, action: sqlite3.Row) -> str:
    return f"{CALLBACK}:{verb}:{action['id']}:{action['nonce']}"


def request_url(company: str, request_id: Any) -> str | None:
    if not str(request_id).isdigit():
        return None
    return f"https://{company}.kolberg.uz/app/requests/{request_id}"


# -- Lines --


def _request_line(name: str, request: dict[str, Any]) -> str:
    amount = request.get("amount")
    parts = [
        f"{money(amount)} {plain(request.get('currency') or '')}".strip() if amount is not None else "",
        plain(request.get("vendor") or ""),
        status(request["status"]) if request.get("status") else "",
    ]
    label = f"{name} #{plain(request.get('id'))}"
    line = ": ".join(part for part in (label, ", ".join(part for part in parts if part)) if part)
    purpose = plain(request.get("payment_purpose") or "")
    return f"{line}. {purpose}" if purpose else line


def _expense_line(name: str, expense: dict[str, Any]) -> str:
    kind = str(expense.get("type") or expense.get("kind") or "")
    parts = [
        money(expense["amount"]) if expense.get("amount") is not None else "",
        f"от {field_value('date', expense['date'])}" if expense.get("date") else "",
        f"документ {plain(expense['doc_no'])}" if expense.get("doc_no") else "",
        plain(expense.get("vendor") or ""),
        plain(expense.get("description") or ""),
    ]
    label = f"{name} {EXPENSE_KINDS.get(kind, kind)} #{plain(expense.get('id'))}"
    return ": ".join(part for part in (label, ", ".join(part for part in parts if part)) if part)


def _person(person: Any) -> str:
    if not isinstance(person, dict):
        return compact(person)
    name = plain(person.get("name") or "")
    return name or f"сотрудник №{plain(person.get('user_id'))}"


def _field_line(item: Any) -> str:
    """{"field", "before", "after"}; an undo has "current" and goes back to "before"."""
    if not isinstance(item, dict) or "field" not in item:
        return compact(item)
    name = str(item["field"])
    old, new = (item["current"], item.get("before")) if "current" in item else (item.get("before"), item.get("after"))
    show = expense_link if name == "expense_link" else lambda value: field_value(name, value)
    return f"{FIELDS.get(name, plain(name))}: {show(old)} → {show(new)}"


def _approval_line(item: Any) -> str:
    if not isinstance(item, dict):
        return compact(item)
    old, new = (item["current"], item.get("before")) if "current" in item else (item.get("before"), item.get("after"))
    name = f"Шаг {plain(item['step'])}" if "step" in item else f"Согласование №{plain(item.get('approval_id'))}"
    kind = " (оплата)" if item.get("step_type") == "payment" else ""
    return f"{name}{kind}: {DECISIONS.get(str(old), plain(old))} → {DECISIONS.get(str(new), plain(new))}"


def _diff_lines(diff: Any, content: _Content, *, prefix: str = "") -> None:
    if isinstance(diff, list):
        for item in diff:
            named = f"#{plain(item.get('request_id'))}. " if isinstance(item, dict) and len(diff) > 1 else ""
            _diff_lines(item, content, prefix=named)
        return
    if not isinstance(diff, dict):
        content.main.append(prefix + compact(diff))
        return
    rest = {key: value for key, value in diff.items() if key not in ("request_id", "deferred_decision", "warnings")}
    if "target" in rest or "sources" in rest:
        _diff_lines(rest.pop("target", {}), content, prefix="Главная. ")
        for source in rest.pop("sources", None) or []:
            number = plain(source.get("request_id")) if isinstance(source, dict) else ""
            _diff_lines(source, content, prefix=f"#{number}. ")
    lines: list[str] = []
    link = rest.pop("expense_link", None)
    change = rest.pop("status", None)
    if isinstance(change, dict) and change.get("before") != change.get("after"):
        lines.append(_field_line({"field": "status", **change}))
    for item in rest.pop("fields", None) or []:
        if not (link and isinstance(item, dict) and item.get("field") in _LINK_FIELDS):
            lines.append(_field_line(item))
    lines += [_approval_line(item) for item in rest.pop("approvals", None) or []]
    if isinstance(link, dict) and link.get("before") != link.get("after"):
        lines.append(_field_line({"field": "expense_link", "before": link.get("before"), "after": link.get("after")}))
    expense = rest.pop("expense", None)
    if isinstance(expense, dict):
        lines.append(_expense_line("Расход", expense))
    content.main += [prefix + line for line in lines]
    content.more += [f"{prefix}{plain(name)}: {compact(value)}" for name, value in rest.items() if value]


def _discrepancy(item: Any) -> str:
    kinds = {"amount": ("Суммы отличаются", money), "vendor": ("Контрагенты отличаются", plain), "date_window": ("Даты далеко друг от друга", plain)}
    if not isinstance(item, dict) or item.get("kind") not in kinds:
        return f"Расхождение: {compact(item)}"
    name, show = kinds[item["kind"]]
    return f"{name}: в заявке {show(item.get('request') or EMPTY)}, в расходе {show(item.get('expense') or EMPTY)}."


def _content(arguments: dict[str, Any], body: dict[str, Any]) -> _Content:
    """Everything of the preview. What is not known here is shown as it came."""
    content = _Content()
    main, rest = content.main, {key: value for key, value in body.items() if key not in _REPEATED}

    def take(name: str, kind: type = dict) -> Any:
        """The value, if it has the expected form; otherwise it stays among the unknown ones."""
        return rest.pop(name) if isinstance(rest.get(name), kind) else None

    if undone := take("undo_of"):
        journal = str(undone.get("action"))
        main.append(
            f"Отменяется действие №{plain(undone.get('action_id'))}: {_JOURNAL_TITLES.get(journal, plain(journal))}, "
            f"{field_value('created_at', undone.get('created_at'))}"
        )
    for name, title in (("target", "Главная заявка"), ("request", "Заявка")):
        if request := take(name):
            main.append(_request_line(title, request))
            content.more.append(f"{title}: {compact(request)}")
    for request in take("sources", list) or []:
        main.append(_request_line("Объединяется", request) if isinstance(request, dict) else compact(request))
    if task := take("task"):
        main.append(f"Задача #{plain(task.get('id'))}: {plain(task.get('title'))}, {status(task.get('status'))}")
        if task.get("description") and not any(
            isinstance(item, dict) and item.get("field") == "description" for item in body.get("changes") or []
        ):
            main.append(f"{FIELDS['description']}: {plain(task['description'])}")
    if expense := take("expense"):
        main.append(_expense_line("Расход", expense))
    if approver := take("approver"):
        main.append(f"Решение за согласующего: {_person(approver)}")
    if recipient := take("recipient"):
        main.append(f"Кому: {_person(recipient)}")
    if bot := take("bot", str):
        main.append(f"Через: {plain(bot)}")
    if assignee := take("assignee"):
        before = f"{_person(body['previous_assignee'])} → " if "previous_assignee" in body else ""
        main.append(f"Исполнитель: {before}{_person(assignee)}")
    if rest.get("step") is not None:
        kind = " (оплата)" if rest.pop("step_type", None) == "payment" else ""
        main.append(f"Шаг: {plain(rest.pop('step'))}{kind}")
    if "diff" in rest:
        _diff_lines(rest.pop("diff"), content)
    main += [_field_line(item) for item in take("changes", list) or []]
    unresolved = take("unresolved", list) or []
    if rest.get("approval_id") is not None:
        number = rest.pop("approval_id")
        if "approval_id" in unresolved:
            main.append(f"Согласование №{plain(number)}")
    if existing := rest.pop("existing", None):
        link = [existing.get(name) for name in _LINK_FIELDS] if isinstance(existing, dict) else existing
        main.append(f"Прежняя привязка заявки снимется: {expense_link(link)}")
    if claimants := take("claimants", list):
        numbers = ", ".join(f"#{plain(item.get('id'))}" if isinstance(item, dict) else compact(item) for item in claimants)
        main.append(f"Расход отвяжется от заявок: {numbers}")
    for item in take("unlinked_expenses", list) or []:
        known = isinstance(item, dict) and isinstance(item.get("expense"), dict)
        main.append(_expense_line("Останется без заявки расход", item["expense"]) if known else f"Без заявки: {compact(item)}")
    for name in ("text", "comment"):
        if text := take(name, str):
            main += ["Текст:", *quoted(text).splitlines()]
    if arguments.get("reason") and "comment" not in body:
        main.append(f"Причина: {plain(arguments['reason'])}")
    if arguments.get("comment"):
        main.append(f"Комментарий: {plain(arguments['comment'])}")

    names = ", ".join(_UNRESOLVED.get(str(name), plain(name)) for name in unresolved)
    content.warnings += [f"Не удалось прочитать {names}, поэтому показан только номер."] if names else []
    content.warnings += [_discrepancy(item) for item in take("discrepancies", list) or []]
    content.warnings += [translate(str(text)) for text in take("warnings", list) or []]
    if rest.pop("will_create_admin_approval", None):
        content.effects.append("В заявке появится ваша строка согласования с отказом.")
    if effect := take("effect", str):
        content.effects.append(translate(effect))
    for name in ("side_effects", "irreversible", "notify_effects"):
        content.effects += [translate(str(text)) for text in take(name, list) or []]
    for name, value in rest.items():
        if value not in (None, "", [], {}):
            content.more.append(f"{_MORE_TITLES.get(name, plain(name))}: {compact(value)}")
    content.main = list(dict.fromkeys(main)) if not any(line.startswith(_QUOTE) for line in main) else main
    return content


def _group_content(group: Sequence[sqlite3.Row]) -> _Content:
    contents = [_content(json.loads(row["arguments"]), json.loads(row["preview"])) for row in group]
    content = contents[0]
    if len(contents) == 2:
        # The same change with the consequences and without them.
        plain_change = contents[1]
        content.main = list(dict.fromkeys(content.main + plain_change.main))
        content.warnings = list(dict.fromkeys(content.warnings + plain_change.warnings))
        content.effects = [
            "«Выполнить с последствиями»:",
            *(f"• {text}" for text in content.effects),
            "«Только статус»:",
            *(f"• {text}" for text in plain_change.effects),
        ]
        content.more = list(dict.fromkeys(content.more + plain_change.more))
    else:
        content.effects = [f"• {text}" for text in content.effects]
    return content


# -- Layout --


def _fit(lines: list[str], limit: int, more: list[str]) -> list[str]:
    """Lines that fit; what does not goes to `more` in full."""
    shown: list[str] = []
    for index, line in enumerate(lines):
        short = line if line.startswith(_QUOTE) else clip(line, _LINE_LIMIT)
        left = limit - (size_of([Paragraph("\n".join(shown))]) if shown else 0) - 1
        if size_of([Paragraph(short)]) > left:
            more[:0] = lines[index:]
            break
        if short != line:
            more.append(line)
        shown.append(short)
    return shown


def _layout(head: str, content: _Content, buttons: list[list[Button]]) -> Outgoing:
    blocks: list[Block] = [Paragraph(head)]
    left = CHUNK_LIMIT - size_of(blocks) - size_of([Paragraph(_HIDDEN)]) - size_of([Paragraph("Подробнее")])
    more: list[str] = []
    warnings = _fit([f"⚠️ {text}" for text in content.warnings], left - _RESERVE, more)
    left -= size_of([Paragraph("\n".join(warnings))]) if warnings else 0
    effects = _fit(content.effects, left - _RESERVE, more)
    left -= size_of([Paragraph("\n".join(["Что произойдёт:", *effects]))]) if effects else 0
    main = _fit(content.main, min(left, _MAIN_LIMIT), more)
    left -= size_of([Paragraph("\n".join(main))]) if main else 0
    if main:
        blocks.append(Paragraph("\n".join(main)))
    if warnings:
        blocks.append(Paragraph("\n".join(warnings)))
    if effects:
        blocks.append(Paragraph("\n".join(["Что произойдёт:", *effects])))
    text = "\n".join([*more, *content.more])
    details = clip(text, left) if text and left > 0 else ""
    if details != text:
        # Outside the block: the owner has to know it before he presses.
        blocks.append(Paragraph(_HIDDEN))
    if details:
        blocks.append(Details("Подробнее", (Paragraph(details),)))
    return compose(blocks, buttons)


def _header(action: sqlite3.Row, arguments: dict[str, Any]) -> str:
    number = request_id_of(arguments)
    subject = f" #{plain(number)}" if number else ""
    return f"**{title_of(action['tool'])}{subject}** · {plain(action['company'])}"


def _state_line(action: sqlite3.Row) -> str:
    state, outcome = action["state"], action["outcome"]
    if state == "executing":
        return "⏳ Проверяю итог, повторно ничего не отправляю." if outcome == "checking" else "⏳ Выполняю…"
    if state == "cancelled":
        return "✏️ Карточка закрыта. Напишите, что поправить." if outcome == "change" else "Отменено, в портале ничего не изменилось."
    if state == "unknown":
        return (
            "❔ Итог неизвестен. Портал не подтвердил, что действие прошло. Повторять его я не буду: "
            "проверьте в портале, прежде чем просить ещё раз."
        )
    reason = clip(refusal(action["result"] or ""), _REASON_LIMIT)
    if state == "failed":
        if outcome != "effects_failed":
            return f"❌ Не выполнено: {reason}"
        if action["tool"] == "set_approval_decision":
            return f"❌ Не выполнено: решение не прошло согласование. {reason}"
        return f"❌ Сбой: статус изменён, но последствия не выполнились. Проверьте заявку вручную. {reason}"
    finished = from_iso(action["finished_at"]).astimezone(ZoneInfo(TIMEZONE))
    line = f"✅ Выполнено в {finished:%H:%M}"
    notes = {
        "effects_pending": "Последствия ещё выполняются.",
        "effects_unknown": "Подтверждения последствий нет, проверьте заявку.",
        "queued": "Сообщение принято и придёт позже.",
    }
    return f"{line}. {notes[outcome]}" if outcome in notes else line


def _open_buttons(group: Sequence[sqlite3.Row], *, is_blocked: bool, can_refresh: bool) -> list[list[Button]]:
    first = group[0]
    rows = []
    if not is_blocked:
        for action in group:
            danger = CATALOG[action["tool"]].danger
            text = danger or "Выполнить"
            if action["tool"] == "set_request_status":
                # The name of a variant stays the same when the other one is gone.
                if not json.loads(action["arguments"]).get("notify"):
                    text = "Только статус"
                elif len(group) > 1 or json.loads(action["preview"]).get("notify_effects"):
                    text = "Выполнить с последствиями"
            rows.append([Button(text, data=button_data(EXECUTE, action), style="danger" if danger else "primary")])
    if can_refresh or is_blocked:
        rows.append([Button("Обновить", data=button_data(REFRESH, first))])
    rows.append([Button("Изменить", data=button_data(CHANGE, first)), Button("Отмена", data=button_data(CANCEL, first))])
    return rows


def _render_page(action: sqlite3.Row) -> Outgoing:
    """A web address the owner is asked about. It is shown in full: data could be hidden in any part of it."""
    url = json.loads(action["arguments"])["url"]
    states = {
        "pending": "Этого адреса не было в ваших сообщениях, в поиске и на открытых страницах. Проверьте, нет ли в нём лишнего.",
        "done": "✅ Адрес разрешён. Напишите «продолжай», и я открою страницу.",
        "cancelled": "Не открываю.",
    }
    # Normalized: no backticks or spaces, so nothing gets out of the code.
    blocks = [Paragraph(f"**{title_of(OPEN_PAGE)}** · `{urlsplit(url).hostname}`"), Paragraph(f"`{url}`")]
    # Invisible characters and those that turn the text around are shown as a mark: something is hidden there.
    readable = "".join("\ufffd" if unicodedata.category(char).startswith("C") else char for char in plain(unquote(url)))
    if "%" in url and readable != url:
        blocks.append(Paragraph(clip(f"Читается так: {readable}", CHUNK_LIMIT - size_of(blocks) - _RESERVE)))
    blocks.append(Paragraph(states[action["state"]]))
    buttons = [
        [Button("Открыть", data=button_data(EXECUTE, action), style="primary")],
        [Button("Не открывать", data=button_data(CANCEL, action))],
    ]
    return compose(blocks, buttons if action["state"] == "pending" else [])


def main_of(group: Sequence[sqlite3.Row]) -> sqlite3.Row:
    """The variant the owner has chosen, or the first one."""
    return next((action for action in group if action["outcome"] not in NOT_CHOSEN), group[0])


def render(
    group: Sequence[sqlite3.Row],
    *,
    notice: str = "",
    can_refresh: bool = False,
    can_undo: bool = False,
    is_undone: bool = False,
) -> Outgoing:
    action = main_of(group)
    if action["tool"] == OPEN_PAGE:
        return _render_page(action)
    arguments = json.loads(action["arguments"])
    url = request_url(action["company"], request_id_of(arguments))
    link = [[Button("Открыть заявку", url=url)]] if url else []
    if action["state"] == "pending":
        # A variant without a fresh preview stays cancelled when the other one comes back.
        is_alone = len(group) == 1
        group = [row for row in group if row["state"] == "pending"]
        blocked = blocked_reason(action["tool"], arguments, json.loads(action["preview"]))
        lines = [_header(action, arguments), notice, _BLOCKED[blocked] if blocked else ""]
        buttons = _open_buttons(group, is_blocked=blocked is not None, can_refresh=can_refresh)
        content = _group_content(group)
        if len(group) == 1 and action["tool"] == "set_request_status" and not arguments.get("notify"):
            content.warnings.insert(0, _ONLY_STATUS if is_alone else _ONLY_STATUS_LEFT)
        return _layout("\n".join(line for line in lines if line), content, [*(link if blocked else []), *buttons])
    content = _content(arguments, json.loads(action["preview"]))
    # The owner has read them before the press; now the outcome matters.
    content.warnings, content.effects = [], []
    buttons = []
    if action["state"] == "unknown":
        buttons = [[Button("Проверить ещё раз", data=button_data(CHECK, action))], *link]
    elif action["outcome"] in ("effects_failed", "effects_unknown"):
        buttons = link
    elif can_undo:
        buttons = [[Button("Отменить действие", data=button_data(UNDO, action))]]
    lines = [_state_line(action), "Позже это действие отменено." if is_undone else "", notice, _header(action, arguments)]
    return _layout("\n".join(line for line in lines if line), content, buttons)


# -- Storage --


class Cards:
    def __init__(self, db: Database, outbox: Outbox) -> None:
        self._db = db
        self._outbox = outbox

    def group_of(self, action_id: int) -> list[sqlite3.Row]:
        """The action and its other variant, in the order of their buttons."""
        return self._db.all(
            "SELECT * FROM actions WHERE id = ? OR variant_group = (SELECT variant_group FROM actions WHERE id = ?) ORDER BY id",
            (action_id, action_id),
        )

    def open(self, action_id: int, topic_id: int | None) -> None:
        self._db.execute(
            "INSERT INTO cards (action_id, topic_id, created_at) VALUES (?, ?, ?)", (action_id, topic_id, self._db.now_iso())
        )
        self.show(action_id)

    def topic_of(self, action_id: int) -> int | None:
        card = self._card(action_id)
        return card["topic_id"]

    def show(self, action_id: int, *, notice: str = "", can_refresh: bool = False) -> None:
        """The next version of the card. Call inside the transaction that changes the action."""
        card = self._card(action_id)
        for row in self.group_of(action_id):
            self._db.execute("UPDATE actions SET nonce = ? WHERE id = ?", (new_nonce(), row["id"]))
        group = self.group_of(action_id)
        action = main_of(group)
        undone_by = {row["state"] for row in self._db.all("SELECT state FROM actions WHERE undo_of = ?", (action["id"],))}
        message = render(
            group,
            notice=notice,
            can_refresh=can_refresh,
            can_undo=can_undo(action) and not undone_by & {"done", "executing", "unknown"},
            is_undone="done" in undone_by,
        )
        version = card["version"] + 1
        is_open = action["state"] in ("pending", "executing")
        self._db.execute(
            "UPDATE cards SET version = ?, closed_at = CASE WHEN ? THEN NULL ELSE COALESCE(closed_at, ?) END WHERE id = ?",
            (version, int(is_open), self._db.now_iso(), card["id"]),
        )
        self._outbox.put(
            f"card:{card['id']}:{version}",
            message,
            topic_id=card["topic_id"],
            edit_key=f"card:{card['id']}:{version - 1}" if version > 1 else None,
        )

    def _card(self, action_id: int) -> sqlite3.Row:
        card = self._db.one("SELECT * FROM cards WHERE action_id = ?", (self.group_of(action_id)[0]["id"],))
        assert card is not None
        return card


def new_nonce() -> str:
    return secrets.token_urlsafe(8)


def can_undo(action: sqlite3.Row) -> bool:
    """Consequences outside the request cannot be taken back, so an action with them has no undo."""
    tool = CATALOG.get(action["tool"])
    if tool is None or tool.undo is None or action["state"] != "done" or json.loads(action["arguments"]).get("notify"):
        return False
    return tool.undo == "unlink_expense" or action["portal_action_id"] is not None
