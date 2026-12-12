// Mirrors backend/app/schemas.py (Phase 1-2 API contracts).

export type Chain = "solana" | "ethereum" | "base" | "bsc";
export type Badge = "STRONG_ALPHA" | "MODERATE" | "HIGH_RISK";
export type SortField = "score" | "volume" | "volume_1h" | "liquidity" | "age" | "change_1h";
export type SortOrder = "asc" | "desc";

export const CHAINS: Chain[] = ["solana", "ethereum", "base", "bsc"];

export interface SecurityBadges {
  lp_locked: boolean | null;
  no_mint: boolean | null;
  no_freeze: boolean | null;
  honeypot: boolean | null;
  buy_tax: number | null;
  sell_tax: number | null;
}

export interface TokenSummary {
  id: number;
  chain: Chain;
  address: string;
  symbol: string;
  name: string;
  image_url: string | null;
  pair_url: string | null;
  dex_id: string | null;
  pair_created_at: string | null;
  price_usd: number | null;
  price_change_m5: number | null;
  price_change_h1: number | null;
  price_change_h24: number | null;
  liquidity_usd: number | null;
  volume_h1: number | null;
  volume_h24: number | null;
  market_cap: number | null;
  fdv: number | null;
  alpha_score: number;
  badge: Badge;
  smart_money_hits: number;
  badges: SecurityBadges;
  last_scanned_at: string;
}

export interface PaginatedTokens {
  items: TokenSummary[];
  page: number;
  page_size: number;
  total: number;
}

export interface MarketMetrics {
  chain: Chain;
  address: string;
  symbol: string;
  name: string;
  pair_address: string | null;
  dex_id: string | null;
  pair_url: string | null;
  quote_symbol: string | null;
  pair_created_at: string | null;
  age_minutes: number | null;
  price_usd: number | null;
  price_change_m5: number | null;
  price_change_h1: number | null;
  price_change_h6: number | null;
  price_change_h24: number | null;
  liquidity_usd: number | null;
  volume_m5: number | null;
  volume_h1: number | null;
  volume_h6: number | null;
  volume_h24: number | null;
  buys_h1: number | null;
  sells_h1: number | null;
  buys_h24: number | null;
  sells_h24: number | null;
  fdv: number | null;
  market_cap: number | null;
  boosts_active: number;
  discovery_sources: string[];
}

export interface HolderEntry {
  address: string;
  pct: number;
  tag: string | null;
  is_contract: boolean | null;
  is_locked: boolean | null;
}

export interface RiskItem {
  name: string;
  level: "info" | "warn" | "danger";
  description: string;
  source: string;
}

export interface SecurityReport {
  chain: Chain;
  address: string;
  providers: string[];
  is_honeypot: boolean | null;
  is_mintable: boolean | null;
  is_freezable: boolean | null;
  is_open_source: boolean | null;
  is_proxy: boolean | null;
  owner_can_change_balance: boolean | null;
  hidden_owner: boolean | null;
  cannot_sell_all: boolean | null;
  transfer_pausable: boolean | null;
  buy_tax: number | null;
  sell_tax: number | null;
  lp_locked_pct: number | null;
  top10_holders_pct: number | null;
  holder_count: number | null;
  creator_pct: number | null;
  rugcheck_score: number | null;
  risks: RiskItem[];
  top_holders: HolderEntry[];
  fetched_at: string;
}

export interface ScoreComponent {
  key: string;
  label: string;
  points: number;
  max_points: number;
  passed: boolean;
  value: number | string | boolean | null;
  detail: string;
}

export interface CategoryScore {
  name: string;
  points: number;
  max_points: number;
  components: ScoreComponent[];
}

export interface ScoreBreakdown {
  version: string;
  total: number;
  badge: Badge;
  badge_color: "green" | "amber" | "red";
  security: CategoryScore;
  momentum: CategoryScore;
  smart_money: CategoryScore;
  hard_fail: string | null;
  data_gaps: string[];
  scored_at: string;
}

export interface TokenDetail {
  token: TokenSummary;
  metrics: MarketMetrics;
  security: SecurityReport | null;
  score: ScoreBreakdown | null;
  score_history: { total: number; scored_at: string }[];
}

export interface AIAnalysis {
  verdict: "BULLISH" | "NEUTRAL" | "AVOID";
  bullets: string[];
  confidence: number;
  model: string;
  generated_at: string;
  disclaimer: string;
}

export interface LiveSignal {
  type: "signal";
  signal_id: number | null;
  chain: Chain;
  address: string;
  symbol: string;
  name: string;
  score: number;
  badge: Badge;
  price_usd: number | null;
  liquidity_usd: number | null;
  volume_h1: number | null;
  price_change_h1: number | null;
  market_cap: number | null;
  pair_url: string | null;
  top_reasons: string[];
  created_at: string;
}

export interface TopGainer {
  chain: Chain;
  address: string;
  symbol: string;
  signal_price_usd: number;
  current_price_usd: number;
  gain_pct: number;
  signalled_at: string;
}

export interface ScannerStatus {
  live: boolean;
  last_run_at: string | null;
  last_run_ok: boolean | null;
  last_run_scored: number | null;
  last_run_candidates: number | null;
  last_run_errors: number | null;
  last_cycle_seconds: number | null;
  security_coverage_pct: number | null;
  scan_interval_seconds: number;
  active_tokens: number;
  high_alpha_24h: number;
  signals_24h: number;
  top_gainer: TopGainer | null;
}

export interface Candle {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

export interface ChartData {
  source: "geckoterminal" | "snapshots";
  timeframe: string;
  candles: Candle[];
}

export type ChartInterval = "1m" | "5m" | "15m" | "1h" | "4h" | "1d";

export interface TokenQuery {
  chain?: Chain;
  min_score?: number;
  min_liquidity?: number;
  badge?: Badge;
  q?: string;
  sort?: SortField;
  order?: SortOrder;
  page?: number;
  page_size?: number;
}

export interface TokenRef {
  chain: Chain;
  address: string;
}

export interface SmartWallet {
  chain: Chain;
  address: string;
  label: string;
  source: "manual" | "auto" | "birdeye";
  enabled: boolean;
  wins: number;
  appearances: number;
  win_tokens: { symbol: string; address: string; gain_pct: number; pnl_usd?: number }[];
  stats: { win_rate?: number; realized_usd_30d?: number; trades_30d?: number } | null;
  track_buys: boolean;
  updated_at: string;
}

export interface SmartWalletList {
  items: SmartWallet[];
  enabled_manual: number;
  enabled_auto: number;
  enabled_birdeye: number;
  disabled: number;
  telegram_bot: string | null;
}

export interface SignalOut {
  id: number;
  chain: Chain;
  address: string;
  symbol: string;
  score: number;
  badge: Badge;
  price_usd: number | null;
  current_price_usd: number | null;
  gain_pct: number | null;
  created_at: string;
  payload: Record<string, unknown>;
}

/** Feed item: a live signal, plus the gain since it fired when loaded from GET /api/signals. */
export type FeedSignal = LiveSignal & { gain_pct?: number | null };

export interface PerfStats {
  n: number;
  n_24h: number;
  median_1h: number | null;
  median_6h: number | null;
  median_24h: number | null;
  positive_6h_pct: number | null;
  positive_24h_pct: number | null;
  hit_50_pct: number | null;
  median_peak: number | null;
  median_trough: number | null;
}

export interface PerfRow {
  symbol: string;
  chain: Chain;
  token_address: string;
  score: number;
  signal_time: string;
  entry_price: number | null;
  r_1h: number | null;
  r_6h: number | null;
  r_24h: number | null;
  peak_pct: number | null;
  trough_pct: number | null;
  peak_minutes: number | null;
}

export interface Performance {
  window_hours: number;
  signals_in_window: number;
  measured: number;
  overall: PerfStats;
  by_score: (PerfStats & { label: string })[];
  by_chain: (PerfStats & { chain: Chain })[];
  best: { symbol: string; chain: Chain; score: number; peak_pct: number; peak_minutes: number; token_address: string }[];
  recent: PerfRow[];
}

export interface PaperStrategy {
  name: string;
  title: string;
  tp_pct: number;
  sl_pct: number;
  mirror: boolean;
  max_hold_minutes: number;
  trades: number;
  open: number;
  closed: number;
  wins: number;
  interrupted?: number;           // closed by a bot restart / long feed outage (counted at their last price)
  interrupted_pct?: number;       // their share of the closed trades
  unreliable?: boolean;           // more than 10% interrupted: the numbers are more about restarts than the rule
  win_rate: number | null;
  realized_usd: number;
  unrealized_usd: number;
  invested_usd: number;
  return_pct: number | null;
  avg_pnl_pct: number | null;
  best_pct: number | null;
  worst_pct: number | null;
  exit_reasons: Record<string, number>;
  reset_at?: string | null;       // the owner reset its numbers: only trades opened since count
  paused?: boolean;               // no new paper trades (open ones still managed)
  hidden?: boolean;               // left off the page unless "show hidden" is on
  custom?: { id: number; enabled: boolean } | null;   // one of the owner's own curve strategies
}

/** One of the owner's own curve paper strategies (built on /paper). */
export interface CurveRuleOut {
  id: number;
  name: string;
  title: string;
  enabled: boolean;
  level: number;
  exit_at: number | null;
  tp_pct: number | null;
  half_at: number | null;
  sl_pct: number | null;
  skip_drop: number | null;
  max_secs: number | null;
  skip_backslide: boolean;
  grad_trail: number | null;
  size_usd: number;
  max_hold_min: number;
  curve_gain_pct: number | null;
  created_at: string | null;
}

export interface CurveRuleIn {
  level: number;
  exit_at: number | null;
  tp_pct: number | null;
  half_at: number | null;
  sl_pct: number | null;
  skip_drop: number | null;
  max_secs: number | null;
  skip_backslide: boolean;
  grad_trail: number | null;
  size_usd: number;
  max_hold_min: number;
}

export interface PaperPositionOut {
  id: number;
  strategy: string;
  chain: Chain;
  token_address: string;
  symbol: string;
  trigger: string;
  status: "open" | "closed";
  size_usd: number;
  entry_time: string | null;
  entry_price: number;
  last_price: number | null;
  peak_pct: number | null;
  trough_pct: number | null;
  exit_time: string | null;
  exit_price: number | null;
  exit_reason: string | null;
  pnl_usd: number | null;
  pnl_pct: number | null;
  remaining_pct: number;
}

export interface PaperSummary {
  hours: number;
  size_usd: number;
  slippage_pct: number;
  generated_at: string;
  mirror_wallets: string[];
  strategies: PaperStrategy[];
  positions: PaperPositionOut[];
}

/** /api/paper/scorecard: each strategy judged on its closed trades (backend app/scorecard.py). */
export type ScoreVerdict = "edge" | "unproven" | "unreliable" | "too_few" | "losing";

export interface GradHold {
  trades: number;
  actual: number;    // avg P&L % of these trades as they really closed
  held: number;      // avg P&L % had they been held to this many seconds after graduation
}

export interface StrategyScore {
  name: string;
  title: string;
  hidden: boolean;
  trades: number;
  verdict: ScoreVerdict;
  win_rate?: number;
  expectancy_pct?: number;
  median_pct?: number;
  avg_win_pct?: number | null;
  avg_loss_pct?: number | null;
  profit_factor?: number | null;
  total_usd?: number;
  return_pct?: number | null;
  ci95_low_pct?: number;
  ci95_high_pct?: number;
  max_drawdown_usd?: number;
  loss_streak?: number;
  days?: number;
  green_days?: number;
  interrupted_pct?: number;
  trades_needed?: number | null;
  graduation?: { trades: number; actual_avg_pct: number; hold_avg_pct: Record<string, GradHold | null> } | null;
}

export interface PaperScorecard {
  hours: number;
  min_trades: number;
  generated_at: string;
  strategies: StrategyScore[];
}

export interface LiveFill {
  side: "buy" | "buy_hand" | "held" | "sell" | "sell_failed";
  sig?: string;
  sol?: number;
  usd?: number;
  reason?: string;
  error?: string;
  share?: number;
  at: string;
}

/** The owner's target for one position: in % over the entry, or by the coin's price (USD per token). */
export interface TargetBody {
  target_pct: number | null;
  share: number;
  stop_pct: number | null;
  target_price?: number | null;
  stop_price?: number | null;
  hands_off?: boolean;
}

export interface LivePositionOut {
  id: number;
  mode: "dry" | "live";
  account: string;
  token_address: string;
  symbol: string;
  leader_wallet: string;
  status: "open" | "closed" | "failed";
  cost_usd: number;
  sol_spent: number;
  proceeds_usd: number;
  proceeds_sol: number;
  pnl_usd: number | null;
  tokens_left: string;
  tokens_bought: string;
  buy_signature: string | null;
  manual_sell_frac: number | null;
  target_pct?: number | null;     // owner's target: sell target_share at +target_pct
  target_share?: number | null;
  stop_pct?: number | null;       // owner's stop: sell all at this (negative) %
  target_price?: number | null;   // or by the coin's price (USD per token)
  stop_price?: number | null;
  hands_off?: boolean;            // no bot rule sells it, only the owner's target / stop
  fills: LiveFill[];
  exit_reason: string | null;
  error: string | null;
  opened_at: string | null;
  closed_at: string | null;
  price_usd?: number | null;
  value_usd?: number | null;
  unrealized_usd?: number | null;
  unrealized_pct?: number | null;
  entry_price?: number | null;    // Ethereum trader: USD per token paid (gas in), now, target, stop, sold at
  price_now?: number | null;
  tp_price?: number | null;
  sl_price?: number | null;
  exit_price?: number | null;
  tp_pct?: number;                // Ethereum trader: this trade's target / stop (% of cost), and the ones set for it alone
  sl_pct?: number;
  own_targets?: { tp_pct?: number; sl_pct?: number };
}

export interface LeaderTrade {
  id: number;
  wallet: string;
  label: string;
  side: "buy" | "sell";
  kind: string;
  symbol: string;
  token_address: string;
  usd: number | null;
  pct_sold: number | null;
  tx: string;
  at: string;
}

/** A coin in an account's wallet (/live, Wallet coins tab). */
export interface HoldingCoin {
  mint: string;
  symbol: string;
  raw: string;
  amount: number;
  price_usd: number | null;
  value_usd: number | null;
  stable: boolean;
  position: LivePositionOut | null;   // the bot's open position of this coin, if any
}

export interface Holdings {
  mode: string;
  updated_at: string;
  accounts: { name: string; pubkey: string; coins: HoldingCoin[] }[];
}

/** The owner's price order (/live, Orders tab): buy once the coin reaches a price. */
export interface PriceOrderOut {
  id: number;
  account: string;
  mint: string;
  symbol: string;
  condition: "below" | "above";
  trigger_price: number;
  amount_usd: number;
  max_over_pct: number;
  then_target_price: number | null;
  then_target_share: number | null;
  then_stop_price: number | null;
  status: "open" | "filled" | "cancelled" | "expired" | "failed";
  last_price: number | null;
  position_id: number | null;
  note: string | null;
  expires_at: string | null;
  created_at: string | null;
  done_at: string | null;
}

export interface PriceOrderIn {
  account: string;
  mint: string;
  condition: "below" | "above";
  trigger_price: number;
  amount_usd: number;
  max_over_pct?: number | null;
  target_price?: number | null;
  target_share?: number | null;
  stop_price?: number | null;
  expires_hours?: number | null;
}

export interface LiveStatus {
  mode: "off" | "dry" | "live";
  paused: boolean;
  sol_usd: number | null;
  updated_at: string;
  accounts: LiveAccount[];
  leader_activity: LeaderTrade[];
}

export interface LiveAccount {
  name: string;
  active: boolean;
  paused?: boolean;
  enabled?: boolean;
  pubkey: string | null;
  sol_balance: number | null;
  sol_balance_usd: number | null;
  open_value_usd: number | null;
  unrealized_usd: number | null;
  wallets: string[];
  size_usd: number;
  max_open_usd: number;
  max_daily_loss_usd: number;
  realized_usd: number;
  realized_24h: number;
  open_cost_usd: number;
  open: LivePositionOut[];
  closed: LivePositionOut[];
  failed: LivePositionOut[];
}

export interface ScoutCandidate {
  id: number;
  address: string;
  source: string;
  hits: number;
  status: "new" | "rejected" | "trial" | "passed" | "failed" | "added";
  reason: string;
  metrics: { days: number; per_day: number; closed: number; win_rate: number; net_usd: number; net_wo_best: number;
    profit_factor: number; hold_min: number; buy_usd: number } | null;
  trial: { trades: number; closed: number; wins: number; net_usd: number; open_usd: number; size_usd: number } | null;
  found_at: string | null;
  trial_end: string | null;
}

export interface WalletScoreCheck {
  key: string;
  ok: boolean;
  label: string;
}

export interface WalletScore {
  address: string;
  passed: boolean;
  reason: string;
  metrics: {
    swaps: number; days?: number; per_day?: number; closed?: number; win_rate?: number; net_usd?: number;
    net_wo_best?: number; profit_factor?: number; hold_min?: number; buy_usd?: number; mean_ret_pct?: number;
    ret_std?: number; t_stat?: number; idle_h?: number | null;
  } | null;
  checks: WalletScoreCheck[] | null;
  scored_at: string | null;
}

export interface ScorecardWallet {
  address: string;
  label: string;
  accounts: { account: string; enabled: boolean }[];
  score: WalletScore | null;
}

export interface ScoutList {
  enabled: boolean;
  hour_utc: number;
  candidates: ScoutCandidate[];
}

export interface TelegramKind {
  key: string;
  title: string;
  help: string;
  on: boolean;
}

export interface TelegramPrefs {
  configured: boolean;     // bot token and chat set on the server
  kinds: TelegramKind[];
}

export interface LeaderCfg {
  wallet: string;
  label: string;
  unconditional: boolean;
  new_tokens_only: boolean;
  size_usd: number | null;
  max_chase_pct?: number | null;   // most paid above its price, %; null = account default
  quick_exit?: boolean;   // sell all at +50% / -25% / 6 h / its first sell instead of the 2x rule
  ignore_sells?: boolean; // never sell because it sells (fast wallets): exits only from quick exit / max hold
  mirror?: boolean;       // sell the same share every time it sells: no copy stop loss
  take_capital?: boolean; // take the cost back at the account's 2x target (default on); false: never
  take_capital_x?: number | null;  // its own cost-back multiple (2 = 2x); null = the account's target
  full_exit_x?: number | null;     // sell everything at this multiple of the entry; null = off
  stop?: boolean | null;           // stop loss on / off; null = default (on, off for mirrored wallets)
  stop_pct?: number | null;        // stop, negative % under the entry; null = server default (-35)
  trail_pct?: number | null;       // trailing stop, % under the high since the buy; null = off
  max_hours?: number | null;       // sell everything after this many hours; null = off
  one_buy_day?: boolean | null;    // one buy per coin a day; null = default (mirrored wallets)
  quick_tp_pct?: number | null;   // quick exit take profit +% (null = default 50)
  quick_sl_pct?: number | null;   // quick exit stop loss, negative % (null = default -25)
  quick_hours?: number | null;    // quick exit time limit in hours (null = default 6)
  enabled?: boolean;   // false: no new buys from it (its open positions still follow its sells)
}

export interface TradingAccountCfg {
  name: string;
  enabled: boolean;
  paused: boolean;
  billing_hold?: boolean;
  open_by_leader?: Record<string, number>;
  key_source: "env" | "db";
  pubkey: string | null;
  size_usd: number;
  max_open_usd: number;
  max_daily_loss_usd: number;
  take_capital_at_pct: number | null;
  max_hold_hours: number | null;
  leaders: LeaderCfg[];
  open_positions: number;
  updated_at: string | null;
  user_id: number | null;
  cap_size_usd: number | null;
  cap_open_usd: number | null;
  cap_loss_usd: number | null;
  key_revealed: boolean;
  curve_strategy?: string | null;   // curve rule this account trades for real (null = none)
}

export interface CurveChoice {
  name: string;
  title: string;
}

export interface AccountsList {
  accounts: TradingAccountCfg[];
  can_store_keys: boolean;
  defaults: { max_hold_hours: number; reload_seconds: number };
  curve_strategies?: CurveChoice[];
}

export interface MyPosition {
  id: number;
  token_address: string;
  symbol: string;
  status: "open" | "closed" | "failed";
  cost_usd: number;
  proceeds_usd: number;
  pnl_usd: number | null;
  price_usd?: number | null;
  value_usd?: number | null;
  unrealized_usd?: number | null;
  unrealized_pct?: number | null;
  exit_reason: string | null;
  manual_sell_frac: number | null;
  buy_signature: string | null;
  opened_at: string | null;
  closed_at: string | null;
}

export interface MySettings {
  size_usd: number;
  max_open_usd: number;
  max_daily_loss_usd: number;
  take_capital_at_pct: number | null;
  paused: boolean;
  caps: { size_usd: number | null; max_open_usd: number | null; max_daily_loss_usd: number | null };
}

export interface MyAccount {
  name: string;
  enabled: boolean;
  pubkey: string | null;
  mode: "off" | "dry" | "live";
  key_revealed: boolean;
  sol_balance: number | null;
  sol_usd: number | null;
  sol_balance_usd: number | null;
  settings: MySettings;
  realized_usd: number;
  realized_24h: number;
  unrealized_usd: number | null;
  open_cost_usd: number;
  open: MyPosition[];
  closed: MyPosition[];
  stats?: MyStats;
  billing?: MyBilling | null;
}

export interface Bill {
  id: number;
  account?: string;
  email?: string | null;
  period_start: string;
  period_end: string;
  fee_usd: number;
  discount_usd: number;
  coupon_code: string | null;
  profit_pct: number;
  profit_usd: number;
  share_usd: number;
  total_usd: number;
  status: "due" | "sending" | "paid" | "check" | "waived";
  sol_amount: number | null;
  signature: string | null;
  attempts?: number;
  error: string | null;
  paid_at: string | null;
  created_at: string | null;
}

export interface MyBilling {
  fee_usd: number;
  profit_pct: number;
  grace_days: number;
  hold: boolean;
  coupon: { code: string; percent: number; months_left: number | null } | null;
  current: {
    trial: boolean;
    trial_ends: string | null;
    period_start: string | null;
    period_end: string;
    fee_usd: number;
    discount_usd: number;
    profit_pct: number;
    profit_usd: number;
    share_usd: number;
    total_usd: number;
    hwm_usd: number;
  };
  bills: Bill[];
}

export interface BillingConfig {
  enabled: boolean;
  fee_usd: number;
  profit_pct: number;
  trial_days: number;
  grace_days: number;
  wallet: string;
}

export interface BillingAdmin {
  config: BillingConfig;
  live: boolean;
  held: string[];
  totals: { paid_30d_usd: number; paid_30d_sol: number; due_usd: number; check: number };
  bills: Bill[];
}

export interface Coupon {
  id: number;
  code: string;
  percent: number;
  months: number | null;
  max_uses: number | null;
  uses: number;
  expires_at: string | null;
  active: boolean;
  note: string;
  created_at: string | null;
  users: string[];
}

export interface PublicTerms {
  billing: boolean;
  fee_usd: number;
  profit_pct: number;
  trial_days: number;
  grace_days: number;
}

export interface Me {
  user: { email: string; name: string; status: "pending" | "active" | "blocked"; lang?: "ar" | "en" };
  security: { totp_enabled: boolean; withdraw_lock_hours: number; withdraw_allowlist?: boolean };
  telegram: { linked: boolean; daily: boolean };
  account: MyAccount | null;
}

export interface MyStats {
  trades: number;
  wins: number;
  losses: number;
  win_rate: number | null;
  total_pnl: number;
  roi_pct: number | null;
  avg_win: number | null;
  avg_loss: number | null;
  best: { symbol: string; pnl_usd: number | null; pct: number | null } | null;
  worst: { symbol: string; pnl_usd: number | null; pct: number | null } | null;
  daily: { day: string; pnl: number; trades: number }[];
}

export interface AuditEntry {
  at: string | null;
  actor: string;
  action: string;
  target: string;
  details: Record<string, unknown> | null;
  ip: string;
}

export interface SiteUser {
  id: number;
  email: string;
  name: string;
  status: "pending" | "active" | "blocked";
  account: string | null;
  created_at: string | null;
  last_login_at: string | null;
  totp_enabled: boolean;
  withdraw_locked_until: string | null;
}

export interface OverviewAccount {
  name: string;
  enabled: boolean;
  paused: boolean;
  billing_hold: boolean;
  pubkey: string | null;
  owner: { id: number; email: string; status: string } | null;
  size_usd: number;
  max_open_usd: number;
  open_count: number;
  open_cost_usd: number;
  open_value_usd: number | null;
  unrealized_usd: number | null;
  realized_24h: number;
  realized_7d: number;
  realized_all: number;
  trades: number;
  wins: number;
  win_rate: number | null;
  failed_24h: number;
  last_trade_at: string | null;
  heartbeat_at: string | null;
  sol_balance: number | null;
  sol_balance_usd: number | null;
}

export interface AdminOverview {
  mode: string;
  paused: boolean;
  updated_at: string;
  sol_usd: number | null;
  users: {
    total: number;
    pending: number;
    active: number;
    blocked: number;
    new_7d: number;
    pending_list: { id: number; email: string; name: string; created_at: string | null }[];
  };
  totals: {
    accounts: number;
    enabled: number;
    paused: number;
    open_count: number;
    open_cost_usd: number;
    open_value_usd: number | null;
    unrealized_usd: number | null;
    sol_balance: number | null;
    sol_balance_usd: number | null;
    realized_24h: number;
    realized_7d: number;
    realized_30d: number;
    realized_all: number;
    trades_30d: number;
    wins_30d: number;
    win_rate_30d: number | null;
    failed_24h: number;
  };
  accounts: OverviewAccount[];
  daily: { day: string; pnl: number; trades: number }[];
  recent: {
    id: number;
    account: string;
    symbol: string;
    token_address: string;
    status: "closed" | "failed";
    cost_usd: number;
    pnl_usd: number | null;
    pnl_pct: number | null;
    exit_reason: string | null;
    error: string | null;
    at: string | null;
  }[];
  signals: { last_24h: number; last_at: string | null };
}

/** Curve rules traded with real money ("curve bots" on /live): a switch and an entry per trade per account. */
export interface CurveBotRule {
  name: string;
  title: string;
  level: number;
  exit_at: number | null;
  sl: number | null;
  max_hold_s: number | null;
  grad_trail?: number | null;   // rides graduation, then sells this % under the high
  paper_24h: { trades: number; pnl_usd: number };
}

export interface CurveBotState {
  enabled: boolean;
  size_usd: number | null;      // null = the account's entry per trade
  exit_at: number | null;       // sell at this curve %; null = the rule's own exit level
  tp_pct: number | null;        // and / or at +this % from the entry; null = none
  live_24h: { trades: number; pnl_usd: number };
}

export interface CurveBots {
  rules: CurveBotRule[];
  accounts: { name: string; size_usd: number; bots: Record<string, CurveBotState> }[];
}

export interface CurveBotIn {
  enabled: boolean;
  size_usd: number | null;
  exit_at: number | null;
  tp_pct: number | null;
}

// ---- Research (Intelligence V2, admin only) ----------------------------------------------------------------
export interface ResearchGroup {
  n_events: number;
  n_complete: number;
  n_unavailable: number;
  n_pending: number;
  insufficient: boolean;
  gross_mean_pct: number | null;
  net_mean_pct: number | null;
  net_mean_ci: [number, number] | null;
  net_median_pct: number | null;
  net_win_rate: number | null;
  net_win_rate_ci: [number, number] | null;
  target_before_stop_rate: number | null;
  target_before_stop_ci: [number, number] | null;
  n_ambiguous: number;
  rug_rate: number | null;
}

export interface ResearchBaseline {
  measured: boolean;
  simulated: boolean;
  horizon: string;
  label: string;
  period: [string | null, string | null];
  n_events: number;
  n_v1_signals: number;
  enough_data: boolean;
  note: string;
  overall_v1: ResearchGroup;
  signal_level: {
    n_labelled: number;
    n_unknown_label: number;
    precision: number | null;
    precision_ci: [number, number] | null;
    recall: number | null;
    fpr: number | null;
    recall_valid: boolean;
    insufficient: boolean;
  };
  breakdowns: Record<string, Record<string, ResearchGroup>>;
}

export interface Pctl { n: number; p50: number | null; p95: number | null; p99: number | null; max: number | null }

/** /api/research/pipeline: the research hand-over measured on real traffic (not a benchmark). */
export interface ResearchPipeline {
  status: "OK" | "WARN" | "FAIL" | "UNKNOWN" | "OFF";
  research_enabled: boolean;
  publisher: {
    heartbeat_age_s: number | null; metrics_age_s: number | null; epoch: string | null;
    handover_us: Pctl | null; publish_ms: Pctl | null;
    queue: { depth: number; max: number; oldest_age_ms: number } | null;
    drops: { local_queue_overflow: number; stream_backlog_overflow: number; publish_failures: number;
      build_errors: number; total: number } | null;
    window: { seconds: number; submitted: number; dropped: number; drop_share: number } | null;
    counters: Record<string, number> | null; bus_down: boolean | null;
  } | null;
  worker: {
    heartbeat_age_s: number | null; consumer: string | null; paused: boolean | null; throttled: string | null;
    backlog: Record<string, number> | null; oldest_age_s: number | null; db_ping_ms: number | null;
    rss_mb: number | null; gates_status: string | null;
  } | null;
  streams: Record<string, Record<string, number | boolean | null>>;
  last_24h: Record<string, number>;
  alerts: { check: string; severity: "WARN" | "FAIL"; text: string; value?: number | null }[];
  alert_log: { check: string; at: string | null; value: number | null; fail: number | null }[];
}

export interface ResearchHealth {
  flags: Record<string, boolean | number>;
  throughput: { observations_1h: number; observations_24h: number; events_24h_by_mode: Record<string, number> };
  freshness: { last_observation_age_s: number | null; last_outcome_age_s: number | null };
  missing_feature_rate_24h: number | null;
  provider_failures_24h: Record<string, number>;
  rate_limited_24h: Record<string, number>;
  duplicates_24h: number;
  captures_dropped_24h: number;
  outcome_backlog: { tracking: number; overdue: number };
  backtests: { queued: number; running: number; failed_recent: number; duration_s_avg: number | null; duration_s_max: number | null };
  storage_rows: Record<string, number>;
  workers: Record<string, { status: string; heartbeat_age_s: number | null; cursor: string | null }>;
}

export interface BacktestRunOut {
  run_id: string;
  status: "queued" | "running" | "done" | "failed";
  simulated: true;
  strategy_id: string;
  strategy_version: string;
  dataset_version: string | null;
  config_hash: string;
  seed: number;
  git_commit: string | null;
  split: string | null;
  n_events: number | null;
  n_trades: number | null;
  error: string | null;
  created_at: string;
  duration_s: number | null;
}

export interface TradeStats {
  n: number;
  insufficient: boolean;
  win_rate: number | null;
  mean_pct: number | null;
  mean_pct_ci: [number, number] | null;
  total_usd: number;
  profit_factor: number | null;
  max_drawdown_usd: number;
}

export interface BacktestDetail extends BacktestRunOut {
  assumptions: Record<string, string>;
  metrics: {
    gross: TradeStats;
    net: TradeStats & { failed_tx_fees_usd: number };
    n_filled: number;
    n_failed: number;
    n_partial: number;
    skipped: Record<string, number>;
    exit_reasons: Record<string, number>;
    baseline_random_same_count?: { net: TradeStats };
    sensitivity?: { cost: { multiplier: number; net_mean_pct: number | null; n: number }[] };
  } | null;
}

// ---- Smart Money Intelligence V2 (admin research, experimental shadow mode) ------------------------------------
export interface SmLabelled {
  experimental: true;
  calibrated: false;
  note: string;
}
export interface SmOverview extends SmLabelled {
  flags: Record<string, boolean>;
  lifecycle: Record<string, number>;
  discovery_sources: Record<string, number>;
  counts: Record<string, number>;
  clusters_latest: { as_of: string | null; clusters: number };
  entries_with_research_event: number;
  engine: { heartbeat_at: string | null; last: Record<string, unknown> | null };
}
export interface SmWalletRow {
  chain: string;
  address: string;
  state: string;
  state_since: string | null;
  first_observed_at: string | null;
  first_source: string | null;
  outcome_conditioned: boolean;
  first_eligible_at: string | null;
  score: number | null;
  confidence: number | null;
  copyability: number | null;
  closed_trades: number;
  realized_net_pnl_usd: number | null;
  unknown_cost_positions: number | null;
  open_positions: number | null;
  realized_pnl_lamports: number | string | null;
  expectancy_pct: number | null;
  win_rate: number | null;
  labels: { label: string; confidence: string }[];
}
export interface SmWalletList extends SmLabelled {
  total: number;
  page: number;
  page_size: number;
  wallets: SmWalletRow[];
}
export interface SmWalletDetail extends SmLabelled {
  chain: string;
  address: string;
  state: string;
  registry_events: { from: string | null; to: string; effective_at: string; evidence_until: string | null; source: string;
    reason: string | null; criteria_version: string }[];
  history: { as_of: string; score: number | null; confidence: number | null; copyability: number | null; closed_trades: number }[];
  metrics: Record<string, unknown> | null;
  dimensions: Record<string, unknown> | null;
  classification: { labels?: { label: string; confidence: string; evidence?: Record<string, unknown> }[] } | null;
  edges: { src: string; dst: string; kind: string; confidence: number; event_time: string; available_at: string; source: string }[];
}
export interface SmClusterList extends SmLabelled {
  as_of: string | null;
  clusters: { cluster_key: string; size: number; confidence: number; members: string[];
    evidence: { links?: number; kinds?: Record<string, number> } | null; change: { change?: string } | null }[];
  uncertain: { a: string; b: string; p: number; kinds: string[] }[];
}
export interface SmCopyLatency extends SmLabelled {
  simulated: true;
  state: string | null;
  curve: { delay_s: number; entries: number; wallets: number; unavailable: number; mean_pct: number | null }[];
}
export interface SmTokenRows extends SmLabelled {
  rows: { chain: string; token: string; observed_at: string; v1_points: number | null; v1_hits: number | null;
    v2_score: number | null; components: Record<string, number> | null; independent_buyers: number | null;
    qualified_buyers: number | null; net_flow_usd: number | null }[];
}
export interface SmGroup {
  n_entries: number;
  n_measured: number;
  n_tokens: number;
  insufficient: boolean;
  precision_net_positive: number | null;
  net_expectancy_pct: number | null;
  net_expectancy_ci_token_bootstrap: [number, number] | null;
  coverage: number | null;
}
export interface SmCompare {
  groups: Record<string, SmGroup>;
  difference_pct_points: number | null;
  verdict: string;
}
export interface SmRanking {
  n: number;
  insufficient: boolean;
  auc_net_positive: number | null;
  spearman: number | null;
}
export interface SmValidation extends SmLabelled {
  horizon: string;
  n_entries: number;
  n_candidates: number;
  enough_data: boolean;
  v1_vs_v2_selection: SmCompare;
  quality_high_vs_low: SmCompare;
  early_vs_late: SmCompare;
  first_vs_repeat: SmCompare;
  single_vs_multi: SmCompare;
  sm_v2_vs_v1: { sm_v2: SmRanking; v1_component: SmRanking };
  cluster_adjusted: { independent_buyers: SmRanking; raw_buyer_count: SmRanking };
  walk_forward_v2_eligible: { n_folds: number; folds_with_data: number };
}

// ---- research snapshot (GET /api/research/snapshot): written by the research host, served as a file ----
export interface PaperTradeRow {
  arm: string;
  event_id: number;
  token: string;
  signal_time: string;
  score: number | null;
  bucket: string;
  regime: string;
  status: "filled" | "failed" | "skipped";
  reason: string;
  entry_time: string | null;
  entry_price: number | null;
  exit_time: string | null;
  exit_price: number | null;
  size_usd: number;
  net_pnl_usd: number | null;
  net_pct: number | null;
  entry_latency_s: number | null;
  mfe_pct: number | null;
  mae_pct: number | null;
  open: boolean;
}
export interface PaperArm {
  arm: string;
  role: string;
  signals_in: number;
  trades_opened: number;
  trades_closed: number;
  trades_open_marked: number;
  failed_tx: number;
  win_rate: number | null;
  net_total_usd: number;
  realized_net_usd: number;
  unrealized_net_usd: number;
  net_return_pct_of_capital: number;
  profit_factor: number | null;
  expectancy_usd: number | null;
  max_drawdown_pct: number | null;
  final_equity_usd: number;
  entry_latency_s: { p50: number | null; p95: number | null };
  effective_sample: { n: number; tokens: number; ess: number; ess_floor: number };
}
export interface ResearchSnapshot {
  schema: number;
  generated_at: string;
  revision: string | null;
  paper: {
    window: { start: string; end: string; days: number };
    profile: string | null;
    partial_v2: string | null;
    verdict: string;
    evidence_sufficient: boolean;
    arms: Record<string, PaperArm>;
    engines: Record<string, { missing_rate: number | null; state: string } | unknown>;
    positions_open: PaperTradeRow[];
    trades: Record<string, PaperTradeRow[]>;
    skipped_signals: Record<string, number>;
  };
  alpha_v2_decisions_24h: Record<string, number>;
}
export type ResearchSnapshotOut =
  | { available: true; age_s: number; stale: boolean; snapshot: ResearchSnapshot }
  | { available: false; reason: string };

/** GET /api/live/eth: the Ethereum signal trader (app/eth_trader.py). */
export interface EthLive {
  mode: "off" | "dry" | "live";
  shown_mode: "dry" | "live";
  paused: boolean;
  address: string | null;
  eth_balance: number | null;
  eth_usd: number | null;
  eth_balance_usd: number | null;
  trade_usd: number;
  max_open_usd: number;
  max_daily_loss_usd: number;
  tp_pct: number;
  sl_pct: number;
  max_hold_minutes: number;
  min_score: number;
  max_roundtrip_pct: number;
  open: LivePositionOut[];
  closed: LivePositionOut[];
  failed: LivePositionOut[];
  open_cost_usd: number;
  open_value_usd: number | null;
  unrealized_usd: number | null;
  realized_usd: number;
  realized_24h: number;
  wins: number;
  win_rate: number | null;
  settings: {
    chosen: Partial<Record<EthSettingKey, number>>;
    defaults: Record<EthSettingKey, number>;
    limits: Record<EthSettingKey, [number, number]>;
  };
  updated_at: string;
}

export type EthSettingKey = "trade_usd" | "max_open_usd" | "max_daily_loss_usd" | "tp_pct" | "sl_pct";

/** Coins the owner bought by hand on top of an open Ethereum trade (GET /api/live/eth/extras). */
export interface EthExtra {
  position_id: number;
  symbol: string | null;
  token_address: string;
  bot_tokens: number;
  wallet_tokens: number;
  extra_tokens: number;
  extra_raw: string;
  cost_estimate_usd: number | null;
  txs: string[];
  value_usd: number | null;
  choice: "separate" | "adopted" | null;
}
