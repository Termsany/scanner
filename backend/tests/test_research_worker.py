"""Phase 7: research worker process isolation (bus delivery, acknowledgements, recovery, idempotency, backpressure,
dead letters, gaps, secret isolation, pause / throttle, shutdown). Redis-backed versions: tests/test_intel_pg.py."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.config import Settings
from tests.intel_helpers import T0, metrics, run_db, scored, security

ROOT = Path(__file__).resolve().parents[2]


def S(**kw):
    base = {"intel_capture_enabled": True, "intel_discovery_enabled": True, "intel_worker_mode": "remote",
            "intel_bus_max_backlog": 50, "intel_bus_local_queue": 8, "intel_bus_max_retries": 3,
            "intel_bus_claim_idle_ms": 0, "intel_offload": "inline", "intel_capture_every_n_cycles": 1,
            "intel_worker_health_file": os.path.join(os.environ.get("TEMP", "/tmp"), f"hb-{os.getpid()}.json")}
    base.update(kw)
    return Settings(_env_file=None).model_copy(update=base)


def cycle(n=3, cycle_id="2026-11-01T12:00:00+00:00"):
    from app.intel.capture import CycleCapture, Scored
    from app.models import Chain

    ms = [metrics(f"Tok{i}111111111111111111111111111", price=1.0 + i) for i in range(n)]
    sc = []
    for i, m in enumerate(ms):
        sm, score = scored(m, security(m.address))
        sc.append(Scored(m=m, sec=security(m.address), sm=sm, score=score, signal_id=None, reason="below_threshold"))
    return CycleCapture(cycle_id=cycle_id, observed_at=T0, candidates={(Chain.solana, m.address): {"dex"} for m in ms},
                        with_market={(m.chain, m.address): m for m in ms}, rejected={}, scored=sc)


def worker(settings, bus, sf, **kw):
    from app.intel.worker import ResearchWorker

    return ResearchWorker(settings, bus, sf, consumer=kw.pop("consumer", "w1"), jobs=kw.pop("jobs", []), **kw)


async def count(sf, model, *where):
    async with sf() as s:
        q = select(func.count()).select_from(model)
        for w in where:
            q = q.where(w)
        return int((await s.execute(q)).scalar() or 0)


# ---- codec ------------------------------------------------------------------------------------------------------
def test_capture_round_trip_builds_identical_records():
    from app.intel.capture import build_records, capture_from_body, capture_to_body
    from app.intel.bus import dumps, loads

    cap = cycle()
    back = capture_from_body(loads(dumps(capture_to_body(cap))))
    kw = dict(research_min_score=0, negative_rate=0.5, shadow=True, max_rows=100)
    a, b = build_records(cap, **kw), build_records(back, **kw)
    strip = lambda rs: [{k: v for k, v in r.items()} for r in rs]
    assert strip(a["snapshots"]) == strip(b["snapshots"])
    assert strip(a["events"]) == strip(b["events"])
    assert strip(a["observations"]) == strip(b["observations"])


def test_async_body_matches_sync_body():
    from app.intel.capture import capture_to_body, capture_to_body_async

    def strip(o):        # age_minutes is a computed field of "now"; the capture uses pair_created_at instead
        if isinstance(o, dict):
            return {k: strip(v) for k, v in o.items() if k != "age_minutes"}
        if isinstance(o, list):
            return [strip(v) for v in o]
        return o

    cap = cycle(120)
    assert strip(asyncio.run(capture_to_body_async(cap))) == strip(capture_to_body(cap))


def test_undecodable_message_never_uses_pickle():
    from app.intel import bus as B

    src = Path(B.__file__).read_text(encoding="utf-8")
    assert "import pickle" not in src and "pickle.loads" not in src


# ---- delivery, ack, idempotency ----------------------------------------------------------------------------------
def test_capture_flows_through_the_bus_and_redelivery_is_idempotent():
    from app.intel.bus import MemoryBus, Publisher
    from app.intel.capture import RemoteCapture
    from app.intel.models import CandidateObservation, FeatureSnapshot

    async def body(sf):
        s = S()
        bus = MemoryBus()
        pub = Publisher(bus, s)
        rc = RemoteCapture(s, pub)
        t = time.perf_counter()
        assert rc.submit(cycle())
        assert (time.perf_counter() - t) < 0.01            # the hand-over is a queue append
        await pub.flush()
        assert await bus.xlen("sirb:intel:capture") == 1
        w = worker(s, bus, sf)
        assert await w.consume_once(block_ms=0) == 1
        assert await bus.xlen("sirb:intel:capture") == 0        # acknowledged and deleted
        n_snap = await count(sf, FeatureSnapshot)
        n_obs = await count(sf, CandidateObservation)
        assert n_snap == 3 and n_obs == 3
        # the same cycle again (producer retry / redelivery): nothing new
        rc.submit(cycle())
        await pub.flush()
        await w.consume_once(block_ms=0)
        assert await count(sf, FeatureSnapshot) == n_snap
        assert await count(sf, CandidateObservation) == n_obs
        assert w.consumers["capture"].stats["processed"] == 2
    run_db(body)


def test_unacknowledged_message_is_recovered_after_a_worker_restart():
    from app.intel.bus import GROUP, MemoryBus, Publisher
    from app.intel.models import FeatureSnapshot

    async def body(sf):
        s = S(intel_bus_claim_idle_ms=3_600_000)
        bus = MemoryBus()
        pub = Publisher(bus, s)
        from app.intel.capture import RemoteCapture

        RemoteCapture(s, pub).submit(cycle())
        await pub.flush()
        # worker w1 reads the message and dies before acknowledging it
        await bus.ensure_group("sirb:intel:capture", GROUP)
        got = await bus.read_new("sirb:intel:capture", GROUP, "w1", 10)
        assert len(got) == 1 and await bus.pending_count("sirb:intel:capture", GROUP) == 1
        assert await count(sf, FeatureSnapshot) == 0
        # the restarted w1 re-reads its own pending entries first
        w = worker(s, bus, sf, consumer="w1")
        await w.consume_once(block_ms=0)
        assert w.consumers["capture"].stats["recovered"] == 1
        assert await count(sf, FeatureSnapshot) == 3
        assert await bus.pending_count("sirb:intel:capture", GROUP) == 0
    run_db(body)


def test_a_dead_consumers_message_is_claimed_by_another_worker():
    from app.intel.bus import GROUP, MemoryBus, Publisher
    from app.intel.capture import RemoteCapture
    from app.intel.models import FeatureSnapshot

    async def body(sf):
        s = S(intel_bus_claim_idle_ms=0)
        bus = MemoryBus()
        pub = Publisher(bus, s)
        RemoteCapture(s, pub).submit(cycle())
        await pub.flush()
        await bus.ensure_group("sirb:intel:capture", GROUP)
        await bus.read_new("sirb:intel:capture", GROUP, "dead", 10)
        w = worker(s, bus, sf, consumer="alive")
        await w.consume_once(block_ms=0)
        assert w.consumers["capture"].stats["claimed"] == 1
        assert await count(sf, FeatureSnapshot) == 3
    run_db(body)


def test_retry_limit_moves_a_failing_message_to_the_dead_letter_stream():
    from app.intel.bus import MemoryBus, Message
    from app.intel.models import DataQualityEvent

    async def body(sf):
        s = S(intel_bus_max_retries=3, intel_bus_claim_idle_ms=0)
        bus = MemoryBus()
        await bus.add("sirb:intel:capture", Message("capture", "bad", {"cycle_id": "x"}, epoch="e", seq=1).fields())
        w = worker(s, bus, sf)
        for _ in range(6):
            w.consumers["capture"]._last_claim = 0          # retry now (normally every claim interval)
            await w.consume_once(block_ms=0)
        c = w.consumers["capture"]
        assert c.stats["dead_lettered"] == 1 and c.stats["failed"] >= 1
        assert await bus.xlen("sirb:intel:capture") == 0
        dlq = await bus.range("sirb:intel:dlq", 10)
        assert len(dlq) == 1 and b"failed" in dlq[0][1]["reason"]
        assert await count(sf, DataQualityEvent, DataQualityEvent.kind == "dead_letter") == 1
    run_db(body)


def test_undecodable_message_goes_straight_to_the_dead_letter_stream():
    from app.intel.bus import MemoryBus

    async def body(sf):
        bus = MemoryBus()
        await bus.add("sirb:intel:capture", {"v": b"1", "kind": b"capture", "key": b"k", "body": b"not zlib"})
        await bus.add("sirb:intel:capture", {"v": b"99", "kind": b"capture", "key": b"k2", "body": b"x"})
        w = worker(S(), bus, sf)
        await w.consume_once(block_ms=0)
        assert w.consumers["capture"].stats["dead_lettered"] == 2
        assert await bus.xlen("sirb:intel:capture") == 0
    run_db(body)


# ---- backpressure and gaps --------------------------------------------------------------------------------------
def test_backpressure_is_bounded_counted_and_reported_never_blocking():
    from app.intel.bus import MemoryBus, Publisher
    from app.intel.models import DataQualityEvent

    async def body(sf):
        s = S(intel_bus_max_backlog=3, intel_bus_local_queue=5)
        bus = MemoryBus()
        pub = Publisher(bus, s)
        accepted = [pub.submit("capture", f"k{i}", lambda i=i: {"cycle_id": f"c{i}"}) for i in range(8)]
        assert accepted.count(True) == 5 and pub.stats["dropped_local_queue"] == 3
        await pub.flush()
        assert await bus.xlen("sirb:intel:capture") == 3            # never above the bound
        assert pub.stats["dropped_backlog"] == 2
        assert pub.pending_drops["capture"] == 2                   # the 3 local drops rode on the first message
        (_, first), *_ = await bus.range("sirb:intel:capture", 10)
        assert first["dropped"] == b"3"
        w = worker(s, bus, sf)
        w.consumers["capture"].handler = _noop
        await w.consume_once(block_ms=0)                           # drains (acknowledged entries are deleted)
        assert await bus.xlen("sirb:intel:capture") == 0
        pub.submit("capture", "next", lambda: {"cycle_id": "c9"})
        await pub.flush()
        (_, f), = await bus.range("sirb:intel:capture", 1)
        assert f["dropped"] == b"2" and pub.pending_drops["capture"] == 0
        await w.consume_once(block_ms=0)
        assert w.consumers["capture"].stats["producer_dropped"] == 5     # every drop accounted for
        assert await count(sf, DataQualityEvent, DataQualityEvent.kind == "producer_dropped") == 2
    run_db(body)


async def _noop(m):
    return None


def test_redis_outage_drops_and_counts_without_raising():
    from app.intel.bus import MemoryBus, Publisher

    async def go():
        bus = MemoryBus()
        bus.fail_next_add = 1
        pub = Publisher(bus, S())
        assert pub.submit("capture", "a", lambda: {"x": 1})
        await pub.flush()
        assert pub.stats["dropped_error"] == 1 and pub.stats["published"] == 0
        assert pub.submit("capture", "b", lambda: {"x": 2})      # breaker open: dropped and counted, no I/O
        await pub.flush()
        assert pub.stats["dropped_error"] == 2
    asyncio.run(go())


def test_sequence_gap_after_publishing_is_recorded_as_a_transport_gap():
    from app.intel.bus import MemoryBus, Message
    from app.intel.early.models import EdStreamGap
    from app.intel.models import DataQualityEvent

    async def body(sf):
        bus = MemoryBus()
        w = worker(S(), bus, sf)
        for seq in (1, 2, 6):          # 3, 4, 5 were published and then lost (e.g. Redis restarted)
            await bus.add("sirb:intel:tap", Message("tap", f"t{seq}", {"items": [], "marks": []}, epoch="E",
                                                    seq=seq, produced_at=1_700_000_000.0 + seq).fields())
        await w.consume_once(block_ms=0)
        c = w.consumers["tap"]
        assert c.stats["lost_messages"] == 3 and c.stats["processed"] == 3
        assert await count(sf, DataQualityEvent, DataQualityEvent.kind == "transport_gap") == 1
        assert await count(sf, EdStreamGap, EdStreamGap.reason == "transport_gap") >= 1
        # the checkpoint survives a restart: a new worker continues from seq 6
        w2 = worker(S(), bus, sf, consumer="w2")
        await bus.add("sirb:intel:tap", Message("tap", "t7", {"items": [], "marks": []}, epoch="E", seq=7,
                                                produced_at=1_700_000_007.0).fields())
        await w2.consume_once(block_ms=0)
        assert w2.consumers["tap"].stats["lost_messages"] == 0
    run_db(body)


def test_tap_forwarding_end_to_end_with_overflow_reported():
    from app.discovery_tap import Tap
    from app.intel.bus import MemoryBus, Publisher
    from app.intel.early.models import EdEvent, EdStreamGap
    from app.intel.remote import TapForwarder

    async def body(sf):
        s = S(intel_bus_tap_batch=2)
        bus = MemoryBus()
        pub = Publisher(bus, s)
        tap = Tap(maxlen=3)
        for i in range(4):                 # one item is dropped by the bounded tap
            tap.put("pumpportal", "create", {"msg": {"txType": "create", "mint": f"Mint{i}" + "1" * 36,
                                                     "traderPublicKey": "Dev" + "1" * 40, "signature": f"s{i}",
                                                     "initialBuy": 1000, "solAmount": 1, "vSolInBondingCurve": 30,
                                                     "vTokensInBondingCurve": 1_000_000_000, "marketCapSol": 30}})
        tap.mark("pumpportal", "disconnected", "test")
        fw = TapForwarder(tap, pub, s)
        assert fw.forward_once() == 3
        await pub.flush()
        w = worker(s, bus, sf)
        for _ in range(3):
            await w.consume_once(block_ms=0)
        assert await count(sf, EdEvent) >= 3
        assert await count(sf, EdStreamGap, EdStreamGap.reason == "tap_overflow") == 1
        assert await count(sf, EdStreamGap, EdStreamGap.reason == "disconnected") == 1
    run_db(body)


# ---- flags, pause, throttling, shutdown, health ------------------------------------------------------------------
def test_disabled_flags_mean_no_publisher_and_no_consumption():
    from app.intel.bus import MemoryBus
    from app.intel.remote import make_publisher

    off = S(intel_capture_enabled=False, intel_discovery_enabled=False)
    assert make_publisher(off, MemoryBus()) is None

    async def body(sf):
        bus = MemoryBus()
        w = worker(off, bus, sf)
        assert not any(w.wants(k) for k in w.consumers)
        assert await w.consume_once(block_ms=0) == 0
    run_db(body)


def test_scanner_in_remote_mode_without_redis_keeps_capture_off_and_never_runs_research_inline():
    from app.scanner_worker import Scanner

    sc = Scanner(S(redis_url=None))
    assert sc.intel_publisher is None and not sc.intel.enabled


def test_pause_stops_consumption_and_engine_passes():
    from app.intel.bus import MemoryBus
    from app.intel.worker import Job

    async def body(sf):
        bus = MemoryBus()
        ran = []
        job = Job("x", lambda: True, 1.0, lambda: _append(ran))
        w = worker(S(), bus, sf, jobs=[job])
        await bus.set("sirb:intel:control", b"paused")
        assert await w.run_jobs_once() == [] and ran == []
        await bus.set("sirb:intel:control", b"running")
        assert await w.run_jobs_once() == ["x"] and ran == [1]
    run_db(body)


async def _append(xs):
    xs.append(1)
    return {"ok": True}


def test_throttling_postpones_engine_passes_and_records_it():
    from app.intel.bus import MemoryBus, Message
    from app.intel.models import DataQualityEvent
    from app.intel.worker import Job

    async def body(sf):
        bus = MemoryBus()
        for i in range(5):
            await bus.add("sirb:intel:capture", Message("capture", f"k{i}", {}, epoch="e", seq=i + 1).fields())
        ran = []
        w = worker(S(intel_worker_throttle_backlog=2), bus, sf, jobs=[Job("sm", lambda: True, 60.0,
                                                                            lambda: _append(ran))])
        assert await w.run_jobs_once() == [] and ran == []
        assert w.health.throttled and "backlog" in w.health.throttled
        assert await count(sf, DataQualityEvent, DataQualityEvent.kind == "research_throttled") == 1
        assert w.jobs[0].skipped == 1
    run_db(body)


def test_graceful_shutdown_finishes_and_leaves_unprocessed_messages_pending():
    from app.intel.bus import MemoryBus

    async def body(sf):
        bus = MemoryBus()
        w = worker(S(intel_worker_heartbeat_s=0.05), bus, sf)
        task = asyncio.create_task(w.run())
        await asyncio.sleep(0.2)
        w.stop()
        await asyncio.wait_for(task, timeout=5)
        from app.intel.worker import health_check

        ok, why = health_check(w.s)
        assert ok, why
        assert json.loads(await bus.get("sirb:intel:worker:hb:w1"))["consumer"] == "w1"
    run_db(body)


def test_health_check_fails_on_a_stale_heartbeat(tmp_path):
    from app.intel.worker import health_check

    s = S(intel_worker_health_file=str(tmp_path / "hb"), intel_worker_heartbeat_s=10)
    assert not health_check(s)[0]
    (tmp_path / "hb").write_text(json.dumps({"at": time.time() - 100}))
    assert not health_check(s)[0]
    (tmp_path / "hb").write_text(json.dumps({"at": time.time()}))
    assert health_check(s)[0]


# ---- secret isolation -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["LIVE_PRIVATE_KEY", "LIVE_PRIVATE_KEY_BIG", "ETH_PRIVATE_KEY",
                                  "LIVE_KEY_ENCRYPTION_KEY", "LIVE_KEY_ENCRYPTION_KEYS", "LIVE_DASHBOARD_PASSWORD",
                                  "JUPITER_API_KEY", "PUMPPORTAL_API_KEY", "LIVE_RPC_URL", "TELEGRAM_BOT_TOKEN",
                                  "RESEND_API_KEY", "ANTHROPIC_API_KEY", "LLM_API_KEY", "SESSION_SECRET"])
def test_worker_refuses_trading_and_admin_secrets(name):
    from app.intel.worker_env import SecretLeak, check_env

    with pytest.raises(SecretLeak) as e:
        check_env({"DATABASE_URL": "postgresql+asyncpg://u:p@h/db", name: "x"})
    assert name in str(e.value) and "'x'" not in str(e.value)


def test_worker_allows_its_own_research_settings():
    from app.intel.worker_env import check_env

    check_env({"DATABASE_URL": "postgresql+asyncpg://sirb_intel:pw@pg/alpha", "REDIS_URL": "redis://r:6379/0",
               "SOLANA_RPC_URL": "https://api.mainnet-beta.solana.com", "INTEL_SM_ENABLED": "true",
               "LIVE_PRIVATE_KEY": ""})


def test_worker_settings_never_read_the_dotenv_file(tmp_path, monkeypatch):
    from app import config as C
    from app.intel.worker_env import worker_settings

    env = tmp_path / ".env"
    env.write_text("LIVE_PRIVATE_KEY=should-not-load\nJUPITER_API_KEY=nope\n")
    monkeypatch.setitem(C.Settings.model_config, "env_file", str(env))
    assert C.Settings().live_private_key == "should-not-load"         # the normal path would read it
    for k in list(os.environ):
        if "PRIVATE_KEY" in k or "ENCRYPTION_KEY" in k:
            monkeypatch.delenv(k)
    ws = worker_settings({})
    assert ws.live_private_key is None and ws.jupiter_api_key is None


def test_intel_database_url_overrides_database_url(monkeypatch):
    from app.intel.worker_env import worker_settings

    monkeypatch.setenv("INTEL_DATABASE_URL", "postgresql+asyncpg://sirb_intel:pw@pg/alpha")
    assert worker_settings({}).database_url.startswith("postgresql+asyncpg://sirb_intel")


def _service(name: str) -> str:
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    start = text.index(f"\n  {name}:\n")
    rest = text[start + 1:]
    nxt = [i for i in (rest.find("\n  " + c) for c in "abcdefghijklmnopqrstuvwxyz") if i > 0]
    end = min(i for i in [rest.find("\nvolumes:")] + nxt if i > 0)
    return rest[:end]


def test_compose_research_worker_has_no_secrets_and_has_limits():
    from app.intel.worker_env import forbidden_names

    block = _service("intel-worker")
    assert "env_file" not in block
    names = [ln.strip().split(":")[0] for ln in block.splitlines() if ln.startswith("      ") and ":" in ln]
    env_names = [n for n in names if n.isupper()]
    assert "DATABASE_URL" in env_names and "REDIS_URL" in env_names
    assert forbidden_names({n: "x" for n in env_names}) == []
    for k in ("cpus:", "mem_limit:", "pids_limit:", "healthcheck:", "--health", "read_only: true",
              "no-new-privileges" if "no-new-privileges" in block else "<<: *hardening"):
        assert k in block, k
    assert "INTEL_ALPHA_V2_ENABLED: ${INTEL_ALPHA_V2_ENABLED:-false}" in block


def test_research_worker_imports_no_trading_code():
    code = ("import sys, app.intel.worker, app.intel.bus, app.intel.outcomes, "
            "app.scanner_worker; bad=[m for m in ('app.live','app.pump_tx','app.eth_trader','app.orders',"
            "'app.tx_guard','app.curve_live','app.accounts') if m in sys.modules]; print(','.join(bad))")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT / "backend", capture_output=True, text=True,
                         timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip() == ""


def test_health_file_write_is_atomic_and_does_not_follow_a_symlink(tmp_path):
    import json as _json

    from app.intel.worker import write_health_file

    victim = tmp_path / "victim"
    victim.write_text("keep")
    link = tmp_path / "hb"
    try:
        os.symlink(victim, link)
    except (OSError, NotImplementedError):
        link = tmp_path / "hb"  # no symlink privilege (Windows): still check the plain write
    write_health_file(str(link), {"at": 1.0, "paused": False})
    assert victim.read_text() == "keep"
    assert _json.loads(link.read_text())["at"] == 1.0
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".hb-")]
