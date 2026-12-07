"use client";

import { useEffect, useState } from "react";

import { Badge, Empty, Panel, Segmented, StatTile } from "@/components/ui";
import { api, ApiError } from "@/lib/api";

type Arm = { score?: string; auc: number | null; precision_at_k: number | null };
type MlArm = { mean_auc: number | null; mean_precision_at_k: number | null };
type MlCompare = {
  label: string;
  horizon: string;
  k: number;
  development_examples: number;
  dataset: { examples: number; tokens: number; positive_tokens: number; positive_rate: number | null;
    first: string | null; last: string | null; hash: string };
  readiness: { status: string; blockers: string[]; have: Record<string, number>; requirements: Record<string, number> };
  arms: { v1: Arm; v2: Arm };
  v3: { status: string; note?: string; id?: string; registered_at?: string;
    summary?: { v3: MlArm; v2_prior: MlArm; v1: MlArm } };
  never: string;
};

const HORIZONS = ["1h", "6h", "24h", "72h", "7d"] as const;
const share = (v: number | null | undefined) => (v == null ? "—" : `${(v * 100).toFixed(1)}%`);
const num = (v: number | null | undefined) => (v == null ? "—" : v.toFixed(3));

/** V1 vs Alpha V2 vs Alpha ML V3 on the development split, at matched coverage. Read-only research. */
export function MlV3Research({ cred }: { cred: string }) {
  const [horizon, setHorizon] = useState<string>("24h");
  const [d, setD] = useState<MlCompare | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    const ctl = new AbortController();
    setD(null);
    api.alpha<MlCompare>(cred, "ml/compare", { horizon }, ctl.signal).then((x) => { setD(x); setError(null); })
      .catch((e) => (e as Error).name !== "AbortError" && setError(e instanceof ApiError ? e.message : "Could not load"));
    return () => ctl.abort();
  }, [cred, horizon]);
  if (error) return <Empty>{error}</Empty>;
  if (!d) return <Empty>Loading…</Empty>;
  const ready = d.readiness.status === "READY_FOR_OFFLINE_EXPERIMENT";
  const v3 = d.v3.summary?.v3;
  return (
    <div className="flex flex-col gap-6">
      <div className="flex flex-wrap items-center gap-2">
        <Badge tone="gold">EXPERIMENTAL</Badge>
        <Badge tone="muted">offline research only — no arm here trades</Badge>
        <Badge tone={ready ? "mint" : "bear"}>{d.readiness.status}</Badge>
        <Segmented value={horizon} onChange={setHorizon} label="Horizon"
          options={HORIZONS.map((h) => ({ value: h, label: h }))} />
      </div>
      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        <StatTile label="Labelled tokens" value={d.readiness.have.independent_labelled_tokens ?? 0}
          sub={`need ${d.readiness.requirements.independent_labelled_tokens}`} />
        <StatTile label="Positive labels" value={d.readiness.have.positive_labels ?? 0}
          sub={`need ${d.readiness.requirements.positive_labels} · ${d.label}`} />
        <StatTile label="Span" value={`${d.readiness.have.span_days ?? 0} d`} sub={`need ${d.readiness.requirements.span_days} d`} />
        <StatTile label="Regimes ≥ 50 tokens" value={d.readiness.have.regimes_seen ?? 0}
          sub={`need ${d.readiness.requirements.regimes_seen}`} />
      </div>
      {!ready && d.readiness.blockers.length > 0 && (
        <Panel title="Why no model is trained yet">
          <ul className="flex flex-col gap-1 text-sm">
            {d.readiness.blockers.map((b) => <li key={b} className="text-muted">{b}</li>)}
          </ul>
        </Panel>
      )}
      <Panel title={`V1 · V2 · V3 at matched coverage (top ${d.k} of ${d.development_examples} development rows)`} flush>
        <table className="data-table w-full text-sm">
          <thead><tr><th className="text-left">Arm</th><th className="text-left">Ranks by</th><th className="num">AUC</th>
            <th className="num">Precision @ k</th><th className="text-left">Source</th></tr></thead>
          <tbody>
            <tr><td className="text-left">V1</td><td className="text-left">{d.arms.v1.score}</td><td className="num">{num(d.arms.v1.auc)}</td>
              <td className="num">{share(d.arms.v1.precision_at_k)}</td><td className="text-left">development split</td></tr>
            <tr><td className="text-left">Alpha V2 (frozen prior)</td><td className="text-left">{d.arms.v2.score}</td><td className="num">{num(d.arms.v2.auc)}</td>
              <td className="num">{share(d.arms.v2.precision_at_k)}</td><td className="text-left">development split</td></tr>
            <tr><td className="text-left">Alpha ML V3</td><td className="text-left">{d.v3.status === "none" ? "—" : "logistic (offline)"}</td>
              <td className="num">{num(v3?.mean_auc)}</td><td className="num">{share(v3?.mean_precision_at_k)}</td>
              <td className="text-left">{d.v3.status === "none" ? "no model yet" : `registry ${d.v3.id} · ${d.v3.status} · walk-forward mean`}</td></tr>
          </tbody>
        </table>
      </Panel>
      <p className="text-xs text-muted">{d.v3.note} {d.never}</p>
    </div>
  );
}
