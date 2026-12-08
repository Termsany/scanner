"use client";

import { useEffect, useState } from "react";

import { Badge, Empty, Panel, StatTile } from "@/components/ui";
import { api, ApiError } from "@/lib/api";
import type { PaperArm, PaperTradeRow, ResearchSnapshot, ResearchSnapshotOut } from "@/lib/types";

const ARMS: { key: string; label: string }[] = [
  { key: "A_v1", label: "A · V1" },
  { key: "B_v2", label: "B · Alpha V2" },
  { key: "B_v2_exit", label: "B′ · V2 exits" },
];
const usd = (v: number | null | undefined) => (v == null ? "—" : `${v < 0 ? "-" : "+"}$${Math.abs(v).toFixed(2)}`);
const pct = (v: number | null | undefined, d = 1) => (v == null ? "—" : `${v.toFixed(d)}%`);
const share = (v: number | null | undefined) => (v == null ? "—" : `${(v * 100).toFixed(0)}%`);
const num = (v: number | null | undefined, d = 2) => (v == null ? "—" : v.toFixed(d));
const short = (t: string) => `${t.slice(0, 6)}…${t.slice(-4)}`;
const when = (t: string | null) => (t ? t.slice(5, 16).replace("T", " ") : "—");
const tone = (v: number | null | undefined) => (v == null ? undefined : v >= 0 ? "mint" : "bear");
const textTone = (v: number | null | undefined) => (v == null || v === 0 ? undefined : v > 0 ? "text-bull" : "text-bear");
function ago(s: number) {
  if (s < 120) return `${Math.round(s)}s ago`;
  if (s < 7200) return `${Math.round(s / 60)}m ago`;
  return `${Math.round(s / 3600)}h ago`;
}

function Trades({ rows, empty }: { rows: PaperTradeRow[]; empty: string }) {
  if (!rows.length) return <Empty>{empty}</Empty>;
  return (
    <div className="overflow-x-auto">
      <table className="data-table w-full text-sm">
        <thead><tr>
          <th className="text-left">Signal (UTC)</th><th className="text-left">Token</th><th>Score</th>
          <th className="text-left">Regime</th><th className="text-left">Status</th><th>Entry</th>
          <th>Net</th><th>Net %</th><th>MFE</th><th>MAE</th>
        </tr></thead>
        <tbody>
          {rows.map((r) => (
            <tr key={`${r.arm}-${r.event_id}`}>
              <td>{when(r.signal_time)}</td>
              <td><a className="underline decoration-dotted" href={`/token/solana/${r.token}`}>{short(r.token)}</a></td>
              <td className="num">{num(r.score, 0)}</td>
              <td>{r.regime}</td>
              <td>{r.status !== "filled" ? <Badge tone="muted">{r.reason}</Badge>
                : r.open ? <Badge tone="sky">open</Badge> : <Badge tone={tone(r.net_pnl_usd)}>{r.reason}</Badge>}</td>
              <td className="num">{when(r.entry_time)}</td>
              <td className="num">{r.status === "filled" ? usd(r.net_pnl_usd) : "—"}</td>
              <td className="num">{r.status === "filled" ? pct(r.net_pct) : "—"}</td>
              <td className="num">{pct(r.mfe_pct, 0)}</td>
              <td className="num">{pct(r.mae_pct, 0)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function ArmTable({ arms }: { arms: Record<string, PaperArm> }) {
  const rows: [string, (a: PaperArm) => React.ReactNode][] = [
    ["Signals", (a) => a.signals_in],
    ["Trades opened", (a) => a.trades_opened],
    ["Closed / still open", (a) => `${a.trades_closed} / ${a.trades_open_marked}`],
    ["Failed entries", (a) => a.failed_tx],
    ["Win rate", (a) => share(a.win_rate)],
    ["Net PnL", (a) => usd(a.net_total_usd)],
    ["Realized / unrealized", (a) => `${usd(a.realized_net_usd)} / ${usd(a.unrealized_net_usd)}`],
    ["Return on $1,000", (a) => pct(a.net_return_pct_of_capital, 2)],
    ["Profit factor", (a) => num(a.profit_factor)],
    ["Expectancy / trade", (a) => usd(a.expectancy_usd)],
    ["Max drawdown", (a) => pct(a.max_drawdown_pct, 2)],
    ["Entry latency p50", (a) => (a.entry_latency_s.p50 == null ? "—" : `${a.entry_latency_s.p50.toFixed(0)} s`)],
    ["Effective sample", (a) => `${num(a.effective_sample?.ess, 0)} (${a.effective_sample?.tokens ?? 0} tokens)`],
  ];
  const present = ARMS.filter((x) => arms[x.key]);
  return (
    <table className="data-table w-full text-sm">
      <thead><tr><th className="text-left" />{present.map((x) => <th key={x.key}>{x.label}</th>)}</tr></thead>
      <tbody>{rows.map(([label, f]) => (
        <tr key={label}><td>{label}</td>{present.map((x) => <td key={x.key} className="num">{f(arms[x.key])}</td>)}</tr>
      ))}</tbody>
    </table>
  );
}

/** V1 vs Alpha V2 shadow paper portfolios from the isolated research stack (a snapshot file; nothing here trades). */
export function ResearchPaper({ cred }: { cred: string }) {
  const [d, setD] = useState<ResearchSnapshotOut | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    const ctl = new AbortController();
    const load = () => api.researchSnapshot(cred, ctl.signal).then((x) => { setD(x); setError(null); })
      .catch((e) => (e as Error).name !== "AbortError" && setError(e instanceof ApiError ? e.message : "Could not load"));
    load();
    const t = setInterval(load, 60_000);
    return () => { clearInterval(t); ctl.abort(); };
  }, [cred]);
  if (error) return <Empty>{error}</Empty>;
  if (!d) return <Empty>Loading…</Empty>;
  if (!d.available) return <Empty>Research snapshot not available: {d.reason}</Empty>;
  const s: ResearchSnapshot = d.snapshot;
  const p = s.paper;
  const v1 = p.arms.A_v1;
  const v2 = p.arms.B_v2;
  const v2rows = p.trades.B_v2 ?? [];
  const v1rows = (p.trades.A_v1 ?? []).filter((r) => r.status === "filled");
  const decisions = Object.entries(s.alpha_v2_decisions_24h).sort((a, b) => b[1] - a[1]);
  const engines = Object.entries(p.engines).filter(([, v]) => v && typeof v === "object" && "state" in (v as object)) as
    [string, { missing_rate: number | null; state: string }][];
  return (
    <div className="flex flex-col gap-6">
      <div className="flex flex-wrap items-center gap-2">
        <Badge tone="gold">SIMULATED</Badge>
        <Badge tone="muted">research paper portfolios — virtual positions, no wallet, no transactions</Badge>
        <Badge tone={d.stale ? "bear" : "mint"}>snapshot {ago(d.age_s)}</Badge>
        <Badge tone="muted">window {p.window.days} d · profile {p.profile ?? "—"} · rev {s.revision ?? "?"}</Badge>
      </div>
      <p className="text-sm text-muted">{p.verdict}</p>
      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        <StatTile label="V1 net PnL" value={usd(v1?.net_total_usd)} tone={textTone(v1?.net_total_usd)}
          sub={`${v1?.trades_opened ?? 0} trades · win ${share(v1?.win_rate)}`} />
        <StatTile label="V2 net PnL" value={usd(v2?.net_total_usd)} tone={textTone(v2?.net_total_usd)}
          sub={`${v2?.trades_opened ?? 0} trades · win ${share(v2?.win_rate)}`} />
        <StatTile label="Open positions" value={p.positions_open.length}
          sub={`V1 ${v1?.trades_open_marked ?? 0} · V2 ${v2?.trades_open_marked ?? 0}`} />
        <StatTile label="V2 signals" value={v2?.signals_in ?? 0}
          sub={`V1 ${v1?.signals_in ?? 0} · skipped (no price) V1 ${p.skipped_signals.A_v1 ?? 0}`} />
      </div>
      <Panel title="V1 vs Alpha V2 (shadow paper)" meta={`${when(p.window.start)} → ${when(p.window.end)} UTC`} flush>
        <ArmTable arms={p.arms} />
      </Panel>
      <Panel title="Open positions" meta="marked at the last observed price" flush>
        <Trades rows={p.positions_open} empty="No open positions." />
      </Panel>
      <Panel title="Alpha V2 trades" meta={`${v2rows.length} rows`} flush>
        <Trades rows={v2rows} empty="No Alpha V2 entries in this window." />
      </Panel>
      <Panel title="V1 trades" meta={`${v1rows.length} filled · newest first`} flush>
        <Trades rows={v1rows} empty="No V1 trades in this window." />
      </Panel>
      <div className="grid gap-6 lg:grid-cols-2">
        <Panel title="Alpha V2 decisions (24 h)" flush>
          {decisions.length ? (
            <table className="data-table w-full text-sm"><tbody>{decisions.map(([k, n]) => (
              <tr key={k}><td>{k}</td><td className="num">{n}</td></tr>
            ))}</tbody></table>
          ) : <Empty>No evaluations in the last 24 h.</Empty>}
        </Panel>
        <Panel title="Engines" meta="share of evaluations with this input present" flush>
          <table className="data-table w-full text-sm"><tbody>{engines.map(([k, v]) => (
            <tr key={k}><td>{k.replace(/_/g, " ")}</td>
              <td><Badge tone={v.state === "available" ? "mint" : v.state === "warming_up" ? "gold" : "bear"}>{v.state}</Badge></td>
              <td className="num">{v.missing_rate == null ? "—" : `${(100 - v.missing_rate * 100).toFixed(0)}%`}</td></tr>
          ))}</tbody></table>
        </Panel>
      </div>
    </div>
  );
}
