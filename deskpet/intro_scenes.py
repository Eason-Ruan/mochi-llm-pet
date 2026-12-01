"""Deterministic Intro views built with the desktop widgets and an isolated demo profile."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from PyQt6.QtCore import QPoint, QRect
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from deskpet.c_ui.model_setup import ModelSetupDialog
from deskpet.c_ui.refine_chat import RefineChat
from deskpet.c_ui.refine_conversation_store import ConversationStore
from deskpet.c_ui.refine_delivery import RefineDeliveryMixin
from deskpet.c_ui.refine_panels import RefineReminders, RefineSettings, RefineWork
from deskpet.c_ui.refine_proposals import ProposalCard
from deskpet.c_ui.refine_style import DetailPanel
from deskpet.c_ui.refine_window import RefinePet
from deskpet.c_ui.reminder import ReminderPanel
from deskpet.c_ui.settings import SettingsPanel
from deskpet.c_ui.thinking_window import ThinkingWindow, _WIDTH as THINKING_WIDTH
from deskpet.c_ui.work_panel import PhasePanel
from deskpet.desktop_profile import save_desktop_language
from deskpet.i18n import Language, language, set_language, tr
from deskpet.settings import Settings, SettingsStore


DEMO_NOW = datetime.fromisoformat("2026-11-23T14:30:00+08:00")
DEMO_ZONE = "Asia/Hong_Kong"
REPORT = "demo-report"
WATER = "demo-water"


@dataclass(frozen=True)
class IntroScene:
    id: str
    section: str
    title: str
    description: str
    build: Callable[[], QWidget | tuple[QWidget, ...]]


def _at(*, minutes=0, seconds=0):
    return (DEMO_NOW + timedelta(minutes=minutes, seconds=seconds)).isoformat()


def _ignore(*_args, **_kwargs):
    return None


def _report_title():
    return tr("提交项目初稿", "Send the draft")


def _water_title():
    return tr("起身喝水", "Get up and drink water")


def _focus_title():
    return tr("整理项目反馈", "Organize project feedback")


def _focus_suggestion():
    return tr("要用 25 分钟整理项目反馈吗？", "Spend 25 minutes organizing project feedback?")


def _tasks():
    return [
        {
            "task_id": REPORT,
            "version": 1,
            "occurrence": 1,
            "status": "registered",
            "displayed_at": None,
            "draft": {
                "content": _report_title(),
                "description": tr("发送前请检查第三页的图表。", "Check the chart on page three before sending."),
                "item_type": "issue",
                "mode": "hard",
                "timezone": DEMO_ZONE,
                "remind_after": _at(minutes=30),
                "target_at": _at(minutes=30),
                "remind_by": _at(minutes=30),
                "sound": True,
            },
        },
        {
            "task_id": WATER,
            "version": 1,
            "occurrence": 1,
            "status": "registered",
            "displayed_at": _at(),
            "draft": {
                "content": _water_title(),
                "item_type": "reminder",
                "mode": "soft",
                "timezone": DEMO_ZONE,
                "remind_after": _at(minutes=-10),
                "target_at": _at(),
                "remind_by": _at(minutes=20),
                "reminder_enabled": True,
            },
        },
    ]


def _pet(*, proposals=0):
    pet = RefinePet(
        diagnostics=False, voice_available=False, thinking_available=True,
        native_thinking_control=False, home=QPoint(18, 170),
    )
    pet.set_reduce_motion(True)
    pet.set_status(2, None, "typing")
    pet.set_proposal_count(proposals)
    return pet


def _reminder_list():
    panel = RefineReminders(timezone=DEMO_ZONE, respond=_ignore, customize=_ignore, busy=lambda _: False)
    panel.add_manage_action(tr("管理提醒", "Manage"), _ignore)
    panel.render_snapshot({"now": _at(), "tasks": _tasks()}, actionable={(WATER, 1)})
    return panel


def _settle_layout(panel):
    # Rendering a hidden widget resolves stylesheet metrics and scroll geometry.
    panel.adjustSize()
    panel.grab(QRect(0, 0, 1, 1))


def _fit_scroll_panel(panel, scroll, *, reveal=None):
    _settle_layout(panel)
    contents = scroll.widget()
    height = max(contents.sizeHint().height(), contents.layout().totalHeightForWidth(scroll.viewport().width()))
    if reveal is None:
        scroll.setFixedHeight(height)
    else:
        contents.setMinimumHeight(height)
        scroll.setFixedHeight(reveal.height() + 6)
    _settle_layout(panel)
    if reveal is not None:
        scroll.verticalScrollBar().setValue(reveal.y())


def _reminder_details(*, add=False):
    reminder = ReminderPanel(submit=_ignore, advanced=True, timezone=DEMO_ZONE)
    panel = DetailPanel(tr("提醒事项", "Reminders"), reminder, _ignore)
    reminder.render_snapshot({"now": _at(), "tasks": [] if add else _tasks()})
    if add:
        reminder.content.setText(tr("给植物浇水", "Water the plants"))
        reminder.description.setText(tr("窗台上的两盆", "The two pots on the windowsill"))
        editor = reminder.times["exact"]
        editor.load(_at(minutes=90), DEMO_NOW, required=True)
        editor.changed.emit()
    else:
        reminder.tasks.setCurrentRow(0)
    panel.set_height_limit(540)
    _fit_scroll_panel(panel, panel._scroll, reveal=None if add else reminder.management_card)
    return panel


def _phase_snapshot(kind):
    focus = kind == "focus"
    phase = {
        "id": f"demo-{kind}",
        "version": 1,
        "kind": kind,
        "state": "running",
        "title": _focus_title() if focus else tr("短休息", "Short break"),
        "description": tr("将反馈分成必改与可选。", "Sort feedback into required and optional changes.") if focus else "",
        "remaining_s": 1122 if focus else 187,
        "planned_duration_s": 1500 if focus else 300,
        "primary_issue_id": REPORT if focus else None,
    }
    return {
        "now": _at(),
        "tasks": _tasks(),
        "active_phase": phase,
        "phase_defaults": {"default_focus_s": 1500, "default_break_s": 300, "link_issues": True},
    }


def _phase_panel(kind):
    timer = PhasePanel(submit=_ignore, timezone=DEMO_ZONE)
    panel = DetailPanel(tr("专注与回顾", "Focus & review"), timer, _ignore)
    timer.render_snapshot(_phase_snapshot(kind))
    panel.set_height_limit(530)
    _fit_scroll_panel(panel, panel._scroll)
    return panel


def _work_review():
    panel = RefineWork()
    panel.add_manage_action(tr("管理计时", "Manage timer"), _ignore, below_title=language() == "en")
    session = {
        "state": "ended",
        "goal": _focus_title(),
        "remaining_s": 0,
        "duration_s": 1500,
        "task_id": REPORT,
        "confirmed_outcomes": [tr("归类了 8 条项目反馈。", "Sorted eight pieces of feedback.")],
        "next_steps": [tr("补齐第三页的图表。", "Finish the chart on page three.")],
    }
    panel.render_snapshot({"tasks": _tasks(), "sessions": [session]})
    return panel


def _chat(directory):
    store = ConversationStore(directory / "conversation.sqlite3")
    request = tr("下午 3 点提醒我提交项目初稿。", "Remind me at 3 PM to send the draft.")
    turn_id = "intro-reminder-turn"
    store.queue_turn(turn_id, request, {})
    store.record_answer("intro-reminder-answer", turn_id, parts=(
        {"source": "program", "text": tr("已登记 · 今天 15:00 · 提交项目初稿",
                                        "Scheduled · Today at 15:00 · Send the draft")},
        {"source": "model", "text": tr("到点我会提醒你。", "I’ll remind you at 3 PM.")},
    ))
    chat = RefineChat(_ignore, lambda: {}, store=store, preferred_height=320)
    _settle_layout(chat)
    return chat


def _proposal_menu():
    pet = _pet(proposals=1)
    panel = ProposalCard(_ignore, _ignore)
    panel.refresh([{
        "id": "intro-proposal",
        "version": 1,
        "function": "phase.start",
        "args": {"kind": "focus", "title": _focus_title(), "planned_duration_s": 1500},
        "display_text": _focus_suggestion(),
    }])
    chat = RefineChat(_ignore, lambda: {}, system2=_ignore, proposal_card=panel)
    chat.refresh_proposals()
    _settle_layout(chat)
    return pet, chat


class _IntroSettingsPanel(SettingsPanel):
    _configure_models = _ignore
    _configure_route = _ignore
    _verify_route = _ignore

    def _render_screen_recording(self, *, request=False):
        if self._screen_recording_status is not None:
            self._screen_recording_status.setText(tr(
                "屏幕录制权限 · 演示", "Screen recording access · Demo",
            ))


def _settings_store(directory, selected):
    save_desktop_language(directory, selected)
    return SettingsStore(
        directory / "settings.sqlite3",
        initial_settings=Settings(
            auto_adjust=True, allow_system_notifications=True, jev_mode="shadow",
        ),
    )


def _settings(directory, selected, view):
    store = _settings_store(directory, selected)
    panel = _IntroSettingsPanel(
        store, sound_preview=_ignore, refresh_notification_permission=_ignore,
        notification_status=lambda: tr("系统通知可用 · 演示", "System notifications available · Demo"),
    )
    back = QPushButton(tr("返回摘要", "Back to summary"))
    back.setObjectName("refine-back-to-summary")
    panel.body.itemAt(0).layout().addWidget(back)
    headings = {
        "general": (tr("语言", "Language"), tr("专注与休息", "Focus and breaks"), tr("习惯", "Habits")),
        "delivery": (tr("Jev 后台判断", "Jev background decisions"), tr("桌宠与通知", "Pet and notifications")),
        "observation": (tr("模型与隐私", "Models and privacy"),),
    }[view]
    for index in range(panel._sections.count()):
        card = panel._sections.itemAt(index).widget()
        if card is not None:
            heading = card.layout().itemAt(0).widget()
            card.setVisible(heading.text() in headings)
    _fit_scroll_panel(panel, panel._scroll)
    return panel


def _settings_summary():
    panel = RefineSettings(voice_available=False)
    panel.add_manage_action(tr("更多设置", "More settings"), _ignore)
    return panel


def _model_setup(directory, selected):
    dialog = ModelSetupDialog(_settings_store(directory, selected).routes)
    dialog.buttons.accepted.disconnect()
    dialog._save_button.setEnabled(False)
    for form in dialog.forms.values():
        form.selected.toggled.disconnect(dialog._update_save_button)
    return dialog


def _thinking_data():
    previous = {
        "id": "intro-previous",
        "source": "background",
        "reasons": ["tick"],
        "woke_at": _at(seconds=-126),
        "started_at": _at(seconds=-121),
        "ended_at": _at(seconds=-108),
        "stage": "finished",
        "outcome": "deferred",
        "next_check_at": _at(seconds=-43),
        "jev": {"status": "ok", "mode": "shadow", "confidence": .78, "latency_ms": 412,
                "model_choice": "defer", "host_choice": "wake_system2", "host_reason": "shadow"},
    }
    recent = {
        "id": "intro-focus",
        "source": "background",
        "reasons": ["focus_suggestion", "scheduled_recheck"],
        "woke_at": _at(seconds=-49),
        "started_at": _at(seconds=-45),
        "ended_at": _at(seconds=-9),
        "stage": "finished",
        "action": "proposal.offer",
        "outcome": "pending_display",
        "jev": {"status": "not_applicable"},
        "initial_observation": {"observed_at": _at(seconds=-53), "state": "available", "activity_kind": "work"},
        "initial_observation_status": "bound",
        "presentation": {"status": "shown", "channel": "pet_card", "shown_at": _at(seconds=-16)},
        "events": [
            {"stage": "claimed", "at": _at(seconds=-45)},
            {"stage": "tool_finished", "tool": "context.read", "status": "applied", "outcome": "committed",
             "observation_read": "current_and_history", "at": _at(seconds=-36)},
            {"stage": "tool_finished", "tool": "proposal.offer", "status": "pending", "outcome": "pending_display",
             "at": _at(seconds=-19)},
            {"stage": "model_reviewed", "at": _at(seconds=-11)},
        ],
    }
    return {
        "now": _at(),
        "privacy_token": "intro-fixture",
        "desktop_status": "active",
        "runs": [previous, recent],
        "observation": {"status": "fresh", "observed_at": _at(seconds=-6), "state": "working",
                        "activity_kind": "work", "state_reason": "sustained_activity",
                        "summary": tr("正在文档中整理项目反馈。", "Organizing project feedback in a document.")},
    }


def _thinking(*, review=False):
    pet = _pet()
    data = _thinking_data()
    panel = ThinkingWindow(pet, lambda **_kwargs: data, timezone=DEMO_ZONE)
    panel._install_snapshot(data)
    if review:
        index = next(index for index, step in enumerate(panel._steps) if step.tool == "context.read")
        panel._freeze(index)
        panel._review_observation = {
            "status": "fresh", "observed_at": _at(seconds=-41), "state": "available",
            "activity_kind": "work", "state_reason": "activity_transition",
            "summary": tr("项目反馈文档已打开。", "The project feedback document was open."),
        }
        panel._render()
    panel.setFixedSize(THINKING_WIDTH, max(320, panel.layout().totalHeightForWidth(THINKING_WIDTH)))
    return panel


def _head_bubble(kind):
    pet = _pet()
    pet.buttons["collapse"].click()
    if kind == "focus":
        pet.show_bubble(
            _focus_suggestion(), _ignore, on_dismiss=_ignore,
            answer_labels=(tr("接受", "Accept"), tr("拒绝", "Reject")),
        )
    else:
        content = _report_title() if kind == "enhanced" else _water_title()
        if kind == "enhanced":
            pet.set_reduce_motion(False)
            pet.timer.stop()
            pet.apply_motion_intent("stay", "look_up")
            pet._motion_pose.stop()
        pet.show_bubble(
            tr("提醒：{content}", "Reminder: {content}").format(content=content), _ignore,
            on_dismiss=_ignore, answer_labels=RefineDeliveryMixin._reminder_answer_labels(True),
        )
    return pet


def _notification_preview():
    banner = QFrame()
    banner.setObjectName("intro-native-preview")
    banner.setStyleSheet("""
        QFrame#intro-native-preview { background: #f7f7fa; border: 1px solid #d3d3dc; border-radius: 16px; }
        QLabel { color: #272730; background: transparent; }
        QPushButton { background: #e9e9ee; color: #272730; border: 0; padding: 5px 10px; border-radius: 7px; }
    """)
    banner.setFixedWidth(335)
    layout = QVBoxLayout(banner)
    layout.setContentsMargins(14, 12, 14, 13)
    layout.setSpacing(6)
    caption = QLabel(tr("Mochi · 系统通知预览", "Mochi · System notification preview"))
    caption.setStyleSheet("color: #555563; font-size: 11px;")
    layout.addWidget(caption)
    notification = QLabel(_report_title())
    notification.setStyleSheet("font-size: 15px; font-weight: 600;")
    layout.addWidget(notification)
    actions = QHBoxLayout()
    for title in (tr("确认收到", "Acknowledge"), tr("5 分钟后提醒", "Snooze 5 minutes")):
        actions.addWidget(QPushButton(title))
    actions.addStretch()
    layout.addLayout(actions)
    return banner


def get_scenes(selected: Language, directory: Path) -> list[IntroScene]:
    """Describe the gallery, deferring Qt widget creation until each scene is rendered."""
    set_language(selected)
    home = tr("桌面小猫", "Desktop pet")
    reminders = tr("提醒事项", "Reminders")
    work = tr("专注与回顾", "Focus & review")
    chat = tr("对话", "Chat")
    settings = tr("设置与模型", "Settings and models")
    thinking = "Thinking"
    delivery = tr("提醒和提议渠道", "Reminder and proposal channels")

    def scene(id, section, title, description, build):
        return IntroScene(id, section, tr(*title), tr(*description), build)

    return [
        scene("desktop-home", home, ("桌面小猫与菜单", "Desktop pet and menu"),
              ("从小猫的菜单打开提醒、专注、对话和设置。", "Open reminders, focus, chat, and settings from the cat’s menu."),
              _pet),
        scene("reminders-list", reminders, ("提醒列表", "Reminders list"),
              ("查看已登记的提醒，直接确认或推迟待处理的提醒。", "See scheduled reminders and acknowledge or snooze pending ones."),
              _reminder_list),
        scene("reminder-details", reminders, ("提醒详情", "Reminder details"),
              ("查看事项详情、已登记的安排与可用操作。", "Inspect the item, scheduled timing, and available actions."),
              _reminder_details),
        scene("reminder-add", reminders, ("添加提醒", "Add reminder"),
              ("设置标题、提醒方式、时间与声音。", "Set the title, timing, and sound for a new reminder."),
              lambda: _reminder_details(add=True)),
        scene("focus-timer", work, ("专注计时", "Focus timer"),
              ("管理正在进行的专注时段和关联事项。", "Manage an active focus timer and its linked item."),
              lambda: _phase_panel("focus")),
        scene("break-timer", work, ("休息计时", "Break timer"),
              ("查看剩余休息时间，随时暂停或跳过。", "See how much time is left and pause or skip the break."),
              lambda: _phase_panel("short_break")),
        scene("focus-review", work, ("专注回顾", "Focus review"),
              ("查看本轮完成的工作与下一步。", "Review the work you completed and the next steps."),
              _work_review),
        scene("chat-receipt", chat, ("对话与执行回执", "Chat and action receipt"),
              ("自然语言请求、已登记的执行回执与 Mochi 的回复。", "A natural-language request, its action receipt, and Mochi’s reply."),
              lambda: _chat(directory)),
        scene("settings-summary", settings, ("设置摘要", "Settings summary"),
              ("查看自动番茄钟策略和默认输入。", "See the Pomodoro policy and default input."),
              _settings_summary),
        scene("settings", settings, ("偏好设置", "Preferences"),
              ("调整语言、专注时长与习惯。", "Adjust language, focus duration, and habits."),
              lambda: _settings(directory, selected, "general")),
        scene("settings-delivery", settings, ("桌宠、通知与 Jev", "Pet, notifications, and Jev"),
              ("查看动作、声音、系统通知和后台判断选项。", "See motion, sounds, system notifications, and background decision controls."),
              lambda: _settings(directory, selected, "delivery")),
        scene("settings-observation", settings, ("模型与隐私", "Models and privacy"),
              ("查看活动采集、截图范围、文档名权限和模型路由。",
               "See activity capture, screenshot scope, document permissions, and model routes."),
              lambda: _settings(directory, selected, "observation")),
        scene("model-setup", settings, ("模型连接", "Model connections"),
              ("为对话和屏幕理解分别配置模型。", "Configure separate models for chat and screen understanding."),
              lambda: _model_setup(directory, selected)),
        scene("thinking-live", thinking, ("Thinking 实时", "Thinking Live"),
              ("检查最近的后台判断与最新观测。", "Inspect recent background decisions and the latest observation."),
              _thinking),
        scene("thinking-review", thinking, ("Thinking 回看", "Thinking Review"),
              ("沿时间线回看某一步及当时的观测。", "Step back through the timeline to see the observation available at that point."),
              lambda: _thinking(review=True)),
        scene("reminder-bubble", delivery, ("小猫提醒", "Reminder bubble"),
              ("在小猫头顶确认收到或推迟 5 分钟。", "Acknowledge the reminder or snooze it for five minutes above the cat."),
              lambda: _head_bubble("reminder")),
        scene("focus-proposal-bubble", delivery, ("专注提议", "Focus suggestion"),
              ("直接接受或拒绝开始专注的提议。", "Accept or reject the suggestion to start a focus session."),
              lambda: _head_bubble("focus")),
        scene("proposal-badge", delivery, ("角标与待确认提议", "Badge and pending proposal"),
              ("角标提示有待确认的提议，打开对话即可处理。", "A badge points to the pending proposal you can review in chat."),
              _proposal_menu),
        scene("enhanced-reminder", delivery, ("加强提醒", "Enhanced reminder"),
              ("加强提示可以配合小猫动作与提示音。", "An enhanced reminder can use cat motion and sound."),
              lambda: _head_bubble("enhanced")),
        scene("native-notification-preview", delivery, ("系统通知预览", "System notification preview"),
              ("系统横幅上的确认与稍后提醒操作。", "A preview of acknowledge and snooze actions on a system banner."),
              _notification_preview),
    ]
