"use client";

import { Pencil } from "lucide-react";
import { useState } from "react";

import { api, ApiError } from "@/lib/api";
import { price } from "@/lib/format";
import type { LivePositionOut } from "@/lib/types";

type Unit = "price" | "pct";

function pctText(v: number | null | undefined) {
  return v == null ? "" : `${v >= 0 ? "+" : "−"}${Math.abs(v).toFixed(1)}%`;
}

/** "Sells at" for one open Ethereum trade: its target and stop, and an editor to give this trade its own, as a price
 * per token or a % of what it cost. Empty = the general setting. The trader picks it up within ~20 s. */
export function EthTradeTargets({ p, password, onSaved }: { p: LivePositionOut; password: string;
  onSaved: () => Promise<void> }) {
  const own = p.own_targets ?? {};
  const entry = p.entry_price ?? null;
  const [open, setOpen] = useState(false);
  const [unit, setUnit] = useState<Unit>(entry ? "price" : "pct");
  const [tp, setTp] = useState("");
  const [sl, setSl] = useState("");
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);

  function shown(pct: number | undefined, u: Unit) {
    if (pct == null) return "";
    if (u === "pct") return String(pct);
    return entry ? (entry * (1 + pct / 100)).toPrecision(4) : "";
  }

  function start() {
    setTp(shown(own.tp_pct, unit));
    setSl(shown(own.sl_pct, unit));
    setNote(null);
    setOpen(true);
  }

  function switchUnit(u: Unit) {
    setUnit(u);
    setTp(shown(own.tp_pct, u));
    setSl(shown(own.sl_pct, u));
  }

  function toPct(raw: string): number | null | undefined {
    const t = raw.trim();
    if (t === "") return null;
    const v = Number(t);
    if (!Number.isFinite(v)) return undefined;
    if (unit === "pct") return v;
    if (!entry || v <= 0) return undefined;
    return Math.round((v / entry - 1) * 100 * 100) / 100;
  }

  async function save(reset = false) {
    const tpPct = reset ? null : toPct(tp);
    const slPct = reset ? null : toPct(sl);
    if (tpPct === undefined || slPct === undefined) {
      setNote(unit === "price" ? "Write a price per token in $." : "Write a % such as 80 or -20.");
      return;
    }
    setBusy(true);
    setNote(null);
    try {
      await api.ethTradeTargets(password, p.id, { tp_pct: tpPct, sl_pct: slPct });
      setOpen(false);
      await onSaved();
    } catch (e) {
      setNote(e instanceof ApiError ? e.message : "Could not save.");
    } finally {
      setBusy(false);
    }
  }

  const box = "num w-24 rounded-md border border-line bg-carbon px-2 py-1 text-xs text-ink outline-none focus:border-gold/70";
  const custom = own.tp_pct != null || own.sl_pct != null;
  return (
    <div className="inline-flex flex-col items-end">
      <div className={own.tp_pct != null ? "text-bull font-semibold" : "text-bull"}>
        TP {price(p.tp_price)} <span className="text-faint">{pctText(p.tp_pct)}</span>
      </div>
      <div className={own.sl_pct != null ? "text-bear font-semibold" : "text-bear"}>
        SL {price(p.sl_price)} <span className="text-faint">{pctText(p.sl_pct)}</span>
      </div>
      <button onClick={() => (open ? setOpen(false) : start())}
        className="mt-0.5 inline-flex items-center gap-1 text-accent hover:underline">
        <Pencil className="size-3" /> {custom ? "this trade's own" : "set for this trade"}
      </button>
      {open && (
        <div className="mt-2 flex w-64 flex-col gap-2 rounded-lg border border-line bg-carbon p-3 text-left">
          <div className="flex gap-1 text-xs">
            {(["price", "pct"] as Unit[]).map((u) => (
              <button key={u} disabled={u === "price" && !entry} onClick={() => switchUnit(u)}
                className={`rounded px-2 py-0.5 ${unit === u ? "bg-gold text-carbon font-semibold" : "border border-line text-muted"} disabled:opacity-40`}>
                {u === "price" ? "Price $" : "% of cost"}
              </button>
            ))}
          </div>
          <label className="flex items-center justify-between gap-2 text-xs text-muted">
            <span className="text-bull">Take profit</span>
            <input className={box} inputMode="decimal" value={tp} onChange={(e) => setTp(e.target.value)}
              placeholder={unit === "pct" ? `${p.tp_pct ?? ""}` : price(p.tp_price)} />
          </label>
          <label className="flex items-center justify-between gap-2 text-xs text-muted">
            <span className="text-bear">Stop loss</span>
            <input className={box} inputMode="decimal" value={sl} onChange={(e) => setSl(e.target.value)}
              placeholder={unit === "pct" ? `${p.sl_pct ?? ""}` : price(p.sl_price)} />
          </label>
          <p className="text-[11px] text-faint">
            Empty = the general setting. Bought at {price(entry)}{unit === "pct" ? "; a stop above 0 locks in a profit" : ""}.
          </p>
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <button disabled={busy} onClick={() => save()}
              className="rounded-md bg-gold px-2.5 py-1 font-semibold text-carbon hover:brightness-110 disabled:opacity-50">
              Save
            </button>
            {custom && (
              <button disabled={busy} onClick={() => save(true)}
                className="rounded-md border border-line px-2.5 py-1 text-muted disabled:opacity-50">
                Back to general
              </button>
            )}
            <button onClick={() => setOpen(false)} className="text-muted hover:underline">Cancel</button>
          </div>
          {note && <p className="text-xs text-bear">{note}</p>}
        </div>
      )}
    </div>
  );
}
