-- One-time export of the V1 tracker's trade history for Smart Money V2 (owner request 2026-12-08).
-- Read-only, run against PRODUCTION inside its postgres container:
--   docker compose exec -T postgres psql -U alpha -d alpha -qAt -f - < deploy/research/export_wallet_trades.sql > trades.jsonl
-- One JSON object per line, the same fields the live hand-over sends (app.intel.remote.TRADE_FIELDS: no wallet label,
-- no PnL, no Telegram state) plus `tracked_since`: when production started tracking the wallet (smart_wallets.created_at).
-- Sirb's own trading wallets are left out here, and again on import.
begin transaction read only;
select json_build_object(
         'id', t.id, 'chain', t.chain, 'wallet', t.wallet, 'token_address', t.token_address, 'tx_hash', t.tx_hash,
         'amount', t.amount, 'usd_value', t.usd_value, 'price_usd', t.price_usd, 'liquidity_usd', t.liquidity_usd,
         'side', t.side, 'kind', t.kind, 'block_time', t.block_time, 'detected_at', t.detected_at,
         'source', coalesce(w.source::text, 'tracked'), 'tracked_since', w.created_at)
  from wallet_trades t
  left join smart_wallets w on w.chain = t.chain and w.address = t.wallet
 where t.wallet not in (select a.pubkey from trading_accounts a where a.pubkey is not null)
 order by t.id;
commit;
