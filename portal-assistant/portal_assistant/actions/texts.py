"""Russian for what the portal answers: fields, values, warnings, consequences and refusals.

The keys of PORTAL_TEXTS are the texts of the portal with the names of their values in braces. A text
that is not here is shown as it came.
"""
from __future__ import annotations

import html
import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from ..config import TIMEZONE

EMPTY = "—"
_ZONE = ZoneInfo(TIMEZONE)

FIELDS = {
    "amount": "Сумма",
    "currency": "Валюта",
    "payment_type": "Тип оплаты",
    "payment_purpose": "Назначение платежа",
    "category": "Категория",
    "company_payer": "Плательщик",
    "description": "Описание",
    "urgency": "Срочность",
    "vendor": "Контрагент",
    "vendor_ref": "Контрагент из справочника",
    "contract_ref": "Договор",
    "wallet_ref": "Касса",
    "requester": "Заявитель",
    "payed_at": "Дата оплаты",
    "expense_year": "Год расхода",
    "expense_month": "Месяц расхода",
    "expense_day": "День расхода",
    "billing_date": "Дата начисления",
    "amortization_months": "Месяцев амортизации",
    "amortization_start_date": "Начало амортизации",
    "created_at": "Дата создания",
    "submitted_at": "Дата подачи",
    "status": "Статус",
    "expense_id": "Номер документа расхода",
    "expense_ref_id": "Привязанный расход",
    "expense_ref_target": "Вид расхода",
    "file_link": "Ссылка на файл",
    "expense_link": "Привязка к расходу",
    "title": "Название",
    "assignee": "Исполнитель",
}

_STATUSES = {
    "DRAFT": "черновик",
    "APPROVED": "согласована, ждёт оплаты",
    "PAYED": "оплачена",
    "REJECTED": "отклонена",
    "DELETED": "удалена",
    "new": "новая",
    "in_progress": "в работе",
    "done": "выполнена",
}
DECISIONS = {"pending": "ждёт решения", "approved": "одобрено", "rejected": "отклонено", "canceled": "отменено"}
EXPENSE_KINDS = {
    "bank": "банка",
    "cash": "кассы",
    "card": "карты",
    "corporate_card": "карты",
    "payroll": "зарплаты",
    "card_revenue": "прихода по карте",
}
_REFERENCES = ("vendor_ref", "contract_ref", "wallet_ref", "requester", "expense_ref_id")
_MODULES = {
    "cash_desk": "касса",
    "cashier": "касса",
    "cash_withdrawals": "снятие наличных",
    "dividend_payouts": "дивиденды",
    "investments": "инвестиции",
    "n8n_integration": "сообщения n8n",
    "payroll": "зарплата",
    "corporate_card": "карты",
    "budgets": "бюджеты",
    "telegram_approvals": "карточки Telegram",
    "tasks": "задачи",
}

PORTAL_TEXTS = {
    # Side effects.
    "A comment from the system user is added to the request.": "В заявке появится комментарий от «Система».",
    "Existing Telegram cards of the request are refreshed; no new cards, no approval routing, "
    "no payment or rejection hooks.": "Карточки в Telegram обновятся. Новых карточек, согласований и обработчиков оплаты не будет.",
    "Existing Telegram cards of the request are refreshed; no new cards, no approval routing, "
    "no payment or rejection hooks (notify=false).": "Карточки в Telegram обновятся. Новых карточек, согласований и "
    "обработчиков оплаты или отказа не будет.",
    "After commit the notify effects below run once (notify=true).": "Сразу после сохранения сработают последствия, "
    "они перечислены ниже.",
    "The expense shows as without a request again (expense_id is cleared too).": "Расход снова станет расходом без "
    "заявки, номер документа в заявке очистится.",
    "Nothing changes now: after commit the decision goes through the regular approval path; "
    "a comment from the system user is added when it went through.": "Решение пройдёт обычным путём согласования, "
    "потом в заявке появится комментарий от «Система».",
    "Skipped status handlers (notify=false): {names}": "Не сработают обработчики: {names}.",
    "Nothing is removed: the request gets status DELETED, pending approvals are cancelled; "
    "undo_assistant_action can bring it back.": "Заявка останется в базе со статусом «удалена», ждущие согласования "
    "отменятся. Удаление можно отменить.",
    "The target gets the sum of all requests as its amount and one description line per source; "
    "its status, approvals and expense link stay.": "Главная заявка получит общую сумму и строки в описании. Её статус, "
    "согласования и привязка к расходу останутся.",
    'Every source gets status DELETED (nothing is removed), its pending approvals are cancelled and '
    "its expense link is removed; each request gets a comment from the system user.": "Остальные заявки получат статус "
    "«удалена», их ждущие согласования отменятся, привязки к расходам снимутся. В каждой заявке появится комментарий.",
    "Attachments stay on the sources; the target's comment lists them by id (nothing is copied).": "Вложения останутся "
    "в исходных заявках, в главной будет их список.",
    "Existing Telegram cards of all requests are refreshed; no new cards, no approval routing, "
    "no payment or rejection hooks, no notifications.": "Карточки в Telegram обновятся. Новых карточек и уведомлений не будет.",
    "Cash revenues listed in cash_revenues are not changed.": "Приходы в кассу не изменятся.",
    "The expense is not linked here: after the merge call link_expense_to_request for the target.": "Расход к главной "
    "заявке нужно будет привязать отдельно.",
    "Request becomes REJECTED with your name as the rejecting approver; other pending "
    "approvals are cancelled, Telegram cards are refreshed and rejection hooks run "
    "exactly as for a rejection in the portal.": "Заявка станет отклонённой от вашего имени, остальные согласования "
    "отменятся. Карточки обновятся, обработчики отказа сработают как в портале.",
    # What an undo leaves.
    "Comments already added stay (a new system comment records the undo).": "Прежние комментарии останутся, об отмене "
    "появится новый.",
    "Telegram messages already sent stay; existing cards are only refreshed.": "Отправленные сообщения останутся, "
    "карточки обновятся.",
    "Approvals created after the action are cancelled, not removed.": "Согласования, созданные после действия, отменятся.",
    # Consequences.
    "Approval routing (as after a decision in Telegram): existing cards of the current step are "
    "refreshed, new cards go only to approval rows that have no card yet.": "Пойдёт согласование: карточки текущего шага "
    "обновятся, новые уйдут тем, у кого их ещё нет.",
    "Existing Telegram cards are refreshed.": "Карточки в Telegram обновятся.",
    "Status handler runs once: {name}": "Один раз сработает обработчик: {name}.",
    "The decision goes through the regular Telegram path (confirm_approval_by_id) after commit: "
    "status recalculation, approval routing and new cards of the next step.": "Решение пройдёт как нажатие в Telegram: "
    "статус пересчитается, следующий шаг получит карточки.",
    "A payment step in 'create' mode creates the expense record for the payment (as in Telegram).": "Портал сам создаст "
    "запись о расходе на эту оплату.",
    # Warnings of edits.
    "The request is paid: changing its amount, currency or dates rewrites reports of past periods.": "Заявка оплачена: "
    "правка суммы, валюты или дат изменит отчёты за прошлые периоды.",
    "The request is paid: the cash expense already created stays in the old cash register; "
    "it is not moved to the new wallet_ref.": "Заявка оплачена: расход останется в прежней кассе, в новую он не перейдёт.",
    "The request is paid: bank and cash records keep their own dates; only the request's payment date changes.": "Заявка "
    "оплачена: даты в банке и кассе не изменятся, только дата оплаты в заявке.",
    "created_at / submitted_at move the request in lists, filters and period reports.": "Дата создания или подачи "
    "переместит заявку в списках и отчётах.",
    "After this edit the request's document number no longer finds its expense: the link stays "
    "for now, but it will be dropped silently if anyone edits and saves the request in the portal.": "После правки номер "
    "документа не находит расход: привязка останется, но пропадёт, если кто-то сохранит заявку в портале.",
    "The approvals of the request lead to status {derived}, not {status}: the next approval "
    "recalculation (a decision in Telegram or the portal) may move the request there.": "По согласованиям у заявки "
    "должен быть статус «{derived}», а не «{status}»: следующее решение может его вернуть.",
    "The payment step of this request is closed by another module ({reason}); a direct decision "
    "bypasses it.": "Шаг оплаты этой заявки ведёт другой раздел ({reason}), решение его обойдёт.",
    "The payment step is in 'create' mode: with notify=false the expense record is NOT created; "
    "create or link it by hand.": "Запись о расходе НЕ создастся, её придётся создать или привязать вручную.",
    "Cash: cash expenses, cash desk messages and transfers made on payment stay; check the cash register by hand.": "Касса: "
    "расходы, сообщения и переводы этой оплаты останутся, проверьте кассу вручную.",
    "Bank: the bank expense stays; it is still linked to the request unless unlink is passed.": "Банк: расход останется, "
    "привязка к заявке сохранится, если её не снять.",
    "Payroll: a payroll document paid by this request keeps its paid state.": "Зарплата: оплаченная ведомость останется "
    "оплаченной.",
    "Investments: investment records collected from this request stay.": "Инвестиции: вложения из этой заявки останутся.",
    "Dividends: dividend payouts recorded on payment stay.": "Дивиденды: записанные выплаты останутся.",
    "Cash withdrawals: withdrawal receipts made on payment stay.": "Снятие наличных: созданные записи останутся.",
    "Records on this request now: {items}.": "Сейчас с заявкой связаны: {items}.",
    "The expense {label} becomes 'without a request'.": "Расход {label} станет расходом без заявки.",
    "Records of other modules stay on the deleted request: {items}.": "На удалённой заявке останутся записи других "
    "разделов: {items}.",
    # Warnings of a merge.
    "The requests have different statuses ({statuses}); the merged request keeps the target's status {status}.": "У заявок "
    "разные статусы ({statuses}), останется статус главной: {status}.",
    "The target stays linked to {label} with amount {amount}, the merged amount is {total}: "
    "move the link with link_expense_to_request (replace_existing) if the owner agrees.": "Главная заявка привязана к "
    "расходу {label} на {amount}, а общая сумма будет {total}. Возможно, привязку нужно сменить.",
    "With the merged amount the target's document number finds {label}: the portal links it on the next read.": "С новой "
    "суммой портал сам привяжет главную заявку к расходу {label}.",
    "No {kind} expense of {total} fits the merged request; after the merge link it by hand if it exists.": "Подходящего "
    "расхода на {total} не нашлось, привязывать придётся вручную.",
    "Several {kind} expenses fit the merged request ({ids}); choose one with the owner before linking.": "Подходит "
    "несколько расходов ({ids}), какой привязать, решите отдельно.",
    "Cash revenues that look related are listed in cash_revenues; they are not changed by the merge.": "Есть похожие "
    "приходы в кассу, объединение их не изменит.",
    "The sources differ from the target in {fields}; the merged amount goes to the target's values "
    "(its P&L, budget, payer and expense type), the sources' values are lost.": "Заявки отличаются ({fields}). Вся сумма "
    "пойдёт по данным главной: её статья, бюджет, плательщик.",
    "The target is paid but sources {ids} are not: their amounts become paid with the target's payment date.": "Главная "
    "заявка оплачена, а {ids} нет: их суммы станут оплаченными датой главной.",
    "The target already has approvals given for its old amount {amount}; the merged amount {total} is not "
    "re-approved: send it back with set_request_status if the owner wants a new approval.": "Главную заявку согласовали "
    "на {amount}, новая сумма {total} заново не согласуется.",
    "The target is linked to {label} only by its document number; with the merged amount the number no "
    "longer finds it, so the target becomes without an expense: link it again with link_expense_to_request.": "С новой "
    "суммой главная заявка потеряет привязку к расходу {label}, её нужно будет привязать заново.",
    # Warnings of a link.
    "Amounts differ: the compliance report matches links by amount, so it will not see this link "
    "and will keep showing the expense as without a request.": "Суммы отличаются: отчёт сверки не увидит эту привязку и "
    "по-прежнему покажет расход без заявки.",
    "The portal cannot find this expense again from the request (document number, year or amount "
    "differ): the link will be dropped silently if anyone edits and saves the request in the portal.": "Портал не найдёт "
    "этот расход по данным заявки: привязка пропадёт, если кто-то сохранит заявку в портале.",
    "The card account is linked to Kapitalbank without track_from: statement days before the "
    "link may be counted twice. Check the card balance after linking.": "Карта подключена к Капиталбанку без даты начала: "
    "часть дней может посчитаться дважды. Проверьте остаток карты.",
}

# Refusals begin with a stable code or a fixed phrase; the rest of the text is shown after the translation.
REFUSALS = {
    "Edit limit reached": "дневной лимит правок в этой компании исчерпан",
    "Delete/merge limit reached": "дневной лимит удалений и объединений в этой компании исчерпан",
    "Reject limit reached": "дневной лимит отклонений в этой компании исчерпан",
    "Link limit reached": "дневной лимит привязок в этой компании исчерпан",
    "Message limit reached": "лимит сообщений исчерпан или прошло мало времени после прошлого",
    "Comment limit reached": "дневной лимит комментариев в этой компании исчерпан",
    "Resend limit reached": "дневной лимит переотправок в этой компании исчерпан",
    "Resend cooldown": "карточку недавно отправляли, подождите немного",
    "Resend refused": "портал не разрешил переотправку",
    "Messaging gateway failed": "сообщение не ушло в Telegram",
    "The portal login has expired": "вход в портал закончился, войдите через /login",
    "The portal is unreachable": "портал недоступен",
    "The call failed": "портал не ответил",
    "undo_state_changed": "заявку с тех пор изменили",
    "undo_already_done": "это действие уже отменено",
    "undo_effects_pending": "последствия действия не завершились",
    "undo_has_external_records": "появились связанные записи в других разделах, отменять нужно вручную",
    "undo_not_supported": "это действие отменить нельзя",
    "confirm_token_stale": "заявка изменилась",
    "confirm_token_expired": "предпросмотр устарел",
    "approval_not_pending": "решение уже принято",
    "status_inconsistent_with_approvals": "решения по согласованиям ведут к другому статусу",
    "approver_inactive": "согласующий больше не работает в компании",
    "step_not_active": "этот шаг ещё не активен",
    "payment_step_suppressed": "шаг оплаты ведёт другой раздел портала",
    "request_already_deleted": "заявка уже удалена",
    "request_deleted": "заявка удалена",
}


def plain(value: Any) -> str:
    """Data in one line and without our markup: it cannot add a line or a button to the card."""
    return " ".join(str(value).split()).replace("**", "").replace("`", "'")


def quoted(text: Any) -> str:
    """A text of several lines, each marked as a quotation. The portal returns it escaped for Telegram."""
    lines = html.unescape(str(text)).strip().splitlines() or [EMPTY]
    return "\n".join(f"│ {plain(line)}" for line in lines)


def money(value: Any) -> str:
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return plain(value)
    if not amount.is_finite():
        return plain(value)
    text = f"{amount:,.2f}".replace(",", "\u00a0")
    return text.removesuffix(".00").replace(".", ",")


def status(value: Any) -> str:
    text = plain(value)
    return f"шаг {text}" if text.isdigit() else _STATUSES.get(text, text)


def _day(value: str) -> str | None:
    try:
        if re.fullmatch(r"\d{8}", value):
            return f"{datetime.strptime(value, '%Y%m%d'):%d.%m.%Y}"
        if re.fullmatch(r"\d{4}-\d\d-\d\d", value):
            return f"{date.fromisoformat(value):%d.%m.%Y}"
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return f"{moment.astimezone(_ZONE) if moment.tzinfo else moment:%d.%m.%Y %H:%M}"


def field_value(field: str, value: Any) -> str:
    if value is None or value == "":
        return EMPTY
    if isinstance(value, bool):
        return "да" if value else "нет"
    if field == "amount":
        return money(value)
    if field == "status":
        return status(value)
    if field == "payed_at" or field.endswith(("_date", "_at")) or field == "date":
        return _day(str(value)) or plain(value)
    if field in _REFERENCES:
        return f"№{plain(value)}"
    if field == "expense_ref_target":
        return EXPENSE_KINDS.get(str(value), plain(value))
    if isinstance(value, (dict, list)):
        return compact(value)
    return plain(value)


def compact(value: Any) -> str:
    """An answer of an unknown form, as it is but in one line."""
    if isinstance(value, Mapping):
        return ", ".join(f"{plain(name)}: {compact(item)}" for name, item in value.items()) or EMPTY
    if isinstance(value, Sequence) and not isinstance(value, str):
        return "; ".join(compact(item) for item in value) or EMPTY
    return field_value("", value)


def expense_link(link: Any) -> str:
    """[document number, expense id, kind] of a request."""
    if not isinstance(link, Sequence) or isinstance(link, str) or len(link) != 3:
        return compact(link) if link else "нет"
    number, expense_id, kind = link
    if expense_id is None:
        return f"номер документа {plain(number)}, расход не найден" if number else "нет"
    label = f"расход {EXPENSE_KINDS.get(str(kind), plain(kind))} #{plain(expense_id)}"
    return f"{label}, документ {plain(number)}" if number else label


def _pattern(template: str) -> re.Pattern[str]:
    pieces = re.split(r"\{(\w+)\}", template)
    body = "".join(f"(?P<{piece}>.+?)" if index % 2 else re.escape(piece) for index, piece in enumerate(pieces))
    return re.compile(f"{body}$", re.DOTALL)


_PATTERNS = [(_pattern(key), text) for key, text in PORTAL_TEXTS.items() if "{" in key]


def _named(name: str, value: str) -> str:
    if name in ("derived", "status"):
        return status(value)
    if name == "statuses":
        return ", ".join(status(item.strip()) for item in value.split(","))
    if name == "fields":
        return ", ".join(FIELDS.get(item.strip(), item.strip()).lower() for item in value.split(","))
    if name in ("amount", "total"):
        return money(value)
    if name in ("name", "names"):
        return ", ".join(_handler(item.strip()) for item in value.split(","))
    return plain(value)


def _handler(path: str) -> str:
    """The section of a handler "apps.modules.<section>....function"; the function tells handlers apart."""
    section = next((_MODULES[part] for part in path.split(".") if part in _MODULES), None)
    return f"{section} ({plain(path.rsplit('.', 1)[-1])})" if section else plain(path)


def translate(text: str) -> str:
    """A warning or a consequence in Russian; an unknown one as it is."""
    if text in PORTAL_TEXTS:
        return PORTAL_TEXTS[text]
    for pattern, translation in _PATTERNS:
        match = pattern.match(text)
        if match:
            return translation.format(**{name: _named(name, value) for name, value in match.groupdict().items()})
    return plain(text)


def refusal(text: str) -> str:
    """Why the portal refused. The original follows the translation: it names the details."""
    original = plain(text)
    for start, translation in REFUSALS.items():
        if text.startswith(start):
            return f"{translation} ({original})"
    return original or "портал не назвал причину"
