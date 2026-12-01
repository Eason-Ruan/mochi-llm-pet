"""Exercise semantic phase and power wakes through the production desktop composition."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
from threading import Event
from types import SimpleNamespace

import pytest

from deskpet.c_ui.desktop_system2 import DesktopSystem2
from deskpet.contracts import TaskCommand
from deskpet.mocks.clock import FakeClock
from deskpet.mocks.delivery import FakeDeliveryPort
from deskpet.observation_v2.activity import Activity, ActivityRecorder, ActivitySample
from deskpet.observation_v2.context import ObservationContextReader
from deskpet.observation_v2.pipeline import ObservationStore
from deskpet.observation_v2.state import Observation
from deskpet.observation_v2.vision import ScreenObservation
from deskpet.settings import HabitBehavior, SettingsStore
from deskpet.system2.host import System2Host
from deskpet.system2.protocol import EngineReply
from deskpet.system2.scheduler import Scheduler, SchedulerError
from deskpet.task_service.sqlite import SQLiteTaskService
from deskpet.work_sessions import PersistentWorkSessionService, PhaseCommand


class RecordingEngine:
    def __init__(self):
        self.turns = []
        self.action = None

    def run(self, request, invoke):
        turn = json.loads(request.input_json)
        self.turns.append(turn)
        if self.action is not None:
            self.action(turn, invoke)
        return EngineReply("")

    def close(self):
        pass


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    monkeypatch.setenv("MOCHI_SYSTEM2_SEMANTIC_BACKGROUND", "1")
    monkeypatch.setattr(System2Host, "start", lambda self: None)
    path = tmp_path / "business.sqlite3"
    clock = FakeClock()
    delivery = FakeDeliveryPort(clock, outcome="missing")
    tasks = SQLiteTaskService(clock, delivery, lambda *_args, **_kwargs: None, path=path)
    settings = SettingsStore(path)
    settings.update(expected_version=settings.read().version, auto_adjust=True)
    phases = PersistentWorkSessionService(path=path, clock=clock, settings_store=settings)
    engine = RecordingEngine()
    with ObservationStore(tmp_path / "observation.sqlite3", live=True, boot_id="phase-test") as store:
        store.begin_live_run(clock.wall_now(), monotonic_s=clock.monotonic_now())
        observation = ObservationContextReader(tmp_path / "observation.sqlite3", boot_id="phase-test")
        env = SimpleNamespace(clock=clock, sessions=phases, tasks=tasks, observation_context_reader=observation)
        args = SimpleNamespace(
            business_database=path, data_dir=tmp_path, desktop_lock_probe=lambda: False,
            desktop_display_capabilities={"pet_badge": True}, system2_engine=engine,
        )
        runtime = DesktopSystem2(args, env, settings)
        try:
            yield runtime, env, engine, store
        finally:
            runtime.close()
            phases.close()
            tasks.close()


def start(env, phase_id, **payload):
    result = env.sessions.apply_phase(PhaseCommand(
        command_id=f"start:{phase_id}", phase_id=phase_id, kind="start", payload=payload,
    ))
    assert result.status == "applied"
    return result.view


def test_natural_focus_and_break_include_confirmed_habit_successors_once(desktop):
    runtime, env, engine, _ = desktop
    habit = runtime.settings.save_habit(title="论文", expected_version=0, behavior=HabitBehavior(
        focus_s=20, short_break_s=10, auto_start_break=True, auto_start_focus=True,
    ))
    focus = start(env, "focus", habit_id=habit.id, expected_habit_version=habit.version)
    offers = []

    def offer_same_successor(turn, invoke):
        successor = turn["event"]["phase_elapsed"][0]["successor"]
        offers.append(invoke("proposal.offer", "duplicate-successor", {
            "function": "phase.start", "args": {"kind": successor["kind"]},
            "display_text": "开启下一段？",
        }))

    engine.action = offer_same_successor
    env.clock.advance(20)
    env.sessions.pump()
    rest = env.sessions.current_phase()
    assert rest.kind == "short_break"
    assert runtime.host.pump()
    turn, = engine.turns
    elapsed, = turn["event"]["phase_elapsed"]
    assert elapsed == {
        "phase_id": focus.id, "phase_version": focus.version + 1, "phase_kind": focus.kind,
        "transition_reason": "natural_elapsed", "elapsed_at": env.clock.wall_now().isoformat(timespec="microseconds"),
        "successor": {"id": rest.id, "version": rest.version, "kind": rest.kind},
    }
    assert turn["context"]["current_phase"]["id"] == rest.id

    env.clock.advance(10)
    env.sessions.pump()
    next_focus = env.sessions.current_phase()
    assert (next_focus.kind, next_focus.source) == ("focus", "habit")
    runtime.scheduler.poll()
    assert runtime.host.pump()
    assert len(engine.turns) == 2
    assert set(engine.turns[-1]["event"]["trigger_reasons"]) == {"phase_elapsed", "tick"}
    elapsed, = engine.turns[-1]["event"]["phase_elapsed"]
    assert elapsed["phase_id"] == rest.id
    assert elapsed["successor"]["id"] == next_focus.id
    assert [offer["error_code"] for offer in offers] == ["INVALID_TRANSITION", "INVALID_TRANSITION"]
    assert not runtime.host.pending_proposals()
    env.sessions.pump()
    runtime.scheduler.poll()
    assert not runtime.host.pump()


def elapsed_focus(env, phase_id):
    previous = start(env, phase_id, planned_duration_s=20)
    env.clock.advance(20)
    env.sessions.pump()
    elapsed = env.sessions.current_phase()
    assert elapsed.id == previous.id and elapsed.state == "elapsed"
    return elapsed


def offer_fresh_focus(invoke):
    return invoke("proposal.offer", "fresh-focus", {
        "function": "phase.start", "args": {"kind": "focus", "planned_duration_s": 900},
        "display_text": "开启一段新的专注？",
    })


def work_publications(env, store):
    def record(sample, activity, _boundary, switched):
        if switched:
            store._invalidate_current(sample.observed_at)
        if sample.screen_locked:
            store._record_live_departure("locked")
        store._record_live_sample(sample.observed_at, sample.monotonic_s, sample=sample, activity=activity)

    recorder = ActivityRecorder(store, on_sample_write=record)
    revision = 0

    def publish(state=None, *, kind="work", window=1, locked=False, invalidate=False, screen=None):
        nonlocal revision
        env.clock.advance(1)
        at = env.clock.wall_now()
        mono = env.clock.monotonic_now()
        recorder.observe(ActivitySample(at, mono, app_name="Editor", window_id=window, screen_locked=locked))
        if screen is not None:
            store.save_screen(ScreenObservation(
                f"screen:{revision}", recorder.current_activity.activity_id, at, "ready", "fixture", screen, None, None,
            ), processed_at=at)
        if state is not None:
            revision += 1
            store.save_observation(
                Observation(kind, state, None, (), at, None, revision), published_at=at, monotonic_s=mono,
                invalidate_previous=invalidate,
            )

    return publish


def offer_next_round(invoke, *, kind="focus", level="actionable", predecessor=None):
    args = {"kind": kind, "planned_duration_s": 900}
    if predecessor is not None:
        args.update(previous_phase_id=predecessor.id, expected_previous_version=predecessor.version)
    return invoke("proposal.offer", "next-round", {
        "function": "phase.start", "args": args,
        "display_text": "开启下一段？", "presentation": {"level": level, "channel": "pet_card", "sound": False},
    })


def test_next_focus_bubble_survives_using_and_available_in_the_same_activity(desktop):
    runtime, env, engine, store = desktop
    elapsed = elapsed_focus(env, "previous-round")
    publish_work = work_publications(env, store)
    publish_work("using")
    assert runtime.host.pump()  # The first elapsed wake left the decision open.
    runtime.scheduler.schedule_recheck(purpose="focus_suggestion", run_at=env.clock.wall_now() + timedelta(seconds=1))
    publish_work("using")
    runtime.scheduler.poll()
    offers = []

    def offer(turn, invoke):
        assert "focus_suggestion" in turn["event"]["trigger_reasons"]
        for state in ("unknown", "available", "available", "using"):
            publish_work(state)
        offers.append(offer_next_round(invoke))

    engine.action = offer
    assert runtime.host.pump()
    offered, = offers
    assert offered["status"] == "pending" and "error_code" not in offered, offered
    queued, = runtime.gateway.pending_presentations()
    delivery = queued["delivery_id"]
    generation = queued["presentation_generation"]
    publish_work("available")
    assert runtime.gateway.permit_presentation(delivery, generation=generation)
    publish_work("using")
    assert runtime.gateway.validate_presentation(delivery, generation=generation)
    assert runtime.gateway.ack_presentation(delivery, displayed=True, generation=generation)
    assert env.sessions.current_phase() == elapsed
    assert not runtime.scheduler.pending_wakes()


@pytest.mark.parametrize("when", ["admission", "permit", "paint"])
@pytest.mark.parametrize("detour", ["away", "non_work", "window", "lock", "scene", "meeting", "legacy"])
def test_next_focus_bubble_rechecks_intervening_departures(desktop, when, detour):
    runtime, env, engine, store = desktop
    elapsed_focus(env, "previous-round")
    publish_work = work_publications(env, store)
    publish_work("using")
    if detour == "legacy":
        with store.connection:
            store.connection.execute("UPDATE effective_observations SET activity_id=NULL")
    offers = []

    def depart_and_return():
        if detour == "away":
            publish_work("away")
        elif detour == "non_work":
            publish_work("using", kind="leisure")
        elif detour == "window":
            publish_work(window=2)
            publish_work(window=1)
        elif detour == "lock":
            publish_work(locked=True)
            publish_work(locked=False)
        elif detour == "scene":
            publish_work("using", invalidate=True)
        elif detour == "meeting":
            publish_work("using", screen="meeting")
            publish_work("using", screen="document")
        elif detour == "legacy":
            publish_work("available")
        publish_work("using")

    def offer(_turn, invoke):
        if when == "admission":
            depart_and_return()
        offers.append(offer_next_round(invoke))

    engine.action = offer
    assert runtime.host.pump()
    offered, = offers
    assert offered["status"] == "pending", offered
    if when == "admission":
        assert offered["error_code"] == "STALE_CONTEXT", offered
    else:
        queued, = runtime.gateway.pending_presentations()
        delivery = queued["delivery_id"]
        if when == "permit":
            depart_and_return()
            assert runtime.gateway.permit_presentation(delivery) is None
        else:
            assert runtime.gateway.permit_presentation(delivery)
            depart_and_return()
            assert not runtime.gateway.validate_presentation(delivery)
            assert runtime.gateway.ack_presentation(delivery, displayed=False)
    assert not runtime.gateway.pending_presentations()


@pytest.mark.parametrize(("kind", "level"), [("short_break", "actionable"), ("focus", "enhanced")])
def test_same_work_transition_does_not_authorize_other_proposal_bubbles(desktop, kind, level):
    runtime, env, engine, store = desktop
    elapsed = elapsed_focus(env, "previous-round")
    publish_work = work_publications(env, store)
    publish_work("using")
    offers = []

    def offer(_turn, invoke):
        publish_work("available")
        publish_work("using")
        offers.append(offer_next_round(invoke, kind=kind, level=level,
                                       predecessor=elapsed if kind == "short_break" else None))

    engine.action = offer
    assert runtime.host.pump()
    offered, = offers
    assert offered["status"] == "pending" and offered["error_code"] == "STALE_CONTEXT", offered
    assert not runtime.gateway.pending_presentations()


def test_next_focus_bubble_after_sleep_elapsed_has_the_normal_presentation_guard(desktop):
    runtime, env, engine, store = desktop
    start(env, "previous-round", planned_duration_s=20)
    env.clock.advance(20)
    env.sessions.record_sleep()
    assert env.sessions.current_phase().state == "elapsed"
    publish_work = work_publications(env, store)
    publish_work("using")
    offers = []

    def offer(turn, invoke):
        elapsed, = turn["event"]["phase_elapsed"]
        assert elapsed["transition_reason"] == "elapsed_before_sleep"
        publish_work("available")
        publish_work("using")
        offers.append(offer_next_round(invoke))

    engine.action = offer
    assert runtime.host.pump()
    offered, = offers
    assert offered["status"] == "pending" and offered["error_code"] == "STALE_CONTEXT", offered


@pytest.mark.parametrize("invalidate", [False, True])
def test_next_focus_bubble_rechecks_a_publication_committed_during_permit(desktop, monkeypatch, invalidate):
    runtime, env, engine, store = desktop
    elapsed_focus(env, "previous-round")
    publish_work = work_publications(env, store)
    publish_work("using")
    engine.action = lambda turn, invoke: offer_next_round(invoke)
    assert runtime.host.pump()
    queued, = runtime.gateway.pending_presentations()
    reader = env.observation_context_reader
    read = reader.read_realtime_bridge

    def race(*args, **kwargs):
        before = read(*args, **kwargs)
        publish_work("available", invalidate=invalidate)
        return before

    monkeypatch.setattr(reader, "read_realtime_bridge", race)
    assert bool(runtime.gateway.permit_presentation(queued["delivery_id"])) is not invalidate


def test_background_proposal_starts_fresh_focus_after_elapsed_focus_on_acceptance(desktop):
    runtime, env, engine, _ = desktop
    elapsed = elapsed_focus(env, "focus")
    intervals = env.sessions.list_focus_intervals(elapsed.id)
    interval, = intervals
    assert interval.ended_at == elapsed.ended_at and interval.seconds == 20
    offers = []

    def offer(turn, invoke):
        assert turn["context"]["current_phase"]["id"] == elapsed.id
        offers.append(offer_fresh_focus(invoke))

    engine.action = offer
    assert runtime.host.pump()
    offered, = offers
    assert offered["status"] == "pending", offered
    proposal, = runtime.host.pending_proposals()
    assert proposal["expected_versions"] == {f"phase:{elapsed.id}": elapsed.version}
    assert env.sessions.current_phase() == elapsed
    assert env.sessions.list_phases() == [elapsed]

    runtime.host.resolve_proposal(proposal["id"], "accept", version=proposal["version"], event_id="accepted")
    assert runtime.host.pump()
    active = env.sessions.current_phase()
    assert active.id != elapsed.id
    assert (active.kind, active.state, active.source, active.planned_duration_s) == ("focus", "running", "proposal", 900)
    assert env.sessions.get_phase(elapsed.id) == elapsed
    assert env.sessions.list_focus_intervals(elapsed.id) == intervals
    assert not runtime.host.pending_proposals()

    review = env.sessions.apply_phase(PhaseCommand(
        command_id="review-prior-focus", phase_id=elapsed.id, kind="review", expected_version=elapsed.version,
        payload={"confirmed_outcomes": ["完成草稿"]},
    ))
    assert review.status == "applied" and review.view.confirmed_outcomes == ("完成草稿",)
    assert env.sessions.current_phase() == active


def test_delayed_background_offer_cannot_use_a_newer_elapsed_focus(desktop):
    runtime, env, engine, _ = desktop
    original = elapsed_focus(env, "original-focus")
    offers = []

    def delayed_offer(turn, invoke):
        assert turn["context"]["current_phase"]["id"] == original.id
        elapsed_focus(env, "newer-focus")
        offers.append(offer_fresh_focus(invoke))

    engine.action = delayed_offer
    assert runtime.host.pump()
    offered, = offers
    assert offered.get("error_code") == "STALE_TASK", offered
    assert not runtime.host.pending_proposals()


@pytest.mark.parametrize("change", ["newer_focus", "review"])
def test_accepting_fresh_focus_proposal_rechecks_elapsed_focus(desktop, monkeypatch, change):
    runtime, env, engine, _ = desktop
    original = elapsed_focus(env, "original-focus")
    engine.action = lambda _turn, invoke: offer_fresh_focus(invoke)
    assert runtime.host.pump()
    proposal, = runtime.host.pending_proposals()

    if change == "newer_focus":
        current = elapsed_focus(env, "newer-focus")
    else:
        reviewed = env.sessions.apply_phase(PhaseCommand(
            command_id="review-original-focus", phase_id=original.id, kind="review",
            expected_version=original.version, payload={"confirmed_outcomes": ["完成草稿"]},
        ))
        assert reviewed.status == "applied"
        current = reviewed.view

    # Exercise the resolution check even if no presentation or pending-card sweep ran.
    with monkeypatch.context() as no_sweep:
        no_sweep.setattr(runtime.host, "_pending_proposals", lambda _as_of: ())
        runtime.host.resolve_proposal(proposal["id"], "accept", version=proposal["version"], event_id="accepted")
        assert runtime.host.pump()
    reply, = runtime.host.ui_events()
    assert reply.payload["error_code"] == "STALE_TASK", reply.payload
    assert env.sessions.current_phase() == current
    assert not runtime.host.pending_proposals()


@pytest.mark.parametrize("named", [False, True])
def test_proposal_can_continue_only_the_authoritative_elapsed_phase(desktop, named):
    runtime, env, engine, _ = desktop
    if named:
        habit = runtime.settings.save_habit(title="论文", expected_version=0, behavior=HabitBehavior(
            focus_s=20, short_break_s=10, auto_start_break=True, auto_start_focus=False,
        ))
        start(env, "focus", habit_id=habit.id, expected_habit_version=habit.version)
        env.clock.advance(20)
        previous = env.sessions.current_phase()
        assert previous.kind == "short_break"
        # Consume the earlier focus wake with the successful automatic break.
        assert runtime.host.pump()
        next_kind = "focus"
    else:
        previous = start(env, "focus", planned_duration_s=20)
        next_kind = "short_break"
    env.clock.advance(previous.planned_duration_s)
    env.sessions.pump()
    outcomes = []

    def offer(turn, invoke):
        current = turn["context"]["phase_predecessor"]
        assert current == {"id": previous.id, "version": previous.version + 1, "kind": previous.kind}
        args = {"kind": next_kind, "previous_phase_id": current["id"],
                "expected_previous_version": current["version"], "expected_version": 0}
        outcomes.append(invoke("proposal.offer", "unknown", {
            "function": "phase.start", "args": {**args, "previous_phase_id": "foreign"},
            "display_text": "开启下一段？",
        }))
        outcomes.append(invoke("proposal.offer", "continue", {
            "function": "phase.start", "args": args, "display_text": "开启下一段？",
        }))

    engine.action = offer
    assert runtime.host.pump()
    assert outcomes[0]["error_code"] == "NOT_AUTHORIZED"
    assert outcomes[1]["status"] == "pending"
    proposal, = runtime.host.pending_proposals()
    assert proposal["expected_versions"] == {f"phase:{previous.id}": previous.version + 1}
    runtime.host.resolve_proposal(proposal["id"], "accept", version=proposal["version"], event_id="accepted")
    assert runtime.host.pump()
    active = env.sessions.current_phase()
    assert active.kind == next_kind and active.source == "proposal"
    assert active.habit_run_id == previous.habit_run_id
    assert not runtime.host.pending_proposals()


def test_resume_merges_elapsed_break_and_soft_recheck_after_restoring_timers(desktop):
    runtime, env, engine, _ = desktop
    rest = start(env, "break", kind="short_break", planned_duration_s=20)
    due = env.clock.wall_now() + timedelta(seconds=20)
    result = env.tasks.apply(TaskCommand(
        command_id="create:stretch", task_id="stretch", kind="create_registered",
        payload={"draft": {"content": "伸展", "mode": "soft", "earliest_at": due}},
    ))
    assert result.status == "applied"
    runtime.scheduler.schedule_recheck(occurrence_id=result.view.occurrence_id, run_at=due)

    runtime.record_sleep()
    env.clock.advance(20)
    assert not runtime.host.pump()
    runtime.record_wake()
    assert runtime.host.pump()
    turn, = engine.turns
    assert {"resume", "phase_elapsed", "scheduled_recheck", "window_open"} <= set(turn["event"]["trigger_reasons"])
    elapsed, = turn["event"]["phase_elapsed"]
    assert elapsed["phase_id"] == rest.id
    assert elapsed["transition_reason"] == "elapsed_during_sleep"
    wakes = {wake["reason"]: wake for wake in turn["event"]["wakes"]}
    assert wakes["phase_elapsed"]["phase_elapsed"] == elapsed
    assert wakes["phase_elapsed"]["subject_refs"] == [rest.id]
    assert wakes["resume"]["occurrence_id"] is None
    for reason in ("scheduled_recheck", "window_open"):
        assert wakes[reason]["occurrence_id"] == result.view.occurrence_id
        assert wakes[reason]["task_version"] == result.view.version
        assert wakes[reason]["subject_refs"] == ["stretch"]
    assert turn["context"]["current_phase"] is None
    assert not runtime.host.pump()


def test_sleep_fences_inflight_background_write_and_resume_recovers(desktop):
    runtime, env, engine, _ = desktop
    focus = start(env, "focus", planned_duration_s=600)
    env.clock.advance(120)
    runtime.scheduler.poll()
    entered, release = Event(), Event()
    outcomes = []

    def schedule_after_resume(turn, invoke):
        entered.set()
        assert release.wait(3)
        outcomes.append(invoke("decision.recheck", "after-suspend", {
            "purpose": "pet_presentation",
            "recheck_at": (env.clock.wall_now() + timedelta(seconds=10)).isoformat(),
        }))

    engine.action = schedule_after_resume
    with ThreadPoolExecutor(max_workers=1) as executor:
        pump = executor.submit(runtime.host.pump)
        try:
            assert entered.wait(3)
            runtime.record_sleep()
            env.clock.advance(200)
            runtime.record_wake()
        finally:
            release.set()
        assert pump.result(3)
    assert outcomes[0]["error_code"] == "SUPERSEDED"
    assert env.sessions.get_phase(focus.id).actual_focus_s == 120
    engine.action = None
    assert runtime.host.pump()
    assert "resume" in engine.turns[-1]["event"]["trigger_reasons"]
    assert "phase_elapsed" not in engine.turns[-1]["event"]["trigger_reasons"]


def test_resume_without_a_departure_uses_only_checkpointed_focus(desktop):
    runtime, env, engine, _ = desktop
    focus = start(env, "focus", planned_duration_s=30)
    env.clock.advance(10)
    env.sessions.pump()
    env.clock.advance(45)
    runtime.record_wake()
    active = env.sessions.current_phase()
    assert (active.id, active.state, active.actual_focus_s) == (focus.id, "paused", 10)
    assert runtime.host.pump()
    assert set(engine.turns[0]["event"]["trigger_reasons"]) == {"resume", "tick"}


def publish(env, store, state, revision, *, app=None, domain=None):
    now = env.clock.wall_now()
    monotonic_s = env.clock.monotonic_now()
    with store.connection:
        sample = ActivitySample(now, monotonic_s, app_name=app, screen_locked=False)
        activity = store._insert(Activity(0, now, now, 0, app_name=app, domain=domain)) if app else None
        store._record_live_sample(now, monotonic_s, sample=sample, activity=activity)
    store.save_observation(Observation(
        "work", state, None, (), now, now + timedelta(seconds=15), revision,
    ), published_at=now, monotonic_s=monotonic_s)


@pytest.mark.parametrize("stored_state", ["using", "working"])
def test_pet_observation_followup_replaces_timer_and_requires_meaningful_change(desktop, stored_state):
    runtime, env, engine, store = desktop
    scheduler = runtime.scheduler
    publish(env, store, "using", 1)
    now = env.clock.wall_now()
    scheduler.schedule_recheck(purpose="pet_presentation", run_at=now + timedelta(seconds=2))
    waiter = scheduler.register_wait(purpose="pet_presentation", valid_until=now + timedelta(seconds=10),
                                     changes=["activity_state"])
    with scheduler._transaction() as db:
        db.execute("UPDATE system2_defer_context SET evidence=? WHERE id=?",
                   (json.dumps({"activity_state": stored_state}), waiter["waiter_id"]))

    env.clock.advance(2)
    publish(env, store, "using", 2)
    scheduler.poll()
    assert not runtime.host.pump()

    env.clock.advance(1)
    publish(env, store, "available", 3)
    scheduler.poll()
    assert runtime.host.pump()
    turn, = engine.turns
    assert turn["event"]["kinds"] == ["observation_ready"]
    assert turn["event"]["trigger_reasons"] == ["pet_presentation"]
    assert not runtime.host.pump()


def test_observation_change_before_wait_registration_is_not_lost(desktop):
    runtime, env, engine, store = desktop
    scheduler = runtime.scheduler
    publish(env, store, "using", 1)
    snapshot = scheduler.snapshot(env.clock.wall_now())
    env.clock.advance(1)
    publish(env, store, "available", 2)

    receipt = scheduler.register_wait(
        purpose="pet_presentation",
        after_cursor={"publication_cursor": snapshot["publication_cursor"],
                      "producer_generation": snapshot["producer_generation"]},
        valid_until=env.clock.wall_now() + timedelta(seconds=10),
        changes=["activity_state"],
    )
    assert receipt["state"] == "consumed"
    assert runtime.host.pump()
    assert engine.turns[0]["event"]["kinds"] == ["observation_ready"]
    assert not runtime.host.pump()


@pytest.mark.parametrize(("following_app", "following_domain", "wakes"), [
    ("Browser", "docs.example", False),
    ("Browser", "meet.example", True),
    ("Meeting Client", None, True),
])
def test_foreground_change_before_wait_registration_uses_the_decision_publication(
    desktop, following_app, following_domain, wakes,
):
    runtime, env, engine, store = desktop
    scheduler = runtime.scheduler
    publish(env, store, "using", 1, app="Browser", domain="docs.example")
    snapshot = scheduler.snapshot(env.clock.wall_now())
    env.clock.advance(1)
    publish(env, store, "using", 2, app=following_app, domain=following_domain)

    receipt = scheduler.register_wait(
        purpose="pet_presentation",
        after_cursor={"publication_cursor": snapshot["publication_cursor"],
                      "producer_generation": snapshot["producer_generation"]},
        valid_until=env.clock.wall_now() + timedelta(seconds=10),
        changes=["activity_context"],
    )
    assert receipt["state"] == ("consumed" if wakes else "waiting")
    assert runtime.host.pump() is wakes
    if wakes:
        turn, = engine.turns
        assert turn["event"]["kinds"] == ["observation_ready"]
        assert "foreground_key" not in json.dumps(turn)


def test_break_elapsed_at_restart_delivers_one_wake_after_composition(tmp_path, monkeypatch):
    monkeypatch.setenv("MOCHI_SYSTEM2_SEMANTIC_BACKGROUND", "1")
    clock = FakeClock()
    path = tmp_path / "business.sqlite3"
    sessions = PersistentWorkSessionService(path=path, clock=clock)
    phase = start(SimpleNamespace(sessions=sessions), "break", kind="short_break", planned_duration_s=10)
    sessions.close()
    clock.advance(20)

    recovered = PersistentWorkSessionService(path=path, clock=clock)
    scheduler = Scheduler(path, clock=clock)
    try:
        for _ in range(2):
            recovered.attach_system2(on_phase_elapsed=scheduler.on_phase_elapsed,
                                     on_phase_started=scheduler.invalidate_focus_waits)
        event, = scheduler.pending_wakes()
        assert event.phase_elapsed["phase_id"] == phase.id
        assert event.phase_elapsed["transition_reason"] == "elapsed_on_restart"
        assert event.at == phase.phase_due_at
        scheduler.ack_wakes([event.event_id])
        recovered.pump()
        assert scheduler.pending_wakes() == ()
    finally:
        recovered.close()


def test_phase_start_invalidates_deferred_focus_and_timed_rechecks_are_bounded(desktop):
    runtime, env, engine, _ = desktop
    scheduler = runtime.scheduler
    now = env.clock.wall_now()
    scheduler.schedule_recheck(purpose="focus_suggestion", run_at=now + timedelta(seconds=2))
    start(env, "focus", planned_duration_s=30)
    env.clock.advance(2)
    scheduler.poll()
    assert not runtime.host.pump()

    env.clock.advance(118)
    scheduler.poll()
    outcomes = []

    def schedule_recheck(turn, invoke):
        outcomes.append(invoke("decision.recheck", "defer", {
            "purpose": "pet_presentation", "recheck_at": (env.clock.wall_now() + timedelta(seconds=3)).isoformat(),
        }))

    engine.action = schedule_recheck
    assert runtime.host.pump()
    assert outcomes[0]["outcome"] == "deferred"
    env.clock.advance(3)
    scheduler.poll()
    assert runtime.host.pump()
    assert outcomes[1]["error_code"] == "RECHECK_LIMIT"
    assert not runtime.host.pump()
    with pytest.raises(SchedulerError, match="next hour"):
        scheduler.schedule_recheck(purpose="pet_presentation", run_at=env.clock.wall_now())


def test_rollback_discards_pending_and_future_semantic_wakes(desktop, monkeypatch):
    runtime, env, _, store = desktop
    start(env, "focus", planned_duration_s=10)
    env.clock.advance(10)
    env.sessions.pump()
    publish(env, store, "using", 1)
    now = env.clock.wall_now()
    runtime.scheduler.schedule_recheck(purpose="pet_presentation", run_at=now + timedelta(seconds=10))
    runtime.scheduler.register_wait(purpose="focus_suggestion", valid_until=now + timedelta(seconds=25),
                                    changes=["activity_state"])
    assert [wake.reason for wake in runtime.scheduler.pending_wakes()] == ["phase_elapsed"]

    monkeypatch.setenv("MOCHI_SYSTEM2_SEMANTIC_BACKGROUND", "0")
    assert runtime.scheduler.pending_wakes() == ()
    monkeypatch.setenv("MOCHI_SYSTEM2_SEMANTIC_BACKGROUND", "1")
    env.clock.advance(10)
    publish(env, store, "available", 2)
    runtime.scheduler.poll()
    assert runtime.scheduler.pending_wakes() == ()


def test_claim_merges_a_reason_committed_after_initial_poll(desktop, monkeypatch):
    runtime, env, engine, _ = desktop
    start(env, "focus", planned_duration_s=10)
    env.clock.advance(10)
    env.sessions.pump()
    pending_wakes = runtime.scheduler.pending_wakes

    def poll_before_resume():
        pending = pending_wakes()
        assert [wake.reason for wake in pending] == ["phase_elapsed"]
        runtime.scheduler.resume()
        return pending

    monkeypatch.setattr(runtime.scheduler, "pending_wakes", poll_before_resume)
    assert runtime.host.pump()
    assert engine.turns[0]["event"]["trigger_reasons"] == ["phase_elapsed", "resume"]
    assert pending_wakes() == ()


@pytest.mark.parametrize(("wake", "new_domain"), [("tick", "focus"), ("resume", "reminder")])
def test_scope_change_opens_a_fresh_admission_after_a_committed_recheck(desktop, wake, new_domain):
    runtime, env, engine, _ = desktop
    runtime.settings.update(expected_version=runtime.settings.read().version, auto_adjust=False)
    if wake == "tick":
        env.clock.advance(60)
        runtime.scheduler.poll()
    else:
        runtime.scheduler.resume()
    now = env.clock.wall_now()
    retry_at = now + timedelta(seconds=30)
    outcomes = {}

    def act(turn, invoke):
        wake_entry, *carried = turn["event"]["wakes"]
        if "scope_review_of" not in wake_entry:
            assert not carried
            assert wake_entry["reason"] == wake
            assert "proposal.offer" not in turn["grants"] and "reminder.present" not in turn["grants"]
            outcomes["defer"] = invoke("decision.recheck", "prior", {
                "purpose": "pet_presentation", "recheck_at": retry_at.isoformat(),
            })
            if new_domain == "focus":
                runtime.settings.update(expected_version=runtime.settings.read().version, auto_adjust=True)
            else:
                outcome = env.tasks.apply(TaskCommand(
                    command_id="create:new", task_id="new", kind="create_registered",
                    payload={"draft": {"content": "收衣服", "mode": "soft", "earliest_at": now}},
                ))
                assert outcome.status == "applied"
            outcomes["stale"] = invoke("context.read", "changed", {})
            return
        assert wake_entry["reason"] == "tick" and wake_entry["occurrence_id"] is None
        assert wake_entry["subject_refs"] == []
        if wake == "resume":
            original, = carried
            assert original["reason"] == "resume" and original["carried_for_scope_review"]
        else:
            assert not carried
        prior, = turn["context"]["recent_decisions"]
        assert prior["decision_id"] == wake_entry["scope_review_of"]
        assert prior["action_results"][0]["outcome"] == "deferred"
        outcomes["duplicate"] = invoke("decision.recheck", "do-not-repeat", {
            "purpose": "pet_presentation", "recheck_at": (retry_at + timedelta(seconds=5)).isoformat(),
        })
        if new_domain == "focus":
            assert "phase.start" in turn["grants"]["proposal.offer"]["functions"]
            outcomes["fresh"] = invoke("proposal.offer", "fresh-proposal", {
                "function": "phase.start", "args": {"kind": "focus", "planned_duration_s": 1500},
                "display_text": "开始专注？", "presentation": {"level": "passive"},
            })
        else:
            occurrence, = turn["grants"]["reminder.present"]["occurrences"]
            outcomes["fresh"] = invoke("reminder.present", "fresh-reminder", {
                "occurrence_ids": [occurrence], "presentation": {"level": "passive"}, "reason_code": "available",
            })

    engine.action = act
    assert runtime.host.pump()
    assert outcomes["defer"]["outcome"] == "deferred"
    assert outcomes["stale"]["error_code"] == "STALE_CONTEXT"
    assert runtime.host.pump()
    assert outcomes["duplicate"]["status"] == "duplicate"
    assert outcomes["fresh"]["status"] in {"applied", "pending"}
    assert len(engine.turns) == 2
    assert not runtime.host.pump()
    env.clock.advance(30)
    pending, = runtime.scheduler.pending_wakes()
    assert pending.reason == "pet_presentation" and pending.at == retry_at


def test_scope_review_preserves_independent_wakes_and_does_not_chain(desktop):
    runtime, env, engine, _ = desktop
    runtime.settings.update(expected_version=runtime.settings.read().version, auto_adjust=False)
    env.clock.advance(60)
    now = env.clock.wall_now()

    def create_reminder(task_id, **timing):
        result = env.tasks.apply(TaskCommand(
            command_id=f"create:{task_id}", task_id=task_id, kind="create_registered",
            payload={"draft": {"content": task_id, "mode": "soft", "earliest_at": now, **timing}},
        ))
        assert result.status == "applied"
        return result.view.occurrence_id

    old = create_reminder("old")
    runtime.scheduler.poll()
    outcomes = {}

    def act(turn, invoke):
        wakes = turn["event"]["wakes"]
        if len(engine.turns) == 1:
            assert {entry["reason"] for entry in wakes} == {"tick", "window_open"}
            outcomes["old"] = invoke("reminder.present", "old", {
                "occurrence_ids": [old], "presentation": {"level": "passive"}, "reason_code": "available",
            })
            outcomes["independent"] = create_reminder("independent")
            runtime.scheduler.poll()
            runtime.settings.update(expected_version=runtime.settings.read().version, auto_adjust=True)
            outcomes["first_change"] = invoke("context.read", "changed", {})
        elif len(engine.turns) == 2:
            independent, = wakes
            assert independent["occurrence_id"] == outcomes["independent"]
            assert "scope_review_of" not in independent
        else:
            review, original = wakes
            assert review["scope_review_of"] and review["occurrence_id"] is None
            assert original["occurrence_id"] == old and original["carried_for_scope_review"]
            outcomes["duplicate"] = invoke("reminder.present", "old-again", {
                "occurrence_ids": [old], "presentation": {"level": "passive"}, "reason_code": "busy",
            })
            create_reminder("estimate", target_at=now + timedelta(minutes=10))
            outcomes["second_change"] = invoke("context.read", "changed-again", {})

    engine.action = act
    assert runtime.host.pump()
    assert outcomes["old"]["status"] == "applied"
    assert outcomes["first_change"]["error_code"] == "STALE_CONTEXT"
    assert runtime.host.pump()
    assert runtime.host.pump()
    assert outcomes["duplicate"]["status"] == "duplicate"
    assert outcomes["second_change"]["error_code"] == "STALE_CONTEXT"
    assert not runtime.host.pump()


@pytest.mark.parametrize("edit_original", [False, True])
def test_scope_review_rechecks_unfinished_phase_and_occurrence_against_current_bounds(desktop, edit_original):
    runtime, env, engine, _ = desktop
    now = env.clock.wall_now()
    phase = start(env, "focus", planned_duration_s=10)
    earliest = now + timedelta(minutes=3)
    old = env.tasks.apply(TaskCommand(
        command_id="create:later", task_id="later", kind="create_registered",
        payload={"draft": {"content": "稍后", "mode": "soft", "earliest_at": earliest}},
    )).view
    runtime.scheduler.schedule_recheck(occurrence_id=old.occurrence_id, run_at=now + timedelta(seconds=10))
    env.clock.advance(10)
    env.sessions.pump()

    def act(turn, invoke):
        assert turn["context"]["eligible_items"] == []
        deferred = invoke("decision.recheck", "committed", {
            "purpose": "pet_presentation", "recheck_at": (now + timedelta(seconds=30)).isoformat(),
        })
        assert deferred["outcome"] == "deferred"
        new = env.tasks.apply(TaskCommand(
            command_id="create:new", task_id="new", kind="create_registered",
            payload={"draft": {"content": "新提醒", "mode": "soft", "target_at": now + timedelta(minutes=2)}},
        ))
        assert new.status == "applied"
        assert invoke("context.read", "changed", {})["error_code"] == "STALE_CONTEXT"

    engine.action = act
    assert runtime.host.pump()
    if edit_original:
        edited = runtime.gateway.execute_local("item.update", {
            "id": old.task_id, "expected_version": old.version, "patch": {"title": "新的内容"},
        }, event_id="edit-original-after-claim")
        assert edited.status == "applied"
    engine.action = None
    assert runtime.host.pump()
    initial, resumed = engine.turns
    assert initial["event"]["trigger_ids"] != resumed["event"]["trigger_ids"]
    wakes = {entry["reason"]: entry for entry in resumed["event"]["wakes"]}
    assert "scope_review_of" in wakes["tick"] and len(resumed["event"]["trigger_ids"]) == 1
    assert wakes["phase_elapsed"]["carried_for_scope_review"]
    assert wakes["phase_elapsed"]["phase_elapsed"]["phase_id"] == phase.id
    if edit_original:
        assert "scheduled_recheck" not in wakes
        assert resumed["context"]["recheck_items"] == []
    else:
        assert wakes["scheduled_recheck"]["carried_for_scope_review"]
        assert wakes["scheduled_recheck"]["occurrence_id"] == old.occurrence_id
        recheck, = resumed["context"]["recheck_items"]
        assert recheck["occurrence_id"] == old.occurrence_id
        assert datetime.fromisoformat(recheck["rule"]["remind_after"]) == earliest
    eligible, = resumed["context"]["eligible_items"]
    assert eligible["id"] == "new"
    assert old.occurrence_id not in resumed["grants"]["reminder.present"]["occurrences"]


@pytest.mark.parametrize("wake_kind", ["phase_elapsed", "timer", "observation"])
def test_transient_background_failure_retries_one_shot_wake_once(desktop, wake_kind):
    runtime, env, engine, store = desktop
    now = env.clock.wall_now()
    if wake_kind == "phase_elapsed":
        start(env, "focus", planned_duration_s=10)
        env.clock.advance(10)
        env.sessions.pump()
    elif wake_kind == "timer":
        runtime.scheduler.schedule_recheck(purpose="pet_presentation", run_at=now + timedelta(seconds=1))
        env.clock.advance(1)
    else:
        publish(env, store, "using", 1)
        runtime.scheduler.register_wait(purpose="pet_presentation", valid_until=now + timedelta(seconds=25),
                                        changes=["activity_state"])
        env.clock.advance(1)
        publish(env, store, "available", 2)
        runtime.scheduler.poll()

    def offline(*_):
        raise TimeoutError

    engine.action = offline
    assert runtime.host.pump() and not runtime.host.pump()
    env.clock.advance(5)
    assert runtime.host.pump() and not runtime.host.pump()
    first, second = [turn["event"] for turn in engine.turns]
    assert first["trigger_ids"] != second["trigger_ids"]
    assert second["trigger_reasons"] == first["trigger_reasons"]
    original, = first["wakes"]
    retry, = second["wakes"]
    assert retry["retry_of_event_id"] == original["event_id"]
    assert (retry["kind"], retry["reason"]) == (original["kind"], original["reason"])
    if wake_kind == "phase_elapsed":
        assert second["phase_elapsed"] == first["phase_elapsed"]
    if wake_kind == "observation":
        assert original["change_categories"] == retry["change_categories"] == ["activity_state"]
        assert original["after_cursor"] == retry["after_cursor"] == 1
        assert original["publication_cursor"] == retry["publication_cursor"] == 2
    env.clock.advance(5)
    assert not runtime.host.pump()


@pytest.mark.parametrize("committed", [False, True])
def test_interrupted_claim_is_retried_without_repeating_a_durable_effect(desktop, monkeypatch, committed):
    runtime, env, engine, _ = desktop
    start(env, "focus", planned_duration_s=10)
    env.clock.advance(10)
    env.sessions.pump()
    old_host = runtime.host
    next_at = env.clock.wall_now() + timedelta(seconds=20)

    class ProcessLost(BaseException):
        pass

    def interrupt(*_):
        raise ProcessLost

    if committed:
        # The tool transaction committed, but the host never saved its copy.
        monkeypatch.setattr(old_host._store, "save_call_result", interrupt)

        def invoke_before_crash(_, invoke):
            invoke("decision.recheck", "commit", {"purpose": "pet_presentation", "recheck_at": next_at.isoformat()})

        engine.action = invoke_before_crash
    else:
        engine.action = interrupt
    with pytest.raises(ProcessLost):
        old_host.pump()
    assert runtime.scheduler.pending_wakes() == ()

    replacement = RecordingEngine()
    runtime.host = System2Host(old_host.data_dir, scheduler=runtime.scheduler, gateway=runtime.gateway,
                               settings_store=runtime.settings, clock=env.clock, engine=replacement,
                               context_reader=old_host.context_reader)
    try:
        assert runtime.host.pump() is not committed
        assert not runtime.host.pump()
        if committed:
            assert replacement.turns == []
            env.clock.advance(20)
            assert runtime.host.pump()
            assert replacement.turns[0]["event"]["trigger_reasons"] == ["pet_presentation"]
        else:
            retried, = replacement.turns
            assert retried["event"]["phase_elapsed"][0]["phase_id"] == "focus"
    finally:
        old_host.close()
