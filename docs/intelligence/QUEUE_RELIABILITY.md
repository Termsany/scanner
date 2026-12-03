# Queue reliability (Phase 9)

The scanner hands research work to the research worker over Redis Streams (`app.intel.bus`). This document states
what is guaranteed, what is not, and which test proves each claim. EXPERIMENTAL research path; trading never reads
these streams.

## Guarantees

| Property | Guarantee | How | Test |
|---|---|---|---|
| Delivery | At least once | Consumer groups; a message is acked only after its database transaction commits | `test_crash_after_commit_before_ack_is_redelivered_and_applied_once` |
| Database effect | Exactly once | Every write is `insert_ignore` on a natural key (`tick_key`, `snapshot_key`, `event_key` …) | same, plus `test_duplicate_and_out_of_order_delivery_…` |
| Crash before commit | Nothing written; redelivered | The transaction rolls back; the entry stays pending | `test_crash_before_commit_leaves_nothing_and_redelivery_writes_once` |
| Dead consumer | Its pending entries are claimed by a live one | `XAUTOCLAIM` after `INTEL_BUS_CLAIM_IDLE_MS` (60 s) | `test_redis_bus_ack_recovery_claim_retry_dead_letter_and_bounds` (PG + Redis) |
| Database outage | **Never dead-letters a good message** (fixed in Phase 9) | Transient errors (connection, timeout, pool, invalidated connection, lock) are counted apart from delivery attempts, persisted per message in Redis (7-day TTL) so a worker restart does not forget them, and the consumer backs off 0.5 s → 30 s | `test_database_outage_never_dead_letters_good_messages_even_across_a_restart`, `test_outage_backs_off_instead_of_spinning` |
| Poison message | Dead-lettered after `INTEL_BUS_MAX_RETRIES` (5) non-transient failures | Bounded DLQ stream (`INTEL_BUS_DLQ_MAX` 1,000) | `test_bad_statement_is_not_transient_and_reaches_the_retry_limit` |
| Partial batch | Good messages acked, failing ones retried | Per-message handling | `test_partial_batch_failure_acks_the_good_messages_only` |
| Ordering | Not guaranteed; checkpoints only move forward | `max(seq)` checkpoint | `test_duplicate_and_out_of_order_delivery_…` |
| Backpressure | Bounded, never blocks the scanner | Scanner-side queue 64 messages, stream `MAXLEN` 2,000; above that the producer drops **and counts** (`publisher_drops`, `producer_dropped` data-quality row) | isolation bench (`publisher_drops`, `max_backlog`) |
| Trimmed while pending | **Reported as lost, never skipped silently** (fixed in Phase 9) | `XAUTOCLAIM` deleted IDs and nil entries are acked, counted (`lost_messages`) and written as a `transport_gap` data-quality row | `test_an_entry_trimmed_while_pending_…`, `test_redis_entry_trimmed_while_pending_…` (real Redis) |
| Redis restart (no persistence) | Group recreated; the loss is a recorded gap | `--save "" --appendonly no` in compose: Redis is a buffer, not a store | `test_redis_restart_recreates_the_group_and_reports_the_lost_entries_as_a_gap` |

## Not guaranteed (by design)

* **No delivery during a long outage beyond the stream bound.** If the worker is down long enough for 2,000
  messages per stream to accumulate, newer captures are dropped and counted. Research coverage has a gap; the gap
  is recorded. The scanner is never slowed to protect research.
* **Redis loss loses buffered messages.** Recorded as a gap; not recovered.
* **Order across streams.** Captures, taps and curve updates are independent.

## Defects found and fixed in Phase 9

1. A database outage counted as a delivery failure: after 5 retries a good message went to the dead-letter stream
   and was never written. Now transient failures do not count, survive a worker restart, and the consumer backs off.
2. An entry trimmed by `MAXLEN` while pending was skipped without a trace. Now it is counted and recorded as a gap.

## Operating it

* Status: `GET /api/research/health` → `workers["worker:research"].state.streams.<kind>` (`processed`, `failed`,
  `dead_lettered`, `recovered`, `transient_failures`, `lost_messages`, `gaps`), refreshed every 6th heartbeat.
* Dead letters: the bounded `sirb:intel:dlq` stream, each entry with its error
  (`redis-cli XRANGE sirb:intel:dlq - + COUNT 20`). There is no replay command yet (follow-up); re-publishing an
  entry is safe because every write is idempotent.
* Health gates throttle research when the backlog passes 1,500 (see OPERATIONAL_READINESS.md).
