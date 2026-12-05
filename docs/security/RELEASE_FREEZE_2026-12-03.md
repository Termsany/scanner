# Release freeze (2026-12-03): candidates, blockers, recommendation

> **Final (2026-12-04): the release SHA is `8be7eff22e88659b0e486f173041d5d706c3ac3a`** (`main`): `69f9d72` + the
> merge of PR #9 (SOL price cache; identical to `1c67dba` on the research branch, same patch-id). PRs #2–#9 are
> merged; no pull request is open. Main CI run 47163460791: backend, frontend, compose-smoke green. **`9e82392`
> stays the documented fallback**, with its Redis limitation (no authentication, every container reaches every
> key). Below, "`69f9d72`" reads as `8be7eff` for everything except PR #9. The next approval is the owner
> checklist, then Block 1 (OWNER_APPROVAL_8be7eff.md).

**Status: assessment only.** Nothing was deployed and the VPS was not touched. No production database was
accessed, no real transaction was made, and quote enforcement stays off. No PR was merged into `main` for this
freeze; the open PRs below wait for the owner.

## The three code lines

| | Frozen release candidate | Newer main candidate | Research line (not a production target) |
|---|---|---|---|
| Commit | **`9e82392`** (merge of PR #4) | **`69f9d72`** (merge of PR #7, current `main`) | `feature/alpha-intelligence-v2` @ ``6489ac9` (+ this document)` |
| Contains | f681301 + PR #2 (SEC-01..29), PR #3 (quote check, shadow), PR #4 (Redis protected-mode fix, compose-smoke) | `9e82392` + PR #5 (Redis ACLs, internal network), PR #6 (admin recovery codes), PR #7 (Jupiter dry rehearsal) | `69f9d72` merged in (merge `2f37800`) + research worker, Redis ACL user `intel`, staging ACLs, SOL price fix, PG recovery-code tests |
| CI | green (backend, frontend, compose-smoke) | green on `69f9d72` (backend, frontend, compose-smoke) | green on `6489ac9`: backend, frontend, intel-integration (PostgreSQL / Redis), staging-config, compose-smoke (CI run 47157588710) |
| Runbook | PRODUCTION_RELEASE_RUNBOOK.md (written for it) | the same runbook **plus the delta below** | docs/intelligence/STAGE_A_RUNBOOK.md (staging only) |
| Rollback point | f681301 | `9e82392` (or f681301) | n/a: staging is removed with `down` |

`9e82392` stays frozen: it is not changed by anything here, and its runbook still deploys exactly it.

## What `69f9d72` adds over `9e82392`, and its migration risk

`git diff 9e82392 69f9d72`: 27 files, +1,792 / −67.

| Change | Migration | Risk on deploy | Rollback |
|---|---|---|---|
| **PR #5 Redis ACLs** (docs/security/REDIS_ACL.md): the default user off, one ACL user per client, passwords as compose secrets, an internal `data` network | **Manual step before `up`:** `bash deploy/redis/make_secrets.sh` (as root, in the checkout). Without `./secrets`, compose refuses to start. | postgres is recreated (network change): an outage of seconds, the volume is kept. Redis's cache empties (no persistence, as before): sign-in counters reset, security results are fetched again. The runbook's `redis-cli ping` / api Redis lines change (REDIS_ACL.md, Migration). Sign-in answers 503 until api and Redis agree (fail closed). | `git checkout 9e82392`, `up -d --force-recreate`: back to the default network; `./secrets` is ignored. No data step. Reopens the unauthenticated-Redis exposure. |
| **PR #6 recovery codes** (RECOVERY_CODES.md) | New table `recovery_codes`, created by the API at start (`create_all`). Nothing existing changes. | None at deploy. Codes exist only once an admin makes a set. | The old code ignores the table. Codes stop working; `admin_tools reset-2fa` remains. |
| **PR #7 Jupiter dry rehearsal** (JUPITER_DRY_REHEARSAL.md) | None. `LIVE_DRY_REHEARSE_JUPITER=true` by default. | One more Jupiter `/swap` call per dry trade (low-priority queue). Dry trades can now fail where they used to "fill": that is the point. | `LIVE_DRY_REHEARSE_JUPITER=false` (no deploy), or the previous commit. |

**What `69f9d72` buys:**
- **Redis is no longer open to every container.** Under `9e82392`, any container on the compose network (the
  dashboard included) can read and forge the security cache, live prices and the sign-in counters
  (REDIS_AUTH_PLAN.md, residual risk). Under `69f9d72` the dashboard cannot reach Redis or PostgreSQL, and the api
  cannot forge the security cache or live prices.
- **The dry canary becomes meaningful (M1).** Under `9e82392`, dry mode returns before the Jupiter checks, so the
  guard, H1 and the quote check run on Jupiter swaps only in live mode. Under `69f9d72`, dry mode quotes and builds
  the real Jupiter transaction and runs the same pre-signing checks (never signs, never sends; no simulation, since
  dry wallets are unfunded).
- **Admin lock-out has a self-service path** (recovery codes) besides the shell reset.

## Remaining blockers (exact)

**For a production dry deployment of either candidate** (unchanged from the existing runbook, each one the
owner's approval):
1. Owner checklist: admin 2FA and a passkey enrolled on production (OWNER_ACCOUNT_CHECKLIST.md). The
   recovery-code set is made **after** the deploy (runbook Block 4b): f681301 has no such feature.
1b. Trading state before dry (runbook Block 1b): buys paused; every open live position closed or knowingly held
   unmanaged (a dry engine never trades live positions); no queued manual sell; no withdrawal in flight;
   `ETH_TRADER_MODE=off`.
2. Block 1: fresh backup, restore test, R2 check.
3. The deploy itself (Blocks 2–4), in dry mode.

**Additionally for `69f9d72`:**
4. `bash deploy/redis/make_secrets.sh` on the server before `up` (then `docker compose up -d`; every service is
   recreated).
5. The runbook's Redis smoke lines use the ACL users (REDIS_ACL.md, Migration).

**Not a blocker, but open:**
- **PR #9** (`fix/sol-price-cache`), **merged 2026-12-04 (in `8be7eff`)**: an unset SOL price counted as cached on a host booted less than a minute ago,
  and a buy divided by zero. It is present in both candidates. In production it can only hit a buy in the first
  minute after a host reboot (container clocks are the host's uptime), and that buy then fails before anything is
  signed or sent. It caused the intermittent `test_live` CI failure. Merged with the owner's approval (`8be7eff`).

**Not in this release (unchanged):** `LIVE_QUOTE_CHECK=enforce`; `rotate-keys --apply`; the research worker
(nothing from `feature/alpha-intelligence-v2` goes to production).

## Recommendation

**Production release target: `8be7eff`** (= `69f9d72` + PR #9, final).

- **Migration risk is modest and fully reversible.** One manual step (the secrets), one short postgres restart
  from the network change, one additive table. No data migration, nothing altered or dropped.
- **Rollback is one command** to `9e82392` (or f681301), with no data step. `9e82392` remains the fallback and is
  untouched.
- **It removes the main residual risk of `9e82392`** (unauthenticated Redis reachable from every container) and
  makes the dry canary exercise the real Jupiter path, which the `9e82392` runbook itself lists as a gap (M1).
- **Deploying `9e82392` instead** is still valid if the owner wants the smallest change: same runbook, no secrets
  step, but Redis stays unauthenticated and the dry canary does not cover Jupiter.

## GO / NO-GO

| Decision | Verdict | Why |
|---|---|---|
| **Production dry deployment of `8be7eff`** | **GO, pending the owner's approvals (1, 1b–5 above)** | CI green on `69f9d72` including compose-smoke (the real compose file with every Redis ACL and network check); migration additive; rollback to `9e82392` without a data step. Nothing here deploys it. |
| Production dry deployment of `9e82392` | GO (fallback) | Unchanged from its runbook. |
| Live trading after the dry stage | NO-GO for now | Needs 24–48 h of dry, then the one-account live canary (runbook Block 7), each separately approved. |
| **Research Stage A (staging)** | **GO for staging, pending the owner's approval and provisioning** | The integrated branch passes CI (below), including the full compose stack with the Redis ACLs on and the research worker under its own `intel` user; the Stage A preflight now also enforces the Redis ACL layout and staging's own secrets. Stage A runs with every research flag off. Not provisioned yet: needs a host, `.env.staging`, `secrets-staging` and the owner's approval (STAGE_A_RUNBOOK.md §9). |
| **Research Stage B** | **NO-GO** | The scanner-degradation gate (< 5 %) is not reliably met in CI (see Verification) and must pass on the staging host with `--enforce`. Needs a valid Stage A baseline (≥ 2 runs of 60 min at different hours, STAGE_A_RUNBOOK.md §3), which does not exist yet; staging is not provisioned; the owner's approval per flag. The gates are not relaxed. |

## Verification done for this freeze

All on CI runners or locally; nothing on the VPS.

- **Integration:** main `69f9d72` merged into `feature/alpha-intelligence-v2` with a normal merge commit
  (`2f37800`), no conflicts.
- **Research clients under the Redis ACLs** (docs/security/REDIS_ACL.md): own user `intel` with only
  `sirb:intel:*`, `intel:budget:*`, `gecko:calls:*`, `gecko:blocked`; no channel, no pub/sub, no SCAN, no
  dangerous or admin commands. Unusable credentials: the research worker refuses to start (exit 78), the scanner
  turns the hand-over off and keeps scanning.
- **compose-smoke** (the real compose file, Redis ACLs on, research credentials configured):
  - `deploy/redis/intel_bus_smoke.sh`: the scanner publishes 5 messages and its metrics as `worker`; the research
    worker consumes with a consumer group as `intel`, "crashes" with 3 in flight, another consumer claims them
    (delivery count 2), everything is acknowledged (nothing pending, the stream empty), the publisher metrics are
    read and the worker's live heartbeat is found; `--health` passes; no NOPERM / WRONGPASS / refusal in its log;
  - `deploy/redis/acl_smoke.sh`: every allowed and refused operation for `api`, `worker` and `intel`,
    network isolation, no NOPERM in any log, fail closed for a wrong api password (503), a wrong intel password
    (refused) and an empty intel password file (exit 78);
  - no plaintext Redis password in any container's config or the Redis command line.
- **SOL price cache:** an unset or zero price is never fresh (`1c67dba`; PR #9 for `main`); 4 regression tests
  with a pinned clock.
- **Recovery codes on real PostgreSQL** (`tests/test_recovery_codes_pg.py`, CI intel-integration): 25 racing
  connections let exactly one use through; a second use blocks on the row lock and is refused after the first
  commits; a rolled-back use leaves the code usable once; a new set racing with old-code uses never lets an old
  code through afterwards; codes are per account.
- **Full suites:** local backend run 1017 passed, 26 skipped (PostgreSQL / Redis / Linux-only), the ETH trader
  file excluded (environment-only failures on Windows, green in CI). CI on `6489ac9` (run 47157588710): all five jobs green; the PostgreSQL recovery-code tests ran (5 passed, none skipped). The first run (`7e505b9`) failed one compose-smoke check: the empty-password check read a restarting container's exit code (0) although the worker had refused to start every time; fixed in `6489ac9` with a single foreground run.
- **Isolation benchmark with publisher metrics on** (5 runs, medians, synthetic, a shared CI runner; targets
  unchanged; two runs, on `7e505b9` and `6489ac9`):

  | Target | `7e505b9` | `6489ac9` |
  |---|---|---|
  | Scanner p95 degradation < 5 % (`full`) | 3.2 % PASS | **27.2 % FAIL** |
  | Per profile `full` / `balanced` / `lean` | 3.2 / 10.9 / −1.3 % | 27.2 / 23.3 / 20.0 % |
  | Hand-over p95 < 1,000 µs | 23 µs PASS | 27 µs PASS |
  | Query p95 ≤ 2x idle | 1.21x PASS | 1.20x PASS |
  | Capture loss 0, publisher drops 0, scanner errors 0, backlog bounded | PASS | PASS |
  | Recovery exactly once | PASS | PASS |
  | Publisher metrics: reports at 1 s (15x production), slowest | 7, 1.1 ms | 8, 1.7 ms |

  **The scanner-degradation gate is not met reliably**, and it was not met before this change either: the two
  previous runs on this branch, **without** publisher metrics, failed it on every profile (`full` 42.8 % and
  26.9 %). Between runs of the same code it moves from 3 % to 27 % (per-run spread up to −77 % / +41 %), so a
  shared runner cannot decide it. Publisher metrics cost at most 1.7 ms every second in the benchmark (every 15 s in
  production) and caused no drop. **The gate is not relaxed:** it must pass on the staging host itself with
  `compare_isolation.py --enforce` (STAGING_CHECKLIST.md) before Stage B, and it is a Stage B blocker until then.
