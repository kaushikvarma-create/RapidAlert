"""
Pins the ORDER of the side effects of one check: DeadlineScheduler._analyze_job (backend/services/scheduler.py).

What is pinned
    For a motion trigger, a routine check and a re-check: the sequence result_store.put -> clip name ->
    alert_engine.process (with clip_path) -> start_clip -> service_request.post -> storage.save ->
    follow-up decision -> broadcast, and which of them are left out in each case. A warm-up or error
    placeholder of the model pool is broadcast and nothing else: not stored, not alerted, not counted.

Which later step relies on it
    Step 30 (typed contracts, output bus) and step 34 (the pipeline moves to backend/pipeline/stage.py
    "in its fixed order"). The alert id must exist before the clip metadata, the ticket and the database
    row, and the clip window must be copied before the alert is awaited.

Golden
    There is no golden file: the expected sequences are the literal lists in this file, read from the
    source. To change one on purpose, edit the list here. Like a golden, an expected sequence may change
    only in a commit that carries the owner's sign-off.

    python3 -m pytest tests/characterisation/test_analyze_job_order.py -q -p no:cacheprovider

Everything outside the scheduler is a recording fake: no model, no camera, no database, no network.
"""
import asyncio
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.services import scheduler as scheduler_module  # noqa: E402
from backend.services.scheduler import DeadlineScheduler  # noqa: E402

CAM = "CAM_A"
CLIP_TASK = object()          # what the fake start_clip hands back; must reach service_request.post


class Snapshot:
    """Stands in for the task that copies the clip window out of the frame buffer."""

    def __init__(self, log):
        self.log = log

    def cancel(self):
        self.log.append("clip_snapshot.cancel")


class Rig:
    """A scheduler whose every collaborator writes one line to `log` when it is used."""

    def __init__(self, monkeypatch, reply, gives_alert=True, with_storage=True, frame_age=0.2, frames=("raw0", "raw1")):
        log = self.log = []
        self.alert_kwargs = None
        self.saved = None
        self.posted = None
        self.clip_meta = None
        self.broadcasts = []
        rig = self

        class Frames:
            def get_temporal_frames(self, cam, count, span_sec):
                log.append(f"frames.get_temporal(count={count}, span={span_sec})")
                now = time.monotonic()
                return [(frame, now - frame_age - (len(frames) - 1 - i)) for i, frame in enumerate(frames)]

            def encode_frames(self, raw, max_w, quality):
                log.append(f"frames.encode(max_w={max_w}, quality={quality})")
                return [f"jpg{max_w}-{i}" for i, _ in enumerate(raw)]

            def get_snapshot_b64(self, cam, max_w, quality):
                log.append(f"frames.snapshot(max_w={max_w})")
                return "SNAP"

            def offset_labels(self, mono_ts, zero_ts, tags, signed_zero=False):
                log.append(f"frames.labels(tags={tags})")
                return [f"label{i}" for i, _ in enumerate(mono_ts)]

        class Prompts:
            def get_prompt(self, **kw):
                log.append(f"prompt.get(followup={kw['is_followup']}, cycle={kw['cycle']})")
                return "PROMPT"

        class Pool:
            async def analyze(self, cam, frames_b64, prompt, labels=None, priority=0):
                log.append(f"model.analyze(frames={len(frames_b64)}, priority={priority})")
                return dict(reply)

        class Cameras:
            def get_cam(self, name):
                return {"name": CAM}                    # no checklist: the model's severity stands

            def get_config(self):
                return [{"name": CAM}]

        class Results:
            def put(self, cam, results, latency, thumbnails_b64=None, e2e_latency=None):
                log.append(f"result_store.put(severity={results[0]['severity']}, is_incident={results[0]['is_incident']})")

        class Alerts:
            async def process(self, **kw):
                log.append(f"alert.process(clip_path={kw['clip_path']})")
                rig.alert_kwargs = kw
                if not gives_alert:
                    return None
                return {"id": "EVT-9", "incident_id": kw["incident_id"] or "INC-9", "parent_id": kw["parent_id"],
                        "trigger_mode": "MODE-OF-THE-ALERT", "severity": kw["result"]["severity"],
                        "safety": kw["result"]["safety"], "observation": kw["result"].get("observation"),
                        "clip_path": kw["clip_path"]}

        class Storage:
            def save(self, result, **kw):
                log.append("storage.save(trigger_mode={trigger_mode}, event_id={event_id}, incident_id={incident_id}, "
                           "clip_path={clip_path})".format(**kw))
                rig.saved = (result, kw)

            def save_incident_frames(self, **kw):
                log.append(f"storage.save_incident_frames(event_id={kw['event_id']}, frames={len(kw['frames'])})")

        class Clips:
            def wants(self, severity):
                log.append(f"clip.wants({severity})")
                return severity in ("HIGH", "EXTREME", "MEDIUM")

            def schedule_snapshot(self, frame_store, cam, center_mono=None):
                log.append("clip.schedule_snapshot")
                return Snapshot(log)

            def clip_name(self, cam, center_wall, label=""):
                log.append(f"clip.clip_name({label})")
                return "CLIP.mp4"

            def url_for(self, name):
                log.append(f"clip.url_for({name})")
                return f"/clips/{name}"

            def start_clip(self, snapshot, name, meta=None):
                log.append(f"clip.start_clip({name}, event_id={meta['event_id']})")
                rig.clip_meta = meta
                return CLIP_TASK

        class Tickets:
            def post(self, alert, clip_task=None, frames=None):
                log.append(f"service_request.post(alert={alert['id']}, clip_task={'CLIP_TASK' if clip_task is CLIP_TASK else clip_task})")
                rig.posted = (alert, clip_task, frames)

        class Errors:
            def capture_exception(self, exc, **kw):
                log.append(f"error_tracker.capture_exception({type(exc).__name__}: {exc})")

            def capture_error(self, *a, **kw):
                log.append("error_tracker.capture_error")

        class Settings:
            def get(self):
                return SimpleNamespace(vlm_frame_width=640, vlm_frame_quality=80)

        monkeypatch.setattr(scheduler_module, "clip_service", Clips())
        monkeypatch.setattr(scheduler_module, "service_request", Tickets())
        monkeypatch.setattr(scheduler_module, "error_tracker", Errors())
        monkeypatch.setattr(scheduler_module, "config_manager", Settings())

        async def broadcast(message):
            self.broadcasts.append(message)
            extra = ""
            if message["type"] == "followup_status":
                extra = f", active={message['active']}, resolved={message.get('resolved')}"
            elif message["latency"] is None:
                extra = ", placeholder"
            log.append(f"broadcast({message['type']}{extra})")

        self.scheduler = s = DeadlineScheduler(
            camera_manager=Cameras(), frame_store=Frames(), vlm_pool=Pool(), prompt_manager=Prompts(),
            result_store=Results(), alert_engine=Alerts(), max_concurrency=4, broadcast_fn=broadcast,
            storage=Storage() if with_storage else None,
        )
        s._running = True

        def schedule_followup(**kw):                    # called when the decision is taken; the task runs later
            self.followup_kwargs = kw
            log.append(f"followup.schedule(cycle={kw['cycle']}, incident={kw['incident_id']}, parent={kw['parent_id']})")

            async def nothing():
                return None
            return nothing()

        s._schedule_followup = schedule_followup

    def run(self, job):
        async def go():
            await self.scheduler._analyze_job(job)
            await asyncio.sleep(0)                      # lets a follow-up task that was created finish
        asyncio.run(go())
        return self.log


def reply(severity, safety, **more):
    return dict({"severity": severity, "safety": safety, "observation": "seen", "ts": 1700000000.0}, **more)


def trigger_job(**more):
    now = time.monotonic()
    return dict({"cam": CAM, "frames_b64": ["f0", "f1"], "thumbs_b64": ["t0", "t1"], "labels": ["l0", "l1"],
                 "frame_timestamps": [1.0, 2.0], "clip_center_ts": now, "trigger_time": now, "drift": 0.07}, **more)


def followup_job(log, **more):
    return trigger_job(**dict({"is_followup": True, "incident_id": "INC-1", "parent_id": "EVT-1", "cycle": 2,
                               "thumbnail_b64": "HI-RES", "clip_snapshot": Snapshot(log)}, **more))


ROUTINE = {"cam": CAM, "is_heartbeat": True}

# What a routine check does before the model is asked (scheduler.py, the `else` branch at the top).
ROUTINE_FRAMES = [
    "frames.get_temporal(count=4, span=10.0)",
    "frames.encode(max_w=640, quality=80)",            # the frames for the model, at the configured size
    "frames.encode(max_w=480, quality=68)",            # the thumbnails
    "frames.snapshot(max_w=960)",
    "frames.labels(tags=[None, 'Current'])",
]


# ── The full order ───────────────────────────────────────────────────

def test_motion_trigger_that_is_high_runs_every_step_in_this_order(monkeypatch):
    rig = Rig(monkeypatch, reply("HIGH", "DANGER"))
    assert rig.run(trigger_job()) == [
        "frames.snapshot(max_w=960)",
        "prompt.get(followup=False, cycle=1)",
        "model.analyze(frames=2, priority=0)",
        "result_store.put(severity=HIGH, is_incident=True)",
        "clip.wants(HIGH)",
        "clip.schedule_snapshot",                       # the clip window is copied before the alert is awaited
        "clip.clip_name(HIGH)",
        "clip.url_for(CLIP.mp4)",
        "alert.process(clip_path=/clips/CLIP.mp4)",
        "clip.start_clip(CLIP.mp4, event_id=EVT-9)",    # needs the alert's id
        "service_request.post(alert=EVT-9, clip_task=CLIP_TASK)",
        "storage.save(trigger_mode=MODE-OF-THE-ALERT, event_id=EVT-9, incident_id=INC-9, clip_path=/clips/CLIP.mp4)",
        "storage.save_incident_frames(event_id=EVT-9, frames=2)",
        "followup.schedule(cycle=1, incident=INC-9, parent=EVT-9)",
        "broadcast(result_concurrent)",
    ]
    # what is handed over at each step
    assert rig.alert_kwargs["thumbnail_b64"] == "SNAP" and rig.alert_kwargs["thumbnails_b64"] == ["t0", "t1"]
    assert sorted(rig.alert_kwargs) == [
        "cam_name", "clip_path", "cycle", "delay_sec", "drift", "e2e_latency", "incident_id", "is_followup",
        "is_incident", "labels", "latency", "parent_id", "result", "thumbnail_b64", "thumbnails_b64"]
    assert rig.clip_meta == {"source": "rapidalert", "event_id": "EVT-9", "incident_id": "INC-9",
                             "trigger_mode": "MODE-OF-THE-ALERT", "severity": "HIGH", "safety": "DANGER",
                             "observation": "seen"}
    alert, clip_task, frames = rig.posted
    assert alert["id"] == "EVT-9" and clip_task is CLIP_TASK and frames == ["f0", "f1"]      # the model's frames
    stored, kw = rig.saved
    assert stored["cam"] == CAM and stored["model"] == scheduler_module.DEFAULT_VLM_MODEL
    assert stored["is_incident"] is True and stored["is_followup"] is False
    assert sorted(kw) == ["clip_path", "e2e_latency", "event_id", "incident_id", "labels", "latency", "parent_id",
                          "trigger_mode"]
    assert kw["labels"] == ["l0", "l1"]                 # the labels of the job's frames
    assert rig.followup_kwargs == {
        "cam_name": CAM, "incident_id": "INC-9", "parent_id": "EVT-9", "drift_score": 0.07, "cycle": 1,
        "prev_severity": "HIGH", "prev_observation": "seen", "delay_sec": rig.scheduler.followup_interval_sec}
    assert rig.scheduler._total_analyzed == 1 and len(rig.scheduler._latencies) == 1
    assert CAM in rig.scheduler._last_analyzed          # a real result counts as the camera's last look
    assert sorted(rig.broadcasts[-1]) == ["cam", "cycle", "drift", "e2e_latency", "is_followup", "is_incident",
                                          "labels", "latency", "results", "thumbnails_b64", "trigger_to_post", "type"]


def test_routine_check_that_is_low_stores_and_broadcasts_only(monkeypatch):
    rig = Rig(monkeypatch, reply("LOW", "OK"), gives_alert=False)
    assert rig.run(dict(ROUTINE)) == ROUTINE_FRAMES + [
        "prompt.get(followup=False, cycle=1)",
        "model.analyze(frames=2, priority=2)",
        "result_store.put(severity=LOW, is_incident=False)",
        "clip.wants(LOW)",
        "alert.process(clip_path=None)",
        "storage.save(trigger_mode=PERIODIC, event_id=INC-CAM_A-1700000000, incident_id=INC-CAM_A-1700000000, clip_path=None)",
        "storage.save_incident_frames(event_id=INC-CAM_A-1700000000, frames=2)",
        "broadcast(result_concurrent)",
    ]


def test_routine_check_that_turns_out_high_copies_its_clip_then_and_starts_a_chain(monkeypatch):
    rig = Rig(monkeypatch, reply("HIGH", "DANGER"))
    assert rig.run(dict(ROUTINE)) == ROUTINE_FRAMES + [
        "prompt.get(followup=False, cycle=1)",
        "model.analyze(frames=2, priority=2)",
        "result_store.put(severity=HIGH, is_incident=False)",
        "clip.wants(HIGH)",
        "clip.schedule_snapshot",
        "clip.clip_name(HIGH)",
        "clip.url_for(CLIP.mp4)",
        "alert.process(clip_path=/clips/CLIP.mp4)",
        "clip.start_clip(CLIP.mp4, event_id=EVT-9)",
        "service_request.post(alert=EVT-9, clip_task=CLIP_TASK)",
        "storage.save(trigger_mode=MODE-OF-THE-ALERT, event_id=EVT-9, incident_id=INC-9, clip_path=/clips/CLIP.mp4)",
        "storage.save_incident_frames(event_id=EVT-9, frames=2)",
        "followup.schedule(cycle=1, incident=INC-9, parent=EVT-9)",
        "broadcast(result_concurrent)",
    ]
    assert rig.posted[2] == ["jpg640-0", "jpg640-1"]            # the frames the model saw, not the thumbnails


def test_recheck_that_is_still_high_uses_the_snapshot_it_came_with_and_schedules_the_next(monkeypatch):
    rig = Rig(monkeypatch, reply("HIGH", "DANGER"))
    assert rig.run(followup_job(rig.log)) == [
        "prompt.get(followup=True, cycle=2)",            # no picture is fetched: the job brought its own
        "model.analyze(frames=2, priority=0)",
        "result_store.put(severity=HIGH, is_incident=True)",
        "clip.wants(HIGH)",
        "clip.clip_name(HIGH)",                          # no second snapshot
        "clip.url_for(CLIP.mp4)",
        "alert.process(clip_path=/clips/CLIP.mp4)",
        "clip.start_clip(CLIP.mp4, event_id=EVT-9)",
        "service_request.post(alert=EVT-9, clip_task=CLIP_TASK)",
        "storage.save(trigger_mode=MODE-OF-THE-ALERT, event_id=EVT-9, incident_id=INC-1, clip_path=/clips/CLIP.mp4)",
        "storage.save_incident_frames(event_id=EVT-9, frames=2)",
        "followup.schedule(cycle=3, incident=INC-1, parent=EVT-1)",
        "broadcast(result_concurrent)",
    ]
    assert rig.alert_kwargs["thumbnail_b64"] == "HI-RES" and rig.alert_kwargs["is_followup"] is True
    assert rig.followup_kwargs == {
        "cam_name": CAM, "incident_id": "INC-1", "parent_id": "EVT-1", "drift_score": 0.07, "cycle": 3,
        "prev_severity": "HIGH", "prev_observation": "seen", "delay_sec": rig.scheduler.followup_interval_sec}


def test_recheck_that_is_low_frees_its_snapshot_and_reports_the_scene_resolved_before_the_result(monkeypatch):
    rig = Rig(monkeypatch, reply("LOW", "OK"))
    rig.scheduler._chain_until[CAM] = time.monotonic() + 50
    assert rig.run(followup_job(rig.log)) == [
        "prompt.get(followup=True, cycle=2)",
        "model.analyze(frames=2, priority=0)",
        "result_store.put(severity=LOW, is_incident=True)",
        "clip.wants(LOW)",
        "clip_snapshot.cancel",
        "alert.process(clip_path=None)",
        "service_request.post(alert=EVT-9, clip_task=None)",     # every alert is handed over, also a LOW re-check
        "storage.save(trigger_mode=MODE-OF-THE-ALERT, event_id=EVT-9, incident_id=INC-1, clip_path=None)",
        "storage.save_incident_frames(event_id=EVT-9, frames=2)",
        "broadcast(followup_status, active=False, resolved=True)",
        "broadcast(result_concurrent)",
    ]
    assert CAM not in rig.scheduler._chain_until


def test_clip_that_was_named_is_dropped_when_no_alert_comes_back(monkeypatch):
    rig = Rig(monkeypatch, reply("MEDIUM", "WARNING"), gives_alert=False)
    assert rig.run(trigger_job()) == [
        "frames.snapshot(max_w=960)",
        "prompt.get(followup=False, cycle=1)",
        "model.analyze(frames=2, priority=0)",
        "result_store.put(severity=MEDIUM, is_incident=True)",
        "clip.wants(MEDIUM)",
        "clip.schedule_snapshot",
        "clip.clip_name(MEDIUM)",
        "clip.url_for(CLIP.mp4)",
        "alert.process(clip_path=/clips/CLIP.mp4)",
        "clip_snapshot.cancel",                          # no start_clip, no ticket
        "storage.save(trigger_mode=TRIGGER, event_id=INC-CAM_A-1700000000, incident_id=INC-CAM_A-1700000000, clip_path=None)",
        "storage.save_incident_frames(event_id=INC-CAM_A-1700000000, frames=2)",
        "broadcast(result_concurrent)",
    ]


def test_without_a_database_the_rest_of_the_order_is_unchanged(monkeypatch):
    rig = Rig(monkeypatch, reply("HIGH", "DANGER"), with_storage=False)
    log = rig.run(trigger_job())
    assert not [line for line in log if line.startswith("storage.")]
    assert log[-4:] == ["clip.start_clip(CLIP.mp4, event_id=EVT-9)", "service_request.post(alert=EVT-9, clip_task=CLIP_TASK)",
                        "followup.schedule(cycle=1, incident=INC-9, parent=EVT-9)", "broadcast(result_concurrent)"]


def test_a_database_error_is_reported_and_the_followup_and_broadcast_still_happen(monkeypatch):
    rig = Rig(monkeypatch, reply("HIGH", "DANGER"))

    def refuse(result, **kw):
        raise RuntimeError("database is locked")
    rig.scheduler.storage.save = refuse
    assert rig.run(trigger_job())[-4:] == [
        "service_request.post(alert=EVT-9, clip_task=CLIP_TASK)",
        "error_tracker.capture_exception(RuntimeError: database is locked)",
        "followup.schedule(cycle=1, incident=INC-9, parent=EVT-9)",
        "broadcast(result_concurrent)",
    ]


# ── What is stored under which id when the alert engine gives no alert ─

def test_today_a_recheck_without_an_alert_is_stored_as_TRIGGER_under_its_incident(monkeypatch):
    """As the code is today: `"TRIGGER" if is_incident else ("FOLLOWUP" if ...)`, and a re-check job is an
    incident job, so the FOLLOWUP word is never written by this fallback."""
    rig = Rig(monkeypatch, reply("LOW", "OK"), gives_alert=False)
    log = rig.run(followup_job(rig.log))
    assert "storage.save(trigger_mode=TRIGGER, event_id=INC-1, incident_id=INC-1, clip_path=None)" in log
    assert not [line for line in log if line.startswith("service_request.post")]
    assert rig.saved[1]["parent_id"] == "EVT-1"


# ── The follow-up decision ───────────────────────────────────────────

FOLLOWUP_DECISIONS = [
    # name, job kind, model reply, alert?, settings, chain already running?, what happens between the database and the result
    ("first HIGH look starts cycle 1", "trigger", ("HIGH", "DANGER"), True, {}, False,
     ["followup.schedule(cycle=1, incident=INC-9, parent=EVT-9)"]),
    ("EXTREME counts as elevated", "trigger", ("EXTREME", "DANGER"), True, {}, False,
     ["followup.schedule(cycle=1, incident=INC-9, parent=EVT-9)"]),
    ("HIGH look while a chain is running starts none", "trigger", ("HIGH", "DANGER"), True, {}, True, []),
    ("HIGH look without an alert starts none", "trigger", ("HIGH", "DANGER"), False, {}, False, []),
    ("MEDIUM look starts none", "trigger", ("MEDIUM", "WARNING"), True, {}, False, []),
    ("LOW look starts none", "trigger", ("LOW", "OK"), True, {}, False, []),
    ("re-check still HIGH schedules the next cycle", "followup", ("HIGH", "DANGER"), True, {}, True,
     ["followup.schedule(cycle=3, incident=INC-1, parent=EVT-1)"]),
    ("re-check still HIGH without an alert schedules the next cycle too", "followup", ("HIGH", "DANGER"), False, {}, True,
     ["followup.schedule(cycle=3, incident=INC-1, parent=EVT-1)"]),
    ("re-check MEDIUM ends the chain as resolved", "followup", ("MEDIUM", "WARNING"), True, {}, True,
     ["broadcast(followup_status, active=False, resolved=True)"]),
    ("re-check HIGH at the last cycle ends the chain unresolved", "followup", ("HIGH", "DANGER"), True,
     {"followup_max_cycles": 2}, True, ["broadcast(followup_status, active=False, resolved=False)"]),
    ("one re-check only: HIGH ends the chain silently", "followup", ("HIGH", "DANGER"), True,
     {"persistent_followup": False}, True, []),
]


@pytest.mark.parametrize("name,kind,model,gives_alert,settings,chain_running,expected", FOLLOWUP_DECISIONS,
                         ids=[row[0] for row in FOLLOWUP_DECISIONS])
def test_followup_decision_comes_after_the_database_and_before_the_result(monkeypatch, name, kind, model, gives_alert,
                                                                         settings, chain_running, expected):
    rig = Rig(monkeypatch, reply(*model), gives_alert=gives_alert)
    for key, value in settings.items():
        setattr(rig.scheduler, key, value)
    if chain_running:
        rig.scheduler._chain_until[CAM] = time.monotonic() + 50
    log = rig.run(followup_job(rig.log) if kind == "followup" else trigger_job())
    after_database = log[max(i for i, line in enumerate(log) if line.startswith("storage.")) + 1:]
    assert after_database == expected + ["broadcast(result_concurrent)"]
    schedules = bool(expected) and expected[0].startswith("followup.schedule")
    if kind == "trigger":
        assert (CAM in rig.scheduler._chain_until) == (schedules or chain_running)
    else:
        assert (CAM in rig.scheduler._chain_until) == schedules      # every end of a chain clears its marker


# ── Placeholders and skipped checks: nothing is stored ───────────────

@pytest.mark.parametrize("placeholder", [
    {"verdict": "WARMUP", "severity": "LOW", "safety": "OK", "observation": "models are loading"},
    {"error": "VLM unavailable", "severity": "LOW", "safety": "UNKNOWN"},
], ids=["warm-up", "error"])
def test_placeholder_of_the_model_pool_is_broadcast_and_nothing_else(monkeypatch, placeholder):
    rig = Rig(monkeypatch, placeholder)
    assert rig.run(dict(ROUTINE)) == ROUTINE_FRAMES + [
        "prompt.get(followup=False, cycle=1)",
        "model.analyze(frames=2, priority=2)",
        "broadcast(result_concurrent, placeholder)",
    ]
    s = rig.scheduler
    assert s._total_analyzed == 0 and s._latencies == []
    message = rig.broadcasts[0]
    assert message["results"] == [placeholder] and message["is_incident"] is False and message["is_followup"] is False
    assert (message["latency"], message["e2e_latency"], message["trigger_to_post"]) == (None, None, None)
    # the camera is looked at again in about PLACEHOLDER_RETRY_SEC, not after a full interval
    due_in = s.get_cam_heartbeat_interval(CAM) - (time.monotonic() - s._last_analyzed[CAM])
    assert 0 < due_in <= s.PLACEHOLDER_RETRY_SEC + 1

    rig = Rig(monkeypatch, placeholder)                 # the same for a motion trigger
    assert rig.run(trigger_job()) == [
        "frames.snapshot(max_w=960)",
        "prompt.get(followup=False, cycle=1)",
        "model.analyze(frames=2, priority=0)",
        "broadcast(result_concurrent, placeholder)",
    ]
    assert rig.broadcasts[0]["is_incident"] is False    # shown as a routine state, although a trigger asked


def test_today_a_placeholder_leaves_the_clip_snapshot_of_its_job_uncancelled(monkeypatch):
    """As the code is today: the early return comes before the line that cancels an unused snapshot."""
    rig = Rig(monkeypatch, {"error": "VLM unavailable"})
    log = rig.run(followup_job(rig.log))
    assert "clip_snapshot.cancel" not in log and log[-1] == "broadcast(result_concurrent, placeholder)"


def test_routine_check_of_a_stopped_stream_asks_nothing(monkeypatch):
    rig = Rig(monkeypatch, reply("HIGH", "DANGER"), frame_age=DeadlineScheduler.STALE_FRAME_SEC + 5)
    assert rig.run(dict(ROUTINE)) == ["frames.get_temporal(count=4, span=10.0)"]
    assert rig.scheduler._total_analyzed == 0 and CAM in rig.scheduler._last_analyzed


def test_routine_check_without_frames_asks_nothing(monkeypatch):
    rig = Rig(monkeypatch, reply("HIGH", "DANGER"), frames=())
    assert rig.run(dict(ROUTINE)) == [
        "frames.get_temporal(count=4, span=10.0)",
        "frames.encode(max_w=640, quality=80)",
        "frames.encode(max_w=480, quality=68)",
        "frames.snapshot(max_w=960)",
    ]
    assert CAM not in rig.scheduler._last_analyzed
