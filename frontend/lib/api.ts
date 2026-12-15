import type {
  ResearchSnapshotOut,
  ScorecardWallet,
  WalletScore,
  ScoutList,
  TelegramPrefs,
  AIAnalysis,
  Chain,
  ChartData,
  ChartInterval,
  PaginatedTokens,
  LiveStatus,
  AccountsList,
  AdminOverview,
  Bill,
  BillingAdmin,
  BillingConfig,
  Coupon,
  PublicTerms,
  Me,
  MySettings,
  SiteUser,
  AuditEntry,
  TradingAccountCfg,
  PaperScorecard,
  PaperSummary,
  Performance,
  ScannerStatus,
  SignalOut,
  SmartWalletList,
  TokenDetail,
  TokenQuery,
  TargetBody,
  EthExtra,
  EthLive,
  EthSettingKey,
  Holdings,
  PriceOrderIn,
  PriceOrderOut,
  CurveBots,
  CurveBotIn,
  CurveRuleIn,
  CurveRuleOut,
  ResearchBaseline,
  SmClusterList,
  SmCopyLatency,
  SmOverview,
  SmTokenRows,
  SmValidation,
  SmWalletDetail,
  SmWalletList,
  ResearchHealth,
  ResearchPipeline,
  BacktestRunOut,
  BacktestDetail,
} from "./types";

// Empty string = same origin (production behind nginx: /api and /ws are proxied to the backend).
export const API_URL = (process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000").replace(/\/$/, "");

export function wsUrl(): string {
  if (process.env.NEXT_PUBLIC_WS_URL) return process.env.NEXT_PUBLIC_WS_URL;
  if (API_URL) return `${API_URL.replace(/^http/, "ws")}/ws/live-signals`;
  const proto = window.location.protocol === "https:" ? "wss" : "ws";
  return `${proto}://${window.location.host}/ws/live-signals`;
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

async function request<T>(path: string, init?: RequestInit & { signal?: AbortSignal }): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`${API_URL}${path}`, {
      ...init,
      headers: {
        Accept: "application/json",
        ...(init?.body ? { "Content-Type": "application/json" } : {}),
        ...((init?.headers as Record<string, string>) ?? {}),
      },
      cache: "no-store",
    });
  } catch (err) {
    if ((err as Error).name === "AbortError") throw err;
    throw new ApiError(0, "Scanner API unreachable");
  }
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
    } catch {
      /* non-JSON error body */
    }
    throw new ApiError(res.status, detail);
  }
  return res.json() as Promise<T>;
}

/** Admin requests: the session cookie (SESSION) or, before the email login exists, the shared password. */
export const SESSION = "__session__";
function adm(password: string): { headers?: Record<string, string>; credentials: RequestCredentials } {
  return password && password !== SESSION
    ? { headers: { "X-Live-Password": password }, credentials: "include" }
    : { credentials: "include" };
}

function qs(params: Record<string, string | number | undefined>): string {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== "" && v !== null) p.set(k, String(v));
  }
  const s = p.toString();
  return s ? `?${s}` : "";
}

export const api = {
  tokens: (q: TokenQuery, signal?: AbortSignal) =>
    request<PaginatedTokens>(`/api/tokens${qs({ ...q })}`, { signal }),

  token: (chain: Chain, address: string, signal?: AbortSignal) =>
    request<TokenDetail>(`/api/tokens/${chain}/${encodeURIComponent(address)}`, { signal }),

  chart: (chain: Chain, address: string, interval: ChartInterval, signal?: AbortSignal) =>
    request<ChartData>(
      `/api/tokens/${chain}/${encodeURIComponent(address)}/chart${qs({ interval, limit: 300 })}`,
      { signal },
    ),

  status: (signal?: AbortSignal) => request<ScannerStatus>("/api/status", { signal }),

  performance: (hours: number, signal?: AbortSignal) =>
    request<Performance>(`/api/performance${qs({ hours })}`, { signal }),

  paper: (hours: number, signal?: AbortSignal) =>
    request<PaperSummary>(`/api/paper${qs({ hours })}`, { signal }),
  paperScorecard: (hours: number, signal?: AbortSignal) =>
    request<PaperScorecard>(`/api/paper/scorecard${qs({ hours })}`, { signal }),

  live: (password: string, signal?: AbortSignal) =>
    request<LiveStatus>("/api/live", { ...adm(password), signal }),

  livePause: (password: string, paused: boolean) =>
    request<{ paused: boolean }>("/api/live/pause", {
      method: "POST",
      ...adm(password),
      body: JSON.stringify({ paused }),
    }),

  liveSell: (password: string, id: number, share: number) =>
    request<{ queued: boolean; message: string }>(`/api/live/positions/${id}/sell`, {
      method: "POST",
      ...adm(password),
      body: JSON.stringify({ share }),
    }),

  liveTarget: (password: string, id: number, body: TargetBody) =>
    request<{ ok: boolean; message: string }>(`/api/live/positions/${id}/target`, {
      method: "POST",
      ...adm(password),
      body: JSON.stringify(body),
    }),

  peaks: (password: string, items: { mint: string; since: number }[], signal?: AbortSignal) =>
    request<{ peaks: Record<string, { price: number; at: string }> }>("/api/live/peaks", {
      method: "POST", ...adm(password), body: JSON.stringify(items), signal,
    }),

  curveRules: (password: string) =>
    request<{ rules: CurveRuleOut[]; max_on: number }>("/api/live/curve-rules", { ...adm(password) }),

  curveRuleCreate: (password: string, body: CurveRuleIn) =>
    request<{ ok: boolean; rule: CurveRuleOut }>("/api/live/curve-rules", {
      method: "POST", ...adm(password), body: JSON.stringify(body),
    }),

  curveRuleSwitch: (password: string, id: number, enabled: boolean) =>
    request<{ ok: boolean; rule: CurveRuleOut }>(`/api/live/curve-rules/${id}`, {
      method: "PATCH", ...adm(password), body: JSON.stringify({ enabled }),
    }),

  curveRuleDelete: (password: string, id: number) =>
    request<{ ok: boolean }>(`/api/live/curve-rules/${id}`, { method: "DELETE", ...adm(password) }),

  paperSwitch: (password: string, strategy: string, body: { paused?: boolean; hidden?: boolean }) =>
    request<{ ok: boolean }>(`/api/live/paper/${encodeURIComponent(strategy)}/switch`, {
      method: "POST", ...adm(password), body: JSON.stringify(body),
    }),

  paperSwitchAll: (password: string, paused: boolean) =>
    request<{ ok: boolean; strategies: number }>("/api/live/paper/switch-all", {
      method: "POST", ...adm(password), body: JSON.stringify({ paused }),
    }),

  paperReset: (password: string, strategy: string) =>
    request<{ ok: boolean; reset_at: string }>(`/api/live/paper/${encodeURIComponent(strategy)}/reset`, {
      method: "POST", ...adm(password),
    }),

  ethLive: (password: string, signal?: AbortSignal) =>
    request<EthLive>("/api/live/eth", { ...adm(password), signal }),

  ethSettings: (password: string, body: Partial<Record<EthSettingKey, number | null>>) =>
    request<{ ok: boolean; chosen: Partial<Record<EthSettingKey, number>> }>("/api/live/eth/settings", {
      method: "POST",
      ...adm(password),
      body: JSON.stringify(body),
    }),

  ethTradeTargets: (password: string, id: number, body: { tp_pct: number | null; sl_pct: number | null }) =>
    request<{ ok: boolean; tp_pct: number; sl_pct: number }>(`/api/live/eth/positions/${id}/targets`, {
      method: "POST",
      ...adm(password),
      body: JSON.stringify(body),
    }),

  ethExtras: (password: string, signal?: AbortSignal) =>
    request<{ extras: EthExtra[] }>("/api/live/eth/extras", { ...adm(password), signal }),

  ethExtraChoose: (password: string, id: number, body: { action: "adopt" | "separate"; cost_usd?: number }) =>
    request<{ ok: boolean; tokens_raw: string; cost_usd: number }>(`/api/live/eth/positions/${id}/extra`, {
      method: "POST",
      ...adm(password),
      body: JSON.stringify(body),
    }),

  holdings: (password: string, signal?: AbortSignal) =>
    request<Holdings>("/api/live/holdings", { ...adm(password), signal }),

  holdingsTarget: (password: string, body: { account: string; mint: string; share: number;
    target_price: number | null; stop_price: number | null }) =>
    request<{ ok: boolean; message: string }>("/api/live/holdings/target", {
      method: "POST",
      ...adm(password),
      body: JSON.stringify(body),
    }),

  orders: (password: string, all: boolean, signal?: AbortSignal) =>
    request<{ orders: PriceOrderOut[] }>(`/api/live/orders${all ? "?all=true" : ""}`, { ...adm(password), signal }),

  placeOrder: (password: string, body: PriceOrderIn) =>
    request<{ ok: boolean; message: string; order: PriceOrderOut }>("/api/live/orders", {
      method: "POST",
      ...adm(password),
      body: JSON.stringify(body),
    }),

  cancelOrder: (password: string, id: number) =>
    request<{ ok: boolean; message: string }>(`/api/live/orders/${id}/cancel`, { method: "POST", ...adm(password) }),

  curveBots: (password: string, signal?: AbortSignal) =>
    request<CurveBots>("/api/live/curve-bots", { ...adm(password), signal }),

  setCurveBot: (password: string, account: string, strategy: string, body: CurveBotIn) =>
    request<{ ok: boolean; message: string }>(`/api/live/curve-bots/${encodeURIComponent(account)}/${encodeURIComponent(strategy)}`, {
      method: "PUT",
      ...adm(password),
      body: JSON.stringify(body),
    }),

  overview: (password: string, signal?: AbortSignal) =>
    request<AdminOverview>("/api/live/overview", { ...adm(password), signal }),

  accounts: (password: string, signal?: AbortSignal) =>
    request<AccountsList>("/api/live/accounts", { ...adm(password), signal }),

  createAccount: (password: string, body: Record<string, unknown>) =>
    request<{ account: TradingAccountCfg; secret: string | null; note?: string }>("/api/live/accounts", {
      method: "POST",
      ...adm(password),
      body: JSON.stringify(body),
    }),

  toggleLeader: (password: string, name: string, wallet: string, enabled: boolean, close_positions = false) =>
    request<{ account: TradingAccountCfg; closing: number }>(`/api/live/accounts/${encodeURIComponent(name)}/leaders/toggle`, {
      method: "POST", ...adm(password),
      body: JSON.stringify({ wallet, enabled, close_positions }),
    }),

  editAccount: (password: string, name: string, body: Record<string, unknown>) =>
    request<{ account: TradingAccountCfg }>(`/api/live/accounts/${encodeURIComponent(name)}`, {
      method: "PATCH",
      ...adm(password),
      body: JSON.stringify(body),
    }),

  // ---- registered users (session cookie) ----
  register: (email: string, password: string, name: string, lang = "ar", accept_terms = false, coupon = "") =>
    request<{ ok: boolean; status: string }>("/api/me/register", {
      method: "POST", credentials: "include",
      body: JSON.stringify({ email, password, name, lang, accept_terms, coupon: coupon || null }),
    }),

  applyCoupon: (code: string) =>
    request<{ code: string; percent: number; months: number | null }>("/api/me/coupon", {
      method: "POST", credentials: "include", body: JSON.stringify({ code }),
    }),

  coupons: (password: string) =>
    request<{ coupons: Coupon[] }>("/api/live/coupons", { ...adm(password) }),

  createCoupon: (password: string, body: Record<string, unknown>) =>
    request<{ coupon: Coupon }>("/api/live/coupons", {
      method: "POST", ...adm(password), body: JSON.stringify(body),
    }),

  editCoupon: (password: string, id: number, active: boolean) =>
    request<{ coupon: Coupon }>(`/api/live/coupons/${id}`, {
      method: "PATCH", ...adm(password), body: JSON.stringify({ active }),
    }),

  terms: () => request<PublicTerms>("/api/me/terms"),

  scout: (password: string) => request<ScoutList>("/api/live/scout", { ...adm(password) }),

  scoutAdd: (password: string, id: number, account = "main") =>
    request<{ ok: boolean }>(`/api/live/scout/${id}/add`, {
      method: "POST", ...adm(password), body: JSON.stringify({ account }),
    }),

  scorecard: (password: string) =>
    request<{ wallets: ScorecardWallet[] }>("/api/live/scorecard", { ...adm(password) }),

  scoreWallet: (password: string, wallet: string) =>
    request<WalletScore>("/api/live/scorecard", {
      method: "POST", ...adm(password), body: JSON.stringify({ wallet }),
    }),

  scoutDismiss: (password: string, id: number) =>
    request<{ ok: boolean }>(`/api/live/scout/${id}/dismiss`, { method: "POST", ...adm(password) }),

  telegramPrefs: (password: string) =>
    request<TelegramPrefs>("/api/live/telegram", { ...adm(password) }),

  setTelegramPrefs: (password: string, body: Record<string, boolean>) =>
    request<TelegramPrefs>("/api/live/telegram", { method: "PUT", ...adm(password), body: JSON.stringify(body) }),

  billing: (password: string) =>
    request<BillingAdmin>("/api/live/billing", { ...adm(password) }),

  billingConfig: (password: string, body: Partial<BillingConfig>) =>
    request<{ config: BillingConfig }>("/api/live/billing/config", {
      method: "PUT", ...adm(password), body: JSON.stringify(body),
    }),

  billAction: (password: string, id: number, action: "waive" | "paid" | "due", signature?: string) =>
    request<{ bill: Bill }>(`/api/live/billing/bills/${id}`, {
      method: "POST", ...adm(password), body: JSON.stringify({ action, signature }),
    }),

  setLang: (lang: string) =>
    request<{ lang: string }>("/api/me/lang", {
      method: "POST", credentials: "include", body: JSON.stringify({ lang }),
    }),

  adminStatus: () => request<{ has_admin: boolean }>("/api/live/admin/status"),
  adminMe: (password?: string) => request<{ email: string | null; via: string; totp_enabled?: boolean;
    mfa_session?: boolean; mfa_required?: boolean }>("/api/live/admin/me",
    password ? adm(password) : { credentials: "include" }),
  adminSetup: (current_password: string, email: string, password: string) =>
    request<{ ok: boolean; email: string }>("/api/live/admin/setup", {
      method: "POST", credentials: "include", body: JSON.stringify({ current_password, email, password }),
    }),

  login: (email: string, password: string, code?: string, recoveryCode?: string) =>
    request<{ ok: boolean; status: string; role?: string | null; recovery_codes_left?: number }>("/api/me/login", {
      method: "POST", credentials: "include",
      body: JSON.stringify({ email, password, code: code || null, recovery_code: recoveryCode || null }),
    }),

  passkeyLoginOptions: () =>
    request<{ options: Record<string, unknown>; state: string }>("/api/me/passkeys/login/options", { method: "POST" }),
  passkeyLogin: (state: string, credential: Record<string, unknown>) =>
    request<{ ok: boolean; status: string; role?: string | null }>("/api/me/passkeys/login", {
      method: "POST", credentials: "include", body: JSON.stringify({ state, credential }),
    }),
  passkeyRegisterOptions: (password: string) =>
    request<{ options: Record<string, unknown>; state: string }>("/api/me/passkeys/register/options", {
      method: "POST", credentials: "include", body: JSON.stringify({ password }),
    }),
  passkeyRegister: (state: string, credential: Record<string, unknown>, name: string) =>
    request<{ id: number; name: string }>("/api/me/passkeys/register", {
      method: "POST", credentials: "include", body: JSON.stringify({ state, credential, name }),
    }),
  passkeys: () =>
    request<{ passkeys: { id: number; name: string; created_at: string | null; last_used_at: string | null }[] }>(
      "/api/me/passkeys", { credentials: "include" }),
  passkeyDelete: (id: number, password: string) =>
    request<{ ok: boolean }>(`/api/me/passkeys/${id}/delete`, {
      method: "POST", credentials: "include", body: JSON.stringify({ password }),
    }),

  logout: () => request<{ ok: boolean }>("/api/me/logout", { method: "POST", credentials: "include" }),

  me: (signal?: AbortSignal) => request<Me>("/api/me", { credentials: "include", signal }),

  mySettings: (body: Record<string, unknown>) =>
    request<{ settings: MySettings }>("/api/me/account", {
      method: "PATCH", credentials: "include", body: JSON.stringify(body),
    }),

  withdrawAddresses: () =>
    request<{ enabled: boolean; cooldown_hours: number;
      addresses: { id: number; address: string; label: string; active_at: string; active: boolean }[] }>(
      "/api/me/withdraw-addresses", { credentials: "include" }),

  addWithdrawAddress: (password: string, code: string, address: string, label: string) =>
    request<{ id: number }>("/api/me/withdraw-addresses", {
      method: "POST", credentials: "include", body: JSON.stringify({ password, code, address, label }),
    }),

  removeWithdrawAddress: (id: number, password: string, code: string) =>
    request<{ ok: boolean }>(`/api/me/withdraw-addresses/${id}/remove`, {
      method: "POST", credentials: "include", body: JSON.stringify({ password, code }),
    }),

  setWithdrawAllowlist: (password: string, code: string, enabled: boolean) =>
    request<{ enabled: boolean }>("/api/me/withdraw-allowlist", {
      method: "POST", credentials: "include", body: JSON.stringify({ password, code, enabled }),
    }),

  revealKey: (password: string, code: string) =>
    request<{ secret: string; pubkey: string }>("/api/me/account/reveal-key", {
      method: "POST", credentials: "include", body: JSON.stringify({ password, code }),
    }),

  withdraw: (password: string, to: string, sol: number | null, code: string) =>
    request<{ ok: boolean; sol: number; signature: string; status?: "confirmed" | "unknown"; message?: string }>(
      "/api/me/account/withdraw", {
      method: "POST", credentials: "include", body: JSON.stringify({ password, to, sol, all: sol == null, code }),
    }),

  forgot: (email: string) =>
    request<{ ok: boolean; message: string }>("/api/me/forgot", { method: "POST", body: JSON.stringify({ email }) }),

  resetPassword: (token: string, password: string) =>
    request<{ ok: boolean; withdraw_lock_hours: number }>("/api/me/reset", {
      method: "POST", credentials: "include", body: JSON.stringify({ token, password }),
    }),

  totpSetup: (password: string) =>
    request<{ secret: string; uri: string; qr: string }>("/api/me/2fa/setup", {
      method: "POST", credentials: "include", body: JSON.stringify({ password }),
    }),

  totpEnable: (code: string) =>
    request<{ ok: boolean }>("/api/me/2fa/enable", {
      method: "POST", credentials: "include", body: JSON.stringify({ code }),
    }),

  totpDisable: (password: string, code: string, recoveryCode?: string) =>
    request<{ ok: boolean }>("/api/me/2fa/disable", {
      method: "POST", credentials: "include",
      body: JSON.stringify({ password, code: recoveryCode ? null : code, recovery_code: recoveryCode || null }),
    }),

  /** Two-step recovery codes: only the count is ever readable; a new set is shown once by recoveryCodesNew. */
  recoveryCodes: () =>
    request<{ totp_enabled: boolean; total: number; remaining: number; created_at: string | null }>(
      "/api/me/recovery-codes", { credentials: "include", cache: "no-store" }),
  recoveryCodesNew: (password: string, code: string) =>
    request<{ codes: string[]; count: number }>("/api/me/recovery-codes", {
      method: "POST", credentials: "include", cache: "no-store", body: JSON.stringify({ password, code }),
    }),

  mySell: (id: number, share: number) =>
    request<{ queued: boolean; message: string }>(`/api/me/positions/${id}/sell`, {
      method: "POST", credentials: "include", body: JSON.stringify({ share }),
    }),

  telegramLink: () =>
    request<{ url: string; bot: string }>("/api/me/telegram/link", { method: "POST", credentials: "include" }),

  telegramUnlink: () =>
    request<{ ok: boolean }>("/api/me/telegram/unlink", { method: "POST", credentials: "include" }),

  telegramDaily: (daily: boolean) =>
    request<{ daily: boolean }>("/api/me/telegram/daily", {
      method: "POST", credentials: "include", body: JSON.stringify({ daily }),
    }),

  changePassword: (current: string, next: string) =>
    request<{ ok: boolean }>("/api/me/password", {
      method: "POST", credentials: "include", body: JSON.stringify({ current, new: next }),
    }),

  // ---- admin: users ----
  users: (password: string) =>
    request<{ users: SiteUser[] }>("/api/live/users", { ...adm(password) }),

  approveUser: (password: string, id: number, body: Record<string, unknown>) =>
    request<{ status: string }>(`/api/live/users/${id}/approve`, {
      method: "POST", ...adm(password), body: JSON.stringify(body),
    }),

  resetLink: (password: string, id: number) =>
    request<{ link: string; minutes: number }>(`/api/live/users/${id}/reset-link`, {
      method: "POST", ...adm(password),
    }),

  reset2fa: (password: string, id: number) =>
    request<{ ok: boolean; withdraw_lock_hours: number }>(`/api/live/users/${id}/reset-2fa`, {
      method: "POST", ...adm(password),
    }),

  audit: (password: string, q: string, limit = 200) =>
    request<{ entries: AuditEntry[] }>(`/api/live/audit?limit=${limit}&q=${encodeURIComponent(q)}`, {
      ...adm(password),
    }),

  blockUser: (password: string, id: number, blocked: boolean) =>
    request<{ status: string }>(`/api/live/users/${id}/block`, {
      method: "POST", ...adm(password), body: JSON.stringify({ blocked }),
    }),

  signals: (minScore: number, limit = 30, signal?: AbortSignal) =>
    request<SignalOut[]>(`/api/signals${qs({ min_score: minScore, limit })}`, { signal }),

  smartWallets: (signal?: AbortSignal) => request<SmartWalletList>("/api/smart-wallets?limit=50", { signal }),

  analyze: (chain: Chain, address: string, signal?: AbortSignal) =>
    request<AIAnalysis>("/api/ai-analyze", {
      method: "POST",
      body: JSON.stringify({ chain, address }),
      signal,
    }),

  // ---- research (admin + second factor; simulated results are labelled as such) ----
  researchSnapshot: (password: string, signal?: AbortSignal) =>
    request<ResearchSnapshotOut>("/api/research/snapshot", { ...adm(password), signal }),
  researchHealth: (password: string, signal?: AbortSignal) =>
    request<ResearchHealth>("/api/research/health", { ...adm(password), signal }),
  researchPipeline: (password: string, signal?: AbortSignal) =>
    request<ResearchPipeline>("/api/research/pipeline", { ...adm(password), signal }),
  researchBaseline: (password: string, horizon: string, signal?: AbortSignal) =>
    request<ResearchBaseline>(`/api/research/baseline${qs({ horizon })}`, { ...adm(password), signal }),
  researchBacktests: (password: string, signal?: AbortSignal) =>
    request<{ items: BacktestRunOut[] }>("/api/research/backtests", { ...adm(password), signal }),
  researchBacktest: (password: string, runId: string, signal?: AbortSignal) =>
    request<BacktestDetail>(`/api/research/backtests/${encodeURIComponent(runId)}?trades=0`, { ...adm(password), signal }),
  smOverview: (password: string, signal?: AbortSignal) =>
    request<SmOverview>("/api/research/sm/overview", { ...adm(password), signal }),
  smWallets: (password: string, params: { state?: string; sort?: string; page?: number }, signal?: AbortSignal) =>
    request<SmWalletList>(`/api/research/sm/wallets${qs(params)}`, { ...adm(password), signal }),
  smWallet: (password: string, chain: string, address: string, signal?: AbortSignal) =>
    request<SmWalletDetail>(`/api/research/sm/wallets/${encodeURIComponent(chain)}/${encodeURIComponent(address)}`,
      { ...adm(password), signal }),
  smClusters: (password: string, signal?: AbortSignal) =>
    request<SmClusterList>("/api/research/sm/clusters", { ...adm(password), signal }),
  smCopyLatency: (password: string, signal?: AbortSignal) =>
    request<SmCopyLatency>("/api/research/sm/copy-latency", { ...adm(password), signal }),
  smTokens: (password: string, signal?: AbortSignal) =>
    request<SmTokenRows>("/api/research/sm/tokens", { ...adm(password), signal }),
  smValidation: (password: string, horizon: string, signal?: AbortSignal) =>
    request<SmValidation>(`/api/research/sm/validation${qs({ horizon })}`, { ...adm(password), signal }),
  // Early Discovery / Anti-Manipulation research (admin + second factor; read-only)
  early: <T,>(password: string, path: string, params: Record<string, string | number | undefined> = {}, signal?: AbortSignal) =>
    request<T>(`/api/research/early/${path}${qs(params)}`, { ...adm(password), signal }),
  // Entry Timing / Alpha Scoring V2 research (admin + second factor; read-only, experimental, simulated)
  alpha: <T,>(password: string, path: string, params: Record<string, string | number | undefined> = {}, signal?: AbortSignal) =>
    request<T>(`/api/research/alpha/${path}${qs(params)}`, { ...adm(password), signal }),
  researchRunBacktest: (password: string, body: Record<string, unknown>) =>
    request<BacktestRunOut>("/api/research/backtests", { method: "POST", body: JSON.stringify(body), ...adm(password) }),
};
