# Tick timestamp integrity (Phase 9)

## The defect

Before Phase 9 a tick had one time, `ts` (block time when known, else receipt time), and the Alpha V2 loader used
every tick with `ts <= as_of`. A tick that arrived late (provider delay, reconnect backfill) was therefore visible
at a time when research could not have had it: **look-ahead**.

## The fix (feature version `av2f-1.1.0`)

`intel_ed_ticks` now stores each time separately (`app/intel/early/models.py`, `normalize.Tk.times`):

| Column | Meaning |
|---|---|
| `ts` | event time used for bars (block time when known, else receipt) — unchanged |
| `chain_time` | block time from the chain, when the source gives one |
| `provider_time` | the provider's own timestamp, when given |
| `received_at` | when our process received it |
| `ingested_at` | when the ingestor processed it |
| `persisted_at` | database `now()` at insert |
| `available_at` | **when research may use it** = max(received_at, ingested_at); a backfilled tick = its ingestion time |

Flags: `clock_skew` (event time more than 5 s after receipt), `delayed` (receipt more than 30 s after the event),
`backfill`. Index `ix_intel_ed_tick_token_avail (chain, token_address, available_at)`.

The Alpha V2 loader uses `available_at <= as_of`. Legacy rows (written before this change, `available_at` NULL)
are **excluded and counted** (`dropped.ticks_unknown_availability` in every evaluation's features); they are never
assumed available. The ML readiness report lists them as a blocker until they age out (tick retention).

## Tests

* `test_receipt_tick_keeps_each_time_apart_and_unknown_stays_unknown`
* `test_backfilled_tick_is_available_only_from_its_ingestion`
* `test_clock_skew_and_delayed_delivery_are_flagged_and_availability_takes_the_later_time`
* `test_alpha_loader_uses_only_ticks_available_at_as_of_and_counts_legacy_ones` (leakage test: a tick with an
  early `ts` but late `available_at` is invisible at `as_of`)

## Remaining limits

* Tick bars are aggregated by `ts` and are not read by Alpha V2 (it reads raw ticks). Before any consumer uses
  bars for point-in-time research, a bar needs its own `available_at` = max of its ticks' `available_at`.
* Clock source: all receipt and ingestion times come from one host clock (NTP). Staging must confirm NTP sync
  (`timedatectl`).
