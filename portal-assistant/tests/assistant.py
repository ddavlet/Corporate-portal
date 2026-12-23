"""The whole service on fakes: real database, dispatcher, queue, loop and outbox."""
import httpx2

from fakes import OWNER, FakeFetch, FakeModel, FakeShell, FakeSpeech, FakeTelegram, FakeTools
from portal_assistant.actions.callbacks import CardButtons
from portal_assistant.actions.cards import Cards
from portal_assistant.actions.pages import PageCards
from portal_assistant.actions.service import Actions
from portal_assistant.agent.budget import Budget
from portal_assistant.agent.epochs import Epochs
from portal_assistant.agent.loop import AgentLoop
from portal_assistant.agent.queue import TurnQueue
from portal_assistant.digest.runner import Digests
from portal_assistant.digest.scheduler import DigestSettings, Scheduler
from portal_assistant.http_client import build_http_client
from portal_assistant.memory.service import Memory
from portal_assistant.memory.tools import MemoryTools
from portal_assistant.memory.transfer import Transfers
from portal_assistant.portal.oauth import PortalAuth
from portal_assistant.portal.tool_registry import ToolRegistry
from portal_assistant.sandbox.files import Files
from portal_assistant.sandbox.tools import SandboxTools
from portal_assistant.sandbox.url_policy import UrlPolicy
from portal_assistant.telegram.commands import Dispatcher
from portal_assistant.telegram.outbox import Outbox
from portal_assistant.telegram.poller import LoginReturns, Poller
from portal_assistant.telegram.topics import Topics
from portal_assistant.voice.keyterms import Keyterms
from portal_assistant.voice.service import Cleanup, Voice

MODEL = "claude-opus-5-6"
LOCAL_TOOLS = sorted(offer["name"] for offer in [*MemoryTools.offers, *SandboxTools.offers])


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

    def __init__(self, db, clock, auth_dir, *, model=None, portal=None, sql=None, telegram=None, speech=None, has_speech=True, shell=None, fetch=None):
        self.db = db
        self.clock = clock
        self.model = model or FakeModel()
        self.portal = portal or FakeTools()
        self.telegram = telegram or FakeTelegram()
        self.speech = speech or FakeSpeech()
        self.shell = shell or FakeShell()
        self.fetch = fetch or FakeFetch()
        self.oauth = FakePortal()
        self.auth = PortalAuth("https://app.kolberg.uz/mcp", self.oauth.client(), auth_dir, now=clock)
        api = self.telegram.api
        self.topics = Topics(db, api, OWNER)
        files = Files(db, auth_dir / "files")
        self.outbox = Outbox(db, api, OWNER, self.topics, files)
        cards = Cards(db, self.outbox)
        self.urls = UrlPolicy(db)
        self.pages = PageCards(db, cards, self.urls)
        self.sandbox = SandboxTools(
            db, self.shell, files, self.outbox, fetch=self.fetch, urls=self.urls, pages=self.pages
        )
        self.budget = Budget(db)
        self.memory = Memory(db)
        self.memory_tools = MemoryTools(self.memory)
        self.digests = Digests(db, self.budget, self.memory)
        self.registry = ToolRegistry(db, self.portal, sql or {}, self.memory_tools, self.sandbox)
        self.actions = Actions(db, self.registry, cards)
        self.epochs = Epochs(db, self.registry, self.topics, self.memory, MODEL)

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
            self.digests,
            self.sandbox,
            self.urls,
            effort="medium",
            sleep=sleep,
        )
        self.queue = TurnQueue(db, self.loop, self.outbox, self.topics, self.budget, self.digests, api, OWNER)
        self.settings = DigestSettings(db)
        self.scheduler = Scheduler(db, self.settings, self.digests, self.queue, self.outbox, self.topics)
        self.transfers = Transfers(db, self.memory, auth_dir)
        speech_client = self.speech.client if has_speech else None
        self.cleanup = Cleanup(db, speech_client)
        self.keyterms = Keyterms(db, self.registry, is_ready=lambda: True)
        self.voice = Voice(
            db,
            api,
            speech_client,
            queue=self.queue,
            outbox=self.outbox,
            actions=self.actions,
            memory=self.memory,
            cleanup=self.cleanup,
            keyterms=self.keyterms.current,
            sleep=sleep,
        )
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
            cards=CardButtons(self.actions, self.pages, OWNER),
            digest_settings=self.settings,
            voice=self.voice,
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

    async def listen(self):
        """Recognize everything that waits, without running the model."""
        while await self.voice.run_next():
            pass
        await self.outbox.flush()

    async def say(self, *updates):
        """Voice messages up to their answers."""
        await self.receive(*updates)
        await self.listen()
        await self.work()

    async def talk(self, *updates):
        await self.receive(*updates)
        await self.work()

    def turns(self):
        return [row["state"] for row in self.db.all("SELECT state FROM turns ORDER BY id")]

    def buttons(self):
        """Buttons of the last sent or edited message: text -> data."""
        markup = self.telegram.of("sendMessage", "editMessageText")[-1].get("reply_markup") or {"inline_keyboard": []}
        return {item["text"]: item.get("callback_data") for line in markup["inline_keyboard"] for item in line}
