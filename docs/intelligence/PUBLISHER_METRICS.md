# Research publisher observability (before Stage B)

**Status:** prepared on `intel/publisher-metrics` (base `feature/alpha-intelligence-v2`). It has not been
deployed.

**Before this change,** the hand-over latency and the drop counters existed only in the scanner's memory
(`Publisher.stats`, `handover_us`), and the only place that read them was the synthetic benchmark. Stage B needs
them from real traffic.

## Flow

1. **Scanner process: the Publisher.** It measures itself on every hand-over. Every `INTEL_PUBLISHER_METRICS_S`
   (15 s) it writes `metrics()` to Redis key `<prefix>:publisher:metrics`:
   - the TTL is three intervals, so a missing key means the producer stopped reporting;
   - the write never raises and never blocks the scanner.
2. **Research worker.** On every heartbeat (10 s) it:
   - reads the key and adds the key's age and the drop share since the last reading;
   - keeps it in its Redis heartbeat and status;
   - about once a minute, writes it to the research database as job `publisher:scanner`, next to its own
     `worker:research` row.
3. **Health gates.** The worker grades six new checks and records each FAIL as a `pipeline_alert` row, at most
   once per check per `INTEL_PIPELINE_ALERT_REPEAT_S` (600 s), with a log warning. These checks only alert:
   nothing is throttled because of them, and research never pauses the scanner.
4. **Dashboard.** Research → Pipeline health shows a "Hand-over pipeline (live traffic)" panel, read from
   `GET /api/research/pipeline` (admin with a second factor, like every research route) and refreshed every 15 s.
5. **Host watchdog** (`deploy/monitor/watchdog.py`, Telegram). It alerts when any of these happens:
   - the research worker's heartbeat is older than 5 min;
   - the publisher's row is older than 8 min;
   - a `pipeline_alert` row was written in the last 15 min.

   It stays silent where research is not deployed.

## Metrics

| Metric | Where measured | Shown as | Alert (warn / fail) |
|---|---|---|---|
| Hand-over latency p50 / p95 / p99 / max (µs) | `Publisher.submit` on every hand-over, last 2,000 | panel tile | p99 > 500 / 5,000 µs |
| Local queue depth / max, oldest message age (ms) | `Publisher.q` | panel tile | oldest > 2 / 15 s |
| Publish latency p50 / p95 / p99 (ms) | `Publisher.publish_one` | panel tile | — |
| Drops, by reason: local-queue overflow, stream-backlog overflow, publish failures, build errors | `Publisher.stats` | panel tile | drop share over the last minute > 1 % / 5 % |
| Publisher reporting | key age, then row age | panel tile, watchdog | > 60 / 180 s (missing counts as failing) |
| Stream backlog and oldest entry age | worker (`XLEN`, oldest id) | panel tile | existing `queue_depth` and `queue_oldest_age_s` gates |
| Sequence gaps | worker (`transport_gap` rows: epoch and sequence numbers) | panel tile (24 h) | > 1 / 5 per hour |
| Producer drops and dead letters | worker (`producer_dropped`, `dead_letter`) | panel tile (24 h) | (in `capture_gaps_1h`) |
| Research throttling | worker (`research_throttled`, plus the current reason) | panel tile | > 10 / 40 notes per hour |
| Worker heartbeat | Redis key, health file, database row | panel tile, watchdog | existing gate, watchdog at 5 min |

## Overhead

- **The scanner** adds one Redis `SET` every 15 s, which builds a dict and sorts at most 4,000 floats.
- **The hand-over path itself is unchanged:** a deque append plus a timestamp.

## Tests (`backend/tests/test_publisher_metrics.py`, 14)

- percentiles;
- measurements on real `submit` / `publish`;
- queue age;
- every drop reason counted separately;
- the Redis key and its TTL, and that the write never raises;
- the scanner starting the reporter;
- the worker reading the metrics and computing the drop share;
- health checks turning FAIL, with no throttling as a result;
- gaps and throttling counted;
- alerts recorded once per interval;
- database rows for the publisher and the worker;
- the `/pipeline` view: OK, missing, stale, off;
- the admin-only route;
- the watchdog's research checks.

## Migration and rollback

- **No schema change:** the existing `intel_job_checkpoints` and `intel_data_quality_events` tables are reused.
- **Redis ACL** (if `security/redis-acl` is merged first): the scanner, as the `worker` user, needs
  `~sirb:intel:*` for the streams anyway; the new key sits under the same prefix.
- **Rollback:** deploy the previous commit. The leftover rows are harmless, and the key expires by itself.
