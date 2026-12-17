"""Emergency pause of the Kapitalbank exchange: statement import, account list refresh and
payroll card sync send no request to the bank for a paused connection.

The pause is a separate flag (paused_at), is_enabled stays as it is, so resuming switches back on
exactly the connections that were enabled before. Changes nothing but the pause fields.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError
from django.db import connection as db_connection, transaction
from django.utils import timezone

from apps.modules.kapitalbank.models import KapitalbankConnection

DEFAULT_REASON = "пауза через make kapitalbank-pause"
REASON_MAX = KapitalbankConnection._meta.get_field("pause_reason").max_length


class Command(BaseCommand):
    help = (
        "Pause (default), resume (--resume) or show (--status) the Kapitalbank exchange "
        "for all connections or for --tenant (ids or subdomains, comma-separated)."
    )

    def add_arguments(self, parser):
        parser.add_argument("--tenant", help="Comma-separated tenant ids or subdomains; all connections when omitted.")
        action = parser.add_mutually_exclusive_group()
        action.add_argument("--resume", action="store_true", help="Lift the pause.")
        action.add_argument("--status", action="store_true", help="Only show the state, change nothing.")
        parser.add_argument("--reason", default="", help="Why the exchange is paused (kept on the connection).")

    def handle(self, *args, **options):
        if options["reason"] and (options["resume"] or options["status"]):
            raise CommandError("--reason используется только при постановке на паузу")
        conns = self._connections(options.get("tenant"))
        if options["status"]:
            self._print(conns)
            return
        with transaction.atomic():
            locked = list(
                KapitalbankConnection.objects.select_for_update()
                .select_related("tenant")
                .filter(pk__in=[c.pk for c in conns])
                .order_by("tenant_id")
            )
            if options["resume"]:
                changed = self._resume(locked)
                verb = "Пауза снята"
            else:
                changed = self._pause(locked, (options["reason"].strip() or DEFAULT_REASON)[:REASON_MAX])
                verb = "Поставлено на паузу"
        self.stdout.write(f"{verb}: {changed} из {len(locked)}")
        self._print(locked)
        if not options["resume"]:
            for name in self._busy_runs():
                # paused_at is read when a run starts: one already running finishes its days and accounts.
                self.stdout.write(f"ВНИМАНИЕ: сейчас идёт {name}; пауза подействует после его окончания")

    @staticmethod
    def _busy_runs() -> list[str]:
        from apps.modules.kapitalbank.runner import LOCK_ID as import_lock
        from apps.modules.payroll.card_sync import LOCK_ID as payroll_lock

        busy = []
        with db_connection.cursor() as cursor:
            for lock_id, name in ((import_lock, "импорт выписок"), (payroll_lock, "синхронизация выплат ЗП на карты")):
                cursor.execute("SELECT pg_try_advisory_lock(%s)", [lock_id])
                if cursor.fetchone()[0]:
                    cursor.execute("SELECT pg_advisory_unlock(%s)", [lock_id])
                else:
                    busy.append(name)
        return busy

    def _connections(self, raw: str | None) -> list[KapitalbankConnection]:
        qs = KapitalbankConnection.objects.select_related("tenant").order_by("tenant_id")
        if not raw:
            conns = list(qs)
            if not conns:
                raise CommandError("Подключений Капиталбанка нет")
            return conns
        tokens = [t.strip() for t in raw.split(",") if t.strip()]
        if not tokens:
            raise CommandError("--tenant пустой")
        found: dict[int, KapitalbankConnection] = {}
        missing: list[str] = []
        for token in tokens:
            match = qs.filter(tenant_id=int(token)) if token.isdigit() else qs.filter(tenant__subdomain=token)
            conn = match.first()
            if conn is None:
                missing.append(token)
            else:
                found[conn.pk] = conn
        if missing:
            # Nothing is changed when any tenant is unknown: a typo must not pause half of the list.
            raise CommandError(f"Нет подключения Капиталбанка у тенанта: {', '.join(missing)}")
        return sorted(found.values(), key=lambda c: c.tenant_id)

    @staticmethod
    def _pause(conns: list[KapitalbankConnection], reason: str) -> int:
        now = timezone.now()
        changed = 0
        for conn in conns:
            if conn.paused_at is None:
                conn.paused_at = now  # an earlier pause keeps its time; the reason is updated
                changed += 1
            conn.pause_reason = reason
            conn.save(update_fields=["paused_at", "pause_reason", "updated_at"])
        return changed

    @staticmethod
    def _resume(conns: list[KapitalbankConnection]) -> int:
        changed = 0
        for conn in conns:
            if conn.paused_at is None and not conn.pause_reason:
                continue
            changed += conn.paused_at is not None
            conn.paused_at = None
            conn.pause_reason = ""
            conn.save(update_fields=["paused_at", "pause_reason", "updated_at"])
        return changed

    def _print(self, conns: list[KapitalbankConnection]) -> None:
        for conn in conns:
            if conn.paused_at is not None:
                when = timezone.localtime(conn.paused_at).strftime("%d.%m.%Y %H:%M")
                state = f"НА ПАУЗЕ с {when}: {conn.pause_reason or '—'}"
            else:
                state = "работает" if conn.is_enabled else "выключено (is_enabled)"
            self.stdout.write(f"  {conn.tenant.subdomain} (id {conn.tenant_id}): {state}")
