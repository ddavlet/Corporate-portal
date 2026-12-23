"""Replacements of the network: Telegram answers over a mock transport, the model and MCP as objects."""
import json
from types import SimpleNamespace

import httpx2
from anthropic.types import Message

from portal_assistant.http_client import build_http_client
from portal_assistant.portal.mcp_client import ToolResult, ToolSpec, ToolsUnavailable
from portal_assistant.telegram.api import TelegramApi

OWNER = 1000
TOKEN = "123456789:" + "A" * 35


def refusal(code, description, **parameters):
    body = {"ok": False, "error_code": code, "description": description}
    if parameters:
        body["parameters"] = parameters
    return httpx2.Response(code, json=body)


class FakeTelegram:
    """Records calls. `answers[method]` is a queue of prepared outcomes: a response, an exception or
    a result; without one the call succeeds."""

    def __init__(self):
        self.calls = []
        self.answers = {}
        self.deleted_threads = set()
        self._next_id = 100
        self.api = TelegramApi(TOKEN, build_http_client({"api.telegram.org"}, transport=httpx2.MockTransport(self._handle)))

    def answer(self, method, *outcomes):
        self.answers.setdefault(method, []).extend(outcomes)

    def _handle(self, request):
        method = request.url.path.rsplit("/", 1)[1]
        params = json.loads(request.content)
        self.calls.append((method, params))
        prepared = self.answers.get(method)
        if prepared:
            outcome = prepared.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            if isinstance(outcome, httpx2.Response):
                return outcome
            return httpx2.Response(200, json={"ok": True, "result": outcome})
        if params.get("message_thread_id") in self.deleted_threads:
            return refusal(400, "Bad Request: message thread not found")
        self._next_id += 1
        results = {
            "sendMessage": {"message_id": self._next_id},
            "sendRichMessage": {"message_id": self._next_id},
            "createForumTopic": {"message_thread_id": self._next_id},
            "getUpdates": [],
        }
        return httpx2.Response(200, json={"ok": True, "result": results.get(method, True)})

    def of(self, *methods):
        return [params for method, params in self.calls if method in methods]

    @property
    def shown(self):
        """Texts of sent and edited messages in order."""
        return [params.get("text") for params in self.of("sendMessage", "editMessageText")]


def message_update(update_id, text, *, thread_id=None, chat=OWNER, sender=OWNER, chat_type="private", **fields):
    message = {
        "message_id": 5000 + update_id,
        "chat": {"id": chat, "type": chat_type},
        "from": {"id": sender},
        "text": text,
        **fields,
    }
    if thread_id is not None:
        message |= {"message_thread_id": thread_id, "is_topic_message": True}
    return {"update_id": update_id, "message": message}


def button_update(update_id, data, *, sender=OWNER, chat=OWNER):
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"q{update_id}",
            "from": {"id": sender},
            "data": data,
            "message": {"message_id": 1, "chat": {"id": chat, "type": "private"}},
        },
    }


# -- Model --


def text_block(text):
    return {"type": "text", "text": text}


def tool_use(call_id, name, /, **arguments):
    return {"type": "tool_use", "id": call_id, "name": name, "input": arguments}


def answer(*content, stop_reason="end_turn", model="claude-opus-5-6", **usage):
    return Message.model_validate(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [text_block(item) if isinstance(item, str) else item for item in content],
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": 100, "output_tokens": 10, **usage},
        }
    )


class Interrupted:
    """An answer that breaks off: `message` is what has come by then, `run` fails or never ends."""

    def __init__(self, message, run):
        self.message = message
        self.run = run


class _Stream:
    def __init__(self, outcome):
        self._outcome = outcome

    @property
    def current_message_snapshot(self):
        if isinstance(self._outcome, Interrupted):
            return self._outcome.message
        assert isinstance(self._outcome, Message)
        return self._outcome

    async def __aenter__(self):
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self

    async def __aexit__(self, *error):
        return None

    async def __aiter__(self):
        if isinstance(self._outcome, Interrupted):
            await self._outcome.run()
        if callable(self._outcome):
            self._outcome = await self._outcome()
        for block in self._outcome.content:
            if block.type == "text":
                yield SimpleNamespace(type="text", text=block.text)

    async def get_final_message(self):
        return self._outcome


class FakeModel:
    """`outcomes`: messages, exceptions, interrupted answers or async functions that return a message."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.requests = []
        self.messages = self

    def stream(self, **request):
        self.requests.append(json.loads(json.dumps(request)))
        return _Stream(self.outcomes.pop(0))


# -- MCP --


class FakeTools:
    def __init__(self, *specs, results=None):
        self.specs = list(specs)
        self.results = results or {}
        self.calls = []
        self.is_down = False

    async def list_tools(self):
        if self.is_down:
            raise ToolsUnavailable("ConnectError")
        return list(self.specs)

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        result = self.results.get(name, ToolResult("ok"))
        if isinstance(result, Exception):
            raise result
        return await result() if callable(result) else result


def reading(name):
    return ToolSpec(name, "reads", {"type": "object"}, read_only=True)


def writing(name):
    return ToolSpec(name, "writes", {"type": "object"})
