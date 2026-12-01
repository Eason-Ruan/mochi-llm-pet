"""A read-only, nonactivating view of the recent System 2 timeline."""
from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
import logging
from threading import Event

from PyQt6.QtCore import QObject, QPoint, QPointF, QRect, QRectF, QRunnable, QSize, Qt, QThreadPool, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QGuiApplication, QPainter, QPen
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from deskpet.desktop_profile import THINKING_WINDOW_TITLE
from deskpet.i18n import tr
from deskpet.observation_states import normalize_observation_state
from deskpet.timezones import resolve_timezone

from .refine_icons import icon
from .refine_window import GREEN, INK, TEXT


_WIDTH = 334
_GAP = 9
_RANGE = timedelta(minutes=5)
_REFRESH_MS = 500
_MUTED = "#635647"
_RAIL = "#9c8d7a"
_SELECTION = "#a9502a"
_DIVIDER = "#dcd2c3"
_SURFACE_ALPHA = 224
_TERMINAL_STAGES = {"finished", "interrupted", "superseded", "expired"}
_UNKNOWN_TIME = datetime.min.replace(tzinfo=UTC)
_LOG = logging.getLogger(__name__)

_REASONS = {
    "tick": ("例行巡检", "Periodic check"),
    "resume": ("恢复运行", "Resume"),
    "phase_elapsed": ("计时阶段到点", "Timer phase ended"),
    "focus_released": ("专注结束", "Focus ended"),
    "window_estimate": ("估计提醒窗口", "Estimate reminder window"),
    "window_open": ("提醒窗口开启", "Reminder window opened"),
    "window_close": ("提醒窗口关闭", "Reminder window closed"),
    "scheduled_recheck": ("计划复查", "Scheduled follow-up"),
    "focus_suggestion": ("专注复查", "Focus follow-up"),
    "pet_presentation": ("小猫展示", "Pet display"),
    "reminder_recheck": ("提醒复查", "Reminder follow-up"),
    "presentation_context_changed": ("展示条件变化", "Display conditions changed"),
    "user_message": ("聊天消息", "Chat message"),
    "proposal_button": ("本地按钮操作", "Local button action"),
    "other": ("其他唤醒事件", "Other wake event"),
}

_OBSERVATION_STATUS = {
    "expired": ("上次观测已过期。", "The last observation expired."),
    "context_changed": ("活动已变化，等待新观测。", "Activity changed. Waiting for a fresh observation."),
    "no_data": ("暂无当前观测。", "No current observation is available."),
    "sleeping": ("设备休眠。", "The device is asleep."),
    "locked": ("设备已锁屏。", "The screen is locked."),
    "paused": ("观测已暂停。", "Observation is paused."),
    "permission_unavailable": ("当前无法核验观测权限。", "Observation access could not be verified."),
}

_REVIEW_OBSERVATION_STATUS = {
    "expired": ("所选时点的观测已过期。", "The observation had expired by the selected time."),
    "context_changed": ("所选时点没有可核验的观测。", "No verified observation is available at the selected time."),
    "no_data": ("所选时点没有观测记录。", "No observation was recorded at the selected time."),
}

_OBSERVATION_STATE_REASONS = {
    "sustained_activity": ("近期有输入，且活动持续。", "Recent input and sustained activity."),
    "activity_transition": ("活动刚发生切换。", "The activity had just changed."),
    "input_recovered": ("桌面输入刚恢复。", "Desktop input had just resumed."),
    "screen_locked": ("当时检测到锁屏。", "The screen was locked."),
    "insufficient_signals": ("信号不足，无法判断状态。", "There was insufficient evidence to determine the state."),
}

_JEV_REASONS = {
    "priority_wake": ("有优先唤醒", "a priority wake is pending"),
    "low_confidence": ("置信度不足", "low confidence"),
    "defer_cap": ("已到连续延后上限", "the consecutive deferral limit was reached"),
    "context_changed": ("上下文已变化", "the context changed"),
    "not_applicable": ("本轮由事件直接触发", "an event triggered this turn directly"),
}

_JEV_DEFER_DETAILS = {
    "no_candidate": ("本次没有符合条件的候选项。", "There was no eligible candidate for this check."),
    "pending_offer": ("已有一条匹配的待处理建议。", "A matching suggestion was already pending."),
    "unchanged_snapshot": ("相关活动和上下文没有变化。", "Relevant activity and context were unchanged."),
}


def _time(value):
    try:
        result = datetime.fromisoformat(value) if isinstance(value, str) else value
    except ValueError:
        return None
    return result if isinstance(result, datetime) and result.utcoffset() is not None else None


def _label(names, code, fallback=("", "")):
    return tr(*names.get(code, fallback))


def place_thinking_window(toolbar: QRect, occupied: list[QRect], available: QRect, size: QSize) -> QRect | None:
    """Try right, left, then below on the same display, using the pet's real geometry."""
    w, h = size.width(), size.height()
    if w > available.width() or h > available.height():
        return None
    right = available.right() + 1 - w
    bottom = available.bottom() + 1 - h
    y = min(max(available.top(), toolbar.bottom() + 1 - h), bottom)
    x = min(max(available.left(), toolbar.center().x() - w // 2), right)
    under = max((rect.bottom() for rect in occupied if rect.right() >= x and rect.left() < x + w),
                default=toolbar.bottom())
    candidates = (
        QRect(toolbar.right() + 1 + _GAP, y, w, h),
        QRect(toolbar.left() - _GAP - w, y, w, h),
        QRect(x, under + 1 + _GAP, w, h),
    )
    return next((rect for rect in candidates if available.contains(rect) and
                 not any(rect.intersects(obstacle) for obstacle in occupied)), None)


@dataclass(frozen=True)
class _Step:
    run: dict
    at: datetime | None
    stage: str
    tool: str | None = None
    status: str | None = None
    error: str | None = None
    outcome: str | None = None
    observation_read: str | None = None
    retried: bool = False


def _run_steps(run):
    steps = []
    events = run.get("events") or ()
    context_failed = False
    for event in events:
        status = event.get("status")
        outcome = event.get("outcome")
        stage = event.get("stage")
        tool = event.get("tool")
        error = event.get("error_code")
        if not stage:
            continue
        retried = stage == "tool_finished" and tool == "context.read" and context_failed
        if stage == "tool_finished" and tool == "context.read":
            context_failed |= bool(error or (outcome or status) in {"rejected", "failed", "timeout"})
        steps.append(_Step(run, _time(event.get("at")), stage, tool, status, error, outcome,
                           event.get("observation_read"), retried))

    started, ended = _time(run.get("started_at")), _time(run.get("ended_at"))
    if not any(step.stage in {"queued", "claimed"} for step in steps):
        steps.append(_Step(run, started or _time(run.get("woke_at")), "claimed" if started else "queued"))
    jev = run.get("jev") or {}
    if jev.get("mode") == "active":
        for field, stage in (("started_at", "jev_started"), ("completed_at", "jev_finished")):
            at = _time(jev.get(field))
            if at and not any(step.stage == stage for step in steps):
                steps.append(_Step(run, at, stage))
    reviewed = _time(run.get("model_reviewed_at"))
    if reviewed and not any(step.stage == "model_reviewed" for step in steps):
        steps.append(_Step(run, reviewed, "model_reviewed"))
    presentation = run.get("presentation") or {}
    if presentation.get("status") == "shown" and (shown := _time(presentation.get("shown_at"))):
        steps.append(_Step(run, shown, "shown"))
    stage = run.get("stage")
    if stage and stage not in {step.stage for step in steps}:
        steps.append(_Step(run, ended, stage, run.get("tool"), run.get("tool_status"), run.get("error_code")))
    # An old untimed terminal stage follows known events without acquiring an invented time.
    return sorted(steps, key=lambda step: (step.at is None, step.at or _UNKNOWN_TIME))


def _latest_step(run):
    steps = _run_steps(run)
    stage = run.get("stage")
    if stage in _TERMINAL_STAGES:
        return next(step for step in reversed(steps) if step.stage == stage)
    jev = run.get("jev") or {}
    if jev.get("mode") == "active" and jev.get("status") not in {"disabled", "not_applicable"}:
        return steps[-1]
    # A shadow evaluation can complete independently of the System 2 turn.
    return next((step for step in reversed(steps) if not step.stage.startswith("jev_")), steps[-1])


def _presentation_text(run, status):
    proposal = "proposal.offer" in (run.get("action"), run.get("tool"))
    focus = proposal and "focus_suggestion" in run.get("reasons", ())
    if status == "pending_display":
        if focus:
            detail = tr("已提交专注建议，等待显示。", "A focus suggestion was submitted for display.")
        elif proposal:
            detail = tr("已提交建议，等待显示。", "A suggestion was submitted for display.")
        else:
            detail = tr("已提交提示，等待显示。", "A prompt was submitted for display.")
        return tr("等待显示", "Awaiting display"), detail
    if status == "shown":
        if proposal:
            detail = (tr("Mochi 已显示专注建议。", "Mochi displayed the focus suggestion.") if focus
                      else tr("Mochi 已显示建议。", "Mochi displayed the suggestion."))
            return tr("建议已显示", "Suggestion displayed"), detail
        return tr("已显示", "Displayed"), tr("Mochi 已显示提示。", "Mochi displayed the prompt.")
    if status == "unknown":
        return tr("显示待核验", "Display unverified"), tr("暂无可确认的展示回执。", "There is no confirmed display receipt.")
    if status == "reported_delivered":
        return (tr("已交付", "Delivered"),
                tr("展示渠道确认了交付。", "The display channel confirmed delivery."))
    if status == "revoked":
        return tr("提示已撤回", "Prompt withdrawn"), tr("本轮的提示已撤回。", "The prompt for this turn was withdrawn.")
    if status == "failed":
        return tr("显示未完成", "Display failed"), tr("本轮未能显示提示。", "The prompt failed to display.")
    if status == "resolved":
        return tr("已处理建议", "Suggestion resolved"), tr("本地回执已确认处理了建议。", "A local receipt confirmed the suggestion was resolved.")
    return None


def _progress(step: _Step, clock, *, live):
    run = step.run
    stage = step.stage
    presentation = run.get("presentation") or {}
    if stage == "shown":
        return _presentation_text(run, "shown")
    if stage in _TERMINAL_STAGES:
        outcome = run.get("outcome")
        if stage == "interrupted" or outcome == "interrupted":
            return tr("已中断", "Interrupted"), tr("本轮在完成前中断。", "This turn was interrupted before it completed.")
        if stage == "superseded" or outcome == "superseded":
            return tr("已替代", "Superseded"), tr("后续操作替代了本轮。", "A later action replaced this turn.")
        if stage == "expired":
            return tr("已过期", "Expired"), tr("本轮已超过可执行时限。", "The deadline for this turn passed.")
        if stage == "finished" and outcome == "jev_deferred":
            return (tr("Jev 延后", "Deferred by Jev"),
                    tr("System 2 跳过了本次例行巡检。", "System 2 skipped this periodic check."))
        shown_at = _time(presentation.get("shown_at"))
        if outcome in {"failed", "rejected", "error"} or run.get("reason_code") == "model_unavailable":
            detail = tr("本轮遇到错误，执行未完成。", "An error prevented this turn from completing.")
            if presentation.get("status") == "shown" and (live or (shown_at and step.at and shown_at <= step.at)):
                detail += " " + _presentation_text(run, "shown")[1]
            return tr("本轮未完成", "Turn failed"), detail
        response_at = _time(presentation.get("response_at"))
        if presentation.get("timer_started") and (run.get("source") == "local" or live
                                                  or (step.at and response_at and response_at <= step.at)):
            return tr("计时已开始", "Timer started"), tr("本地执行回执已确认计时开始。", "The local receipt confirms the timer started.")
        presentation_status = presentation.get("status")
        if not live and step.at and shown_at and shown_at > step.at:
            effect = run.get("effect_outcome") or outcome
            presentation_status = effect if effect == "pending_display" else None
        if result := _presentation_text(run, presentation_status):
            if presentation_status in {"shown", "reported_delivered"}:
                return tr("本轮已结束", "Turn finished"), result[1]
            return result
        if next_check := _time(run.get("next_check_at")):
            return (tr("已安排复查", "Follow-up scheduled"),
                    tr("System 2 将在 {time} 复查。", "System 2 scheduled a follow-up for {time}.").format(time=clock(next_check)))
        if outcome == "quiet" or run.get("action") == "quiet" or run.get("reason_code") in {"quiet", "no_meaningful_change"}:
            return tr("静默完成", "Completed quietly"), tr("System 2 已检查，本轮保持静默。", "System 2 checked and stayed quiet.")
        return tr("本轮已结束", "Turn finished"), tr("宿主已登记本轮结果。", "The host recorded this turn’s result.")
    if stage == "tool_finished":
        result = step.outcome or step.status
        failed = bool(step.error or result in {"rejected", "failed", "timeout"})
        if failed:
            return tr("工具未成功", "Tool unsuccessful"), tr("本次工具调用未成功。", "This tool call was unsuccessful.")
        if step.tool == "context.read" and result in {"applied", "ok", "success", "read", "committed"}:
            if step.observation_read in {"current", "history", "current_and_history"}:
                title = tr("已读取近期活动", "Recent activity read")
                detail = tr("已读到近期活动。", "System 2 read the recent activity.")
                if step.retried:
                    detail = tr("首次读取未成功。重试后已读到近期活动。", "The first read failed. A retry read the recent activity.")
            elif step.observation_read == "empty":
                title = tr("暂无活动观测", "No activity observation")
                detail = tr("本次读取没有返回活动观测。", "The context response contained no activity observation.")
            else:
                title = tr("上下文读取完成", "Context read finished")
                detail = tr("上下文读取已完成。", "The context read finished.")
            return title, detail
        if result == "pending_display":
            current = presentation.get("status") if live else None
            return _presentation_text({**run, "tool": step.tool}, current) or _presentation_text(
                {**run, "tool": step.tool}, "pending_display",
            )
        return tr("工具已返回", "Tool returned"), tr("工具已返回本次调用的结果。", "The tool returned a result.")
    if stage == "tool_started":
        if step.tool == "context.read":
            return tr("读取上下文", "Reading context"), tr("正在读取近期活动。", "System 2 is reading recent activity.")
        return tr("工具运行中", "Tool running"), tr("System 2 正在调用工具。", "System 2 is calling a tool.")
    jev = run.get("jev") or {}
    if stage == "jev_finished":
        if jev.get("status") == "bypassed":
            return tr("已旁路 Jev", "Jev bypassed"), _jev_text(run, step)[1]
        if jev.get("status") in {"disabled", "not_applicable", "unavailable"}:
            return tr("Jev 未运行", "Jev did not run"), _jev_text(run, step)[1]
    if stage in {"jev_started", "jev_finished"} and jev.get("mode") == "active":
        if stage == "jev_started":
            return (tr("Jev 评估开始", "Jev evaluation started"),
                    tr("Jev 开始评估本次巡检。", "Jev began evaluating this periodic check."))
        return (tr("Jev 评估结束", "Jev evaluation finished"),
                tr("Jev 已结束本次评估。", "Jev finished evaluating this periodic check."))
    messages = {
        "queued": (("排队中", "Queued"), ("已收到唤醒，等待开始。", "A wake is queued.")),
        "claimed": (("已接收唤醒", "Wake claimed"), ("宿主已接收本轮唤醒。", "The host claimed this wake.")),
        "preparing": (("准备中", "Preparing"), ("System 2 正在准备本轮。", "System 2 is preparing this turn.")),
        "observation_bound": (("输入已准备", "Input prepared"),
                              ("本轮首次输入已确定。", "The initial input for this turn is ready.")),
        "model_requested": (("模型判断中", "Model reviewing"),
                            ("正在向模型请求判断。", "System 2 requested a review from the model.")),
        "model_reviewed": (("模型处理完成", "Model review finished"),
                           ("本轮模型处理完成。", "The model completed its review.")),
        "jev_started": (("影子评估开始", "Shadow evaluation started"),
                        ("Jev 已进入影子评估。", "Jev began a shadow evaluation.")),
        "jev_finished": (("影子评估结束", "Shadow evaluation finished"),
                         ("Jev 已结束本次影子评估。", "Jev finished its shadow evaluation.")),
    }
    title, detail = messages.get(stage, (("状态待更新", "Awaiting update"), ("暂无更多进度。", "No further progress is available.")))
    return tr(*title), tr(*detail)


def _jev_text(run, step=None):
    jev = run.get("jev") or {}
    deferred = (run.get("stage") == "finished" and run.get("outcome") == "jev_deferred"
                and (step is None or step.stage == "finished"))
    status = "ok" if deferred else jev.get("status")
    active = deferred or jev.get("mode") == "active"
    mode = tr("生效", "Active") if active else tr("影子", "Shadow")
    started_at = _time(jev.get("started_at"))
    completed_at = _time(jev.get("completed_at"))
    if step and not deferred:
        if (active and step.stage in {"queued", "claimed"}
                or step.at and started_at and step.at < started_at):
            status = "no_record"
        elif step.stage == "jev_started" or (step.at and completed_at and step.at < completed_at):
            status = "evaluating" if started_at or step.stage == "jev_started" else "no_record"
    if status == "evaluating":
        return f'{mode} · {tr("评估中", "Evaluating")}', tr("Jev 正在评估本次巡检。", "Jev is evaluating this periodic check.")
    if status == "not_applicable":
        return (tr("本次未运行", "Did not run"),
                tr("本轮为本地操作。" if run.get("source") == "local" else "本轮直接进入 System 2。",
                   "This was a local action." if run.get("source") == "local" else "This turn went directly to System 2."))
    if status in {"disabled", "unavailable"}:
        return tr("本次未运行", "Did not run"), tr("Jev 未启用或配置不可用。", "Jev was disabled or its configuration was unavailable.")
    if status == "bypassed":
        reason = _label(_JEV_REASONS, jev.get("host_reason"))
        return (f'{mode} · {tr("已旁路", "Bypassed")}',
                tr("已旁路 Jev（{reason}）。", "Jev was bypassed ({reason}).").format(reason=reason)
                if reason else tr("本次巡检旁路 Jev。", "This check bypassed Jev."))
    if status in {None, "no_record"}:
        return tr("暂无记录", "No record"), tr("没有本轮的 Jev 评估记录。", "There is no Jev record for this turn.")

    metrics = []
    if isinstance(jev.get("confidence"), (float, int)):
        metrics.append(f'{jev["confidence"]:.0%}')
    if isinstance(jev.get("latency_ms"), (float, int)):
        metrics.append(f'{jev["latency_ms"]:.0f} ms')
    if deferred:
        return " · ".join([mode, tr("延后", "Defer"), *metrics]), _label(_JEV_DEFER_DETAILS, jev.get("host_reason"))
    host_choice = jev.get("host_choice")
    host_reason = jev.get("host_reason")
    choice = _label({"defer": ("延后", "Defer"), "wake_system2": ("唤醒", "Wake")},
                    host_choice if active else jev.get("model_choice"))
    if status == "ok":
        headline = " · ".join(filter(None, [mode, choice, *metrics]))
        reason = _label(_JEV_REASONS, host_reason)
        if active:
            if host_choice == "defer":
                return headline, tr("Jev 建议延后本次巡检。", "Jev recommended deferring this periodic check.")
            if host_choice == "wake_system2" and host_reason == "defer_cap":
                return headline, tr("已达连续延后上限，宿主要求 System 2 巡检。",
                                    "The host required a System 2 check because the consecutive deferral limit was reached.")
            if host_choice == "wake_system2":
                detail = (tr("宿主选择唤醒 System 2（{reason}）。", "The host chose to wake System 2 ({reason}).").format(reason=reason)
                          if reason else tr("宿主选择唤醒 System 2。", "The host chose to wake System 2."))
                return headline, detail
            return headline, ""
        host = _label({"defer": ("延后", "defer"), "wake_system2": ("唤醒", "wake")}, host_choice)
        detail = (tr("宿主评估为{host}（{reason}）。", "The host would {host} ({reason}).").format(host=host, reason=reason)
                  if host and reason else tr("宿主原本会选择{host}。", "The host would {host}.").format(host=host)
                  if host else "")
        started = _time(run.get("started_at"))
        if started and (not step or not step.at or step.at >= started):
            detail += tr(" 巡检照常开始。", " System 2 started as usual.")
        return headline, detail.strip()
    headline = " · ".join([mode, tr("未完成", "Incomplete"), *metrics])
    return headline, (tr("当时的上下文已变化，结果已作废。", "Context changed and the result was discarded.")
                      if status == "discarded" else tr("没有得到有效的 Jev 判断。", "Jev returned no usable assessment."))


def _text(parent, name, *, size=12, bold=False, color=TEXT, wrap=False):
    label = QLabel(parent)
    label.setObjectName(name)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(wrap)
    label.setStyleSheet(f"color: {color}; font-size: {size}px; font-weight: {600 if bold else 400};")
    return label


def _control(parent, name, label, glyph=None):
    button = QPushButton(parent)
    button.setObjectName(name)
    button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    button.setAccessibleName(label)
    button.setToolTip(label)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setStyleSheet(f"""
        QPushButton {{ color: {GREEN}; border: 0; border-radius: 7px; padding: 2px 5px; font-size: 12px; }}
        QPushButton:hover {{ background: #e5e9dd; }}
        QPushButton:disabled {{ color: #82776a; }}
    """)
    if glyph:
        button.setIcon(icon(glyph, GREEN, 12))
        button.setFixedSize(26, 25)
    else:
        button.setText(label)
    return button


class _Timeline(QWidget):
    def __init__(self, owner):
        super().__init__(owner)
        self.setObjectName("thinking-timeline")
        self.setAccessibleName(tr("System 2 最近五分钟的唤醒时间线", "System 2 wake timeline for the last five minutes"))
        self.setToolTip(tr("点击唤醒点或运行区间回看", "Select a wake or run to review"))
        self.setFixedHeight(42)
        self._owner = owner
        self._now = self._selected = None
        self._runs = ()

    def update_data(self, now, runs, selected):
        self._now, self._runs, self._selected = now, runs, selected
        self.update()

    def _x(self, at):
        return 17 + (1 - (self._now - at) / _RANGE) * (self.width() - 34)

    def _bars(self):
        if self._now is None:
            return
        for run in self._runs:
            start = _time(run.get("started_at"))
            end = _time(run.get("ended_at"))
            wake = _time(run.get("woke_at")) or start or end
            cutoff = self._now - _RANGE
            point = self._x(wake) if wake and cutoff <= wake <= self._now else None
            bar = None
            if start and end and end >= start and end >= cutoff and start <= self._now:
                bar = (self._x(max(start, cutoff)), self._x(min(end, self._now)))
            if point is not None or bar is not None:
                yield run, point, bar

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(_DIVIDER), 2))
        painter.drawLine(QPointF(17, 12), QPointF(self.width() - 17, 12))
        for run, point, bar in self._bars():
            active = self._selected and run.get("id") == self._selected.run.get("id")
            color = (GREEN if active or run.get("source") == "local" else _RAIL)
            if bar is not None:
                painter.setPen(QPen(QColor(color), 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                painter.drawLine(QPointF(bar[0], 12), QPointF(bar[1], 12))
            if point is not None:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(color))
                painter.drawEllipse(QPointF(point, 12), 2.7, 2.7)
        if self._now and self._selected and self._selected.at and self._now - _RANGE <= self._selected.at <= self._now:
            x = self._x(self._selected.at)
            painter.setPen(QPen(QColor("#fff7ea"), 1))
            painter.setBrush(QColor(_SELECTION))
            painter.drawEllipse(QPointF(x, 12), 5, 5)
        if self._now is not None:
            tick = (self._now - _RANGE).replace(second=0, microsecond=0)
            if tick < self._now - _RANGE:
                tick += timedelta(minutes=1)
            font = painter.font()
            font.setPixelSize(11)
            painter.setFont(font)
            painter.setPen(QColor(_MUTED))
            while tick <= self._now:
                x = min(max(0, self._x(tick) - 20), self.width() - 40)
                painter.drawText(QRectF(x, 20, 40, 18), Qt.AlignmentFlag.AlignHCenter, self._owner._clock(tick, minutes=True))
                tick += timedelta(minutes=1)

    def mouseReleaseEvent(self, event):
        if self._now is None or event.button() != Qt.MouseButton.LeftButton:
            return
        x = event.position().x()
        hits = []
        for run, point, bar in self._bars():
            if point is not None:
                hits.append((abs(x - point), abs(x - point), run))
            if bar is not None:
                hits.append((max(bar[0] - x, x - bar[1], 0), abs(x - bar[0]), run))
        if hits:
            distance, _, run = min(hits, key=lambda hit: hit[:2])
            if distance > 7:
                return
            at = self._now - _RANGE * (1 - (x - 17) / (self.width() - 34))
            self._owner._select_run(run.get("id"), at)
            event.accept()


class _SnapshotResult(QObject):
    ready = pyqtSignal(int, object, object)


class _SnapshotRead(QRunnable):
    def __init__(self, read, result, epoch, cancelled, review_at):
        super().__init__()
        self._read, self._result = read, result
        self._epoch, self._cancelled = epoch, cancelled
        self._review_at = review_at

    def run(self):
        snapshot = None
        if not self._cancelled.is_set():
            try:
                snapshot = self._read() if self._review_at is None else self._read(review_at=self._review_at)
            except Exception as error:
                # The optional pane must not take down the desktop UI on a reader failure.
                _LOG.warning("Thinking snapshot unavailable (%s)", type(error).__name__)
                snapshot = {"observation": {"status": "permission_unavailable"}}
        self._result.ready.emit(self._epoch, self._review_at, snapshot)


class ThinkingWindow(QFrame):
    """Inspect recent background checks without changing the foreground editor."""

    def __init__(self, pet, snapshot: Callable[..., dict], *, timezone: str | tzinfo | None = None):
        flags = (Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                 | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus)
        super().__init__(pet, flags)
        self.setObjectName("refine-thinking-window")
        self.setWindowTitle(THINKING_WINDOW_TITLE)
        self.setAccessibleName(tr("思考窗", "Thinking"))
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._pet = pet
        self._read = snapshot
        self._zone = resolve_timezone(timezone) if not isinstance(timezone, tzinfo) else timezone
        self._native_panel = None
        self._surface_alpha = _SURFACE_ALPHA
        self._view = {}
        self._live_snapshot = None
        self._review_observation = None
        self._selected = None
        self._steps = []
        self._open = False
        self._screen = None
        self._epoch = 0
        self._read_cancel = None
        self._result = _SnapshotResult()
        self._result.ready.connect(self._read_finished, Qt.ConnectionType.QueuedConnection)

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(_REFRESH_MS)
        self._refresh_timer.timeout.connect(self._refresh)
        pet.thinking_geometry_changed.connect(self._reposition)
        QGuiApplication.instance().screenRemoved.connect(self._reposition)
        QGuiApplication.instance().screenAdded.connect(self._reposition)
        self._build()
        self._render()

    def _build(self):
        body = QVBoxLayout(self)
        body.setContentsMargins(16, 13, 16, 15)
        body.setSpacing(6)

        header = QHBoxLayout()
        header.addWidget(_text(self, "thinking-title", size=17, bold=True, color=INK))
        header.itemAt(0).widget().setText("Thinking")
        header.addStretch()
        self._mode = _text(self, "thinking-mode", size=11, color=_MUTED)
        header.addWidget(self._mode)
        self._close_button = _control(self, "thinking-close", tr("收起思考窗", "Close Thinking"), "close")
        self._close_button.clicked.connect(self.close)
        header.addWidget(self._close_button)
        body.addLayout(header)
        self._divider(body)

        timeline_header = QHBoxLayout()
        title = _text(self, "thinking-timeline-title", size=12, bold=True, color=_MUTED)
        title.setText(tr("System 2 时间线", "System 2 timeline"))
        title.setMinimumHeight(23)
        timeline_header.addWidget(title)
        timeline_header.addStretch()
        self._return_live = _control(self, "thinking-return-live", tr("返回实时", "Return live"))
        self._return_live.clicked.connect(self._resume)
        timeline_header.addWidget(self._return_live)
        body.addLayout(timeline_header)
        self._timeline = _Timeline(self)
        body.addWidget(self._timeline)

        pager = QFrame(self)
        pager.setObjectName("thinking-progress-strip")
        pager.setStyleSheet("QFrame#thinking-progress-strip { background: #eeeade; border-radius: 8px; }")
        row = QHBoxLayout(pager)
        row.setContentsMargins(2, 1, 2, 1)
        self._previous = _control(pager, "thinking-previous", tr("上一步", "Previous step"), "previous")
        self._previous.clicked.connect(lambda: self._move_selection(-1))
        self._next = _control(pager, "thinking-next", tr("下一步", "Next step"), "next")
        self._next.clicked.connect(lambda: self._move_selection(1))
        self._stage = _text(pager, "thinking-stage", bold=True, color=GREEN, wrap=True)
        self._stage.setAlignment(Qt.AlignmentFlag.AlignCenter)
        row.addWidget(self._previous)
        row.addWidget(self._stage, 1)
        row.addWidget(self._next)
        body.addWidget(pager)
        self._detail = _text(self, "thinking-detail", size=13, wrap=True)
        body.addWidget(self._detail)
        self._reasons = _text(self, "thinking-wake-reasons", size=11, color=_MUTED, wrap=True)
        body.addWidget(self._reasons)
        self._divider(body)

        self._jev_head = self._section_row(body, "jev", "Jev")
        self._jev_detail = _text(self, "thinking-jev-detail", wrap=True)
        body.addWidget(self._jev_detail)
        self._divider(body)

        self._observation_time = self._section_row(body, "observation", tr("最新观测", "Latest Observation"))
        self._observation_title = self.findChild(QLabel, "thinking-observation-title")
        self._observation_detail = _text(self, "thinking-observation-detail", wrap=True)
        body.addWidget(self._observation_detail)
        observation_footer = QHBoxLayout()
        self._observation_state = _text(self, "thinking-observation-state", size=11, color=GREEN, wrap=True)
        observation_footer.addWidget(self._observation_state)
        observation_footer.addStretch()
        self._initial_observation = _text(self, "thinking-initial-observation", size=11, color=_MUTED, wrap=True)
        observation_footer.addWidget(self._initial_observation)
        body.addLayout(observation_footer)
        self._observation_reason = _text(self, "thinking-observation-reason", size=11, color=_MUTED, wrap=True)
        body.addWidget(self._observation_reason)

    def _section_row(self, body, key, title):
        row = QHBoxLayout()
        label = _text(self, f"thinking-{key}-title", bold=True, color=_MUTED)
        label.setText(title)
        row.addWidget(label)
        row.addStretch()
        value = _text(self, f"thinking-{key}-value", size=11, bold=True, color=GREEN)
        row.addWidget(value)
        body.addLayout(row)
        return value

    def _divider(self, body):
        line = QWidget(self)
        line.setObjectName("thinking-divider")
        line.setStyleSheet(f"QWidget#thinking-divider {{ background-color: {_DIVIDER}; }}")
        line.setFixedHeight(1)
        body.addWidget(line)

    def _clock(self, at, *, minutes=False):
        return at.astimezone(self._zone).strftime("%H:%M" if minutes else "%H:%M:%S")

    def toggle(self):
        if self._open:
            self.close()
            return
        if self._pet.thinking_geometry() is None:
            return
        if QGuiApplication.platformName() == "cocoa":
            from AppKit import NSWorkspace

            reduce = NSWorkspace.sharedWorkspace().accessibilityDisplayShouldReduceTransparency()
            self._surface_alpha = 255 if reduce else _SURFACE_ALPHA
        self._open = True
        if not self._reposition():
            return
        self.show()
        self._refresh()
        if self._open:
            self._pet.set_thinking_open(True)
            self._refresh_timer.start()

    def closeEvent(self, event):
        self._open = False
        self._epoch += 1
        if self._read_cancel is not None:
            self._read_cancel.set()
        self._refresh_timer.stop()
        self._pet.set_thinking_open(False)
        self._view = {}
        self._live_snapshot = None
        self._review_observation = None
        self._steps = []
        self._selected = None
        self._render()
        self._watch_screen(None)
        if self._native_panel is not None:
            self._native_panel.set_visible(False)
        super().closeEvent(event)

    def _watch_screen(self, screen):
        if screen is self._screen:
            return
        if self._screen is not None:
            try:
                self._screen.availableGeometryChanged.disconnect(self._reposition)
            except (RuntimeError, TypeError):
                pass
        self._screen = screen
        if screen is not None:
            screen.availableGeometryChanged.connect(self._reposition)

    def _reposition(self, *_):
        if not self._open:
            return False
        geometry = self._pet.thinking_geometry()
        if geometry is None:
            self.close()
            return False
        toolbar, occupied = geometry
        screen = QGuiApplication.screenAt(toolbar.center()) or self._pet.screen()
        if screen is None:
            self.close()
            return False
        self._watch_screen(screen)
        height = max(320, self.layout().totalHeightForWidth(_WIDTH))
        size = QSize(_WIDTH, height)
        rect = place_thinking_window(toolbar, occupied, screen.availableGeometry(), size)
        if rect is None:
            self.close()
            return False
        if self.size() != size:
            self.setFixedSize(size)
        if self._native_panel is None and QGuiApplication.platformName() == "cocoa":
            from .macos_desktops import MacFocusBubblePanel

            self._native_panel = MacFocusBubblePanel(self, allow_key=False, title=THINKING_WINDOW_TITLE)
        if self._native_panel is not None:
            self._native_panel.place(rect.translated(-self._pet.mapToGlobal(QPoint())))
            self._native_panel.set_visible(self.isVisible())
        elif self.pos() != rect.topLeft():
            self.move(rect.topLeft())
        return True

    def showEvent(self, event):
        super().showEvent(event)
        if self._native_panel is not None:
            self._native_panel.set_visible(True)

    def hideEvent(self, event):
        self._refresh_timer.stop()
        if self._read_cancel is not None:
            self._read_cancel.set()
        if self._native_panel is not None:
            self._native_panel.set_visible(False)
        super().hideEvent(event)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor("#bfae98"), 1))
        painter.setBrush(QColor(254, 246, 233, self._surface_alpha))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 16, 16)

    def _refresh(self):
        if not self._open or not self.isVisible() or self._read_cancel is not None:
            return
        self._read_cancel = Event()
        review_at = self._steps[self._selected].at if self._selected is not None else None
        QThreadPool.globalInstance().start(
            _SnapshotRead(self._read, self._result, self._epoch, self._read_cancel, review_at)
        )

    def _read_finished(self, epoch, review_at, snapshot):
        self._read_cancel = None
        if not self._open or not self.isVisible():
            return
        if epoch != self._epoch or snapshot is None:
            self._refresh()
            return
        observation = snapshot.get("observation") or {}
        if snapshot.get("desktop_status") in {"locked", "sleeping"} or observation.get("status") in {"locked", "sleeping"}:
            self.close()
            return
        self._live_snapshot = {key: value for key, value in snapshot.items() if key != "review_observation"}
        if self._selected is not None:
            previous_status = (self._view.get("observation") or {}).get("status")
            status = observation.get("status")
            if (snapshot.get("privacy_token") == self._view.get("privacy_token") and
                    not (status != previous_status and status in {"paused", "permission_unavailable"})):
                if review_at != self._steps[self._selected].at:
                    self._refresh()
                    return
                review = snapshot.get("review_observation") or {}
                if review != self._review_observation:
                    self._review_observation = review
                    self._render()
                    self._reposition()
                return
            self._selected = None
            self._review_observation = None
        self._install_snapshot(self._live_snapshot)

    def _install_snapshot(self, snapshot):
        self._view = snapshot
        now = _time(snapshot.get("now"))
        dated = []
        for run in snapshot.get("runs", ()):
            steps = _run_steps(run)
            last_time = max((step.at for step in steps if step.at), default=_UNKNOWN_TIME)
            for step in steps:
                order = step.at or last_time
                if now is None or now - _RANGE <= order <= now:
                    dated.append((order, step))
        self._steps = [step for _, step in sorted(dated, key=lambda entry: entry[0])]
        self._render()
        self._reposition()

    def _move_selection(self, delta):
        if not self._steps:
            return
        index = len(self._steps) if self._selected is None else self._selected
        target = index + delta
        if 0 <= target < len(self._steps):
            self._freeze(target)

    def _select_run(self, run_id, at):
        choices = [(abs(step.at - at), index) for index, step in enumerate(self._steps)
                   if step.run.get("id") == run_id and step.at is not None]
        if choices:
            _, index = min(choices)
            self._freeze(index)

    def _freeze(self, index):
        if self._selected is None:
            self._view, self._steps = deepcopy((self._view, self._steps))
        if self._selected != index:
            self._selected = index
            self._review_observation = None
        self._render()
        self._reposition()
        self._refresh()

    def _resume(self):
        self._selected = None
        self._review_observation = None
        if self._live_snapshot is not None:
            self._install_snapshot(self._live_snapshot)
        self._refresh()

    def _render(self):
        view = self._view
        now = _time(view.get("now"))
        runs = view.get("runs", ())
        reviewing = self._selected is not None
        if now is None:
            mode = ""
        else:
            local = now.astimezone(self._zone)
            day = (tr("{month} 月 {day} 日", "{month:02d}/{day:02d}")
                   .format(month=local.month, day=local.day))
            mode = day + " · " + (tr("回看", "Review") if reviewing else tr("实时", "Live"))
        self._mode.setText(mode)
        self._return_live.setVisible(reviewing)
        self._previous.setEnabled(bool(self._steps) and self._selected != 0)
        self._next.setEnabled(reviewing and self._selected < len(self._steps) - 1)
        live_run = next((run for run in reversed(runs) if run.get("started_at") and
                         run.get("stage") not in _TERMINAL_STAGES),
                        runs[-1] if runs else None)
        selected = self._steps[self._selected] if reviewing else (_latest_step(live_run) if live_run else None)
        run = selected.run if selected else {}
        self._timeline.update_data(now, runs, selected)
        if selected:
            stage, detail = _progress(selected, self._clock, live=not reviewing)
            if selected.at:
                stage = self._clock(selected.at) + "   " + stage
        else:
            stage = tr("暂无唤醒", "No wakes")
            detail = tr("最近五分钟没有记录到 System 2 唤醒。", "No System 2 wakes were recorded in the last five minutes.")
        self._stage.setText(stage)
        self._detail.setText(detail)
        reasons = list(dict.fromkeys(filter(None, (_label(_REASONS, code) for code in run.get("reasons", ())))))
        if not reasons and selected:
            reasons = [tr("唤醒原因待核验", "Wake reason unavailable")]
        self._reasons.setText(" · ".join(reasons))
        self._reasons.setVisible(bool(reasons))
        jev, jev_detail = _jev_text(run, selected if reviewing else None)
        self._jev_head.setText(jev)
        self._jev_detail.setText(jev_detail)
        self._show_observation(self._review_observation if reviewing else view.get("observation"), selected, reviewing)

    def _show_observation(self, obs, selected, reviewing):
        self._observation_title.setText(tr("回看观测", "Observation in review") if reviewing
                                        else tr("最新观测", "Latest Observation"))
        pending = reviewing and selected.at is not None and obs is None
        obs = obs or {}
        observed_at = _time(obs.get("observed_at"))
        active = (obs.get("status") == "fresh" and observed_at is not None
                  and (not reviewing or selected.at is not None and observed_at <= selected.at))
        state_label = ""
        if pending:
            detail = tr("正在读取回看观测。", "Loading the observation for the selected time.")
        elif active:
            kind = _label({"work": ("工作", "Work"), "study": ("学习", "Study"), "leisure": ("休闲", "Leisure"),
                           "other": ("其他", "Other")}, obs.get("activity_kind"), ("分类未知", "Unknown activity"))
            state = _label({"using": ("使用中", "Using"), "available": ("可用", "Available"),
                            "away": ("离开", "Away")}, normalize_observation_state(obs.get("state")),
                           ("状态未知", "Unknown state"))
            detail = obs.get("summary")
            if not detail:
                detail = (tr("没有可显示的场景描述。", "No scene description is available.")
                          if reviewing else tr("已收到当前观测。", "A current observation is available."))
            state_label = f"● {kind} / {state}"
        else:
            status = obs.get("status")
            if reviewing:
                detail = _label(_REVIEW_OBSERVATION_STATUS, status,
                                _OBSERVATION_STATUS.get(status, _REVIEW_OBSERVATION_STATUS["no_data"]))
            else:
                detail = _label(_OBSERVATION_STATUS, status, _OBSERVATION_STATUS["no_data"])
        self._observation_time.setText(self._clock(observed_at) if active else "—")
        self._observation_detail.setText(detail)
        self._observation_state.setText(state_label)
        self._observation_state.setVisible(bool(state_label))
        reason = _label(_OBSERVATION_STATE_REASONS, obs.get("state_reason")) if active else ""
        self._observation_reason.setText(reason)
        self._observation_reason.setVisible(bool(reason))
        run = selected.run if selected else {}
        initial = _time((run.get("initial_observation") or {}).get("observed_at"))
        withheld = obs.get("status") in {"paused", "permission_unavailable"}
        if withheld:
            initial = None
        if initial:
            text = tr("启动观测 {time}", "Initial observation {time}").format(time=self._clock(initial))
        elif selected and (withheld or run.get("initial_observation_status") == "withheld"):
            text = tr("启动观测已隐藏", "Initial observation is hidden")
        elif run.get("initial_observation_status") == "absent":
            text = tr("首次输入没有当前观测", "No observation was in the initial input")
        elif selected:
            text = tr("启动观测未记录", "Initial observation was not recorded")
        else:
            text = ""
        self._initial_observation.setText(text)
        self._initial_observation.setVisible(bool(text))
