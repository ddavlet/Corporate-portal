"""A portal with the writing tools and helpers for the cards. All data is invented."""
import json
from datetime import timedelta
from itertools import count

from assistant import Assistant
from fakes import FakeModel, FakeTools, answer, button_update, message_update, reading, tool_use
from portal_assistant.actions.catalog import CATALOG
from portal_assistant.portal.mcp_client import ToolResult, ToolSpec
from portal_assistant.storage.db import to_iso

READ = ("get_request", "get_request_holders", "list_active_users", "get_task", "list_my_tasks", "list_assistant_actions")
REQUEST = {
    "id": 101,
    "status": "APPROVED",
    "amount": "1500000.00",
    "currency": "UZS",
    "vendor": "ООО Ромашка",
    "payment_purpose": "Бумага",
    "expense_id": None,
    "expense_ref_id": None,
}
UPDATE = {"company": "romashka", "request_id": 101, "changes": {"category": "Канцелярия"}, "reason": "ошибка"}
STATUS = {"company": "romashka", "request_id": 101, "status": "DRAFT", "reason": "вернуть"}
DECISION = {"company": "romashka", "request_id": 101, "step": 2, "decision": "approved"}
LOST = ToolResult("The call failed: ReadTimeout", True, is_outage=True, is_unknown=True)
DOWN = ToolResult("The portal is unreachable now.", True, is_outage=True)


def token(mark="a"):
    """The form of a real one: payload and three sha256 marks."""
    return ".".join(["cGF5bG9hZC1wYXlsb2FkLXBheWxvYWQ", *([mark * 64] * 3)])


def preview(clock, *, mark="a", minutes=15, **body):
    return {
        "mode": "preview",
        "request": REQUEST,
        **body,
        "confirm_token": token(mark),
        "expires_at": (clock() + timedelta(minutes=minutes)).isoformat(),
        "next_step": "call again with confirm_token",
    }


def category(clock, after="Канцелярия", **options):
    """Preview of update_request."""
    diff = {"fields": [{"field": "category", "before": "Прочее", "after": after}]}
    return preview(clock, diff=diff, **{"side_effects": [], "warnings": [], **options})


def decision(clock, step_type="approval", *, request=REQUEST, **options):
    """Preview of set_approval_decision."""
    approvals = [{"approval_id": 7, "step": 2, "step_type": step_type, "before": "pending", "after": "approved"}]
    body = {"request": request, "diff": {"approvals": approvals}, "notify_effects": ["Existing Telegram cards are refreshed."]}
    return preview(clock, **{**body, **options})


def status_preview(clock, *effects):
    """Previews of set_request_status: `effects` come only with notify."""

    def make(arguments):
        body = {"diff": {"status": {"before": "APPROVED", "after": "DRAFT"}}, "side_effects": ["Side effect."]}
        return preview(clock, mark="b" if arguments["notify"] else "c", notify_effects=list(effects) if arguments["notify"] else [], **body)

    return make


class ActionPortal(FakeTools):
    """`previews` and `outcomes`: tool -> answers in order, the last one repeats. An answer is a value
    for JSON, a ToolResult or a function of the arguments."""

    def __init__(self):
        specs = [
            ToolSpec(
                tool.name,
                "Changes the portal.",
                {"type": "object", "properties": {name: {} for name in (*sorted(tool.portal_params), "company")}},
            )
            for tool in CATALOG.values()
        ]
        super().__init__(*specs, *(reading(name) for name in READ))
        self.previews = {}
        self.outcomes = {}
        self.results = {"list_assistant_actions": [], "get_request_holders": {"holders": []}}

    async def call_tool(self, name, arguments):
        self.calls.append((name, dict(arguments)))
        if name in CATALOG:
            prepared = (self.previews if arguments.get("dry_run") else self.outcomes)[name]
            value = prepared.pop(0) if len(prepared) > 1 else prepared[0]
        else:
            value = self.results[name]
        if callable(value):
            value = value(arguments)
        return value if isinstance(value, ToolResult) else ToolResult(json.dumps(value, ensure_ascii=False))

    @property
    def executed(self):
        """Calls that change something."""
        return [(name, arguments) for name, arguments in self.calls if name in CATALOG and not arguments.get("dry_run")]


class Desk:
    """One owner, one portal; restart() is a new process over the same database."""

    def __init__(self, db, clock, tmp_path):
        self.db, self.clock, self.portal = db, clock, ActionPortal()
        self._path = tmp_path
        self._updates = count(1)
        self._calls = count(1)
        self.restart()

    def restart(self):
        self.assistant = Assistant(self.db, self.clock, self._path, model=FakeModel(), portal=self.portal)

    async def ask(self, tool, **arguments):
        """The model calls the tool; returns its result."""
        call_id = f"call{next(self._calls)}"
        await self.say(answer(tool_use(call_id, tool, **arguments), stop_reason="tool_use"), answer("Карточка ждёт."))
        return self.db.one("SELECT * FROM tool_calls WHERE tool_use_id = ?", (call_id,))

    async def say(self, *answers):
        """A message of the owner; returns what the model got first."""
        model = self.assistant.model
        model.outcomes.extend(answers or [answer("Хорошо.")])
        asked = len(model.requests)
        await self.assistant.talk(message_update(next(self._updates), "сообщение"))
        return model.requests[asked]["messages"][-1]["content"]

    async def command(self, text):
        await self.assistant.receive(message_update(next(self._updates), text))

    async def press(self, text, **options):
        """Press a button of the last version of the last changed card; returns the hint."""
        return await self.press_data(self.buttons()[text], **options)

    async def press_data(self, data, **options):
        await self.assistant.receive(button_update(next(self._updates), data, **options))
        return self.assistant.telegram.of("answerCallbackQuery")[-1].get("text")

    def versions(self, action_id=None):
        card = "%" if action_id is None else self.db.one("SELECT id FROM cards WHERE action_id = ?", (action_id,))["id"]
        rows = self.db.all("SELECT * FROM outbox WHERE dedupe_key LIKE ? ORDER BY id", (f"card:{card}:%",))
        return [(row, json.loads(row["payload"])) for row in rows]

    def text(self, action_id=None):
        return self.versions(action_id)[-1][1]["plain"]

    def buttons(self, action_id=None):
        rows = self.versions(action_id)[-1][1]["buttons"]
        return {button["text"]: button["data"] or button["url"] for row in rows for button in row}

    def action(self, action_id=1):
        return self.db.one("SELECT * FROM actions WHERE id = ?", (action_id,))

    def states(self):
        return [row["state"] for row in self.db.all("SELECT state FROM actions ORDER BY id")]

    def journal_row(self, action="update_request", **fields):
        """A finished row of list_assistant_actions written right now."""
        row = {
            "id": 900,
            "created_at": to_iso(self.clock()),
            "action": action,
            "phase": "execute",
            "result": "ok",
            "target_type": "request",
            "target_id": 101,
            "approval_id": None,
            "recipient_user_id": None,
            "text": "",
            "error": "",
        }
        return {**row, **fields}
