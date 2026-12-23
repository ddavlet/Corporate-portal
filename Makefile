SERVER     := kolberg
REMOTE_DIR := ~/corporate-portal
TEST_PATH  ?= apps
DEPLOY_AT  ?=
DEPLOY_RUN_TESTS ?= 1
DEPLOY_TEST_PATH ?= $(TEST_PATH)
BRANCH     := $(shell git rev-parse --abbrev-ref HEAD)

.DEFAULT_GOAL := help
empty :=
space := $(empty) $(empty)

.PHONY: help push test deploy makemigrations showmigrations logs backup-db create-postgres-mcp-role grant-postgres-mcp-extra-dbs inspect-postgres-mcp-extra-dbs portal-apply-env postgres-mcp-apply-auth rollback refresh-approval-messages delete-telegram-messages reconcile-card-revenues reconcile-expense-links relink-unresolved-bank-doc-numbers fix-invest-returns collect-invest-requests fix-invest-funding-method align-payment-purposes clone-tenant-config sync-telegram-bots link-payroll-requests send-to-vacation return-from-vacation deactivate-user reassign-unmatched-bank-expenses bank-expense-classes-report backfill-bank-expense-requests backfill-cash-expense-requests backfill-card-expenses backfill-card-expense-auto-requests backfill-cbu-exchange-rate redispatch-unsent-approval-cards retry-failed-invest-cards reconcile-telegram-deliveries backfill-cash-withdrawals migrate-sftp-request-files migrate-sftp-request-files-report attach-sftp-request-files repair-id-sequences import-kapitalbank link-kapitalbank ignore-kapitalbank classify-kapitalbank kapitalbank-pause kapitalbank-resume kapitalbank-status sync-payroll-card local-up local-down local-logs test_local assistant-deploy assistant-refresh-code assistant-logs assistant-status assistant-stop assistant-rollback assistant-check assistant-memory-import assistant-memory-export

help:
	@echo ""
	@echo "  make push            — проверить коммиты и отправить ветку в GitHub"
	@echo "  make test            — запустить тесты на сервере"
	@echo "  make deploy          — задеплоить main в production"
	@echo "  make deploy DEPLOY_AT=23:00 — задеплоить в указанное время"
	@echo "  make deploy DEPLOY_RUN_TESTS=0 — деплой без пост-тестов"
	@echo "  make deploy DEPLOY_TEST_PATH=apps.modules.requests.tests — деплой + таргетные тесты"
	@echo "  make makemigrations  — создать миграции и скачать на локал"
	@echo "  make showmigrations  — показать tenants/requests/vendors миграции на сервере"
	@echo "  make logs            — логи сервиса на сервере (LOGS_SERVICE=backend_v2 LOGS_TAIL=200)"
	@echo "  make backup-db       — создать gzip-копию БД портала на сервере в backups/db"
	@echo "  make create-postgres-mcp-role — создать/обновить read-only роль Postgres MCP (портал), затем grant-postgres-mcp-extra-dbs"
	@echo "  make grant-postgres-mcp-extra-dbs — выдать этой роли доступ к tg_gateway и short_term_invest и поднять их контейнеры"
	@echo "  make inspect-postgres-mcp-extra-dbs — read-only: схема tg_gateway и short_term_invest, счётчики токенов и ПДн (без значений)"
	@echo "  make refresh-approval-messages REQUEST_IDS='1 2' — актуализировать Telegram-карточки заявок на сервере"
	@echo "  make delete-telegram-messages MESSAGE_PKS=15924 REQUEST_IDS=9142 — dry-run: какие сообщения ботов будут удалены в Telegram"
	@echo "  make delete-telegram-messages MESSAGE_PKS=15924 REQUEST_IDS=9142 APPLY=1 — удалить их через tg-gateway (строки БД не удаляются)"
	@echo "  make reconcile-card-revenues — привязать заявки 'Пополнение' к corporate_card_revenues по сумме+дате"
	@echo "  make reconcile-card-revenues TENANT=3 — то же самое, но только для одного тенанта"
	@echo "  make reconcile-expense-links TENANT=3 — найти и починить ссылки заявок на расходы (bank/cash/card)"
	@echo "  make reconcile-expense-links TENANT=3 TYPE=\"bank cash\" — то же самое, но только указанные типы"
	@echo "  make reconcile-expense-links TENANT=3 DATE_FROM=2026-09-01 DATE_TO=2026-09-09 — то же самое, с фильтром по дате оплаты"
	@echo "  make reconcile-expense-links TENANT=3 APPLY=1 — то же самое, но с записью изменений"
	@echo "  make relink-unresolved-bank-doc-numbers TENANT=lemonfit [APPLY=1] — привязать заявки с неверным № п/п к банковским расходам по сумме+дате"
	@echo "  make fix-invest-returns TENANT=5 IDS=125-149 BILLING_OFFSET=1 [APPLY=1] — исправить месяц начисления/получателя/тип выплат по инвестициям (RECIPIENT_FROM=PARTNER SET_RECIPIENT=INVESTOR SET_TYPE=PRINCIPAL)"
	@echo "  make collect-invest-requests TENANT=lemonhavo [REQUESTS=9567,9566] [FUNDING=cash|bank_transfer] [DATE=2026-12-01] [COMMENT=...без кавычек] [APPLY=1] — заявка на вложение (с согласованием) по любым заявкам на расход; без REQUESTS — оплаченные инвест-заявки без вложения"
	@echo "  make fix-invest-funding-method TENANT=lemonhavo IDS=204,205 TO=cash|bank_transfer [REVENUE_AT=2026-12-04] [FORCE=1] [APPLY=1] — исправить способ внесения у заявок на вложение; для подтверждённых «наличными» — приход в инвест-кассу"
	@echo "  make align-payment-purposes PLAN=lemonfit_2026_10 [APPLY=1] — выровнять категории и назначения платежа тенантов по JSON-плану"
	@echo "  make clone-tenant-config SOURCE=lemonhavo TARGET=lemonnew [NAME=\"Lemonfit NEW\"] [WITH_MEMBERS=1] [APPLY=1] — скопировать настройки тенанта в новый филиал"
	@echo "  make sync-telegram-bots [TENANT=lemonfit] — обновить профиль Telegram-ботов (команды, описание, кнопка меню); деплой делает это сам"
	@echo "  make link-payroll-requests TENANT=lemonfit PAIRS=\"7226:1-000000077,...\" [SET_AMOUNT=1] [APPLY=1] — привязать заявки ЗП к указанным ведомостям"
	@echo "  make send-to-vacation TENANT=3 EMPLOYEE_USERNAME=s.davletyarov — dry-run: отправить согласующего в отпуск"
	@echo "  make send-to-vacation TENANT=3 EMPLOYEE_USERNAME=s.davletyarov APPLY=1 — то же самое, но с записью изменений"
	@echo "  make return-from-vacation TENANT=3 EMPLOYEE_USERNAME=s.davletyarov APPLY=1 — вернуть согласующего из отпуска"
	@echo "  make deactivate-user EMPLOYEE_USERNAME=s.sultanov [APPLY=1] — отключить уволенного: is_active, членство в компаниях, Telegram; ничего не удаляет"
	@echo "  make reassign-unmatched-bank-expenses FROM=lemonfit TO=lemonhavo [APPLY=1] — перенести расходы банка в тенант, где их заявка"
	@echo "  make bank-expense-classes-report TENANT=1,lemonaqua [ALL_TENANTS=1] [DATE_FROM=..] — только чтение: классы расходов банка по счёту контрагента, комиссии в P&L"
	@echo "  make backfill-bank-expense-requests TENANT=1,lemonaqua [DATE_FROM=.. DATE_TO=..] [APPLY=1] — заявки под расходы банка без заявки"
	@echo "  make backfill-cash-expense-requests TENANT=1 [ALL_TENANTS=1] [DATE_FROM=.. DATE_TO=..] [APPLY=1] — заявки под расходы кассы без заявки"
	@echo "  make backfill-card-expenses TENANT=3 [DATE_FROM=.. DATE_TO=..] [APPLY=1] — CardExpense для оплаченных карточных заявок без расхода"
	@echo "  make backfill-card-expense-auto-requests TENANT=1 [ALL_TENANTS=1] [DATE_FROM=.. DATE_TO=..] [APPLY=1] — автозаявки по расходам карт с включённой настройкой (не путать с backfill-card-expenses)"
	@echo "  make backfill-cbu-exchange-rate [DATE_FROM=.. DATE_TO=..] [OVERWRITE=1] [APPLY=1] — дозаполнить архив курсов ЦБ"
	@echo "  make redispatch-unsent-approval-cards TENANT=5 — dry-run: заявки, ждущие карточку согласования, которая не была отправлена в Telegram"
	@echo "  make redispatch-unsent-approval-cards TENANT=5 DATE_FROM=2026-09-18 DATE_TO=2026-09-19 PAYMENT_TYPE=\"Наличные,Перечисление\" — то же, с фильтрами (TENANT/PAYMENT_TYPE — через запятую; без TENANT — все тенанты)"
	@echo "  make redispatch-unsent-approval-cards TENANT=5 APPLY=1 — то же самое, но с отправкой карточек"
	@echo "  make redispatch-unsent-approval-cards REQUEST_ID=9142 APPLY=1 RETRY_FAILED=1 — дослать карточку после постоянного отказа доставки (новое поколение ключа; при ambiguous возможен дубль)"
	@echo "  make retry-failed-invest-cards TENANT=3 | RETURN_ID=176 | INVESTMENT_ID=204 [APPLY=1] — dry-run: дослать карточки выплат/вложений после постоянного отказа доставки (в том числе шаги-уведомления; при ambiguous возможен дубль)"
	@echo "  make reconcile-telegram-deliveries [LIMIT=200] [MAX_SECONDS=120] — прогнать сверку журнала доставки Telegram вне расписания (по расписанию — backend_cron)"
	@echo "  make migrate-sftp-request-files [TENANT=neuron] [APPLY=1] [RELOAD=1] — dry-run: перенести старые файлы заявок (getfile n8n) из SFTP-папки в хранилище портала; RELOAD=1 — перезалить копию SFTP в контейнер"
	@echo "  make attach-sftp-request-files MAP=map.tsv [APPLY=1] [MAX_GAP=120] — dry-run: прикрепить к заявкам без файла подтверждённые файлы SFTP (карта id<TAB>путь)"
	@echo "  make migrate-sftp-request-files-report — список файлов SFTP, которые можно удалить (deletable.txt), и число перенесённых заявок"
	@echo "  make repair-id-sequences [APPLY=1] — dry-run: таблицы, где id-последовательность отстала от max(id) (после импорта n8n с явными id)"
	@echo "  make import-kapitalbank REFRESH_ACCOUNTS=1 TENANT=kp — список счетов тенанта из банка (новые — «ожидает решения»)"
	@echo "  make import-kapitalbank MODE=manual TENANT=kp DATE_FROM=2026-10-21 DATE_TO=2026-10-26 DRY_RUN=1 — пробная загрузка выписки без записи"
	@echo "  make import-kapitalbank MODE=manual TENANT=kp DATE=2026-10-26 — загрузить выписку за день (MODE=daytime|nightly — как по расписанию)"
	@echo "  make link-kapitalbank [TENANT=kp] [APPLY=1] — dry-run: привязать счета «ожидает решения» к счёту портала с тем же номером и МФО (карта — external_ref)"
	@echo "  make ignore-kapitalbank TENANT=kp ACCOUNTS=a,b REASON='...' [APPLY=1] — dry-run: отметить счета «ожидает решения» «не отслеживать» с общей причиной"
	@echo "  make classify-kapitalbank TENANT=kp ACCOUNTS=a,b TYPE=controlled|informational|service [APPLY=1] — dry-run: привязать счета «ожидает решения» с этим типом или сменить тип привязанных"
	@echo "  make kapitalbank-pause [TENANT=kp,3] [REASON='...'] — сразу поставить обмен с Капиталбанком на паузу (выписки, список счетов, ЗП на карты); без TENANT — все компании"
	@echo "  make kapitalbank-pause TENANT=kp ACCOUNTS=a,b [REASON='...'] — на паузу только эти счета компании (выписки по ним не запрашиваются)"
	@echo "  make kapitalbank-resume [TENANT=kp,3] [ACCOUNTS=a,b] — снять паузу; включатся те подключения и счета, что работали до неё"
	@echo "  make kapitalbank-status [TENANT=kp,3] [ACCOUNTS=a,b] — только чтение: пауза компаний и счетов"
	@echo "  make sync-payroll-card MODE=manual TENANT=kp SINCE=2026-09-01 DRY_RUN=1 — пробная загрузка выплат ЗП на карты (транзитный 23106) без записи"
	@echo "  make sync-payroll-card MODE=hourly|nightly [TENANT=kp] — загрузить выплаты ЗП на карты как по расписанию"
	@echo "  make local-up        — поднять docker-compose.local.yml локально"
	@echo "  make local-down      — остановить локальный compose (без удаления volumes)"
	@echo "  make local-logs      — логи локального compose"
	@echo "  make test_local      — запустить комплексные тесты Telegram gateway локально"
	@echo "  make rollback        — вернуть production на предыдущий релиз (код + образы; база не откатывается)"
	@echo "  make rollback ALLOW_MIGRATIONS=1 — то же самое, даже если после него были миграции"
	@echo "  make portal-apply-env — применить изменения .env к backend_v2 без деплоя (портал недоступен несколько секунд)"
	@echo "  make postgres-mcp-apply-auth — применить список логинов POSTGRES_MCP_HTPASSWD к трём postgres-mcp"
	@echo "  make assistant-deploy — выпустить помощника владельца (portal-assistant) из origin/main; портал не затрагивается"
	@echo "  make assistant-refresh-code — обновить у помощника копию кода портала до версии на сервере (после деплоя портала)"
	@echo "  make assistant-logs [ASSISTANT_LOGS_TAIL=200] — логи помощника"
	@echo "  make assistant-status — выпуск, состояние и память помощника"
	@echo "  make assistant-stop  — остановить помощника (данные и вход в портал остаются)"
	@echo "  make assistant-rollback — вернуть помощника на предыдущий выпуск"
	@echo "  make assistant-check — проверить изоляцию контейнеров помощника (сеть, фаервол, права, лимиты)"
	@echo "  make assistant-memory-import — перенести журнал, сводки и справочники в помощника (из основной папки проекта; повторять безопасно)"
	@echo "  make assistant-memory-export — выгрузить журнал и сводки помощника в docs/superpowers/assistant/export-<дата-время>/"
	@echo ""

# ── 1. Отправить ветку в GitHub ───────────────────────────────────────────────
push:
	@if [ -n "$$(git status --porcelain)" ]; then \
		echo "❌  Есть незакоммиченные изменения. Сначала git commit."; \
		git status --short; \
		exit 1; \
	fi
	@if [ "$(BRANCH)" = "main" ]; then \
		echo "❌  Нельзя пушить напрямую в main. Используй dev-ветку."; \
		exit 1; \
	fi
	git push origin $(BRANCH)
	@echo "✅  Ветка $(BRANCH) отправлена в GitHub."
	@echo "    Теперь создай PR: main ← $(BRANCH)"

# ── 2. Тесты на сервере ───────────────────────────────────────────────────────
test:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		git pull --ff-only && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py test $(TEST_PATH) --keepdb -v 2"

# ── 3. Деплой в production (только из main) ───────────────────────────────────
deploy:
	@if [ "$(BRANCH)" != "main" ]; then \
		echo "❌  Деплой только из ветки main. Сейчас: $(BRANCH)"; \
		echo "    Смержи PR и переключись: git checkout main && git pull"; \
		exit 1; \
	fi
	@if [ -n "$$(git status --porcelain)" ]; then \
		echo "❌  Есть незакоммиченные изменения."; \
		exit 1; \
	fi
	ssh $(SERVER) "DEPLOY_RUN_TESTS=$(DEPLOY_RUN_TESTS) DEPLOY_TEST_PATH='$(DEPLOY_TEST_PATH)' bash $(REMOTE_DIR)/deploy.sh $(DEPLOY_AT)"

# ── 4. Миграции ───────────────────────────────────────────────────────────────
makemigrations:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py makemigrations"
	rsync -av --omit-dir-times \
		--include='*/' \
		--include='migrations/***' \
		--exclude='*' \
		$(SERVER):$(REMOTE_DIR)/backend_v2/apps/ \
		./backend_v2/apps/

# ── 5. Миграции: статус ───────────────────────────────────────────────────────
showmigrations:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py showmigrations tenants requests vendors"

# ── 5a. Логи сервиса на сервере ────────────────────────────────────────────────
LOGS_SERVICE ?= backend_v2
LOGS_TAIL    ?= 200

logs:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env logs --tail=$(LOGS_TAIL) $(LOGS_SERVICE)"

# ── 6. Ручной backup БД на сервере (перед миграциями) ─────────────────────────
# := фиксирует время один раз: с ?= date пересчитывался бы при каждом $(BACKUP_NAME).
BACKUP_TS := $(shell date +%Y%m%d_%H%M%S)
BACKUP_NAME ?= manual_$(BACKUP_TS)

# POSTGRES_USER должен раскрываться во внутреннем sh контейнера db, не в ssh-сессии
# на сервере (иначе пустой — pg_dump берёт локального пользователя и даёт «role root does not exist»).
# Имя базы портала — POSTGRES_V2_DB из .env на сервере: в контейнере db его нет, а его
# POSTGRES_DB указывает на несуществующую базу («database "database" does not exist»).
# Имя передаётся в sh контейнера позиционным аргументом $$1.
backup-db:
	ssh $(SERVER) 'cd $(REMOTE_DIR) && \
		V2_DB=$$(grep -E "^POSTGRES_V2_DB=" .env | tail -n1 | cut -d= -f2- | tr -d "\"\r") && \
		{ test -n "$$V2_DB" || { echo "POSTGRES_V2_DB не найден в .env" >&2; exit 1; }; } && \
		mkdir -p backups/db && \
		docker compose --env-file ./.env exec -T db sh -c '"'"'pg_dump -U "$$POSTGRES_USER" "$$1" > /tmp/$(BACKUP_NAME).sql || { rm -f /tmp/$(BACKUP_NAME).sql; exit 1; }'"'"' sh "$$V2_DB" && \
		docker compose --env-file ./.env exec -T db sh -c '"'"'gzip -f /tmp/$(BACKUP_NAME).sql'"'"' && \
		docker compose --env-file ./.env cp db:/tmp/$(BACKUP_NAME).sql.gz backups/db/$(BACKUP_NAME).sql.gz && \
		docker compose --env-file ./.env exec -T db sh -c '"'"'rm -f /tmp/$(BACKUP_NAME).sql.gz'"'"' && \
		ls -lh backups/db/$(BACKUP_NAME).sql.gz'
	@echo "✅  Backup создан: $(REMOTE_DIR)/backups/db/$(BACKUP_NAME).sql.gz"

# ── Postgres MCP: create/update read-only role on production DB ─────────────
# Do not `source .env`: Traefik Host(`...`) lines are invalid bash.
# Portal role first (also the way to rotate the password), so a missing extra database never blocks it;
# then grant-postgres-mcp-extra-dbs (one ssh per database: stdin is read once).
create-postgres-mcp-role:
	ssh $(SERVER) 'cd $(REMOTE_DIR) && \
		set -a && \
		. <(grep -E "^(POSTGRES_MCP_USER|POSTGRES_MCP_PASSWORD|POSTGRES_V2_DB|POSTGRES_V2_USER|POSTGRES_USER|POSTGRES_PASSWORD)=" .env) && \
		set +a && \
		test -n "$$POSTGRES_MCP_USER" && test -n "$$POSTGRES_MCP_PASSWORD" && \
		test -n "$$POSTGRES_V2_DB" && test -n "$$POSTGRES_V2_USER" && \
		docker compose --env-file ./.env exec -T db \
		env PGPASSWORD="$$POSTGRES_PASSWORD" \
		psql -U "$$POSTGRES_USER" -d postgres \
		-v mcp_user="$$POSTGRES_MCP_USER" \
		-v mcp_password="$$POSTGRES_MCP_PASSWORD" \
		-v app_db="$$POSTGRES_V2_DB" \
		-v app_owner="$$POSTGRES_V2_USER" \
		-f /dev/stdin' < scripts/postgres_mcp_create_readonly_role.sql
	ssh $(SERVER) 'cd $(REMOTE_DIR) && docker compose --env-file ./.env up -d --no-deps postgres-mcp'
	@echo "✅  Postgres MCP read-only role ensured (CONNECT + SELECT) for the portal."
	$(MAKE) grant-postgres-mcp-extra-dbs

# ── Postgres MCP: grant the existing read-only role access to tg_gateway and short_term_invest ──
# Both extra databases are checked first, so a missing one stops the target before any grant.
grant-postgres-mcp-extra-dbs:
	ssh $(SERVER) 'cd $(REMOTE_DIR) && \
		set -a && \
		. <(grep -E "^(POSTGRES_MCP_TG_DB|POSTGRES_MCP_INVEST_DB|POSTGRES_USER|POSTGRES_PASSWORD)=" .env) && \
		set +a && \
		dbs=$$(docker compose --env-file ./.env exec -T db \
			env PGPASSWORD="$$POSTGRES_PASSWORD" \
			psql -U "$$POSTGRES_USER" -d postgres -tA -c "SELECT datname FROM pg_database") && \
		for db in "$${POSTGRES_MCP_TG_DB:-tg_gateway}" "$${POSTGRES_MCP_INVEST_DB:-short_term_invest}"; do \
			grep -qxF "$$db" <<< "$$dbs" || { echo "Database $$db not found" >&2; exit 1; }; \
		done'
	ssh $(SERVER) 'cd $(REMOTE_DIR) && \
		set -a && \
		. <(grep -E "^(POSTGRES_MCP_USER|POSTGRES_MCP_TG_DB|POSTGRES_USER|POSTGRES_PASSWORD)=" .env) && \
		set +a && \
		test -n "$$POSTGRES_MCP_USER" && \
		docker compose --env-file ./.env exec -T db \
		env PGPASSWORD="$$POSTGRES_PASSWORD" \
		psql -U "$$POSTGRES_USER" -d postgres \
		-v mcp_user="$$POSTGRES_MCP_USER" \
		-v app_db="$${POSTGRES_MCP_TG_DB:-tg_gateway}" \
		-v profile=tg_gateway \
		-f /dev/stdin' < scripts/postgres_mcp_grant_extra_db.sql
	ssh $(SERVER) 'cd $(REMOTE_DIR) && \
		set -a && \
		. <(grep -E "^(POSTGRES_MCP_USER|POSTGRES_MCP_INVEST_DB|POSTGRES_USER|POSTGRES_PASSWORD)=" .env) && \
		set +a && \
		test -n "$$POSTGRES_MCP_USER" && \
		docker compose --env-file ./.env exec -T db \
		env PGPASSWORD="$$POSTGRES_PASSWORD" \
		psql -U "$$POSTGRES_USER" -d postgres \
		-v mcp_user="$$POSTGRES_MCP_USER" \
		-v app_db="$${POSTGRES_MCP_INVEST_DB:-short_term_invest}" \
		-v profile=short_term_invest \
		-f /dev/stdin' < scripts/postgres_mcp_grant_extra_db.sql
	ssh $(SERVER) 'cd $(REMOTE_DIR) && docker compose --env-file ./.env up -d --no-deps postgres-mcp-tg postgres-mcp-invest'
	@echo "✅  Postgres MCP read-only role granted (CONNECT + SELECT) on tg_gateway and short_term_invest."

# ── Postgres MCP: read-only inspection of tg_gateway and short_term_invest ──
# Prints only schema metadata and counters (no values). Every transaction is read-only.
inspect-postgres-mcp-extra-dbs:
	ssh $(SERVER) 'cd $(REMOTE_DIR) && \
		set -a && \
		. <(grep -E "^(POSTGRES_MCP_TG_DB|POSTGRES_USER|POSTGRES_PASSWORD)=" .env) && \
		set +a && \
		docker compose --env-file ./.env exec -T db \
		env PGPASSWORD="$$POSTGRES_PASSWORD" PGOPTIONS="-c default_transaction_read_only=on" \
		psql -U "$$POSTGRES_USER" -d "$${POSTGRES_MCP_TG_DB:-tg_gateway}" \
		-v profile=tg_gateway \
		-f /dev/stdin' < scripts/postgres_mcp_inspect_extra_db.sql
	ssh $(SERVER) 'cd $(REMOTE_DIR) && \
		set -a && \
		. <(grep -E "^(POSTGRES_MCP_INVEST_DB|POSTGRES_USER|POSTGRES_PASSWORD)=" .env) && \
		set +a && \
		docker compose --env-file ./.env exec -T db \
		env PGPASSWORD="$$POSTGRES_PASSWORD" PGOPTIONS="-c default_transaction_read_only=on" \
		psql -U "$$POSTGRES_USER" -d "$${POSTGRES_MCP_INVEST_DB:-short_term_invest}" \
		-v profile=short_term_invest \
		-f /dev/stdin' < scripts/postgres_mcp_inspect_extra_db.sql

# ── 7. Telegram: актуализация карточек согласований по ID заявок (на сервере) ─
REQUEST_IDS ?=

refresh-approval-messages:
	@if [ -z "$(REQUEST_IDS)" ]; then \
		echo "Usage: make refresh-approval-messages REQUEST_IDS='123'"; \
		echo "  или: make refresh-approval-messages REQUEST_IDS='1 2 3'"; \
		exit 1; \
	fi
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py refresh_telegram_approval_messages $(REQUEST_IDS)"

# ── 7a. Telegram: удалить сообщения ботов по pk TelegramMessage и/или ID заявок ─
# make delete-telegram-messages MESSAGE_PKS=15924,15925 REQUEST_IDS=9142 [APPLY=1] [UNCONFIRMED_HISTORY=1]
MESSAGE_PKS ?=
UNCONFIRMED_HISTORY ?=

delete-telegram-messages:
	@if [ -z "$(strip $(MESSAGE_PKS)$(REQUEST_IDS))" ]; then \
		echo "Usage: make delete-telegram-messages MESSAGE_PKS=15924,15925 REQUEST_IDS=9142 [APPLY=1] [UNCONFIRMED_HISTORY=1]"; \
		echo "  без APPLY=1 — dry-run (только показать); нужен MESSAGE_PKS и/или REQUEST_IDS"; \
		exit 1; \
	fi
	@echo "$(MESSAGE_PKS) $(REQUEST_IDS)" | grep -Eq '^[0-9, ]+$$' || \
		(echo "MESSAGE_PKS/REQUEST_IDS: только цифры, запятые и пробелы" && exit 1)
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py delete_telegram_messages \
		$(if $(MESSAGE_PKS),--message-pk='$(MESSAGE_PKS)',) \
		$(if $(REQUEST_IDS),--request-id='$(REQUEST_IDS)',) \
		$(if $(APPLY),--apply,) \
		$(if $(UNCONFIRMED_HISTORY),--unconfirmed-history,)"

APPLY ?=

# ── 7d. Разово/по требованию: привязать заявки "Пополнение" к card_revenues ──
TENANT ?=

reconcile-card-revenues:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py reconcile_card_revenues_by_amount $(if $(TENANT),--tenant=$(TENANT),)"

# ── 7d-1c. По требованию: найти и починить ссылки заявок на расходы (bank/cash/card) ──
TYPE ?=
DATE_FROM ?=
DATE_TO ?=
comma := ,

reconcile-expense-links:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py reconcile_expense_links --tenant=$(TENANT) \
		$(foreach t,$(subst $(comma), ,$(TYPE)),--type=$(t)) \
		$(if $(DATE_FROM),--date-from=$(DATE_FROM),) \
		$(if $(DATE_TO),--date-to=$(DATE_TO),) \
		$(if $(APPLY),--apply,)"

# ── 7d-1d. Привязать заявки с неверным № п/п к банковским расходам (по сумме+дате) ──
# make relink-unresolved-bank-doc-numbers TENANT=lemonfit [DATE_FROM=2026-09-01] [APPLY=1]
relink-unresolved-bank-doc-numbers:
	@test -n "$(TENANT)" || (echo "Usage: make relink-unresolved-bank-doc-numbers TENANT=<id|subdomain> [DATE_FROM=] [DATE_TO=] [APPLY=1]" && exit 1)
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py relink_unresolved_bank_doc_numbers --tenant=$(TENANT) \
		$(if $(DATE_FROM),--date-from=$(DATE_FROM),) \
		$(if $(DATE_TO),--date-to=$(DATE_TO),) \
		$(if $(APPLY),--apply,)"

# ── 7d-1d1. Исправить выплаты по инвестициям (месяц начисления, получатель, тип) ──
# make fix-invest-returns TENANT=5 IDS=125-149 BILLING_OFFSET=1 [APPLY=1]
# make fix-invest-returns TENANT=5 RECIPIENT_FROM=PARTNER SET_RECIPIENT=INVESTOR SET_TYPE=PRINCIPAL [APPLY=1]
fix-invest-returns:
	@test -n "$(TENANT)" || (echo "Usage: make fix-invest-returns TENANT=<id|subdomain> [IDS=125-149] [RECIPIENT_FROM=PARTNER] [BILLING_OFFSET=1] [SET_RECIPIENT=INVESTOR] [SET_TYPE=PRINCIPAL] [APPLY=1]" && exit 1)
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py fix_invest_returns --tenant=$(TENANT) \
		$(if $(IDS),--ids=$(IDS),) \
		$(if $(RECIPIENT_FROM),--recipient-from=$(RECIPIENT_FROM),) \
		$(if $(BILLING_OFFSET),--billing-month-offset=$(BILLING_OFFSET),) \
		$(if $(SET_RECIPIENT),--set-recipient=$(SET_RECIPIENT),) \
		$(if $(SET_TYPE),--set-type=$(SET_TYPE),) \
		$(if $(APPLY),--apply,)"

# ── 7d-1d1a. Вручную собрать заявку на вложение по любым заявкам на расход ──
# make collect-invest-requests TENANT=lemonhavo [REQUESTS=9567] [FUNDING=bank_transfer] [DATE=2026-12-01] [COMMENT=...] [APPLY=1]
collect-invest-requests:
	@test -n "$(TENANT)" || (echo "Usage: make collect-invest-requests TENANT=<id|subdomain> [REQUESTS=9567,9566] [FUNDING=cash|bank_transfer] [DATE=YYYY-MM-DD] [COMMENT=...] [APPLY=1]" && exit 1)
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py collect_invest_requests --tenant=$(TENANT) \
		$(if $(REQUESTS),--requests=$(subst $(space),,$(REQUESTS)),) \
		$(if $(FUNDING),--funding-method=$(FUNDING),) \
		$(if $(DATE),--date=$(DATE),) \
		$(if $(COMMENT),--comment='$(COMMENT)',) \
		$(if $(APPLY),--apply,)"

# ── 7d-1d1b. Исправить способ внесения у заявок на вложение (наличные ↔ перечисление) ──
# Подтверждённому вложению «наличными» создаётся приход в инвест-кассу. FORCE=1 — при признаках дубля.
# make fix-invest-funding-method TENANT=lemonhavo IDS=204,205 TO=cash [REVENUE_AT=2026-12-04] [FORCE=1] [APPLY=1]
fix-invest-funding-method:
	@test -n "$(TENANT)" -a -n "$(IDS)" -a -n "$(TO)" || (echo "Usage: make fix-invest-funding-method TENANT=<id|subdomain> IDS=204,205 TO=cash|bank_transfer [REVENUE_AT=YYYY-MM-DD[THH:MM]] [FORCE=1] [APPLY=1]" && exit 1)
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py fix_invest_funding_method --tenant=$(TENANT) \
		--ids=$(subst $(space),,$(IDS)) --to=$(TO) \
		$(if $(REVENUE_AT),--revenue-at=$(REVENUE_AT),) \
		$(if $(FORCE),--force,) \
		$(if $(APPLY),--apply,)"

# ── 7d-1d2. Выровнять справочник категорий/назначений платежа по JSON-плану ──
# Планы: backend_v2/apps/modules/requests/purpose_alignment_plans/<PLAN>.json
# make align-payment-purposes PLAN=lemonfit_2026_10 [APPLY=1]
align-payment-purposes:
	@test -n "$(PLAN)" || (echo "Usage: make align-payment-purposes PLAN=<plan name> [APPLY=1]" && exit 1)
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py align_payment_purposes --plan=$(PLAN) \
		$(if $(APPLY),--apply,)"

# ── По требованию: обновить профиль Telegram-ботов (команды, описание, кнопка меню) ──
# make sync-telegram-bots [TENANT=<subdomain>]
sync-telegram-bots:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py sync_telegram_bots $(if $(TENANT),--tenant=$(TENANT),)"

# ── 7d-1d3. Скопировать настройки тенанта (модули, форма, маршруты согласования…) в новый филиал ──
# make clone-tenant-config SOURCE=lemonhavo TARGET=lemonnew [NAME="Lemonfit NEW"] [WITH_MEMBERS=1] [APPLY=1]
clone-tenant-config:
	@test -n "$(SOURCE)" -a -n "$(TARGET)" || (echo "Usage: make clone-tenant-config SOURCE=<id|subdomain> TARGET=<subdomain> [NAME=] [WITH_MEMBERS=1] [APPLY=1]" && exit 1)
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py clone_tenant_config --source=$(SOURCE) --target=$(TARGET) \
		$(if $(NAME),--name='$(NAME)',) \
		$(if $(WITH_MEMBERS),--with-members,) \
		$(if $(APPLY),--apply,)"

# ── 7d-1e. Привязать заявки "Начисление ЗП" к явно указанным ведомостям ──
# make link-payroll-requests TENANT=lemonfit PAIRS="7226:1-000000077,7585:1-000000084" [SET_AMOUNT=1] [APPLY=1]
link-payroll-requests:
	@test -n "$(TENANT)" -a -n "$(PAIRS)" || (echo "Usage: make link-payroll-requests TENANT=<id|subdomain> PAIRS=\"<request_id>:<doc_id>,...\" [SET_AMOUNT=1] [APPLY=1]" && exit 1)
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py link_payroll_requests_to_documents --tenant=$(TENANT) \
		$(foreach p,$(subst $(comma), ,$(PAIRS)),--pair=$(p)) \
		$(if $(SET_AMOUNT),--set-amount-from-document,) \
		$(if $(APPLY),--apply,)"

# ── 7d-8b. Перенести непривязанные bank_expenses в другой тенант, где есть их PAYED-заявка ──
# make reassign-unmatched-bank-expenses FROM=lemonfit TO=lemonhavo [APPLY=1]
reassign-unmatched-bank-expenses:
	@test -n "$(FROM)" -a -n "$(TO)" || (echo "Usage: make reassign-unmatched-bank-expenses FROM=<subdomain> TO=<subdomain> [APPLY=1]" && exit 1)
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py reassign_unmatched_bank_expenses --from $(FROM) --to $(TO) $(if $(APPLY),--apply,)"

# ── 7d-8c. Ожидания поступления наличных для потерянных снятий (dry-run по умолчанию) ──
# make backfill-cash-withdrawals TENANT=lemonaqua SINCE=2026-09-01 [APPLY=1] [NO_SEND=1]
backfill-cash-withdrawals:
	@test -n "$(TENANT)" -a -n "$(SINCE)" || (echo "Usage: make backfill-cash-withdrawals TENANT=<subdomain> SINCE=YYYY-MM-DD [APPLY=1] [NO_SEND=1]" && exit 1)
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py backfill_cash_withdrawal_receipts --tenant=$(TENANT) --since=$(SINCE) $(if $(APPLY),--apply,) $(if $(NO_SEND),--no-send,)"

# ── 7d-8c2. Перенос старых файлов заявок из SFTP-папки n8n в хранилище портала (dry-run по умолчанию) ──
# Если в контейнере нет /tmp/sftp_import (или задан RELOAD=1), туда заново заливаются подпапки lemonfit lemonfit2 neuron
# из /home/sftpuser/upload: распаковка в .part, проверка <subdomain>/requests у всех трёх, затем mv.
# Из SFTP-папки ничего не удаляется. Журнал (migrated.tsv) и список для удаления (deletable.txt) — в /app/media/_sftp_migration.
# make migrate-sftp-request-files [TENANT=neuron] [APPLY=1] [RELOAD=1]
SFTP_DC         := docker compose --env-file ./.env exec -T backend_v2
SFTP_IMPORT     := /tmp/sftp_import
SFTP_REPORT_DIR := /app/media/_sftp_migration
# Copy of /home/sftpuser/upload in the backend_v2 container (kept until RELOAD=1 or container recreate)
SFTP_UPLOAD = \
		if ! $(SFTP_DC) test -d $(SFTP_IMPORT); then \
			$(SFTP_DC) rm -rf $(SFTP_IMPORT).part; \
			sudo -n tar -C /home/sftpuser/upload -cf - lemonfit lemonfit2 neuron \
				| $(SFTP_DC) sh -c 'mkdir -p $(SFTP_IMPORT).part && tar --no-same-owner -C $(SFTP_IMPORT).part -xf -' \
				|| { $(SFTP_DC) rm -rf $(SFTP_IMPORT).part; echo 'SFTP upload failed' >&2; exit 1; }; \
			$(SFTP_DC) sh -c 'test -d $(SFTP_IMPORT).part/lemonfit/requests \
				&& test -d $(SFTP_IMPORT).part/lemonfit2/requests \
				&& test -d $(SFTP_IMPORT).part/neuron/requests \
				&& mv $(SFTP_IMPORT).part $(SFTP_IMPORT) \
				|| { rm -rf $(SFTP_IMPORT).part; echo incomplete SFTP upload >&2; exit 1; }'; \
		fi;

migrate-sftp-request-files:
	ssh $(SERVER) "cd $(REMOTE_DIR) && bash -o pipefail -c \" \
		set -e; \
		$(if $(RELOAD),$(SFTP_DC) rm -rf $(SFTP_IMPORT) $(SFTP_IMPORT).part;,) \
		$(SFTP_UPLOAD) \
		$(SFTP_DC) python manage.py migrate_sftp_request_files --source=$(SFTP_IMPORT) --report-dir=$(SFTP_REPORT_DIR) \
			$(if $(TENANT),--tenant=$(TENANT),) $(if $(APPLY),--apply,) \""

# Прикрепить к заявкам без файла подтверждённые владельцем файлы из SFTP-папки.
# MAP — локальный TSV «id заявки<TAB><папка>/requests/<файл>»; передаётся на сервер через stdin.
# make attach-sftp-request-files MAP=path/to/map.tsv [APPLY=1] [MAX_GAP=120] [RELOAD=1]
attach-sftp-request-files:
	@test -n "$(MAP)" && test -f "$(MAP)" || { echo "MAP=<локальный TSV> обязателен" >&2; exit 1; }
	@case "$(MAX_GAP)" in *[!0-9]*) echo "MAX_GAP — целое число секунд" >&2; exit 1;; esac
	ssh $(SERVER) "cd $(REMOTE_DIR) && bash -o pipefail -c \" \
		set -e; \
		$(if $(RELOAD),$(SFTP_DC) rm -rf $(SFTP_IMPORT) $(SFTP_IMPORT).part;,) \
		$(SFTP_UPLOAD) \"" < /dev/null
	ssh $(SERVER) "cd $(REMOTE_DIR) && $(SFTP_DC) python manage.py attach_sftp_request_files \
		--source=$(SFTP_IMPORT) --map=- --report-dir=$(SFTP_REPORT_DIR) \
		$(if $(MAX_GAP),--max-gap-seconds=$(MAX_GAP),) $(if $(APPLY),--apply,)" < "$(MAP)"

# Что можно удалить из SFTP-папки (deletable.txt) и сколько заявок перенесено (migrated.tsv)
# make migrate-sftp-request-files-report
migrate-sftp-request-files-report:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		$(SFTP_DC) sh -c 'cat $(SFTP_REPORT_DIR)/deletable.txt; wc -l $(SFTP_REPORT_DIR)/migrated.tsv'"

# ── 7d-8d. Сдвинуть отставшие id-последовательности за max(id) (dry-run по умолчанию) ──
# Импорт n8n с явными id не двигает последовательность → следующая обычная вставка падает на дубликате pk.
# make repair-id-sequences [APPLY=1]
repair-id-sequences:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py repair_id_sequences $(if $(APPLY),--apply,)"

# ── 7d-9. Загрузка выписки Капиталбанка (по требованию; по расписанию её запускает backend_cron) ──
# make import-kapitalbank REFRESH_ACCOUNTS=1 TENANT=kp
# make import-kapitalbank MODE=manual TENANT=kp DATE_FROM=2026-10-21 DATE_TO=2026-10-26 [DRY_RUN=1]
# make import-kapitalbank MODE=manual TENANT=kp DATE=2026-10-26 [DRY_RUN=1]
# make import-kapitalbank MODE=daytime|nightly [TENANT=kp] [DRY_RUN=1]
# Проверку сочетаний параметров делает сама команда import_kapitalbank_statements.
MODE ?=
DATE ?=
DRY_RUN ?=
REFRESH_ACCOUNTS ?=

import-kapitalbank:
	@test -n "$(MODE)$(REFRESH_ACCOUNTS)" || (echo "Usage: make import-kapitalbank MODE=daytime|nightly|manual [TENANT=<subdomain>] [DATE=YYYY-MM-DD | DATE_FROM=YYYY-MM-DD DATE_TO=YYYY-MM-DD] [DRY_RUN=1]" && echo "   or: make import-kapitalbank REFRESH_ACCOUNTS=1 TENANT=<subdomain>" && exit 1)
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py import_kapitalbank_statements \
		$(if $(REFRESH_ACCOUNTS),--refresh-accounts,) \
		$(if $(MODE),--mode=$(MODE),) \
		$(if $(TENANT),--tenant=$(TENANT),) \
		$(if $(DATE),--date=$(DATE),) \
		$(if $(DATE_FROM),--from=$(DATE_FROM),) \
		$(if $(DATE_TO),--to=$(DATE_TO),) \
		$(if $(DRY_RUN),--dry-run,)"

# ── 7d-9a. Автопривязка счетов Капиталбанка «ожидает решения» (dry-run по умолчанию) ──
# Привязывает только точное совпадение в том же тенанте: банковский счёт портала с тем же номером и МФО,
# корпкарта — external_ref = номер счёта. Остальные счета остаются «ожидает решения».
# make link-kapitalbank [TENANT=kp] [APPLY=1]
link-kapitalbank:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py link_kapitalbank_accounts \
		$(if $(TENANT),--tenant=$(TENANT),) \
		$(if $(APPLY),--apply,)"

# ── 7d-9b. Счета Капиталбанка «не отслеживать» с общей причиной (dry-run по умолчанию) ──
# Меняет только счета «ожидает решения» тенанта; привязанные и уже игнорируемые не трогает.
# ACCOUNTS — номера счетов через запятую. REASON — без кавычек, $ и обратных апострофов.
# make ignore-kapitalbank TENANT=kp ACCOUNTS=16401000000000000001,16413000000000000001 REASON='Служебный счёт банка' [APPLY=1]
ACCOUNTS ?=
REASON ?=

ignore-kapitalbank:
	@test -n "$(TENANT)" -a -n "$(ACCOUNTS)" -a -n "$(REASON)" || (echo "Usage: make ignore-kapitalbank TENANT=<subdomain> ACCOUNTS=<no>,<no> REASON='<причина>' [APPLY=1]" && exit 1)
	$(if $(or $(findstring ',$(REASON)),$(findstring ",$(REASON)),$(findstring `,$(REASON)),$(findstring \,$(REASON))),$(error REASON must not contain quotes, backticks or backslashes),)
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py ignore_kapitalbank_accounts \
		--tenant=$(TENANT) \
		$(foreach a,$(subst $(comma), ,$(ACCOUNTS)),--account=$(a)) \
		--reason='$(REASON)' \
		$(if $(APPLY),--apply,)"

# ── 7d-9c. Тип счетов Капиталбанка (dry-run по умолчанию) ──
# «Ожидает решения» → создаёт счёт портала с кошельком в валюте банка, привязывает (отслеживание с сегодня), ставит TYPE.
# Привязанные банковские → меняет тип (владельцу уходит сообщение). Служебные «ожидает решения» — через ignore-kapitalbank.
# make classify-kapitalbank TENANT=kp ACCOUNTS=20208000000000000001,20208000000000000002 TYPE=controlled [APPLY=1]
classify-kapitalbank:
	@test -n "$(TENANT)" -a -n "$(ACCOUNTS)" -a -n "$(TYPE)" || (echo "Usage: make classify-kapitalbank TENANT=<subdomain> ACCOUNTS=<no>,<no> TYPE=controlled|informational|service [APPLY=1]" && exit 1)
	$(if $(or $(filter-out controlled informational service,$(TYPE)),$(filter-out 1,$(words $(TYPE)))),$(error TYPE must be one of controlled, informational, service),)
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py classify_kapitalbank_accounts \
		--tenant=$(TENANT) \
		$(foreach a,$(subst $(comma), ,$(ACCOUNTS)),--account=$(a)) \
		--type=$(TYPE) \
		$(if $(APPLY),--apply,)"

# ── Пауза обмена с Капиталбанком (действует сразу, без APPLY) ──
# Подключение на паузе не шлёт в банк ни одного запроса: импорт выписок, список счетов, выплаты ЗП на карты.
# is_enabled не меняется, поэтому resume включает ровно то, что было включено до паузы.
# make kapitalbank-pause [TENANT=lemonfit,3] [REASON='Банк заблокировал учётки']
# make kapitalbank-pause TENANT=lemonfit ACCOUNTS=20208000000000000001,20208000000000000002 [REASON='...']  — только эти счета
# make kapitalbank-resume [TENANT=lemonfit,3] [ACCOUNTS=...]
# make kapitalbank-status [TENANT=lemonfit,3] [ACCOUNTS=...]
kapitalbank-pause:
	$(if $(or $(findstring ',$(REASON)),$(findstring ",$(REASON)),$(findstring `,$(REASON)),$(findstring \,$(REASON)),$(findstring $$,$(value REASON))),$(error REASON must not contain quotes, backticks, backslashes or $$),)
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py kapitalbank_pause \
		$(if $(TENANT),--tenant=$(subst $(space),,$(TENANT)),) \
		$(if $(ACCOUNTS),--account=$(subst $(space),,$(ACCOUNTS)),) \
		$(if $(REASON),--reason='$(REASON)',)"

kapitalbank-resume:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py kapitalbank_pause --resume \
		$(if $(ACCOUNTS),--account=$(subst $(space),,$(ACCOUNTS)),) \
		$(if $(TENANT),--tenant=$(subst $(space),,$(TENANT)),)"

kapitalbank-status:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py kapitalbank_pause --status \
		$(if $(ACCOUNTS),--account=$(subst $(space),,$(ACCOUNTS)),) \
		$(if $(TENANT),--tenant=$(subst $(space),,$(TENANT)),)"

# ── 7d-9d. Выплаты ЗП на карты из транзитного счёта 23106 (по требованию; по расписанию — backend_cron) ──
# make sync-payroll-card MODE=manual TENANT=kp SINCE=2026-09-01 [DRY_RUN=1]
# make sync-payroll-card MODE=hourly|nightly [TENANT=kp] [DRY_RUN=1]
# Проверку сочетаний параметров делает сама команда sync_payroll_card_payouts.
SINCE ?=

sync-payroll-card:
	@test -n "$(MODE)" || (echo "Usage: make sync-payroll-card MODE=hourly|nightly|manual [TENANT=<subdomain>] [SINCE=YYYY-MM-DD] [DRY_RUN=1]" && exit 1)
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py sync_payroll_card_payouts \
		--mode=$(MODE) \
		$(if $(TENANT),--tenant=$(TENANT),) \
		$(if $(SINCE),--since=$(SINCE),) \
		$(if $(DRY_RUN),--dry-run,)"

# ── 7d-10. По требованию: backfill-команды (dry-run по умолчанию) ──
# TENANT=1,lemonaqua (id или subdomain, через запятую) или ALL_TENANTS=1; DATE_FROM/DATE_TO=YYYY-MM-DD
BACKFILL_ARGS = $(foreach t,$(subst $(comma), ,$(TENANT)),--tenant=$(t)) \
		$(if $(ALL_TENANTS),--all-tenants,) \
		$(if $(DATE_FROM),--date-from=$(DATE_FROM),) \
		$(if $(DATE_TO),--date-to=$(DATE_TO),) \
		$(if $(APPLY),--apply,)

bank-expense-classes-report:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py report_bank_expense_classes \
		$(foreach t,$(subst $(comma), ,$(TENANT)),--tenant=$(t)) \
		$(if $(ALL_TENANTS),--all-tenants,) \
		$(if $(DATE_FROM),--date-from=$(DATE_FROM),)"

backfill-bank-expense-requests:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py backfill_bank_expense_requests $(BACKFILL_ARGS)"

backfill-cash-expense-requests:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py backfill_cash_expense_requests $(BACKFILL_ARGS)"

backfill-card-expenses:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py backfill_card_expenses $(BACKFILL_ARGS)"

backfill-card-expense-auto-requests:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py backfill_card_expense_auto_requests $(BACKFILL_ARGS)"

backfill-cbu-exchange-rate:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py backfill_cbu_exchange_rate \
		$(if $(DATE_FROM),--date-from=$(DATE_FROM),) \
		$(if $(DATE_TO),--date-to=$(DATE_TO),) \
		$(if $(OVERWRITE),--overwrite,) \
		$(if $(APPLY),--apply,)"

# ── 7e. Отправить согласующего в отпуск / вернуть из отпуска ──────────────────
EMPLOYEE_USERNAME ?=

# ── Отключить уволенного сотрудника (ничего не удаляет) ──
# make deactivate-user EMPLOYEE_USERNAME=s.sultanov [APPLY=1]
deactivate-user:
	@test -n "$(EMPLOYEE_USERNAME)" || (echo "Usage: make deactivate-user EMPLOYEE_USERNAME=<username> [APPLY=1]" && exit 1)
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py deactivate_user --user=$(EMPLOYEE_USERNAME) $(if $(APPLY),--apply,)"

send-to-vacation:
	@if [ -z "$(TENANT)" ] || [ -z "$(EMPLOYEE_USERNAME)" ]; then \
		echo "Usage: make send-to-vacation TENANT=3 EMPLOYEE_USERNAME=s.davletyarov [APPLY=1]"; \
		exit 1; \
	fi
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py toggle_user_approval_vacation --tenant=$(TENANT) --user=$(EMPLOYEE_USERNAME) --action=start $(if $(APPLY),--apply,)"

return-from-vacation:
	@if [ -z "$(TENANT)" ] || [ -z "$(EMPLOYEE_USERNAME)" ]; then \
		echo "Usage: make return-from-vacation TENANT=3 EMPLOYEE_USERNAME=s.davletyarov [APPLY=1]"; \
		exit 1; \
	fi
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py toggle_user_approval_vacation --tenant=$(TENANT) --user=$(EMPLOYEE_USERNAME) --action=end $(if $(APPLY),--apply,)"

# ── 7f. По требованию: повторно отправить не доставленные карточки согласования ──
PAYMENT_TYPE ?=

redispatch-unsent-approval-cards:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py redispatch_unsent_approval_cards \
		$(if $(TENANT),--tenant='$(TENANT)',) \
		$(if $(PAYMENT_TYPE),--payment-type='$(PAYMENT_TYPE)',) \
		$(if $(DATE_FROM),--date-from=$(DATE_FROM),) \
		$(if $(DATE_TO),--date-to=$(DATE_TO),) \
		$(if $(REQUEST_ID),--request-id='$(REQUEST_ID)',) \
		$(if $(APPLY),--apply,) \
		$(if $(RETRY_FAILED),--retry-failed,)"

retry-failed-invest-cards:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py retry_failed_invest_cards \
		$(if $(TENANT),--tenant='$(TENANT)',) \
		$(if $(RETURN_ID),--invest-return-id='$(RETURN_ID)',) \
		$(if $(INVESTMENT_ID),--project-investment-id='$(INVESTMENT_ID)',) \
		$(if $(APPLY),--apply,)"

# ── 7g. По требованию: сверка журнала доставки Telegram (по расписанию — backend_cron) ──
reconcile-telegram-deliveries:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env exec -T backend_v2 \
		python manage.py reconcile_telegram_deliveries \
		$(if $(LIMIT),--limit=$(LIMIT),) \
		$(if $(MAX_SECONDS),--max-seconds=$(MAX_SECONDS),)"

# ── 8. Откат production ──────────────────────────────────────────────────────
# Код + образы предыдущего деплоя (rollback.sh). ALLOW_MIGRATIONS=1 — откатить, даже если
# после точки отката были миграции: база назад не возвращается.
rollback:
	@echo "⚠️  Откат production на предыдущий релиз..."
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		{ test -f rollback.sh || { echo '❌  На сервере ещё нет rollback.sh — он появится после make deploy, а точка отката — при следующем деплое с новым коммитом.' >&2; exit 1; }; } && \
		ALLOW_MIGRATIONS=$(ALLOW_MIGRATIONS) bash rollback.sh"
	@echo "✅  Откат выполнен."

# ── 8a. Применить .env без деплоя ─────────────────────────────────────────────
# Пересоздаёт только backend_v2. Отказывает во время деплоя и если код на сервере новее выпущенного.
portal-apply-env:
	@echo "⚠️  Если настройки изменились, портал будет недоступен несколько секунд."
	ssh $(SERVER) "bash $(REMOTE_DIR)/scripts/apply_env.sh"

# Логины лежат в метках Traefik, а make deploy эти сервисы не пересоздаёт.
postgres-mcp-apply-auth:
	ssh $(SERVER) "cd $(REMOTE_DIR) && \
		docker compose --env-file ./.env up -d --no-deps --no-build postgres-mcp postgres-mcp-tg postgres-mcp-invest"

# ── 9. Локальный docker compose (docker-compose.local.yml) ────────────────
local-up:
	docker compose -f docker-compose.local.yml --env-file .env.local up -d --build

local-down:
	docker compose -f docker-compose.local.yml --env-file .env.local down

local-logs:
	docker compose -f docker-compose.local.yml --env-file .env.local logs -f --tail=200

# ── 10. Локальные тесты Telegram gateway (fake-tg-gateway) ────────────────
test_local:
	@if [ "$$(docker inspect -f '{{.State.Running}}' kolberg_backend_local 2>/dev/null)" != "true" ]; then \
		echo "❌  Backend контейнер не запущен. Сначала: make local-up"; \
		exit 1; \
	fi
	@echo "▶ Запуск комплексных тестов Telegram gateway..."
	@docker exec kolberg_backend_local python manage.py shell -c "exec(open('/app/test_telegram_unified.py').read())"

# ── 11. Помощник владельца (portal-assistant): свой каталог и проект compose, портал не затрагивается ──
ASSISTANT_DIR       := ~/portal-assistant
ASSISTANT_LOGS_TAIL ?= 200
# Команда последнего доставленного выпуска: он есть на сервере, даже если не запустился.
ASSISTANT_RELEASE    = cd $(ASSISTANT_DIR)/releases 2>/dev/null || { echo '❌  Помощник ещё не выпущен.' >&2; exit 1; }; \
	bash \"\$$(ls -1td */ | head -1)portal-assistant/release.sh\"

# Копия кода портала для shell помощника: версия с сервера, только из git и только по списку.
ASSISTANT_CODE_PATHS := backend_v2/apps backend_v2/config backend_v2/cron frontend_v2/src docs Makefile docker-compose.yml \
	':(exclude,glob)**/seed_test_data.py' ':(exclude,glob)**/.env*' ':(exclude)docs/superpowers'
# Готовит $$pack/code.tar; ничего не отправляет.
ASSISTANT_PACK_CODE   = pack=$$(mktemp -d); trap 'rm -rf "$$pack"' EXIT; \
	portal_sha=$$(ssh $(SERVER) "git -C $(REMOTE_DIR) rev-parse HEAD" </dev/null); \
	git cat-file -e "$$portal_sha^{commit}" 2>/dev/null || git fetch --quiet origin || true; \
	if ! git cat-file -e "$$portal_sha^{commit}" 2>/dev/null; then \
		echo "❌  Версии портала с сервера нет в этом репозитории: '$$portal_sha'. Ничего не отправлено." >&2; \
		exit 1; \
	fi; \
	echo "Копия кода портала $$portal_sha"; \
	printf '%s\n' "$$portal_sha" >"$$pack/GIT_SHA"; \
	git log -200 --date=short --format='%h %ad %s' "$$portal_sha" >"$$pack/GIT_LOG"; \
	git archive --add-file="$$pack/GIT_SHA" --add-file="$$pack/GIT_LOG" -o "$$pack/code.tar" "$$portal_sha" -- $(ASSISTANT_CODE_PATHS)

assistant-deploy:
	git fetch origin main
	@set -e; $(ASSISTANT_PACK_CODE); \
	sha=$$(git rev-parse origin/main); \
	echo "Выпуск помощника $$sha"; \
	git archive "$$sha" portal-assistant | \
		ssh $(SERVER) "mkdir -p $(ASSISTANT_DIR)/releases/$$sha && tar -x -C $(ASSISTANT_DIR)/releases/$$sha"; \
	ssh $(SERVER) "bash $(ASSISTANT_DIR)/releases/$$sha/portal-assistant/release.sh deploy $$sha" <"$$pack/code.tar"

assistant-refresh-code:
	@set -e; $(ASSISTANT_PACK_CODE); \
	ssh $(SERVER) "$(ASSISTANT_RELEASE) refresh-code" <"$$pack/code.tar"

assistant-logs:
	@ssh $(SERVER) "$(ASSISTANT_RELEASE) logs $(ASSISTANT_LOGS_TAIL)"

assistant-status:
	@ssh $(SERVER) "$(ASSISTANT_RELEASE) status"

assistant-stop:
	ssh $(SERVER) "$(ASSISTANT_RELEASE) stop"

assistant-rollback:
	ssh $(SERVER) "$(ASSISTANT_RELEASE) rollback"

assistant-check:
	@ssh $(SERVER) "$(ASSISTANT_RELEASE) check"

ASSISTANT_JOURNAL_DIR := docs/superpowers/assistant
ASSISTANT_MEMORY_FILES := CLAUDE.md $(ASSISTANT_JOURNAL_DIR)/journal.md docs/superpowers/specs/2026-12-14-reconciliation-agent-findings.md

# COPYFILE_DISABLE и ustar: без файлов «._*» и атрибутов macOS, помощник посторонние файлы не принимает.
assistant-memory-import:
	@set -- $(ASSISTANT_MEMORY_FILES); \
	for file in $(ASSISTANT_JOURNAL_DIR)/digests/[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].md; do \
		[ ! -e "$$file" ] || set -- "$$@" "$$file"; \
	done; \
	for file in "$$@"; do \
		if [ ! -f "$$file" ] || [ ! -r "$$file" ]; then \
			echo "❌  Нет файла $$file. Команда запускается из основной папки проекта, где лежит журнал." >&2; \
			exit 1; \
		fi; \
	done; \
	echo "Переношу файлов: $$#"; \
	COPYFILE_DISABLE=1 tar --format=ustar -cf - "$$@" | ssh $(SERVER) "$(ASSISTANT_RELEASE) memory-import"

# Сначала архив целиком, потом папка: при ошибке связи пустая папка не остаётся.
assistant-memory-export:
	@set -e; \
	if [ ! -d "$(ASSISTANT_JOURNAL_DIR)" ]; then \
		echo "❌  Нет папки $(ASSISTANT_JOURNAL_DIR). Команда запускается из основной папки проекта." >&2; \
		exit 1; \
	fi; \
	archive=$$(mktemp); trap 'rm -f "$$archive"' EXIT; \
	ssh $(SERVER) "$(ASSISTANT_RELEASE) memory-export" >"$$archive"; \
	tar -tf "$$archive" >/dev/null; \
	target="$(ASSISTANT_JOURNAL_DIR)/export-$$(date +%Y-%m-%d-%H%M%S)"; \
	mkdir "$$target"; \
	tar -xf "$$archive" -C "$$target"; \
	echo "✅  Память помощника выгружена в $$target"
