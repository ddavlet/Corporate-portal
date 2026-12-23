# Kolberg v2: структура приложения и взаимодействия

Справочник по стеку, мультитенантности, Django-приложениям/модулям `backend_v2`, их API и связям с `frontend_v2` (маршруты, интеграции n8n/Telegram).

## Назначение продукта

**Kolberg v2** — мультитенантный корпоративный портал: заявки на оплату с многошаговым согласованием, финансовые модули (касса, банк, корпоративная карта, начисления ЗП), справочники (поставщики, кошельки/кассы), заметки. Данные из внешних систем (в т.ч. **n8n**) импортируются через отдельный интеграционный API. Согласование через **Telegram** идёт через webhook-мост.

---

## Технологический стек

| Слой | Технологии |
|------|------------|
| Backend | Django, **Django REST Framework**, **simplejwt** (JWT), PostgreSQL |
| Frontend | React 18, **Vite**, **Ant Design** 5, **@ant-design/pro-layout**, react-router-dom 6 |
| Статика SPA | `frontend_v2` собирается с `base: '/app/'` ([vite.config.ts](../frontend_v2/vite.config.ts)) |

Аутентификация портала: **Bearer JWT** в `Authorization`; клиент хранит пару access/refresh в `localStorage` (портал) или `sessionStorage` (ветка `/tg/*`) и при 401 один раз обновляет access через `/api/auth/token/refresh/` ([api.ts](../frontend_v2/src/lib/api.ts)).

---

## Мультитенантность

- **Идентификация тенанта**: поддомен в `Host`, сопоставление с `BASE_DOMAIN` из окружения ([middleware.py](../backend_v2/apps/tenants/middleware.py)).
- **`request.tenant`**: прикрепляется middleware; без валидного поддомена/тенанта обычные запросы получают **404** «Unknown tenant».
- **Общий адрес** (`PORTAL_SHARED_HOST`, по умолчанию пусто — режим выключен, поведение прежнее): [SharedHostTenantMiddleware](../backend_v2/apps/tenants/middleware.py) берёт компанию из заголовка `X-Tenant` (slug), `SharedHostPortalJWTAuthentication` проверяет членство пользователя (**403** `tenant_forbidden`; `tenant_required` без заголовка). Бестенантные пути: `/api/auth/`, `GET /api/me/companies/` (компании пользователя со счётчиками), `GET /api/notifications/action-items/all/` (сводка), `GET /api/portal/config/`; на них `X-Tenant` игнорируется. OTP на общем хосте — без выбора компании. Slug общего хоста (например `app`) зарезервирован, проверка при старте — `tenants.W001` ([shared_host.py](../backend_v2/apps/tenants/shared_host.py)). Для n8n-путей на общем хосте тенант по `Host` не ищется (404 «Unknown tenant.»).
  - Traefik: роутеры общего хоста (`Host(${PORTAL_SHARED_HOST_ROUTER:-app.kolberg.uz})`) заданы в `docker-compose.yml`: frontend `/app` и `/` (редирект на `/app` только для `*.kolberg.uz`), backend `/api` (кроме `/api/n8n/`, `/api/${N8N_INTEGRATION_URL_PATH}/`, `/api/messaging-gateway/`, `/api/admin/`), `/static`, чаты и bot-setup. n8n, `/mcp` и webhook gateway на этом хосте не роутятся; не добавлять хост в `TRAEFIK_*_HOST_RULE` и `N8N_RULE`. Нужны DNS на сервер и обе переменные (`PORTAL_SHARED_HOST`, `PORTAL_SHARED_HOST_ROUTER`) в серверном `.env`.
  - Frontend: режим берётся из `GET /api/portal/config/` (кэшируется; в `/tg/` запроса нет) и включается, когда `shared_host` совпадает с `location.hostname`. В общем режиме `X-Tenant` ставится на same-origin `/api/` запросы, компания хранится на уровне вкладки (`sessionStorage`; по умолчанию — `localStorage`), в шапке переключатель компаний со счётчиками дел, глубокие ссылки `?company=<subdomain>`; без членств — экран «Нет доступных компаний», при `tenant_forbidden`/`tenant_required` вкладка перечитывает список компаний. Вход — пароль и OTP; уведомления собираются по всем компаниям; файлы заявок открываются через `apiFetch` ([portalMode.ts](../frontend_v2/src/lib/portalMode.ts), [companyContext.ts](../frontend_v2/src/lib/companyContext.ts), [company.tsx](../frontend_v2/src/ui/company.tsx)).
- **Особый случай n8n**: для путей под `/api/<n8n_prefix>/` сначала срабатывает [N8nIntegrationTenantMiddleware](../backend_v2/apps/modules/n8n_integration/middleware.py) (те же правила Host/subdomain, но ответы **400/404 JSON**, а не общий 404 портала).

Модели тенанта и доступа: [models.py](../backend_v2/apps/tenants/models.py) — `Tenant`, `TenantMembership`, `TenantModuleConfig` (вкл/выкл модуль у тенанта), `TenantUserRole` (роли и `step` для согласований), `TenantIntegrationConfig` (секреты и URL интеграций, шаблоны Telegram).

---

## Включение модулей и роли

- **Каталог модулей** для UI и админки: [apps/modules/registry.py](../backend_v2/apps/modules/registry.py) — статический список `{ module_key, display_name }`.
- **Эффективный доступ** к API модуля: `TenantModuleConfig.is_enabled` **и** роль пользователя в `ROLE_MODULE_ACCESS` ([permissions.py](../backend_v2/apps/tenants/permissions.py)), плюс активное `TenantMembership`.
- Эндпоинт **`GET /api/modules/`** ([views.py](../backend_v2/apps/tenants/views.py)) отдаёт для каждого модуля флаги `tenant_enabled`, `user_allowed`, `effective_enabled` — так строится [DashboardPage](../frontend_v2/src/ui/DashboardPage.tsx).
- Настройка включения модулей (только tenant admin): **`PUT /api/tenant-module-config/`** с `IsTenantAdmin`.
- Роль **`director`** объявлена в `TenantUserRole`, но **не привязана** ни к одному ключу в `ROLE_MODULE_ACCESS` — на уровне модульных прав фактически не даёт доступа, пока не расширят матрицу.

Ключи `module_key` (связь бекенд ↔ матрица прав ↔ фронт при необходимости):

- `requests`, `vendors`, `cash`, `bank`, `corporate_card`, `notes`, `n8n_integration`, `telegram_approvals`, `payroll`, `wallets`

**Обратная связь** (`apps.modules.feedback`) с портала удалена: API и UI нет. Приложение осталось в `INSTALLED_APPS` только ради модели `PortalFeedback` (исторические обращения, просмотр в админке).

---

## Карта HTTP API (корень [config/urls.py](../backend_v2/config/urls.py))

| Префикс | Назначение |
|---------|------------|
| `/api/admin/` | Django admin |
| `/api/auth/token/`, `.../refresh/` | JWT |
| `/api/auth/otp/request`, `/api/auth/otp/verify` | OTP (Telegram и др.) |
| `/api/auth/telegram/webapp/` | вход из Telegram WebApp |
| `/api/auth/password/change/` | смена пароля |
| `/api/files/gateway/`, `.../download/` | шлюз/скачивание файлов к заявкам |
| `/api/modules/`, `/api/tenant-module-config/`, `/api/tenant-integration-config/` | каталог модулей, конфиг тенанта |
| `/api/requests/` | заявки, формы, согласования, авто-заявки |
| `/api/vendors/` | справочник поставщиков |
| `/api/cash/`, `/api/bank/`, `/api/corporate-card/` | движения по каналам |
| `/api/notes/` | заметки к сущностям |
| `/api/payroll/` | документы/строки ЗП |
| `/api/wallets/` | кассы (cash registers) и кошельки |
| `/api/notifications/action-items/` | GET: что ждёт действия текущего пользователя (заявки и инвестиции) |
| `/api/telegram-approvals/webhook/` | callback от Telegram (без JWT, проверка интеграционного токена) |
| `/api/<n8n_prefix>/` | upsert из n8n (дублирование префикса при кастомном пути — см. settings) |

Переменные окружения (фрагмент): [settings.py](../backend_v2/config/settings.py) — `BASE_DOMAIN`, `N8N_INTEGRATION_*`, webhook Telegram bridge. Токен file gateway — только в `TenantIntegrationConfig.requests_file_gateway_token`.

Тесты и боевой tg-gateway: при `manage.py test` (`RUNNING_TESTS`) `settings.py` обнуляет `MESSAGING_GATEWAY_SEND_URL` и `MESSAGING_GATEWAY_ADMIN_URL` и ставит guard ([gateway_test_guard.py](../backend_v2/config/gateway_test_guard.py)): запрос через `requests` к хостам `tg_gateway`, `tg-gateway` и хостам исходных URL падает с `RealGatewayCallInTests` (подкласс `requests.ConnectionError`). Guard не закрывает `httpx` и `urllib`. System check `telegram_approvals.W001` под тестами не выдаётся. Код OTP генерируется через `secrets.randbelow` ([otp.py](../backend_v2/apps/accounts/otp.py)).

Подробный контракт n8n: [n8n_integration.md](../backend_v2/n8n_integration.md).

---

## Backend: приложения и доменные модели

### `apps.accounts`

- Кастомный пользователь **`User`** (`AUTH_USER_MODEL`): `full_name`, `telegram_chat_id`, `telegram_from_id` ([models.py](../backend_v2/apps/accounts/models.py)).
- **`OtpChallenge`** — одноразовые коды для входа.

### `apps.tenants`

- Уже описаны tenant, членство, роли, интеграции.
- **`Tenant.telegram_bot_token_enc`** — шифрование на стороне модели (OTP/Telegram).

### `apps.modules.requests` (ядро портала)

- **`Request`**: заявка (сумма, валюта, тип оплаты, срочность, статусы от DRAFT до PAYED/REJECTED, связь с `Vendor`, поля для привязки к расходу `expense_id`, дата биллинга) ([models.py](../backend_v2/apps/modules/requests/models.py)).
- **`Approval`**: шаг согласования (serial/payment), решение pending/approved/rejected, связь с Telegram (`message_id`, `approver_tg_id`, `approver_tg_from_id`).
- Конфигурация формы: `RequestFormConfig` и связанные сущности (типы оплаты, заявители, поставщики, назначения платежа, **категории** `RequestCategory`).
- Конфигурация согласования: `RequestApprovalConfig`, шаги и назначенные согласующие; интеграционные поля для Telegram/n8n (см. миграции и `integration_settings` модуля).
- **Автозаявки**: `AutoRequestTemplate` + логика в `auto_requests.py`, bootstrap согласований в `approval_bootstrap.py`, переходы статусов в `approval_workflow.py`.
- **ViewSet** и отдельные views: [urls.py](../backend_v2/apps/modules/requests/urls.py) — CRUD заявок, конфиги, `approvals/resend`, файлы, опции формы.
- Связь с Telegram: вызовы из [views.py](../backend_v2/apps/modules/requests/views.py) в `telegram_approvals.services` (отправка/редактирование сообщений, resend).

### `apps.modules.vendors`

- **`Vendor`**: kind `cash` / `transfer`, ИНН и уникальность по правилам для transfer ([models.py](../backend_v2/apps/modules/vendors/models.py)).

### `apps.modules.wallets`

- **`CashRegister`**: одна запись на пару (tenant, currency); **`BankAccount`**: синтетический якорь «один банковский кошелёк на тенанта»; **`CorporateCardAccount`**: на (tenant, currency); **`Wallet`**: тип cash/bank/corporate_card, opening balance, строгие FK-ограничения ([models.py](../backend_v2/apps/modules/wallets/models.py)).
- **Разрешения**: чтение шире, запись финансовых полей — admin/accountant (`HasWalletsFinancialWriteAccess` в связке с `HasEffectiveModuleAccess`).

### `apps.modules.cashier`

- **`CashExpense`** (external_id + год уникальны в тенанте), **`CashRevenue`** — привязка к **`Wallet`** и опционально `Vendor`.

### `apps.modules.bank_expenses`

- **`BankExpense`** / **`BankRevenue`** — строки выписки, контрагент, суммы, **`Wallet`**.
- **Классификатор расходов банка**: [bank_expense_classifier.py](../backend_v2/apps/modules/requests/bank_expense_classifier.py) по первым 5 цифрам счёта получателя (`vendor.account_number`) относит строку к `bank_fee` (16401, 16413, 452xx), `own_transfer` (22613, 29896, 20208 своей компании) или `request_required`; первые два заявки не требуют, у третьего правила тенанта не применяются. Класс отдаёт API банка полем `expense_class`; комиссии без оплаченной заявки попадают в P&L строкой «Комиссии банка» ([bank_fee_scope.py](../backend_v2/apps/modules/reports/bank_fee_scope.py)). Сверка: `make bank-expense-classes-report TENANT=.. [DATE_FROM=..]` (только чтение). Подробности: `docs/superpowers/specs/2026-12-02-bank-expense-counterparty-classifier-design.md`.

### `apps.modules.corporate_card`

- **`CardExpense`**, **`CardRevenue`** (в т.ч. `bank_expense_id` как soft link), **`Wallet`**.
- **`CardExpenseAutoRequestConfig`** — настройка автозаявок по карте (миграция `0009`; включение, назначение платежа, контрагент, условие «содержит» по описанию). Настройка: `GET`/`PATCH /api/corporate-card/auto-request-configs/<wallet_id>/` (только админ тенанта, модуль `corporate_card` включён); UI — кнопка «Автозаявки» во вкладке «Корпоративная карта» настроек касс и счетов ([CardAutoRequestSettingsModal](../frontend_v2/src/ui/settings/CardAutoRequestSettingsModal.tsx)).
- **Автозаявки по расходам карт**: [card_expense_auto_requests.py](../backend_v2/apps/modules/requests/card_expense_auto_requests.py) создаёт оплаченную заявку «Платежная карта» под расход, не связанный ни с одной заявкой; [card_expense_pending_request_close.py](../backend_v2/apps/modules/requests/card_expense_pending_request_close.py) вместо новой закрывает подходящую согласованную заявку (та же сумма и валюта, окно −30/+3 дня). Хук запускается через `transaction.on_commit` после сверки в n8n-эндпоинтах `card-expense` (upsert и batch; импорт Капиталбанка идёт через batch); ошибки пишутся в лог, ответ не меняется. Расходы, пропущенные хуком, добирает `make backfill-card-expense-auto-requests TENANT=.. [ALL_TENANTS=1] [DATE_FROM=.. DATE_TO=..] [APPLY=1]` (без `APPLY=1` — dry-run). **Уведомление и проверка**: пользователям из поля «Кого уведомлять в Telegram» настройки карты (`CardExpenseAutoRequestConfig.notify_users`, миграция `corporate_card/0010`) после создания автозаявки хуком приходит личное сообщение ([card_expense_auto_request_notify.py](../backend_v2/apps/modules/requests/card_expense_auto_request_notify.py), записи `CardAutoRequestNotification`, миграция `requests/0068`); команда backfill не уведомляет. Кнопка «Проверить заявку» открывает Mini App по Direct Link `portal?startapp=autoreq_<id>` → экран [TgCardAutoRequestReviewPage](../frontend_v2/src/ui/tg/TgCardAutoRequestReviewPage.tsx): смена назначения платежа (поставщик только показывается), комментарий, «Всё верно» (`GET`/`POST /api/requests/<id>/card-auto-review/`, только получатели уведомления и админ тенанта, модуль `corporate_card` включён; [card_expense_auto_review.py](../backend_v2/apps/modules/requests/card_expense_auto_review.py)). Вложения: `POST /api/requests/<id>/card-auto-review/attachments/` (multipart `file`) и `DELETE …/attachments/<attachment_id>/` ([card_expense_auto_review_attachments.py](../backend_v2/apps/modules/requests/card_expense_auto_review_attachments.py)) — отдельный путь, потому что портальная загрузка закрыта для PAYED-заявок; те же лимиты и хранилище, что у `file-upload`, только пока заявка PAYED; удалить можно свой файл (админ — любой); добавление и удаление пишутся комментарием. После сохранения сообщения обновляются строкой «Проверено: <кто>» и счётчиком «Вложения: N».

### `apps.modules.payroll`

- **`PayrollDocument`** (уникальный `doc_id` в тенанте), **`PayrollLine`**.
- Константа категории зарплаты для связи с заявками: [constants.py](../backend_v2/apps/modules/payroll/constants.py).
- **Выплаты на карты из транзитного счёта Капиталбанка (23106)**: модели `PayrollCardSettings` (учёт включается по тенанту полем `card_start_period`; `auto_close_enabled` по умолчанию выключен), `PayrollCardBatch` (ведомость), `PayrollCardPayout` (строка выплаты), `BankPayrollEmployee` / `BankPayrollEmployeeAccount` (справочник сотрудников банка и привязка к сотрудникам портала), `PayrollExpectedCard` (ожидаемая карта) ([models.py](../backend_v2/apps/modules/payroll/models.py), миграция `0008_card_payouts`). Логика: [card_sync.py](../backend_v2/apps/modules/payroll/card_sync.py) (выписка 23106, группировка в ведомости, тенант, алерт владельцу), [card_payouts.py](../backend_v2/apps/modules/payroll/card_payouts.py) (отнесение к начислениям вида salary с согласованной заявкой, ожидаемая карта, экран разбора), [card_balance.py](../backend_v2/apps/modules/payroll/card_balance.py) (остатки и переплата; карта уменьшает лимит кассы в [payouts.py](../backend_v2/apps/modules/payroll/payouts.py)). Загрузка: команда `sync_payroll_card_payouts` (cron: по будням каждый час 08:15–19:15 и полный прогон в 07:30; окно обмена с банком пн–пт 07:00–20:00; вручную `make sync-payroll-card`). Клиент банка: методы `GetWorkers1C`, `GetZP1C` в [kapitalbank/client.py](../backend_v2/apps/modules/kapitalbank/client.py), паспорт, ИНН и дата рождения не сохраняются. Таблицы с ПДн скрыты от роли postgres-mcp (см. [POSTGRES_MCP.md](POSTGRES_MCP.md)).
- API разбора (роль payroll): `GET /api/payroll/card-payouts/attention/`, `POST /api/payroll/bank-employee-links/`, `POST /api/payroll/card-payouts/<id>/assign/`, `PUT /api/payroll/documents/<pk>/expected-card/`.

### `apps.modules.notes`

- **`Note`**: получатель, `target_type` (request/cash/bank), `target_id`, статус доставки.

### `apps.modules.n8n_integration`

- **Аутентификация**: для upsert/read и справочников — только `X-N8N-Integration-Token` (tenant config или env), без JWT ([authentication.py](../backend_v2/apps/modules/n8n_integration/authentication.py)).
- **GET** `wallet-balances/` — остатки кошельков по каналам (как `/api/cash|bank|corporate-card/balances/`).
- **POST upsert** по целочисленному `id` для: vendors, cash/bank/corporate expenses & revenues, notes, payroll lines ([urls.py](../backend_v2/apps/modules/n8n_integration/urls.py)).
- **POST** `requests/` и `requests/batch/`: создаётся только черновик, `status` и `payed_at` через этот endpoint не меняются. Содержимое можно править, пока заявка в `DRAFT`, по ней нет строк согласования и она не создана по начислению ЗП; дальше принимаются только значения, которые уже хранятся (сервер нормализует `expense_id` и подставляет `vendor` из справочника, поэтому повторять надо значения из ответа), а у `PAYED` без привязанного или с удалённым расходом ещё `expense_id` и `expense_year/month/day`. Иначе 400, пакет откатывается целиком. Привязка к расходу при правке не сбрасывается, если не изменились данные, по которым она найдена. На согласование черновик отправляют из портала; неотправленный через 10 дней помечается удалённым (`purge_expired_draft_requests`).
- **POST** `cash-withdrawals/intercompany-receipts/` `{"request_id", "wallet_id"}` — вызывается на поддомене компании-получателя (например, УК группы) по оплаченной заявке другой компании («Передача в УК»): создаёт ожидание поступления наличных `CashWithdrawalReceipt` в наличную кассу `wallet_id` этого тенанта (карточка «Деньги получены», напоминания, при подтверждении — приход в кассу). Сумма и валюта берутся из заявки. Ответ: 201 — создано, 200 — уже есть с той же кассой, 409 — по заявке уже есть ожидание в другую кассу или компанию, 400 — отказ (не включено ожидание поступлений, заявка не PAYED или из этого же тенанта, касса не наличная или чужая, валюта не совпадает). Логика — `create_intercompany_receipt` в [cash_withdrawals/services.py](../backend_v2/apps/modules/cash_withdrawals/services.py).

### `apps.modules.telegram_approvals`

- **Webhook** `POST .../webhook/`: без аутентификации (токен не проверяется, доступ ограничен внутренней сетью, см. [SECURITY_ISSUES.md](SECURITY_ISSUES.md)), разбор `callback_query`, валидация chat/from/message vs `Approval`, затем `confirm_approval_by_id` ([views.py](../backend_v2/apps/modules/telegram_approvals/views.py)). Порядок блокировок как у binder'ов: заявка, затем согласование; привязка карточки перечитывается под блокировкой, кнопки после 409 снимаются вне транзакции.
- Сервисный слой: диспатч в n8n (bridge URL из tenant/env), шаблоны сообщений из `TenantIntegrationConfig` / request integration settings.
- Идемпотентная отправка (этап E1): `TelegramDispatcher.deliver()` шлёт в gateway `idempotency_key` (ключи строит [delivery_keys.py](../backend_v2/apps/modules/telegram_approvals/delivery_keys.py), ключ обязан начинаться с `t<tenant_id>:`), таймаут `(MESSAGING_GATEWAY_CONNECT_TIMEOUT_SECONDS, MESSAGING_GATEWAY_TIMEOUT_SECONDS)` = (3, 12), один повтор с тем же ключом только если запрос гарантированно не ушёл. Ответ 202 (`queued`) пишет строку журнала `TelegramDelivery` (таблица `telegram_deliveries`, миграция 0007, в админке только чтение); повтор уже доставленного ключа возвращает существующий `TelegramMessage`; при переходе в `delivered` поле `payload` очищается. Флага нет, это штатный путь; существующие `send`/`edit`/`deactivate`/`delete`/`resend` не изменены. С `binder` метод `deliver()` сам не связывает сообщение с `link`: это делает binder (сразу у вызывающего при 200 или в сверке). Не вызывать внутри `transaction.atomic()`.
- Карточки заявок (этап E2): `route_request_approvals` не шлёт карточки внутри своей транзакции, а регистрирует `schedule_pending_approvals_dispatch` (`transaction.on_commit`, при откате ничего не уходит). После коммита `dispatch_pending_approvals` работает в три фазы: короткая транзакция с `select_for_update` выбирает карточки шага и рендерит текст; `deliver()` вне транзакции с ключом `t{tenant}:req-approval:{approval}:to:{recipient}:g{gen}` (`gen` — число строк журнала этого ключа в статусе `resolved`); при 200 `bind_approval_card` ([binders.py](../backend_v2/apps/modules/telegram_approvals/binders.py)) связывает карточку. Карточку с журналом `failed_permanent` по текущему ключу и `queued`/`failed_temporary` до `next_check_at` не шлют. Шаг-уведомление (notification) подтверждается binder'ом только после доставки карточки, затем после коммита снова вызывается `route_request_approvals` и уходит следующий шаг; при 202 шаг ждёт сверки. Опоздавшую карточку (согласование уже решено, у него другая карточка, заявка отклонена или оплачена) binder не связывает, а снимает с неё кнопки. Ручная переотправка `resend_approval_card` (портал, MCP) считает попытку под блокировкой, шлёт вне транзакции с ключом `…:tm:{tm_pk}:resend:{n}`, `bind_resend_card` переводит согласование на новый `TelegramMessage` (счётчик переотправок переносится, пауза 10 с начинается с попытки).
- Сверка журнала: `reconcile_telegram_deliveries` (cron `*/5`, flock, `--limit 200`, `--max-seconds 120`, [delivery_reconcile.py](../backend_v2/apps/modules/telegram_approvals/delivery_reconcile.py)) повторяет строки `queued`/`failed_temporary` с наступившим `next_check_at` тем же ключом и сохранённым `payload`, токен берётся из тенанта заново. 200 → `TelegramMessage`, binder, `delivered`; 202 → через 5 мин; 502 → `failed_permanent` (с префиксом `ambiguous:`, если сообщение могло дойти); недоступность → пауза от 5 мин с удвоением до 1 ч. В лог — строка `reconcile_deliveries checked=… delivered=… queued=… failed_permanent=… errors=… seconds=…`; вне расписания — `make reconcile-telegram-deliveries`.
- Автодосылка: `auto_redispatch_approval_cards` (cron `*/5`, flock, 50 заявок, 240 с) досылает карточки заявок старше 2 минут и не старше 30 дней через `redispatch_request` с системным комментарием; заявки, где все карточки ждут в журнале, пропускаются без HTTP. Постоянный отказ досылает только админ: `redispatch_unsent_approval_cards --apply --retry-failed` с `--tenant` или `--request-id` переводит строку в `resolved`, и уходит новое поколение ключа (при `ambiguous` команда предупреждает о возможном дубле).
- Алерт о недоставленном: `alert_undelivered_telegram` (cron в 7 минут каждого часа, flock, [delivery_alerts.py](../backend_v2/apps/modules/telegram_approvals/delivery_alerts.py), `--dry-run` печатает текст и ничего не пишет). Находит строки журнала `failed_permanent`, `queued`/`failed_temporary` старше 8 дней и карточки согласования текущего шага, которые больше суток не отправлены и не оставили строки в журнале (шлюз не настроен, согласующий отключён). Для последних создаёт строку-отметку `undelivered-card` с собственным ключом `t{tenant}:undelivered-card:{kind}:{approval}`: автодосылке, `--retry-failed` и кнопке переотправки она не мешает. Одно сообщение на компанию за запуск через её же бота на `TG_GATEWAY_OWNER_TELEGRAM_IDS` (переменная есть только у `backend_cron`): карточки списком (до 20), остальное числом по видам. О каждой строке сообщается один раз (`alerted_at`; `retry_failed_invest_cards` сбрасывает отметку у строки, которую открывает заново, и повторный отказ снова даёт алерт); если отказали все получатели, алерт повторяется, но отказавшему получателю — не чаще раза в сутки; без получателей и при пустом или испорченном токене бота компании — только лог (во втором случае строки остаются неотмеченными). Решённые согласования, подтверждённые вручную выплаты и вложения и карточки, дошедшие позже, отмечаются молча. Отключённые компании не проверяются. **Ограничения:** алерт, который шлюз принял (202), а Telegram потом отклонил, не повторяется; если согласование с молча отмеченной строкой админ вернул в ожидание, о прежнем отказе алерта не будет, карточку досылает `--retry-failed`.
- Остальные модули (этап E3) шлют через `deliver()` и решают по свойствам `DeliveryOutcome`. **Принято** (`accepted`) = `sent`, `queued`, `failed_temporary`, `unknown`: повтор с новым ключом запрещён, сообщение довезёт сверка, запись модуля остаётся в ожидании (`PENDING` с пометкой «В очереди Telegram-шлюза»), отметки «уже уведомили» сохраняются. **Отказ** = `failed_permanent`, `skipped`, исключение до отправки: прежнее поведение отказа (`FAILED`, освобождение слота, ошибка пользователю). `sent` без `message_id` и без строки журнала (`sent_unbound`) — отправлено, но связывать нечего: повторно не слать. `nonce` в ключе означает «каждый вызов — новое событие».

  | Отправитель | Ключ (после `t{tenant}:`) | Binder |
  |---|---|---|
  | Карточки выплат / вложений | `invret-approval:{approval}:to:{recipient}:g{gen}` / `projinv-approval:…`; переотправка `…:{approval}:tm:{tm_pk}:resend:{n}` | `investments/telegram_binders.py` |
  | Касса, пополнение карты | `cashdesk-msg:{pk}`, `card-topup:{pk}` | `cash_desk/messaging.py`, `card_topup.py` |
  | Автозаявки по картам | `card-auto-req:{pk}` | `requests/card_expense_auto_request_notify.py` |
  | Выемки | `cash-wd-card:{receipt}:to:{recipient}:{initial или admin-nonce}`; `cash-wd-alert:…:{nonce}`, `cash-wd-reply:{nonce}` | `cash_withdrawals/telegram_binders.py` |
  | Капиталбанк | `kb-alert:{SyncEvent.pk}` при `dedup_key`, иначе `kb-alert:{nonce}` | нет |
  | Задачи | `task:{pk}:new`, `task:{pk}:remind:{nonce}` | нет (`link=task`) |
  | Напоминания о выплатах | `invest-payout-log:{log.pk}` | нет |
  | Отчёт инвесторам | `invest-report:{tenant}:{date}[:g{n}]`, `n` — число неудач за день; ручной и тестовый — nonce | `investments/investor_report_jobs.py` |
  | Заметки, черновики | `note:{pk}:to:{chat}`, `draft:{request}:{nonce}` | `notes/telegram_binders.py`, `telegram_approvals/binders.py` |
  | ИИ-ассистент | `ai-answer:{nonce}:{part}`, `ai-confirm:{pending.pk}` | `ai_assistant/telegram_binders.py` (подтверждение) |
  | Команды бота | `cmd-reply:{nonce}` | нет |
  | MCP | `mcp-action:{AssistantActionLog.pk}`; при ожидании ответ `status: queued`, повторять нельзя | `mcp_server/assistant_actions.py` |

  Карточки выплат и вложений уходят после коммита `route_*` в те же три фазы, что карточки заявок ([approval_card_flow.py](../backend_v2/apps/modules/investments/approval_card_flow.py)); `auto_redispatch_approval_cards` досылает и их (`--kinds requests,invest_returns,project_investments`, группы обрабатываются по очереди, лимит и время общие). Уже подтверждённые записи (вручную в API или админке) она пропускает и проверяет это ещё раз под блокировкой. Предел 30 дней для инвестиций считается от `created_at` согласования, а все шаги создаются вместе с записью: сбой на втором шаге выплаты старше 30 дней автодосылка не подхватит. Такую карточку отправит кнопка в портале или MCP, а шаг-уведомление (кнопки у него нет) — `auto_redispatch_approval_cards --max-age-days` с большим числом дней. Сверка журнала `confirmed` не проверяет: карточка, ждавшая в журнале в момент ручного подтверждения, дойдёт с рабочими кнопками, и отказ по ней снимет подтверждение, как и у карточки, доставленной раньше.

  Постоянный отказ инвест-карточки досылает админ: `make retry-failed-invest-cards` (`retry_failed_invest_cards`, dry-run по умолчанию). Это единственный путь для шагов-уведомлений: кнопки переотправки у них нет. Если карточка ушла, но её 12 раз не удалось привязать (`ambiguous: binder:`), команда открывает ту же строку журнала, и сверка привязывает сообщение без повторной отправки.

  События n8n («оплачена», «выемка получена», «выплата подтверждена») шлёт недемонный поток: шаг может закрыть cron-команда, и процесс дождётся отправки.

  - Последний шаг-уведомление: binder ставит `confirmed` выплате или вложению в одной транзакции с подтверждением шага. Сбой сигналов подтверждения (приход в кассу, расписание) откатывает и шаг, доставку повторит сверка или автодосылка с тем же ключом.
  - Нажатие раньше сверки: кнопка переотправленной карточки выплаты/вложения и кнопка подтверждения ИИ-ассистента работают, даже если `message_id` ещё не известен. Сообщение привязывается по нажатию проверенного пользователя, пока строка журнала открыта. У карточек заявок этого нет: до сверки нажатие отклоняется.
  - Личная карточка выплаты/вложения не уходит согласующему, который отключён или исключён из компании (WARNING в логе); групповые чаты и шаги-уведомления не проверяются.
  - **Ограничение:** постоянный отказ, пришедший после «принято» (202, затем 502 при сверке), виден в журнале `TelegramDelivery` (`failed_permanent`), в логе и в алерте о недоставленных сообщениях (`alert_undelivered_telegram`). Статусы записей модулей он не меняет: касса, пополнения, автозаявки и заметки остаются `PENDING`, плановый отчёт — `SENT` и повторно не уходит, алерт Капиталбанка с тем же `dedup_key` не повторяется.

### `apps.modules.notifications`

- Модели Web Push: `PushSubscription` (`push_subscriptions`, без tenant, уникальный `endpoint_hash`) и `ActionItemPushState` (`action_item_push_states`, уникальность `(user, tag)`, хранит шаг согласования). `GET /api/notifications/action-items/` (JWT, нужно активное членство в тенанте) отдаёт `{count, items}` без пагинации, по `created_at` по убыванию: pending-шаги согласования, ожидающие текущего пользователя ([services.py](../backend_v2/apps/modules/notifications/services.py), [views.py](../backend_v2/apps/modules/notifications/views.py)).
- Провайдеры: заявки (`requests/services.py`, всегда) и выплаты инвестиций / вложения в проекты (`investments/services.py`). Инвестиционные включаются, только если модуль `investments` включён у тенанта и у пользователя есть доступ к нему (роль admin или investor). Сбой провайдера логируется и пропускается.
- Шаги `notification` в список не попадают; решения по инвестициям принимаются в Telegram, в портале пункт только ведёт на запись (`/investments?tab=...&open=<id>`).

### PWA

- [manifest.webmanifest](../frontend_v2/public/manifest.webmanifest) (scope и start_url `/app/`), иконки в `frontend_v2/public/icons/` (временные), [sw.js](../frontend_v2/public/sw.js) без Cache Storage: только перехват навигации и `skipWaiting`/`clients.claim`. Запросы `/api/*` SW не трогает.
- Vite-плагин ([vite.config.ts](../frontend_v2/vite.config.ts)) дописывает в `dist/sw.js` строку `// kolberg-build: <хеш>`, чтобы после деплоя браузер видел новый воркер. [pwa.ts](../frontend_v2/src/lib/pwa.ts) регистрирует SW (не в Telegram WebApp и не на `/tg/`), проверяет обновление на focus; [PwaUpdateBridge](../frontend_v2/src/ui/PwaUpdateBridge.tsx) перезагружает страницу при смене контроллера.
- nginx ([nginx.conf](../frontend_v2/nginx.conf), `nginx.local.conf`): `sw.js` и `index.html` с `Cache-Control: no-cache`, manifest с типом `application/manifest+json`, неизвестные `/app/*.js` в корне дают 404.
- Установка: `pwa.ts` перехватывает `beforeinstallprompt` (`promptInstall`, `canPromptInstall`), определяет standalone-режим и iOS (`isIosSafari`); [InstallAppPromptWidget](../frontend_v2/src/ui/InstallAppPromptWidget.tsx) показывает баннер «Установить приложение» (на iOS — подсказка «Поделиться → На экран Домой»), закрытие запоминается в localStorage (`kolberg_v2_install_prompt_dismissed`). Баннер встроен в мобильный каркас.
- Клиент: [useActionItems](../frontend_v2/src/lib/useActionItems.ts) опрашивает API раз в 60 с при видимой вкладке (при ошибках бэкофф до 5 мин) и на focus; счётчик показывают бейджи в меню, на колокольчике и на иконке приложения (Badging API, [appBadge.ts](../frontend_v2/src/lib/appBadge.ts)).
- Web Push (`pywebpush`, ключи `VAPID_PUBLIC_KEY` / `VAPID_PRIVATE_KEY` / `VAPID_SUBJECT`; пустые — push выключен, портал работает как раньше):
  - API `/api/notifications/push/`: `vapid-public-key/`, `subscribe/`, `unsubscribe/` ([views.py](../backend_v2/apps/modules/notifications/views.py)). Подписка оформляется только на общем хосте (на поддомене 409 `shared_host_only`), push выключен — 409 `push_disabled`. Endpoint допускается только у известных push-сервисов (allow-list), активных подписок у пользователя не больше 10 (старые отзываются, `reason=limit`); чужую активную подписку можно забрать только при совпадении `p256dh` и `auth`, иначе 409 `endpoint_taken`.
  - Отправка идёт только из cron ([crontab](../backend_v2/cron/crontab)), не в HTTP-запросе: хуки после решения по заявке/выплате/вложению (`approval_events.py`, [signals.py](../backend_v2/apps/modules/notifications/signals.py)) лишь ставят `sync_requested_at`. `sync_action_item_push --requested-only` раз в минуту обрабатывает помеченных, полный проход раз в 5 минут (удалённые заявки, потерянные членства, повтор неудачных отправок); запуски под `flock`.
  - [push_services.py](../backend_v2/apps/modules/notifications/push_services.py): тег уведомления `<subdomain>:<kind>-<id>`, заголовок с названием компании; новый пункт (или новый шаг того же объекта) даёт один push на устройство. При первой подписке пишется базовая линия без отправки. Ответ 404/410 отзывает подписку, прочие сбои логируются без endpoint и отправка повторяется. Сбой сбора пунктов не закрывает состояние. У деактивированного пользователя подписки отзываются.
  - [sw.js](../frontend_v2/public/sw.js) показывает уведомление, закрывает те, которых нет в `active_tags`, ставит бейдж и по клику открывает объект; [PushNotificationsWidget](../frontend_v2/src/ui/PushNotificationsWidget.tsx) на экране уведомлений включает/отключает push (только по клику), при logout подписка отзывается.

### `apps.modules.feedback`

- **`PortalFeedback`**: исторические обращения (kind error/improvement). Кнопка «Обратная связь» и её API удалены; модель и админка оставлены, чтобы не терять данные.

---

## Потоки взаимодействия (схемы)

```mermaid
flowchart LR
  subgraph client [Clients]
    Browser[Browser SPA /app]
    TgWeb[Telegram WebApp /tg]
    N8n[n8n workflows]
    TgBridge[Telegram bridge]
  end
  subgraph django [Django backend_v2]
    MW[Tenant middleware]
    API[DRF JWT APIs]
    N8nAPI[n8n_integration POST upsert]
    TgWH[telegram_approvals webhook]
  end
  Browser --> MW
  TgWeb --> MW
  MW --> API
  N8n --> N8nAPI
  TgBridge --> TgWH
  API --> PG[(PostgreSQL)]
  N8nAPI --> PG
  TgWH --> PG
```

```mermaid
sequenceDiagram
  participant User
  participant Portal
  participant API
  participant N8n
  participant Telegram
  User->>Portal: создать/отправить заявку
  Portal->>API: JWT /api/requests/
  API->>API: approval_bootstrap / workflow
  API->>N8n: dispatch approval message
  N8n->>Telegram: сообщение с кнопками
  Telegram->>API: callback webhook
  API->>API: confirm_approval_by_id
```

---

## Frontend: маршруты и страницы

Корневой роутер: [App.tsx](../frontend_v2/src/routes/App.tsx).

- **`/login`** — вход (JWT).
- Защищённая зона **`/`** с [AppShell](../frontend_v2/src/ui/AppShell.tsx): меню Панель, Заявки, Касса, Банк, Корп. карта, Начисления ЗП, Настройки (иконки Ant Design).
- **Мобильный каркас** (ширина экрана меньше 768 px или сенсорное устройство без мыши с короткой стороной меньше 768 px, [useIsPhone](../frontend_v2/src/lib/useIsPhone.ts)): `AppShell` вместо ProLayout рендерит [MobileAppShell](../frontend_v2/src/ui/MobileAppShell.tsx): шапка с бургером или «Назад», Drawer с меню ([mobileMenu.ts](../frontend_v2/src/ui/mobileMenu.ts); без «Настроек» и «Админки»), переключатель компаний, колокольчик. Заголовок и действия страница задаёт через `useMobileHeader` ([mobileShell.ts](../frontend_v2/src/ui/mobileShell.ts)). Тема и классы `m-*` — `mobileTheme.ts`, `styles.css`; общие компоненты `MobileSheet`, `MobilePickerSheet`, `MobileStateWidget`, `MobileCardFeedWidget`. Десктопные маршруты закрыты заглушкой «Раздел доступен на компьютере» ([DesktopOnlyRoute](../frontend_v2/src/ui/DesktopOnlyRoute.tsx), [DesktopOnlyPage](../frontend_v2/src/ui/DesktopOnlyPage.tsx)); `/` на телефоне ведёт через [HomeRoute](../frontend_v2/src/ui/HomeRoute.tsx) на `/requests?tab=waiting` (или `/notifications`, если модуля заявок нет), на десктопе — на дашборд. `/requests` открывает [RequestsRoute](../frontend_v2/src/ui/requests/RequestsRoute.tsx): на телефоне — мобильную ленту [RequestsMobilePage](../frontend_v2/src/ui/requests/RequestsMobilePage.tsx), на десктопе прежний `RequestsPage`. Вкладки ленты: «Ждут меня» (action-items только текущей компании и строка «В других компаниях ещё N»), «Все», «Мои» (только при известном user_id), «Черновики»; последние три — cursor-лента. Карточка — [RequestMobileCardWidget](../frontend_v2/src/ui/requests/RequestMobileCardWidget.tsx), фильтры — bottom sheet [RequestsFilterSheet](../frontend_v2/src/ui/requests/RequestsFilterSheet.tsx) и чипы применённых фильтров; вкладка, фильтры, страницы и прокрутка восстанавливаются после «Назад». Русские подписи статусов — [requestStatusLabels.ts](../frontend_v2/src/lib/requestStatusLabels.ts). `/requests/new` открывает [RequestCreateRoute](../frontend_v2/src/ui/requests/RequestCreateRoute.tsx): на телефоне — полноэкранный мастер [RequestCreateMobilePage](../frontend_v2/src/ui/requests/RequestCreateMobilePage.tsx) (шаги, шаг «Заявитель» только для админа или директора, ошибки под полями, закреплённые «Далее» и «Создать заявку», поставщик, договор и заявитель — на экранах поиска, «Новый поставщик» и «Новый договор» — нижние листы [NewVendorSheet](../frontend_v2/src/ui/requests/NewVendorSheet.tsx) и [NewContractSheet](../frontend_v2/src/ui/requests/NewContractSheet.tsx)), на десктопе — прежний `RequestCreatePage`. Состояние и обработчики формы общие, в хуке [useRequestCreateForm](../frontend_v2/src/ui/requests/useRequestCreateForm.ts). Системный «Назад» в мастере идёт через guard-запись истории (`requestCreateGuard`; `useBlocker` не подходит, в проекте `BrowserRouter`): сначала закрывает пикер или лист, затем возвращает на шаг назад. Поиск поставщика в пикере — один запрос `listVendorsPage` (`page_size=200`). После создания открывается `/requests/{id}` с алертом «Заявка успешно создана!» в мобильной карточке. `/tg/requests/new` не затрагивается. Инвестиции на телефоне пока остаются десктопной вёрсткой внутри каркаса. `/tg/*` каркас не затрагивает.
- **Заявки**: список, создание, деталь, настройки формы/согласований/автозаявок (пути `/requests`, `/settings/request-*`, `/requests/auto-config`).
- **Финансы**: `/cash`, `/bank`, `/corporate-card`, `/payroll` + детальные страницы по id; `/payroll/card-review` — разбор выплат на карты ([PayrollCardReviewPage](../frontend_v2/src/ui/PayrollCardReviewPage.tsx); счётчик на пункте меню «Начисления ЗП» — хук [usePayrollCardAttention](../frontend_v2/src/lib/usePayrollCardAttention.ts)).
- **`/settings`** — сетка карточек из [settingsModules.tsx](../frontend_v2/src/settings/settingsModules.tsx): форма заявок, этапы согласования, интеграции tenant, кассы.
- **`/notifications`** — страница «Уведомления» ([NotificationsPage](../frontend_v2/src/ui/NotificationsPage.tsx)); колокольчик в шапке — [NotificationsBellWidget](../frontend_v2/src/ui/NotificationsBellWidget.tsx). Ссылка `/investments?tab=...&open=<id>` открывает карточку записи на странице инвестиций.
- **`/tg/*`** — отдельная оболочка [TgWebAppLayout](../frontend_v2/src/ui/tg/TgWebAppLayout.tsx): упрощённые список/создание/деталь заявок и страница подтверждения оплаты (`TgPaymentConfirmPage`), токены в session storage.

Меню ProLayout **не фильтруется** по `effective_enabled` автоматически — фильтрация доступа в основном на API; панель модулей на главной показывает статус включения.

---

## Важные файлы для ориентации

| Область | Файлы |
|---------|--------|
| URL API | [config/urls.py](../backend_v2/config/urls.py) |
| Настройки | [config/settings.py](../backend_v2/config/settings.py) |
| Реестр модулей | [apps/modules/registry.py](../backend_v2/apps/modules/registry.py) |
| Права по модулям | [apps/tenants/permissions.py](../backend_v2/apps/tenants/permissions.py) |
| Интеграции tenant | [apps/tenants/integration_settings.py](../backend_v2/apps/tenants/integration_settings.py) |
| Заявки (логика) | [apps/modules/requests/views.py](../backend_v2/apps/modules/requests/views.py), `approval_*.py`, `auto_requests.py` |
| HTTP-клиент фронта | [frontend_v2/src/lib/api.ts](../frontend_v2/src/lib/api.ts) |

---

## Итог

**backend_v2** — единый Django-проект с изолированными приложениями под домены (заявки, деньги, справочники, интеграции). Доступ двухслойный: **тенант из Host** + **модульные флаги и роли**. **frontend_v2** — SPA на том же origin (или за прокси), говорит с бекендом через относительные `/api/...` и JWT; отдельная ветка **Telegram WebApp** для полевых сценариев заявок. Внешний контур: **n8n** пишет финансовые и вспомогательные сущности через интеграционный API; **Telegram** завершает шаги согласования через webhook.
