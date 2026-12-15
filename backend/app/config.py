"""Central configuration, loaded from environment variables / `.env`."""

from __future__ import annotations

import os
import tempfile
from functools import lru_cache
from pathlib import Path

from typing import Any

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Persistence -------------------------------------------------------
    database_url: str = f"sqlite+aiosqlite:///{(BACKEND_DIR / 'alpha_scanner.db').as_posix()}"
    redis_url: str | None = None  # e.g. redis://localhost:6379/0 ; None -> in-memory fallback
    # Redis ACL sign-in (docs/security/REDIS_ACL.md): this process's Redis user and a file holding its password (a
    # compose secret under /run/secrets). The password is never put in the environment or in REDIS_URL; it is added
    # to the connection by redis_dsn(). Both unset = REDIS_URL as given (local development, CI).
    redis_username: str | None = None
    redis_password_file: str | None = None

    # --- Scanner loop ------------------------------------------------------
    scan_interval_seconds: int = 60
    # Graceful stop (app/shutdown.py): trades in flight get this long to finish after SIGTERM, then the tasks are
    # cancelled and get `cleanup` seconds to close. Keep the sum under the worker's compose stop_grace_period.
    worker_stop_grace_seconds: float = 20.0
    worker_stop_cleanup_seconds: float = 10.0
    chains: list[str] = Field(default_factory=lambda: ["solana", "ethereum", "base", "bsc"])
    min_liquidity_usd: float = 10_000.0
    min_volume_1h_usd: float = 5_000.0
    max_tokens_per_cycle: int = 120          # hard cap on tokens sent to security APIs per cycle
    security_cache_ttl_seconds: int = 1_800  # security data changes slowly; re-check every 30 min
    http_timeout_seconds: float = 15.0

    # --- Signals -----------------------------------------------------------
    live_signal_min_score: int = 75
    signal_cooldown_seconds: int = 3_600     # don't re-emit the same token more than once per hour
    redis_signal_channel: str = "alpha:signals"

    # --- Smart money -------------------------------------------------------
    smart_wallets_file: Path = BACKEND_DIR / "data" / "smart_wallets.json"
    # Auto-discovery: a wallet becomes "smart" when it was a top holder at signal time of at least
    # MIN_WINS tokens that later rallied >= WIN_GAIN_PCT, with a win rate >= MIN_WIN_RATE across all
    # signalled tokens it held. Wallets seen in too many tokens are infrastructure, not traders.
    smart_auto_enabled: bool = True
    smart_auto_interval_minutes: int = 30
    smart_auto_lookback_days: int = 14
    smart_auto_win_gain_pct: float = 50.0
    smart_auto_min_wins: int = 2
    smart_auto_min_win_rate: float = 0.5
    smart_auto_max_appearances: int = 40
    smart_auto_max_holder_pct: float = 20.0   # bigger holders are usually dev / team wallets
    smart_activity_check_enabled: bool = True # reject bot / program / contract addresses before adding them

    # Direct on-chain holdings check of tracked wallets (free public RPCs; override with your own)
    holdings_check_enabled: bool = True
    holdings_min_usd: float = 100.0
    holdings_max_accounts: int = 4_000          # per chain per cycle
    holdings_timeout_seconds: float = 20.0
    holdings_min_interval_seconds: float = 0.25  # between RPC requests
    # Solana RPC for the holdings check; defaults to LIVE_RPC_URL (Helius), then SOLANA_RPC_URL. The public
    # mainnet-beta endpoint answered 429 every few cycles (2026-11-24), so wallets went unchecked.
    holdings_solana_rpc_url: str | None = None
    solana_rpc_url: str = "https://api.mainnet-beta.solana.com"
    evm_rpc_urls: dict[str, str] = Field(default_factory=lambda: {
        "ethereum": "https://ethereum-rpc.publicnode.com",
        "base": "https://base-rpc.publicnode.com",
        "bsc": "https://bsc-rpc.publicnode.com",
    })

    gecko_discovery_every_cycles: int = 3        # GeckoTerminal trending/new lists: 8 calls -> every 3rd cycle

    # Paper trading (simulation only, no real money)
    paper_enabled: bool = True
    paper_interval_seconds: int = 60            # signals and anything not handled faster below
    # Closer to live (2026-11-21): wallet buys are entered a few seconds after the trade at the market price then
    # (Jupiter, never below the wallet's own price), and open positions are re-priced every few seconds.
    paper_entry_seconds: float = 3.0
    paper_exit_seconds: float = 10.0
    paper_live_prices: bool = True
    # 2026-11-26: on the same 53 DULX3e coins the live bot opened a median 24 s after paper and paid ~28% more, so
    # paper showed +54% a trade where live made +2.5%. A copy trade now waits this long, then fills at the market
    # price of the next exit pass (every paper_exit_seconds: ~20-30 s in all), never below the wallet's price. 0: off
    paper_copy_delay_seconds: float = 20.0

    # Wallet scout (app/wallet_scout.py): find -> strict filter -> 3-day realistic paper trial -> suggest.
    # Off until turned on: it spends Helius credits (one run a day, capped).
    scout_enabled: bool = False
    scout_hour_utc: int = 6
    scout_max_calls: int = 400                 # Helius calls per daily run
    scout_history_pages: int = 8               # up to 800 swaps per wallet, stopping once SCOUT_MIN_DAYS is covered
    scout_lookback_days: int = 3               # winners from this many days back
    scout_min_hits: int = 2                    # bought early in at least this many winners
    scout_max_trials: int = 4                  # wallets on paper trial at once (each is polled by the tracker)
    scout_trial_days: float = 3.0
    scout_min_days: float = 3.0                # history the strict filter needs
    scout_max_swaps_per_day: float = 150.0
    scout_min_closed: int = 15
    scout_min_profit_factor: float = 1.3
    scout_min_win_rate: float = 40.0
    scout_min_hold_minutes: float = 5.0
    # from arXiv 2601.08641 (smart-money copy trading): the average return per trade must be statistically above
    # zero and not driven by a few lottery wins, and the wallet must still be trading
    # Real-money curve trades (app/curve_live.py): an account with a curve_strategy buys that rule's signals
    live_curve_max_signal_age_s: float = 8.0     # a signal older than this is too late to buy
    live_curve_max_chase_pct: float = 15.0       # pay at most this much above the price at the paper decision
    live_curve_fast: bool = True                 # curve trades: PumpPortal straight away (no Jupiter compare),
    # stop / exit on the paper engine's live curve price at once (no 3 s check, no second reading)
    scout_min_tstat: float = 1.645
    scout_max_ret_std: float = 1.0               # std of per-trade return (1.0 = 100 %)
    scout_max_idle_hours: float = 72.0
    scout_trial_min_trades: int = 5
    paper_size_usd: float = 100.0
    paper_slippage_pct: float = 1.5             # charged on entry AND exit (pump.fun fee + slippage)
    # gas per Ethereum swap for costs=True paper strategies (signal_eth). 2026-11-25: 0.17 gwei, ETH $1,648, so a
    # ~250k-gas aggregator swap ~$0.07; $0.50 leaves room for gas spikes, a priority fee and the token approval
    paper_eth_gas_usd: float = 0.5
    # Ethereum signal trader (app/eth_trader.py, user's request 2026-11-29): the signal_eth_rt rule as a dry run or
    # for real money. off | dry | live. live needs ETH_PRIVATE_KEY; both need ETH_RPC_URL (Ethereum mainnet)
    eth_trader_mode: str = "off"
    eth_rpc_url: str | None = None
    eth_private_key: str | None = None
    eth_send_url: str = "https://rpc.flashbots.net/fast"   # Flashbots Protect: transactions stay out of the mempool
    # tried in order when ETH_SEND_URL refuses a transaction (2026-12-12: Flashbots "mev-share service error"); keep
    # these private relays too (MEV Blocker), so a swap never falls back to the public mempool
    eth_send_fallback_urls: list[str] = Field(default_factory=lambda: ["https://rpc.mevblocker.io"])
    eth_trade_usd: float = 50.0
    eth_max_open_usd: float = 200.0
    eth_max_daily_loss_usd: float = 100.0
    eth_min_score: int = 80
    eth_max_roundtrip_pct: float = 5.0
    eth_max_tax_pct: float = 5.0
    eth_tp_pct: float = 50.0
    eth_sl_pct: float = -25.0
    eth_max_hold_minutes: float = 360.0
    eth_slippage_bps: int = 300
    eth_min_priority_gwei: float = 0.1     # floor on the tip (~$0.04 a swap): the node once suggested 7 wei
    # Signed only when the aggregator's router is one of these (lower case). KyberSwap MetaAggregationRouterV2.
    # A compromised or spoofed aggregator answer can otherwise name any contract, value and calldata to sign.
    eth_router_allowlist: list[str] = Field(default_factory=lambda: ["0x6131b5fae19ea4f9d964eac0408e4408b66337b5"])
    # Unknown is not safe: no honeypot verdict from the security APIs -> no real-money buy (false: old behaviour)
    eth_require_known_security: bool = True
    # skip a coin whose creator / owner can move anyone's coins with no approval (transferFrom simulated with eth_call):
    # 2026-12-12 a copycat CALYPSO took the bot's coins a minute after the buy; 12 of 35 coins the signal_eth_rt paper
    # traded have that backdoor, and their creators had used it on 10 to 70 wallets each
    eth_skip_takeable: bool = True
    eth_usd_sane_min: float = 200.0               # an ETH price outside this range is a broken quote: no trade
    eth_usd_sane_max: float = 100_000.0
    eth_check_seconds: float = 20.0
    # no stop / time sale on a KyberSwap quote under this share of the market value (DexScreener), for up to this long
    eth_guard_ratio: float = 0.5
    eth_guard_max_minutes: float = 60.0
    # daily Telegram report, each trade next to the same signal_eth_rt paper trade (app/eth_report.py); 6 UTC = 8:00 Cairo
    eth_report_enabled: bool = True
    eth_report_hour_utc: int = 6
    paper_eth_quotes: bool = True             # signal_eth_rt asks KyberSwap for a round-trip quote before each entry
    paper_no_price_minutes: int = 60            # no market price this long: close at last known price
    # wallet_mirror copies these tracked wallets (buy with them, sell the same share when they sell).
    # Empty = every tracked wallet.
    paper_mirror_wallets: list[str] = Field(default_factory=list)
    paper_mirror_max_hold_hours: int = 24 * 7

    # Paper sniper (app/sniper.py): new pump.fun tokens, simulated only. Off until turned on.
    sniper_paper_enabled: bool = False
    sniper_size_usd: float = 30.0
    sniper_latency_s: float = 2.0                # our assumed delay from decision to a landed buy
    sniper_fee_pct: float = 1.0                  # pump.fun fee, each way
    sniper_slippage_pct: float = 2.0             # each way
    sniper_tp_pct: float = 50.0
    sniper_sl_pct: float = -30.0
    sniper_max_hold_s: float = 300.0
    sniper_sample_every: int = 10                # snipe_all: every Nth new token
    sniper_max_dev_buy_sol: float = 3.0          # creator bought more than this at launch: skip
    sniper_skip_mayhem: bool = True              # pump.fun "mayhem mode" tokens (agent-driven price): skip
    sniper_window_s: float = 20.0                # snipe_momentum: decide within this many seconds of launch
    sniper_min_buyers: int = 5
    sniper_min_net_sol: float = 3.0
    sniper_max_open: int = 60
    sniper_momentum_enabled: bool = False        # snipe_momentum (counts buys): off since 2026-11-23, it lost and
                                                 # many small trades predict graduation worse (arXiv 2602.14860)
    sniper_fast_tp_pct: float = 25.0             # snipe_fast_tp: take profit here...
    sniper_fast_trail_pct: float = 15.0          # ...or sell once the price is this % below its high

    # Paper graduation trades (app/grad.py): pump.fun tokens right after they move to PumpSwap. Simulated only.
    grad_paper_enabled: bool = False
    grad_size_usd: float = 30.0
    grad_latency_s: float = 2.0                  # our assumed delay from decision to a landed buy
    grad_fee_pct: float = 1.0                    # PumpSwap fee + priority/tip, each way
    grad_slippage_pct: float = 1.5               # each way
    grad_sl_pct: float = -20.0
    grad_tp1_pct: float = 20.0                   # sell GRAD_TP1_FRAC here...
    grad_tp1_frac: float = 0.5
    grad_tp2_pct: float = 50.0                   # ...and the rest here
    grad_max_hold_s: float = 1800.0
    grad_confirm_s: float = 60.0                 # grad_confirm: look this long after the migration...
    grad_confirm_min_pct: float = 5.0            # ...and buy only if the price is up at least this much
    grad_max_open: int = 40

    # Paper pre-graduation trades (app/curve.py): buy late on the pump.fun bonding curve, sell at graduation.
    # paper trades in new pump.fun coins on a custom pair (stocks, BTC / ETH, metals, other pump coins): app/pair_curve.py
    pair_paper_enabled: bool = False
    pair_rpc_url: str | None = None              # Solana RPC for the curve / mint reads; default LIVE_RPC_URL, SOLANA_RPC_URL
    pair_kinds: str = "stock,crypto,meme"        # which quotes to trade: stock / crypto (BTC, ETH, metals) / meme
    pair_skip_usdc: bool = True                  # USDC-paired coins are ordinary launches: not traded
    pair_size_usd: float = 50.0
    pair_latency_s: float = 2.0                  # our assumed delay from decision to a landed buy
    pair_poll_s: float = 2.0                     # curve reads of held coins this often
    pair_protocol_fee_pct: float = 0.95          # pump.fun's protocol fee on a custom-pair curve, each way
    pair_creator_fee_pct: float = 0.30           # creator fee when the curve doesn't set its own
    pair_swap_cost_pct: float = 1.0              # USD -> quote and quote -> USD (Jupiter swap + slippage), each way
    pair_grad_exit_extra_pct: float = 3.0        # graduation exit: the real sale is in the fresh PumpSwap pool
    pair_tp_pct: float = 300.0                   # user's choice 2026-12-14
    pair_sl_pct: float = -50.0
    pair_max_hold_s: float = 7200.0
    pair_max_open: int = 30
    pair_max_depth: int = 2                      # quote chains: 0 = listed quote, 1+ = quote is itself a pump coin
    pair_max_launch_pct: float = 10.0            # skip if this % of the supply was already bought at our read
    pair_max_creator_launches: int = 3           # skip a creator's 4th+ coin within 24 h
    pair_telegram: bool = True                   # Telegram note on each paper buy / sell
    # paper $5 in new pump.fun coins, capital back at +100 %, the rest to 70 % of the curve (app/coin5.py)
    coin5_paper_enabled: bool = False
    coin5_all_enabled: bool = True               # coin5_all: every new coin
    coin5_filtered_enabled: bool = True          # coin5_filtered: entry at 10-15 % of the curve with filters
    coin5_rpc_url: str | None = None             # curve reads; default PAIR_RPC_URL, LIVE_RPC_URL, SOLANA_RPC_URL
    coin5_holders_rpc_url: str | None = None     # coin history (Helius); default LIVE_RPC_URL
    coin5_size_usd: float = 5.0
    coin5_sample_every: int = 1                  # coin5_all: every Nth new coin (1 = all)
    coin5_latency_s: float = 2.0
    coin5_poll_s: float = 3.0
    coin5_fee_pct: float = 1.25                  # pump.fun fee (protocol + creator), each way
    coin5_slippage_pct: float = 1.0              # others' trades in the same block, each way
    coin5_tx_cost_usd: float = 0.10              # priority + base fee per transaction
    coin5_grad_exit_extra_pct: float = 3.0
    coin5_tp_pct: float = 100.0                  # take the capital back here
    coin5_exit_progress_pct: float = 70.0        # sell the rest at this % of the curve
    coin5_idle_s: float = 2700.0                 # no capital back within 45 min: sell all
    coin5_max_hold_s: float = 21600.0            # the rest, at most 6 h
    coin5_max_open: int = 2000
    coin5_max_watch: int = 4000
    coin5_watch_s: float = 1200.0                # filtered: must reach the entry window within 20 min of launch
    coin5_entry_min_pct: float = 10.0
    coin5_entry_max_pct: float = 15.0
    coin5_min_holders: int = 15
    coin5_max_dev_pct: float = 5.0
    coin5_max_top1_pct: float = 8.0
    coin5_max_sniper_pct: float = 10.0
    coin5_max_launch_pct: float = 10.0
    coin5_max_creator_launches: int = 3
    coin5_fresh_enabled: bool = True             # coin5_fresh: creator's first coin with 15+ buyers
    coin5_fresh_min_buyers: int = 15
    coin5_fresh_window_s: float = 10.0           # count buyers from the entry time until this long after the create
    coin5_fresh_creator_window_s: float = 86400.0
    coin5_fresh_warmup_s: float = 3600.0         # no creator history loaded at start: wait this long
    coin5_telegram: bool = False                 # one note per sale; off: coin5_all opens hundreds an hour
    curve_paper_enabled: bool = False
    curve_feed: str = "auto"                     # auto / helius / hybrid / pumpportal (see app/curve.py)
    curve_pp_from_pct: float = 50.0              # hybrid: stream a token from PumpPortal once this far along
    curve_size_usd: float = 30.0
    curve_latency_s: float = 2.0                 # our assumed delay from decision to a landed buy
    curve_fee_pct: float = 1.0                   # pump.fun fee + priority/tip, each way
    curve_slippage_pct: float = 2.0              # each way
    curve_grad_exit_extra_pct: float = 3.0       # graduation exit: the real sale is in the fresh PumpSwap pool
    curve_tp_pct: float = 0.0                    # 0 = no take profit: hold for graduation
    curve_sl_pct: float = -25.0
    curve_max_hold_s: float = 3600.0
    curve_max_open: int = 40
    curve_max_watch: int = 800                   # curves subscribed on Helius at once
    curve_prune1_s: float = 120.0                # unwatch a token still under CURVE_PRUNE1_PCT after this long...
    curve_prune1_pct: float = 10.0
    curve_prune2_s: float = 900.0                # ...or under CURVE_PRUNE2_PCT after this long
    curve_prune2_pct: float = 40.0
    curve_max_watch_s: float = 7200.0
    curve_copycat_window_s: float = 1800.0       # a coin named like one launched this recently is a copycat
    curve_skip_mayhem: bool = True
    # curve_70_half / curve_70_trail (user's rule 2026-11-23): $10, no stop loss, half at 2x, then a stop at entry
    curve_half_size_usd: float = 10.0
    curve_trail_pct: float = 30.0                # trail: after graduation, sell the rest 30% below its high
    curve_trail_max_hold_s: float = 7200.0       # trail: sell whatever is left after this long
    curve_trail_price_seconds: float = 3.0       # trail: Jupiter price of graduated coins this often

    # Live copy trading (REAL money, Solana via Jupiter). Off unless LIVE_MODE=live AND a key is set.
    #   off     nothing runs
    #   dry     quotes real Jupiter routes and logs what it would do; never signs or sends
    #   live    signs and sends swaps from LIVE_PRIVATE_KEY's wallet
    live_mode: str = "off"
    live_private_key: str | None = None          # base58 secret key or JSON byte array; set by the owner only
    live_wallets: list[str] = Field(default_factory=list)   # Solana wallets to copy
    live_size_usd: float = 30.0                  # per buy
    live_max_open_usd: float = 100.0             # total cost of open positions never exceeds this
    live_max_daily_loss_usd: float = 50.0        # realized loss in 24h above this: pause new buys
    # The owner's price orders (/live, Orders tab; app/orders.py): buy a coin once it reaches a price
    live_orders_enabled: bool = True
    live_orders_check_seconds: float = 2.0
    live_order_max_over_pct: float = 5.0         # default: never pay more than the trigger + this %
    live_slippage_bps: int = 1_500               # 15%: memecoins move fast; the quote's minimum out still applies
    live_slippage_bps_unconditional: int = 2_500 # 25% first try for LIVE_UNCONDITIONAL_WALLETS (fresh launches)
    # Pre-signing transaction check (app/tx_guard.py, audit R1): limits for what a built swap may contain
    live_tx_max_priority_fee_sol: float = 0.01      # priority fee (CU price x limit) a swap may set
    live_tx_max_ata_creates: int = 4                # token accounts (ours only) a swap may create
    live_tx_extra_programs: list[str] = Field(default_factory=list)   # more top-level programs to allow
    live_tx_simulate_jupiter: bool = True           # simulate Jupiter swaps and check the balance changes
    # Dry runs rehearse the Jupiter path (docs/security/JUPITER_DRY_REHEARSAL.md): a dry account with a wallet
    # address has its quote checked, the swap built by Jupiter, the H1 minimum bound and the transaction validated
    # exactly as in live mode, then stops: nothing is signed, nothing is sent (sendTransaction is refused outright
    # outside live mode). A refusal fails the dry trade as it would fail the live one.
    live_dry_rehearse_jupiter: bool = True
    # Independent quote check (app/quote_check.py, follow-up to H1): a Jupiter quote is compared with prices that do
    # not come from Jupiter (the coin's own curve / pool reserves read over our RPC, DexScreener, GeckoTerminal)
    # before the swap is built. off | shadow (log only, the default until the owner reviews its verdicts) | enforce
    live_quote_check: str = "shadow"
    live_quote_check_buy_max_dev_bps: int = 1_500      # entry: quote at most 15 % below the references' estimate
    live_quote_check_sell_max_dev_bps: int = 2_500     # exit: 25 % (being stuck in a falling coin also costs)
    live_quote_check_max_over_bps: int = 5_000         # quote 50 % ABOVE every reference: a reference or quote is off
    live_quote_check_ref_disagree_bps: int = 2_000     # references more than 20 % apart: refuse (stale / manipulated)
    live_quote_check_max_ref_age_s: float = 30.0
    live_quote_check_min_liquidity_sol: float = 5.0    # an index (chart) price on less than this is not evidence
    live_quote_check_max_liquidity_share: float = 0.2  # a trade above 20 % of the quote-side liquidity is refused
    live_quote_check_budget_per_minute: int = 30       # per reference provider (DexScreener, RPC); Gecko: shared budget
    live_quote_check_timeout_s: float = 3.0
    # enforce, exits only: a sell that could not be VERIFIED (too few references, a provider down, over budget, the
    # check not running) still goes, with a warning; a sell quote SHOWN to be too low is always refused. Being stuck
    # in a falling coin costs more than an unverified exit, and the quote's on-chain minimum (H1) still binds.
    live_quote_check_exit_fail_open: bool = True
    pumpportal_fee_max_pct: float = 1.0             # PumpPortal's fee (0.5% today) may be at most this
    live_max_slippage_bps: int = 5_000           # retries after a slippage failure widen up to this (50%)
    live_priority_fee_lamports: int = 1_000_000  # cap on priority fee per swap (0.001 SOL)
    # Buy pump.fun / PumpSwap tokens through PumpPortal's transaction API instead of Jupiter (user's choice
    # 2026-11-21: ~0.5% PumpPortal fee for skipping the shared Jupiter queue). Sells stay on Jupiter.
    live_direct_pump_buys: bool = False
    live_direct_priority_fee_sol: float = 0.0005
    # Helius Sender for PumpPortal trades (app/live.py with_tip): staked connection, tip added to the transaction
    live_sender: bool = True
    live_sender_url: str = "https://sender.helius-rpc.com/fast"
    live_sender_swqos_only: bool = True             # one staked path, min tip 0.000005 SOL (all paths: 0.001 SOL)
    live_sender_tip_sol: float = 0.00005
    # our own pump.fun curve transactions (app/pump_tx.py) instead of asking PumpPortal for one (~0.4 s); every one
    # is simulated first, and PumpPortal takes over for a coin whose transaction the simulation refuses
    live_local_pump_tx: bool = True
    live_direct_slippage_cap_pct: float = 15.0      # direct buys with a chase limit: slippage at most this
    live_direct_retry_slippage_pct: float = 40.0    # one retry when PumpPortal's own slippage check fails (6004)
    live_direct_max_overspend_pct: float = 3.0      # simulated cost above the entry size: rebuild smaller / use Jupiter
    # Best route (user's request 2026-11-23: buy where it's cheapest, sell where it pays most, fees included):
    # pump coins are priced on PumpPortal (simulated: exact, its 0.5% fee and priority fee included) and on
    # Jupiter (every pool, split routes) at the same time; the better one after fees is sent.
    live_best_route: bool = True
    live_best_route_sells: bool = True
    live_best_route_wait_seconds: float = 1.5       # a ready PumpPortal buy waits at most this for Jupiter's quote
    live_best_route_margin_pct: float = 0.3         # switch only when the other route is better by more than this
    live_jupiter_fee_estimate_sol: float = 0.0005   # network + priority fee a Jupiter swap adds (not in its quote)
    live_min_liquidity_usd: float = 10_000.0
    # Skip a copy buy when the live quote's price per token is more than this % above the price recorded with
    # the leader's buy (we would be buying the leader's pump). None = no limit.
    live_max_chase_pct: float | None = 10.0
    # Tokens the bot never buys, on any account (comma-separated mints). User's list, 2026-11-21:
    # PUMP (pump.fun's own token) and TTWO: leaders trade them all day, we only lose on fees.
    live_blocked_mints: str = ("pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn,"   # PUMP
                               "TTWofwAge91oFhZs7kpQdyrVRkmevgM88xijGvQFbKo,"   # TTWO
                               "SQQQAa3gUxgnqcEsdjPA4RQNQBgB97TnG2hJhk2WaGE,"   # SQQQ (added 2026-11-21)
                               "ANTBTZQ1EUuTxUs3tfeampxdqTWPHmwyJmcWj4xoAyNe")   # ANT (added 2026-11-21)
    live_max_chase_pct_no_checks: float | None = 300.0   # same guard for "no checks" leaders: never buy
                                                 # more than this % above the leader's price
    # When the leader sells, also sell the same share of tokens the owner bought by hand in the trading wallet
    live_sell_manual_with_leader: bool = True
    # Watch the copied wallets over LIVE_RPC_URL's WebSocket (~1 s) instead of waiting for the tracker's poll
    live_fast_detection: bool = True
    # Copy these leaders' buys only when they open a token they did not hold before (no add-ons / DCA)
    live_new_tokens_only_wallets: list[str] = Field(default_factory=list)
    # Copy these leaders with no per-trade conditions: no liquidity minimum, chase limit or scanner check, and the
    # tracker records all their trades (no $ minimum). Account limits (budget, daily loss, SOL, pause) still apply.
    live_unconditional_wallets: list[str] = Field(default_factory=list)
    # Scanner check before every copy buy (RugCheck + DexScreener, scored like the scanner); see app/screen.py
    live_screen_enabled: bool = True
    live_min_alpha_score: int | None = 70
    live_max_top10_pct: float = 50.0
    live_screen_fail_closed: bool = True          # check unavailable -> skip the buy
    live_sol_reserve: float = 0.02               # SOL kept back for fees
    live_interval_seconds: float = 3.0
    live_fast_commitment: str = "processed"      # WebSocket notifications: "processed" arrives ~0.5-1 s before "confirmed"
    live_fast_fetch_seconds: float = 3.0          # wait at most this long for a notified transaction to confirm
    pumpportal_api_key: str | None = None         # PumpPortal data API key (account-trade stream); never logged
    live_fast_pumpportal: bool = True             # use PumpPortal's stream next to Helius when a key is set
    # Prices of pump.fun / PumpSwap positions from PumpPortal's trade stream (app/pump_prices.py), before
    # Jupiter / DexScreener. Billed per event (0.01 SOL / 10,000), so only coins being checked are streamed.
    live_pump_prices: bool = False
    live_pump_prices_max_coins: int = 15          # at most this many coins subscribed at once
    live_pump_prices_keep_seconds: float = 60.0   # unsubscribe a coin nobody asked a price for this long
    live_pump_prices_max_age_seconds: float = 90.0  # older last trade: use Jupiter / DexScreener instead
    # Complete prices from the chain (app/pool_prices.py): Helius pushes every change of a coin's bonding curve
    # or PumpSwap pool vaults. Replaces the PumpPortal feed above, which misses most trades (1 of 7 seen).
    live_pool_prices: bool = False
    live_pool_prices_max_coins: int = 20
    live_pool_prices_keep_seconds: float = 60.0
    # PumpSwap coins too: the canonical pool's vaults plus its virtual quote reserve (app/pool_prices.py). On since
    # 2026-11-23: with the virtual reserve it reads +0.9..1.8 % from Jupiter (the fee); the vaults alone were 49-93 %
    # low, which is why it was off before. Bonding-curve coins are exact.
    live_pool_prices_amm: bool = True
    loop_freeze_log_seconds: float = 1.0          # worker event loop blocked this long: logged (app/loop_watch.py)
    loop_debug: bool = True                       # asyncio debug: names the step that blocked (small overhead)
    # Compare open positions with the wallet's real token balance this often; tokens sold by hand (Phantom)
    # are found in the wallet's on-chain history and booked with what they really sold for
    live_reconcile_seconds: float = 120.0
    live_held_snapshot_seconds: float = 15.0     # list of the wallet's coins reused this long (leader sells of
    # coins we don't hold then cost no balance read); a hand buy younger than this can miss one leader sell
    # Once a position is up this much (100 = 2x), sell just enough to get its cost back; the rest (pure profit)
    # stays until the leader sells. None = off
    live_take_capital_at_pct: float | None = 100.0
    live_trim_cap_pct: float | None = 50.0       # at the take-capital target, sell up to this % of the coins
                                                 # (the user's rule: 50% at 2x); None = sell what repays the cost
    live_copy_trims: bool = False                # copy the leader's partial sells (up to live_trim_cap_pct)?
                                                 # off: only its full exit sells the rest
    live_follow_after_trim: bool = True          # the user's rule: a partial sell by the leader before 2x is
                                                 # copied and the position then follows all its sells (no 50% at
                                                 # 2x); with no partial sell first: 50% at 2x, rest on full exit
    live_bag_waits_for_full_exit: bool = True    # once the capital is back, leader trims are ignored: the rest
                                                 # is sold only when the leader sells everything
    live_book_hand_buys: bool = True             # buys made by hand of a token the bot holds join its position
    live_adopt_hand_buys: bool = True            # tokens bought by hand that the bot doesn't hold: tracked as a
                                                 # "manual" position (capital out at the take-capital target)
    live_adopt_lookback_hours: float = 24.0      # how far back a hand buy can be to be adopted
    live_take_capital_check_seconds: float = 2.0    # how often open positions are priced for take-capital
    live_take_capital_fast_from: float = 0.5       # within this share of the target (1.5x for +100%):
                                                   # price from Jupiter too (faster than DexScreener)
    live_take_capital_strong: float = 1.15         # this far past the target, one reading is enough
    # Hold-only tokens (by mint, never by name: fake "SOL"/"ETH" tokens are everywhere). The bot copies their buys
    # but never sells them by itself: not when the leader sells, not to take the capital, not at max hold.
    # Selling by hand (page / Telegram) still works.
    live_hold_mints: list[str] = Field(default_factory=lambda: [
        "So11111111111111111111111111111111111111112",    # SOL (wrapped)
        "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs",   # ETH on Solana (Wormhole / Portal)
        "TTWofwAge91oFhZs7kpQdyrVRkmevgM88xijGvQFbKo",    # TTWO
    ])
    # Per-wallet "quick exit" switch (off by default; the user's 2x rule otherwise): sell everything at
    # +TP, at -SL, after the time limit, or on the wallet's first sell (like the paper wallet_follow)
    live_quick_tp_pct: float = 50.0
    live_quick_sl_pct: float = -25.0
    # copied wallets in the normal mode (not quick exit): sell everything once the price is this far under our
    # average entry (user's rule, 2026-11-23); None = no stop, only the leader's sells / 2x / max hold
    live_copy_sl_pct: float | None = -25.0
    live_quick_max_hold_minutes: float = 360.0
    live_quick_check_seconds: float = 3.0        # quick-exit price check (one Jupiter call for all of them)
    live_max_hold_hours: int = 24 * 7            # sell everything after this even if the leader still holds
    live_time_stop_minutes: float | None = None  # off (user's choice). Set N to sell positions whose capital
                                                 # is not back N minutes after the buy
    live_rpc_url: str | None = None              # defaults to SOLANA_RPC_URL
    jupiter_api_url: str = "https://lite-api.jup.ag"
    # Jupiter Developer Platform key (developers.jup.ag/portal). Set: trades, quotes and the bot's price checks go to
    # api.jup.ag with it (lite-api.jup.ag is being phased out). JUPITER_RPS = the plan's requests per second
    # (Free 1, Developer 10, Launch 50, Pro 150); the bot stays under it. Without a key: lite-api, ~1 call per 1.1 s
    jupiter_api_key: str | None = None
    jupiter_rps: float | None = None
    # Extra trading wallets copying the same leaders with their own budget, e.g.
    # LIVE_ACCOUNTS=[{"name": "big", "size_usd": 50, "max_open_usd": 500, "max_daily_loss_usd": 250}]
    # Each one's key goes in LIVE_PRIVATE_KEY_<NAME> (LIVE_PRIVATE_KEY_BIG); without it the account stays idle.
    live_accounts: list[dict[str, Any]] = Field(default_factory=list)
    # Fernet key that encrypts private keys of accounts made on the /accounts page (generate one with
    # python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"). Keep a copy:
    # without it those wallets can't be used. Unset = new accounts can't be created from the page
    live_key_encryption_key: str | None = None
    # Versioned keys (rotation, docs/security/SECURITY_ARCHITECTURE.md): LIVE_KEY_ENCRYPTION_KEY is key id "v1".
    # More keys as JSON {"v2": "<fernet key>"}; LIVE_KEY_ENCRYPTION_KEY_ID picks the one new secrets are written
    # with. Old secrets keep decrypting with their own key until `python -m app.admin_tools rotate-keys --apply`.
    live_key_encryption_keys: dict[str, str] = Field(default_factory=dict)
    live_key_encryption_key_id: str = "v1"
    live_accounts_reload_seconds: float = 30.0   # how often the worker picks up account edits
    live_dashboard_password: str | None = None
    # Registered users (/login, /me). Off = no sign-ups and no user logins
    users_enabled: bool = True
    users_registration_open: bool = True          # new sign-ups (they still wait for the operator's approval)
    user_session_days: int = 14
    site_url: str = "https://scanner.da3m.io"     # for links in reset messages
    # Password-reset email through Resend (https://resend.com). Unset = the link goes to the operator on Telegram
    resend_api_key: str | None = None
    email_from: str = "Sirb <no-reply@da3m.io>"
    password_reset_minutes: int = 60
    withdraw_lock_hours: int = 24                 # after a password reset or a 2FA reset/removal
    withdraw_address_cooldown_hours: int = 24     # a newly allowlisted address is usable after this long
    withdraw_max_addresses: int = 20
    auth_cookie_secure: bool = True               # HTTPS only; set false for local http development
    # --- Security hardening (docs/security) ---------------------------------
    # Failed-attempt counters (passwords, two-step codes, coupons) live in Redis when REDIS_URL is set, so every
    # process shares them. If Redis is set but unreachable, sign-in and money endpoints answer 503 instead of
    # letting unlimited guesses through (fail closed).
    rate_limit_fail_closed: bool = True
    # Admin pages and the admin API need an admin session signed in with a second factor (two-step code or passkey).
    # An admin without two-step codes can still sign in and turn them on (account menu); recovery when the phone
    # is lost: `python -m app.admin_tools reset-2fa <email>` from the server shell.
    admin_require_2fa: bool = True
    # Two-step recovery codes (app.recovery): single-use codes that stand in for the authenticator at sign-in and
    # for turning two-step codes off when the phone is lost. A new set needs a session signed in with a second
    # factor no longer ago than this, plus the password and a current authenticator code.
    recovery_code_count: int = 10
    recovery_recent_auth_minutes: int = 15
    # Proxies allowed to set X-Real-IP / X-Forwarded-For. Anyone else's header is ignored (spoofed IPs would
    # otherwise dodge the per-IP limits). Loopback and private ranges cover nginx on the host and Docker.
    trusted_proxies: list[str] = Field(default_factory=lambda: [
        "127.0.0.1/32", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"])
    # Hard ceilings checked right before anything is signed (app/risk.py). They sit at or above every limit the
    # pages already allow, so they change no strategy; they stop a bad value (NaN, a typo, a bug) from spending.
    risk_max_trade_usd: float = 100_000.0
    risk_max_slippage_bps: int = 9_900
    risk_max_withdraw_sol: float = 100_000.0
    risk_sol_usd_min: float = 5.0                 # a SOL price outside this range is a broken quote (billing)
    risk_sol_usd_max: float = 10_000.0
    # Telegram: user ids allowed to sell / pause from TELEGRAM_CHAT_ID when that chat is a group or channel.
    # Empty: in a group, money commands are refused (any member could press the buttons).
    telegram_owner_user_ids: list[str] = Field(default_factory=list)
    # Defaults for a newly approved user's account
    user_default_size_usd: float = 10.0
    user_default_open_usd: float = 100.0
    user_default_loss_usd: float = 50.0   # unlocks /live on the dashboard; unset = page disabled
    # Billing of users' accounts (first values only: the admin edits them on /admin, stored in the database).
    # Off until the admin turns it on and sets the wallet that receives the payments.
    billing_fee_usd: float = 59.0                 # fixed fee per month
    billing_profit_pct: float = 15.0              # share of the month's net profit above the high-water mark
    billing_trial_days: int = 7                   # free days after approval
    billing_grace_days: int = 3                   # unpaid this long after the period ends: new buys pause
    billing_interval_seconds: float = 600.0       # how often the worker creates and collects bills

    # Signal performance (GeckoTerminal candles; free API: 30 calls/min shared with the scanner)
    perf_interval_seconds: int = 300
    perf_max_calls_per_run: int = 15             # = 3 calls/min on average
    telegram_daily_report_hour: int | None = 8   # UTC hour for the daily performance summary; None = off

    # Buy alerts for wallets the operator tracks (/track in Telegram)
    tracker_enabled: bool = True
    tracker_interval_seconds: int = 30
    tracker_min_buy_usd: float = 100.0
    tracker_min_liquidity_usd: float = 5_000.0
    tracker_regroup_minutes: int = 60          # repeat buys of the same token inside this window: one alert
    tracker_max_evm_block_range: int = 1_000   # cap catch-up after downtime
    # getLogs without a contract address (any token sent to the wallet): publicnode refuses it; dRPC's free
    # tier allows it for ranges <= 100 blocks, so queries are split into TRACKER_EVM_LOG_SPAN chunks.
    # BSC: dRPC's public endpoint rate-limits 30s polling (429); 1rpc.io allows it with <= 50-block ranges.
    tracker_evm_rpc_urls: dict[str, str] = Field(default_factory=lambda: {
        "ethereum": "https://eth.drpc.org",
        "base": "https://base.drpc.org",
        "bsc": "https://1rpc.io/bnb",
    })
    tracker_evm_log_span: int = 100
    tracker_evm_log_spans: dict[str, int] = Field(default_factory=lambda: {"bsc": 50})  # per-chain override
    tracker_backoff_max_seconds: int = 600       # after a 429, pause that chain (60s, doubling, up to this)
    tracker_max_tx_per_poll: int = 25          # per Solana wallet
    tracker_solana_min_interval: float = 0.5   # seconds between Solana RPC calls (public RPC 429s faster)
    # Solana RPC for the wallet tracker; defaults to LIVE_RPC_URL (Helius), then SOLANA_RPC_URL (public, 429s)
    tracker_solana_rpc_url: str | None = None

    # Birdeye trader discovery (free "Standard" key: 30k CU/month, 30 CU per call, 1 req/s)
    birdeye_api_key: str | None = None
    birdeye_interval_minutes: int = 120
    birdeye_daily_call_budget: int = 30          # 30/day = 900/month, under the free 1,000
    birdeye_seed_limit: int = 50                 # chain-wide weekly PnL leaders per chain per day
    birdeye_seed_max_trades_week: int = 1_500    # more than this is a bot / market maker
    birdeye_seed_min_trades_week: int = 10       # fewer is a one-off flip (often an insider)
    birdeye_seed_min_realized_usd: float = 2_500.0
    birdeye_min_token_pnl_usd: float = 1_000.0   # min PnL on a winner token to become a candidate
    birdeye_min_win_rate: float = 0.55           # 30-day win rate to qualify
    birdeye_min_realized_usd_30d: float = 5_000.0
    birdeye_min_trades_30d: int = 20
    birdeye_max_trades_30d: int = 5_000
    birdeye_min_closed_positions: int = 5
    birdeye_min_unique_tokens: int = 5
    birdeye_reverify_days: int = 7

    # --- Optional API keys (all endpoints used work keyless at low volume) --
    goplus_access_token: str | None = None
    rugcheck_api_key: str | None = None

    # --- API server ----------------------------------------------------------
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:3000", "http://127.0.0.1:3000"])
    run_scanner_in_api: bool = False         # single-process MVP: run the worker loop inside the API
    active_window_minutes: int = 1_440       # tokens not rescanned within this window drop off the table
    ws_heartbeat_seconds: int = 25
    ws_poll_seconds: float = 1.5             # DB poll cadence when Redis is not configured

    # --- AI analyst (any OpenAI-compatible endpoint) -------------------------
    # OpenAI:  https://api.openai.com/v1
    # Gemini:  https://generativelanguage.googleapis.com/v1beta/openai/
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str | None = None
    llm_model: str = "gpt-4o-mini"
    llm_timeout_seconds: float = 20.0
    llm_max_tokens: int = 600
    # Provider-specific request fields, JSON. E.g. NVIDIA reasoning models answer far faster with
    # LLM_EXTRA_BODY={"chat_template_kwargs": {"enable_thinking": false}}
    llm_extra_body: dict[str, Any] = Field(default_factory=dict)
    ai_cache_ttl_seconds: int = 600
    ai_requests_per_minute: int = 10         # per client IP

    # --- Telegram --------------------------------------------------------------
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None      # channel / group / user that receives signals
    telegram_min_score: int = 80
    telegram_signal_alerts: bool = True       # false = Telegram sends only tracked-wallet buy/sell alerts
    telegram_trade_group_seconds: int = 45    # hold wallet alerts this long to merge same-token trades (0 = off)
    telegram_commands_enabled: bool = True   # /top, /token, /status via long polling
    # free questions to the bot, answered by Claude from the bot's data (app/assistant.py); owner chat only
    anthropic_api_key: str | None = None
    # off (the user's choice 2026-11-26): no AI; the bot answers the questions it knows (app/quick_answers.py)
    assistant_ai: bool = False
    price_alert_check_s: float = 30.0         # how often Telegram price alerts (/alert) are checked
    assistant_model: str = "claude-opus-5-5"
    assistant_daily_limit: int = 200          # questions a day, all chats
    assistant_memory_minutes: float = 30.0    # a chat's conversation is kept this long after its last question
    public_dashboard_url: str | None = None  # deep links in alerts, e.g. https://scanner.example.com

    # --- Alpha Intelligence V2 (research only; docs/intelligence) ------------------------------------
    # Everything here is OFF by default. Nothing in app/intel is read by the live trader, the paper engine or
    # the V1 score: it records point-in-time snapshots, measures outcomes and runs simulations, nothing else.
    intel_capture_enabled: bool = False          # snapshot every scanner candidate (rejected ones too)
    intel_capture_timeout_seconds: float = 20.0  # a capture batch that takes longer is dropped (scanner unaffected)
    intel_capture_max_per_cycle: int = 2_000     # candidates written per cycle at most
    intel_capture_every_n_cycles: int = 5        # all candidates every Nth cycle; event-producing ones every cycle
    intel_research_min_score: int = 50           # evaluated candidates at/above this get a tracked research event
    intel_negative_sample_rate: float = 0.05     # share of lower-scored candidates tracked too (recall estimates)
    intel_research_cooldown_seconds: int = 3_600 # one research event per token per hour (duplicate suppression)
    intel_outcomes_enabled: bool = False         # price follow-up of tracked events (DexScreener, budgeted)
    intel_outcome_interval_seconds: float = 60.0
    intel_outcome_max_tokens: int = 600          # tracked tokens priced per pass at most
    intel_outcome_requests_per_minute: int = 60  # DexScreener budget for this loop (their limit is 300/min)
    intel_shadow_enabled: bool = False           # experimental scores computed and stored, never acted on
    intel_retention_days: int = 90               # candidate observations / feature snapshots / price points
    intel_retention_signal_days: int = 365       # signal events, outcomes, backtests
    intel_backtest_max_events: int = 200_000     # bound on a single backtest's input
    intel_backtest_timeout_seconds: float = 300.0
    intel_backtest_max_concurrent: int = 1

    # Smart Money Intelligence V2 (Phase 3/4): shadow only, off by default (docs/intelligence/SMART_MONEY_V2.md).
    intel_sm_enabled: bool = False               # the shadow engine (registry, scores, graph, clusters, attribution)
    intel_sm_interval_seconds: int = 900
    intel_sm_run_timeout_seconds: float = 600.0
    intel_sm_rows_per_step: int = 2000           # rows read per step per pass (tracker trades, snapshots, entries)
    intel_sm_wallets_per_run: int = 200          # wallets evaluated per pass (least recently evaluated first)
    intel_sm_discovery_interval_minutes: int = 360
    intel_sm_discovery_max_per_run: int = 200    # new wallets per discovery run
    intel_sm_discovery_per_token: int = 10       # wallets taken per sampled token
    intel_sm_discovery_token_rate: float = 0.1   # outcome-blind hash sample of observed candidates
    intel_sm_discovery_max_tokens: int = 100
    intel_sm_early_fetch_tokens: int = 5         # tokens per run whose first buyers are fetched on chain
    intel_sm_sync_enabled: bool = False          # Solana RPC history sync of registry wallets
    intel_sm_sync_wallets_per_run: int = 20
    intel_sm_sync_max_calls: int = 400           # RPC calls per pass
    intel_sm_rpc_per_minute: int = 60            # shared RPC window (Redis) ...
    intel_sm_rpc_scanner_reserve: int = 30       # ... of which research may never take the last N
    intel_sm_history_days: int = 30              # history depth on the first sync
    intel_sm_history_pages: int = 5              # x 100 signatures
    intel_sm_max_tx_per_day: int = 500           # above this a wallet is not synced further (bot)
    intel_sm_graph_days: int = 30
    intel_sm_graph_max_moves: int = 200_000
    intel_sm_graph_max_edges: int = 50_000
    intel_sm_attribution_events: bool = True     # tracked wallet buys become research events (priced by outcomes)
    intel_sm_infra_addresses: list[str] = Field(default_factory=list)  # extra exchange / bridge / router addresses (never clustered)
    intel_sm_retention_days: int = 180           # wallet movements, edges, metrics, cluster snapshots
    intel_max_db_sessions: int = 2               # concurrent DB sessions all intel background work may hold
    # Research database pool (Phase 5): intel work uses its own small pool, never the scanner's, with server-side
    # limits so a slow research query is cancelled instead of holding locks or connections.
    intel_db_pool_size: int = 2                  # research connections (no overflow)
    intel_db_pool_timeout_s: float = 10.0        # wait for a research connection, then skip the step
    intel_db_statement_timeout_ms: int = 15_000  # PostgreSQL: cancel a research statement after this
    intel_db_lock_timeout_ms: int = 2_000        # PostgreSQL: never wait long on a lock the scanner holds
    intel_db_idle_tx_timeout_ms: int = 60_000    # PostgreSQL: end a research transaction left idle
    intel_batch_rows: int = 250                  # rows per research transaction (short transactions)
    intel_yield_ms: float = 4.0                  # research CPU slice before yielding the event loop
    intel_pause_ms: float = 20.0                 # pause between research batches (scanner goes first)
    # Early Discovery and Anti-Manipulation (Phase 5/6): research only, shadow, off by default
    intel_discovery_enabled: bool = False        # install the read-only tap on the curve / graduation feeds
    intel_early_enabled: bool = False            # run the early-discovery research engine
    intel_discovery_tap_max: int = 20_000        # bounded tap queue (oldest dropped and counted as a gap)
    intel_discovery_drain_max: int = 5_000       # items normalized per drain
    intel_discovery_drain_seconds: float = 2.0
    intel_early_interval_seconds: int = 30       # scoring / manipulation / lifecycle pass
    intel_early_tokens_per_pass: int = 300
    intel_early_first_buyers: int = 20           # first N observed buyers analysed
    intel_early_first_window_s: int = 300        # ... within this long of the first trade
    intel_early_signal_min_score: float = 65.0   # research signal threshold (shadow only)
    intel_early_max_risk: float = 60.0           # research signals above this manipulation risk are rejected
    intel_tick_max_per_minute: int = 3_000       # stored ticks per minute (the rest counted as a coverage gap)
    intel_tick_retention_hours: int = 48         # raw ticks; older ones are downsampled to one-minute bars
    intel_tick_bar_retention_days: int = 30
    intel_discovery_rpc_sample_rate: float = 0.05   # share of new tokens whose creation block time is looked up
    intel_discovery_rpc_per_minute: int = 20     # budget for those lookups (public RPC, shared budget)
    intel_offload: str = "process"               # process | thread | inline: where CPU-heavy research runs
    intel_offload_workers: int = 1               # research CPU processes (one core at most by default)
    # Phase 7: research runs in its own process (python -m app.intel.worker, compose service intel-worker).
    # remote: the scanner only hands capture / tap batches to Redis Streams; outcomes, Smart Money, early discovery
    # and Alpha V2 run in the research worker. inprocess: the Phase 1-6 behaviour (tests, single-box development).
    intel_worker_mode: str = "remote"
    intel_bus_prefix: str = "sirb:intel"         # Redis key prefix of the research streams
    intel_bus_max_backlog: int = 2_000           # per stream; above it the producer drops and counts (never blocks)
    intel_bus_local_queue: int = 64              # scanner-side hand-over queue (messages); full -> dropped, counted
    intel_bus_max_retries: int = 5               # deliveries before a message goes to the dead-letter stream
    intel_bus_claim_idle_ms: int = 60_000        # a pending message idle this long is reclaimed (dead consumer)
    intel_bus_dlq_max: int = 1_000               # dead-letter stream length bound
    intel_bus_tap_batch: int = 500               # discovery-tap items per message
    intel_bus_tap_seconds: float = 1.0           # scanner side: forward the tap this often
    # Tracker-trade hand-over (single-VPS Stage D', docs/intelligence/V1_V2_PAPER_SHADOW.md): the scanner process
    # forwards new V1 tracker trades (wallet_trades) to the research bus so Smart Money V2 has an input in the
    # isolated research stack. Off by default. Sirb's own trading wallets are removed before publishing and wallet
    # labels are never sent. One primary-key range read of at most `batch` rows every `seconds`, on research's own
    # small pool (never the scanner's connections).
    intel_trades_handover_enabled: bool = False
    intel_bus_trades_seconds: float = 30.0
    intel_bus_trades_batch: int = 200
    intel_bus_trades_backfill_hours: float = 6.0   # on start, re-send this much history (the research side dedupes)
    intel_worker_heartbeat_s: float = 10.0
    # the scanner's research publisher writes its own metrics (hand-over p50/p95/p99, queue depth and age, drops,
    # publish failures) to Redis this often; the worker stores them with its heartbeat and alerts on them
    intel_publisher_metrics_s: float = 15.0
    # heartbeat file for the container healthcheck; written atomically (never through a planted symlink)
    intel_worker_health_file: str = Field(
        default_factory=lambda: os.path.join(tempfile.gettempdir(), "sirb-intel-worker.hb"))
    # Resource profile (Phase 9, app/intel/resources.py): full | balanced | lean, applied only in the worker process
    intel_worker_profile: str = "full"
    intel_worker_cpu_quota: float | None = None   # cores; overrides the profile (0 = unbounded)
    intel_worker_nice: int | None = None          # 0..19; overrides the profile
    intel_worker_cpu_affinity: str = ""           # optional, e.g. "1" or "2-3"; validated against usable cores
    intel_worker_mem_soft_mb: int = 640           # above this RSS engine passes are skipped (recorded)
    intel_worker_throttle_backlog: int = 500     # above this backlog the worker skips engine passes (recorded)
    intel_health_gates_enabled: bool = True      # research-only gates (app.intel.health); never touch trading
    intel_health_gates_interval_s: float = 60.0
    intel_pipeline_alert_repeat_s: float = 600.0  # a FAILing research pipeline check is recorded again after this
    intel_worker_throttle_db_ms: float = 250.0   # research DB ping slower than this: engine passes skipped (recorded)
    intel_database_url: str | None = None        # least-privilege research role (deploy/postgres/intel_role.sql)
    # Phase 8: Entry Timing + Alpha Scoring V2 (research, shadow only; never reaches live execution)
    intel_alpha_v2_enabled: bool = False
    intel_alpha_v2_interval_seconds: int = 300   # one bounded pass; unchanged tokens are skipped (storage, CPU)
    intel_alpha_v2_tokens_per_pass: int = 100
    intel_alpha_v2_lookback_minutes: int = 120   # candidates seen by V1 capture / early discovery this recently
    intel_alpha_v2_position_sol: float = 0.5     # research position size for execution feasibility
    intel_alpha_v2_position_usd: float = 100.0   # same, for EVM chains
    intel_alpha_v2_config: str = "av2-prior-2"   # experimental prior config id (app/intel/alpha/config.py)
    intel_alpha_v2_sample_rate: float = 0.25     # share of non-candidate decisions tracked as shadow outcome events
    intel_alpha_v2_retention_days: int = 30      # evaluations not linked to a signal or an outcome event
    # Read-only research quotes (Phase 9, app/intel/quotes.py): a keyless GET of Jupiter's quote endpoint from the
    # research worker for Alpha V2 execution feasibility; no key, no signer, never /swap. Off by default.
    intel_quotes_enabled: bool = False
    intel_quotes_per_minute: int = 6             # shared Redis budget "jupiter_quote"; the live trader shares the host
    intel_quotes_per_pass: int = 5               # Alpha V2 tokens quoted per pass (entry + exit = 2 requests each)
    intel_quotes_url: str = "https://lite-api.jup.ag"   # keyless, read-only; app/intel/quotes.py
    intel_quotes_timeout_s: float = 4.0
    # Single-VPS research stack (docs/intelligence/SINGLE_VPS_ARCHITECTURE.md). The profile is authoritative there:
    # off | minimal | balanced | extended (default off). With INTEL_GUARD_REQUIRED the research worker runs only
    # what the research guard's fresh decision allows; a missing or stale decision means PAUSE.
    intel_research_profile: str = "off"
    # Dashboard view of the isolated research DB: a read-only JSON file the research host writes
    # (deploy/research/research_snapshot.sh) and the API mounts read-only; GET /api/research/snapshot serves it.
    research_snapshot_path: str = "/srv/research-snapshot/research.json"
    research_snapshot_stale_s: float = 3600.0
    intel_guard_required: bool = False
    intel_guard_interval_s: float = 15.0
    intel_guard_stale_s: float = 60.0            # worker: decision older than this = PAUSE; guard: telemetry age
    intel_guard_cooldown_s: float = 300.0
    intel_guard_recover_samples: int = 4
    intel_guard_telemetry_file: str = "/telemetry/prod.json"
    intel_guard_disk_path: str = "/"
    intel_guard_health_file: str = Field(
        default_factory=lambda: os.path.join(tempfile.gettempdir(), "sirb-intel-guard.hb"))
    intel_storage_budget_gb: float = 5.0

    log_level: str = "INFO"

    @field_validator("llm_base_url")
    @classmethod
    def _strip_endpoint_path(cls, v: str) -> str:
        """The OpenAI client appends /chat/completions itself; accept a pasted full endpoint URL too."""
        v = v.strip().rstrip("/")
        for suffix in ("/chat/completions", "/completions"):
            if v.endswith(suffix):
                v = v[: -len(suffix)]
        return v

    def blocked_mints(self) -> set[str]:
        return {m.strip() for m in (self.live_blocked_mints or "").split(",") if m.strip()}

    def redis_dsn(self) -> str | None:
        """REDIS_URL with this process's ACL user and the password read from REDIS_PASSWORD_FILE (see redis_dsn)."""
        return redis_dsn(self.redis_url, self.redis_username, self.redis_password_file)


class RedisCredentialsError(RuntimeError):
    """REDIS_PASSWORD_FILE is configured but cannot be used: never connect to Redis without the credentials."""


def redis_dsn(url: str | None, username: str | None, password_file: str | None) -> str | None:
    """The Redis URL to connect with. With a password file: the ACL user and the file's password are put into the
    URL's credentials (percent-encoded), whatever REDIS_URL carried. Raises RedisCredentialsError when the file is
    set but missing, unreadable or empty, so a caller fails closed instead of signing in as nobody."""
    if not url or not password_file:
        return url
    from urllib.parse import quote, urlsplit, urlunsplit

    try:
        password = Path(password_file).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RedisCredentialsError(f"Redis password file unreadable ({type(exc).__name__})") from None
    if not password:
        raise RedisCredentialsError("Redis password file is empty")
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:                                   # IPv6 literal
        host = f"[{host}]"
    netloc = f"{quote(username or '', safe='')}:{quote(password, safe='')}@{host}"
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


@lru_cache
def get_settings() -> Settings:
    return Settings()
