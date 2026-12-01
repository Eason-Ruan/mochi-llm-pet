"""Run active Jev against the desktop host's real scheduler and admission store."""

from datetime import timedelta
import json

import pytest

from deskpet.system2 import proposals
from deskpet.system2.jev_api import JevResult
from tests.test_system2_jev_shadow import FakeJev, _background_turns, _records, _tick, runtime


def _mode(business, value):
    business.settings.update(expected_version=business.settings.read().version, jev_mode=value)


@pytest.mark.parametrize("cap_result, cap_reason", [
    (JevResult("ok", 15, "defer", 0.51), "defer_cap"),
    (JevResult("ok", 15, "wake_system2", 0.51), "model_wake"),
    (JevResult("timeout", 1500), "timeout"),
    (JevResult("ok", 15, "defer", None), "invalid_response"),
])
def test_live_gate_obeys_low_confidence_defer_and_caps_only_valid_defer(runtime, cap_result, cap_reason):
    business, create = runtime
    _mode(business, "active")
    outcomes = iter([None] * 10 + [cap_result, None])
    defer = JevResult("ok", 10, "defer", 0.51)
    stages = []
    client = FakeJev(lambda permitted: (next(outcomes) or defer) if permitted() else JevResult("cancelled", 0))
    host = create(client, thinking=lambda run, stage, **fields: stages.append((run, stage, fields)))

    for tick in range(10):
        _tick(business, revision=71 + tick, state="working" if tick % 2 else "available")
        assert host.pump()
        assert not host.pump()
    assert not _background_turns(host)
    assert len(client.calls) == 10
    assert not host.ui_events()
    assert not business.scheduler.pending_wakes()

    skipped = host.decision_records()
    assert len(skipped) == 10
    assert all((decision["action"], decision["reason_code"], decision["run_outcome"])
               == ("jev_defer", "jev_defer", "jev_deferred") for decision in skipped)
    with host._store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM s2_admissions WHERE state='complete'").fetchone()[0] == 10
        assert db.execute("SELECT COUNT(*) FROM s2_decisions WHERE model_reviewed_at IS NOT NULL").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM s2_calls").fetchone()[0] == 0
    records = host.jev_shadow_records()
    first = records[-1]
    assert all(record["defer_started_at"] == first["tick_at"] for record in records)
    assert all((record["mode"], record["host_reason"]) == ("active", "no_candidate") for record in records)
    assert len({record["cap_key"] for record in records}) > 1
    first_stages = [stage for run, stage, _ in stages if run == first["admission_id"]]
    assert first_stages == ["claimed", "jev_started", "jev_finished", "finished"]

    _tick(business, revision=81)
    assert host.pump()
    assert len(_background_turns(host)) == 1
    cap = host.jev_shadow_records()[0]
    assert (cap["host_choice"], cap["host_reason"]) == ("wake_system2", cap_reason)
    assert cap["model_choice"] == cap_result.choice
    request = json.loads(host.engine.turns[-1].input_json)
    assert request["context"]["recent_decisions"] == []
    assert "jev_mode" not in request["context"]["enabled_settings"]

    _tick(business, revision=82)
    assert host.pump()
    fresh = host.jev_shadow_records()[0]
    assert (fresh["host_choice"], fresh["defer_started_at"]) == ("defer", fresh["tick_at"])
    assert fresh["last_real_review_at"] == cap["completed_at"]
    assert len(_background_turns(host)) == 1


def test_live_cap_with_a_matching_pending_offer(runtime):
    business, create = runtime
    business.auto_adjust()
    _mode(business, "active")
    decision = ["wake_system2"]
    host = create(FakeJev(lambda _: JevResult("ok", 10, decision[0], 0.52)), pet_card=True)
    _tick(business, revision=71)
    assert host.pump()
    event, = _background_turns(host)
    now = business.clock.wall_now()
    proposal = proposals.Proposal(
        id="private-card-id", version=1, subject_refs=(), expected_versions={},
        function="phase.start", args={"kind": "focus"}, origin_trigger=event["trigger_ids"][0],
        created_at=now, valid_until=now + timedelta(minutes=7), display_text="Private card title",
    )
    with business.scheduler._transaction() as db:
        proposals.save(db, "default", proposal, key="business-key")
        proposals.enqueue(db, "default", proposal, delivery_id="card-delivery", opportunity_id="",
                          context_revision=71, valid_until=now + timedelta(seconds=30),
                          observation_cursor=None, observation_generation=None)
        proposals.set_delivery(db, "default", "card-delivery", "displayed")
        business.scheduler.record_contact(delivery_id="card-delivery", kind="proposal", at=now,
                                          channel="pet_card", subject_ref=proposal.id, exposure="painted", db=db)

    decision[0] = "defer"
    for tick in range(10):
        _tick(business, revision=72 + tick)
        assert host.pump()
        assert host.jev_shadow_records()[0]["host_reason"] == "pending_offer"
    assert len(_background_turns(host)) == 1
    _tick(business, revision=82)
    assert host.pump()
    assert host.jev_shadow_records()[0]["host_reason"] == "defer_cap"
    assert len(_background_turns(host)) == 2


def test_mode_priority_and_changes_apply_without_restarting(runtime, monkeypatch):
    business, create = runtime
    monkeypatch.setenv("MOCHI_JEV_SHADOW", "1")
    monkeypatch.setenv("MOCHI_JEV_ACTIVE", "1")

    def turn_off(permitted):
        assert permitted()
        business.clock.advance(1)
        _mode(business, "off")
        return JevResult("ok", 1000, "defer", 0.99)

    client = FakeJev(turn_off)
    host = create(client)
    _tick(business)
    assert host.pump()
    record, = host.jev_shadow_records()
    assert (record["mode"], record["status"], record["host_choice"]) == ("active", "discarded", "wake_system2")
    assert host.decision_records()[0]["as_of"] == business.clock.wall_now().isoformat(timespec="microseconds")

    _tick(business)
    assert host.pump()
    assert len(client.calls) == 1
    assert len(_background_turns(host)) == 2

    _mode(business, "shadow")
    client.decide = lambda _: JevResult("ok", 10, "defer", 0.99)
    _tick(business)
    assert host.pump()
    assert _records(host, 2)[0]["mode"] == "shadow"
    assert len(_background_turns(host)) == 3

    _mode(business, "active")
    business.clock.advance(300)
    business.scheduler.poll()
    assert host.pump()
    current = host.jev_shadow_records()[0]
    assert (current["mode"], current["host_choice"], current["defer_started_at"]) == (
        "active", "defer", current["tick_at"],
    )
    assert len(_background_turns(host)) == 3


def test_priority_wake_arriving_at_commit_vetoes_skip_and_executes_once(runtime, monkeypatch):
    business, create = runtime
    _mode(business, "active")
    host = create(FakeJev())
    finish = host._jev._finish_defer

    def finish_after_priority(*args):
        with business.scheduler._transaction() as db:
            business.scheduler._enqueue(db, event_id="priority", kind="resume", at=business.clock.wall_now(),
                                        reason="resume")
        return finish(*args)

    monkeypatch.setattr(host._jev, "_finish_defer", finish_after_priority)
    _tick(business)
    assert host.pump()
    record, = host.jev_shadow_records()
    assert (record["status"], record["host_choice"], record["model_choice"]) == (
        "discarded", "wake_system2", "defer",
    )
    assert host.pump()
    assert not host.pump()
    assert [event["trigger_ids"] for event in _background_turns(host)] == [
        host.decision_records()[1]["trigger_ids"], ["priority"],
    ]
    assert not business.scheduler.pending_wakes()


def test_stale_priority_row_leaves_pure_tick_eligible_and_user_lanes_bypass(runtime):
    business, create = runtime
    _mode(business, "active")
    client = FakeJev()
    host = create(client)
    with business.scheduler._transaction() as db:
        wake_at = business.clock.wall_now() + timedelta(seconds=59)
        business.scheduler._enqueue(db, event_id="stale", kind="recheck", at=wake_at, reason="scheduled_recheck")
        db.execute("UPDATE system2_wakes SET task_id='gone', task_version=1 WHERE event_id='stale'")
    _tick(business)
    assert host.pump()
    assert host.jev_shadow_records()[0]["host_choice"] == "defer"
    assert not _background_turns(host)

    chat = host.submit_user("Any update?", event_id="chat")
    button = host.resolve_proposal("old-proposal", "reject", version=1, event_id="reject")
    assert host.pump() and host.pump() and not host.pump()
    assert len(client.calls) == 1
    assert len(host.engine.turns) == 1 and host.engine.turns[0].admission_id == chat
    assert {event.reply_to_message_id for event in host.ui_events()} == {"chat", "reject"}
    assert host._store.state(button).state == "complete"


def test_live_skip_rolls_back_its_jev_record_if_decision_cannot_commit(runtime):
    business, create = runtime
    _mode(business, "active")
    host = create(FakeJev())
    with host._store.write() as db:
        db.execute("""CREATE TRIGGER fail_defer_receipt BEFORE INSERT ON s2_decisions
            WHEN json_extract(NEW.record,'$.action')='jev_defer'
            BEGIN SELECT RAISE(ABORT, 'Defer receipt rejected'); END""")
    _tick(business)
    assert host.pump()
    assert not host.pump()
    assert len(_background_turns(host)) == 1
    decision, = host.decision_records()
    assert decision["action"] == "quiet"
    assert host.jev_shadow_records() == ()
