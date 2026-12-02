"use client";

import { Network, Timer, Users, Wallet } from "lucide-react";
import { useEffect, useState } from "react";

import { Badge, Empty, Panel, Segmented, StatTile } from "@/components/ui";
import { api, ApiError } from "@/lib/api";
import type {
  SmClusterList, SmCompare, SmCopyLatency, SmOverview, SmRanking, SmTokenRows, SmValidation, SmWalletDetail,
  SmWalletList,
} from "@/lib/types";

// Smart Money Intelligence V2, shadow mode. Everything here is experimental research: scores are rankings, not
// probabilities; copy results are simulated; nothing on this page trades or changes the live wallet registry.

const STATES = ["DISCOVERED", "OBSERVING", "CANDIDATE", "QUALIFIED", "TRUSTED", "DEGRADED", "SUSPENDED", "EXCLUDED"];
const HORIZONS = ["1h", "6h", "24h", "72h", "7d"] as const;

const short = (a: string) => (a.length > 12 ? `${a.slice(0, 4)}…${a.slice(-4)}` : a);
const num = (v: number | null | undefined, d = 1) => (v == null ? "—" : v.toFixed(d));
const pct = (v: number | null | undefined, d = 1) => (v == null ? "—" : `${v.toFixed(d)}%`);
const share = (v: number | null | undefined) => (v == null ? "—" : `${(v * 100).toFixed(0)}%`);
const err = (e: unknown) => (e instanceof ApiError ? e.message : "Could not load");

function useLoad<T>(fn: (signal: AbortSignal) => Promise<T>, deps: unknown[]) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    const ctl = new AbortController();
    setData(null);
    fn(ctl.signal).then((d) => { setData(d); setError(null); })
      .catch((e) => (e as Error).name !== "AbortError" && setError(err(e)));
    return () => ctl.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);
  return { data, error };
}

function Labels() {
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Badge tone="gold">EXPERIMENTAL — shadow mode</Badge>
      <Badge tone="gold">SIMULATED copy results</Badge>
      <Badge tone="muted">scores are rankings, not probabilities</Badge>
    </div>
  );
}

function Overview({ o }: { o: SmOverview }) {
  const total = Object.values(o.lifecycle).reduce((a, b) => a + b, 0);
  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap gap-2">
        {Object.entries(o.flags).map(([k, v]) => (
          <Badge key={k} tone={v ? "mint" : "muted"}>{k.replace("intel_sm_", "")}: {String(v)}</Badge>
        ))}
      </div>
      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        <StatTile icon={<Wallet />} label="Research wallets" value={total}
          sub={STATES.filter((s) => o.lifecycle[s]).map((s) => `${s.toLowerCase()} ${o.lifecycle[s]}`).join(" · ") || "none yet"} />
        <StatTile label="Movements" value={o.counts.movements ?? 0} sub={`${o.counts.entries ?? 0} wallet entries`} />
        <StatTile icon={<Network />} label="Clusters" value={o.clusters_latest.clusters}
          sub={`${o.counts.edges ?? 0} evidence edges`} />
        <StatTile label="Engine" value={o.engine.heartbeat_at ? new Date(o.engine.heartbeat_at).toLocaleTimeString() : "never"}
          sub={`${o.entries_with_research_event} entries measured`} />
      </div>
      <p className="text-sm text-muted">Discovery sources: {Object.entries(o.discovery_sources)
        .map(([k, v]) => `${k} ${v}`).join(" · ") || "none"}. Wallets found from past winners are outcome-conditioned:
        only evidence after they were found counts.</p>
    </div>
  );
}

function WalletDetail({ cred, chain, address, onClose }: { cred: string; chain: string; address: string; onClose: () => void }) {
  const { data: d, error } = useLoad<SmWalletDetail>((s) => api.smWallet(cred, chain, address, s), [cred, chain, address]);
  return (
    <Panel title={`Wallet ${short(address)}`} meta={chain}
      actions={<button type="button" className="text-sm text-muted hover:text-ink" onClick={onClose}>Close</button>}>
      {error ? <Empty>{error}</Empty> : !d ? <Empty>Loading…</Empty> : (
        <div className="grid gap-6 xl:grid-cols-2 text-sm">
          <div>
            <h4 className="mb-2 font-semibold">Registry history (point-in-time)</h4>
            <ul className="space-y-1">
              {d.registry_events.map((e, i) => (
                <li key={i}><span className="font-mono text-xs">{e.effective_at.slice(0, 16)}</span> {e.from ?? "—"} → <b>{e.to}</b>
                  <span className="text-muted"> · {e.reason ?? e.source} · {e.criteria_version}</span></li>
              ))}
            </ul>
            <h4 className="mb-2 mt-4 font-semibold">Classification</h4>
            <div className="flex flex-wrap gap-2">
              {(d.classification?.labels ?? []).map((l) => <Badge key={l.label} tone="sky">{l.label} · {l.confidence}</Badge>)}
              {!(d.classification?.labels ?? []).length && <span className="text-muted">none</span>}
            </div>
          </div>
          <div>
            <h4 className="mb-2 font-semibold">Score history</h4>
            <table className="data-table w-full text-sm">
              <thead><tr><th className="text-left">As of</th><th>Score</th><th>Confidence</th><th>Copyability</th><th>Closed</th></tr></thead>
              <tbody>{d.history.slice(-12).map((h) => (
                <tr key={h.as_of}><td className="text-left font-mono text-xs">{h.as_of.slice(0, 16)}</td><td className="num">{num(h.score)}</td>
                  <td className="num">{share(h.confidence)}</td><td className="num">{num(h.copyability)}</td><td className="num">{h.closed_trades}</td></tr>
              ))}</tbody>
            </table>
            <h4 className="mb-2 mt-4 font-semibold">Relationship evidence ({d.edges.length})</h4>
            <ul className="space-y-1">{d.edges.slice(0, 12).map((e, i) => (
              <li key={i}>{e.kind}: {short(e.src)} → {short(e.dst)} <span className="text-muted">c={e.confidence.toFixed(2)} · {e.source}</span></li>
            ))}</ul>
          </div>
        </div>
      )}
    </Panel>
  );
}

function Wallets({ cred }: { cred: string }) {
  const [state, setState] = useState<string>("");
  const [sort, setSort] = useState("score");
  const [open, setOpen] = useState<{ chain: string; address: string } | null>(null);
  const { data, error } = useLoad<SmWalletList>((s) => api.smWallets(cred, { state: state || undefined, sort }, s), [cred, state, sort]);
  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center gap-3">
        <select className="rounded border border-line bg-raised px-2 py-1 text-sm" value={state} onChange={(e) => setState(e.target.value)}
          aria-label="Lifecycle state">
          <option value="">All states</option>
          {STATES.map((s) => <option key={s} value={s}>{s}</option>)}
        </select>
        <Segmented label="Sort" value={sort} onChange={setSort} options={[
          { value: "score", label: "Score" }, { value: "confidence", label: "Confidence" },
          { value: "copyability", label: "Copyability" }, { value: "recent", label: "Recent" }]} />
      </div>
      <Panel title="Wallet ranking" meta={data ? `${data.total} wallets` : ""} flush>
        {error ? <Empty>{error}</Empty> : !data ? <Empty>Loading…</Empty> : data.wallets.length === 0 ? (
          <Empty>No research wallets yet. Turn on INTEL_SM_ENABLED to start the shadow engine.</Empty>) : (
          <div className="overflow-x-auto">
            <table className="data-table w-full text-sm">
              <thead><tr><th className="text-left">Wallet</th><th>State</th><th>Score</th><th>Confidence</th><th>Copyability</th>
                <th>Closed</th><th>Expectancy</th><th>Realized net</th><th>Open / unknown cost</th><th className="text-left">Labels</th></tr></thead>
              <tbody>{data.wallets.map((w) => (
                <tr key={`${w.chain}:${w.address}`} className="cursor-pointer hover:bg-raised/60"
                  onClick={() => setOpen({ chain: w.chain, address: w.address })}>
                  <td className="text-left font-mono text-xs">{short(w.address)}
                    {w.outcome_conditioned && <Badge className="ms-2" tone="muted">forward-only</Badge>}</td>
                  <td>{w.state}</td><td className="num">{num(w.score)}</td><td className="num">{share(w.confidence)}</td>
                  <td className="num">{num(w.copyability)}</td><td className="num">{w.closed_trades}</td>
                  <td className="num">{pct(w.expectancy_pct)}</td>
                  <td className="num">{w.realized_net_pnl_usd == null ? "—" : `$${w.realized_net_pnl_usd.toFixed(0)}`}</td>
                  <td className="num">{w.open_positions ?? 0} / {w.unknown_cost_positions ?? 0}</td>
                  <td className="text-left">{w.labels.slice(0, 3).map((l) => `${l.label} (${l.confidence})`).join(", ") || "—"}</td>
                </tr>
              ))}</tbody>
            </table>
          </div>
        )}
      </Panel>
      {open && <WalletDetail cred={cred} chain={open.chain} address={open.address} onClose={() => setOpen(null)} />}
    </div>
  );
}

function Clusters({ cred }: { cred: string }) {
  const { data, error } = useLoad<SmClusterList>((s) => api.smClusters(cred, s), [cred]);
  if (error) return <Empty>{error}</Empty>;
  if (!data) return <Empty>Loading…</Empty>;
  return (
    <div className="flex flex-col gap-4">
      <p className="text-sm text-muted">A cluster means wallets that are probably related, with the evidence. It does not
        identify anyone and is not, by itself, evidence of wrongdoing. Exchange, bridge and router wallets are ignored.</p>
      <Panel icon={<Network />} title="Clusters" meta={data.as_of ? `as of ${data.as_of.slice(0, 16)}` : "none yet"} flush>
        {data.clusters.length === 0 ? <Empty>No clusters.</Empty> : (
          <table className="data-table w-full text-sm">
            <thead><tr><th className="text-left">Cluster</th><th>Size</th><th>Confidence</th><th className="text-left">Evidence</th><th>Change</th></tr></thead>
            <tbody>{data.clusters.map((c) => (
              <tr key={c.cluster_key}><td className="text-left font-mono text-xs">{c.cluster_key.slice(0, 10)}</td>
                <td className="num">{c.size}</td><td className="num">{c.confidence.toFixed(2)}</td>
                <td className="text-left">{Object.entries(c.evidence?.kinds ?? {}).map(([k, v]) => `${k} ×${v}`).join(", ")}</td>
                <td>{c.change?.change ?? "—"}</td></tr>
            ))}</tbody>
          </table>
        )}
      </Panel>
      <Panel title="Uncertain links" meta={`${data.uncertain.length}`} flush>
        {data.uncertain.length === 0 ? <Empty>None.</Empty> : (
          <table className="data-table w-full text-sm"><tbody>{data.uncertain.slice(0, 50).map((u, i) => (
            <tr key={i}><td className="text-left font-mono text-xs">{short(u.a)} ↔ {short(u.b)}</td><td className="num">{u.p.toFixed(2)}</td>
              <td className="text-left">{u.kinds.join(", ")}</td></tr>
          ))}</tbody></table>
        )}
      </Panel>
    </div>
  );
}

function CopyLatency({ cred }: { cred: string }) {
  const { data, error } = useLoad<SmCopyLatency>((s) => api.smCopyLatency(cred, s), [cred]);
  if (error) return <Empty>{error}</Empty>;
  if (!data) return <Empty>Loading…</Empty>;
  const max = Math.max(1, ...data.curve.map((p) => Math.abs(p.mean_pct ?? 0)));
  return (
    <Panel icon={<Timer />} title="Copy-latency curve" meta={`SIMULATED · ${data.state ?? "all"} wallets`} flush>
      {data.curve.length === 0 ? <Empty>No copy simulations yet.</Empty> : (
        <table className="data-table w-full text-sm">
          <thead><tr><th className="text-left">Delay</th><th>Mean after costs</th><th className="text-left">Bar</th><th>Entries</th><th>Wallets</th><th>Unavailable</th></tr></thead>
          <tbody>{data.curve.map((p) => (
            <tr key={p.delay_s}><td className="text-left">{p.delay_s}s</td><td className="num">{p.mean_pct == null ? "unavailable" : pct(p.mean_pct, 2)}</td>
              <td className="text-left"><div className={`h-2 rounded ${(p.mean_pct ?? 0) >= 0 ? "bg-mint" : "bg-bear"}`}
                style={{ width: `${(Math.abs(p.mean_pct ?? 0) / max) * 100}%`, minWidth: p.mean_pct == null ? 0 : 2 }} /></td>
              <td className="num">{p.entries}</td><td className="num">{p.wallets}</td><td className="num">{p.unavailable}</td></tr>
          ))}</tbody>
        </table>
      )}
      <p className="p-4 text-xs text-muted">{data.note}</p>
    </Panel>
  );
}

function Tokens({ cred }: { cred: string }) {
  const { data, error } = useLoad<SmTokenRows>((s) => api.smTokens(cred, s), [cred]);
  if (error) return <Empty>{error}</Empty>;
  if (!data) return <Empty>Loading…</Empty>;
  return (
    <Panel icon={<Users />} title="Accumulation: V1 component vs Smart Money V2 (shadow)" meta="same candidates" flush>
      {data.rows.length === 0 ? <Empty>No candidates scored yet.</Empty> : (
        <div className="overflow-x-auto">
          <table className="data-table w-full text-sm">
            <thead><tr><th className="text-left">Token</th><th>Observed</th><th>V1 points</th><th>V2 score</th>
              <th>Independent buyers</th><th>Qualified</th><th>Net flow</th></tr></thead>
            <tbody>{data.rows.map((r) => (
              <tr key={`${r.token}${r.observed_at}`}><td className="text-left font-mono text-xs">{short(r.token)}</td>
                <td className="font-mono text-xs">{r.observed_at.slice(5, 16)}</td><td className="num">{num(r.v1_points, 0)}</td>
                <td className="num">{num(r.v2_score)}</td><td className="num">{num(r.independent_buyers, 2)}</td>
                <td className="num">{r.qualified_buyers ?? "—"}</td>
                <td className="num">{r.net_flow_usd == null ? "—" : `$${r.net_flow_usd.toFixed(0)}`}</td></tr>
            ))}</tbody>
          </table>
        </div>
      )}
    </Panel>
  );
}

function CompareRow({ name, c }: { name: string; c: SmCompare }) {
  const [a, b] = Object.entries(c.groups);
  const cell = ([k, g]: [string, SmCompare["groups"][string]]) =>
    `${k}: n=${g.n_measured}${g.insufficient ? " (insufficient)" : ""} · ${pct(g.net_expectancy_pct, 2)}` +
    (g.net_expectancy_ci_token_bootstrap ? ` [${g.net_expectancy_ci_token_bootstrap.map((x) => x.toFixed(1)).join(", ")}]` : "");
  return (
    <tr><td className="text-left font-medium">{name}</td><td className="text-left">{cell(a)}</td><td className="text-left">{cell(b)}</td>
      <td>{c.verdict}</td></tr>
  );
}

function rank(r: SmRanking) {
  return r.insufficient ? `n=${r.n} (insufficient)` : `AUC ${num(r.auc_net_positive, 3)} · ρ ${num(r.spearman, 3)} · n=${r.n}`;
}

function Validation({ cred }: { cred: string }) {
  const [h, setH] = useState<(typeof HORIZONS)[number]>("24h");
  const { data, error } = useLoad<SmValidation>((s) => api.smValidation(cred, h, s), [cred, h]);
  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-center gap-3">
        <Badge tone="sky">Measured research outcomes</Badge>
        <Segmented label="Horizon" value={h} onChange={setH} className="ms-auto" options={HORIZONS.map((x) => ({ value: x, label: x }))} />
      </div>
      {error ? <Empty>{error}</Empty> : !data ? <Empty>Loading…</Empty> : (
        <>
          {!data.enough_data && <p className="text-sm text-bear">Not enough data: no comparison here supports a claim yet.
            Groups need 30 measured entries over at least 10 tokens.</p>}
          <Panel title="Comparisons (token-cluster bootstrap 95% CI)" meta={`${data.n_entries} entries · ${data.n_candidates} candidates`} flush>
            <table className="data-table w-full text-sm">
              <thead><tr><th className="text-left">Question</th><th className="text-left">A</th><th className="text-left">B</th><th>Verdict</th></tr></thead>
              <tbody>
                <CompareRow name="V2-eligible vs V1 registry" c={data.v1_vs_v2_selection} />
                <CompareRow name="High vs low wallet score" c={data.quality_high_vs_low} />
                <CompareRow name="Early vs late entry" c={data.early_vs_late} />
                <CompareRow name="First vs repeat buy" c={data.first_vs_repeat} />
                <CompareRow name="Independent ≥2 vs single" c={data.single_vs_multi} />
              </tbody>
            </table>
          </Panel>
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            <StatTile label="SM V2 vs V1 component (ranking)" value={rank(data.sm_v2_vs_v1.sm_v2)} sub={`V1: ${rank(data.sm_v2_vs_v1.v1_component)}`} />
            <StatTile label="Independent vs raw buyer count" value={rank(data.cluster_adjusted.independent_buyers)}
              sub={`raw: ${rank(data.cluster_adjusted.raw_buyer_count)} · walk-forward folds with data ${data.walk_forward_v2_eligible.folds_with_data}/${data.walk_forward_v2_eligible.n_folds}`} />
          </div>
        </>
      )}
    </div>
  );
}

export function SmartMoneyResearch({ cred }: { cred: string }) {
  const [view, setView] = useState("wallets");
  const { data: o, error } = useLoad<SmOverview>((s) => api.smOverview(cred, s), [cred]);
  return (
    <div className="flex flex-col gap-6">
      <Labels />
      {error ? <Empty>{error}</Empty> : !o ? <Empty>Loading…</Empty> : <Overview o={o} />}
      <Segmented label="Smart Money view" value={view} onChange={setView} options={[
        { value: "wallets", label: "Wallets" }, { value: "clusters", label: "Clusters" },
        { value: "copy", label: "Copy latency" }, { value: "tokens", label: "Accumulation" },
        { value: "validation", label: "Validation" }]} />
      {view === "wallets" ? <Wallets cred={cred} /> : view === "clusters" ? <Clusters cred={cred} />
        : view === "copy" ? <CopyLatency cred={cred} /> : view === "tokens" ? <Tokens cred={cred} /> : <Validation cred={cred} />}
    </div>
  );
}
