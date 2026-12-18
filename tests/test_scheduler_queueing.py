"""Queueing/priority behaviour of DeadlineScheduler: trigger reserve + no dropped triggers."""
import asyncio
import time
from unittest.mock import MagicMock

from backend.services.priority_queue import PriorityQueueAdapter
from backend.services.scheduler import DeadlineScheduler


def _make_scheduler(capacity: int = 4, workers: int = 4) -> DeadlineScheduler:
    pool = MagicMock()
    pool.healthy_capacity.return_value = capacity
    sched = DeadlineScheduler(
        camera_manager=MagicMock(), frame_store=MagicMock(), vlm_pool=pool,
        prompt_manager=MagicMock(), result_store=MagicMock(), alert_engine=MagicMock(),
        max_concurrency=workers,
    )
    sched._running = True
    sched._workers = [object()] * workers  # only len() is used by the slot limit
    return sched


async def _start_queue(sched: DeadlineScheduler) -> None:
    sched._queue = PriorityQueueAdapter(redis_url=None)
    await sched._queue.start()


def test_heartbeat_limit_reserves_a_slot_against_healthy_capacity():
    assert _make_scheduler(capacity=4, workers=4)._heartbeat_slot_limit() == 3
    assert _make_scheduler(capacity=2, workers=4)._heartbeat_slot_limit() == 1  # one shard down
    assert _make_scheduler(capacity=1, workers=4)._heartbeat_slot_limit() == 1  # never starve fully
    assert _make_scheduler(capacity=0, workers=4)._heartbeat_slot_limit() == 3  # warmup: fall back to workers


def test_trigger_supersedes_queued_heartbeat_instead_of_being_dropped():
    async def run():
        s = _make_scheduler()
        await _start_queue(s)
        hb = {"cam": "A", "is_heartbeat": True, "tier": 4, "jid": s._next_seq()}
        s._hb["A"] = hb
        s._refresh_in_flight("A")
        await s._queue.put((2, hb["jid"], hb))

        await s.queue_incident({"cam": "A", "tier": 2, "trigger_time": 100.0})

        assert hb["jid"] in s._superseded and "A" not in s._hb
        assert s._inc["A"]["priority"] == 0
        # the next job a worker pops is the trigger (priority 0), not the heartbeat
        prio, _, job = await s._queue.get()
        assert prio == 0 and job["cam"] == "A" and not job.get("is_heartbeat")
    asyncio.run(run())


def test_queued_trigger_superseded_by_fresher_keeps_earliest_time_and_strongest_tier():
    async def run():
        s = _make_scheduler()
        await _start_queue(s)
        await s.queue_incident({"cam": "A", "tier": 3, "trigger_time": 100.0, "frames_b64": ["old"]})
        old_jid = s._inc["A"]["jid"]
        await s.queue_incident({"cam": "A", "tier": 2, "trigger_time": 105.0, "frames_b64": ["new"]})

        cur = s._inc["A"]
        assert old_jid in s._superseded
        assert cur["frames_b64"] == ["new"]
        assert cur["trigger_time"] == 100.0 and cur["tier"] == 2 and cur["priority"] == 0
    asyncio.run(run())


def test_trigger_during_running_incident_is_coalesced_then_promoted():
    async def run():
        s = _make_scheduler()
        await _start_queue(s)
        await s.queue_incident({"cam": "A", "tier": 2, "trigger_time": 100.0})
        running = s._inc["A"]
        s._running_jids.add(running["jid"])  # a worker picked it up

        await s.queue_incident({"cam": "A", "tier": 3, "trigger_time": 110.0, "frames_b64": ["x"]})
        await s.queue_incident({"cam": "A", "tier": 2, "trigger_time": 120.0, "frames_b64": ["y"]})
        assert s._queue.qsize() == 1                       # nothing extra queued while running
        assert s._pending_inc["A"]["trigger_time"] == 110.0  # earliest pending kept
        assert s._pending_inc["A"]["tier"] == 2

        await s._on_job_done(running)
        assert "A" not in s._pending_inc
        assert s._inc["A"]["frames_b64"] == ["y"] and s._inc["A"]["jid"] != running["jid"]
        assert s._queue.qsize() == 2                       # promoted trigger is now queued
    asyncio.run(run())


def test_trigger_while_heartbeat_running_runs_concurrently():
    async def run():
        s = _make_scheduler()
        await _start_queue(s)
        hb = {"cam": "A", "is_heartbeat": True, "tier": 4, "jid": s._next_seq()}
        s._hb["A"] = hb
        s._running_jids.add(hb["jid"])
        await s.queue_incident({"cam": "A", "tier": 2, "trigger_time": time.monotonic()})
        assert hb["jid"] not in s._superseded and "A" in s._hb  # running heartbeat untouched
        assert s._queue.qsize() == 1 and "A" in s._inc
    asyncio.run(run())


def test_worker_skips_superseded_jobs_and_clears_tracking():
    async def run():
        s = _make_scheduler()
        await _start_queue(s)
        ran = []

        async def fake_analyze(job):
            ran.append(job["jid"])
        s._analyze_job = fake_analyze

        await s.queue_incident({"cam": "A", "tier": 3, "trigger_time": 1.0})
        stale = s._inc["A"]["jid"]
        await s.queue_incident({"cam": "A", "tier": 2, "trigger_time": 2.0})
        fresh = s._inc["A"]["jid"]

        w = asyncio.create_task(s._worker(0))
        for _ in range(50):
            await asyncio.sleep(0.02)
            if "A" not in s._inc:
                break
        s._running = False
        await w

        assert ran == [fresh] and stale not in ran
        assert "A" not in s._inc and "A" not in s._in_flight and not s._running_jids
    asyncio.run(run())


# ── Frames of a stopped stream, and one follow-up chain per camera ───

def _checking_scheduler(monkeypatch, frame_age: float):
    """A scheduler whose camera "A" has frames `frame_age` seconds old, a model that answers HIGH, and no outside notifier."""
    from unittest.mock import AsyncMock
    from backend.services import scheduler as scheduler_module
    monkeypatch.setattr(scheduler_module, "service_request", MagicMock())     # never the real ticket sender in a test
    clips = MagicMock()
    clips.wants.return_value = False
    monkeypatch.setattr(scheduler_module, "clip_service", clips)             # and no real clips
    s = _make_scheduler()
    s.camera_manager.get_config.return_value = [{"name": "A"}]
    s.camera_manager.get_cam.return_value = {"name": "A"}
    s.frame_store.get_temporal_frames.side_effect = lambda *a, **k: [("frame", time.monotonic() - frame_age)]
    s.frame_store.encode_frames.return_value = ["b64"]
    s.frame_store.get_snapshot_b64.return_value = None
    s.frame_store.offset_labels.return_value = ["t 0.0s (Current)"]
    s.vlm_pool.analyze = AsyncMock(return_value={"severity": "HIGH", "safety": "DANGER", "observation": "x"})
    s.alert_engine.process = AsyncMock(return_value={"id": "EVT-1", "incident_id": "INC-1", "severity": "HIGH"})
    s.broadcast_fn = None
    return s


def test_routine_check_skips_a_camera_whose_frames_are_old_and_looks_again_soon(monkeypatch):
    async def run():
        s = _checking_scheduler(monkeypatch, frame_age=120.0)
        await s._analyze_job({"cam": "A", "is_heartbeat": True})
        s.vlm_pool.analyze.assert_not_called()
        s.alert_engine.process.assert_not_called()
        due_in = s.get_cam_heartbeat_interval("A") - (time.monotonic() - s._last_analyzed["A"])
        assert 0 < due_in <= s.PLACEHOLDER_RETRY_SEC + 1                      # eligible again in about 30 s

        fresh = _checking_scheduler(monkeypatch, frame_age=0.2)
        started = []

        async def chain(**kw):
            started.append(kw["cam_name"])

        fresh._schedule_followup = chain
        await fresh._analyze_job({"cam": "A", "is_heartbeat": True})
        await asyncio.sleep(0)
        fresh.vlm_pool.analyze.assert_awaited_once()
        assert started == ["A"]
    asyncio.run(run())


def test_followup_is_skipped_when_no_frame_came_since_the_previous_check(monkeypatch):
    async def run():
        s = _checking_scheduler(monkeypatch, frame_age=60.0)
        await _start_queue(s)
        await s._schedule_followup("A", "INC-1", "EVT-1", 0.0, cycle=1, delay_sec=0.01)
        s.frame_store.encode_frames.assert_not_called()
        assert s._queue.qsize() == 0
    asyncio.run(run())


def test_a_second_high_look_starts_no_second_chain_while_one_is_running(monkeypatch):
    async def run():
        s = _checking_scheduler(monkeypatch, frame_age=0.2)
        started = []

        async def chain(**kw):
            started.append(kw["cycle"])

        s._schedule_followup = chain
        trigger = {"cam": "A", "frames_b64": ["b64"], "thumbs_b64": [], "labels": []}
        await s._analyze_job(dict(trigger))
        await asyncio.sleep(0)
        assert started == [1]
        s._chain_until["A"] = time.monotonic() + 50          # what the running chain sets at each cycle
        await s._analyze_job(dict(trigger))
        await asyncio.sleep(0)
        assert started == [1]                                 # stored and alerted, but no second chain
        s._chain_until["A"] = time.monotonic() - 1           # the chain ended, or its marker ran out
        await s._analyze_job(dict(trigger))
        await asyncio.sleep(0)
        assert started == [1, 1]
    asyncio.run(run())


def test_chain_marker_is_set_by_a_followup_and_expires_by_itself(monkeypatch):
    async def run():
        s = _checking_scheduler(monkeypatch, frame_age=60.0)
        await _start_queue(s)
        await s._schedule_followup("A", "INC-1", "EVT-1", 0.0, cycle=1, delay_sec=0.01)
        left = s._chain_until["A"] - time.monotonic()
        assert 0 < left <= 0.01 + s.CHAIN_GRACE_SEC
    asyncio.run(run())


def test_followup_with_fresh_frames_is_queued(monkeypatch):
    async def run():
        s = _checking_scheduler(monkeypatch, frame_age=0.0)
        await _start_queue(s)
        await s._schedule_followup("A", "INC-1", "EVT-1", 0.0, cycle=1, delay_sec=0.05)
        assert s._queue.qsize() == 1
        _, _, job = await s._queue.get()
        assert job["is_followup"] and job["incident_id"] == "INC-1" and job["frames_b64"] == ["b64"]
    asyncio.run(run())


def test_chain_marker_is_cleared_when_the_chain_ends(monkeypatch):
    from unittest.mock import AsyncMock
    recheck = {"cam": "A", "is_followup": True, "frames_b64": ["b64"], "thumbs_b64": [], "labels": [],
               "incident_id": "INC-1", "parent_id": "EVT-1", "cycle": 1}

    async def run():
        s = _checking_scheduler(monkeypatch, frame_age=0.2)
        s.vlm_pool.analyze = AsyncMock(return_value={"severity": "LOW", "safety": "OK", "observation": "calm"})
        s._chain_until["A"] = time.monotonic() + 50
        await s._analyze_job(dict(recheck))                  # the scene resolved
        assert "A" not in s._chain_until

        s = _checking_scheduler(monkeypatch, frame_age=0.2)  # still HIGH, but only one re-check is configured
        s.persistent_followup = False
        s._chain_until["A"] = time.monotonic() + 50
        await s._analyze_job(dict(recheck))
        assert "A" not in s._chain_until

        s = _checking_scheduler(monkeypatch, frame_age=0.2)  # still HIGH at the last cycle
        s._chain_until["A"] = time.monotonic() + 50
        await s._analyze_job(dict(recheck, cycle=s.followup_max_cycles))
        assert "A" not in s._chain_until
    asyncio.run(run())
