"use client";

import { Activity, Gauge, GitCompare, ListChecks, Server, ShieldAlert, Timer } from "lucide-react";
import { useEffect, useState } from "react";

import { Badge, button, Empty, Panel, Segmented, StatTile } from "@/components/ui";
import { api, ApiError } from "@/lib/api";

// Entry Timing and Alpha Scoring V2 (Phase 8), shadow research. Every number here is EXPERIMENTAL and SIMULATED:
// scores are heuristic rankings (never probabilities), data confidence is evidence quality (not a chance of profit),
// execution feasibility is an estimate (never a confirmed execution). Nothing on this page can trade.

/* eslint-disable @typescript-eslint/no-explicit-any */
type Any = any;
const HORIZONS = ["1h", "6h", "24h", "72h", "7d"] as const;

const short = (a: string | null | undefined) => (!a ? "—" : a.length > 12 ? `${a.slice(0, 4)}…${a.slice(-4)}` : a);
const num = (v: number | null | undefined, d = 0) => (v == null ? "—" : Number(v).toFixed(d));
const share = (v: number | null | undefined) => (v == null ? "—" : `${(v * 100).toFixed(0)}%`);
const pct = (v: number | null | undefined, d = 1) => (v == null ? "—" : `${Number(v).toFixed(d)}%`);
const ci = (v: [number, number] | null | undefined, asShare = false) =>
  !v ? "" : asShare ? ` (${(v[0] * 100).toFixed(0)}–${(v[1] * 100).toFixed(0)}%)` : ` (${v[0].toFixed(1)} to ${v[1].toFixed(1)})`;
const err = (e: unknown) => (e instanceof ApiError ? e.message : "Could not load");
const decisionTone = (d: string): "mint" | "gold" | "bear" | "muted" | "sky" =>
  d === "SHADOW_ENTRY_CANDIDATE" ? "mint" : d.startsWith("REJECTED") ? "bear" : d === "INSUFFICIENT_DATA" ? "muted"
    : d === "WATCH" ? "sky" : "gold";
const freshTone = (s: string | null | undefined): "mint" | "gold" | "bear" | "muted" =>
  s === "FRESH" ? "mint" : s === "WEAKENING" ? "gold" : s === "INVALIDATED" ? "bear" : "muted";

function useAlpha<T = Any>(cred: string, path: string, params: Record<string, string | number | undefined> = {}) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const key = JSON.stringify(params);
  useEffect(() => {
    const ctl = new AbortController();
    setData(null);
    api.alpha<T>(cred, path, params, ctl.signal).then((d) => { setData(d); setError(null); })
      .catch((e) => (e as Error).name !== "AbortError" && setError(err(e)));
    return () => ctl.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cred, path, key]);
  return { data, error };
}

function Labels() {
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Badge tone="gold">EXPERIMENTAL</Badge>
      <Badge tone="gold">SIMULATED — shadow mode, never traded</Badge>
      <Badge tone="muted">scores are rankings, not probabilities</Badge>
      <Badge tone="muted">confidence = evidence quality, not chance of profit</Badge>
      <Badge tone="muted">execution = estimate, not confirmed</Badge>
    </div>
  );
}

function Overview({ cred }: { cred: string }) {
  const { data: o, error } = useAlpha(cred, "overview");
  if (error) return <Empty>{error}</Empty>;
  if (!o) return <Empty>Loading…</Empty>;
  const w = o.worker ?? {};
  const backlog = Object.entries(w.backlog ?? {}).map(([k, v]) => `${k} ${v}`).join(" · ") || "—";
  const last = o.engine?.last ?? {};
  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap gap-2">
        {Object.entries(o.flags).map(([k, v]) => <Badge key={k} tone={v ? "mint" : "muted"}>{k.replace("intel_", "")}: {String(v)}</Badge>)}
        <Badge tone="muted">config {o.config?.id ?? "?"} · {o.config?.hash ?? o.config?.error}</Badge>
      </div>
      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        <StatTile icon={<ListChecks />} label="Evaluations (24h)" value={o.evaluations_24h}
          sub={Object.entries(o.decisions_24h).map(([k, v]) => `${k.toLowerCase()} ${v}`).join(" · ") || "none yet"} />
        <StatTile icon={<Timer />} label="Signal episodes" value={Object.values(o.signals as Record<string, number>).reduce((a, b) => a + b, 0)}
          sub={Object.entries(o.signals).map(([k, v]) => `${k.toLowerCase()} ${v}`).join(" · ") || "none"} />
        <StatTile icon={<Server />} label="Research worker" value={w.heartbeat_at ? new Date(w.heartbeat_at).toLocaleTimeString() : "no heartbeat"}
          sub={`${w.paused ? "PAUSED · " : ""}${w.throttled ? `throttled: ${w.throttled} · ` : ""}backlog ${backlog} · DB ping ${w.db_ping_ms ?? "—"} ms · RSS ${w.rss_mb ?? "—"} MB`} />
        <StatTile icon={<Activity />} label="Last Alpha V2 pass" value={o.engine?.heartbeat_at ? new Date(o.engine.heartbeat_at).toLocaleTimeString() : "never"}
          sub={last.duration_s != null ? `${last.duration_s}s · expired ${last.expired ?? 0} · ` + Object.entries(last.chains ?? {}).map(([c, s]: [string, Any]) =>
            `${c}: ${s.evaluated} new, ${s.skipped_unchanged} unchanged, ${s.errors} errors`).join(" · ") : "—"} />
      </div>
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-3">
        <Panel title="Market phase (24h)" flush>
          <div className="flex flex-wrap gap-2 p-4">{Object.keys(o.phases_24h).length === 0 ? <span className="text-sm text-muted">none</span> :
            Object.entries(o.phases_24h).map(([k, v]) => <Badge key={k} tone="sky">{k} · {String(v)}</Badge>)}</div>
        </Panel>
        <Panel title="Signal freshness (24h)" flush>
          <div className="flex flex-wrap gap-2 p-4">{Object.keys(o.freshness_24h).length === 0 ? <span className="text-sm text-muted">none</span> :
            Object.entries(o.freshness_24h).map(([k, v]) => <Badge key={k} tone={freshTone(k)}>{k} · {String(v)}</Badge>)}</div>
        </Panel>
        <Panel title="Market regime (latest bucket)" flush>
          <div className="p-4 text-sm">{o.regimes.length === 0 ? <span className="text-muted">not classified yet</span> :
            o.regimes.map((r: Any) => <p key={r.chain}>{r.chain}: <b>{r.regime}</b> <span className="text-muted">confidence {num(r.confidence, 2)}
              {r.missing?.length ? ` · missing: ${r.missing.join(", ")}` : ""}</span></p>)}
            <p className="mt-1 text-xs text-muted">Regimes segment research results; the prior changes no threshold by regime.</p></div>
        </Panel>
      </div>
      <Panel icon={<ShieldAlert />} title="Data quality warnings (24h)" flush>
        {o.warnings.length === 0 ? <Empty>No warnings.</Empty> : (
          <ul className="space-y-1 p-4 text-sm">{o.warnings.map((x: string, i: number) => <li key={i}>⚠ {x}</li>)}</ul>
        )}
      </Panel>
    </div>
  );
}

function Score({ label, v, d = 0, invert }: { label: string; v: number | null | undefined; d?: number; invert?: boolean }) {
  return (
    <div className="rounded-lg border border-line p-3">
      <div className="text-xs text-muted">{label}</div>
      <div className="num text-xl font-semibold">{num(v, d)}</div>
      <div className="text-[11px] text-muted">{invert ? "higher = riskier" : "heuristic, 0–100"}</div>
    </div>
  );
}

function Components({ title, comps }: { title: string; comps: Record<string, Any> | undefined }) {
  return (
    <div>
      <h4 className="mb-1 font-semibold">{title}</h4>
      <table className="data-table w-full"><tbody>{Object.entries(comps ?? {}).map(([k, v]) => (
        <tr key={k}><td className="text-left">{k.replace(/_/g, " ")}</td><td className="num">{v == null ? "unknown" : typeof v === "number" ? num(v, 1) : String(v)}</td></tr>
      ))}</tbody></table>
    </div>
  );
}

function Detail({ cred, id, onClose }: { cred: string; id: number; onClose: () => void }) {
  const { data: d, error } = useAlpha(cred, `evaluations/${id}`);
  const [repro, setRepro] = useState<Any>(null);
  const c = d?.components ?? {};
  const x = d?.explanation ?? {};
  return (
    <Panel title={`Evaluation ${id} · ${short(d?.token_address)}`} meta={d ? `${d.chain} · ${d.as_of?.slice(0, 19)} · config ${d.config_hash}` : ""}
      actions={<button type="button" className="text-sm text-muted hover:text-ink" onClick={onClose}>Close</button>}>
      {error ? <Empty>{error}</Empty> : !d ? <Empty>Loading…</Empty> : (
        <div className="flex flex-col gap-4 text-sm">
          <div className="flex flex-wrap items-center gap-2">
            <Badge tone={decisionTone(d.decision)}>{d.decision}</Badge>
            <Badge tone="sky">phase {d.phase} ({num(d.phase_confidence, 2)})</Badge>
            <Badge tone={freshTone(d.freshness_state)}>freshness {d.freshness_state}</Badge>
            <Badge tone="muted">regime {d.regime ?? "UNKNOWN"}</Badge>
            <Badge tone="muted">execution {d.execution_status} (estimated)</Badge>
            <button type="button" className={button("secondary", "ms-auto text-xs")}
              onClick={() => api.alpha<Any>(cred, `evaluations/${id}/reproduce`).then(setRepro).catch((e) => setRepro({ error: err(e) }))}>
              Re-run from stored inputs</button>
          </div>
          {repro && <p className="text-xs">{repro.error ? repro.error : repro.reproducible_here === false ? repro.reason
            : repro.identical ? "Identical: same decision, scores and reason codes from the stored point-in-time inputs."
              : `Differences: ${Object.entries(repro.checks).filter(([, ok]) => !ok).map(([k]) => k).join(", ")}`}</p>}
          <div className="grid grid-cols-2 gap-3 md:grid-cols-4 xl:grid-cols-7">
            <Score label="Opportunity" v={d.opportunity_score} />
            <Score label="Entry timing" v={d.entry_score} />
            <Score label="Smart money" v={d.smart_money_score} />
            <Score label="Liquidity & execution" v={d.liquidity_execution_score} />
            <Score label="Risk" v={d.risk_score} invert />
            <Score label="Price extension" v={d.extension_score} invert />
            <div className="rounded-lg border border-line p-3"><div className="text-xs text-muted">Data confidence</div>
              <div className="num text-xl font-semibold">{num(d.data_confidence, 2)}</div>
              <div className="text-[11px] text-muted">evidence quality, 0–1</div></div>
          </div>
          <p><b>Summary:</b> {x.summary}</p>
          <div className="grid gap-6 xl:grid-cols-2">
            <div className="flex flex-col gap-3">
              <h4 className="font-semibold">Decision gates (in order)</h4>
              <table className="data-table w-full"><thead><tr><th className="text-left">Gate</th><th>Result</th><th className="text-left">Reasons</th></tr></thead>
                <tbody>{(d.gates?.gates ?? []).map((g: Any) => (
                  <tr key={g.gate}><td className="text-left">{g.gate}</td>
                    <td>{g.passed ? <Badge tone="mint">pass</Badge> : <Badge tone="bear">{g.decision}</Badge>}</td>
                    <td className="text-left text-xs">{(g.reasons ?? []).join(", ") || "—"}</td></tr>
                ))}</tbody></table>
              <p className="text-xs text-muted">Ablations (same inputs, one gate off): {Object.entries(d.ablations ?? {}).map(([k, v]) => `${k} → ${v}`).join(" · ")}</p>
              <p className="text-xs">Reason codes: <span className="font-mono">{(d.reason_codes ?? []).join(" ")}</span></p>
              <Components title="Opportunity components" comps={c.opportunity?.components} />
              <Components title="Entry timing components" comps={c.entry?.components} />
            </div>
            <div className="flex flex-col gap-3">
              <h4 className="font-semibold">Explanation</h4>
              <ul className="space-y-1">
                <li>Discovered because: {(x.discovered_because ?? []).join("; ")}</li>
                <li>Attractive: {(x.attractive_because ?? []).join(", ") || "—"} · weak: {(x.weak_points ?? []).join(", ") || "—"}</li>
                <li>Smart wallets: {x.smart_wallets_total ?? "—"} qualified, {x.independent_entities ?? "—"} independent
                  {x.smart_wallets?.length ? ` (${x.smart_wallets.map(short).join(", ")})` : ""}</li>
                <li>Phase evidence: {(x.market_phase?.evidence ?? []).join("; ") || "—"}</li>
                <li>Freshness: {x.freshness?.state} · evidence {x.freshness?.evidence_age_s ?? "—"}s old {(x.freshness?.reasons ?? []).join("; ")}</li>
                <li>Execution (estimate): {x.execution?.basis ?? "no basis"} · impact {pct(x.execution?.price_impact_pct, 2)} ·
                  round trip {pct(x.execution?.round_trip_cost_pct)} · break-even {pct(x.execution?.break_even_move_pct)}</li>
                <li>Risk indicators: {(x.risk_indicators ?? []).map((i: Any) => `${i.kind} (${i.status}, ${i.severity})`).join(", ") || "none"}
                  {x.security_known === false ? " · security UNKNOWN (not treated as safe)" : ""}</li>
                <li className="text-muted">Missing data: {(x.missing_data ?? []).join(", ") || "none"}</li>
              </ul>
              <Components title="Risk dimensions (unknown is never safe)" comps={c.risk?.dimensions} />
              <Components title="Data confidence factors" comps={c.confidence?.factors} />
              <p className="text-xs text-muted">Low confidence because: {(c.confidence?.low_reasons ?? []).join("; ") || "—"}</p>
            </div>
          </div>
        </div>
      )}
    </Panel>
  );
}

function Evaluations({ cred }: { cred: string }) {
  const [decision, setDecision] = useState("");
  const [sort, setSort] = useState("recent");
  const [open, setOpen] = useState<number | null>(null);
  const { data, error } = useAlpha(cred, "evaluations", { decision: decision || undefined, sort });
  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center gap-3">
        <Segmented label="Decision" value={decision} onChange={setDecision} options={[
          { value: "", label: "All" }, { value: "SHADOW_ENTRY_CANDIDATE", label: "Candidates" },
          { value: "WAIT_FOR_CONFIRMATION", label: "Wait" }, { value: "WATCH", label: "Watch" },
          { value: "INSUFFICIENT_DATA", label: "Insufficient data" }, { value: "REJECTED_SECURITY", label: "Rej. security" },
          { value: "REJECTED_MANIPULATION", label: "Rej. manipulation" }, { value: "REJECTED_LIQUIDITY", label: "Rej. liquidity" },
          { value: "REJECTED_EXECUTION", label: "Rej. execution" }, { value: "REJECTED_LATE_ENTRY", label: "Rej. late" },
          { value: "REJECTED_LOW_OPPORTUNITY", label: "Rej. weak" }]} />
        <Segmented label="Sort" value={sort} onChange={setSort} className="ms-auto" options={[
          { value: "recent", label: "Recent" }, { value: "opportunity", label: "Opportunity" }, { value: "entry", label: "Entry" },
          { value: "risk", label: "Risk" }, { value: "confidence", label: "Confidence" }]} />
      </div>
      <Panel icon={<Gauge />} title="Alpha V2 evaluations (shadow)" meta={data ? `${data.total} in 24h` : ""} flush>
        {error ? <Empty>{error}</Empty> : !data ? <Empty>Loading…</Empty> : data.evaluations.length === 0 ? (
          <Empty>No evaluations yet. INTEL_ALPHA_V2_ENABLED (with capture, Smart Money and early discovery) starts the shadow engine in the research worker.</Empty>) : (
          <div className="overflow-x-auto">
            <table className="data-table w-full text-sm">
              <thead><tr><th className="text-left">Token</th><th>As of</th><th>V1</th><th>Opp.</th><th>Entry</th><th>SM</th><th>Risk</th>
                <th>Conf.</th><th>Exec.</th><th>Phase</th><th>Fresh</th><th className="text-left">Decision / reasons</th></tr></thead>
              <tbody>{data.evaluations.map((e: Any) => (
                <tr key={e.id} className="cursor-pointer hover:bg-raised/60" onClick={() => setOpen(e.id)}>
                  <td className="text-left font-mono text-xs">{short(e.token_address)}</td><td className="font-mono text-xs">{e.as_of.slice(11, 19)}</td>
                  <td className="num">{e.v1_score ?? "—"}</td><td className="num">{num(e.opportunity_score)}</td>
                  <td className="num">{num(e.entry_score)} <span className="text-xs text-muted">{e.entry_class?.toLowerCase().replace(/_/g, " ")}</span></td>
                  <td className="num">{num(e.smart_money_score)}</td><td className="num">{num(e.risk_score)}</td>
                  <td className="num">{num(e.data_confidence, 2)}</td><td>{e.execution_status ?? "—"}</td><td>{e.phase}</td>
                  <td><Badge tone={freshTone(e.freshness_state)}>{e.freshness_state ?? "—"}</Badge></td>
                  <td className="text-left"><Badge tone={decisionTone(e.decision)}>{e.decision}</Badge>
                    <span className="ms-1 text-xs text-muted">{(e.reason_codes ?? []).filter((r: string) => !r.startsWith("DECISION_")).slice(0, 3).join(", ")}</span></td>
                </tr>
              ))}</tbody>
            </table>
          </div>
        )}
      </Panel>
      {open != null && <Detail cred={cred} id={open} onClose={() => setOpen(null)} />}
    </div>
  );
}

function Signals({ cred }: { cred: string }) {
  const [status, setStatus] = useState("");
  const { data, error } = useAlpha(cred, "signals", { status: status || undefined });
  return (
    <div className="flex flex-col gap-4">
      <Segmented label="Status" value={status} onChange={setStatus} options={[
        { value: "", label: "All" }, { value: "DETECTED", label: "Detected" }, { value: "CANDIDATE", label: "Candidate" },
        { value: "WAITING", label: "Waiting" }, { value: "EXPIRED", label: "Expired" }, { value: "INVALIDATED", label: "Invalidated" }]} />
      <Panel icon={<Timer />} title="Signal episodes (72h)" meta="append-only transitions; ended episodes never reopen" flush>
        {error ? <Empty>{error}</Empty> : !data ? <Empty>Loading…</Empty> : data.signals.length === 0 ? <Empty>No episodes.</Empty> : (
          <table className="data-table w-full text-sm">
            <thead><tr><th className="text-left">Token</th><th>Episode</th><th>Status</th><th>Created</th><th>Age</th><th>Expires</th><th className="text-left">Last reasons</th></tr></thead>
            <tbody>{data.signals.map((s: Any) => (
              <tr key={s.id}><td className="text-left font-mono text-xs">{short(s.token_address)}</td><td className="num">{s.episode}</td>
                <td><Badge tone={s.status === "CANDIDATE" ? "mint" : s.status === "INVALIDATED" ? "bear" : s.status === "EXPIRED" ? "muted" : "sky"}>{s.status}</Badge></td>
                <td className="font-mono text-xs">{s.created_at?.slice(5, 19)}</td><td className="num">{Math.round(s.age_s / 60)}m</td>
                <td className="font-mono text-xs">{s.expires_at?.slice(11, 19) ?? "—"}</td>
                <td className="text-left text-xs">{(s.last_reasons ?? []).join(", ")}</td></tr>
            ))}</tbody>
          </table>
        )}
      </Panel>
    </div>
  );
}

function Compare({ cred }: { cred: string }) {
  const [horizon, setHorizon] = useState<string>("24h");
  const { data: r, error } = useAlpha(cred, "compare", { horizon });
  const { data: cal } = useAlpha(cred, "calibration", { horizon });
  return (
    <div className="flex flex-col gap-4">
      <Segmented label="Horizon" value={horizon} onChange={setHorizon} options={HORIZONS.map((h) => ({ value: h, label: h }))} />
      {error ? <Empty>{error}</Empty> : !r ? <Empty>Loading…</Empty> : (
        <>
          <p className="text-sm text-muted">Same population for every variant: {r.population.rows} evaluations ({r.population.split};
            {" "}{r.population.held_out_rows} later rows held out as the untouched test set). Label {r.label}. {r.note} {r.multiple_testing}.</p>
          <Panel icon={<GitCompare />} title="V1 vs Alpha V2 and ablations (measured outcomes of simulated shadow signals)" flush>
            <div className="overflow-x-auto">
              <table className="data-table w-full text-sm">
                <thead><tr><th className="text-left">Variant</th><th>Selected</th><th>Coverage</th><th>Complete</th><th>Net mean (token-clustered CI)</th>
                  <th>Target before stop</th><th>Profit factor</th><th>Max DD (pts)</th><th>Matched coverage: top-k net / precision</th></tr></thead>
                <tbody>{Object.entries(r.variants).map(([k, v]: [string, Any]) => (
                  <tr key={k}><td className="text-left">{k}{v.descriptive_only && <span className="ms-1 text-xs text-muted">(descriptive only)</span>}</td>
                    <td className="num">{v.n_selected}</td><td className="num">{share(v.coverage)}</td><td className="num">{v.n_complete}</td>
                    <td className="num">{pct(v.net_mean_pct)}{ci(v.net_mean_ci_token_clustered)}</td>
                    <td className="num">{share(v.precision_target_before_stop)}{ci(v.precision_ci, true)}</td>
                    <td className="num">{num(v.profit_factor, 2)}</td><td className="num">{num(v.max_drawdown_pct_points, 1)}</td>
                    <td className="num">{v.matched_coverage_top_k ? `k=${v.matched_coverage_top_k.k}: ${pct(v.matched_coverage_top_k.net_mean_pct)} / ${share(v.matched_coverage_top_k.precision_target_before_stop)}` : "—"}</td></tr>
                ))}</tbody>
              </table>
            </div>
          </Panel>
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-3">
            <StatTile label="Independent tokens with an outcome" value={r.readiness.independent_tokens_with_outcome}
              sub={`descriptive from ${r.readiness.descriptive_min}; comparison ~${r.readiness.comparison_min_per_variant} per variant`} />
            <StatTile label="Comparison ready" value={r.readiness.comparison_ready ? "yes" : "no"} sub="10-point hit-rate difference, α 0.05, power 0.8" />
            <StatTile label="Calibration ready" value={r.readiness.calibration_ready ? "yes" : "no"} sub={`needs ≥ ${r.readiness.calibration_min} independent labelled outcomes`} />
          </div>
          <p className="text-xs text-muted">{r.readiness.note}</p>
        </>
      )}
      {cal && (
        <Panel title="Calibration research (opportunity score vs measured hit rate)" meta={cal.ready ? `Brier ${cal.brier} · log loss ${cal.log_loss} · ECE ${cal.expected_calibration_error}` : `${cal.n} outcomes: not enough for Brier / log loss`} flush>
          {cal.reliability.length === 0 ? <Empty>No labelled outcomes yet.</Empty> : (
            <table className="data-table w-full text-sm">
              <thead><tr><th className="text-left">Score bin</th><th>n</th><th>Mean score / 100</th><th>Hit rate (95% CI)</th></tr></thead>
              <tbody>{cal.reliability.map((b: Any) => (
                <tr key={b.bin[0]}><td className="text-left">{(b.bin[0] * 100).toFixed(0)}–{(b.bin[1] * 100).toFixed(0)}</td><td className="num">{b.n}</td>
                  <td className="num">{num(b.mean_score, 2)}</td><td className="num">{share(b.hit_rate)}{ci(b.hit_rate_ci, true)}</td></tr>
              ))}</tbody>
            </table>
          )}
          <p className="p-4 text-xs text-muted">{cal.note}</p>
        </Panel>
      )}
    </div>
  );
}

export function AlphaV2Research({ cred }: { cred: string }) {
  const [view, setView] = useState("evaluations");
  return (
    <div className="flex flex-col gap-6">
      <Labels />
      <Overview cred={cred} />
      <Segmented label="Alpha V2 view" value={view} onChange={setView} options={[
        { value: "evaluations", label: "Evaluations & gates" }, { value: "signals", label: "Signals & freshness" },
        { value: "compare", label: "V1 vs V2 & calibration" }]} />
      {view === "evaluations" ? <Evaluations cred={cred} /> : view === "signals" ? <Signals cred={cred} /> : <Compare cred={cred} />}
    </div>
  );
}
