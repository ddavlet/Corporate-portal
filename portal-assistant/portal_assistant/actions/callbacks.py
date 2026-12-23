"""Buttons of the cards. A press is checked and saved in the transaction of its update; what needs the
network is returned and runs after the commit.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Coroutine
from typing import Any

from .cards import CANCEL, CHANGE, CHECK, EXECUTE, REFRESH, UNDO, can_undo
from .catalog import OPEN_PAGE
from .pages import PageCards
from .service import Actions

logger = logging.getLogger(__name__)

STALE = "Карточка устарела"
FOREIGN = "Эта кнопка не для вас"

# Creates the coroutine after the commit.
Job = Callable[[], Coroutine[Any, Any, None]]


class CardButtons:
    def __init__(self, actions: Actions, pages: PageCards, owner_id: int) -> None:
        self._actions = actions
        self._pages = pages
        self._owner_id = owner_id

    def handle(self, query: dict[str, Any], argument: str) -> tuple[str, Job | None]:
        """`argument`: "<verb>:<action>:<nonce>". Returns the hint for the owner and the work to do."""
        chat = (query.get("message") or {}).get("chat") or {}
        if (query.get("from") or {}).get("id") != self._owner_id or chat.get("id") != self._owner_id:
            logger.warning("a card button is pressed by a stranger or in another chat")
            return FOREIGN, None
        verb, _, rest = argument.partition(":")
        number, _, nonce = rest.partition(":")
        # SQLite has no larger numbers.
        action = self._actions.find(int(number), nonce) if number.isdecimal() and len(number) < 19 else None
        if action is None:
            return STALE, None
        if action["tool"] == OPEN_PAGE:
            # Nothing runs after the press: the model opens the page when the conversation goes on.
            if verb == EXECUTE and self._pages.allow(action):
                return "Адрес разрешён", None
            return "Не открываю" if verb == CANCEL and self._pages.refuse(action) else STALE, None
        action_id, state = action["id"], action["state"]
        if verb == EXECUTE:
            return ("Выполняю", lambda: self._actions.execute(action_id)) if self._actions.press(action) else (STALE, None)
        if verb == CANCEL:
            return "Отменено" if self._actions.cancel(action) else STALE, None
        if verb == CHANGE:
            return "Напишите, что поправить" if self._actions.cancel(action, to_change=True) else STALE, None
        if verb == REFRESH and state == "pending":
            return "Обновляю", lambda: self._actions.refresh(action_id)
        if verb == CHECK and state == "unknown":
            return "Проверяю", lambda: self._actions.check_again(action_id)
        if verb == UNDO and can_undo(action):
            if self._actions.undo_exists(action_id):
                return "Карточка отмены уже есть ниже", None
            return "Готовлю отмену", lambda: self._actions.prepare_undo(action_id)
        return STALE, None
