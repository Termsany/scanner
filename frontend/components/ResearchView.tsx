"use client";

import { Activity, Brain, Crosshair, FlaskConical, Gauge, Microscope, Play, Radar } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import { adminCredential } from "@/components/AdminAuth";
import { AlphaV2Research } from "@/components/AlphaV2Research";
import { AppNav } from "@/components/AppNav";
import { EarlyDiscoveryResearch } from "@/components/EarlyDiscoveryResearch";
import { SmartMoneyResearch } from "@/components/SmartMoneyResearch";
import { Badge, button, Empty, PageHeader, pageMain, Panel, SectionTabs, Segmented, StatTile } from "@/components/ui";
import { api, ApiError } from "@/lib/api";
import type { BacktestDetail, BacktestRunOut, ResearchBaseline, ResearchGroup, ResearchHealth } from "@/lib/types";

type Tab = "baseline" | "backtests" | "smart" | "early" | "alpha" | "health";
const HORIZONS = ["1h", "6h", "24h", "72h", "7d"] as const;

function pct(v: number | null | undefined, digits = 1) {
  return v == null ? "—" : `${v.toFixed(digits)}%`;
}
function share(v: number | null | undefined) {
  return v == null ? "—" : `${(v * 100).toFixed(0)}%`;
}
function ci(v: [number, number] | null | undefined, asShare = false) {
  if (!v) return "";
  return asShare ? `${(v[0] * 100).toFixed(0)}–${(v[1] * 100).toFixed(0)}%` : `${v[0].toFixed(1)} to ${v[1].toFixed(1)}%`;
}
function ago(s: number | null | undefined) {
  if (s == null) return "never";
  if (s < 120) return `${Math.round(s)}s ago`;
  if (s < 7200) return `${Math.round(s / 60)}m ago`;
  return `${Math.round(s / 3600)}h ago`;
}

function GroupTable({ title, rows }: { title: string; rows: Record<string, ResearchGroup> }) {
  const keys = Object.keys(rows);
  return (
    <Panel title={title} meta={`${keys.length} groups`} flush>
      {keys.length === 0 ? <Empty>No measured events.</Empty> : (
        <div className="overflow-x-auto">
          <table className="data-table w-full text-sm">
            <thead>
              <tr><th className="text-left">Group</th><th>n</th><th>Complete</th><th>Net mean</th><th>Net win</th>
                <th>Target first</th><th>Rug</th></tr>
            </thead>
            <tbody>
              {keys.map((k) => {
                const g = rows[k];
                return (
                  <tr key={k} className={g.insufficient ? "text-muted" : ""}>
                    <td className="text-left font-medium">{k}{g.insufficient && <Badge className="ms-2">n &lt; 30</Badge>}</td>
                    <td className="num">{g.n_events}</td>
                    <td className="num">{g.n_complete}<span className="text-muted"> / {g.n_unavailable} n/a</span></td>
                    <td className="num" title={ci(g.net_mean_ci)}>{pct(g.net_mean_pct)}</td>
                    <td className="num" title={ci(g.net_win_rate_ci, true)}>{share(g.net_win_rate)}</td>
                    <td className="num" title={ci(g.target_before_stop_ci, true)}>{share(g.target_before_stop_rate)}</td>
                    <td className="num">{share(g.rug_rate)}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </Panel>
  );
}

function Baseline({ cred }: { cred: string }) {
  const [horizon, setHorizon] = useState<(typeof HORIZONS)[number]>("24h");
  const [data, setData] = useState<ResearchBaseline | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    const ctl = new AbortController();
    setData(null);
    api.researchBaseline(cred, horizon, ctl.signal).then((d) => { setData(d); setError(null); })
      .catch((e) => (e as Error).name !== "AbortError" && setError(e instanceof ApiError ? e.message : "Could not load"));
    return () => ctl.abort();
  }, [cred, horizon]);
  if (error) return <Empty>{error}</Empty>;
  if (!data) return <Empty>Loading…</Empty>;
  const o = data.overall_v1;
  return (
    <div className="flex flex-col gap-6">
      <div className="flex flex-wrap items-center gap-3">
        <Badge tone="sky">Measured outcomes</Badge>
        <span className="text-sm text-muted">{data.note}</span>
        <Segmented label="Horizon" value={horizon} onChange={setHorizon} className="ms-auto"
          options={HORIZONS.map((h) => ({ value: h, label: h }))} />
      </div>
      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        <StatTile label="V1 signals" value={data.n_v1_signals} sub={`${o.n_complete} measured · ${o.n_unavailable} without data`} />
        <StatTile label={`Net mean ${data.horizon}`} value={pct(o.net_mean_pct)} sub={ci(o.net_mean_ci) || "needs more data"}
          tone={o.net_mean_pct == null ? undefined : o.net_mean_pct >= 0 ? "text-mint" : "text-bear"} />
        <StatTile label="Precision" value={share(data.signal_level.precision)}
          sub={`label ${data.label} · ${data.signal_level.n_labelled} labelled`} />
        <StatTile label="Recall" value={data.signal_level.recall_valid ? share(data.signal_level.recall) : "n/a"}
          sub={data.signal_level.recall_valid ? `FPR ${share(data.signal_level.fpr)}` : "needs sampled negatives"} />
      </div>
      {!data.enough_data && (
        <Panel icon={<Microscope />} title="Not enough data for a baseline">
          <p className="text-sm text-muted">The numbers below are counts, not results. Groups under 30 measured events
            are greyed out. Turn on INTEL_CAPTURE_ENABLED and INTEL_OUTCOMES_ENABLED to collect.</p>
        </Panel>
      )}
      <div className="grid gap-6 xl:grid-cols-2">
        {Object.entries(data.breakdowns).map(([dim, rows]) => (
          <GroupTable key={dim} title={dim.replace(/_/g, " ")} rows={rows} />
        ))}
      </div>
    </div>
  );
}

function Backtests({ cred }: { cred: string }) {
  const [runs, setRuns] = useState<BacktestRunOut[]>([]);
  const [open, setOpen] = useState<BacktestDetail | null>(null);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const load = useCallback(() => api.researchBacktests(cred).then((r) => setRuns(r.items)).catch(() => setRuns([])), [cred]);
  useEffect(() => {
    load();
    const id = setInterval(load, 5_000);
    return () => clearInterval(id);
  }, [load]);

  async function runDefault() {
    setBusy(true);
    try {
      const r = await api.researchRunBacktest(cred, { split: "validation" });
      setNote(`Queued ${r.run_id.slice(0, 8)} (V1 baseline, validation split)`);
      await load();
    } catch (e) {
      setNote(e instanceof ApiError ? e.message : "Could not start");
    } finally {
      setBusy(false);
    }
  }
  const m = open?.metrics;
  return (
    <div className="flex flex-col gap-6">
      <div className="flex flex-wrap items-center gap-3">
        <Badge tone="gold">SIMULATED — not real trades</Badge>
        <span className="text-sm text-muted">{note}</span>
        <button type="button" className={button("primary", "ms-auto")} onClick={runDefault} disabled={busy}>
          <Play className="size-4" />Run V1 baseline
        </button>
      </div>
      <Panel title="Runs" meta="one at a time, outside the request" flush>
        {runs.length === 0 ? <Empty>No backtests yet.</Empty> : (
          <div className="overflow-x-auto">
            <table className="data-table w-full text-sm">
              <thead><tr><th className="text-left">Run</th><th>Status</th><th>Split</th><th>Events</th><th>Trades</th>
                <th>Seed</th><th>Commit</th><th>Duration</th></tr></thead>
              <tbody>
                {runs.map((r) => (
                  <tr key={r.run_id} className="cursor-pointer hover:bg-raised/60"
                    onClick={() => api.researchBacktest(cred, r.run_id).then(setOpen).catch(() => setOpen(null))}>
                    <td className="text-left font-mono text-xs">{r.run_id.slice(0, 8)} · {r.strategy_id}@{r.strategy_version}</td>
                    <td><Badge tone={r.status === "done" ? "mint" : r.status === "failed" ? "bear" : "muted"}>{r.status}</Badge></td>
                    <td>{r.split}</td><td className="num">{r.n_events ?? "—"}</td><td className="num">{r.n_trades ?? "—"}</td>
                    <td className="num">{r.seed}</td><td className="font-mono text-xs">{r.git_commit?.slice(0, 7) ?? "—"}</td>
                    <td className="num">{r.duration_s != null ? `${r.duration_s.toFixed(1)}s` : "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>
      {open && (
        <Panel icon={<FlaskConical />} title={`Run ${open.run_id.slice(0, 8)}`} meta="simulated results"
          actions={<Badge tone="gold">SIMULATED</Badge>}>
          {open.error && <p className="mb-4 text-sm text-bear">{open.error}</p>}
          {m && (
            <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
              <StatTile label="Gross mean / trade" value={pct(m.gross.mean_pct)} sub={`${m.gross.n} trades`} />
              <StatTile label="Net mean / trade" value={pct(m.net.mean_pct)} sub={ci(m.net.mean_pct_ci) || (m.net.insufficient ? "n < 30" : "")}
                tone={m.net.mean_pct == null ? undefined : m.net.mean_pct >= 0 ? "text-mint" : "text-bear"} />
              <StatTile label="Net total" value={`$${m.net.total_usd.toFixed(2)}`} sub={`max DD $${m.net.max_drawdown_usd.toFixed(2)}`} />
              <StatTile label="Random, same count" value={pct(m.baseline_random_same_count?.net.mean_pct)} sub="net mean / trade" />
            </div>
          )}
          {m?.sensitivity && (
            <p className="mt-4 text-sm text-muted">Cost sensitivity (net mean): {m.sensitivity.cost
              .map((c) => `${c.multiplier}× ${pct(c.net_mean_pct)}`).join(" · ")}</p>
          )}
          <details className="mt-4 text-sm text-muted">
            <summary className="cursor-pointer">Assumptions</summary>
            <ul className="mt-2 list-disc ps-5">{Object.entries(open.assumptions ?? {}).map(([k, v]) => <li key={k}><b>{k}</b>: {v}</li>)}</ul>
          </details>
        </Panel>
      )}
    </div>
  );
}

function Health({ cred }: { cred: string }) {
  const [h, setH] = useState<ResearchHealth | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    const go = () => api.researchHealth(cred).then((d) => { setH(d); setError(null); })
      .catch((e) => setError(e instanceof ApiError ? e.message : "Could not load"));
    go();
    const id = setInterval(go, 15_000);
    return () => clearInterval(id);
  }, [cred]);
  if (error) return <Empty>{error}</Empty>;
  if (!h) return <Empty>Loading…</Empty>;
  const sum = (o: Record<string, number>) => Object.values(o).reduce((a, b) => a + b, 0);
  return (
    <div className="flex flex-col gap-6">
      <div className="flex flex-wrap gap-2">
        {Object.entries(h.flags).map(([k, v]) => (
          <Badge key={k} tone={v === true ? "mint" : v === false ? "muted" : "sky"}>{k.replace("intel_", "")}: {String(v)}</Badge>
        ))}
      </div>
      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        <StatTile icon={<Activity />} label="Observations 1h" value={h.throughput.observations_1h} sub={`${h.throughput.observations_24h} in 24h`} />
        <StatTile label="Freshness" value={ago(h.freshness.last_observation_age_s)} sub={`outcomes ${ago(h.freshness.last_outcome_age_s)}`} />
        <StatTile label="Missing features" value={share(h.missing_feature_rate_24h)} sub={`${h.duplicates_24h} duplicates · ${h.captures_dropped_24h} dropped`} />
        <StatTile label="Outcome backlog" value={h.outcome_backlog.tracking} sub={`${h.outcome_backlog.overdue} overdue`}
          tone={h.outcome_backlog.overdue ? "text-bear" : undefined} />
        <StatTile label="Provider failures 24h" value={sum(h.provider_failures_24h)} sub={`${sum(h.rate_limited_24h)} rate limited`} />
        <StatTile label="Backtests" value={`${h.backtests.running} running`} sub={`avg ${h.backtests.duration_s_avg ?? "—"}s · ${h.backtests.failed_recent} failed`} />
      </div>
      <div className="grid gap-6 xl:grid-cols-2">
        <Panel title="Storage (rows)" flush>
          <table className="data-table w-full text-sm"><tbody>
            {Object.entries(h.storage_rows).map(([k, v]) => <tr key={k}><td className="text-left">{k}</td><td className="num">{v}</td></tr>)}
          </tbody></table>
        </Panel>
        <Panel title="Workers" flush>
          {Object.keys(h.workers).length === 0 ? <Empty>No worker has reported yet.</Empty> : (
            <table className="data-table w-full text-sm"><tbody>
              {Object.entries(h.workers).map(([k, w]) => (
                <tr key={k}><td className="text-left">{k}</td><td>{w.status}</td><td className="num">{ago(w.heartbeat_age_s)}</td></tr>
              ))}
            </tbody></table>
          )}
        </Panel>
      </div>
    </div>
  );
}

export function ResearchView() {
  const [tab, setTab] = useState<Tab>("baseline");
  const [cred, setCred] = useState<string | null>(null);
  useEffect(() => setCred(adminCredential()), []);
  return (
    <>
      <AppNav />
      <main className={pageMain}>
        <PageHeader icon={<Microscope />} title="Research"
          subtitle="Intelligence V2: point-in-time history, measured outcomes and simulations. Read-only: nothing here trades."
          badges={<Badge tone="sky">admin</Badge>} />
        <SectionTabs value={tab} onChange={setTab} label="Research sections" tabs={[
          { key: "baseline", label: "V1 baseline", icon: <Gauge /> },
          { key: "backtests", label: "Backtests", icon: <FlaskConical /> },
          { key: "smart", label: "Smart Money (experimental)", icon: <Brain /> },
          { key: "early", label: "Early discovery (experimental)", icon: <Radar /> },
          { key: "alpha", label: "Alpha V2 & entry timing (experimental)", icon: <Crosshair /> },
          { key: "health", label: "Pipeline health", icon: <Activity /> },
        ]} />
        {cred === null ? <Empty>Loading…</Empty> : tab === "baseline" ? <Baseline cred={cred} />
          : tab === "backtests" ? <Backtests cred={cred} /> : tab === "smart" ? <SmartMoneyResearch cred={cred} />
          : tab === "early" ? <EarlyDiscoveryResearch cred={cred} />
          : tab === "alpha" ? <AlphaV2Research cred={cred} />
          : <Health cred={cred} />}
      </main>
    </>
  );
}
