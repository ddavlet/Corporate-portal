"""Replacements of the network: Telegram answers over a mock transport, the model and MCP as objects."""
import json
import re
from types import SimpleNamespace

import httpx2
from anthropic.types import Message

from portal_assistant.http_client import build_http_client
from portal_assistant.portal.mcp_client import ToolResult, ToolSpec, ToolsUnavailable
from portal_assistant.sandbox.fetch_client import FetchUnavailable, Page
from portal_assistant.sandbox.shell_client import CommandResult, ShellError, ShellUnavailable
from portal_assistant.telegram.api import TelegramApi
from portal_assistant.voice.elevenlabs import ElevenLabs

OWNER = 1000
TOKEN = "123456789:" + "A" * 35


def refusal(code, description, **parameters):
    body = {"ok": False, "error_code": code, "description": description}
    if parameters:
        body["parameters"] = parameters
    return httpx2.Response(code, json=body)


def _params_of(request):
    """Parameters of a call; a form with a file gives (name, content) for the file."""
    boundary = re.search(r"boundary=(.+)", request.headers["content-type"])
    if boundary is None:
        return json.loads(request.content)
    params = {}
    for part in request.content.split(b"--" + boundary[1].encode())[1:-1]:
        head, _, body = part.partition(b"\r\n\r\n")
        body = body.removesuffix(b"\r\n")
        file = re.search(rb'filename="([^"]*)"', head)
        text = body if file else body.decode()
        name = re.search(rb'name="([^"]*)"', head)[1].decode()
        params[name] = (file[1].decode(), text) if file else int(text) if text.isdigit() else text
    return params


class FakeTelegram:
    """Records calls. `answers[method]` is a queue of prepared outcomes: a response, an exception or
    a result; without one the call succeeds."""

    def __init__(self):
        self.calls = []
        self.answers = {}
        self.deleted_threads = set()
        self.recording = b"recording"
        self._next_id = 100
        self.api = TelegramApi(TOKEN, build_http_client({"api.telegram.org"}, transport=httpx2.MockTransport(self._handle)))

    def answer(self, method, *outcomes):
        self.answers.setdefault(method, []).extend(outcomes)

    def _handle(self, request):
        is_file = request.url.path.startswith("/file/")
        method = "download" if is_file else request.url.path.rsplit("/", 1)[1]
        params = {} if is_file else _params_of(request)
        self.calls.append((method, params))
        prepared = self.answers.get(method)
        if prepared:
            outcome = prepared.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            if isinstance(outcome, httpx2.Response):
                return outcome
            return httpx2.Response(200, json={"ok": True, "result": outcome})
        if is_file:
            return httpx2.Response(200, content=self.recording)
        if params.get("message_thread_id") in self.deleted_threads:
            return refusal(400, "Bad Request: message thread not found")
        self._next_id += 1
        results = {
            "sendMessage": {"message_id": self._next_id},
            "sendRichMessage": {"message_id": self._next_id},
            "sendDocument": {"message_id": self._next_id},
            "createForumTopic": {"message_thread_id": self._next_id},
            "getUpdates": [],
            "getFile": {"file_path": "voice/file_1.oga"},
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


def voice_update(update_id, *, seconds=5, **fields):
    """A voice message of the owner."""
    update = message_update(update_id, "", voice={"file_id": f"file{update_id}", "duration": seconds}, **fields)
    del update["message"]["text"]
    return update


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


class FakeSpeech:
    """ElevenLabs. `answers` and `deletions` are queues of texts, responses, exceptions or async functions;
    without one the text is «Сколько заявок» and a deletion succeeds."""

    KEY = "test-speech-key"

    def __init__(self, *answers):
        self.answers = list(answers)
        self.deletions = []
        self.requests = []
        self.deleted = []
        self.client = ElevenLabs(
            self.KEY, build_http_client({"api.elevenlabs.io"}, transport=httpx2.MockTransport(self._handle))
        )

    async def _handle(self, request):
        if request.method == "DELETE":
            self.deleted.append(request.url.path.rsplit("/", 1)[1])
            outcome = self.deletions.pop(0) if self.deletions else httpx2.Response(200, json={})
        else:
            self.requests.append(request)
            outcome = self.answers.pop(0) if self.answers else "Сколько заявок"
        if callable(outcome):
            outcome = await outcome()
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, str):
            body = {"text": outcome, "language_code": "rus", "transcription_id": f"tr{len(self.requests)}"}
            return httpx2.Response(200, json=body)
        return outcome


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
        # As in the SDK: the passes of the model are in the event and not in the final message.
        passes = (self._outcome.usage.model_extra or {}).pop("iterations", None)
        yield SimpleNamespace(type="message_delta", usage=SimpleNamespace(iterations=passes))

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


# -- Shell --


class FakeShell:
    """`results`: a queue of results or async functions; without one a command prints «ok»."""

    def __init__(self, *results):
        self.results = list(results)
        self.commands = []
        self.files = {}
        self.is_down = False

    async def run(self, command):
        self._check()
        self.commands.append(command)
        result = self.results.pop(0) if self.results else CommandResult("ok", 0)
        return await result() if callable(result) else result

    async def put_file(self, name, data):
        self._check()
        self.files[name] = data

    async def get_file(self, path):
        self._check()
        if path not in self.files:
            raise ShellError("The shell refused: no such file")
        return self.files[path]

    def _check(self):
        if self.is_down:
            raise ShellUnavailable


# -- Page loader --


def web_page(url, text="Текст страницы", **fields):
    page = {"status": 200, "is_text": True, "content_type": "text/html", "name": "", "title": "", "data": text.encode()}
    return Page(url=url, **{**page, **fields})


class FakeFetch:
    """`pages`: address -> page or exception; without one the page is a short text."""

    def __init__(self, **pages):
        self.pages = pages
        self.opened = []
        self.is_down = False

    async def open(self, url):
        if self.is_down:
            raise FetchUnavailable
        self.opened.append(url)
        page = self.pages.get(url, web_page(url))
        if isinstance(page, Exception):
            raise page
        return page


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
