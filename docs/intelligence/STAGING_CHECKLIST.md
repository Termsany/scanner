# Staging checklist: research worker and Alpha V2

Nothing here has been done in production. Every research flag is off by default. Run these steps in a staging
copy (its own database and Redis) before any flag is turned on in production, and record the results.

## 0. Preconditions

- [ ] The branch is reviewed and merged by the owner. This document does not authorise a deploy.
- [ ] A database backup exists. The migrations create only `intel_*` tables.
- [ ] `deploy/postgres/intel_role.sql` has been applied, and the worker connects as `sirb_intel`, not as the owner
      role.
- [ ] The `intel-worker` environment holds no trading secret. The worker refuses to start if one is present: check
      its log.

## 1. Worker alone (no engines)

- [ ] `docker compose up -d intel-worker`. The healthcheck turns healthy within 60 s.
- [ ] The research dashboard shows the worker heartbeat, stream backlog 0, no dead letters and no flag warnings.
- [ ] Pause from the dashboard: consumption stops and the backlog grows only to its bound. Resume: it drains.
- [ ] `docker kill` the worker mid-stream: after the restart, the pending messages are claimed and nothing is
      duplicated (`intel_job_checkpoints` has no gap row).

## 2. Scanner impact (the Phase 7 targets; do not relax them)

Measure for 24 h without research, then 24 h with capture and discovery on. Compare the following.

- [ ] `scanner_runs` cycle time p95: degradation below 5 %.
- [ ] Hand-over p95 below 1 ms: `publisher` metrics on the scanner status.
- [ ] Ordinary API query p95 at most 2× idle.
- [ ] Live-order latency: no change outside noise. Paper trading only in staging; never sign or send.
- [ ] `publisher.dropped_*` is 0, or explained.
- [ ] Event-loop lag p99 on the API process.

If a target fails, record the bottleneck. PERFORMANCE_OPTIMIZATION.md lists the candidates: a shared PostgreSQL,
and a shared CPU on a small VPS.

## 3. Engines, one at a time

- [ ] `INTEL_OUTCOMES_ENABLED`, then `INTEL_SM_ENABLED`, then `INTEL_EARLY_ENABLED`. Wait 24 h between them and
      watch the database step timings and the throttle rows.
- [ ] `INTEL_ALPHA_V2_ENABLED` last.
  - The Alpha V2 tab shows evaluations with the EXPERIMENTAL / SIMULATED labels and no flag warnings.
  - "Reproduce" on a few evaluations reports identical results.
  - Measure the evaluations per hour and the bytes per row (estimate: about 27 KB). Project 30 days of storage
    before leaving it on.

## 4. Security

- [ ] The `/api/research/alpha/*` endpoints return 401 when signed out and 403 for an admin without MFA.
- [ ] Bandit and pip-audit are clean in CI. The worker image runs read-only.

## 5. Sign-off

- [ ] Results recorded in TEST_REPORT.md with dates and the commit.
- [ ] The owner decides about production flags. Turning on Alpha V2 in production changes nothing in trading; it
      only collects shadow data.
