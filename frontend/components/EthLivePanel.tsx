"use client";

import { Activity, AlertTriangle, ExternalLink, History, SlidersHorizontal } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import { EthExtrasPanel } from "@/components/EthExtrasPanel";
import { Badge, Empty, Panel, Segmented, StatTile } from "@/components/ui";
import { api, ApiError } from "@/lib/api";
import { ago, price } from "@/lib/format";
import type { EthLive, EthSettingKey, LivePositionOut } from "@/lib/types";

/** The open trades are valued at a real KyberSwap sell quote, cached ~20 s on the server: no need to poll faster. */
const REFRESH_MS = 10_000;

function money(v: number | null | undefined, signed = false) {
  if (v == null) return "—";
  const s = Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return signed ? `${v >= 0 ? "+" : "−"}$${s}` : `$${s}`;
}

function signedPct(v: number | null | undefined) {
  if (v == null || !Number.isFinite(v)) return "—";
  return `${v >= 0 ? "+" : "−"}${Math.abs(v).toFixed(1)}%`;
}

function tone(v: number | null | undefined) {
  if (v == null || v === 0) return "";
  return v > 0 ? "text-bull" : "text-bear";
}

function short(a: string) {
  return `${a.slice(0, 6)}…${a.slice(-4)}`;
}

function held(from: string | null, to: string | number | null) {
  if (!from) return "—";
  const end = typeof to === "number" ? to : to ? Date.parse(to) : Date.now();
  const m = Math.max(0, Math.round((end - Date.parse(from)) / 60_000));
  return m < 60 ? `${m}m` : `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, "0")}m`;
}

function EthTx({ sig, label }: { sig?: string | null; label: string }) {
  if (!sig) return null;
  if (sig.startsWith("dry-")) return <span className="text-faint">{label}: simulated</span>;
  return (
    <a href={`https://etherscan.io/tx/${sig}`} target="_blank" rel="noreferrer"
      className="inline-flex items-center gap-0.5 text-accent hover:underline">
      {label} <ExternalLink className="size-3" />
    </a>
  );
}

function Token({ p }: { p: LivePositionOut }) {
  return (
    <div className="flex flex-col">
      <a href={`/token/ethereum/${p.token_address}`} className="font-semibold hover:text-mint">${p.symbol || short(p.token_address)}</a>
      <a href={`https://dexscreener.com/ethereum/${p.token_address}`} target="_blank" rel="noreferrer"
        className="num inline-flex items-center gap-0.5 text-xs text-faint hover:text-accent">
        {short(p.token_address)} <ExternalLink className="size-3" />
      </a>
    </div>
  );
}

const sellFill = (p: LivePositionOut) => [...(p.fills ?? [])].reverse().find((f) => f.side === "sell");

const REASON: Record<string, { label: string; tone: "mint" | "bear" | "gold" | "muted" }> = {
  take_profit: { label: "Take profit", tone: "mint" },
  stop_loss: { label: "Stop loss", tone: "bear" },
  max_hold: { label: "Time limit", tone: "gold" },
};

type Filter = "all" | "wins" | "losses";

const SETTINGS: { key: EthSettingKey; label: string; unit: string; hint: string }[] = [
  { key: "trade_usd", label: "Per trade", unit: "$", hint: "each buy" },
  { key: "max_open_usd", label: "Capital (max open)", unit: "$", hint: "all open trades together" },
  { key: "max_daily_loss_usd", label: "Daily loss limit", unit: "$", hint: "no new buys past it (24 h)" },
  { key: "tp_pct", label: "Take profit", unit: "%", hint: "sell at +this %" },
  { key: "sl_pct", label: "Stop loss", unit: "%", hint: "sell at this % (negative)" },
];

/** The trader's size, limits, target and stop. An empty box = the server's default. Applies within ~20 s, open
 * trades included (their target and stop). */
function SettingsPanel({ data, password, onSaved }: { data: EthLive; password: string; onSaved: () => Promise<void> }) {
  const fromData = () => Object.fromEntries(SETTINGS.map(({ key }) => [key, data.settings.chosen[key] != null
    ? String(data.settings.chosen[key]) : ""])) as Record<EthSettingKey, string>;
  const [form, setForm] = useState<Record<EthSettingKey, string>>(fromData);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);
  const box = "num w-28 rounded-md border border-line bg-carbon px-2 py-1.5 text-sm text-ink outline-none focus:border-gold/70";

  async function save(reset = false) {
    const body: Partial<Record<EthSettingKey, number | null>> = {};
    for (const { key, label } of SETTINGS) {
      const raw = reset ? "" : form[key].trim();
      if (raw === "") { body[key] = null; continue; }
      const v = Number(raw);
      const [lo, hi] = data.settings.limits[key];
      if (!Number.isFinite(v) || v < lo || v > hi) {
        setNote({ ok: false, text: `${label} must be between ${lo} and ${hi}.` });
        return;
      }
      body[key] = v;
    }
    setBusy(true);
    setNote(null);
    try {
      const r = await api.ethSettings(password, body);
      setForm(Object.fromEntries(SETTINGS.map(({ key }) => [key, r.chosen[key] != null ? String(r.chosen[key]) : ""])) as Record<EthSettingKey, string>);
      setNote({ ok: true, text: "Saved. The trader uses it within about 20 seconds." });
      await onSaved();
    } catch (e) {
      setNote({ ok: false, text: e instanceof ApiError ? e.message : "Could not save." });
    } finally {
      setBusy(false);
    }
  }

  return (
    <Panel icon={<SlidersHorizontal />} title="Settings" meta="empty = default · applies to open trades too">
      <div className="flex flex-wrap items-end gap-4">
        {SETTINGS.map(({ key, label, unit, hint }) => (
          <label key={key} className="flex flex-col gap-1 text-xs text-muted">
            <span className="font-semibold text-ink">{label} ({unit})</span>
            <input className={box} inputMode="decimal" value={form[key]}
              placeholder={`${data.settings.defaults[key]} (default)`}
              onChange={(e) => setForm({ ...form, [key]: e.target.value })} />
            <span className="text-faint">{hint}</span>
          </label>
        ))}
      </div>
      <div className="mt-4 flex flex-wrap items-center gap-2 text-sm">
        <button disabled={busy} onClick={() => save()}
          className="rounded-md bg-gold px-3 py-1.5 font-semibold text-carbon hover:brightness-110 disabled:opacity-50">
          Save settings
        </button>
        <button disabled={busy} onClick={() => save(true)}
          className="rounded-md border border-line px-3 py-1.5 text-muted disabled:opacity-50">
          Back to defaults
        </button>
        {note && <span className={note.ok ? "text-bull" : "text-bear"}>{note.text}</span>}
      </div>
    </Panel>
  );
}

/** The Ethereum signal trader on the Live page: wallet, limits, open trades at a real sell quote, and history. */
export function EthLivePanel({ password, now }: { password: string; now: number }) {
  const [data, setData] = useState<EthLive | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [f, setF] = useState<Filter>("all");

  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      setData(await api.ethLive(password, signal));
      setError(null);
    } catch (e) {
      if (signal?.aborted) return;
      setError(e instanceof ApiError ? e.message : "Could not load the Ethereum trader.");
    }
  }, [password]);

  useEffect(() => {
    const ctl = new AbortController();
    load(ctl.signal);
    const id = setInterval(() => !document.hidden && load(ctl.signal), REFRESH_MS);
    return () => {
      clearInterval(id);
      ctl.abort();
    };
  }, [load]);

  if (!data) {
    return error ? <p className="card border-bear/40 p-4 text-sm text-bear">{error}</p> : (
      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        {[0, 1, 2, 3].map((i) => <span key={i} className="skeleton h-28 rounded-2xl" />)}
      </div>
    );
  }

  const total = data.realized_usd + (data.unrealized_usd ?? 0);
  const rows = data.closed.filter((p) => f === "all" || (f === "wins" ? (p.pnl_usd ?? 0) > 0 : (p.pnl_usd ?? 0) <= 0));
  const net = rows.reduce((s, p) => s + (p.pnl_usd ?? 0), 0);
  const holdMs = data.max_hold_minutes * 60_000;

  return (
    <div className="flex flex-col gap-6">
      {error && <p className="card border-bear/40 p-4 text-sm text-bear">{error}</p>}

      <div className="flex flex-wrap items-center gap-2 text-sm text-muted">
        <Badge tone={data.mode === "live" ? "mint" : data.mode === "dry" ? "gold" : "muted"} dot>
          {data.mode === "live" ? "ETH LIVE" : data.mode === "dry" ? "ETH DRY-RUN" : "ETH OFF"}
        </Badge>
        {data.paused && <Badge tone="gold">buys paused</Badge>}
        <span>
          Score ≥ {data.min_score}, round trip ≤ {data.max_roundtrip_pct}% · {money(data.trade_usd)} a trade ·
          sell at +{data.tp_pct}% / {data.sl_pct}% / {data.max_hold_minutes / 60}h
        </span>
        {data.address && (
          <a href={`https://etherscan.io/address/${data.address}`} target="_blank" rel="noreferrer"
            className="num inline-flex items-center gap-0.5 text-accent hover:underline">
            {short(data.address)} <ExternalLink className="size-3" />
          </a>
        )}
        {data.mode === "off" && <span className="text-faint">The trader is off: showing the last dry run.</span>}
      </div>

      <section className="grid grid-cols-2 gap-3 sm:gap-4 lg:grid-cols-4">
        <StatTile label="ETH trader P&L" value={money(total, true)} tone={tone(total) || "text-ink"}
          sub={`realized ${money(data.realized_usd, true)} · open ${money(data.unrealized_usd, true)}`} />
        <StatTile label="Realized · 24h" value={money(data.realized_24h, true)} tone={tone(data.realized_24h) || "text-ink"}
          sub={`daily loss limit ${money(data.max_daily_loss_usd)}`} />
        <StatTile label="In open trades" value={money(data.open_cost_usd)}
          sub={`${data.open.length} open · limit ${money(data.max_open_usd)}`} />
        <StatTile label="Closed trades" value={String(data.closed.length)}
          sub={data.win_rate != null ? `${data.wins} won · ${Math.round(data.win_rate * 100)}% win rate` : "none yet"} />
        {data.eth_balance != null && (
          <StatTile label="Wallet" value={`${data.eth_balance.toFixed(4)} ETH`}
            sub={`≈ ${money(data.eth_balance_usd)}${data.eth_usd ? ` · ETH ${money(data.eth_usd)}` : ""}`} />
        )}
      </section>

      <SettingsPanel data={data} password={password} onSaved={() => load()} />

      {data.mode === "live" && <EthExtrasPanel password={password} onChanged={() => load()} />}

      <Panel icon={<Activity />} title={`Open trades · ${data.open.length}`}
        meta="valued at a real sell quote (KyberSwap, after gas)" flush>
        {data.open.length === 0 ? <Empty>No open trades. The trader buys on the next Ethereum signal that passes.</Empty> : (
          <div className="overflow-x-auto">
            <table className="data-table min-w-[1000px]">
              <thead>
                <tr>
                  <th className="text-left">Token</th>
                  <th className="text-right">Held</th>
                  <th className="text-right">Buy price</th>
                  <th className="text-right">Price now</th>
                  <th className="text-right">Sells at</th>
                  <th className="text-right">Cost</th>
                  <th className="text-right">Worth now</th>
                  <th className="text-right">P&amp;L</th>
                  <th className="text-left">Tx</th>
                </tr>
              </thead>
              <tbody>
                {data.open.map((p) => {
                  const age = p.opened_at ? now - Date.parse(p.opened_at) : 0;
                  return (
                    <tr key={p.id}>
                      <td><Token p={p} /></td>
                      <td className="num text-right">
                        {held(p.opened_at, now)}
                        <div className="text-xs text-faint">sells by {Math.max(0, Math.round((holdMs - age) / 60_000))}m</div>
                      </td>
                      <td className="num text-right">{price(p.entry_price)}</td>
                      <td className={`num text-right ${tone(p.price_now != null && p.entry_price != null ? p.price_now - p.entry_price : null)}`}>
                        {price(p.price_now)}
                      </td>
                      <td className="num text-right text-xs">
                        <div className="text-bull">TP {price(p.tp_price)}</div>
                        <div className="text-bear">SL {price(p.sl_price)}</div>
                      </td>
                      <td className="num text-right">{money(p.cost_usd)}</td>
                      <td className="num text-right">{money(p.value_usd)}</td>
                      <td className={`num text-right font-semibold ${tone(p.unrealized_usd)}`}>
                        {money(p.unrealized_usd, true)}
                        <div className="text-xs">{signedPct(p.unrealized_pct)}</div>
                      </td>
                      <td className="text-xs"><EthTx sig={p.buy_signature} label="buy" />
                        {p.error && <div className="text-bear" title={p.error}>sell error</div>}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      <Panel icon={<History />} title="History"
        meta={<>{rows.length} trades · net <span className={tone(net)}>{money(net, true)}</span></>}
        actions={<Segmented label="Result" value={f} onChange={setF}
          options={[{ value: "all", label: "All" }, { value: "wins", label: "Wins" }, { value: "losses", label: "Losses" }]} />}
        flush>
        {rows.length === 0 ? <Empty>No closed trades yet.</Empty> : (
          <div className="overflow-x-auto">
            <table className="data-table min-w-[1080px]">
              <thead>
                <tr>
                  <th className="text-left">Token</th>
                  <th className="text-right">Opened</th>
                  <th className="text-right">Held</th>
                  <th className="text-right">Buy price</th>
                  <th className="text-right">Sell price</th>
                  <th className="text-right">Cost</th>
                  <th className="text-right">Sold for</th>
                  <th className="text-right">P&amp;L</th>
                  <th className="text-left">Exit</th>
                  <th className="text-left">Tx</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((p) => {
                  const r = REASON[p.exit_reason ?? ""] ?? { label: p.exit_reason ?? "—", tone: "muted" as const };
                  const pnlPct = p.pnl_usd != null && p.cost_usd ? (p.pnl_usd / p.cost_usd) * 100 : null;
                  return (
                    <tr key={p.id}>
                      <td><Token p={p} /></td>
                      <td className="num text-right text-muted">{ago(p.opened_at, now)}</td>
                      <td className="num text-right">{held(p.opened_at, p.closed_at)}</td>
                      <td className="num text-right">{price(p.entry_price)}</td>
                      <td className={`num text-right ${tone(p.pnl_usd)}`}>{price(p.exit_price)}</td>
                      <td className="num text-right">{money(p.cost_usd)}</td>
                      <td className="num text-right">{money(p.proceeds_usd)}</td>
                      <td className={`num text-right font-semibold ${tone(p.pnl_usd)}`}>
                        {money(p.pnl_usd, true)}
                        <div className="text-xs">{signedPct(pnlPct)}</div>
                      </td>
                      <td><Badge tone={r.tone}>{r.label}</Badge></td>
                      <td className="flex flex-col gap-0.5 text-xs">
                        <EthTx sig={p.buy_signature} label="buy" />
                        <EthTx sig={sellFill(p)?.sig} label="sell" />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      {data.failed.length > 0 && (
        <Panel icon={<AlertTriangle />} title={`Not counted · ${data.failed.length}`} meta="trades marked failed (excluded from P&L)">
          <ul className="flex flex-col gap-1 text-sm">
            {data.failed.map((p) => (
              <li key={p.id} className="text-muted">
                <span className="font-semibold text-ink">${p.symbol}</span> · {ago(p.opened_at, now)} · {p.error || "failed"}
              </li>
            ))}
          </ul>
        </Panel>
      )}
    </div>
  );
}
