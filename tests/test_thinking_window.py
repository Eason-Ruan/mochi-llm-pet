"""Verify recent Thinking history and the pet's read-only entry."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

from PyQt6.QtCore import QRect, QSize

from deskpet.c_ui.thinking_window import place_thinking_window


ROOT = Path(__file__).resolve().parents[1]


def test_placement_stays_on_pet_display_and_avoids_occupied_regions():
    size = QSize(334, 342)
    display = QRect(-1000, -200, 1000, 1000)
    toolbar = QRect(-980, 200, 280, 58)
    bubble = QRect(-988, 89, 296, 60)
    assert place_thinking_window(toolbar, [toolbar, bubble], display, size).left() > bubble.right()

    toolbar = QRect(-290, 200, 280, 58)
    bubble = QRect(-298, 89, 296, 60)
    assert place_thinking_window(toolbar, [toolbar, bubble], display, size).right() < bubble.left()

    display = QRect(-670, -200, 670, 850)
    toolbar = QRect(-500, 100, 280, 58)
    existing_panel = QRect(-506, 163, 292, 70)
    assert place_thinking_window(
        toolbar, [toolbar, existing_panel], display, size,
    ).top() > existing_panel.bottom()
    assert place_thinking_window(
        toolbar, [toolbar, existing_panel], QRect(-670, -200, 670, 700), size,
    ) is None


def test_thinking_replays_verified_stages_and_stops_when_closed():
    code = r'''
from copy import deepcopy
from datetime import datetime, timedelta
from threading import Event, get_ident
from time import monotonic
from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QLabel, QLineEdit, QPushButton, QWidget

from deskpet.c_ui.refine_window import RefinePet
from deskpet.c_ui.thinking_window import ThinkingWindow, _jev_text
from deskpet.i18n import set_language

set_language("en")
app = QApplication([])
app.setQuitOnLastWindowClosed(False)
pet = RefinePet(diagnostics=False, voice_available=False, thinking_available=True, home=QPoint(20, 340))
pet.set_reduce_motion(True)
now = datetime.fromisoformat("2026-12-01T03:52:30+00:00")
def at(seconds):
    return (now + timedelta(seconds=seconds)).isoformat()

run = {
    "id": "focus", "source": "background", "reasons": ["focus_suggestion", "scheduled_recheck"],
    "woke_at": at(-33), "started_at": at(-30), "ended_at": at(-4), "stage": "finished",
    "action": "proposal.offer", "outcome": "pending_display",
    "jev": {"status": "not_applicable"},
    "initial_observation": {"observed_at": at(-34), "state": "available", "activity_kind": "work"},
    "initial_observation_status": "bound",
    "presentation": {"status": "shown", "channel": "pet_card", "shown_at": at(-8)},
    "events": [
        {"stage": "claimed", "at": at(-30)},
        {"stage": "tool_finished", "tool": "context.read", "status": "rejected",
         "error_code": "INVALID_ARGUMENT", "at": at(-21)},
        {"stage": "tool_finished", "tool": "context.read", "status": "applied", "outcome": "committed",
         "observation_read": "current_and_history", "at": at(-17)},
        {"stage": "tool_finished", "tool": "proposal.offer", "status": "pending", "outcome": "pending_display", "at": at(-9)},
        {"stage": "model_reviewed", "at": at(-5)},
        {"stage": "finished", "at": at(-4)},
    ],
}
jev = {
    "id": "tick", "source": "background", "reasons": ["tick"], "woke_at": at(-110),
    "started_at": at(-108), "ended_at": at(-95), "stage": "finished", "outcome": "deferred",
    "next_check_at": at(-30),
    "jev": {"status": "ok", "mode": "shadow", "confidence": .66, "latency_ms": 618,
            "model_choice": "defer", "host_choice": "wake_system2", "host_reason": "low_confidence"},
}
data = {
    "now": at(0), "privacy_token": "generation-one", "desktop_status": "active", "runs": [jev, run],
    "observation": {"status": "fresh", "observed_at": at(-19), "state": "using", "activity_kind": "leisure",
                    "summary": "Reading for fun"},
}
reads = []
block = None
def snapshot(*, review_at=None):
    reads.append(get_ident())
    result = deepcopy(data)
    if review_at is not None:
        seconds = (review_at - now).total_seconds()
        result["review_observation"] = (
            {"status": "fresh", "observed_at": at(-20), "state": "working", "activity_kind": "work",
             "summary": "Editor in use", "state_reason": "sustained_activity"}
            if -20 <= seconds else
            {"status": "fresh", "observed_at": at(-24), "state": "available", "activity_kind": "work",
             "summary": "Earlier editor work", "state_reason": "activity_transition"}
            if -24 <= seconds else
            {"status": "fresh", "observed_at": at(-31), "state": "unknown", "activity_kind": "unknown",
             "summary": None, "state_reason": "insufficient_signals"}
            if seconds == -30 else {"status": "no_data"}
        )
    gate = block
    if gate is not None:
        entered, release = gate
        entered.set()
        assert release.wait(4)
    return result

panel = ThinkingWindow(pet, snapshot, timezone="Asia/Shanghai")
pet.thinking_requested.connect(panel.toggle)
def text(name):
    return panel.findChild(QLabel, "thinking-" + name).text()
def press(name):
    control = panel.findChild(QPushButton, "thinking-" + name)
    assert control.isVisible() and control.isEnabled()
    QTest.mouseClick(control, Qt.MouseButton.LeftButton)
def wait_for(predicate):
    deadline = monotonic() + 4
    while monotonic() < deadline and not predicate():
        QTest.qWait(10)
    assert predicate()

pet.show()
QTest.qWait(550)
assert not reads and panel.isHidden()
assert not panel.findChildren(QLineEdit)
assert all(widget.focusPolicy() == Qt.FocusPolicy.NoFocus for widget in panel.findChildren(QPushButton))
QTest.mouseClick(pet.buttons["thinking"], Qt.MouseButton.LeftButton)
wait_for(lambda: "Turn finished" in text("stage"))
assert len(reads) == 1 and reads[0] != get_ident() and panel.isVisible()
assert "Mochi displayed the focus suggestion." in text("detail")
assert text("wake-reasons") == "Focus follow-up · Scheduled follow-up"
assert text("observation-value") == "11:52:11"
assert text("observation-state") == "● Leisure / Using"
set_language("zh")
panel._render()
assert text("observation-state") == "● 休闲 / 使用中"
set_language("en")
panel._render()
assert text("initial-observation") == "Initial observation 11:51:56"
assert text("jev-value") == "Did not run"
assert not panel.findChild(QPushButton, "thinking-return-live").isVisible()
runs = list(panel._timeline._bars())
assert len(runs) == 2
focus_run, wake_x, duration = runs[1]
assert focus_run["id"] == "focus" and wake_x < duration[0] < duration[1]

# Inspect the actual wake timeline using both its pointer target and arrow controls.
timeline = panel.findChild(QWidget, "thinking-timeline")
QTest.mouseClick(timeline, Qt.MouseButton.LeftButton, pos=QPoint(round(duration[1]), 12))
assert "Review" in text("mode")
press("previous")
assert "Model review finished" in text("stage")
press("previous")
assert "Suggestion displayed" in text("stage")
press("previous")
assert "Awaiting display" in text("stage")
press("previous")
assert text("detail") == "The first read failed. A retry read the recent activity."
assert text("observation-title") == "Observation in review"
wait_for(lambda: text("observation-detail") == "Editor in use")
assert text("observation-state") == "● Work / Using"
set_language("zh")
panel._render()
assert text("observation-state") == "● 工作 / 使用中"
set_language("en")
panel._render()
count = len(reads)
data["observation"]["summary"] = "New activity arrived"
wait_for(lambda: panel._live_snapshot["observation"]["summary"] == "New activity arrived")
assert len(reads) > count
assert text("observation-detail") == "Editor in use"
assert "New activity arrived" not in text("observation-detail")

press("previous")
assert "Tool unsuccessful" in text("stage")
wait_for(lambda: text("observation-detail") == "Earlier editor work")
assert text("observation-value") == "11:52:06"  # Earlier than the latest observation at 11:52:11.
assert text("observation-state") == "● Work / Available"
assert text("observation-reason") == "The activity had just changed."
assert text("initial-observation") == "Initial observation 11:51:56"
press("previous")
wait_for(lambda: text("observation-detail") == "No scene description is available.")
assert text("observation-state") == "● Unknown activity / Unknown state"
assert text("observation-reason") == "There was insufficient evidence to determine the state."
press("previous")
assert "Follow-up scheduled" in text("stage")
wait_for(lambda: text("observation-detail") == "No observation was recorded at the selected time.")
assert text("observation-state") == ""
assert "66% · 618 ms" in text("jev-value")
assert "The host would wake (low confidence)." in text("jev-detail")
assert "System 2 started as usual." in text("jev-detail")

press("return-live")
assert text("observation-title") == "Latest Observation"
assert "New activity arrived" in text("observation-detail")
press("previous")
data["privacy_token"] = "generation-two"
data["observation"] = {"status": "paused"}
panel._refresh()
wait_for(lambda: text("observation-title") == "Latest Observation")
assert text("observation-title") == "Latest Observation"
assert text("observation-detail") == "Observation is paused."
assert "11:51:56" not in text("initial-observation")

run["outcome"] = "failed"
run["effect_outcome"] = "pending_display"
panel._refresh()
wait_for(lambda: "Turn failed" in text("stage"))
assert "Turn failed" in text("stage")
assert "Mochi displayed the focus suggestion." in text("detail")

data["desktop_status"] = "locked"
panel._refresh()
wait_for(panel.isHidden)
assert panel.isHidden() and not pet.buttons["thinking"].property("selected")
count = len(reads)
QTest.qWait(550)
assert len(reads) == count

data["desktop_status"] = "active"
pet.buttons["thinking"].click()
assert panel.isVisible()
pet.show_bubble("Head bubble", on_answer=lambda _: None)
toolbar, occupied = pet.thinking_geometry()
assert all(not panel.geometry().intersects(rect) for rect in occupied)
pet.buttons["collapse"].click()
assert panel.isHidden()

# An old durable decision has its model review time, with no confirmed host end time.
data["runs"] = [{
    "id": "legacy", "source": "background", "reasons": ["tick"], "woke_at": at(-30),
    "ended_at": None, "model_reviewed_at": at(-20), "stage": "finished", "outcome": "quiet",
}]
pet._open_toolbar()
pet.buttons["thinking"].click()
wait_for(lambda: text("stage") == "Completed quietly")
assert len(list(panel._timeline._bars())) == 1
_, wake_x, duration = next(panel._timeline._bars())
assert duration is None
QTest.mouseClick(timeline, Qt.MouseButton.LeftButton, pos=QPoint(round(wake_x), 12))
assert "Queued" in text("stage")
press("next")
assert "Model review finished" in text("stage")
press("next")
assert text("stage") == "Completed quietly"
panel.close()

# Active Jev may apply a defer. A stored result reconstructs the Jev steps and reveals
# the skip only on the finished host decision.
active = {
    "id": "active", "source": "background", "reasons": ["tick"], "woke_at": at(-30),
    "started_at": at(-30), "stage": "claimed",
    "jev": {"mode": "active", "status": "evaluating", "started_at": at(-29)},
}
data["runs"] = [active]
pet.buttons["thinking"].click()
wait_for(lambda: "Jev evaluation started" in text("stage"))
assert text("jev-value") == "Active · Evaluating"
active["jev"].update(status="ok", completed_at=at(-27), model_choice="defer", host_choice="defer",
                     host_reason="no_candidate", confidence=.92, latency_ms=607)
panel._refresh()
wait_for(lambda: "Jev evaluation finished" in text("stage"))
assert text("jev-detail") == "Jev recommended deferring this periodic check."

active.update(stage="finished", action="jev_defer", outcome="jev_deferred", reason_code="jev_defer", ended_at=at(-26))
panel._refresh()
wait_for(lambda: "Deferred by Jev" in text("stage"))
assert text("detail") == "System 2 skipped this periodic check."
assert text("jev-value") == "Active · Defer · 92% · 607 ms"
assert text("jev-detail") == "There was no eligible candidate for this check."
set_language("zh")
panel._render()
assert "Jev 延后" in text("stage")
assert text("detail") == "System 2 跳过了本次例行巡检。"
set_language("en")
press("previous")
press("previous")
assert "Jev evaluation finished" in text("stage")
assert text("jev-detail") == "Jev recommended deferring this periodic check."
press("previous")
assert "Jev evaluation started" in text("stage")
assert text("jev-value") == "Active · Evaluating"
assert "92%" not in text("jev-value")
press("previous")
assert "Wake claimed" in text("stage")
assert text("jev-value") == "No record"

legacy_shadow = deepcopy(active)
legacy_shadow.update(action="quiet", outcome="quiet")
legacy_shadow["jev"].pop("mode")
assert _jev_text(legacy_shadow)[0] == "Shadow · Defer · 92% · 607 ms"
assert "The host would defer" in _jev_text(legacy_shadow)[1]
active.update(action="quiet", outcome="quiet", model_reviewed_at=at(-24), ended_at=at(-23))
active["jev"].update(host_choice="wake_system2", host_reason="defer_cap")
press("return-live")
panel._refresh()
wait_for(lambda: "Completed quietly" in text("stage"))
assert text("jev-value") == "Active · Wake · 92% · 607 ms"
assert text("jev-detail") == "The host required a System 2 check because the consecutive deferral limit was reached."
panel.close()

# A provider already running may finish after close, but it cannot block Qt or restore old data.
data["observation"] = {"status": "fresh", "observed_at": at(-1), "summary": "Stale detail"}
block = (Event(), Event())
pet.buttons["thinking"].click()
wait_for(block[0].is_set)
count = len(reads)
panel._refresh()
assert len(reads) == count
panel.close()
data["observation"]["summary"] = "Current detail"
pet.buttons["thinking"].click()
assert not "Stale detail" in text("observation-detail")
entered, release = block
block = None
release.set()
wait_for(lambda: "Current detail" in text("observation-detail"))
assert "Stale detail" not in text("observation-detail")
panel.close()
pet.close()
'''
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr + result.stdout
