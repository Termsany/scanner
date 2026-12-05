# Stage A isolated staging: checklist and resource requirements

The commands are in STAGE_A_RUNBOOK.md; this page is the go / no-go list. **Nothing has been provisioned or
started.** Each server step needs its own approval (the table at the end).

**Decision so far:** after the read-only inspection on 2026-12-03, staging runs on a **separate host**, not on the
production VPS. The production host's CPU is already contended and its memory is tight.

## Resource requirements

### Measured on production (read-only inspection, 2026-12-03)

| Container | CPU | Memory |
|---|---|---|
| worker (scanner + live engine) | about 0.2 vCPU, sustained | about 450 MB |
| postgres | about 0.1 vCPU | about 250 MB |
| api | low | about 130 MB |
| dashboard | idle | about 20 MB |
| redis | idle | about 10 MB |

The production database is 3.7 GB after about two weeks.

### Stage A estimate

Same stack, empty database, every research flag off. intel-worker is idle but capped at 0.5 CPU and 768 MB.

| Resource | Stage A needs | Recommended host |
|---|---|---|
| vCPU | about 0.5 average, and bursts while scanning and building | **4 dedicated or low-steal vCPU** (comparable with the Phase 9 runner, and room for Stage B) |
| RAM | about 1.2 GB for the containers, plus 0.77 GB reserved for intel-worker | **8 GB** |
| Disk | images about 1.5 GB; database about 0.2–0.3 GB a day; build cache about 2 GB | **≥ 40 GB SSD** |
| Network | public egress (DexScreener, GeckoTerminal, a Solana RPC) from **its own IP** | a separate IP, so it does not share production's per-IP quotas |
| Software | Docker ≥ 24 with Compose v2, git, python3 with PyYAML (for the preflight) | Debian or Ubuntu LTS |

**Minimum for Stage A only:** 2 vCPU and 4 GB. That machine cannot run Stage B, and its numbers would not compare
with Phase 9.

## Checklist

### A. Before anything runs (owner)
- [ ] Production release decided separately (RELEASE_f681301_to_7dc3f27.md). Staging does not depend on it.
- [ ] Separate host approved and bought. It is a purchase.
- [ ] Host owner and access: SSH key only, no production key on it, firewall allowing 22 only (staging ports stay
      on loopback).
- [ ] Provider keys: keyless (the default), or staging's **own** keys. Never production's.
- [ ] CI is green on the commit to stage: backend, intel-integration, staging-config (preflight) and
      compose-smoke.

### B. Isolation (each item enforced by `stage_a_preflight.py`)
- [ ] Compose project `alpha-staging`; volumes `alpha-staging_*`; no external volumes or networks.
- [ ] Its own `postgres` and `redis`, no published ports. `DATABASE_URL`, `INTEL_DATABASE_URL` and `REDIS_URL`
      point only at them.
- [ ] Ports only on loopback: 18000 (api) and 13000 (dashboard). No production port.
- [ ] `LIVE_MODE=off`, `ETH_TRADER_MODE=off`.
- [ ] Empty: `LIVE_PRIVATE_KEY`, `ETH_PRIVATE_KEY`, `LIVE_KEY_ENCRYPTION_KEY(S)`, every
      `*MNEMONIC*` / `*PRIVATE_KEY*`, `TELEGRAM_BOT_TOKEN`, `RESEND_API_KEY`.
- [ ] Every `INTEL_*_ENABLED=false`, in api, worker and intel-worker.
- [ ] intel-worker: profile `balanced`, ≤ 0.5 CPU, ≤ 768 MB, read-only root.
- [ ] No privileged containers, no host network, no writable host binds.
- [ ] `LIVE_QUOTE_CHECK` is irrelevant here (live is off). Leave the default.
- [ ] **Never restore a production backup into staging** (it holds wallet keys and user data).

### C. Start (approval 6)
- [ ] Clone the reviewed commit into a separate directory, and record `git rev-parse HEAD`.
- [ ] `.env.staging` and `backend/.env.staging` made from the examples, with only `POSTGRES_PASSWORD` set.
- [ ] `docker compose … config > /tmp/staged.yml`, then the preflight. It **must** print `Stage A preflight: OK`.
- [ ] `up -d --build`, then the `intel_role.sql` grant, then `ps`: everything healthy, and intel-worker logs
      "no research flag on".
- [ ] Staging admin account created, 2FA enrolled.

### D. Baseline (approval 7)
- [ ] 15 minutes of warm-up, then **≥ 60 minutes** of steady state (`stage_a_baseline.sh 60 15`).
- [ ] Valid only if:
  - the preflight passed;
  - every flag was off;
  - there were 0 restarts;
  - failed cycles stayed under 5 %;
  - no provider was blocked for more than 5 minutes.
- [ ] Run it **twice, at different hours**. Report the median and the spread: scanner cycle p50/p95/p99, CPU,
      memory, IO and PSI per container.
- [ ] Record the commit, the host (vCPU, RAM, disk, steal) and the times.

### E. Stop / rollback
- [ ] Stop on: load above the vCPU count for 5 minutes, disk ≥ 85 %, any container restarting, or a provider
      429 storm.
- [ ] `docker compose -p alpha-staging stop` keeps the data; `down -v` removes staging's own volumes only.
      Production is never named.

### F. Hand-over to Stage B (approval 8, later)
- [ ] Two valid baselines, then flags on one at a time with `--stage B`. The Phase 7 gates are unchanged.

## Approvals (each separately)

| # | Action | Touches |
|---|---|---|
| 5 | Buy the staging host (size above) | infrastructure, money |
| 5a | Provision it: Docker, firewall, SSH key | staging host |
| 6 | Start staging (§C) | staging host |
| 7 | Run the Stage A baseline twice (§D) | staging host |
| 8 | Stage B | staging host |

Nothing in this list touches the production VPS.
