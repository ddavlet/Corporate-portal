"""Shared stand-ins for tg-gateway and ``TelegramDispatcher.deliver`` (not a test module itself)."""

from __future__ import annotations

import functools
import itertools
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.modules.telegram_approvals.delivery_reconcile import ReconcileStats, reconcile_deliveries
from apps.modules.telegram_approvals.models import TelegramDelivery, TelegramMessage
from apps.modules.telegram_approvals.services import (
    OUTCOME_FAILED_PERMANENT,
    OUTCOME_QUEUED,
    OUTCOME_SENT,
    OUTCOME_UNKNOWN,
    DeliveryOutcome,
    GatewayResult,
)

SERVICES = "apps.modules.telegram_approvals.services"
RECONCILE = "apps.modules.telegram_approvals.delivery_reconcile"

QUEUED = GatewayResult(outcome=OUTCOME_QUEUED, status_code=202)
CONNECTION_LOST = GatewayResult(outcome=OUTCOME_UNKNOWN, error="ReadTimeout")
REFUSED = GatewayResult(outcome=OUTCOME_FAILED_PERMANENT, status_code=502, error="Forbidden: bot was blocked")

_message_ids = itertools.count(9000)


class patch_gateway:
    """One mock ``gw(tenant=..., payload=...)`` for both gateway clients: keyed sends and edits.

    Works like ``patch``: decorator (adds the mock as an argument), context manager, start/stop.
    A keyed send has ``idempotency_key`` in ``payload``. The mock answers a dict (200), None (refused)
    or a GatewayResult such as QUEUED.
    """

    def __init__(self, **mock_kwargs):
        self._mock_kwargs = mock_kwargs
        self._patchers = []

    def start(self) -> MagicMock:
        gw = MagicMock(**self._mock_kwargs)

        def keyed(*, tenant, payload, idempotency_key=None):
            answer = gw(tenant=tenant, payload={**payload, "idempotency_key": idempotency_key})
            if isinstance(answer, GatewayResult):
                return answer
            if answer is None:
                return REFUSED
            return GatewayResult(
                outcome=OUTCOME_SENT, data=answer, message_id=answer.get("message_id"), status_code=200
            )

        self._patchers = [
            patch(f"{SERVICES}.post_messaging_gateway", gw),
            patch(f"{SERVICES}.post_messaging_gateway_result", side_effect=keyed),
            patch(f"{RECONCILE}.post_messaging_gateway_result", side_effect=keyed),
        ]
        for patcher in self._patchers:
            patcher.start()
        return gw

    def stop(self) -> None:
        while self._patchers:
            self._patchers.pop().stop()

    def __enter__(self) -> MagicMock:
        return self.start()

    def __exit__(self, *exc_info) -> None:
        self.stop()

    def __call__(self, func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            with patch_gateway(**self._mock_kwargs) as gw:
                return func(*args, gw, **kwargs)

        return wrapper


def answers(*sends):
    """side_effect for ``patch_gateway``: keyed sends take ``sends`` in turn, then new message_ids; edits are OK."""
    queue = list(sends)

    def _answer(*, tenant, payload):
        if not payload.get("idempotency_key"):
            return {"ok": True}
        return queue.pop(0) if queue else {"message_id": next(_message_ids)}

    return _answer


def sent_payloads(gw) -> list[dict]:
    """Payloads of keyed sends (reconcile repeats included), in order."""
    return [c.kwargs["payload"] for c in gw.call_args_list if c.kwargs["payload"].get("idempotency_key")]


def sent_keys(gw) -> list[str]:
    return [payload["idempotency_key"] for payload in sent_payloads(gw)]


def edited_payloads(gw) -> list[dict]:
    return [c.kwargs["payload"] for c in gw.call_args_list if not c.kwargs["payload"].get("idempotency_key")]


def run_reconcile() -> ReconcileStats:
    """Run the reconcile job as if the pause of every waiting delivery is over, on_commit hooks included."""
    TelegramDelivery.objects.filter(next_check_at__isnull=False).update(
        next_check_at=timezone.now() - timedelta(minutes=1)
    )
    with TestCase.captureOnCommitCallbacks(execute=True):
        return reconcile_deliveries()


def delivered(message) -> DeliveryOutcome:
    return DeliveryOutcome(
        outcome=OUTCOME_SENT,
        telegram_message=message,
        result=GatewayResult(outcome=OUTCOME_SENT, message_id=message.message_id),
    )


def queued() -> DeliveryOutcome:
    return DeliveryOutcome(outcome=OUTCOME_QUEUED, telegram_message=None, result=QUEUED, journaled=True)


def refused() -> DeliveryOutcome:
    return DeliveryOutcome(outcome=OUTCOME_FAILED_PERMANENT, telegram_message=None, result=REFUSED)


def fake_deliver(tenant):
    """side_effect for a patched ``deliver``: stores a TelegramMessage, links it when there is no binder."""

    def _deliver(*, recipient_id, link=None, binder="", external_user_id=None, **_kwargs):
        message = TelegramMessage.objects.create(
            tenant=tenant,
            recipient_id=str(recipient_id or ""),
            external_user_id=external_user_id,
            message_id=next(_message_ids),
            sent_at=timezone.now(),
        )
        if link is not None and not binder:
            link.telegram_message = message
            link.save(update_fields=["telegram_message"])
        return delivered(message)

    return _deliver


class OnCommitAPIClient(APIClient):
    """API client that runs the on_commit hooks of each request, as a real request does.

    Do not wrap its calls in ``captureOnCommitCallbacks(execute=True)``: the hooks would run twice.
    """

    def request(self, **kwargs):
        with TestCase.captureOnCommitCallbacks(execute=True):
            return super().request(**kwargs)
