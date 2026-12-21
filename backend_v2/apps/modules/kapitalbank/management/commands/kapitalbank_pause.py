"""Emergency pause of the Kapitalbank exchange: statement import, account list refresh and
payroll card sync send no request to the bank for a paused connection.

With --account only the named accounts of one tenant are paused: their statements are not
requested, the rest of the tenant keeps working (the bank login is still used for them).

The pause is a separate flag (paused_at), is_enabled and the account decisions stay as they are,
so resuming switches back on exactly what worked before. Changes nothing but the pause fields.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError
from django.db import connection as db_connection, transaction
from django.utils import timezone

from apps.modules.kapitalbank.models import BankAccountLink, KapitalbankConnection

DEFAULT_REASON = "пауза через make kapitalbank-pause"
REASON_MAX = KapitalbankConnection._meta.get_field("pause_reason").max_length


class Command(BaseCommand):
    help = (
        "Pause (default), resume (--resume) or show (--status) the Kapitalbank exchange "
        "for all connections or for --tenant (ids or subdomains, comma-separated); "
        "with --account, for the named accounts of one tenant only."
    )

    def add_arguments(self, parser):
        parser.add_argument("--tenant", help="Comma-separated tenant ids or subdomains; all connections when omitted.")
        action = parser.add_mutually_exclusive_group()
        action.add_argument("--resume", action="store_true", help="Lift the pause.")
        action.add_argument("--status", action="store_true", help="Only show the state, change nothing.")
        parser.add_argument("--reason", default="", help="Why the exchange is paused (kept on the connection).")
        parser.add_argument(
            "--account",
            help="Comma-separated bank account numbers of the one --tenant: pause or resume only these accounts.",
        )

    def handle(self, *args, **options):
        if options["reason"] and (options["resume"] or options["status"]):
            raise CommandError("--reason используется только при постановке на паузу")
        conns = self._connections(options.get("tenant"))
        if options.get("account"):
            self._handle_accounts(conns, options)
            return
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
                # A running import or payroll sync re-reads the pause before its next account or day.
                self.stdout.write(f"ВНИМАНИЕ: сейчас идёт {name}; он остановится перед следующим счётом или днём")

    def _handle_accounts(self, conns: list[KapitalbankConnection], options) -> None:
        if not options.get("tenant") or len(conns) != 1:
            raise CommandError("--account работает только с одним --tenant")
        conn = conns[0]
        numbers = [n.strip() for n in options["account"].split(",") if n.strip()]
        if not numbers:
            raise CommandError("--account пустой")
        links = self._links(conn, numbers)
        if options["status"]:
            self._print_links(links)
            return
        with transaction.atomic():
            locked = list(BankAccountLink.objects.select_for_update().filter(pk__in=[l.pk for l in links]).order_by("account_no"))
            resumed = [(l, timezone.localdate(l.paused_at)) for l in locked if l.paused_at is not None]
            if options["resume"]:
                changed = self._resume(locked, extra_fields=())
                verb = "Пауза счетов снята"
            else:
                reason = (options["reason"].strip() or DEFAULT_REASON)[:REASON_MAX]
                changed = self._pause(locked, reason, extra_fields=())
                verb = "Счета поставлены на паузу"
        self.stdout.write(f"{verb} ({conn.tenant.subdomain}): {changed} из {len(locked)}")
        self._print_links(locked)
        if options["resume"]:
            for link, since in resumed:
                # Scheduled runs fetch today, and the last 5 days when the balance differs: older days need a manual load.
                self.stdout.write(
                    f"Догрузить выписки счёта {link.account_no} за время паузы: make import-kapitalbank MODE=manual "
                    f"TENANT={conn.tenant.subdomain} DATE_FROM={since:%Y-%m-%d} DATE_TO=<сегодня>"
                )
        else:
            for name in self._busy_runs():
                self.stdout.write(f"ВНИМАНИЕ: сейчас идёт {name}; счёт, который он уже загружает, догрузится до конца")
            shared = (
                BankAccountLink.objects.filter(account_no__in=[l.account_no for l in locked])
                .exclude(tenant_id=conn.tenant_id)
                .values_list("account_no", flat=True)
            )
            for number in sorted(set(shared)):
                self.stdout.write(f"ВНИМАНИЕ: счёт {number} есть и у другой компании; пауза касается только {conn.tenant.subdomain}")
        if conn.paused_at is not None:
            self.stdout.write("ВНИМАНИЕ: вся компания на паузе; счета не загрузятся, пока не снята пауза компании")

    @staticmethod
    def _links(conn: KapitalbankConnection, numbers: list[str]) -> list[BankAccountLink]:
        links = list(BankAccountLink.objects.filter(tenant_id=conn.tenant_id, account_no__in=numbers).order_by("account_no"))
        missing = sorted(set(numbers) - {l.account_no for l in links})
        if missing:
            # Nothing is changed when any account is unknown, as with tenants.
            raise CommandError(f"Нет таких счетов у {conn.tenant.subdomain}: {', '.join(missing)}")
        return links

    def _print_links(self, links: list[BankAccountLink]) -> None:
        for link in links:
            self.stdout.write(f"    счёт {link.account_no} ({link.get_decision_display()}): {self._state(link)}")

    @staticmethod
    def _state(obj) -> str:
        if obj.paused_at is None:
            return "работает"
        when = timezone.localtime(obj.paused_at).strftime("%d.%m.%Y %H:%M")
        return f"НА ПАУЗЕ с {when}: {obj.pause_reason or '—'}"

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
    def _pause(objs, reason: str, *, extra_fields=("updated_at",)) -> int:
        """Pause connections or account links; an earlier pause keeps its time, the reason is updated."""
        now = timezone.now()
        changed = 0
        for obj in objs:
            if obj.paused_at is None:
                obj.paused_at = now
                changed += 1
            obj.pause_reason = reason
            obj.save(update_fields=["paused_at", "pause_reason", *extra_fields])
        return changed

    @staticmethod
    def _resume(objs, *, extra_fields=("updated_at",)) -> int:
        changed = 0
        for obj in objs:
            if obj.paused_at is None and not obj.pause_reason:
                continue
            changed += obj.paused_at is not None
            obj.paused_at = None
            obj.pause_reason = ""
            obj.save(update_fields=["paused_at", "pause_reason", *extra_fields])
        return changed

    def _print(self, conns: list[KapitalbankConnection]) -> None:
        paused_links: dict[int, list[BankAccountLink]] = {}
        for link in BankAccountLink.objects.filter(
            tenant_id__in=[c.tenant_id for c in conns], paused_at__isnull=False
        ).order_by("account_no"):
            paused_links.setdefault(link.tenant_id, []).append(link)
        for conn in conns:
            if conn.paused_at is not None:
                state = self._state(conn)
            else:
                state = "работает" if conn.is_enabled else "выключено (is_enabled)"
            self.stdout.write(f"  {conn.tenant.subdomain} (id {conn.tenant_id}): {state}")
            self._print_links(paused_links.get(conn.tenant_id, []))
