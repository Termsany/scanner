-- Least-privilege PostgreSQL role for the research worker (Phase 7). Run once, as the database owner, after the API
-- has created the tables:
--
--   docker compose exec -T postgres psql -U alpha -d alpha -v intel_password="'<a long random password>'" \
--       < deploy/postgres/intel_role.sql
--
-- then put INTEL_DATABASE_URL=postgresql+asyncpg://sirb_intel:<password>@postgres:5432/alpha in ./.env and
-- `docker compose up -d intel-worker`. Re-running is safe (grants are idempotent; the password is reset).
--
-- What the role can do:
--   * read the market and scanner tables research uses (tokens, scores, audits, snapshots, signals, tracked
--     wallet trades, the smart-wallet registry);
--   * read ONLY the public key of trading_accounts (to exclude Sirb's own wallets from research), never the
--     encrypted secret or any other column;
--   * read and write the research tables (intel_*);
-- What it cannot do: read users, sessions, passkeys, password resets, audit logs, bills, coupons, withdrawals,
-- withdrawal addresses, positions or orders; change any non-research table; create or drop tables.

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sirb_intel') THEN
    CREATE ROLE sirb_intel LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
  END IF;
END $$;
ALTER ROLE sirb_intel WITH PASSWORD :intel_password;
ALTER ROLE sirb_intel SET statement_timeout = '15s';
ALTER ROLE sirb_intel SET lock_timeout = '2s';
ALTER ROLE sirb_intel SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE sirb_intel CONNECTION LIMIT 6;

REVOKE ALL ON ALL TABLES IN SCHEMA public FROM sirb_intel;
GRANT USAGE ON SCHEMA public TO sirb_intel;

-- market / scanner inputs (read only)
GRANT SELECT ON tokens, score_records, security_audits, market_snapshots, signals, signal_outcomes,
                wallet_trades, smart_wallets, scanner_runs TO sirb_intel;
-- own-wallet exclusion: the public key column only
GRANT SELECT (id, pubkey) ON trading_accounts TO sirb_intel;

-- research tables (read / write)
DO $$
DECLARE t text;
BEGIN
  FOR t IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename LIKE 'intel\_%' LOOP
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I TO sirb_intel', t);
  END LOOP;
END $$;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO sirb_intel;
