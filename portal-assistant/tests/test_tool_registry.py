import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx2
import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import INTERNAL_ERROR, INVALID_PARAMS

from fakes import FakeTools, reading, writing
from portal_assistant.portal import mcp_client
from portal_assistant.portal.mcp_client import RESULT_LIMIT, RemoteTools, ToolResult, ToolSpec, ToolsUnavailable
from portal_assistant.portal.oauth import LoginRequired, PortalUnreachable
from portal_assistant.portal.tool_registry import ToolRegistry


def names(snapshot):
    return [tool["name"] for tool in snapshot.tools]


async def test_only_reading_tools_are_offered(db):
    portal = FakeTools(writing("drop_company"), reading("list_requests"), reading("notify_me"), reading("get_request"))
    # postgres-mcp gives no hints at all.
    sql = FakeTools(writing("execute_sql"), writing("list_schemas"), writing("analyze_db_health"), writing("new_tool"))
    snapshot = await ToolRegistry(db, portal, {"portal_db": sql}).snapshot()
    assert names(snapshot) == ["get_request", "list_requests", "portal_db__execute_sql", "portal_db__list_schemas"]
    assert snapshot.missing == ()


async def test_saved_lists_answer_after_a_restart(db):
    """An old epoch goes on before the first snapshot of the new process."""
    required = ToolSpec("add_request_comment", "writes", {"type": "object", "required": ["body"]})
    portal = FakeTools(reading("list_requests"), writing("drop_company"), required)
    sql = FakeTools(writing("list_schemas"))
    await ToolRegistry(db, portal, {"portal_db": sql}).snapshot()
    registry = ToolRegistry(db, FakeTools(), {"portal_db": FakeTools()})
    offered = {"list_requests", "drop_company", "portal_db__list_schemas", "gone"}
    assert registry.is_allowed("list_requests", offered)
    assert registry.is_allowed("portal_db__list_schemas", offered)
    assert not registry.is_allowed("drop_company", offered)
    assert not registry.is_allowed("gone", offered)
    assert registry.required("add_request_comment") == ["body"]


async def test_call_is_allowed_only_for_offered_reading_tools(db):
    portal = FakeTools(reading("list_requests"), writing("reject_request"))
    registry = ToolRegistry(db, portal, {})
    offered = set(names(await registry.snapshot()))
    assert registry.is_allowed("list_requests", offered)
    assert not registry.is_allowed("reject_request", offered)
    assert not registry.is_allowed("notify_me", offered)
    assert not registry.is_allowed("invented", offered)
    # A writing tool of the table only makes a card.
    assert registry.is_action("reject_request", offered)
    assert not registry.is_action("delete_request", offered)
    assert not registry.is_action("list_requests", offered)
    # The tool has become a writing one since the epoch was opened.
    portal.specs = [writing("list_requests")]
    await registry.snapshot()
    assert not registry.is_allowed("list_requests", offered)


async def test_calls_reach_their_server(db):
    portal, first, second = FakeTools(), FakeTools(), FakeTools()
    registry = ToolRegistry(db, portal, {"portal_db": first, "telegram_db": second})
    await registry.call("telegram_db__execute_sql", {"sql": "select 1"})
    await registry.call("list_requests", {"company": "romashka"})
    assert first.calls == []
    assert second.calls == [("execute_sql", {"sql": "select 1"})]
    assert portal.calls == [("list_requests", {"company": "romashka"})]


async def test_unreachable_server(db):
    portal, sql = FakeTools(reading("list_requests")), FakeTools(writing("execute_sql"))
    sql.is_down = True
    registry = ToolRegistry(db, portal, {"portal_db": sql})
    snapshot = await registry.snapshot()
    assert names(snapshot) == ["list_requests"]
    assert snapshot.missing == ("portal_db",)

    sql.is_down = False
    await registry.snapshot()
    sql.is_down = True
    # The last known list keeps the tools stable during a short outage, after a restart too.
    snapshot = await ToolRegistry(db, portal, {"portal_db": sql}).snapshot()
    assert names(snapshot) == ["list_requests", "portal_db__execute_sql"]
    assert snapshot.missing == ()


async def test_local_tools_do_not_depend_on_the_servers(db):
    calls = []

    def call(name, arguments, *, key, turn_id):
        calls.append((name, arguments, key, turn_id))
        return ToolResult("saved")

    local = SimpleNamespace(offers=[{"name": "save_note", "description": "local", "input_schema": {}}], call=call)
    # A server that offers a tool with the same name does not get its calls.
    portal = FakeTools(reading("save_note"), reading("list_requests"))
    registry = ToolRegistry(db, portal, {}, local)
    snapshot = await registry.snapshot()
    assert [(tool["name"], tool["description"]) for tool in snapshot.tools] == [
        ("list_requests", "reads"),
        ("save_note", "local"),
    ]
    assert registry.is_local("save_note", {"save_note"})
    assert not registry.is_local("save_note", {"list_requests"})
    assert not registry.is_allowed("save_note", {"save_note"})
    assert (await registry.call_local("save_note", {"text": "x"}, key="t1", turn_id=1)).text == "saved"
    assert calls == [("save_note", {"text": "x"}, "t1", 1)]
    assert portal.calls == []

    portal.is_down = True
    assert names(await ToolRegistry(db, portal, {}, local).snapshot()) == ["list_requests", "save_note"]


# -- MCP client --


def tool(name, hint):
    annotations = None if hint == "none" else SimpleNamespace(read_only_hint=hint)
    return SimpleNamespace(name=name, description=None, input_schema={"type": "object"}, annotations=annotations)


class FakeClient:
    def __init__(self, pages=(), result=None):
        self.pages = list(pages)
        self.result = result

    async def list_tools(self, cursor=None):
        index = int(cursor or 0)
        following = str(index + 1) if index + 1 < len(self.pages) else None
        return SimpleNamespace(tools=self.pages[index], next_cursor=following)

    async def call_tool(self, name, arguments):
        return self.result


def remote(client=None, error=None, close_error=None):
    @asynccontextmanager
    async def connect():
        if error:
            raise error
        yield client
        if close_error:
            raise close_error

    return RemoteTools("test", connect)


def text_result(*texts, is_error=False, structured=None):
    content = [SimpleNamespace(type="text", text=text) for text in texts]
    return SimpleNamespace(content=content, structured_content=structured, is_error=is_error)


async def test_tool_without_a_clear_hint_is_a_writing_one():
    pages = [[tool("a", True), tool("b", False)], [tool("c", None), tool("d", "none")]]
    specs = await remote(FakeClient(pages)).list_tools()
    assert {spec.name: spec.read_only for spec in specs} == {"a": True, "b": False, "c": False, "d": False}


async def test_results_of_calls():
    assert (await remote(FakeClient(result=text_result("a", "b"))).call_tool("t", {})).text == "a\nb"
    assert (await remote(FakeClient(result=text_result(structured={"n": 1}))).call_tool("t", {})).text == '{"n": 1}'
    failed = await remote(FakeClient(result=text_result("no access", is_error=True))).call_tool("t", {})
    assert (failed.text, failed.is_error) == ("no access", True)
    long = await remote(FakeClient(result=text_result("x" * (RESULT_LIMIT + 1)))).call_tool("t", {})
    assert "truncated" in long.text


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (LoginRequired(), "/login"),
        (httpx2.ConnectError("https://user:password@host"), "ConnectError"),
        (ExceptionGroup("group", [httpx2.ReadTimeout("silence")]), "ReadTimeout"),
    ],
)
async def test_unavailable_server_is_a_result_not_a_crash(error, expected):
    result = await remote(error=error).call_tool("t", {})
    assert result.is_error
    assert expected in result.text
    assert "password" not in result.text
    with pytest.raises(ToolsUnavailable):
        await remote(error=error).list_tools()


def failing(error):
    async def call_tool(name, arguments):
        raise error

    return SimpleNamespace(call_tool=call_tool)


def http_status(code):
    request = httpx2.Request("POST", "https://app.kolberg.uz/mcp")
    return httpx2.HTTPStatusError("refused", request=request, response=httpx2.Response(code, request=request))


@pytest.mark.parametrize("error", [LoginRequired(), PortalUnreachable(), httpx2.ConnectError("no route")])
async def test_failure_before_sending_has_a_known_outcome(error):
    result = await remote(error=error).call_tool("t", {})
    assert (result.is_outage, result.is_unknown) == (True, False)


@pytest.mark.parametrize(
    ("error", "is_unknown"),
    [
        (httpx2.ReadTimeout("silence"), True),
        (ExceptionGroup("group", [httpx2.RemoteProtocolError("closed")]), True),
        (MCPError(code=INTERNAL_ERROR, message="broken"), True),
        (MCPError(code=INVALID_PARAMS, message="bad"), False),
        (http_status(401), False),
        (http_status(502), True),
    ],
)
async def test_failure_after_sending(error, is_unknown):
    result = await remote(failing(error)).call_tool("t", {})
    assert result.is_error
    assert (result.is_outage, result.is_unknown) == (is_unknown, is_unknown)


async def test_values_are_read_before_the_cut():
    long = {"text": "x" * RESULT_LIMIT, "confirm_token": "last"}
    result = await remote(FakeClient(result=text_result(json.dumps(long)))).call_tool("t", {})
    assert result.values == [long]
    assert (await remote(FakeClient(result=text_result('{"id": 1}', '{"id": 2}'))).call_tool("t", {})).values == [
        {"id": 1},
        {"id": 2},
    ]


def test_refusals_of_the_portal():
    assert ToolResult('{"error": "no"}').error == "no"
    assert ToolResult('[{"error": "no"}]').error == "no"
    assert ToolResult("no", True).error == "no"
    assert ToolResult('{"id": 1, "error": ""}').error is None
    assert ToolResult("[]").values == []


async def test_received_result_survives_a_failure_on_close():
    result = await remote(FakeClient(result=text_result("ok")), close_error=OSError()).call_tool("t", {})
    assert (result.text, result.is_error) == ("ok", False)


async def endless(*args, **kwargs):
    await asyncio.Event().wait()


async def test_silent_server_does_not_hold_the_queue(monkeypatch):
    monkeypatch.setattr(mcp_client, "CALL_SECONDS", 0.01)
    monkeypatch.setattr(mcp_client, "LIST_SECONDS", 0.01)
    client = SimpleNamespace(call_tool=endless, list_tools=endless)
    result = await asyncio.wait_for(remote(client).call_tool("t", {}), 5)
    assert result.is_error
    assert "TimeoutError" in result.text
    with pytest.raises(ToolsUnavailable):
        await asyncio.wait_for(remote(client).list_tools(), 5)


async def test_received_result_survives_an_endless_close(monkeypatch):
    monkeypatch.setattr(mcp_client, "CALL_SECONDS", 0.01)

    @asynccontextmanager
    async def connect():
        yield FakeClient(result=text_result("ok"))
        await endless()

    result = await asyncio.wait_for(RemoteTools("test", connect).call_tool("t", {}), 5)
    assert (result.text, result.is_error) == ("ok", False)


async def test_stop_goes_through_a_call():
    call = asyncio.create_task(remote(SimpleNamespace(call_tool=endless)).call_tool("t", {}))
    await asyncio.sleep(0)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
