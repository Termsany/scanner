# Operational readiness (Phase 9)

Status of the research system (`feature/alpha-intelligence-v2`) for staging, production capture, paper and real
trading. EXPERIMENTAL; every research flag is off by default; nothing here was deployed or run against production.

## 1. Blockers found in the Phase 7/8 review, and what happened to them

| # | Blocker | Phase 9 result |
|---|---|---|
| B1 | Scanner p95 degradation 36 % with the worker isolated (target < 5 %) | Resource profiles added; measured per profile (RESOURCE_PROFILES.md). Not met with confidence on a shared CI runner: must be measured on the VPS (Stage A/B) |
| B2 | No executable quotes in research | Read-only quote client (QUOTE_CLIENT.md), off by default |
| B3 | Tick times: look-ahead from late ticks | Fixed (TIMESTAMP_INTEGRITY.md) |
| B4 | Queue: a DB outage dead-lettered good messages; trimmed pending entries vanished | Fixed (QUEUE_RELIABILITY.md) |
| B5 | Storage per evaluation ~27 KB, unmeasured on disk | Measured on PostgreSQL; encoding compacted (STORAGE_BUDGET.md) |
| B6 | No automatic research throttling on system health | Health gates (§3 below) |
| B7 | Sample size of the validation unreviewed | Reviewed: ≥ 700 independent tokens per arm (VALIDATION_PROTOCOL.md) |
| B8 | Docs said "2 vCPU" for the CI runner without measuring | Measured: 4 vCPU AMD EPYC 9V74, 16 GB. Docs corrected |
| B9 | Branch depends on PR #2 (`development-v2`) | Still true: this branch is built on top of `development-v2`; PR #2 must merge first (§7) |

## 2. Monitoring

Where to look: `GET /api/research/health` (worker heartbeat, streams, gates), `GET /api/research/alpha/overview`
(flags, warnings, quality rows), the research dashboard. Production signals that must not move are the
scanner's: `scanner_runs` cycle time, API latency, live-order latency, paper engine timings.

## 3. Health gates (`app/intel/health.py`)

Evaluated every 60 s inside the research worker (`INTEL_HEALTH_GATES_ENABLED`, default on). **Research only**: a
FAIL postpones research engine passes and is recorded as a `research_throttled` data-quality row with the reason.
Nothing can pause the scanner, paper or live trading, or change a strategy. A metric that cannot be measured is
UNKNOWN, never OK. Status is in the worker heartbeat (`health_gates`).

| Check | Warn | Fail | On FAIL |
|---|---|---|---|
| Scanner cycle p95 (15 min, `scanner_runs`) | 45 s | 90 s | pause research |
| Scanner error rate (15 min) | 10 % | 30 % | throttle |
| Research stream depth | 500 | 1,500 | throttle |
| Oldest unprocessed stream entry (age, from the entry id) | 120 s | 600 s | throttle |
| Research DB latency | 100 ms | 250 ms | throttle |
| Provider errors (15 min) | 20 | 100 | throttle |
| Rate-limited calls (15 min) | 5 | 30 | throttle |
| Database size | 20 GB | 40 GB | pause research |
| Worker RSS | 512 MB | 700 MB | throttle |
| Capture / stream gaps (1 h), tick coverage, missing security share, quote unavailability, outcome backlog, worker heartbeat age | — | — | report only |

The existing worker throttles still apply first (backlog > `INTEL_WORKER_THROTTLE_BACKLOG`, DB ping > 250 ms,
RSS above the profile's soft limit). Event-loop lag of the scanner process is not visible to the worker; the
isolation benchmark measures it, and staging must watch it on the API.

## 4. Progressive activation plan (Stages A–H)

Each stage needs the owner's explicit approval to enter. Rollback for every stage: set the stage's flag(s) back
to `false` and `docker compose up -d intel-worker` (research only; trading is untouched). Full stop:
`docker compose stop intel-worker`; the scanner continues and the bounded streams drop and count.

| Stage | Turns on | Entry requirements | Observe | Pass thresholds | Fail conditions (any = roll back) |
|---|---|---|---|---|---|
| **A** Staging, worker idle | staging stack, all flags off | PR #2 merged; this branch reviewed; staging host chosen | 24 h | worker healthy; heartbeat < 40 s; 0 dead letters; restart test exactly-once | any trading secret visible to the worker; scanner errors |
| **B** Staging, capture + scanner impact | `INTEL_CAPTURE_ENABLED` (+ discovery) | A passed | 24 h without, 24 h with | scanner p95 degradation < 5 %; hand-over p95 < 1 ms; query p95 ≤ 2× idle; 0 publisher drops | any Phase 7 target missed on 2 consecutive days → try `lean`, then the infrastructure step in RESOURCE_PROFILES.md |
| **C** Staging, engines one by one | outcomes → smart money → early → Alpha V2 (24 h each) | B passed | 4 days | B's thresholds hold; gates OK or WARN; storage growth within STORAGE_BUDGET.md ± 50 % | gate FAIL for > 1 h; DB growth > 2× projection |
| **D** Staging, quotes | `INTEL_QUOTES_ENABLED` | C passed | 48 h | quote OK + NO_ROUTE ≥ 70 %; breaker never open > 1 h; staging Jupiter 429s from research 0 | any 429 that coincides with live-trader traffic (production check, Stage F) |
| **E** Production, worker idle | production `intel-worker`, flags off | A–D passed; DB backup; `intel_role.sql` applied | 48 h | as A, on production | as A; any change in live-order latency |
| **F** Production capture | capture, outcomes | E passed | 7 days | scanner p95 degradation < 5 % against the 7 days before; 0 trading incidents | as B; any live/paper regression → off immediately |
| **G** Production research engines | SM, early, Alpha V2, then quotes | F passed | 14 days | as C; quote use leaves the live trader's Jupiter 429 count unchanged | as C/D |
| **H** Validation reading | none (analysis only) | G running; VALIDATION_PROTOCOL.md sample sizes reached | until reached | protocol §4 | — (no trading change follows automatically) |

Approval gate at each stage: the owner signs off the stage's numbers in TEST_REPORT.md.

## 5. Data collection

See VALIDATION_PROTOCOL.md §2. In short: freeze the config (`av2-prior-2`) for the whole window, keep every
data-quality row, count independent tokens, label only COMPLETE outcomes.

## 6. Shadow and paper readiness (§16)

* **Shadow (Alpha V2 evaluations, no orders):** ready to run in staging (Stage C) and, after approval, in
  production (Stage G). It writes only `intel_*` tables.
* **Paper trading on Alpha V2 decisions:** NOT READY. There is no paper engine wired to Alpha V2 decisions, and
  none should be built before the validation reading (Stage H) shows a result that holds out of sample. The
  existing paper engines are untouched by this branch.
* **Real trading on Alpha V2:** NOT READY and out of scope.

## 7. PR #2 (`development-v2`) review, read-only

This branch is built on top of `development-v2` (it contains all 19 of its commits), so PR #2 must be merged
first; `git merge-tree` shows no conflict. Reviewed read-only: `tx_guard.py`, `risk.py`, `check_password`,
`live.py` signing path, config, compose. Not modified, not merged.

* **Critical:** none found in the reviewed code.
* **High:** none found.
* **Medium (availability, fail-closed):** `tx_guard` accepts only Jupiter's `route` instruction. The recorded
  lite-api transactions use it today, but if Jupiter returns `shared_accounts_route` or a newer variant, every
  Jupiter swap is refused before signing (safe, but trading stops). Watch "refused before signing" in the dry-run
  canary; add the variant with tests when seen.
* **Medium:** `LIVE_TX_EXTRA_PROGRAMS` instructions are allowed unchecked; keep it empty.
* **Low:** with `RATE_LIMIT_FAIL_CLOSED`, a Redis outage makes sign-in and money endpoints answer 503. Research
  streams share that Redis (bounded, `MAXLEN` 2,000 × streams); set `maxmemory` on Redis before production
  capture so research can never fill it.
* **Positive for research:** after the merge `check_password` requires an admin session with a second factor, so
  every `/api/research/*` endpoint inherits mandatory admin MFA.
* Open items listed in PR #2's own tracker (R7–R12, the Numeric money migration, key rotation) are unchanged.

## 8. Security findings (Phase 9)

* Adversarial tests (`tests/test_research_security.py`): no research module imports signing / sending / key code;
  a worker subprocess with every engine on loads no trading module; a hostile environment cannot pass a key into
  the worker; status and flag warnings carry no credentials; the DB role is denied 13 write paths into trading
  tables (PostgreSQL test).
* Finding (documented, not changed): the worker process loads the `solders` library through
  `app.scanner_worker → app.holdings → app.solana_pda` (address derivation). It holds no key material and the
  worker refuses key settings; removing the import chain is a follow-up.
* Egress: the worker container has unrestricted outbound network. Recommended for production: an egress proxy or
  firewall allowing only the providers in PROVIDER_COVERAGE.md and `lite-api.jup.ag`.

## 9. GO / NO-GO

| Decision | Verdict | Why |
|---|---|---|
| Staging (Stages A–D) | **GO**, after PR #2 is merged and the owner approves | Everything is off by default, staging cannot carry a key or a live mode (CI checks the compose file), all tests pass |
| Production capture (Stages E–F) | **NO-GO for now** | The < 5 % scanner p95 target is not shown on representative hardware; it must pass Stage B on the VPS first |
| Paper trading on Alpha V2 | **NO-GO** | No validated result; no paper engine on Alpha V2 decisions |
| Real trading on Alpha V2 | **NO-GO** | Not validated; out of scope; needs the full protocol and an explicit owner decision |
