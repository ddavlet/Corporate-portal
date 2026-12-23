"""The whole service on fakes: real database, dispatcher, queue, loop and outbox."""
import httpx2

from fakes import OWNER, FakeModel, FakeTelegram, FakeTools
from portal_assistant.actions.callbacks import CardButtons
from portal_assistant.actions.cards import Cards
from portal_assistant.actions.service import Actions
from portal_assistant.agent.budget import Budget
from portal_assistant.agent.epochs import Epochs
from portal_assistant.agent.loop import AgentLoop
from portal_assistant.agent.queue import TurnQueue
from portal_assistant.http_client import build_http_client
from portal_assistant.portal.oauth import PortalAuth
from portal_assistant.portal.tool_registry import ToolRegistry
from portal_assistant.telegram.commands import Dispatcher
from portal_assistant.telegram.outbox import Outbox
from portal_assistant.telegram.poller import LoginReturns, Poller
from portal_assistant.telegram.topics import Topics

MODEL = "claude-opus-5-6"


class FakePortal:
    """OAuth endpoints. `answers` is a queue for /token."""

    def __init__(self):
        self.requests = []
        self.answers = []

    def handle(self, request):
        path = request.url.path
        self.requests.append((path, request.content.decode()))
        if path.endswith("/register"):
            return httpx2.Response(201, json={"client_id": "client-1"})
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def client(self):
        return build_http_client({"app.kolberg.uz"}, transport=httpx2.MockTransport(self.handle))


class Assistant:
    """Creating a second one over the same database is a restart of the service."""

    def __init__(self, db, clock, auth_dir, *, model=None, portal=None, sql=None, telegram=None):
        self.db = db
        self.clock = clock
        self.model = model or FakeModel()
        self.portal = portal or FakeTools()
        self.telegram = telegram or FakeTelegram()
        self.oauth = FakePortal()
        self.auth = PortalAuth("https://app.kolberg.uz/mcp", self.oauth.client(), auth_dir, now=clock)
        api = self.telegram.api
        self.topics = Topics(db, api, OWNER)
        self.outbox = Outbox(db, api, OWNER, self.topics)
        self.budget = Budget(db)
        self.registry = ToolRegistry(db, self.portal, sql or {})
        self.actions = Actions(db, self.registry, Cards(db, self.outbox))
        self.epochs = Epochs(db, self.registry, self.topics, MODEL)

        async def sleep(seconds):
            clock.advance(seconds=seconds)

        self.loop = AgentLoop(
            db,
            self.model,
            self.registry,
            self.epochs,
            self.budget,
            self.topics,
            self.actions,
            effort="medium",
            sleep=sleep,
        )
        self.queue = TurnQueue(db, self.loop, self.outbox, self.topics, self.budget, api, OWNER)
        returns = LoginReturns()
        self.dispatcher = Dispatcher(
            db,
            api,
            OWNER,
            outbox=self.outbox,
            topics=self.topics,
            queue=self.queue,
            budget=self.budget,
            auth=self.auth,
            login_returns=returns,
            cards=CardButtons(self.actions, OWNER),
        )
        self.poller = Poller(db, api, OWNER, returns, on_updates=self.dispatcher.wake)

    async def receive(self, *updates):
        """Updates are saved and handled, without running the model."""
        self.poller.store(list(updates))
        self.dispatcher.process_new()
        await self.dispatcher.wait_background()
        await self.outbox.flush()

    async def work(self):
        while await self.queue.run_next():
            await self.outbox.flush()

    async def talk(self, *updates):
        await self.receive(*updates)
        await self.work()

    def turns(self):
        return [row["state"] for row in self.db.all("SELECT state FROM turns ORDER BY id")]

    def buttons(self):
        """Buttons of the last sent or edited message: text -> data."""
        markup = self.telegram.of("sendMessage", "editMessageText")[-1].get("reply_markup") or {"inline_keyboard": []}
        return {item["text"]: item.get("callback_data") for line in markup["inline_keyboard"] for item in line}
