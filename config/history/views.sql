-- The server holds only a disposable schema. No host ports or SQL writes.
CREATE EXTENSION file_fdw;
CREATE SERVER local_file FOREIGN DATA WRAPPER file_fdw;
CREATE FOREIGN TABLE history_file (item jsonb) SERVER local_file
  OPTIONS (filename '/history/history.csv', format 'csv');
-- Refresh scan time without rewriting every retained observation.
CREATE FOREIGN TABLE scan_file (item jsonb) SERVER local_file
  OPTIONS (filename '/history/scan.csv', format 'csv');
CREATE ROLE viewer LOGIN;
REVOKE ALL ON DATABASE history FROM PUBLIC;
GRANT CONNECT ON DATABASE history TO viewer;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
ALTER ROLE viewer SET default_transaction_read_only = on;
ALTER ROLE viewer SET statement_timeout = '30s';
CREATE VIEW facts AS SELECT r.* FROM (
  SELECT item FROM history_file
  UNION ALL
  SELECT item FROM scan_file
) AS projection
CROSS JOIN LATERAL jsonb_to_record(item) AS r(
  observed timestamptz, imported timestamptz, prior timestamptz, until timestamptz,
  kind text, source text, provider text, tool text, interface text, vendor text, configured text,
  actual text, role text, effort text, speed text, evidence text, funding text, pool text,
  conversation_kind text, conversation_evidence text, first_retained boolean, unstable bigint,
  caller text, outcome text, latency bigint, tokens_in bigint, cached bigint, written bigint,
  tokens_out bigint, reasoning bigint, requests bigint, estimated numeric,
  unit text, basis int, segment timestamptz, minutes bigint, old_minutes bigint, remaining numeric,
  used numeric, old_used numeric, grants bigint, deadline timestamptz, old_deadline timestamptz,
  expires timestamptz, forecast timestamptz, problem text, reason text, origin text, category text, value numeric,
  duplicates bigint, invalid bigint, late bigint, pruned bigint, outside bigint, local_tokens numeric,
  increase numeric, gap numeric, resets numeric, series numeric, usable numeric, scrapes numeric,
  success numeric, expected numeric
);
GRANT SELECT ON facts TO viewer;
