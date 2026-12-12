"use client";

import { HandCoins } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import { Panel } from "@/components/ui";
import { api, ApiError } from "@/lib/api";
import type { EthExtra } from "@/lib/types";

const REFRESH_MS = 60_000;

function usd(v: number | null | undefined) {
  return v == null ? "—" : `$${v.toFixed(2)}`;
}

function amount(v: number) {
  return v.toLocaleString("en-US", { maximumFractionDigits: v >= 100 ? 0 : 4 });
}

/** One coin the owner bought by hand on top of a bot trade: add it to the trade, or keep it apart. */
function ExtraRow({ e, password, onDone }: { e: EthExtra; password: string; onDone: () => Promise<void> }) {
  const [cost, setCost] = useState(e.cost_estimate_usd != null ? e.cost_estimate_usd.toFixed(2) : "");
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);

  async function choose(action: "adopt" | "separate") {
    let body: { action: "adopt" | "separate"; cost_usd?: number } = { action };
    if (action === "adopt") {
      const v = Number(cost);
      if (!Number.isFinite(v) || v <= 0) {
        setNote({ ok: false, text: "Write what the coins you added cost, in $." });
        return;
      }
      body = { action, cost_usd: v };
    }
    setBusy(true);
    setNote(null);
    try {
      await api.ethExtraChoose(password, e.position_id, body);
      setNote({ ok: true, text: action === "adopt" ? "Added: target and stop now count on the whole amount."
        : "Kept apart: the bot sells only its own amount." });
      await onDone();
    } catch (err) {
      setNote({ ok: false, text: err instanceof ApiError ? err.message : "Could not save." });
    } finally {
      setBusy(false);
    }
  }

  const box = "num w-24 rounded-md border border-line bg-carbon px-2 py-1 text-sm text-ink outline-none focus:border-gold/70";
  return (
    <div className="flex flex-col gap-2 border-b border-line/60 px-4 py-3 last:border-0">
      <div className="flex flex-wrap items-baseline gap-x-4 gap-y-1 text-sm">
        <span className="font-semibold text-ink">{"$" + (e.symbol ?? "?")}</span>
        <span className="text-muted">wallet <span className="num text-ink">{amount(e.wallet_tokens)}</span></span>
        <span className="text-muted">bot <span className="num text-ink">{amount(e.bot_tokens)}</span></span>
        <span className="text-muted">yours <span className="num text-gold">{amount(e.extra_tokens)}</span></span>
        <span className="text-muted">cost ≈ <span className="num text-ink">{usd(e.cost_estimate_usd)}</span></span>
        <span className="text-muted">worth now <span className="num text-ink">{usd(e.value_usd)}</span></span>
        {e.choice === "separate" && <span className="text-faint">kept apart: the bot sells only its own amount</span>}
      </div>
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <label className="flex items-center gap-1 text-xs text-muted">
          cost $ <input className={box} inputMode="decimal" value={cost} onChange={(ev) => setCost(ev.target.value)} />
        </label>
        <button disabled={busy} onClick={() => choose("adopt")}
          className="rounded-md bg-gold px-3 py-1 font-semibold text-carbon hover:brightness-110 disabled:opacity-50">
          Add to bot
        </button>
        {e.choice !== "separate" && (
          <button disabled={busy} onClick={() => choose("separate")}
            className="rounded-md border border-line px-3 py-1 text-muted disabled:opacity-50">
            Keep separate
          </button>
        )}
        {note && <span className={note.ok ? "text-bull" : "text-bear"}>{note.text}</span>}
      </div>
    </div>
  );
}

/** Coins in the wallet beyond what the bot's open trades hold, i.e. bought by hand. Hidden when there are none. */
export function EthExtrasPanel({ password, onChanged }: { password: string; onChanged: () => Promise<void> }) {
  const [extras, setExtras] = useState<EthExtra[]>([]);

  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      setExtras((await api.ethExtras(password, signal)).extras);
    } catch {
      /* the open-trades table still shows; try again on the next refresh */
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

  if (extras.length === 0) return null;
  return (
    <Panel icon={<HandCoins />} title={`Bought by hand · ${extras.length}`}
      meta="Add to bot: the bot sells them too, target and stop on the total cost · Keep separate: they stay yours" flush>
      {extras.map((e) => (
        <ExtraRow key={`${e.position_id}-${e.extra_raw}`} e={e} password={password}
          onDone={async () => { await load(); await onChanged(); }} />
      ))}
    </Panel>
  );
}
