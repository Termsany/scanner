"use client";

import { Activity, Clock, Database, Radar, ShieldAlert, UserCog } from "lucide-react";
import { useEffect, useState } from "react";

import { Badge, Empty, Panel, Segmented, StatTile } from "@/components/ui";
import { api, ApiError } from "@/lib/api";

// Early Discovery and Anti-Manipulation Intelligence (Phase 5 and 6), shadow mode. Scores are experimental rankings,
// not probabilities; manipulation indicators are evidence with a confidence, never verdicts; nothing here trades.

/* eslint-disable @typescript-eslint/no-explicit-any */
type Any = any;
const HORIZONS = ["1h", "6h", "24h", "72h", "7d"] as const;

const short = (a: string | null | undefined) => (!a ? "—" : a.length > 12 ? `${a.slice(0, 4)}…${a.slice(-4)}` : a);
const num = (v: number | null | undefined, d = 1) => (v == null ? "—" : v.toFixed(d));
const share = (v: number | null | undefined) => (v == null ? "—" : `${(v * 100).toFixed(0)}%`);
const sol = (lamports: number | null | undefined) => (lamports == null ? "—" : `${(lamports / 1e9).toFixed(2)} SOL`);
const err = (e: unknown) => (e instanceof ApiError ? e.message : "Could not load");
const sevTone = (s: string): "bear" | "gold" | "muted" => (s === "high" ? "bear" : s === "medium" ? "gold" : "muted");

function useEarly<T = Any>(cred: string, path: string, params: Record<string, string | number | undefined> = {}) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const key = JSON.stringify(params);
  useEffect(() => {
    const ctl = new AbortController();
    setData(null);
    api.early<T>(cred, path, params, ctl.signal).then((d) => { setData(d); setError(null); })
      .catch((e) => (e as Error).name !== "AbortError" && setError(err(e)));
    return () => ctl.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cred, path, key]);
  return { data, error };
}

function Labels() {
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Badge tone="gold">EXPERIMENTAL — shadow mode</Badge>
      <Badge tone="muted">scores are rankings, not probabilities</Badge>
      <Badge tone="muted">indicators are evidence, not verdicts</Badge>
    </div>
  );
}

function Overview({ cred }: { cred: string }) {
  const { data: o, error } = useEarly(cred, "overview");
  if (error) return <Empty>{error}</Empty>;
  if (!o) return <Empty>Loading…</Empty>;
  const tap = o.provider_health?.tap ?? {};
  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap gap-2">
        {Object.entries(o.flags).map(([k, v]) => <Badge key={k} tone={v ? "mint" : "muted"}>{k.replace("intel_", "")}: {String(v)}</Badge>)}
      </div>
      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        <StatTile icon={<Radar />} label="Discovery events (24h)" value={Object.values(o.events_24h as Record<string, number>).reduce((a, b) => a + b, 0)}
          sub={Object.entries(o.events_24h).map(([k, v]) => `${k.toLowerCase()} ${v}`).join(" · ") || "none yet"} />
        <StatTile label="Ticks stored" value={o.counts.ticks} sub={`${o.counts.tick_bars} one-minute bars`} />
        <StatTile label="Shadow decisions (24h)" value={(o.decisions_24h.signal ?? 0) + (o.decisions_24h.rejected ?? 0)}
          sub={`signal ${o.decisions_24h.signal ?? 0} · rejected ${o.decisions_24h.rejected ?? 0}`} />
        <StatTile label="Engine" value={o.engine.heartbeat_at ? new Date(o.engine.heartbeat_at).toLocaleTimeString() : "never"}
          sub={`${o.counts.indicators} indicators · ${o.counts.launches} launches`} />
      </div>
      <Panel icon={<Activity />} title="Token lifecycle (24h)" flush>
        {Object.keys(o.lifecycle_24h).length === 0 ? <Empty>No evaluations yet.</Empty> : (
          <div className="flex flex-wrap gap-2 p-4">{Object.entries(o.lifecycle_24h).map(([k, v]) => <Badge key={k} tone="sky">{k} · {String(v)}</Badge>)}</div>
        )}
      </Panel>
      <Panel title="Provider health and coverage gaps" meta={`tap backlog ${tap.backlog ?? "—"}`} flush>
        <div className="p-4 text-sm">
          <p>Received: {Object.entries(tap.emitted ?? {}).map(([k, v]) => `${k} ${v}`).join(" · ") || "nothing (tap off)"}</p>
          <p>Dropped by the bounded queue: {Object.entries(tap.dropped ?? {}).map(([k, v]) => `${k} ${v}`).join(" · ") || "none"}</p>
        </div>
        {o.provider_health.recent_gaps.length === 0 ? <Empty>No gaps recorded.</Empty> : (
          <table className="data-table w-full text-sm">
            <thead><tr><th className="text-left">Source</th><th>Reason</th><th>From</th><th>To</th></tr></thead>
            <tbody>{o.provider_health.recent_gaps.map((g: Any, i: number) => (
              <tr key={i}><td className="text-left">{g.source}</td><td>{g.reason}</td><td className="font-mono text-xs">{g.started_at?.slice(5, 19)}</td>
                <td className="font-mono text-xs">{g.ended_at ? g.ended_at.slice(5, 19) : "open"}</td></tr>
            ))}</tbody>
          </table>
        )}
      </Panel>
    </div>
  );
}

function TokenDetail({ cred, chain, address, onClose }: { cred: string; chain: string; address: string; onClose: () => void }) {
  const { data: d, error } = useEarly(cred, `tokens/${encodeURIComponent(chain)}/${encodeURIComponent(address)}`);
  return (
    <Panel title={`Token ${short(address)}`} meta={chain}
      actions={<button type="button" className="text-sm text-muted hover:text-ink" onClick={onClose}>Close</button>}>
      {error ? <Empty>{error}</Empty> : !d ? <Empty>Loading…</Empty> : (
        <div className="grid gap-6 text-sm xl:grid-cols-2">
          <div>
            <h4 className="mb-2 font-semibold">Early score components (experimental priors)</h4>
            <table className="data-table w-full"><tbody>{Object.entries(d.latest.early_components?.components ?? {}).map(([k, v]) => (
              <tr key={k}><td className="text-left">{k.replace(/_/g, " ")}</td><td className="num">{v == null ? "unavailable" : num(v as number)}</td></tr>
            ))}</tbody></table>
            <h4 className="mb-2 mt-4 font-semibold">Risk dimensions</h4>
            <table className="data-table w-full"><tbody>{Object.entries(d.latest.risk?.dimensions ?? {}).map(([k, v]) => (
              <tr key={k}><td className="text-left">{k.replace(/_/g, " ")}</td><td className="num">{v == null ? "unknown" : num(v as number)}</td></tr>
            ))}</tbody></table>
            <p className="mt-2 text-muted">Reasons: {(d.latest.risk?.reasons ?? []).join(", ") || "—"}</p>
            <h4 className="mb-2 mt-4 font-semibold">Lifecycle</h4>
            <ul className="space-y-1">{d.lifecycle.map((e: Any, i: number) => (
              <li key={i}><span className="font-mono text-xs">{e.at.slice(5, 19)}</span> {e.from ?? "—"} → <b>{e.to}</b> <span className="text-muted">({e.confidence}) {e.evidence?.rule}</span></li>
            ))}</ul>
          </div>
          <div>
            <h4 className="mb-2 font-semibold">Manipulation evidence</h4>
            {d.indicators.length === 0 ? <p className="text-muted">No indicators.</p> : (
              <ul className="space-y-2">{d.indicators.map((i: Any, k: number) => (
                <li key={k}><Badge tone={sevTone(i.severity)}>{i.kind} · {i.severity}</Badge> <Badge tone="muted">{i.status}</Badge>
                  <div className="mt-1">{i.explanation} <span className="text-muted">confidence {num(i.confidence, 2)} · coverage {share(i.coverage)}</span></div></li>
              ))}</ul>
            )}
            <h4 className="mb-2 mt-4 font-semibold">First buyers (point in time)</h4>
            {!d.latest.first_buyers?.available ? <p className="text-muted">{d.latest.first_buyers?.reason ?? "unavailable"}</p> : (
              <p>{d.latest.first_buyers.observed_buyers} buyers · {d.latest.first_buyers.independent.entities} independent entities ·
                smart money {d.latest.first_buyers.smart_money.eligible_wallets} · developer-linked {d.latest.first_buyers.developer.linked_buyers} ·
                top entity {share(d.latest.first_buyers.concentration.top_entity_share)} · early sellers {d.latest.first_buyers.early_selling.sellers}</p>
            )}
            <h4 className="mb-2 mt-4 font-semibold">Deployer</h4>
            <p>{d.launch?.deployer ? short(d.launch.deployer) : "unknown"} · reputation {d.latest.deployer?.reputation == null ? "no history" : num(d.latest.deployer.reputation)} ·
              risk {num(d.latest.deployer?.risk)} · confidence {num(d.latest.deployer?.confidence, 2)} · outcome {d.launch?.outcome ?? "—"}</p>
          </div>
        </div>
      )}
    </Panel>
  );
}

function Tokens({ cred }: { cred: string }) {
  const [decision, setDecision] = useState("");
  const [sort, setSort] = useState("recent");
  const [open, setOpen] = useState<{ chain: string; address: string } | null>(null);
  const { data, error } = useEarly(cred, "tokens", { decision: decision || undefined, sort });
  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center gap-3">
        <Segmented label="Decision" value={decision} onChange={setDecision} options={[
          { value: "", label: "All" }, { value: "signal", label: "Shadow signals" }, { value: "rejected", label: "Rejected" }]} />
        <Segmented label="Sort" value={sort} onChange={setSort} className="ms-auto" options={[
          { value: "recent", label: "Recent" }, { value: "early_score", label: "Early score" }, { value: "risk", label: "Risk" }]} />
      </div>
      <Panel icon={<Radar />} title="Early discovery (shadow)" meta={data ? `${data.total} evaluations, 24h` : ""} flush>
        {error ? <Empty>{error}</Empty> : !data ? <Empty>Loading…</Empty> : data.tokens.length === 0 ? (
          <Empty>No evaluations yet. Turn on INTEL_DISCOVERY_ENABLED and INTEL_EARLY_ENABLED to start the shadow engine.</Empty>) : (
          <div className="overflow-x-auto">
            <table className="data-table w-full text-sm">
              <thead><tr><th className="text-left">Token</th><th>As of</th><th>Lifecycle</th><th>Early</th><th>Risk</th><th>SM V2</th>
                <th>Buyers raw / independent</th><th>Observed / organic volume</th><th>Top entity</th><th className="text-left">Decision</th></tr></thead>
              <tbody>{data.tokens.map((t: Any) => (
                <tr key={`${t.token_address}${t.as_of}`} className="cursor-pointer hover:bg-raised/60"
                  onClick={() => setOpen({ chain: t.chain, address: t.token_address })}>
                  <td className="text-left font-mono text-xs">{short(t.token_address)}</td><td className="font-mono text-xs">{t.as_of.slice(11, 19)}</td>
                  <td>{t.lifecycle}</td><td className="num">{num(t.early_score)}</td>
                  <td className="num">{num(t.risk_score)} <span className="text-muted">({share(t.risk_confidence)})</span></td>
                  <td className="num">{num(t.sm_v2_score)}</td><td className="num">{t.raw_buyers ?? "—"} / {t.independent_buyers ?? "—"}</td>
                  <td className="num">{sol(t.gross_volume_lamports)} / {sol(t.organic_volume_lamports)}</td>
                  <td className="num">{share(t.top_entity_supply_share)}</td>
                  <td className="text-left"><Badge tone={t.decision === "signal" ? "mint" : "muted"}>{t.decision}</Badge>
                    <span className="ms-1 text-xs text-muted">{(t.reasons ?? []).slice(0, 2).join(", ")}</span></td>
                </tr>
              ))}</tbody>
            </table>
          </div>
        )}
      </Panel>
      {open && <TokenDetail cred={cred} chain={open.chain} address={open.address} onClose={() => setOpen(null)} />}
    </div>
  );
}

function Manipulation({ cred }: { cred: string }) {
  const [status, setStatus] = useState("");
  const { data, error } = useEarly(cred, "manipulation", { status: status || undefined });
  if (error) return <Empty>{error}</Empty>;
  return (
    <div className="flex flex-col gap-4">
      <p className="text-sm text-muted">Observed = the pattern itself is in the data (for example a deployer-funded wallet bought).
        Inferred = a heuristic suspicion. Neither is proof of fraud. Graduation migrations are not counted as liquidity removals.</p>
      <Segmented label="Status" value={status} onChange={setStatus} options={[
        { value: "", label: "All" }, { value: "observed", label: "Observed" }, { value: "inferred", label: "Inferred" }]} />
      {!data ? <Empty>Loading…</Empty> : (
        <>
          <Panel icon={<ShieldAlert />} title="Indicators (24h)" flush>
            {data.summary.length === 0 ? <Empty>No indicators.</Empty> : (
              <table className="data-table w-full text-sm">
                <thead><tr><th className="text-left">Kind</th><th>Status</th><th>Severity</th><th>Count</th></tr></thead>
                <tbody>{data.summary.map((s: Any, i: number) => (
                  <tr key={i}><td className="text-left">{s.kind}</td><td>{s.status}</td><td><Badge tone={sevTone(s.severity)}>{s.severity}</Badge></td><td className="num">{s.n}</td></tr>
                ))}</tbody>
              </table>
            )}
          </Panel>
          <Panel title="Recent evidence" flush>
            {data.recent.length === 0 ? <Empty>None.</Empty> : (
              <table className="data-table w-full text-sm"><tbody>{data.recent.map((i: Any, k: number) => (
                <tr key={k}><td className="text-left font-mono text-xs">{short(i.token_address)}</td><td><Badge tone={sevTone(i.severity)}>{i.kind}</Badge></td>
                  <td>{i.status}</td><td className="text-left">{i.explanation}</td><td className="num">{num(i.confidence, 2)}</td></tr>
              ))}</tbody></table>
            )}
          </Panel>
        </>
      )}
    </div>
  );
}

function Deployers({ cred }: { cred: string }) {
  const [sort, setSort] = useState("risk");
  const { data, error } = useEarly(cred, "deployers", { sort });
  return (
    <div className="flex flex-col gap-4">
      <p className="text-sm text-muted">Point in time: a snapshot only counts launches whose outcome was known at that time. A new
        deployer has no reputation (not a bad one); risk stays at the prior. Reputation, risk and confidence are separate.</p>
      <Segmented label="Sort" value={sort} onChange={setSort} options={[
        { value: "risk", label: "Risk" }, { value: "reputation", label: "Reputation" }, { value: "launches", label: "Launches" }]} />
      <Panel icon={<UserCog />} title="Deployer reputation" flush>
        {error ? <Empty>{error}</Empty> : !data ? <Empty>Loading…</Empty> : data.deployers.length === 0 ? <Empty>No deployers yet.</Empty> : (
          <table className="data-table w-full text-sm">
            <thead><tr><th className="text-left">Deployer</th><th>As of</th><th>Launches</th><th>Known outcomes</th><th>Reputation</th><th>Risk</th><th>Confidence</th><th className="text-left">Reasons</th></tr></thead>
            <tbody>{data.deployers.map((d: Any, i: number) => (
              <tr key={i}><td className="text-left font-mono text-xs">{short(d.deployer)}</td><td className="font-mono text-xs">{d.as_of.slice(5, 16)}</td>
                <td className="num">{d.launches}</td><td className="num">{d.known_outcomes}</td><td className="num">{d.reputation == null ? "no history" : num(d.reputation)}</td>
                <td className="num">{num(d.risk)}</td><td className="num">{num(d.confidence, 2)}</td><td className="text-left">{(d.evidence?.reasons ?? []).join(", ")}</td></tr>
            ))}</tbody>
          </table>
        )}
      </Panel>
    </div>
  );
}

function Stat({ s }: { s: Any }) {
  return <>{s.n} · p50 {num(s.p50, 2)}s · p95 {num(s.p95, 2)}s · p99 {num(s.p99, 2)}s</>;
}

function Latency({ cred }: { cred: string }) {
  const { data: l, error } = useEarly(cred, "latency");
  const { data: t } = useEarly(cred, "ticks");
  if (error) return <Empty>{error}</Empty>;
  if (!l) return <Empty>Loading…</Empty>;
  return (
    <div className="flex flex-col gap-4">
      <Panel icon={<Clock />} title="Discovery latency (24h)" meta={`${l.events} events`} flush>
        <table className="data-table w-full text-sm">
          <thead><tr><th className="text-left">Measure</th><th className="text-left">Source</th><th className="text-left">n · percentiles</th></tr></thead>
          <tbody>
            {Object.entries(l.same_token_lag_s).map(([k, v]: [string, Any]) => (
              <tr key={`l${k}`}><td className="text-left">lag behind first source</td><td className="text-left">{k}</td>
                <td className="text-left"><Stat s={v} /> · first {share(v.first_share)}</td></tr>))}
            {Object.entries(l.source_delay_s).map(([k, v]) => (
              <tr key={`s${k}`}><td className="text-left">delay after block / provider time</td><td className="text-left">{k}</td><td className="text-left"><Stat s={v} /></td></tr>))}
            {Object.entries(l.source_delay_not_measurable).map(([k, v]) => (
              <tr key={`n${k}`}><td className="text-left">not measurable (no block time)</td><td className="text-left">{k}</td><td className="text-left">{String(v)} events</td></tr>))}
            {Object.entries(l.internal_delay_s).map(([k, v]) => (
              <tr key={`i${k}`}><td className="text-left">internal (tap → database)</td><td className="text-left">{k}</td><td className="text-left"><Stat s={v} /></td></tr>))}
          </tbody>
        </table>
        <p className="p-4 text-xs text-muted">{l.note}</p>
      </Panel>
      <Panel title="Tick data coverage (24h)" meta="observed prices, not executable quotes" flush>
        {!t ? <Empty>Loading…</Empty> : t.by_source.length === 0 ? <Empty>No ticks.</Empty> : (
          <table className="data-table w-full text-sm">
            <thead><tr><th className="text-left">Provider</th><th>Kind</th><th>Ticks</th><th>Tokens</th><th>USD priced</th><th>Resolution</th></tr></thead>
            <tbody>{t.by_source.map((s: Any, i: number) => (
              <tr key={i}><td className="text-left">{s.provider}</td><td>{s.kind}</td><td className="num">{s.ticks}</td><td className="num">{s.tokens}</td>
                <td className="num">{share(s.usd_share)}</td><td className="num">{s.resolution_s == null ? "—" : `${s.resolution_s}s`}</td></tr>
            ))}</tbody>
          </table>
        )}
      </Panel>
    </div>
  );
}

function rank(r: Any) {
  return !r || r.insufficient ? `n=${r?.n ?? 0} (insufficient)` : `AUC ${num(r.auc_net_positive, 3)} · ρ ${num(r.spearman, 3)} · n=${r.n}`;
}

function Validation({ cred }: { cred: string }) {
  const [h, setH] = useState<(typeof HORIZONS)[number]>("24h");
  const { data: v, error } = useEarly(cred, "validation", { horizon: h });
  const { data: db } = useEarly(cred, "db");
  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-center gap-3">
        <Badge tone="sky">Measured research outcomes</Badge>
        <Segmented label="Horizon" value={h} onChange={setH} className="ms-auto" options={HORIZONS.map((x) => ({ value: x, label: x }))} />
      </div>
      {error ? <Empty>{error}</Empty> : !v ? <Empty>Loading…</Empty> : (
        <>
          {!v.enough_data && <p className="text-sm text-bear">Not enough data: no comparison here supports a claim yet
            ({v.n_measured} measured of {v.n_rows}; groups need {v.min_n}).</p>}
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-3">
            <StatTile label="Detection lead vs scanner" value={v.discovery_lead.median_s == null ? "—" : `${num(v.discovery_lead.median_s, 0)}s median`}
              sub={`${v.discovery_lead.n} tokens seen by both`} />
            <StatTile label="Organic vs observed volume (ranking)" value={rank(v.organic_vs_gross.organic)} sub={`gross: ${rank(v.organic_vs_gross.gross)}`} />
            <StatTile label="Independent vs raw buyers (ranking)" value={rank(v.independent_vs_raw.independent_entities)}
              sub={`raw: ${rank(v.independent_vs_raw.raw_wallets)}`} />
            <StatTile label="Early + SM V2 vs SM V2 alone" value={rank(v.sm_v2_vs_combined.early_plus_sm_v2)} sub={`SM V2: ${rank(v.sm_v2_vs_combined.sm_v2)}`} />
            <StatTile label="Manipulation filter" value={v.manipulation_filter.verdict}
              sub={Object.entries(v.manipulation_filter.groups).map(([k, g]: [string, Any]) => `${k} n=${g.n_measured}`).join(" · ")} />
            <StatTile label="1–20 s copy delays measurable" value={share(v.copyability_resolution.share)}
              sub={`${v.copyability_resolution.entries ?? 0} entries · walk-forward folds ${v.walk_forward.folds_with_data}/${v.walk_forward.n_folds}`} />
          </div>
          <p className="text-xs text-muted">{v.note}</p>
        </>
      )}
      <Panel icon={<Database />} title="Database performance" meta="research pool" flush>
        {!db ? <Empty>Loading…</Empty> : (
          <div className="p-4 text-sm">
            <p>Pool {db.research_pool.size} · statement timeout {db.research_pool.statement_timeout_ms} ms · lock timeout {db.research_pool.lock_timeout_ms} ms ·
              batch {db.research_pool.batch_rows} rows · CPU offload {db.research_pool.offload}</p>
            {Object.entries(db.engines).map(([k, e]: [string, Any]) => (
              <p key={k}>{k}: {e.heartbeat_at ? new Date(e.heartbeat_at).toLocaleTimeString() : "never"} ·
                {" "}{Object.entries(e.step_seconds ?? {}).map(([s, t]) => `${s} ${t}s`).join(" · ") || "no timings"}</p>
            ))}
          </div>
        )}
      </Panel>
    </div>
  );
}

export function EarlyDiscoveryResearch({ cred }: { cred: string }) {
  const [view, setView] = useState("tokens");
  return (
    <div className="flex flex-col gap-6">
      <Labels />
      <Overview cred={cred} />
      <Segmented label="Early discovery view" value={view} onChange={setView} options={[
        { value: "tokens", label: "Early discovery" }, { value: "manipulation", label: "Manipulation" },
        { value: "deployers", label: "Deployers" }, { value: "latency", label: "Latency & ticks" },
        { value: "validation", label: "Validation & DB" }]} />
      {view === "tokens" ? <Tokens cred={cred} /> : view === "manipulation" ? <Manipulation cred={cred} />
        : view === "deployers" ? <Deployers cred={cred} /> : view === "latency" ? <Latency cred={cred} /> : <Validation cred={cred} />}
    </div>
  );
}
