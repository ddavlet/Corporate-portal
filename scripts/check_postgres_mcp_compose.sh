#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
COMPOSE="$ROOT/docker-compose.yml"
ENV_EX="$ROOT/.env.example"
fail=0
need() {
  local file="$1" pat="$2" msg="$3"
  if ! grep -qE -- "$pat" "$file"; then
    echo "FAIL: $msg"
    fail=1
  fi
}
need "$COMPOSE" 'container_name:[[:space:]]*postgres-mcp[[:space:]]*$' "compose must define postgres-mcp container"
need "$COMPOSE" 'crystaldba/postgres-mcp:0\.3\.0' "compose must pin crystaldba/postgres-mcp:0.3.0"
need "$COMPOSE" '--access-mode=restricted' "compose must use restricted access mode"
need "$COMPOSE" '--transport=sse' "compose must use sse transport"
need "$COMPOSE" 'Host\(`\$\{POSTGRES_MCP_HOST:-postgres-mcp\.kolberg\.uz\}`\)' "compose Traefik Host must use POSTGRES_MCP_HOST default postgres-mcp.kolberg.uz"
need "$COMPOSE" 'basicauth\.users=\$\{POSTGRES_MCP_HTPASSWD\}' "compose must use POSTGRES_MCP_HTPASSWD for Basic Auth"
need "$COMPOSE" 'POSTGRES_MCP_USER' "compose DATABASE_URI must reference POSTGRES_MCP_USER"
need "$COMPOSE" 'loadbalancer\.server\.port=8000' "Traefik must target port 8000"
# Extra databases: tg_gateway and short_term_invest (same image, mode, Basic Auth and role).
need "$COMPOSE" 'container_name:[[:space:]]*postgres-mcp-tg[[:space:]]*$' "compose must define postgres-mcp-tg container"
need "$COMPOSE" 'container_name:[[:space:]]*postgres-mcp-invest[[:space:]]*$' "compose must define postgres-mcp-invest container"
need "$COMPOSE" 'Host\(`\$\{POSTGRES_MCP_TG_HOST:-postgres-mcp-tg\.kolberg\.uz\}`\)' "compose Traefik Host must use POSTGRES_MCP_TG_HOST default postgres-mcp-tg.kolberg.uz"
need "$COMPOSE" 'Host\(`\$\{POSTGRES_MCP_INVEST_HOST:-postgres-mcp-invest\.kolberg\.uz\}`\)' "compose Traefik Host must use POSTGRES_MCP_INVEST_HOST default postgres-mcp-invest.kolberg.uz"
need "$COMPOSE" '@db:5432/\$\{POSTGRES_MCP_TG_DB:-tg_gateway\}' "postgres-mcp-tg DATABASE_URI must use POSTGRES_MCP_TG_DB"
need "$COMPOSE" '@db:5432/\$\{POSTGRES_MCP_INVEST_DB:-short_term_invest\}' "postgres-mcp-invest DATABASE_URI must use POSTGRES_MCP_INVEST_DB"
for svc in postgres-mcp-tg postgres-mcp-invest; do
  need "$COMPOSE" "middlewares\.$svc-auth\.basicauth\.users=\\\$\{POSTGRES_MCP_HTPASSWD\}" "$svc must use POSTGRES_MCP_HTPASSWD for Basic Auth"
  need "$COMPOSE" "routers\.$svc\.middlewares=$svc-headers@docker,$svc-auth@docker" "$svc router must use its headers and auth middlewares"
  need "$COMPOSE" "routers\.$svc\.tls\.certresolver=mytlschallenge" "$svc must use certresolver mytlschallenge"
  need "$COMPOSE" "services\.$svc\.loadbalancer\.server\.port=8000" "$svc Traefik service must target port 8000"
done
need "$ENV_EX" 'POSTGRES_MCP_USER=' ".env.example must document POSTGRES_MCP_USER"
need "$ENV_EX" 'POSTGRES_MCP_PASSWORD=' ".env.example must document POSTGRES_MCP_PASSWORD"
need "$ENV_EX" 'POSTGRES_MCP_HTPASSWD=' ".env.example must document POSTGRES_MCP_HTPASSWD"
need "$ENV_EX" 'POSTGRES_MCP_HOST=postgres-mcp\.kolberg\.uz' ".env.example must set POSTGRES_MCP_HOST=postgres-mcp.kolberg.uz"
need "$ENV_EX" 'POSTGRES_MCP_TG_HOST=postgres-mcp-tg\.kolberg\.uz' ".env.example must set POSTGRES_MCP_TG_HOST=postgres-mcp-tg.kolberg.uz"
need "$ENV_EX" 'POSTGRES_MCP_INVEST_HOST=postgres-mcp-invest\.kolberg\.uz' ".env.example must set POSTGRES_MCP_INVEST_HOST=postgres-mcp-invest.kolberg.uz"
need "$ENV_EX" 'POSTGRES_MCP_TG_DB=tg_gateway' ".env.example must set POSTGRES_MCP_TG_DB=tg_gateway"
need "$ENV_EX" 'POSTGRES_MCP_INVEST_DB=short_term_invest' ".env.example must set POSTGRES_MCP_INVEST_DB=short_term_invest"
DOC="$ROOT/docs/POSTGRES_MCP.md"
need "$DOC" 'postgres-mcp\.kolberg\.uz' "docs/POSTGRES_MCP.md must document postgres-mcp.kolberg.uz"
need "$DOC" 'access-mode=restricted' "docs must mention restricted mode"
need "$DOC" 'POSTGRES_MCP_USER' "docs must document POSTGRES_MCP_USER"
need "$DOC" 'create-postgres-mcp-role' "docs must mention make create-postgres-mcp-role"
need "$DOC" 'Authorization' "docs must show Basic Auth client header"
need "$DOC" 'MCP_SERVER\.md' "docs must point to domain MCP docs as separate"
need "$DOC" 'postgres-mcp-tg\.kolberg\.uz' "docs must document postgres-mcp-tg.kolberg.uz"
need "$DOC" 'postgres-mcp-invest\.kolberg\.uz' "docs must document postgres-mcp-invest.kolberg.uz"
need "$DOC" 'kolberg-postgres' "docs must name the portal server kolberg-postgres"
need "$DOC" 'kolberg-tg-gateway-postgres' "docs must name the server kolberg-tg-gateway-postgres"
need "$DOC" 'kolberg-short-term-invest-postgres' "docs must name the server kolberg-short-term-invest-postgres"
need "$DOC" 'COMMENT ON DATABASE' "docs must explain database descriptions (COMMENT ON DATABASE)"
need "$DOC" 'inspect-postgres-mcp-extra-dbs' "docs must mention make inspect-postgres-mcp-extra-dbs"
need "$DOC" 'make postgres-mcp-apply-auth' "docs must explain how a new login is applied"
need "$ROOT/Makefile" 'up -d --no-deps --no-build postgres-mcp postgres-mcp-tg postgres-mcp-invest"' "postgres-mcp-apply-auth must recreate all three services"
if [[ "$fail" -ne 0 ]]; then
  exit 1
fi
echo "OK: postgres-mcp compose contract"
