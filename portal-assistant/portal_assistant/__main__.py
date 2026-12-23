"""Entry point: `python -m portal_assistant`."""
from __future__ import annotations

import asyncio
import logging
import signal
import sys
from collections.abc import Awaitable, Callable

import anthropic
import httpx2

from . import healthcheck
from .actions.callbacks import CardButtons
from .actions.cards import Cards
from .actions.pages import PageCards
from .actions.service import Actions
from .agent.budget import Budget
from .agent.epochs import Epochs
from .agent.loop import AgentLoop
from .agent.queue import TurnQueue
from .config import (
    ALLOWED_HOSTS,
    ANTHROPIC_HOST,
    ELEVENLABS_HOST,
    PORTAL_MCP_URL,
    SQL_MCP_URLS,
    Config,
    ConfigError,
    load_config,
)
from .digest.runner import Digests
from .digest.scheduler import DigestSettings, Scheduler
from .http_client import build_http_client
from .log_redaction import install_log_redaction
from .memory.service import Memory
from .memory.tools import MemoryTools
from .memory.transfer import Transfers
from .portal.mcp_client import portal_tools
from .portal.oauth import LoginRequired, PortalAuth, PortalUnreachable
from .portal.sql_client import sql_tools
from .portal.tool_registry import ToolRegistry
from .sandbox.fetch_client import FetchClient
from .sandbox.files import Files
from .sandbox.shell_client import ShellClient
from .sandbox.tools import SandboxTools
from .sandbox.url_policy import UrlPolicy
from .storage.db import Database, StorageError
from .telegram.api import TelegramApi
from .telegram.commands import LOGIN_BUTTON, Dispatcher
from .telegram.outbox import Outbox
from .telegram.poller import LoginReturns, Poller
from .telegram.profile import DecisionCounter, apply_profile
from .telegram.render import note
from .telegram.topics import ASSISTANT, Topics
from .voice.elevenlabs import ElevenLabs
from .voice.keyterms import Keyterms
from .voice.service import Cleanup, Voice

logger = logging.getLogger("portal_assistant")

UPKEEP_SECONDS = 60
RESTART_SECONDS = 5

# The stream sends keep-alive events, so two silent minutes mean a dead connection.
_MODEL_TIMEOUT = httpx2.Timeout(30.0, connect=10.0, read=120.0)


async def supervise(name: str, run: Callable[[], Awaitable[None]]) -> None:
    """A failure of one part does not stop the others."""
    while True:
        try:
            await run()
        except Exception:
            logger.exception("%s failed, restart in %ss", name, RESTART_SECONDS)
        await asyncio.sleep(RESTART_SECONDS)


class Service:
    def __init__(
        self,
        config: Config,
        db: Database,
        http: httpx2.AsyncClient,
        model_http: httpx2.AsyncClient,
        speech_http: httpx2.AsyncClient,
    ) -> None:
        self._db = db
        self._owner_id = config.owner_id
        self._api = TelegramApi(config.telegram_token, http)
        self._auth = PortalAuth(PORTAL_MCP_URL, http, config.auth_dir)
        self._topics = Topics(db, self._api, config.owner_id)
        files = Files(db, config.data_dir / "files")
        self._outbox = Outbox(db, self._api, config.owner_id, self._topics, files)
        self._counter = DecisionCounter(db, self._api, self._outbox, self._topics, config.owner_id)
        memory = Memory(db)
        cards = Cards(db, self._outbox)
        urls = UrlPolicy(db)
        pages = PageCards(db, cards, urls)
        sandbox = SandboxTools(db, ShellClient(), files, self._outbox, fetch=FetchClient(), urls=urls, pages=pages)
        registry = ToolRegistry(
            db,
            portal_tools(PORTAL_MCP_URL, self._auth, ALLOWED_HOSTS),
            {
                name: sql_tools(name, url, config.sql_user, config.sql_password, ALLOWED_HOSTS)
                for name, url in SQL_MCP_URLS.items()
            },
            MemoryTools(memory),
            sandbox,
        )
        budget = Budget(db)
        digests = Digests(db, budget, memory)
        client = anthropic.AsyncAnthropic(
            api_key=config.anthropic_api_key,
            base_url=f"https://{ANTHROPIC_HOST}",
            http_client=model_http,
            timeout=_MODEL_TIMEOUT,
            # The loop repeats by itself: it saves the cost and tells the owner.
            max_retries=0,
        )
        self._actions = Actions(db, registry, cards)
        loop = AgentLoop(
            db,
            client,
            registry,
            Epochs(db, registry, self._topics, memory, config.model),
            budget,
            self._topics,
            self._actions,
            digests,
            sandbox,
            urls,
            effort=config.effort,
        )
        self._queue = TurnQueue(db, loop, self._outbox, self._topics, budget, digests, self._api, config.owner_id)
        digest_settings = DigestSettings(db)
        self._scheduler = Scheduler(db, digest_settings, digests, self._queue, self._outbox, self._topics)
        self._transfers = Transfers(db, memory, config.data_dir)
        speech = ElevenLabs(config.elevenlabs_api_key, speech_http) if config.elevenlabs_api_key else None
        self._cleanup = Cleanup(db, speech)
        self._keyterms = Keyterms(db, registry, is_ready=lambda: speech is not None and self._auth.is_logged_in)
        self._voice = Voice(
            db,
            self._api,
            speech,
            queue=self._queue,
            outbox=self._outbox,
            actions=self._actions,
            memory=memory,
            cleanup=self._cleanup,
            keyterms=self._keyterms.current,
        )
        login_returns = LoginReturns()
        self._dispatcher = Dispatcher(
            db,
            self._api,
            config.owner_id,
            outbox=self._outbox,
            topics=self._topics,
            queue=self._queue,
            budget=budget,
            auth=self._auth,
            login_returns=login_returns,
            cards=CardButtons(self._actions, pages, config.owner_id),
            digest_settings=digest_settings,
            voice=self._voice,
        )
        self._poller = Poller(
            db,
            self._api,
            config.owner_id,
            login_returns,
            on_updates=self._dispatcher.wake,
            on_contact=healthcheck.HEARTBEAT.touch,
        )

    async def run(self) -> None:
        async with asyncio.TaskGroup() as group:
            for name, part in {
                "upkeep": self._upkeep,
                "outbox": self._outbox.run,
                "queue": self._queue.run,
                "voice": self._voice.run,
                "voice cleanup": self._cleanup.run,
                "keyterms": self._keyterms.run,
                "actions": self._actions.run,
                "digests": self._scheduler.run,
                "transfers": self._transfers.run,
                "dispatcher": self._dispatcher.run,
                "poller": self._poller.run,
            }.items():
                group.create_task(supervise(name, part))

    async def _upkeep(self) -> None:
        """Everything that has to be right without a message from the owner."""
        while True:
            await apply_profile(self._db, self._api, self._owner_id)
            await self._topics.ensure_main()
            await self._counter.refresh()
            await self._keep_login()
            await asyncio.sleep(UPKEEP_SECONDS)

    async def _keep_login(self) -> None:
        try:
            await self._auth.refresh_if_due()
        except (LoginRequired, PortalUnreachable) as error:
            logger.warning("the portal login is not refreshed: %s", type(error).__name__)
        lost_at = self._auth.lost_at
        if lost_at is not None:
            text = "Портал больше не принимает мой вход. Без него я не вижу данных портала. Войдите заново."
            # Once per loss, whoever noticed it: this check or a question of the owner.
            self._outbox.put(f"login-lost:{lost_at}", note(text, [[LOGIN_BUTTON]]), topic_id=self._topics.id_of(ASSISTANT))
        if self._auth.expires_soon():
            expires_at = self._auth.expires_at
            assert expires_at is not None
            text = (
                "Вход в портал скоро закончится, а продлить его сам я не смог. Войдите заново."
                if self._auth.is_logged_in
                else "Вход в портал закончился. Без него я не вижу данных портала."
            )
            # Once per expiry date and state, so the reminder does not repeat every minute.
            key = f"login-expiry:{expires_at.date()}:{self._auth.is_logged_in}"
            self._outbox.put(key, note(text, [[LOGIN_BUTTON]]), topic_id=self._topics.id_of(ASSISTANT))


async def serve(config: Config) -> None:
    db = Database(config.data_dir / "assistant.db")
    try:
        async with (
            build_http_client(ALLOWED_HOSTS) as http,
            build_http_client({ANTHROPIC_HOST}) as model_http,
            build_http_client({ELEVENLABS_HOST}) as speech_http,
        ):
            service = asyncio.create_task(Service(config, db, http, model_http, speech_http).run())
            loop = asyncio.get_running_loop()
            for name in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(name, service.cancel)
            logger.info("assistant started")
            try:
                await service
            except asyncio.CancelledError:
                logger.info("assistant stopped")
    finally:
        db.close()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    install_log_redaction()
    try:
        config = load_config()
        install_log_redaction(config.secrets)
        asyncio.run(serve(config))
    except (ConfigError, StorageError) as error:
        logger.error("%s", error)
        return 1
    except Exception:
        # Through the logger, so that the traceback is redacted too.
        logger.exception("assistant crashed")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
