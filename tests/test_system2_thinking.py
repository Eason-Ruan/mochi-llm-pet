"""Read-only sidebar replay from independent admission, model and UI records."""

from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace

from deskpet.mocks.clock import FakeClock
from deskpet.observation_v2.context import ObservationContextReader, RealtimeHead
from deskpet.observation_v2.pipeline import ObservationStore
from deskpet.observation_v2.routes import BAILIAN_BASE_URL, BAILIAN_OBSERVATION_MODEL, VISION, CloudRoute
from deskpet.observation_v2.state import Observation
from deskpet.observation_v2.vision import MultimodalScreenObservation
from deskpet.settings import Settings, SettingsStore
from deskpet.system2 import proposals
from deskpet.system2.admission import AdmissionStore, timestamp
from deskpet.system2.jev_shadow import JevShadow
from deskpet.system2.thinking import ThinkingReader, ThinkingTrace


def _reader(path, clock, settings, trace, observation=None, *, lock=lambda: False, sleep=None):
    return ThinkingReader(path, clock=clock, settings=settings, observation_reader=observation,
                          lock_probe=lock, trace=trace, sleeping=sleep)


def test_replay_distinguishes_wake_bound_observation_tool_retry_paint_and_finish(tmp_path):
    start = datetime(2026, 12, 1, 3, 51, 56, tzinfo=UTC)
    clock = FakeClock(start)
    path = tmp_path / "business.db"
    settings = SettingsStore(path)
    trace = ThinkingTrace(clock)
    marker = ["producer-1", 0, False]
    locked = False
    observation = SimpleNamespace(
        read_privacy_marker=lambda: tuple(marker),
        read_realtime_head=lambda *_, **__: RealtimeHead(
            Observation("work", "working", "Private document title", (), start + timedelta(seconds=15), None, 2),
            "fresh", 2, "producer-1",
        ),
    )
    reader = _reader(path, clock, settings, trace, observation, lock=lambda: locked)
    store = AdmissionStore(path, "default")
    clock.advance(4)
    claimed_at = clock.wall_now()
    event = {"kind": "background", "trigger_ids": ["focus"], "trigger_reasons": ["focus_suggestion"],
             "kinds": ["recheck"], "wakes": [{"event_id": "focus", "at": timestamp(claimed_at), "kind": "recheck"}]}
    with store.write() as db:
        store._insert(db, "run", "background", event, None, claimed_at, claimed_at + timedelta(seconds=45), "test")
        proposals.create_tables(db)
        db.execute("CREATE TABLE system2_command_receipts (user_scope, command_id, result)")
        db.execute("""CREATE TABLE system2_contacts
            (user_scope, delivery_id, at, response, response_at, exposure)""")
        # Another account's data must not enter this projection.
        db.execute("""INSERT INTO s2_admissions (admission_id,user_scope,source,event,fingerprint,created_at,expires_at,state)
            SELECT 'other-run','other',source,event,fingerprint,created_at,expires_at,state FROM s2_admissions""")
    admission = store.claim(claimed_at)
    clock.advance(0.25)  # The mailbox delivers after the producer's recorded time.
    trace.record("run", "claimed", source="background", reasons=["focus_suggestion", "SECRET"],
                 event_wall_at=claimed_at, event_monotonic_s=4.0)
    trace.record("run", "observation_bound", initial_observation={
        "observed_at": start, "activity_kind": "work", "state": "available", "producer_generation": "producer-1",
        "cursor": 1, "policy_generation": 0, "lock_epoch": 0, "summary": "SECRET",
    })
    trace.record("run", "model_requested", step=1, prompt="SECRET")
    clock.advance(8.75)
    trace.record("run", "tool_finished", tool="context.read", step=1, call_key="first", status="rejected",
                 error_code="INVALID_ARGUMENT")
    clock.advance(4)
    trace.record("run", "model_requested", step=2)
    trace.record("run", "tool_finished", tool="context.read", step=2, call_key="retry", status="applied",
                 observation_read="current_and_history")
    trace.record("run", "tool_finished", tool="context.read", step=1, call_key="late", status="failed")
    clock.advance(8)
    trace.record("run", "tool_finished", tool="proposal.offer", step=2, call_key="offer", status="pending",
                 outcome="pending_display")
    at = clock.wall_now()
    proposal = proposals.Proposal(id="proposal", version=1, subject_refs=(), expected_versions={},
                                  function="phase.start", args={"planned_duration_s": 840}, origin_trigger="focus",
                                  created_at=at, valid_until=at + timedelta(minutes=5), display_text="SECRET")
    result = {"action": "proposal.offer", "delivery_id": "delivery", "status": "pending", "actual_version": 1,
              "outcome": "pending_display", "display_text": "SECRET"}
    with store.write() as db:
        proposals.save(db, "default", proposal, key="test")
        proposals.enqueue(db, "default", proposal, delivery_id="delivery", opportunity_id="",
                          context_revision=2, valid_until=proposal.valid_until,
                          observation_cursor=2, observation_generation="producer-1")
        db.execute("""INSERT INTO s2_calls (command_id,admission_id,step_id,native_call_id,function,fingerprint)
            VALUES ('offer','run','step','native','proposal.offer','test')""")
        db.execute("INSERT INTO system2_command_receipts VALUES ('default','offer',?)", (json.dumps(result),))

    pending = reader.snapshot()
    run, = pending["runs"]
    assert run["presentation"]["status"] == "pending_display"
    assert run["presentation"]["shown_at"] is None
    assert (run["events"][-1]["status"], run["events"][-1]["outcome"]) == ("pending", "pending_display")
    reading = next(event for event in run["events"] if event.get("observation_read"))
    assert (reading["observation_read"], reading["elapsed_ms"]) == ("current_and_history", 13_000)
    assert run["initial_observation"]["observed_at"] == timestamp(start)
    assert pending["observation"]["observed_at"] == timestamp(start + timedelta(seconds=15))
    assert run["started_at"] == timestamp(claimed_at)
    assert run["jev"]["status"] == "not_applicable"
    assert [(event["tool"], event["status"]) for event in run["events"] if event["stage"] == "tool_finished"] == [
        ("context.read", "rejected"), ("context.read", "applied"), ("proposal.offer", "pending"),
    ]
    assert "SECRET" not in json.dumps(pending)

    clock.advance(0.168)
    painted_at = clock.wall_now()
    with store.write() as db:
        proposals.set_delivery(db, "default", "delivery", "displayed", painted_at=painted_at)
        # Contact time can predate a confirmed paint after an unknown exposure.
        db.execute("INSERT INTO system2_contacts VALUES ('default','delivery',?,NULL,NULL,'painted')",
                   (timestamp(at),))
    shown, = reader.snapshot()["runs"]
    assert shown["presentation"]["status"] == "shown"
    assert shown["presentation"]["shown_at"] == timestamp(painted_at)
    assert shown["ended_at"] is None

    clock.advance(3.832)
    reviewed_at = clock.wall_now()
    trace.record("run", "model_reviewed")
    clock.advance(0.1)
    finished_at = clock.wall_now()
    store.finish(admission, {"as_of": timestamp(claimed_at), "finished_at": timestamp(finished_at),
                             "action": "proposal.offer", "action_results": [result]},
                 None, None, "test", expected_state="running", model_reviewed_at=reviewed_at)
    complete, = reader.snapshot()["runs"]
    assert complete["stage"] == "finished"
    assert complete["model_reviewed_at"] == timestamp(reviewed_at)
    assert complete["ended_at"] == timestamp(finished_at)
    assert complete["presentation"]["shown_at"] < timestamp(reviewed_at)

    clock.advance(1)
    accepted_at = timestamp(clock.wall_now())
    with store.write() as db:
        proposals.save(db, "default", proposal.model_copy(update={"state": "accepted", "version": 2}),
                       resolution={"status": "applied", "resolved_function": "phase.start"})
        db.execute("UPDATE system2_contacts SET response='accepted',response_at=?", (accepted_at,))
    presentation = reader.snapshot()["runs"][0]["presentation"]
    assert presentation["timer_started"] is True
    assert presentation["response_at"] == accepted_at

    locked = True
    private = reader.snapshot()
    assert private["desktop_status"] == "locked"
    assert private["privacy_token"] != pending["privacy_token"]
    assert private["observation"]["summary"] is None
    assert private["runs"][0]["initial_observation_status"] == "withheld"
    locked = False
    marker[1] += 1
    assert reader.snapshot()["runs"][0]["initial_observation_status"] == "withheld"


def test_terminal_failure_keeps_the_committed_effect_and_marks_empty_replies(tmp_path):
    path = tmp_path / "business.db"
    clock = FakeClock()
    at = clock.wall_now()
    settings = SettingsStore(path)
    store = AdmissionStore(path, "default")
    reader = _reader(path, clock, settings, ThinkingTrace(clock))
    ids = {}
    for event_id, decision, response in (
        ("write", {"action": "phase.start", "run_outcome": "failed", "failure": "scope_changed",
                   "action_results": [{"action": "phase.start", "outcome": "committed"}]}, None),
        ("empty", {"action": "reply", "run_outcome": "failed"}, {"status": "failed", "text": "PRIVATE"}),
        ("legacy", {"action": "reply"}, {"status": "failed", "text": "PRIVATE"}),
    ):
        event = {"trigger_ids": [event_id], "trigger_reasons": ["user_message"]}
        ids[event_id] = store.submit(event, {"message_id": event_id}, at, timedelta(seconds=45))
        admission = store.claim(at)
        store.finish(admission, {"as_of": timestamp(at), **decision}, response, None, "test",
                     expected_state="running")
    runs = {item["id"]: item for item in reader.snapshot()["runs"]}
    write = runs[ids["write"]]
    assert (write["outcome"], write["effect_outcome"], write["reason_code"]) == ("failed", "committed", "scope_changed")
    assert runs[ids["empty"]]["outcome"] == runs[ids["legacy"]]["outcome"] == "failed"
    assert "PRIVATE" not in json.dumps(runs)


def test_requeued_presentation_is_attributed_to_the_exact_delivery_generation(tmp_path):
    path = tmp_path / "business.db"
    clock = FakeClock()
    at = clock.wall_now()
    settings = SettingsStore(path)
    store = AdmissionStore(path, "default")
    proposal = proposals.Proposal(id="proposal", version=1, subject_refs=(), expected_versions={},
                                  function="phase.start", args={}, origin_trigger="old-trigger",
                                  created_at=at, valid_until=at + timedelta(minutes=5), display_text="PRIVATE")
    delivery = dict(delivery_id="same-delivery", opportunity_id="", context_revision=1,
                    valid_until=proposal.valid_until, observation_cursor=1, observation_generation="producer")
    with store.write() as db:
        proposals.create_tables(db)
        proposals.save(db, "default", proposal, key="test")
        proposals.enqueue(db, "default", proposal, **delivery)
        proposals.set_delivery(db, "default", delivery["delivery_id"], "revoked")
        proposals.enqueue(db, "default", proposal, **delivery)
        proposals.set_delivery(db, "default", delivery["delivery_id"], "displayed")
        db.execute("CREATE TABLE system2_command_receipts (user_scope, command_id, result)")
        for run_id, generation, queued in (("old", 1, True), ("new", 2, True), ("existing", 2, False)):
            event = {"kind": "background", "trigger_ids": [f"{run_id}-trigger"], "trigger_reasons": ["focus_suggestion"]}
            store._insert(db, run_id, "background", event, None, at, at + timedelta(seconds=45), "test")
            db.execute("""INSERT INTO s2_calls (command_id,admission_id,step_id,native_call_id,function,fingerprint)
                VALUES (?,?,?,?,'proposal.offer','test')""", (run_id, run_id, run_id, run_id))
            db.execute("INSERT INTO system2_command_receipts VALUES ('default',?,?)", (run_id, json.dumps({
                "status": "pending", "delivery_id": delivery["delivery_id"], "actual_version": 1,
                "outcome": "pending_display", "presentation_generation": generation, "presentation_queued": queued,
            })))
    reader = _reader(path, clock, settings, ThinkingTrace(clock))
    runs = {item["id"]: item for item in reader.snapshot()["runs"]}
    assert runs["old"]["presentation"] is None
    assert runs["new"]["presentation"]["status"] == "shown"
    assert runs["new"]["presentation"]["shown_at"] is None
    assert runs["existing"]["presentation"] is None


def test_shadow_defer_does_not_skip_run_and_legacy_completion_is_a_separate_point(tmp_path):
    path = tmp_path / "business.db"
    clock = FakeClock()
    at = clock.wall_now()
    settings = SettingsStore(path)
    store = AdmissionStore(path, "default")
    event = {"kind": "background", "trigger_ids": ["tick-id"], "trigger_reasons": ["tick"], "kinds": ["tick"],
             "wakes": [{"event_id": "tick-id", "kind": "tick", "reason": "tick", "at": timestamp(at)}]}
    with store.write() as db:
        store._insert(db, "tick", "background", event, None, at, at + timedelta(seconds=45), "test")
        JevShadow._create_table(db)
        db.execute("INSERT INTO s2_jev_shadow_records VALUES ('default','tick',?)", (json.dumps({
            "status": "ok", "model_choice": "defer", "host_choice": "wake_system2", "host_reason": "low_confidence",
            "confidence": 0.66, "latency_ms": 618, "sent_at": timestamp(at),
        }),))
    admission = store.claim(at)
    clock.advance(16)
    reviewed_at = clock.wall_now()
    store.finish(admission, {"as_of": timestamp(at), "action": "decision.recheck", "reason_code": "working",
                             "next_check_at": timestamp(at + timedelta(seconds=82)),
                             "action_results": [{"action": "decision.recheck", "outcome": "deferred"}]},
                 None, None, "test", expected_state="running", model_reviewed_at=reviewed_at)
    reader = _reader(path, clock, settings, ThinkingTrace(clock))
    run, = reader.snapshot()["runs"]
    assert (run["stage"], run["outcome"], run["ended_at"]) == ("finished", "deferred", None)
    assert run["model_reviewed_at"] == timestamp(reviewed_at)
    assert run["next_check_at"] == timestamp(at + timedelta(seconds=82))
    assert (run["jev"]["mode"], run["jev"]["model_choice"], run["jev"]["confidence"]) == ("shadow", "defer", 0.66)
    assert run["jev"]["host_choice"] == "wake_system2"
    clock.advance(301)
    assert reader.snapshot()["runs"] == []


def test_opted_in_summary_matches_active_visual_and_is_scrubbed_on_policy_change(tmp_path):
    clock = FakeClock()
    at = clock.wall_now()
    path = tmp_path / "business.db"
    observation_path = tmp_path / "observation.db"
    settings = SettingsStore(path, initial_settings=Settings(
        observation_screenshots=True, observation_screen_scope="all_displays_unfiltered",
    ))
    routes = settings.routes
    route = CloudRoute("openai_compatible", BAILIAN_BASE_URL, BAILIAN_OBSERVATION_MODEL, "Vision", "test")
    configured = routes.configure(VISION, route)
    allowed = routes.set_permission(VISION, True, expected=configured)
    verified = routes.record_result(allowed, probe=True)
    sentence = "Reviewing a workspace configuration.\nContact editor@example.com."
    with ObservationStore(observation_path, live=True, boot_id="test-boot") as observation:
        observation.begin_live_run(at, monotonic_s=0, policy_generation=0)
        with observation.connection:
            observation.connection.execute("""
                INSERT INTO activities (activity_id,started_at,ended_at,duration_s,app_name,screen_locked,capture_status)
                VALUES (1,?,?,0,'Editor',0,'captured')
            """, (timestamp(at), timestamp(at)))
        def publish(capture, scope, revision):
            now, mono = clock.wall_now(), clock.monotonic_now()
            with observation.connection:
                observation._record_live_sample(now, mono)
            observation.save_screen(MultimodalScreenObservation(
                capture, 1, now, "ready", "vision", "ide", screen_summary=sentence,
                activity_kind="work", unfiltered_desktop=True,
            ), processed_at=now, vision_scope=scope)
            observation.save_observation(Observation("work", "working", "Other text", (), now, None, revision, capture),
                                         published_at=now, monotonic_s=mono)

        publish("legacy", None, 1)
        reader = _reader(path, clock, settings, ThinkingTrace(clock),
                         ObservationContextReader(observation_path, boot_id="test-boot"))
        assert "Reviewing" not in reader.snapshot()["observation"]["summary"]

        clock.advance(1)
        publish("capture", verified, 2)
        active = reader.snapshot()
        assert active["observation"]["status"] == "fresh"
        assert active["observation"]["summary"] == "Reviewing a workspace configuration. Contact [邮箱]."
        revoked = routes.set_permission(VISION, False, expected=verified)
        after_revoke = reader.snapshot()
        assert "Reviewing" not in after_revoke["observation"]["summary"]
        assert after_revoke["privacy_token"] != active["privacy_token"]
        granted = routes.set_permission(VISION, True, expected=revoked)
        restarted = _reader(path, clock, settings, ThinkingTrace(clock),
                            ObservationContextReader(observation_path, boot_id="test-boot"))
        assert "Reviewing" not in restarted.snapshot()["observation"]["summary"]

        clock.advance(1)
        publish("authorized-again", granted, 3)
        assert "Reviewing" in restarted.snapshot()["observation"]["summary"]
        with observation.connection:
            observation.connection.execute("UPDATE activities SET document_name='workspace configuration'")
        scrubbed = reader.snapshot()
        assert "workspace configuration" not in (scrubbed["observation"]["summary"] or "")
        with observation.connection:
            observation.connection.execute("UPDATE activities SET document_name=NULL")
        replacement = CloudRoute(route.provider_kind, route.base_url, route.model, route.display_name, "new-test")
        replaced = routes.configure(VISION, replacement, expected=granted)
        reverified = routes.set_permission(VISION, True, expected=replaced)
        routes.record_result(reverified, probe=True)
        assert "Reviewing" not in reader.snapshot()["observation"]["summary"]
        settings.update(expected_version=settings.read().version, observation_paused=True)
        paused = reader.snapshot()
        assert paused["observation"]["status"] == "paused" and paused["observation"]["summary"] is None
        assert paused["privacy_token"] != active["privacy_token"]


def test_missing_database_stays_missing_and_progress_is_bounded(tmp_path):
    path = tmp_path / "missing.db"
    clock = FakeClock()
    trace = ThinkingTrace(clock)
    for index in range(75):
        trace.record(f"run-{index:02d}", "claimed", source="user", reasons=["user_message"])
        clock.advance(0.1)
    trace.record("run-00", "finished", outcome="failed")
    reader = _reader(path, clock, SimpleNamespace(user_scope="default"), trace)
    snapshot = reader.snapshot()
    assert not path.exists()
    assert len(snapshot["runs"]) == 50
    assert snapshot["runs"][0]["id"] == "run-25"
    assert snapshot["observation"]["status"] == "permission_unavailable"
