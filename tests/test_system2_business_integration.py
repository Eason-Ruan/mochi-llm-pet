"""Exercise admission, local timing, and Qt presentation against one business database."""

from datetime import datetime, time, timedelta, timezone
import json
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from deskpet.c_ui.desktop_system2 import DesktopSystem2
from deskpet.c_ui.presentation import DesktopPresentation
from deskpet.c_ui.refine_conversation_store import ConversationStore
from deskpet.observation_v2.routes import SYSTEM2, CloudRoute
from deskpet.system2.admission import authorize_tool
from deskpet.system2.host import System2Host
from deskpet.system2.semantic_policy import background_grants
from deskpet.system2.protocol import EngineReply
from deskpet.system2.tools import System2ToolExecutor
from deskpet.work_sessions import PersistentWorkSessionService
from tests.m0.test_desktop_presentation import NotificationProbe, snapshot
from tests.test_system2_tools import LocalBusiness


class ScriptedTurn:
    def __init__(self, callback):
        self.callback = callback

    def run(self, request, invoke):
        self.callback(json.loads(request.input_json), invoke)
        return EngineReply('{"action":"quiet","reason_code":"test"}')

    def close(self):
        pass


@pytest.fixture
def business(tmp_path):
    runtime = LocalBusiness(tmp_path)
    runtime.tasks.delivery.mode = "missing"
    try:
        yield runtime
    finally:
        runtime.close()


def host_for(business, callback):
    gateway = System2ToolExecutor(business.path, items=business.items, phases=business.phases,
                                 settings=business.settings, scheduler=business.scheduler)
    return System2Host(business.path.parent, scheduler=business.scheduler, gateway=gateway,
                       engine=ScriptedTurn(callback), settings_store=business.settings, clock=business.clock,
                       context_reader=business.scheduler.observation, manage_scheduler=False)


def create_reminder(business, title, **rule):
    result = business.tools.execute_local("item.create", {
        "type": "reminder", "title": title, "reminder_rule": rule,
    }, event_id=f"create {title}")
    assert result.status == "applied"
    return result.view


def present_args(item, reason="available"):
    return {"occurrence_ids": [item["occurrence"]["id"]], "reason_code": reason,
            "presentation": {"sound": True}}


def presenter_for(business, *, notifications=None):
    presenter = DesktopPresentation(path=business.path, notifications=notifications,
                                    lock_probe=lambda: False, synthetic=True)
    presenter.ledger.authorize_early = business.scheduler.authorize_qt
    refresh_presenter(presenter, business)
    return presenter


def refresh_presenter(presenter, business):
    presenter.observe(snapshot(business.clock, business.tasks, **business.settings.read().to_dict()))


def test_user_timing_condition_is_stored_and_shared_only_with_candidate_context(business):
    from deskpet.system2.dsh_projection import project_input

    condition = "等我开完会"
    attempts = []
    background = []

    def turn(data, invoke):
        if data["origin"] == "background":
            background.append(data)
            return
        for identity, timing in [("invented", "会议开始前"), ("actual", condition)]:
            attempts.append(invoke("item_create", identity, {
                "type": "reminder", "title": "收衣服", "reminder_rule": {"timing_context": timing},
            }))

    host = host_for(business, turn)
    try:
        host.submit_user(condition + "提醒我收衣服", event_id="condition-reminder")
        assert host.pump()
        assert [result["status"] for result in attempts] == ["rejected", "applied"]
        item, = business.items.list()
        rule = item["rule"]
        assert rule["timing_context"] == condition
        assert all(rule[key] is None for key in ("remind_after", "target_at", "remind_by", "expires_at"))
        assert "timing_context" not in attempts[1]["view"]["rule"]
        business.clock.advance(60)
        business.scheduler.poll()
        assert host.pump()
        payload, = background
        for shared in [False, True]:
            _, projected = project_input(payload, share=shared, origin="background")
            candidate, = projected["context"]["eligible_items"]
            assert candidate["rule"]["has_timing_context"] is True
            assert candidate["rule"].get("timing_context") == (condition if shared else None)
            assert all("timing_context" not in item["rule"] for item in projected["context"]["items"])
        assert not business.tasks.delivery.commands
    finally:
        host.close()


@pytest.mark.parametrize("changed", [None, "route", "consent", "lock", "lock_during_write"])
def test_verified_chat_timing_condition_is_scoped_to_its_candidate_and_recipient(business, changed):
    routes = business.settings.routes
    service = CloudRoute("openai_compatible", "https://test.example/v1", "test-model", "Test")
    route = routes.record_result(routes.configure(SYSTEM2, service), probe=True)
    condition = "等我开完会"
    manual_condition = "等我离开公司"
    create_reminder(business, "手动提醒", timing_context=manual_condition)
    locked = False
    business.scheduler.lock_probe = lambda: locked
    results = []
    later_grants = []

    def lock_at_authorization(db, function, args, authority, *, now):
        nonlocal locked
        if function == "reminder.present":
            locked = True
        return authorize_tool(db, function, args, authority, now=now)

    def turn(data, invoke):
        nonlocal locked
        if data["origin"] == "user":
            result = invoke("item_create", "condition", {
                "type": "reminder", "title": "收衣服", "reminder_rule": {"timing_context": condition},
            })
            assert result["status"] == "applied"
            assert "timing_context" not in result["view"]["rule"]
            return
        candidates = {item["title"]: item for item in data["context"]["eligible_items"]}
        chat, manual = candidates["收衣服"], candidates["手动提醒"]
        if results:
            assert chat["rule"]["has_timing_context"] is True and "timing_context" not in chat["rule"]
            later_grants.append(data["grants"].get("reminder.present"))
            return
        assert chat["rule"]["timing_context"] == condition
        assert manual["rule"]["has_timing_context"] is True and "timing_context" not in manual["rule"]
        assert data["grants"]["reminder.present"]["occurrences"] == [chat["occurrence_id"]]
        if changed == "route":
            replacement = CloudRoute("openai_compatible", "https://other.example/v1", "test-model", "Other")
            routes.record_result(routes.configure(SYSTEM2, replacement, expected=route), probe=True)
        elif changed == "consent":
            enabled = routes.set_permission(SYSTEM2, True, expected=route)
            routes.set_permission(SYSTEM2, False, expected=enabled)
        elif changed == "lock":
            locked = True
        for options in ({}, {"as_of": data["context"]["as_of"]}):
            view = invoke("context_read", f"refresh-{len(options)}", options)["view"]
            refreshed = next(item for item in view["eligible_items"] if item["title"] == "收衣服")
            assert refreshed["rule"]["has_timing_context"] is True
            assert refreshed["rule"].get("timing_context") == (
                condition if not options and changed in (None, "lock_during_write") else None
            )
        results.append(invoke("reminder_present", "present", {
            "occurrence_ids": [chat["occurrence_id"]], "reason_code": "meeting_ended",
            "presentation": {"level": "passive"},
        }))

    host = host_for(business, turn)
    try:
        if changed == "lock_during_write":
            host.gateway.authorization = lock_at_authorization
        host.submit_user(condition + "提醒我收衣服", event_id="chat-condition")
        assert host.pump()
        business.scheduler.poll()
        assert host.pump()
        result, = results
        assert result["status"] == ("applied" if changed is None else "rejected")
        if changed == "lock_during_write":
            assert result["error_code"] == "MODEL_AUTHORIZATION_CHANGED"
        elif changed is not None:
            assert result["error_code"] == "NOT_AUTHORIZED"
        assert bool(business.scheduler.passive_reminders(business.clock.wall_now())) is (changed is None)
        if changed in ("route", "consent"):
            business.clock.advance(60)
            business.scheduler.poll()
            assert host.pump() and later_grants == [None]
    finally:
        host.close()


def test_vague_delay_uses_time_bounds_and_ignores_the_legacy_misclassification(business):
    now = business.clock.wall_now()
    legacy = create_reminder(business, "历史提醒", remind_after=now.isoformat(),
                             remind_by=(now + timedelta(minutes=5)).isoformat(), timing_context="一会儿")
    results = []

    def turn(data, invoke):
        if data["origin"] == "background":
            candidate, = data["context"]["eligible_items"]
            assert candidate["id"] == legacy["id"]
            assert "has_timing_context" not in candidate["rule"]
            assert data["grants"]["reminder.present"]["occurrences"] == [legacy["occurrence"]["id"]]
            return
        for call_id, rule in (("condition-only", {"timing_context": "一会儿"}),
                              ("with-target", {"timing_context": "一会儿", "target_offset_s": 120})):
            results.append(invoke("item_create", call_id, {"type": "reminder", "title": "喝水", "reminder_rule": rule}))

    host = host_for(business, turn)
    try:
        host.submit_user("提醒我一会儿喝水", event_id="vague-delay")
        assert host.pump()
        assert results[0]["error_code"] == "INVALID_ARGUMENT" and results[1]["status"] == "applied"
        new = next(item for item in business.items.list() if item["title"] == "喝水")
        assert datetime.fromisoformat(new["rule"]["target_at"]) == now + timedelta(minutes=2)
        assert "timing_context" not in new["rule"]
        business.scheduler.poll()
        assert host.pump()
        assert business.items.get(legacy["id"])["rule"]["timing_context"] == "一会儿"
    finally:
        host.close()


@pytest.mark.parametrize("withdraw_during_turn", [False, True])
def test_withheld_condition_blocks_model_judgment_and_keeps_deadline(business, withdraw_during_turn):
    route = business.settings.routes.configure(
        SYSTEM2, CloudRoute("openai_compatible", "https://test.example/v1", "test-model", "Test"),
    )
    if withdraw_during_turn:
        route = business.settings.routes.set_permission(SYSTEM2, True, expected=route)
    now = business.clock.wall_now()
    condition = "等我开完会"
    item = create_reminder(business, "提交组会记录", target_at=(now + timedelta(seconds=90)).isoformat(),
                           remind_by=(now + timedelta(seconds=120)).isoformat(), timing_context=condition)
    occurrence = item["occurrence"]["id"]
    results = []

    def turn(data, invoke):
        candidate, = data["context"]["eligible_items"]
        assert candidate["rule"]["has_timing_context"] is True
        assert candidate["rule"].get("timing_context") == (condition if withdraw_during_turn else None)
        if withdraw_during_turn:
            business.settings.routes.set_permission(SYSTEM2, False, expected=route)
        else:
            assert "reminder.present" not in data["grants"]
        results.append(invoke("reminder_present", "try-paint", present_args(item)))
        results.append(invoke("reminder_recheck", "try-estimate", {
            "occurrence_id": occurrence, "window_open_at": (now + timedelta(seconds=30)).isoformat(),
            "window_close_at": (now + timedelta(seconds=85)).isoformat(),
        }))
        results.append(invoke("reminder_recheck", "wait-safely", {
            "occurrence_id": occurrence, "run_at": (now + timedelta(seconds=80)).isoformat(),
        }))

    host = host_for(business, turn)
    try:
        business.scheduler.poll()
        assert host.pump()
        assert [result.get("error_code") for result in results[:2]] == ["NOT_AUTHORIZED", "NOT_AUTHORIZED"]
        assert results[2]["outcome"] == "deferred"
        business.tasks.pump()
        assert not business.tasks.delivery.commands
        business.clock.advance(120)
        business.tasks.pump()
        delivery, = business.tasks.delivery.commands
        assert delivery.reason == "deadline_fallback"
    finally:
        host.close()


@pytest.mark.parametrize("invalidated_at", ["tool", "paint", "sound"])
def test_fresh_observation_is_rechecked_at_each_visible_effect(business, monkeypatch, invalidated_at):
    from PyQt6.QtWidgets import QApplication

    item = create_reminder(business, "喝水")
    business.publish(71)
    business.scheduler.poll()
    results = []

    def turn(data, invoke):
        assert data["context"]["current"]["context_revision"] == 71
        if invalidated_at == "tool":
            business.clock.advance(1)
            business.publish(72, "working")
        results.append(invoke("reminder_present", "show", present_args(item)))

    host = host_for(business, turn)
    try:
        assert host.pump()
        business.tasks.pump()
        if invalidated_at == "tool":
            assert results[0]["error_code"] == "STALE_CONTEXT"
            assert not business.tasks.delivery.commands
            return
        assert results[0]["status"] == "pending"
        early, = business.tasks.delivery.commands
        presenter = presenter_for(business)
        presenter.native = True  # Capture audio requests without a device.
        beeps = []
        monkeypatch.setattr(QApplication, "beep", lambda: beeps.append(True))
        if invalidated_at == "sound":
            assert presenter.permit(early)
        business.clock.advance(1)
        business.publish(72, "working")
        refresh_presenter(presenter, business)
        if invalidated_at == "paint":
            assert not presenter.permit(early)
            assert not presenter.ledger.rows()
        else:
            # A prior paint is a fact, but the subsequent sound is a new effect.
            assert presenter.painted([early]) == [early]
            assert [row["state"] for row in presenter.ledger.rows()] == ["painted"]
        assert not beeps

        due = business.clock.wall_now()
        create_reminder(business, "准点开会", remind_after=due.isoformat(), remind_by=due.isoformat())
        business.tasks.pump()
        hard = business.tasks.delivery.commands[-1]
        assert hard.reason in {"hard_due", "deadline_fallback"}
        refresh_presenter(presenter, business)
        assert presenter.permit(hard)
    finally:
        host.close()


def test_legacy_ready_urgent_reminder_takes_the_shared_slot_before_proposal(business, monkeypatch):
    monkeypatch.setenv("MOCHI_SYSTEM2_SEMANTIC_BACKGROUND", "0")
    business.auto_adjust()
    ordinary = create_reminder(business, "喝水")
    due = (business.clock.wall_now() + timedelta(minutes=1)).isoformat()
    urgent = create_reminder(business, "会前接耳机", remind_by=due)
    business.publish(71)
    business.scheduler.poll()
    results = {}

    def turn(data, invoke):
        assert [item["title"] for item in data["context"]["eligible_items"]] == ["会前接耳机", "喝水"]
        results["ordinary"] = invoke("reminder_present", "ordinary", present_args(ordinary))
        results["proposal"] = invoke("proposal_offer", "proposal", {
            "function": "phase.start", "args": {"planned_duration_s": 1500}, "display_text": "现在开始专注？",
        })
        results["urgent"] = invoke("reminder_present", "urgent", present_args(urgent))

    host = host_for(business, turn)
    try:
        assert host.pump()
        assert results["ordinary"]["status"] == "rejected"
        assert results["proposal"]["status"] == "pending" and not results["proposal"].get("delivery_id")
        assert results["urgent"]["status"] == "pending" and results["urgent"]["delivery_id"]
        business.tasks.pump()
        queued, = business.tasks.delivery.commands
        assert queued.delivery_id == results["urgent"]["delivery_id"]
        presenter = presenter_for(business)
        assert presenter.permit(queued)
        assert presenter.painted([queued]) == [queued]
    finally:
        host.close()

    # Reopen the authority and re-publish while the user remains available.
    business.clock.advance(1)
    latest = business.publish(72)
    gateway = business.gateway()
    retried = gateway.execute("reminder.present", present_args(ordinary) | {
        "expected_version": ordinary["version"],
    }, business.authority("after restart", origin="agent", snapshot=latest))
    assert retried.status == "rejected"
    assert len(business.tasks.delivery.commands) == 1
    assert len(gateway.pending_proposals()) == 1


@pytest.mark.parametrize("permit_taken", [False, True])
def test_legacy_restarted_presenter_preserves_a_slot_when_effect_is_unknown(business, permit_taken, monkeypatch):
    monkeypatch.setenv("MOCHI_SYSTEM2_SEMANTIC_BACKGROUND", "0")
    first = create_reminder(business, "喝水")
    second = create_reminder(business, "起身走动")
    current = business.publish(71)
    result = business.command("reminder.present", present_args(first) | {
        "expected_version": first["version"],
    }, "first display", origin="agent", snapshot=current)
    assert result.status == "pending"
    business.tasks.pump()
    queued, = business.tasks.delivery.commands
    if permit_taken:
        assert presenter_for(business).permit(queued)

    business.clock.advance(1)
    latest = business.publish(72)
    assert latest["opportunity_id"] == current["opportunity_id"]
    restarted = presenter_for(business)
    assert [row["state"] for row in restarted.ledger.rows()] == (["unknown"] if permit_taken else [])
    assert not restarted.permit(queued)
    business.scheduler.poll()
    next_result = business.command("reminder.present", present_args(second) | {
        "expected_version": second["version"],
    }, "next display", origin="agent", snapshot=latest)
    assert next_result.status == ("rejected" if permit_taken else "pending")


def test_legacy_rechecks_estimated_window_without_changing_absolute_target(business, monkeypatch):
    monkeypatch.setenv("MOCHI_SYSTEM2_SEMANTIC_BACKGROUND", "0")
    start = business.clock.wall_now()

    def at(seconds):
        return (start + timedelta(seconds=seconds)).isoformat()

    item = create_reminder(business, "联系组员确认会议", target_at=at(120), remind_after=at(30),
                           remind_by=at(180), expires_at=at(300), timezone="Asia/Shanghai")
    occurrence = item["occurrence"]["id"]
    assert item["occurrence"]["window_open_at"] is None

    results = []

    def turn(data, invoke):
        assert not data["context"]["eligible_items"]
        recheck, = data["context"]["recheck_items"]
        assert recheck["occurrence"]["id"] == occurrence
        assert "reminder.present" not in data["grants"]
        if "window_estimate" in data["event"]["trigger_reasons"]:
            bounds = {"window_open_at": at(15), "window_close_at": at(60)}
        else:
            assert "window_close" in data["event"]["trigger_reasons"]
            bounds = {"window_open_at": at(130), "window_close_at": at(300)}
        results.append(invoke("reminder_recheck", "estimate", {"occurrence_id": occurrence, **bounds}))

    host = host_for(business, turn)
    try:
        business.scheduler.poll()
        assert host.pump()
        estimated = results[0]["view"]
        assert results[0]["status"] == "applied"
        assert estimated["version"] == item["version"] + 1
        assert estimated["occurrence"]["id"] == occurrence
        assert estimated["rule"]["version"] == item["rule"]["version"]
        assert estimated["occurrence"]["window_open_at"] == at(30)
        assert estimated["occurrence"]["window_close_at"] == at(60)

        business.clock.advance(45)
        current = business.publish(71)
        assert current["eligible_items"][0]["id"] == item["id"]
        queued_result = business.command("reminder.present", present_args(estimated) | {
            "expected_version": estimated["version"],
        }, "early show", origin="agent", snapshot=current)
        assert queued_result.status == "pending"
        business.tasks.pump()
        old, = business.tasks.delivery.commands
        edited = business.tools.execute_local("item.update", {
            "id": item["id"], "expected_version": estimated["version"], "patch": {"title": "约组员开会"},
        }, event_id="edit reminder title").view
        assert edited["rule"] == estimated["rule"]
        assert not presenter_for(business).permit(old)

        business.clock.advance(15)
        business.scheduler.poll()
        business.tasks.pump()
        assert host.pump()
        assert results[1]["status"] == "applied"
        assert len(business.tasks.delivery.commands) == 1
        revised = results[1]["view"]
        assert revised["occurrence"]["window_open_at"] == at(130)
        assert revised["occurrence"]["window_close_at"] == at(180)
        assert {key: revised["rule"][key] for key in ("target_at", "remind_after", "remind_by", "expires_at", "timezone")} == {
            key: item["rule"][key] for key in ("target_at", "remind_after", "remind_by", "expires_at", "timezone")
        }
        assert revised["occurrence"]["id"] == occurrence

        exact = business.tools.execute_local("reminder.configure", {
            "item_id": item["id"], "expected_version": revised["version"],
            "rule": {"target_at": at(120), "remind_after": at(120), "remind_by": at(120)},
        }, event_id="explicit exact change")
        assert exact.status == "applied" and exact.view["occurrence"]["id"] != occurrence
        business.clock.advance(60)
        business.tasks.pump()
        old, hard = business.tasks.delivery.commands
        assert hard.reason == "hard_due" and hard.requested_at.isoformat() == at(120)
        presenter = presenter_for(business)
        assert presenter.permit(hard) and not presenter.permit(old)
    finally:
        host.close()


@pytest.mark.parametrize(("message", "fields"), [
    ("15点左右提醒我喝水", ("target_at",)),
    ("15 点以后提醒我喝水", ("remind_after",)),
    ("最迟 15 点提醒我喝水", ("remind_by",)),
    ("15:00整点提醒我喝水", ("remind_after", "remind_by")),
    ("只在今天有空时提醒我喝水", ("expires_at",)),
])
def test_chat_accepts_the_models_typed_reminder_times(business, message, fields):
    zone = ZoneInfo("Asia/Shanghai")
    today = business.clock.wall_now().astimezone(zone).date()
    due = datetime.combine(today, time(15), tzinfo=zone)
    if fields == ("expires_at",):
        due = datetime.combine(today + timedelta(days=1), time.min, tzinfo=zone)
    expected = due.astimezone(timezone.utc).isoformat()
    results = []

    def turn(data, invoke):
        assert "item.create" in data["grants"]
        reminder = {"type": "reminder", "title": "喝水"}
        assert data["user_intent"]["utterance"] == message
        results.append(invoke("item_create", "omitted", reminder))
        results.append(invoke("item_create", "explicit", reminder | {
            "reminder_rule": dict.fromkeys(fields, expected),
        }))

    host = host_for(business, turn)
    try:
        host.submit_user(message)
        assert host.pump()
        assert results[0]["error_code"] == "INVALID_ARGUMENT"
        assert results[1]["status"] == "applied"
        rule = results[1]["view"]["rule"]
        assert rule["timezone"] == "Asia/Shanghai"
        for name in ("remind_after", "target_at", "remind_by", "expires_at"):
            stored = datetime.fromisoformat(rule[name]) if rule[name] is not None else None
            assert stored == (due if name in fields else None)
        assert len(business.tasks.list_tasks()) == 1
    finally:
        host.close()


@pytest.mark.parametrize(("request_text", "title", "minutes"), [
    ("一分钟后提醒我喝水", "喝水", 1),
    ("过十分钟提醒我去上厕所", "去上厕所", 10),
    ("请过１０分钟后准时提醒我起身。", "起身", 10),
])
def test_chat_relies_on_the_model_but_anchors_reminders_to_the_user_event(business, request_text, title, minutes):
    seen = []

    def turn(data, invoke):
        text = data["user_intent"]["utterance"]
        seen.append(text)
        if text == request_text:
            offset = minutes * 60
            result = invoke("item_create", "relative", {"type": "reminder", "title": title, "reminder_rule": {
                "remind_after_offset_s": offset, "remind_by_offset_s": offset,
            }})
            assert result["status"] == "applied"

    host = host_for(business, turn)
    try:
        start = business.clock.wall_now()
        host.submit_user(request_text, event_id="relative-reminder")
        business.clock.advance(3)
        assert host.pump()
        task, = business.tasks.list_tasks()
        due = start + timedelta(minutes=minutes)
        assert task.draft.content == title
        assert task.draft.mode == "hard"
        assert task.draft.opens_at == task.draft.hard_deadline == due

        host.submit_user("你现在有权限吗", event_id="capability-question")
        assert host.pump()
        assert seen == [request_text, "你现在有权限吗"]
        assert len(business.tasks.list_tasks()) == 1

        business.clock.advance((due - business.clock.wall_now()).total_seconds())
        business.tasks.pump()
        delivery, = business.tasks.delivery.commands
        assert delivery.reason == "hard_due" and delivery.requested_at == due
    finally:
        host.close()


@pytest.mark.parametrize(("status", "state", "opportunity", "allowed"), [
    ("no_data", "unknown", None, False),
    ("expired", "available", "break", False),
    ("fresh", "working", "break", False),
    ("fresh", "available", None, False),
    ("fresh", "available", "break", True),
])
def test_legacy_background_pet_presentation_requires_a_current_opportunity(status, state, opportunity, allowed, monkeypatch):
    monkeypatch.setenv("MOCHI_SYSTEM2_SEMANTIC_BACKGROUND", "0")
    grants = background_grants({
        "eligible_items": [], "enabled_settings": {}, "current_status": status,
        "current": {"state": state}, "opportunity_id": opportunity,
    })
    assert ("pet.present" in grants) == allowed


@pytest.mark.parametrize(("message", "mode"), [
    ("推迟五分钟", "flexible_target"),
    ("五分钟内别提醒", "no_earlier"),
    ("五分钟后准时", "exact"),
])
def test_chat_snooze_uses_the_tool_mode_and_durable_user_event_time(business, monkeypatch, message, mode):
    original_due = business.clock.wall_now() + timedelta(minutes=1)
    item = create_reminder(business, "喝水", remind_after=original_due.isoformat(), remind_by=original_due.isoformat())
    occurrence = item["occurrence"]["id"]
    results = []

    def turn(data, invoke):
        assert "reminder.snooze" in data["grants"]
        assert datetime.fromisoformat(data["event"]["at"]) == submitted_at
        business.clock.advance(12)
        assert data["user_intent"]["utterance"] == message
        correct = {"occurrence_id": occurrence, "delay_s": 300, "mode": mode}
        results.append(invoke("reminder_snooze", "model clock", correct | {"snoozed_at": original_due.isoformat()}))
        results.append(invoke("reminder_snooze", "correct mode", correct))
        assert invoke("reminder_snooze", "correct mode", correct) == results[-1]

    host = host_for(business, turn)
    try:
        chat = ConversationStore(business.path)
        desktop = SimpleNamespace(chat=chat, env=business, host=host)
        monkeypatch.setattr("deskpet.c_ui.refine_conversation_store.datetime",
                            SimpleNamespace(now=lambda _: business.clock.wall_now()))
        submitted_at = business.clock.wall_now()
        chat.queue_turn("snooze message", message, {"selected_ref": {"kind": "item", "id": item["id"]}})
        business.clock.advance(3)
        DesktopSystem2.pump(desktop)
        assert host.pump()
        assert results[0]["error_code"] == "INVALID_ARGUMENT"
        assert results[1]["status"] == "applied"
        updated = results[1]["view"]
        assert updated["occurrence"]["id"] != occurrence
        assert updated["version"] == item["version"] + 1
        assert datetime.fromisoformat(updated["occurrence"]["last_snoozed_at"]) == submitted_at
        receipt = business.gateway().get_result(results[1]["call_id"])
        assert receipt.status == "applied" and receipt.actual_version == updated["version"]
        assert receipt.view["rule"] == updated["rule"] and receipt.view["occurrence"] == updated["occurrence"]
        rule = updated["rule"]
        when = submitted_at + timedelta(minutes=5)
        actual = {name: datetime.fromisoformat(rule[name]) if rule[name] is not None else None
                  for name in ("remind_after", "target_at", "remind_by")}
        assert actual == {
            "remind_after": None if mode == "flexible_target" else when,
            "target_at": None if mode == "no_earlier" else when,
            "remind_by": when if mode == "exact" else None,
        }
        business.clock.advance((original_due - business.clock.wall_now()).total_seconds())
        business.tasks.pump()
        assert not business.tasks.delivery.commands
        business.clock.advance((when - original_due).total_seconds())
        business.tasks.pump()
        assert [command.reason for command in business.tasks.delivery.commands] == (["hard_due"] if mode == "exact" else [])
    finally:
        host.close()


@pytest.mark.parametrize("scheduled_before_queue", [False, True])
def test_legacy_keeps_os_owner_at_deadline_across_qt_restart_and_content_edit(business, scheduled_before_queue, monkeypatch):
    monkeypatch.setenv("MOCHI_SYSTEM2_SEMANTIC_BACKGROUND", "0")
    business.settings.update(expected_version=0, allow_system_notifications=True)
    due = business.clock.wall_now() + timedelta(minutes=2)
    item = create_reminder(business, "准时服药", remind_by=due.isoformat())
    current = business.publish(71)
    notifications = NotificationProbe()
    if scheduled_before_queue:
        presenter_for(business, notifications=notifications)

    request = present_args(item) | {"expected_version": item["version"]}
    result = business.command("reminder.present", request, "early attempt", origin="agent", snapshot=current)
    assert result.status == "pending"
    business.tasks.pump()
    presenter = presenter_for(business, notifications=notifications)
    row, = presenter.ledger.rows()
    assert row["state"] == "scheduled" and row["delivery_id"] == result.delivery_id
    assert len(notifications.submissions) == 1 and not notifications.removals
    queued = business.tasks.delivery.commands
    assert bool(queued) is not scheduled_before_queue
    assert all(not presenter.permit(command) for command in queued)

    business.clock.advance(2)
    changed = business.tools.execute_local("item.update", {
        "id": item["id"], "expected_version": item["version"], "patch": {"title": "晚上服药"},
    }, event_id="edit OS-owned title")
    assert changed.status == "applied" and changed.view["occurrence"]["id"] == item["occurrence"]["id"]
    refresh_presenter(presenter, business)
    assert [record["state"] for record in presenter.ledger.rows()] == ["scheduled"]
    assert not notifications.removals and len(notifications.submissions) == 1

    business.clock.advance(118)
    notifications.pending.remove(row["os_id"])
    notifications.delivered.add(row["os_id"])
    for _ in range(2):
        business.scheduler.poll()
        business.tasks.pump()
        restarted = presenter_for(business, notifications=notifications)
        assert [row["state"] for row in restarted.ledger.rows()] == ["delivered"]
        assert not notifications.removals
        assert len(notifications.submissions) == 1
        assert all(not restarted.permit(command) for command in business.tasks.delivery.commands)
        task = business.tasks.get(item["id"])
        assert task.displayed_at is None and task.acknowledged_at is None


@pytest.mark.parametrize("archive_first", [False, True])
def test_habit_archive_and_transition_at_same_time_use_commit_order(business, archive_first):
    habit = business.tools.execute_local("habit.create", {
        "title": "论文", "behavior": {"focus_s": 20, "short_break_s": 10,
                                      "auto_start_break": True, "auto_start_focus": True},
    }, event_id="create habit")
    assert habit.status == "applied"
    began = business.tools.execute_local("phase.start", {
        "habit_id": habit.view["id"], "expected_habit_version": habit.actual_version,
    }, event_id="begin habit")
    assert began.status == "applied"
    business.clock.advance(20)
    rest = business.phases.current_phase()
    assert rest.kind == "short_break"

    other = PersistentWorkSessionService(path=business.path, clock=business.clock, settings_store=business.settings)
    try:
        business.clock.advance(10)
        if not archive_first:
            other.pump()
        archived = business.tools.execute_local("habit.archive", {
            "id": habit.view["id"], "expected_version": habit.actual_version,
        }, event_id="archive habit")
        assert archived.status == "applied"
        other.pump()

        restarted = PersistentWorkSessionService(path=business.path, clock=business.clock,
                                                 settings_store=business.settings)
        try:
            phases = restarted.list_phases()
            assert len(phases) == (2 if archive_first else 3)
            assert [phase.state for phase in phases[:2]] == ["elapsed", "elapsed"]
            if not archive_first:
                assert phases[2].state == "running" and phases[2].source == "habit"
                business.clock.advance(20)
                assert restarted.current_phase().state == "elapsed"
                assert len(restarted.list_phases()) == 3
        finally:
            restarted.close()
    finally:
        other.close()
