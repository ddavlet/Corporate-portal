from datetime import timedelta
from pathlib import Path
import os
import sys
from urllib.parse import urlsplit


# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent


# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "dev-only-change-me")

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = os.getenv("DJANGO_DEBUG", "False").lower() in {"1", "true", "yes", "on"}

# RFC-valid Docker DNS alias for the backend (hyphens only). Compose attaches this to ``backend_v2``
# so internal HTTP clients can use ``http://kolberg-django-v2:8001/`` instead of ``django_v2``
# (underscores make Host invalid per RFC 1034/1035 — Django rejects before ALLOWED_HOSTS).
# Optional override: ``DOCKER_INTERNAL_BACKEND_DNS_NAME`` (must stay RFC-valid if set).
DOCKER_INTERNAL_BACKEND_DNS_NAME = (
    (os.getenv("DOCKER_INTERNAL_BACKEND_DNS_NAME") or "kolberg-django-v2").strip()
    or "kolberg-django-v2"
)


def _portal_shared_host_from_env() -> str:
    """Shared portal host (e.g. ``app.kolberg.uz``): one address for all companies, the company comes
    from the ``X-Tenant`` header (apps/tenants/shared_host.py). Empty means the mode is off.
    Normalized to lower case without scheme, path, port and trailing dot; it may lie outside
    ``BASE_DOMAIN``. A value written as a URL (``https://app.kolberg.uz/``) gives its host.
    """
    raw = (os.getenv("PORTAL_SHARED_HOST", "") or "").strip().lower()
    if "://" in raw:
        raw = urlsplit(raw).hostname or ""
    raw = raw.split("/")[0]
    return raw.split(":")[0].strip().rstrip(".")


PORTAL_SHARED_HOST = _portal_shared_host_from_env()


def _allowed_hosts_from_env() -> list[str]:
    """Hosts Django accepts on incoming requests.

    Internal callbacks (tg-gateway → backend) use Docker DNS. Legacy names ``django_v2`` /
    ``backend_v2`` are kept in this list for compatibility; ``RewriteDockerInternalHostMiddleware``
    rewrites them to :attr:`DOCKER_INTERNAL_BACKEND_DNS_NAME`, which must also be allowed here.
    An explicit list also gets the shared portal host (``PORTAL_SHARED_HOST``), if set.
    """
    hosts = [h for h in os.getenv("DJANGO_ALLOWED_HOSTS", "").split(",") if h] or ["*"]
    if "*" in hosts:
        return hosts
    internal_service_hosts = ("django_v2", "backend_v2", DOCKER_INTERNAL_BACKEND_DNS_NAME)
    shared_host = _portal_shared_host_from_env()
    extra_hosts = [shared_host] if shared_host else []
    return list(dict.fromkeys(list(hosts) + list(internal_service_hosts) + extra_hosts))


ALLOWED_HOSTS = _allowed_hosts_from_env()


# Application definition
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",

    # API
    "rest_framework",
    "rest_framework_simplejwt",

    # Tenant-only backend
    "apps.accounts",
    "apps.tenants",
    "apps.modules.requests",
    "apps.modules.vendors",
    "apps.modules.wallets",
    "apps.modules.cashier",
    "apps.modules.bank_expenses",
    "apps.modules.corporate_card",
    "apps.modules.notes",
    "apps.modules.n8n_integration.apps.N8NIntegrationConfig",
    "apps.modules.telegram_approvals",
    "apps.modules.payroll",
    "apps.modules.feedback",
    "apps.modules.clients_debt",
    "apps.modules.investments",
    "apps.modules.budgets",
    "apps.modules.contracts",
    "apps.modules.reports",
    "apps.modules.tasks",
    "apps.modules.cash_withdrawals",
    "apps.modules.cash_desk",
    "apps.modules.dividend_payouts",
    "apps.modules.kapitalbank",
    "apps.modules.ai_assistant",
    "apps.modules.notifications",

    # MCP server (HTTP disabled by default; code kept to re-enable later)
    "apps.mcp_server",
    "apps.mcp_server.oauth",
]

MIDDLEWARE = [
    "apps.tenants.middleware.RewriteDockerInternalHostMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",

    # n8n internal API: tenant from Host subdomain (before TenantSubdomainMiddleware).
    "apps.modules.n8n_integration.middleware.N8nIntegrationTenantMiddleware",
    # TenantSubdomainMiddleware + shared portal host (PORTAL_SHARED_HOST); same behavior when it is empty.
    "apps.tenants.middleware.SharedHostTenantMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    }
]

WSGI_APPLICATION = "config.wsgi.application"


# Tenant identification
BASE_DOMAIN = os.getenv("BASE_DOMAIN", "").strip().lower()
TENANT_SUBDOMAIN_FALLBACK = True

# Cookies / CSRF for subdomains (admin POST needs trusted origins)
if BASE_DOMAIN:
    _is_localhost = BASE_DOMAIN in ("localhost", "127.0.0.1")
    if not _is_localhost:
        SESSION_COOKIE_DOMAIN = "." + BASE_DOMAIN.lstrip(".")
        CSRF_COOKIE_DOMAIN = "." + BASE_DOMAIN.lstrip(".")
    CSRF_TRUSTED_ORIGINS = [
        f"https://*.{BASE_DOMAIN.lstrip('.')}",
    ]
    if DEBUG:
        CSRF_TRUSTED_ORIGINS += [
            f"http://*.{BASE_DOMAIN.lstrip('.')}",
            f"http://{BASE_DOMAIN.lstrip('.')}",
        ]


# Database
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("POSTGRES_DB", ""),
        "USER": os.getenv("POSTGRES_USER", ""),
        "PASSWORD": os.getenv("POSTGRES_PASSWORD", ""),
        "HOST": os.getenv("POSTGRES_HOST", "db"),
        "PORT": int(os.getenv("POSTGRES_PORT", "5432")),
    }
}


AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

RUNNING_TESTS = len(sys.argv) > 1 and sys.argv[1] == "test"

# Test runs only: PBKDF2 (~1M iterations) makes every create_user(password=...) cost ~0.25s,
# and tests create users in setUp — this dominated CI time. MD5 is fine for throwaway test users.
if RUNNING_TESTS:
    PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]


# Logging → container stderr (`make logs`). Django's default console handler only works with
# DEBUG on, so with DEBUG off 500 tracebacks went to mail_admins (no ADMINS) and were lost, and
# app `logger.info(...)` lines were dropped entirely.
# django.request at ERROR: 5xx with traceback; 4xx stay quiet (every DRF 400 is a WARNING there).
# DJANGO_LOG_LEVEL sets the apps.* level; tests default to WARNING to keep CI output readable.
APP_LOG_LEVEL = (os.getenv("DJANGO_LOG_LEVEL") or ("WARNING" if RUNNING_TESTS else "INFO")).strip().upper()
if APP_LOG_LEVEL not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
    APP_LOG_LEVEL = "INFO"  # a typo in .env must not stop Django from booting (dictConfig raises)
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "plain": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "plain"},
    },
    "root": {"handlers": ["console"], "level": "WARNING"},
    "loggers": {
        "django.request": {"handlers": ["console"], "level": "ERROR", "propagate": False},
        "apps": {"handlers": ["console"], "level": APP_LOG_LEVEL, "propagate": False},
    },
}


LANGUAGE_CODE = "en-us"
TIME_ZONE = "Asia/Tashkent"
USE_I18N = True
USE_TZ = True


STATIC_URL = "/static/"
STATIC_DIR = BASE_DIR / "static"
STATICFILES_DIRS = [STATIC_DIR] if STATIC_DIR.exists() else []
STATIC_ROOT = BASE_DIR / "staticfiles"

#
# User-uploaded files (served via auth-protected DRF endpoints).
#
MEDIA_URL = os.getenv("DJANGO_MEDIA_URL", "/media/")
MEDIA_ROOT = BASE_DIR / os.getenv("DJANGO_MEDIA_ROOT", "media")

# Keep filesystem-based storage so the download endpoint can stream files via `FileResponse`.
DEFAULT_FILE_STORAGE = "django.core.files.storage.FileSystemStorage"


DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
AUTH_USER_MODEL = "accounts.User"


# DRF + JWT
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        # PortalJWTAuthentication + membership check for the X-Tenant company on the shared host.
        "apps.accounts.authentication.SharedHostPortalJWTAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": (
        "rest_framework.permissions.IsAuthenticated",
    ),
    "DEFAULT_PAGINATION_CLASS": "apps.common.pagination.PortalCursorPagination",
    "PAGE_SIZE": 50,
}

# Portal sign-in lasts 30 days from the last use: every refresh issues a new refresh token (sliding session),
# so the installed app (PWA) does not ask to sign in again each day. Without this, SimpleJWT defaults to a
# 1-day refresh token that is never renewed. Old refresh tokens stay valid until they expire (no blacklist app),
# so a password change revokes every token of the user (CHECK_REVOKE_TOKEN: tokens carry a password-hash claim,
# checked on each request and on refresh), and MCP refresh tokens are not renewed here (PortalTokenRefreshSerializer).
SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=5),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=30),
    "ROTATE_REFRESH_TOKENS": True,
    "CHECK_REVOKE_TOKEN": True,
    "TOKEN_REFRESH_SERIALIZER": "apps.accounts.serializers.PortalTokenRefreshSerializer",
}

# n8n integration API (path prefix + shared secret)
def _normalize_n8n_url_path(raw: str) -> str:
    """Single URL segment or multi-segment path; no leading/trailing slashes (env may use e.g. n8n/ or /n8n/)."""
    s = (raw or "").strip().strip("/")
    parts = [p for p in s.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return "n8n"
    return "/".join(parts)


N8N_INTEGRATION_URL_PATH = _normalize_n8n_url_path(os.getenv("N8N_INTEGRATION_URL_PATH", "n8n"))
N8N_INTEGRATION_URL_PREFIX = f"/api/{N8N_INTEGRATION_URL_PATH}/"
# When env keeps a legacy path, also mount at /api/n8n/ so clients and Traefik can use one URL.
_n8n_mount = [N8N_INTEGRATION_URL_PATH]
if N8N_INTEGRATION_URL_PATH != "n8n":
    _n8n_mount.append("n8n")
N8N_INTEGRATION_MOUNT_PATHS = list(dict.fromkeys(_n8n_mount))
N8N_INTEGRATION_URL_PREFIXES = frozenset(
    f"/api/{seg}".rstrip("/") for seg in N8N_INTEGRATION_MOUNT_PATHS
)
N8N_INTEGRATION_TOKEN = os.getenv("N8N_INTEGRATION_TOKEN", "").strip()

# CBU RUz exchange rates. cbu.uz answers only Uzbek IPs, so production points this at the relay on
# kolberg-tash via Cloudflare Tunnel (https://cbu-relay.kolberg.uz/json, repo kolberg-infra/cbu-relay) with its Bearer token.
# Empty -> cbu.uz directly. The URL is followed by /all/YYYY-MM-DD/ in both cases.
CBU_RATES_BASE_URL = (os.getenv("CBU_RATES_BASE_URL", "") or "").strip().rstrip("/")
CBU_RATES_TOKEN = os.getenv("CBU_RATES_TOKEN", "").strip()

# Web Push (VAPID) for portal "action required" notifications. Push is on only when all three are set
# (apps.modules.notifications.push_services.web_push_enabled); otherwise the portal works without it.
# The private key is a secret: never log it.
VAPID_PUBLIC_KEY = os.getenv("VAPID_PUBLIC_KEY", "").strip()
VAPID_PRIVATE_KEY = os.getenv("VAPID_PRIVATE_KEY", "").strip()
VAPID_SUBJECT = os.getenv("VAPID_SUBJECT", "").strip()

# Internal base URL for n8n webhook calls (skips Traefik+TLS when backend and n8n share a docker network).
# Example: http://n8n:5678/webhook -> backend builds http://n8n:5678/webhook/<tenant>/<endpoint>.
# When empty, backend falls back to the public https://{subdomain}.{BASE_DOMAIN} path.
N8N_INTERNAL_BASE_URL = (os.getenv("N8N_INTERNAL_BASE_URL", "") or "").strip().rstrip("/")

# MCP HTTP/OAuth on tenant hosts: https://<subdomain>.<BASE_DOMAIN>/mcp (docs/MCP_SERVER.md).
# Per-tenant switch: Tenant.mcp_enabled.
MCP_HTTP_ENABLED = os.getenv("MCP_HTTP_ENABLED", "false").lower() in {"1", "true", "yes", "on"}
# MCP on the shared portal host (https://<PORTAL_SHARED_HOST>/mcp, one connector for all companies).
# Off: /mcp and /.well-known/oauth-* there answer 404 as before; tenant hosts are not affected.
MCP_SHARED_HOST_ENABLED = os.getenv("MCP_SHARED_HOST_ENABLED", "true").lower() in {"1", "true", "yes", "on"}

# Browser Origins allowed to call /mcp (requests without Origin are server-to-server and allowed).
_default_mcp_origins = "https://claude.ai,https://claude.com,https://chatgpt.com"
MCP_ALLOWED_ORIGINS = [
    o.strip()
    for o in (os.getenv("MCP_ALLOWED_ORIGINS", _default_mcp_origins) or _default_mcp_origins).split(",")
    if o.strip()
]
# Shared host only: OAuth redirect_uri must be https on one of these hosts (or loopback, see
# apps/mcp_server/oauth/redirects.py). Its token reaches every MCP company of the user.
_default_mcp_redirect_hosts = "claude.ai,claude.com,chatgpt.com"
MCP_SHARED_REDIRECT_HOSTS = [
    h.strip().lower()
    for h in (os.getenv("MCP_SHARED_REDIRECT_HOSTS", _default_mcp_redirect_hosts) or _default_mcp_redirect_hosts).split(",")
    if h.strip()
]

# MCP assistant write tools (apps/mcp_server/assistant_actions.py). Daily windows are Asia/Tashkent days;
# limits count every gateway attempt. Emergency stop: set MSG/RESEND/COMMENT/REJECT/LINK/EDIT *_PER_TENANT_DAY and
# MCP_ASSISTANT_NOTIFY_ME_PER_USER_DAY to 0 in .env and run make portal-apply-env (a restart does not reread .env).
MCP_ASSISTANT_MSG_PER_REQUEST_RECIPIENT_DAY = int(os.getenv("MCP_ASSISTANT_MSG_PER_REQUEST_RECIPIENT_DAY", "3"))
MCP_ASSISTANT_MSG_PER_RECIPIENT_DAY = int(os.getenv("MCP_ASSISTANT_MSG_PER_RECIPIENT_DAY", "20"))
MCP_ASSISTANT_MSG_PER_TENANT_DAY = int(os.getenv("MCP_ASSISTANT_MSG_PER_TENANT_DAY", "100"))
MCP_ASSISTANT_MSG_RECIPIENT_COOLDOWN_SECONDS = int(os.getenv("MCP_ASSISTANT_MSG_RECIPIENT_COOLDOWN_SECONDS", "60"))
MCP_ASSISTANT_MESSAGE_MAX_CHARS = int(os.getenv("MCP_ASSISTANT_MESSAGE_MAX_CHARS", "1000"))
MCP_ASSISTANT_RESEND_PER_TENANT_DAY = int(os.getenv("MCP_ASSISTANT_RESEND_PER_TENANT_DAY", "50"))
MCP_ASSISTANT_ACTIONS_MAX_DAYS = int(os.getenv("MCP_ASSISTANT_ACTIONS_MAX_DAYS", "90"))
MCP_ASSISTANT_COMMENT_PER_TENANT_DAY = int(os.getenv("MCP_ASSISTANT_COMMENT_PER_TENANT_DAY", "50"))
# reject_request / link_expense_to_request: executed calls per company per day (0 = tool off).
MCP_ASSISTANT_REJECT_PER_TENANT_DAY = int(os.getenv("MCP_ASSISTANT_REJECT_PER_TENANT_DAY", "20"))
MCP_ASSISTANT_LINK_PER_TENANT_DAY = int(os.getenv("MCP_ASSISTANT_LINK_PER_TENANT_DAY", "50"))
# Confirmed request edits (update_request, unlink_expense, undo_assistant_action and the later
# status / approval / delete / merge tools): executed calls per company per day, undo included
# (0 = all edit tools off). Deletes and merges also count towards their own smaller ceiling.
MCP_ASSISTANT_EDIT_PER_TENANT_DAY = int(os.getenv("MCP_ASSISTANT_EDIT_PER_TENANT_DAY", "30"))
MCP_ASSISTANT_DELETE_MERGE_PER_TENANT_DAY = int(os.getenv("MCP_ASSISTANT_DELETE_MERGE_PER_TENANT_DAY", "10"))
# Lifetime of a confirm_token issued by an edit preview.
MCP_ASSISTANT_CONFIRM_TOKEN_TTL_SECONDS = int(os.getenv("MCP_ASSISTANT_CONFIRM_TOKEN_TTL_SECONDS", "900"))
# notify_me: messages to the caller's own Telegram chat, per user per day across tenants.
MCP_ASSISTANT_NOTIFY_ME_PER_USER_DAY = int(os.getenv("MCP_ASSISTANT_NOTIFY_ME_PER_USER_DAY", "10"))
MCP_ASSISTANT_NOTIFY_ME_MAX_CHARS = int(os.getenv("MCP_ASSISTANT_NOTIFY_ME_MAX_CHARS", "4000"))

MESSAGING_GATEWAY_SEND_URL = os.getenv("MESSAGING_GATEWAY_SEND_URL", "").strip()
MESSAGING_GATEWAY_ADMIN_URL = os.getenv("MESSAGING_GATEWAY_ADMIN_URL", "http://tg_gateway:8080").strip()
# Platform-neutral actions for tg-gateway (tenant-wide; subdomain only scopes HTTP API / tenant row).
MESSAGING_GATEWAY_SEND_ACTION = os.getenv("MESSAGING_GATEWAY_SEND_ACTION", "send_interactive").strip()
MESSAGING_GATEWAY_EDIT_ACTION = os.getenv("MESSAGING_GATEWAY_EDIT_ACTION", "edit_interactive").strip()
MESSAGING_GATEWAY_DRAFT_ACTION = os.getenv("MESSAGING_GATEWAY_DRAFT_ACTION", "send").strip()
# Read timeout of a keyed request; must exceed the gateway's synchronous budget (8 s).
MESSAGING_GATEWAY_TIMEOUT_SECONDS = float(os.getenv("MESSAGING_GATEWAY_TIMEOUT_SECONDS", "12"))
# Connect timeout of a keyed request: a gateway that does not accept the connection fails fast.
MESSAGING_GATEWAY_CONNECT_TIMEOUT_SECONDS = float(os.getenv("MESSAGING_GATEWAY_CONNECT_TIMEOUT_SECONDS", "3"))
# Portal owners who get alerts about undelivered Telegram messages (alert_undelivered_telegram). Empty = log only.
# User ids only: a group id (negative) is dropped, the alert names approvers.
TELEGRAM_DELIVERY_ALERT_CHAT_IDS = [
    chat_id.strip() for chat_id in os.getenv("TG_GATEWAY_OWNER_TELEGRAM_IDS", "").split(",") if chat_id.strip().isdigit()
]

# Test runs only: post-deploy tests and `make test` run in the prod container with the live
# gateway URLs in env. Clear them and block any HTTP call to a gateway host (settings is imported
# in every process, --parallel workers included). Tests that need a URL use override_settings + mock.
if RUNNING_TESTS:
    from config.gateway_test_guard import host_of, install as install_gateway_test_guard

    install_gateway_test_guard(
        extra_hosts=(host_of(MESSAGING_GATEWAY_SEND_URL), host_of(MESSAGING_GATEWAY_ADMIN_URL))
    )
    MESSAGING_GATEWAY_SEND_URL = ""
    MESSAGING_GATEWAY_ADMIN_URL = ""

# Reports payload cache (seconds). Keep short to reduce staleness while smoothing n8n latency spikes.
REPORTS_CACHE_TTL_SECONDS = int(os.getenv("REPORTS_CACHE_TTL_SECONDS", "60"))

