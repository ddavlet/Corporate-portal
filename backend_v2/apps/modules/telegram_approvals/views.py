from __future__ import annotations

import json
import logging

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.modules.requests.models import Approval, Request
from apps.modules.requests.approval_workflow import ApprovalDecisionAlreadyMade, confirm_approval_by_id
from apps.modules.telegram_approvals.binders import lock_request_and_approval
from apps.modules.telegram_approvals.models import TelegramMessage, TelegramMessageHistory, TenantTelegramChat
from apps.modules.telegram_approvals.serializers import MessagingGatewayCallbackSerializer, TenantTelegramChatSerializer
from apps.modules.telegram_approvals.services import (
    deactivate_approval_message_buttons,
    ensure_callback_identity,
    save_telegram_event,
)
from apps.tenants.actor_access import ensure_active_tenant_actor, is_active_tenant_actor
from apps.tenants.models import Tenant
from apps.tenants.permissions import IsTenantAdmin

logger = logging.getLogger(__name__)


class TenantTelegramChatViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated, IsTenantAdmin]
    serializer_class = TenantTelegramChatSerializer

    def get_queryset(self):
        if not hasattr(self.request, "tenant") or self.request.tenant is None:
            return TenantTelegramChat.objects.none()
        return TenantTelegramChat.objects.filter(tenant=self.request.tenant)

    def perform_create(self, serializer):
        try:
            serializer.save(tenant=self.request.tenant, created_by=self.request.user)
        except IntegrityError:
            raise ValidationError({"chat_id": "Telegram-группа с таким Chat ID уже существует."})


class TelegramBotSetupView(APIView):
    """BotFather checklist (Main App / Direct Links values) for the current tenant."""

    permission_classes = [IsAuthenticated, IsTenantAdmin]

    def get(self, request):
        from apps.modules.telegram_approvals.miniapp_links import bot_setup_checklist

        return Response(bot_setup_checklist(request.tenant))


class TelegramApprovalWebhookView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def _parse_callback_data(self, callback_data: str | None) -> tuple[int | None, str]:
        if not callback_data:
            raise ValidationError({"detail": "payload (callback data) is required."})
        raw = callback_data.strip()
        # Some setups JSON-encode the callback value: "\"v2_2267:a\""
        if raw.startswith('"') and raw.endswith('"'):
            try:
                decoded_raw = json.loads(raw)
                if isinstance(decoded_raw, str):
                    raw = decoded_raw.strip()
            except json.JSONDecodeError:
                pass
        # Compact format: "v2_<approval_id>:<a|r>"
        if raw.startswith("v2_"):
            compact = raw[3:]
            if ":" in compact and compact.count(":") == 1:
                left, right = compact.split(":", 1)
                try:
                    approval_id = int(left)
                except (TypeError, ValueError):
                    approval_id = None
                code = right.strip().lower()
                if code == "a":
                    return approval_id, Approval.DECISION_APPROVED
                if code == "r":
                    return approval_id, Approval.DECISION_REJECTED

        # Transitional compact format (without prefix): "<approval_id>:<a|r>"
        if ":" in raw and raw.count(":") == 1:
            left, right = raw.split(":", 1)
            try:
                approval_id = int(left)
            except (TypeError, ValueError):
                approval_id = None
            code = right.strip().lower()
            if code == "a":
                return approval_id, Approval.DECISION_APPROVED
            if code == "r":
                return approval_id, Approval.DECISION_REJECTED

        # Backward-compatible JSON payload format
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValidationError({"detail": "payload must be valid JSON or compact v2_<id>:<a|r> format."}) from exc
        raw_decision = (parsed.get("decision") or "").strip().lower()
        raw_approval_id = parsed.get("approval_id")
        try:
            approval_id = int(raw_approval_id) if raw_approval_id not in (None, "") else None
        except (TypeError, ValueError):
            approval_id = None
        if raw_decision == "approved":
            return approval_id, Approval.DECISION_APPROVED
        if raw_decision == "rejected":
            return approval_id, Approval.DECISION_REJECTED
        raise ValidationError({"detail": "Unsupported decision value in callback payload."})

    def _handle_task_callback(self, payload_str: str, event_data: dict) -> Response:
        """Handle task inline-button callbacks.

        Payload format: "task_<action>_<task_id>"
          task_p_<id>  → move to in_progress
          task_a_<id>  → archive (move to done)
        """
        from apps.modules.tasks.models import Task
        from apps.modules.tasks.services import task_service
        from apps.modules.telegram_approvals.services import get_tenant_bot_token

        parts = payload_str.split("_", 2)
        if len(parts) != 3:
            raise ValidationError({"detail": "Invalid task callback format."})
        action = parts[1]
        try:
            task_id = int(parts[2])
        except (TypeError, ValueError):
            raise ValidationError({"detail": "Invalid task_id in task callback."})

        task = (
            Task.objects.select_related("tenant", "assignee")
            .filter(pk=task_id)
            .first()
        )
        if task is None:
            logger.warning("task_callback: task_id=%s not found", task_id)
            return Response({"detail": "Task not found."}, status=status.HTTP_404_NOT_FOUND)

        # Only the assignee may interact with task buttons.
        from_id = str(event_data.get("user_id") or "").strip()
        assignee_from_id = str(getattr(task.assignee, "telegram_from_id", None) or "")
        if not from_id or from_id != assignee_from_id:
            logger.warning(
                "task_callback: unauthorized user_id=%s expected=%s task_id=%s",
                from_id, assignee_from_id, task_id,
            )
            return Response({"detail": "Not authorized."}, status=status.HTTP_403_FORBIDDEN)
        # An assignee removed from the company (or switched off) keeps the old card in Telegram.
        if not is_active_tenant_actor(user=task.assignee, tenant=task.tenant):
            logger.warning(
                "task_callback: inactive assignee user_id=%s task_id=%s",
                task.assignee_id, task_id,
            )
            ensure_active_tenant_actor(user=task.assignee, tenant=task.tenant)

        new_status = Task.Status.IN_PROGRESS if action == "p" else Task.Status.DONE
        try:
            task = task_service.set_status(task=task, new_status=new_status, actor=task.assignee)
        except Exception:
            logger.info("task_callback: status transition skipped task_id=%s action=%s", task_id, action)

        task.refresh_from_db()

        return Response({"detail": "ok"}, status=status.HTTP_200_OK)

    def _handle_invest_pay_callback(self, payload_str: str, event_data: dict) -> Response:
        from apps.modules.investments.models import InvestNotificationConfig, InvestPayoutSchedule
        from apps.modules.investments.notification_services import (
            create_return_for_schedule,
            refresh_payout_notification_message,
        )

        raw_id = payload_str[len("invest_pay:"):]
        try:
            schedule_id = int(raw_id)
        except (TypeError, ValueError):
            raise ValidationError({"detail": "Invalid invest_pay callback: bad schedule_id."})

        message_id = event_data.get("message_id")
        recipient_id = event_data.get("recipient_id")

        schedule = (
            InvestPayoutSchedule.objects
            .select_related("tenant")
            .filter(pk=schedule_id)
            .first()
        )
        if schedule is None:
            raise ValidationError({"detail": "Payout schedule not found."})

        try:
            cfg = InvestNotificationConfig.objects.select_related("responsible_user").get(tenant=schedule.tenant)
        except InvestNotificationConfig.DoesNotExist:
            raise ValidationError({"detail": "Notification config not found for tenant."})

        try:
            from_id = int(event_data["user_id"])
        except (TypeError, ValueError):
            from_id = None
        responsible = cfg.responsible_user
        responsible_tg_id = responsible.telegram_chat_id if responsible else None
        # Fail closed: without a responsible user bound to Telegram nobody may press the button
        # (previously an empty telegram_chat_id let anyone through).
        if responsible_tg_id is None or from_id != responsible_tg_id:
            logger.warning(
                "invest_pay_callback: unauthorized user_id=%s expected=%s schedule_id=%s",
                from_id, responsible_tg_id, schedule_id,
            )
            raise ValidationError({"detail": "Only the responsible user may confirm this payout."})
        if not is_active_tenant_actor(user=responsible, tenant=schedule.tenant):
            logger.warning(
                "invest_pay_callback: responsible user_id=%s is inactive or not a member schedule_id=%s",
                responsible.pk, schedule_id,
            )
            ensure_active_tenant_actor(user=responsible, tenant=schedule.tenant)

        with transaction.atomic():
            invest_return, was_created, note = create_return_for_schedule(
                schedule=schedule, created_by=cfg.responsible_user,
            )

        return_id = invest_return.pk if invest_return is not None else None
        http_status = status.HTTP_201_CREATED if was_created else status.HTTP_200_OK
        if was_created:
            logger.info(
                "invest_pay_callback: created return_id=%s for schedule_id=%s tenant_id=%s",
                return_id, schedule_id, schedule.tenant_id,
            )

        # After commit, refresh the card: append the status note and keep the buttons only
        # while an outstanding remainder exists (best-effort; the payout is already persisted,
        # so an edit failure is cosmetic only).
        try:
            refresh_payout_notification_message(
                schedule=schedule, chat_id=recipient_id, message_id=message_id, note=note,
            )
        except Exception:
            logger.exception("invest_pay_callback: card refresh failed schedule_id=%s", schedule_id)

        return Response({"detail": note, "return_id": return_id}, status=http_status)

    def _handle_command(self, event_data: dict) -> Response:
        from apps.modules.telegram_approvals.command_handlers import handle_telegram_command

        command = (event_data.get("payload") or "").strip()
        logger.info(
            "messaging_gateway_webhook command=%r user_id=%s recipient_id=%s bot_id=%s",
            command,
            event_data.get("user_id"),
            event_data.get("recipient_id"),
            event_data.get("bot_id"),
        )
        result = handle_telegram_command(
            command=command,
            bot_id=event_data.get("bot_id"),
            user_id=event_data.get("user_id"),
            recipient_id=event_data.get("recipient_id"),
        )
        if not result.get("handled"):
            return Response({"detail": result.get("detail") or "ignored"}, status=status.HTTP_202_ACCEPTED)
        return Response({"detail": "ok", "command": result.get("command")}, status=status.HTTP_200_OK)

    @staticmethod
    def _ensure_card_identity(*, approval: Approval, message_id: int | None, chat_id: str, from_id: int) -> None:
        try:
            ensure_callback_identity(
                callback_message_id=message_id,
                stored_message_id=approval.gateway_message_id,
                callback_recipient_id=chat_id,
                stored_recipient_id=approval.approver_recipient_id,
                callback_external_user_id=from_id,
                stored_external_user_id=approval.approver_external_user_id,
                message_id_error="Callback message_id does not match stored approval message_id.",
            )
        except ValidationError:
            logger.warning(
                "messaging_gateway_webhook identity mismatch approval_id=%s callback_message_id=%s callback_recipient_id=%s callback_user_id=%s",
                approval.id,
                message_id,
                chat_id,
                from_id,
            )
            raise

    def _lock_and_bind_pressed_card(
        self, *, approval: Approval, message_id: int | None, chat_id: str, from_id: int
    ) -> None:
        """Lock the request, then the approval, and link the pressed card when no card is linked yet.

        Runs in the caller's transaction. The card is read again under the lock: while this callback
        waited, a binder could link this very message or a resend could replace it.
        """
        try:
            _request_obj, locked = lock_request_and_approval(approval)
        except (Request.DoesNotExist, Approval.DoesNotExist) as exc:
            raise ValidationError({"approval_id": "Approval not found."}) from exc
        self._ensure_card_identity(approval=locked, message_id=message_id, chat_id=chat_id, from_id=from_id)
        if message_id is None or locked.telegram_message_id is not None:
            return
        locked.telegram_message = TelegramMessage.objects.create(
            tenant=approval.request.tenant,
            recipient_id=str(locked.approver_recipient_id or chat_id or ""),
            external_user_id=locked.approver_external_user_id,
            message_id=message_id,
            sent_at=timezone.now(),
        )
        locked.save(update_fields=["telegram_message"])

    def _drop_buttons_of_decided_card(
        self, *, approval: Approval, message_id: int | None, chat_id: str, from_id: int
    ) -> None:
        """Remove the buttons of a card whose decision is already made.

        Must be called outside a transaction: the gateway answers over HTTP. Errors are logged and
        never raised, the caller still answers 409.
        """
        try:
            with transaction.atomic():
                # Fallback for rows where the approval message was not persisted.
                self._lock_and_bind_pressed_card(
                    approval=approval, message_id=message_id, chat_id=chat_id, from_id=from_id
                )
            approval.refresh_from_db()
            approval.request.refresh_from_db()
            deactivate_approval_message_buttons(approval=approval, request_context=approval.request)
        except Exception:
            logger.exception(
                "messaging_gateway_webhook: buttons of a decided card were not removed approval_id=%s",
                approval.id,
            )

    def post(self, request):
        if request.data.get("event") == "message":
            from apps.modules.ai_assistant.events import handle_message_event

            body, status_code = handle_message_event(request.data)
            return Response(body, status=status_code)

        serializer = MessagingGatewayCallbackSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        event_data = serializer.validated_data

        if event_data.get("event") == "command":
            return self._handle_command(event_data)

        if event_data.get("event") != "interaction":
            return Response({"detail": "Only interaction/command events are supported."}, status=status.HTTP_202_ACCEPTED)

        # Investment callbacks: InvestReturn uses "inv_<id>:<a|r>", project investments use "invp_<id>:<a|r>".
        # invp_ must be checked explicitly — "invp_1:a".startswith("inv_") is False (4th char is "p", not "_").
        payload_str = (event_data.get("payload") or "").strip()
        if payload_str.startswith("invp_") or payload_str.startswith("inv_"):
            from apps.modules.investments.views import InvestmentApprovalWebhookView
            return InvestmentApprovalWebhookView().post(request)

        if payload_str.startswith("invest_pay:"):
            return self._handle_invest_pay_callback(payload_str, event_data)

        if payload_str.startswith("cwr:"):
            from apps.modules.cash_withdrawals.telegram import handle_callback as handle_cash_withdrawal_callback

            status_code, body = handle_cash_withdrawal_callback(payload=payload_str, event_data=event_data)
            return Response(body, status=status_code)

        if payload_str.startswith("aiq:"):
            from apps.modules.ai_assistant.callbacks import handle_confirmation_callback

            status_code, body = handle_confirmation_callback(payload=payload_str, event_data=event_data)
            return Response(body, status=status_code)

        if payload_str.startswith("task_"):
            return self._handle_task_callback(payload_str, event_data)

        payload_preview = (event_data.get("payload") or "")[:48]
        logger.info(
            "messaging_gateway_webhook interaction user_id=%s recipient_id=%s message_id=%s payload=%r",
            event_data.get("user_id"),
            event_data.get("recipient_id"),
            event_data.get("message_id"),
            payload_preview,
        )

        try:
            parsed_approval_id, decision = self._parse_callback_data(event_data.get("payload"))
        except ValidationError:
            logger.warning(
                "messaging_gateway_webhook bad payload user_id=%s payload=%r",
                event_data.get("user_id"),
                payload_preview,
            )
            raise

        try:
            approval_id = int(parsed_approval_id)
        except (TypeError, ValueError) as exc:
            raise ValidationError({"approval_id": "approval_id is required and must be integer."}) from exc

        try:
            from_id = int(event_data["user_id"])
        except (TypeError, ValueError) as exc:
            raise ValidationError({"user_id": "user_id is required and must be integer."}) from exc
        chat_id = str(event_data["recipient_id"]).strip()
        if not chat_id:
            raise ValidationError({"recipient_id": "recipient_id is required."})
        message_id = event_data.get("message_id")

        approval = (
            Approval.objects.select_related("request", "request__tenant", "approver_user")
            .filter(id=approval_id)
            .first()
        )
        if approval is None:
            logger.warning("messaging_gateway_webhook unknown approval_id=%s", approval_id)
            raise ValidationError({"approval_id": "Approval not found."})
        self._ensure_card_identity(approval=approval, message_id=message_id, chat_id=chat_id, from_id=from_id)

        tenant: Tenant = approval.request.tenant
        # Сохранённые в строке Telegram-ID остаются после отключения пользователя: проверяем
        # самого согласующего до любых записей (TelegramMessage и решения).
        if not is_active_tenant_actor(user=approval.approver_user, tenant=tenant):
            logger.warning(
                "messaging_gateway_webhook inactive approver approval_id=%s approver_user_id=%s callback_user_id=%s",
                approval_id,
                approval.approver_user_id,
                from_id,
            )
            ensure_active_tenant_actor(user=approval.approver_user, tenant=tenant)

        try:
            with transaction.atomic():
                self._lock_and_bind_pressed_card(
                    approval=approval, message_id=message_id, chat_id=chat_id, from_id=from_id
                )
                confirm_approval_by_id(
                    tenant=tenant,
                    approval_id=approval.id,
                    request_id=approval.request_id,
                    approver_recipient_id=chat_id,
                    approver_external_user_id=from_id,
                    decision=decision,
                )
        except ApprovalDecisionAlreadyMade:
            logger.info(
                "messaging_gateway_webhook duplicate decision approval_id=%s request_id=%s",
                approval.id,
                approval.request_id,
            )
            # The transaction above is rolled back and its locks are released: gateway HTTP is safe here.
            self._drop_buttons_of_decided_card(
                approval=approval, message_id=message_id, chat_id=chat_id, from_id=from_id
            )
            raise
        except ValidationError as exc:
            # Решение невозможно (этап не активен, выплату ведёт модуль, заявка собрана во вложение):
            # ответ 400 с причиной, решение не сохранено.
            logger.warning(
                "messaging_gateway_webhook decision not allowed approval_id=%s request_id=%s detail=%s",
                approval.id,
                approval.request_id,
                exc.detail,
            )
            raise

        logger.info(
            "messaging_gateway_webhook processed approval_id=%s request_id=%s tenant_id=%s decision=%s",
            approval.id,
            approval.request_id,
            tenant.id,
            decision,
        )

        # Record callback in message history so developers can see every button press.
        approval.refresh_from_db()
        if approval.telegram_message_id is not None:
            try:
                TelegramMessageHistory.objects.create(
                    telegram_message_id=approval.telegram_message_id,
                    action=TelegramMessageHistory.ACTION_CALLBACK,
                    message_id=message_id,
                    recipient_id=chat_id,
                    external_user_id=from_id,
                    text="",
                    success=True,
                    actor_external_user_id=from_id,
                )
            except Exception:
                logger.exception(
                    "messaging_gateway_webhook: failed to record callback history approval_id=%s",
                    approval.id,
                )

        return Response({"detail": "Callback processed."}, status=status.HTTP_200_OK)


class TelegramEventLogView(APIView):
    """Receive raw Telegram events forwarded by the tg-gateway and persist them.

    Accessible only from the internal Docker network — no authentication needed.
    Always returns 200 so the gateway's fire-and-forget never retries on transient errors.
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        try:
            save_telegram_event(request.data)
        except Exception:
            logger.exception("event_log: failed to save event")
        return Response({"ok": True}, status=status.HTTP_200_OK)
