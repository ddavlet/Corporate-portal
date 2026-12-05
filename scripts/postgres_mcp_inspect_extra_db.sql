-- Params (psql): profile (tg_gateway | short_term_invest). Run with -d <database>.
-- Read-only inspection before granting Postgres MCP access to an extra database.
-- Prints only names, types and counters — never column values.
-- Run under PGOPTIONS='-c default_transaction_read_only=on' (make inspect-postgres-mcp-extra-dbs).

\set ON_ERROR_STOP on
\pset pager off

SET statement_timeout = '5min';
SHOW default_transaction_read_only;

\echo '== Schemas'
SELECT n.nspname AS schema, pg_get_userbyid(n.nspowner) AS owner
FROM pg_namespace n
WHERE n.nspname NOT LIKE 'pg\_%' AND n.nspname <> 'information_schema'
ORDER BY 1;

\echo '== Tables, views, sequences, owners and ACL (look for =r/ — a PUBLIC grant)'
SELECT n.nspname AS schema, c.relname AS name, c.relkind AS kind, pg_get_userbyid(c.relowner) AS owner,
       c.relacl AS acl
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname NOT LIKE 'pg\_%' AND n.nspname <> 'information_schema'
  AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
ORDER BY 1, 2;

\echo '== Column-level ACL'
SELECT c.relname AS tbl, a.attname AS col, a.attacl AS acl
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname NOT LIKE 'pg\_%' AND n.nspname <> 'information_schema'
  AND a.attacl IS NOT NULL AND NOT a.attisdropped
ORDER BY 1, 2;

\echo '== Views and the table columns they read'
SELECT DISTINCT r.ev_class::regclass AS view_name, d.refobjid::regclass AS source_table, a.attname AS source_col
FROM pg_depend d
JOIN pg_rewrite r ON r.oid = d.objid
JOIN pg_class v ON v.oid = r.ev_class
JOIN pg_namespace n ON n.oid = v.relnamespace
LEFT JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
WHERE d.classid = 'pg_rewrite'::regclass
  AND d.refclassid = 'pg_class'::regclass
  AND d.refobjid <> r.ev_class
  AND n.nspname NOT LIKE 'pg\_%' AND n.nspname <> 'information_schema'
ORDER BY 1, 2, 3;

\echo '== Columns'
SELECT table_schema AS schema, table_name AS tbl, column_name AS col, data_type
FROM information_schema.columns
WHERE table_schema NOT LIKE 'pg\_%' AND table_schema <> 'information_schema'
ORDER BY 1, 2, ordinal_position;

\echo '== Columns with suspicious names'
SELECT table_schema AS schema, table_name AS tbl, column_name AS col, data_type
FROM information_schema.columns
WHERE table_schema NOT LIKE 'pg\_%' AND table_schema <> 'information_schema'
  AND column_name ~* '(password|secret|token|hash|key|phone|passport|card|name|fio|contact|email|mail|address|iban|account|inn|pinfl|birth|telegram|chat)'
ORDER BY 1, 2, 3;

SELECT :'profile' = 'tg_gateway' AS is_tg \gset
\if :is_tg

\echo '== gateway_logs: rows matching a Telegram bot token pattern (counts only)'
SELECT count(*) AS total_rows,
       count(*) FILTER (WHERE error_text ~ '[0-9]{8,10}:[A-Za-z0-9_-]{35}') AS error_text_token,
       count(*) FILTER (WHERE payload::text ~ '[0-9]{8,10}:[A-Za-z0-9_-]{35}') AS payload_token,
       count(*) FILTER (WHERE tg_response::text ~ '[0-9]{8,10}:[A-Za-z0-9_-]{35}') AS tg_response_token
FROM gateway_logs;

\echo '== gateway_logs: rows with personal-data keys (counts only)'
SELECT count(*) FILTER (WHERE payload::text LIKE '%"phone_number"%') AS payload_phone_number,
       count(*) FILTER (WHERE payload::text LIKE '%"first_name"%') AS payload_first_name,
       count(*) FILTER (WHERE payload::text LIKE '%"last_name"%') AS payload_last_name,
       count(*) FILTER (WHERE tg_response::text LIKE '%"phone_number"%') AS tg_response_phone_number,
       count(*) FILTER (WHERE tg_response::text LIKE '%"first_name"%') AS tg_response_first_name,
       count(*) FILTER (WHERE tg_response::text LIKE '%"last_name"%') AS tg_response_last_name
FROM gateway_logs;

\else

-- Value patterns (counts only): bot token; Uzbek phone (+998 / 998 + 9 digits, separators allowed);
-- 16-digit card number; passport series (2 letters + 7 digits); 14-digit PINFL; e-mail.
-- Numbers are matched as standalone digit runs, so ids and amounts inside longer numbers do not count.
\echo '== Text/JSON/numeric columns: rows matching token / personal-data patterns (counts only)'
SELECT string_agg(
           format('SELECT %L AS schema, %L AS tbl, %L AS col, '
                  'count(*) FILTER (WHERE %I::text ~ %L) AS token, '
                  'count(*) FILTER (WHERE %I::text ~ %L) AS phone, '
                  'count(*) FILTER (WHERE %I::text ~ %L) AS card, '
                  'count(*) FILTER (WHERE %I::text ~ %L) AS passport, '
                  'count(*) FILTER (WHERE %I::text ~ %L) AS pinfl, '
                  'count(*) FILTER (WHERE %I::text ~ %L) AS email '
                  'FROM %I.%I',
                  table_schema, table_name, column_name,
                  column_name, '[0-9]{8,10}:[A-Za-z0-9_-]{35}',
                  column_name, '(^|[^0-9])\+?998[ ()-]*[0-9]{2}[ ()-]*[0-9]{3}[ -]*[0-9]{2}[ -]*[0-9]{2}([^0-9]|$)',
                  column_name, '(^|[^0-9])[0-9]{4}[ -]?[0-9]{4}[ -]?[0-9]{4}[ -]?[0-9]{4}([^0-9]|$)',
                  column_name, '(^|[^A-Za-z])[A-Z]{2} ?[0-9]{7}([^0-9]|$)',
                  column_name, '(^|[^0-9])[0-9]{14}([^0-9]|$)',
                  column_name, '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}',
                  table_schema, table_name),
           E'\nUNION ALL\n' ORDER BY table_schema, table_name, ordinal_position)
FROM information_schema.columns
WHERE table_schema NOT LIKE 'pg\_%' AND table_schema <> 'information_schema'
  AND data_type IN ('text', 'character varying', 'character', 'json', 'jsonb', 'bigint', 'numeric')
  AND (table_schema, table_name) IN (
      SELECT table_schema, table_name FROM information_schema.tables WHERE table_type = 'BASE TABLE'
  )\gexec

\endif
