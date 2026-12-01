"""Production entry point for the single Mochi System 2 session."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import sqlite3
from threading import Event, Lock, Thread
from uuid import uuid4

from pydantic import ValidationError

from deskpet.i18n import tr
from deskpet.m0.observation_input import DesktopObservationInput
from deskpet.mocks.clock import RealClock
from deskpet.observation_states import normalize_observation_state
from deskpet.observation_v2.context import (
    OBSERVATION_CONTEXT_FIELDS, ObservationContext, ObservationContextReader, project_observation_context,
)
from deskpet.observation_v2.routes import SYSTEM2, CloudRouteError
from deskpet.settings import SettingsStore
from deskpet.timezones import resolve_timezone

from .admission import AdmissionStore, action_fence_target, json_text, stable_id, timestamp
from .dsh_projection import include_candidate_timing_context, project_business_result, window_within_range
from .intent import (
    chat_grants, materialize_chat_times, proposal_button_grants, ref_id, ref_kind,
)
from .jev_shadow import JevShadow, is_pure_tick
from .prompt import PROMPT_VERSION, SPLIT_PROMPT_VERSION, output_language_instruction, select_prompt
from .protocol import (
    THINKING_TOOL_ERRORS, THINKING_TOOL_OUTCOMES, EngineReply, ThinkingDelivery, ToolAuthority, TurnRequest,
    publish_thinking,
)
from .semantic_policy import (
    USING_DECISION_EXPLANATION, background_grants, normalize_recent_decision, semantic_background_enabled,
    text_sharing_allowed,
)
from .timing_context import condition_digest, verified_route_binding
from .tool_schema import READ_TOOLS, canonical_tool_name, validate_tool_args


log = logging.getLogger(__name__)
_SUCCESS = frozenset({"applied", "accepted", "pending"})
_ACTION_LABELS = {
    "item.create": ("已创建事项。", "Item created."),
    "item.update": ("已更新事项。", "Item updated."),
    "item.set_status": ("已更新事项状态。", "Item status updated."),
    "item.archive": ("已归档事项。", "Item archived."),
    "reminder.configure": ("已设置提醒。", "Reminder set."),
    "reminder.snooze": ("已推迟提醒。", "Reminder snoozed."),
    "reminder.ack": ("已确认提醒。", "Reminder acknowledged."),
    "phase.start": ("已开始计时。", "Timer started."),
    "phase.pause": ("已暂停计时。", "Timer paused."),
    "phase.resume": ("已继续计时。", "Timer resumed."),
    "phase.adjust": ("已调整计时。", "Timer adjusted."),
    "phase.end": ("已结束计时。", "Timer ended."),
    "phase.skip_break": ("已跳过休息。", "Break skipped."),
    "phase.set_links": ("已更新专注关联。", "Focus session links updated."),
    "settings.update": ("已更新设置。", "Settings updated."),
    "proposal.offer": ("已生成待确认提议。", "Suggestion ready for confirmation."),
    "proposal.resolve": ("已处理提议。", "Suggestion resolved."),
    "reminder.present": ("已提交提醒展示。", "Reminder submitted for display."),
    "reminder.recheck": ("已登记复查。", "Follow-up scheduled."),
    "observation.wait_fresh": ("已登记等待新观测。", "Waiting for a new observation."),
    "pet.present": ("已提交呈现请求。", "Display requested."),
}
_REASONS = {
    "quiet": ("这次没有需要主动打扰的事项。", "Nothing needed your attention this time."),
    "busy": ("当时的状态适合继续等待。", "It was a good time to wait."),
    "focus_active": ("当时正在专注，普通提醒继续等待。", "A focus session was active, so routine reminders waited."),
    "not_fresh": ("当时没有可用于判断打扰时机的当前观测。", "There was no current activity to help time an interruption."),
    "no_eligible_items": ("当时没有符合时间条件的提醒。", "No reminders were eligible at the time."),
    "no_meaningful_change": ("没有需要再次提示的新进展。", "Nothing had changed enough to send another prompt."),
    "awaiting_response": ("相关事项已提示，正在等待处理。", "This was already brought to your attention and is awaiting a response."),
    "recent_refusal": ("这项建议近期已被拒绝。", "This suggestion was recently declined."),
    "habit_successor_started": ("习惯已按设定开始下一阶段。", "The habit started its next phase as scheduled."),
    "meeting_preparation": ("该事项有临近的准备时限。", "The time to prepare for this item was running short."),
    "time_sensitive": ("继续等待会影响事项所需的时间。", "Waiting longer would leave too little time for this item."),
    "available": ("当时符合提醒的空档条件。", "It was a suitable time for the reminder."),
    "using": USING_DECISION_EXPLANATION,
    "disabled": ("相关设置已关闭。", "This feature is turned off."),
    "model_unavailable": ("这次对话模型没能完成回复。", "The model could not complete its reply."),
    "superseded": ("这条请求已经被后续操作替代。", "A later action replaced this request."),
    "interrupted": ("上一轮未完成，已核对保存的执行结果。", "The previous turn was interrupted. Saved results were checked."),
    "scope_changed": ("候选事项已变化，正在按最新状态重新判断。", "The available items changed. Checking the latest state."),
    "expired_request": ("这条请求已超过可执行时限。", "This request has expired."),
}
# Translate known gateway messages at display time. Custom messages and stored results retain their original text.
_RECEIPT_MESSAGES = {
    chinese: english for chinese, english in _ACTION_LABELS.values()
} | {
    "内容已更新，请刷新后再试。": "This item has changed. Refresh and try again.",
    "当前活动已变化，等待重新判断。": "Your activity changed. Waiting to reassess.",
    "该请求已过期。": "This request has expired.",
    "无法使用这些参数。": "These parameters are invalid.",
    "当前状态无法执行这项操作。": "This action is unavailable in the current state.",
    "找不到所请求的内容。": "The requested item could not be found.",
    "不支持这项操作。": "This action is unsupported.",
    "这项操作需要你确认。": "This action requires your confirmation.",
    "这张确认卡已处理。": "This suggestion has already been resolved.",
    "已由你更新的指令替代。": "A newer instruction replaced this request.",
    "模型授权已变更，这次操作没有执行。": "Model authorization changed. The action did not run.",
    "此功能已关闭。": "This feature is turned off.",
    "当前无法使用这个展示渠道。": "This display channel is currently unavailable.",
    "这次操作未完成。": "The action could not be completed.",
    "已更新。": "Updated.",
    "已更新提醒时间。": "Reminder time updated.",
    "已开始。": "Timer started.",
    "已暂停。": "Timer paused.",
    "已继续。": "Timer resumed.",
    "已调整时长。": "Timer duration adjusted.",
    "已结束。": "Timer ended.",
    "已更新习惯。": "Habit updated.",
    "建议已加入待确认列表，当前无法显示提示。": "Suggestion added to the pending list. The prompt could not be displayed.",
    "等待你确认。": "Awaiting your confirmation.",
    "已拒绝建议。": "Suggestion declined.",
    "已取消建议。": "Suggestion dismissed.",
}
_HANDLED = ("已处理。", "Done.")
_STALE = {"STALE_TASK", "STALE_CONTEXT", "STALE_VERSION", "STALE_PROPOSAL"}
_THINKING_WAKE_REASONS = {
    "tick", "resume", "phase_elapsed", "focus_released", "window_estimate", "window_open", "window_close",
    "scheduled_recheck", "reminder_recheck", "focus_suggestion", "pet_presentation",
    "presentation_context_changed", "user_message", "proposal_button",
}
_THINKING_DECISION_REASONS = _REASONS.keys() | {code.lower() for code in THINKING_TOOL_ERRORS} | {
    "accepted", "applied", "pending", "rejected", "timeout", "failed",
}
_THINKING_DECISION_FIELDS = {"finished_at", "failure", "run_outcome"}


def _as_dict(value) -> dict:
    if isinstance(value, Mapping):
        return dict(value)
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return value.to_dict()


def _pause_evidence_available(context: dict) -> bool:
    """Verify that the model could have seen two current captures in one covered interval."""
    evidence = context.get("focus_evidence_2m") or {}
    last = context.get("last_observed_activity") or {}
    phase = context.get("current_phase") or {}
    if (evidence.get("complete") is not True or last.get("relation") != "current"
            or (context.get("interruptibility") or {}).get("status") != "fresh"
            or (phase.get("kind"), phase.get("state")) != ("focus", "running")):
        return False
    try:
        end = datetime.fromisoformat(context["as_of"])
        start = end - timedelta(minutes=2)
        if datetime.fromisoformat(evidence["from_at"]) != start or datetime.fromisoformat(evidence["to_at"]) != end:
            return False
        began = datetime.fromisoformat(phase["begin_at"])
        last_scene = datetime.fromisoformat(last["scene_observed_at"])
        times = {datetime.fromisoformat(frame["observed_at"]) for frame in evidence["visual_observations"]
                 if frame.get("late") is False}
        if last_scene not in times or not start <= last_scene <= end:
            return False
        gaps = [(datetime.fromisoformat(g["from_at"]), datetime.fromisoformat(g["to_at"])) for g in evidence["gaps"]]
        return any(start <= first and began < first <= last_scene - timedelta(seconds=25)
                   and not any(a < end and b > first for a, b in gaps) for first in times)
    except (TypeError, ValueError, KeyError, AttributeError):
        return False


def _reason(result: dict) -> str:
    code = result.get("error_code") or result.get("code") or result.get("status", "quiet")
    return str(code).lower().replace(" ", "_")[:80]


def _original_status(result: dict) -> str:
    if result["status"] == "duplicate":
        return result.get("original_status") or "pending"
    return result["status"]


def _tool_outcome(function: str, result: dict) -> str:
    if outcome := result.get("outcome"):
        return outcome
    status = _original_status(result)
    if status in _SUCCESS:
        if function in {"reminder.recheck", "observation.wait_fresh", "decision.recheck"}:
            return "deferred"
        if status == "pending" or result.get("delivery_id"):
            return "pending_display"
        return "committed"
    if status in {"timeout", "failed"}:
        return "failed"
    return "rejected"


def _result_reply(function: str, result: dict, timezone: str | None = None) -> dict:
    status = _original_status(result)
    error_code = result.get("error_code")
    phase_action = result.get("resolved_function") if function == "proposal.resolve" else function
    view = result.get("view")
    view = view if isinstance(view, dict) else {}
    message = result.get("message")
    if message:
        message = tr(message, _RECEIPT_MESSAGES.get(message, message))
    if status in {"applied", "accepted"}:
        text = message or tr(*_ACTION_LABELS.get(function, _HANDLED))
        phase = view.get("phase", view)
        seconds = phase.get("planned_duration_s") if isinstance(phase, dict) else None
        if function == "habit.create":
            text = tr("已创建习惯。", "Habit created.")
            if title := view.get("title"):
                text = tr("已创建习惯「{title}」。", "Habit created for “{title}”.").format(title=title)
        elif function == "item.create" and view.get("type") == "reminder" and (title := view.get("title")):
            text = tr("已设置提醒「{title}」。", "Reminder set for “{title}”.").format(title=title)
            if timezone and (rule := view.get("rule")):
                earliest, latest, target = (rule.get(field) for field in ("remind_after", "remind_by", "target_at"))
                due = latest or target or earliest
                if due:
                    local_time = datetime.fromisoformat(due).astimezone(resolve_timezone(timezone))
                    created_at = view.get("created_at")
                    same_day = created_at and datetime.fromisoformat(created_at).astimezone(local_time.tzinfo).date() == local_time.date()
                    label = local_time.strftime("%H:%M:%S" if same_day else tr("%m月%d日 %H:%M:%S", "%Y-%m-%d %H:%M:%S"))
                    if earliest == latest:
                        prefix = tr("", "at " if latest else "around ")
                    elif latest:
                        prefix = tr("最晚 ", "by ")
                    elif target:
                        prefix = tr("约 ", "around ")
                    else:
                        prefix = tr("最早 ", "no earlier than ")
                    text = tr("已设置提醒「{title}」，{when}。", "Reminder set for “{title}” {when}.").format(
                        title=title, when=prefix + label,
                    )
        if phase_action in {"phase.start", "phase.adjust"} and isinstance(seconds, (int, float)):
            if seconds % 60 == 0:
                amount = seconds / 60
                unit = tr("分钟", "minute" if amount == 1 else "minutes")
            else:
                amount = seconds
                unit = tr("秒", "second" if amount == 1 else "seconds")
            action = tr("已调整", "Timer adjusted") if phase_action == "phase.adjust" else tr("已开始", "Timer started")
            text = f"{action} · {amount:g} {unit}"
    elif status == "pending":
        text = message or tr("已提交，正在等待确认。", "Submitted and awaiting confirmation.")
    elif error_code in _STALE:
        text = tr("相关事项或设置已经更新。请刷新后再确认。", "The item or settings have changed. Refresh before confirming.")
    elif status == "timeout":
        text = tr("这次未能确认操作结果。", "The result of this action could not be confirmed.")
    elif error_code == "INVALID_TRANSITION" and phase_action == "phase.start":
        text = tr("当前状态无法开始新的计时。", "A new timer cannot start in the current state.")
    elif error_code == "NOT_FOUND":
        text = message or tr("找不到所请求的内容。", "The requested item could not be found.")
    elif error_code == "NOT_AUTHORIZED":
        text = (tr("这次启动请求未获授权，未开始新的计时。", "This request was unauthorized. No new timer started.")
                if phase_action == "phase.start" else tr("这次操作未获授权，未执行。", "This action was unauthorized and did not run."))
    elif error_code == "DUPLICATE":
        text = tr("这次重复请求未再次执行。", "This duplicate request did not run again.")
    elif error_code == "IDEMPOTENCY_MISMATCH":
        text = tr("这次请求与先前的操作冲突，未执行。", "This request conflicted with an earlier action and did not run.")
    elif timezone and error_code == "INVALID_ARGUMENT":
        text = (tr("这条事项没有保存。请核对内容和时间。", "The item could not be saved. Check its details and time.")
                if function == "item.create" else tr("操作参数无效，未能保存更改。", "The changes could not be saved because the parameters were invalid."))
    else:
        text = message or tr("这次没有执行成功。", "This action did not succeed.")
    return {"text": text, "status": status, "outcome": _tool_outcome(function, result),
            "command_id": result.get("call_id"), "error_code": error_code,
            "result_ref": result.get("subject_ref"), "delivery_id": result.get("delivery_id")}


def _with_reply_source(reply: dict, source: str) -> dict:
    text = reply["text"]
    return {**reply, "parts": [{"source": source, "text": text}] if text.strip() else []}


def _validate_timing_context(args: dict, utterance: str) -> None:
    for key in ("reminder_rule", "rule"):
        rule = args.get(key)
        if isinstance(rule, dict) and (clause := rule.get("timing_context")) and clause not in utterance:
            raise ValueError("timing_context must quote the user's current request")
    for key in ("args", "patch", "amendments"):
        if isinstance(value := args.get(key), dict):
            _validate_timing_context(value, utterance)


def _timing_context_targets(name: str, args: dict, context: dict) -> list[dict]:
    if name == "reminder.present":
        if isinstance(presentation := args.get("presentation"), dict) and presentation.get("level") == "quiet":
            return []
        targets = args["occurrence_ids"]
    elif name == "reminder.recheck" and any(args.get(key) is not None for key in ("window_open_at", "window_close_at")):
        targets = [args["occurrence_id"]]
    else:
        return []
    targets = {ref_id(target) for target in targets}
    return [item for key in ("eligible_items", "recheck_items") for item in context[key]
            if (item.get("rule") or {}).get("has_timing_context") is True
            and ref_id(item.get("occurrence_id")) in targets]


def _chat_timing_context(name: str, args: dict) -> str | None:
    if name == "item.create":
        rule = args.get("reminder_rule")
    elif name == "item.update":
        rule = args["patch"].get("reminder_rule")
    elif name == "reminder.configure":
        rule = args["rule"]
    elif name == "proposal.resolve" and args.get("answer") == "accept":
        amendments = args.get("amendments") or {}
        patch = amendments.get("patch")
        rule = patch.get("reminder_rule") if isinstance(patch, dict) else amendments.get("rule")
    else:
        return None
    return rule.get("timing_context") if isinstance(rule, dict) else None


def _chat_attempt_target(function: str, args: dict) -> str | None:
    """Identify repeated work on the same subject without persisting untrusted arguments."""
    if function == "phase.start":
        return stable_id(function, str(args.get("kind", "focus")))
    if function == "settings.update" and args.get("scope") == "default":
        return stable_id(function, "default")
    if function in {"item.create", "habit.create"}:
        title = args.get("title")
        if isinstance(title, str) and title:
            return stable_id(function, str(args.get("type", "")), title)
        return None
    for field in ("occurrence_id", "item_id", "recovery_interval_id", "interval_id", "id"):
        if isinstance(args.get(field), str):
            return stable_id(function, args[field])
    return None


class System2Host:
    def __init__(
        self, data_dir: Path | str, *, scheduler, gateway, engine=None, context_reader=None,
        settings_store=None, clock=None, user_scope="default", display_capabilities=None,
        timezone=None, manage_scheduler=True, turn_timeout_s=45.0, jev_settings_provider=None, jev_client=None,
        thinking: Callable[..., None] | None = None,
    ):
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.user_scope = user_scope
        self.clock = clock or RealClock()
        self.settings = settings_store or SettingsStore(self.data_dir / "business.sqlite3", user_scope=user_scope)
        self.path = self.settings.path
        if self.settings.user_scope != user_scope:
            raise ValueError("System 2 settings must match the user's scope")
        self._routes = self.settings.routes
        self.gateway = gateway
        self.scheduler = scheduler
        self.context_reader = context_reader or DesktopObservationInput(
            self.data_dir / "observation.sqlite3", settings_path=self.path,
        )
        self.display_capabilities = display_capabilities
        self.timezone = resolve_timezone(timezone).key
        if engine is None:
            from .dsh import DSHEngine

            engine = DSHEngine(self.data_dir, settings=self.settings, tools=self.gateway.definitions,
                               observation_guard=self._observation_privacy_marker)
            self._trusted_projection = True
        else:
            self._trusted_projection = False
        self.engine = engine
        self._ttl = timedelta(seconds=turn_timeout_s)
        if self._ttl <= timedelta(0):
            raise ValueError("System 2 turn timeout must be positive")
        self._store = AdmissionStore(self.path, user_scope)
        self._manage_scheduler = manage_scheduler
        self._stopping = Event()
        self._background_suspended = Event()
        self._awake = Event()
        self._proposal_awake = Event()
        self._model_pump_lock = Lock()
        self._proposal_pump_lock = Lock()
        self._lifecycle_lock = Lock()
        self._worker = None
        self._proposal_worker = None
        self._maintenance = None
        self._thinking = ThinkingDelivery(thinking, clock=self.clock) if thinking is not None else None
        self._jev = JevShadow(self._store, self.clock, self._jev_context, self._stopping,
                              settings_provider=jev_settings_provider,
                              mode_provider=lambda *, db: self.settings.read(db=db).jev_mode,
                              finish_defer=self._finish_jev_defer, client=jev_client, thinking=self._thinking)

    @staticmethod
    def _event_id(value) -> str:
        if value is None:
            return uuid4().hex
        if not isinstance(value, str) or not value.strip() or len(value) > 256:
            raise ValueError("A nonempty user event ID is required")
        return value

    def submit_user(self, utterance, *, event_id=None, selected_ref=None, reply_to_proposal_id=None,
                    reply_to_proposal_version=None, supersedes_admission_id=None, created_at=None):
        """Durably enqueue one trusted user message and return its admission ID."""
        if self._stopping.is_set():
            raise RuntimeError("System 2 host is closed")
        if not isinstance(utterance, str) or not utterance.strip() or len(utterance) > 10000:
            raise ValueError("A nonempty user message is required")
        if reply_to_proposal_version is not None and (
            type(reply_to_proposal_version) is not int or reply_to_proposal_version < 1 or not reply_to_proposal_id
        ):
            raise ValueError("A proposal reply needs its positive version and ID")
        now = self.clock.wall_now()
        created_at = now if created_at is None else created_at
        if not isinstance(created_at, datetime) or created_at.utcoffset() is None or created_at > now:
            raise ValueError("A user event must have an aware timestamp no later than submission")
        event_id = self._event_id(event_id)
        intent = {"utterance": utterance, "message_id": event_id, "selected_ref": selected_ref,
                  "reply_to_proposal_id": ref_id(reply_to_proposal_id),
                  "reply_to_proposal_version": reply_to_proposal_version}
        event = self._user_event(event_id, created_at, "user_message", selected_ref)
        event.update(semantic_chat=True, timezone=self.timezone)
        admission_id = self._store.submit(
            event, intent, created_at, self._ttl, explicit_supersedes=supersedes_admission_id,
        )
        self._awake.set()
        return admission_id

    def resolve_proposal(self, proposal_id, answer, *, version, event_id=None, amendments=None):
        """Enqueue a versioned Qt proposal action without consulting the model."""
        if self._stopping.is_set():
            raise RuntimeError("System 2 host is closed")
        proposal_id = ref_id(proposal_id)
        if not proposal_id or type(version) is not int or version < 1 or answer not in {"accept", "reject", "cancel"}:
            raise ValueError("A valid proposal, version, and answer are required")
        now = self.clock.wall_now()
        event_id = self._event_id(event_id)
        button = {"id": proposal_id, "answer": answer, "expected_version": version}
        if amendments is not None:
            if not isinstance(amendments, dict) or answer != "accept":
                raise ValueError("Only an accepted proposal can be amended")
            button["amendments"] = amendments
        intent = {"message_id": event_id, "reply_to_proposal_id": proposal_id, "proposal_button": button}
        admission_id = self._store.submit(
            self._user_event(event_id, now, "proposal_button", proposal_id), intent, now, self._ttl,
        )
        self._proposal_awake.set()
        return admission_id

    def supersede_for_direct_action(self, function, *, subject_ref=None, event_id=None):
        """Fence a matching pending chat command before a direct desktop write."""
        self._store.supersede_direct(canonical_tool_name(function), ref_id(subject_ref), self._event_id(event_id))
        self._awake.set()

    def fence_local(self, db, function, args, event_id):
        """Order an applied local event and matching queued model effects in one transaction."""
        function = canonical_tool_name(function)
        self._store.supersede_direct(function, action_fence_target(function, args), event_id, db=db)
        self._awake.set()

    @staticmethod
    def _user_event(event_id, now, reason, selected_ref):
        identity = ref_id(selected_ref)
        return {"trigger_ids": [event_id], "trigger_reasons": [reason], "kind": "user_message",
                "at": timestamp(now), "subject_refs": [identity] if identity else []}

    @property
    def turn_timeout(self) -> timedelta:
        return self._ttl

    def admission_for_message(self, event_id) -> str | None:
        """Find an already admitted desktop input by its original event ID."""
        admission_id = "s2a-" + stable_id(self.user_scope, "user", self._event_id(event_id))
        return admission_id if self._store.state(admission_id) is not None else None

    def ui_events(self):
        return self._store.ui_events()

    def ack_ui_event(self, sequence):
        self._store.ack_ui_event(sequence)

    def reset_chat_context(self):
        clear = getattr(self.engine, "clear_chat_history", None)
        if clear is not None:
            try:
                clear()
            except (OSError, sqlite3.Error) as error:
                log.warning("Immediate System 2 chat cleanup could not finish (%s)", type(error).__name__)

    def decision_records(self, *, limit=12):
        return tuple(normalize_recent_decision(decision) for decision in self._store.decisions(min(max(limit, 1), 50)))

    def jev_shadow_records(self, *, limit=12):
        return self._jev.records(min(max(limit, 1), 50))

    def pending_proposals(self):
        return self._pending_proposals(self.clock.wall_now())

    def _pending_proposals(self, as_of):
        return tuple(_as_dict(value) for value in self.gateway.pending_proposals(
            self.user_scope, as_of=as_of,
        ))

    def start(self):
        with self._lifecycle_lock:
            if self._worker is not None or self._stopping.is_set():
                return
            self._worker = Thread(target=self._work, kwargs={"proposal_buttons": False},
                                  name="mochi-system2", daemon=True)
            self._proposal_worker = Thread(target=self._work, kwargs={"proposal_buttons": True},
                                           name="mochi-system2-proposals", daemon=True)
            self._worker.start()
            self._proposal_worker.start()
            if self.scheduler is not None and self._manage_scheduler:
                self._maintenance = Thread(target=self._schedule, name="mochi-system2-wakes", daemon=True)
                self._maintenance.start()

    def _work(self, *, proposal_buttons):
        awake = self._proposal_awake if proposal_buttons else self._awake
        while not self._stopping.is_set():
            awake.clear()
            try:
                if self._pump_lane(proposal_buttons=proposal_buttons):
                    continue
            except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
                log.warning("System 2 host worker failed (%s)", type(exc).__name__)
            awake.wait(0.25)

    def _schedule(self):
        while not self._stopping.is_set():
            try:
                self.scheduler.poll()
                if self.scheduler.pending_wakes():
                    self._awake.set()
            except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
                log.warning("System 2 scheduler poll failed (%s)", type(exc).__name__)
            self._stopping.wait(0.5)

    def close(self):
        with self._lifecycle_lock:
            if self._stopping.is_set():
                return
            self._stopping.set()
            self._store.stop()
            self._awake.set()
            self._proposal_awake.set()
            self.engine.close()
            if self._worker is not None:
                self._worker.join(timeout=2.0)
            if self._proposal_worker is not None:
                self._proposal_worker.join(timeout=2.0)
            if self._maintenance is not None:
                self._maintenance.join(timeout=2.0)
            if self._thinking is not None:
                self._thinking.close()

    def suspend_background(self):
        self._background_suspended.set()
        self._jev.invalidate()

    def fence_background(self, db):
        self._store.interrupt_background(db)

    def resume_background(self):
        self._background_suspended.clear()
        self._awake.set()

    def _background(self, now):
        if self.scheduler is None or self._background_suspended.is_set():
            return None
        wakes = [wake for wake in self.scheduler.pending_wakes() if wake.user_scope == self.user_scope]
        return self._wake_event(wakes, now)

    def _wake_event(self, wakes, now):
        if not wakes:
            return None
        carried = [original for wake in wakes for original in getattr(wake, "carried_wakes", ())]
        causes = [*wakes, *carried]
        wake_entries = []
        for index, wake in enumerate(causes):
            entry = {
                "kind": wake.kind, "reason": wake.reason, "event_id": wake.event_id,
                "at": timestamp(wake.at), "occurrence_id": wake.occurrence_id, "subject_refs": list(wake.subject_refs),
                "publication_cursor": getattr(wake, "publication_cursor", None),
                "producer_generation": getattr(wake, "producer_generation", None),
            }
            for key in ("phase_elapsed", "task_version", "after_cursor", "original_presentation", "retry_of_event_id",
                        "scope_review_of"):
                if (value := getattr(wake, key, None)) is not None:
                    entry[key] = value
            if changes := getattr(wake, "change_categories", ()):
                entry["change_categories"] = list(changes)
            if index >= len(wakes):
                entry["carried_for_scope_review"] = True
            wake_entries.append(entry)
        event = {
            "trigger_ids": [wake.event_id for wake in wakes],
            "trigger_reasons": list(dict.fromkeys(wake.reason for wake in causes)),
            "kinds": list(dict.fromkeys(wake.kind for wake in causes)),
            "kind": "background", "at": timestamp(now),
            "subject_refs": list(dict.fromkeys(ref for wake in causes for ref in wake.subject_refs)),
            "occurrence_ids": list(dict.fromkeys(wake.occurrence_id for wake in causes if wake.occurrence_id)),
            "wakes": wake_entries,
        }
        if elapsed := [entry["phase_elapsed"] for entry in wake_entries if "phase_elapsed" in entry]:
            event["phase_elapsed"] = elapsed
        return event, now + self._ttl

    def _claim_wake_events(self, ids, now, db):
        if self._background_suspended.is_set():
            return None
        options = {"coalesce": True} if semantic_background_enabled() and hasattr(self.scheduler, "retry_wakes") else {}
        return self._wake_event(self.scheduler.claim_wakes(ids, now=now, db=db, **options), now)

    def _business_context(self, admission, as_of, catalog=None) -> dict:
        with self._store.connect() as db:
            db.execute("BEGIN")
            settings = self.settings.read(db=db)
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            phase = None
            if "phase_views" in tables:
                current = db.execute("SELECT view FROM phase_views WHERE active = 1").fetchone()
                phase = json.loads(current[0]) if current else None
            items = []
            intent = admission.user_intent or {}
            selected_ref = intent.get("selected_ref")
            selected = ref_id(selected_ref)
            selection = {}
            if (admission.source == "background" and semantic_background_enabled() and "phase_views" in tables
                    and (phase is None or phase.get("state") == "elapsed")):
                latest = db.execute("SELECT view FROM phase_views ORDER BY rowid DESC LIMIT 1").fetchone()
                predecessor = json.loads(latest[0]) if latest else None
                if predecessor and predecessor.get("state") == "elapsed":
                    selection["phase_predecessor"] = {key: predecessor[key] for key in ("id", "version", "kind")}
            semantic = admission.source == "user" and not intent.get("proposal_button")
            recent = self._store.decisions(6, current_chat_only=True, db=db) if semantic else ()
            recent_actions = [{key: action[key] for key in ("action", "subject_ref", "outcome")}
                              for decision in recent for action in decision.get("action_results", ())
                              if action.get("outcome") == "committed" and action.get("subject_ref")]
            turn_refs = set()
            if semantic:
                for _, name, _, receipt in self._store.calls(admission.admission_id, db=db):
                    if receipt and _tool_outcome(name, receipt) == "committed" and (subject := receipt.get("subject_ref")):
                        turn_refs.add(ref_id(subject))
            recent_refs = {ref_id(action["subject_ref"]) for action in recent_actions}
            catalog = catalog or {}
            listed_items = catalog.get("items", ())
            listed_habits = catalog.get("habits", ())
            selector = {
                "phase": ("phase_views", "view", "selected_phase"),
                "interval": ("phase_intervals", "interval", "selected_interval"),
                "recovery": ("phase_recovery", "interval", "selected_recovery"),
            }.get(ref_kind(selected_ref))
            if selector is not None and selected is not None:
                table, column, key = selector
                if table in tables:
                    selected_row = db.execute(f"SELECT {column} FROM {table} WHERE id = ?", (selected,)).fetchone()
                    if selected_row:
                        selection[key] = json.loads(selected_row[0])
            if admission.source == "user" and "tasks" in tables:
                for row in db.execute("SELECT view FROM tasks ORDER BY rowid DESC"):
                    task = json.loads(row[0])
                    draft = task["draft"]
                    identity = task["task_id"]
                    occurrence = f'{identity}:{task["occurrence"]}'
                    visible = selected in (identity, occurrence) or identity in turn_refs or identity in listed_items
                    recent_candidate = semantic and not selected and identity in recent_refs
                    if (task.get("archived_at") and identity not in listed_items) or not (visible or recent_candidate):
                        continue
                    item = {"id": identity, "version": task["version"], "type": draft["item_type"],
                            "status": task.get("issue_status") or task["status"]}
                    if visible:
                        item["title"] = draft["content"]
                    if draft.get("reminder_enabled", draft["item_type"] == "reminder"):
                        item["occurrence_id"] = occurrence
                    item["updated_at"] = task.get("updated_at") or task.get("confirmed_at") or task.get("created_at")
                    items.append(item)
            habits = []
            if admission.source == "user" and "pet_habits" in tables:
                for row in db.execute("SELECT habit FROM pet_habits WHERE user_scope = ?", (self.user_scope,)):
                    habit = json.loads(row[0])
                    identity = habit["id"]
                    if identity == selected or identity in turn_refs or identity in listed_habits:
                        habits.append(habit)
                    elif semantic and not selected and identity in recent_refs:
                        habits.append({key: habit[key] for key in ("id", "version", "status")})
            if semantic:
                selection["recent_user_actions"] = recent_actions
        enabled = {key: value for key, value in settings.to_dict().items()
                   if not key.startswith(("observation_", "document_")) and key not in {"input_mode", "jev_mode"}}
        return {"current_phase": phase, "items": items, "habits": habits, "enabled_settings": enabled, **selection}

    def _observation_privacy_marker(self):
        reader = self.context_reader
        if isinstance(reader, DesktopObservationInput):
            reader = reader.reader
        read = getattr(reader, "read_privacy_marker", None)
        generation, epoch, locked = read() if read is not None else (None, 0, None)
        lock_probe = getattr(self.scheduler, "lock_probe", None)
        if locked is not True and lock_probe is not None and lock_probe() is True:
            locked = True
        return generation, epoch, locked

    def _jev_context(self, admission, as_of, *, active_gate):
        if self._background_suspended.is_set():
            return {"bypass": "background_suspended"}
        marker = self._observation_privacy_marker()
        if marker[2] is True:
            return {"bypass": "observation_unavailable"}
        schedule = (self.scheduler.jev_tick_context(as_of, active_gate=True) if active_gate
                    else self.scheduler.jev_tick_context(as_of))
        if "bypass" in schedule:
            return schedule
        settings, head = schedule["settings"], schedule["head"]
        raw = self.context_reader.read_observation_context(as_of)
        if raw.current_context.screen_locked is True or self._observation_privacy_marker() != marker:
            return {"bypass": "observation_unavailable"}
        # The Jev projection derives closed-set facts locally. Document detail
        # has no Jev grant and never enters this projection.
        observation = project_observation_context(
            raw, share_summary=True, excluded_apps=settings.observation_excluded_apps,
            excluded_domains=settings.observation_excluded_domains, restrict_legacy_summaries=True,
        )
        current = observation.get("current")
        if current and (head.current is None or head.current_status != "fresh"
                        or (current["activity_kind"], current["state"]) != (head.current.activity_kind, head.current.state)):
            observation.update(current=None, current_status="context_changed",
                               interruptibility={"status": "context_changed", "current": None})
        caps = self.display_capabilities() if callable(self.display_capabilities) else self.display_capabilities
        context = {
            **observation, "as_of": as_of.isoformat(), "trigger_reasons": admission.event["trigger_reasons"],
            "current_phase": schedule["current_phase"], "enabled_settings": settings.to_dict(),
            "display_capabilities": caps or {}, "eligible_items": schedule["eligible_items"],
            "pending_proposals": schedule["pending_proposals"], "recent_contacts": schedule["recent_contacts"],
            "jev_feedback_proposals": schedule["jev_feedback_proposals"], "jev_activity_scope": head.foreground_key,
            "jev_exact_feedback_provenance": True,
        }
        return {"context": context, "next_tick_in_s": schedule["next_tick_in_s"], "share_text": marker[2] is False,
                "guard": (marker, head.producer_generation, raw.current_context.activity_id,
                          settings.observation_generation, settings.version)}

    def _observation(self, as_of, *, historical=False, document_query=False, include_capture_health=False,
                     history_start=None, history_end=None):
        try:
            reader = self.context_reader
            if historical and isinstance(reader, DesktopObservationInput):
                reader = reader.reader
            expansion = {key: value for key, value in {"history_start": history_start, "history_end": history_end}.items()
                         if value is not None}
            settings = self.settings.read()
            if historical and type(reader) is ObservationContextReader:
                expansion["policy_generation"] = settings.observation_generation
            observation = reader.read_observation_context(as_of, **expansion)
            locked = self._observation_privacy_marker()[2] is True
        except (sqlite3.Error, OSError, ValueError):
            return project_observation_context(ObservationContext.empty(as_of))
        # The DSH engine reprojects before injection and rechecks each recipient
        # on the actual send. Keep injectable engines on the default projection.
        return project_observation_context(
            observation, share_summary=self._trusted_projection,
            document_sources=settings.document_local_sources if self._trusted_projection and document_query else (),
            include_document_source=self._trusted_projection,
            excluded_apps=settings.observation_excluded_apps, excluded_domains=settings.observation_excluded_domains,
            paused=settings.observation_paused, suppress_details=locked, historical=historical,
            include_capture_health=include_capture_health, restrict_legacy_summaries=self._trusted_projection,
        )

    def _shares_background_text(self):
        return semantic_background_enabled() and text_sharing_allowed(
            self.settings.read(), self._routes.snapshot(SYSTEM2), self._observation_privacy_marker()[2],
        )

    def _timing_context_sharing(self, candidates, model_route, *, db):
        if (not candidates or not semantic_background_enabled() or self._background_suspended.is_set()
                or self._observation_privacy_marker()[2] is True):
            return False, frozenset()
        current = self._routes.snapshot(SYSTEM2, db=db)
        if (model_route is not None and (current.route_generation, current.consent_generation, current.verified)
                != (model_route.route_generation, model_route.consent_generation, model_route.verified)):
            return False, frozenset()
        if text_sharing_allowed(self.settings.read(db=db), current, False):
            return True, frozenset()
        route_binding = verified_route_binding(model_route)
        if route_binding is None:
            return False, frozenset()
        approved = set()
        for item in candidates:
            text = item["rule"]["timing_context"]
            if db.execute("""
                SELECT 1 FROM item_chat_timing_context WHERE task_id=? AND user_scope=? AND clause_digest=?
                AND route_generation=? AND consent_generation=?
            """, (item["id"], self.user_scope, condition_digest(text), *route_binding)).fetchone():
                approved.add((item["occurrence_id"], text))
        return False, frozenset(approved)

    def _can_act_on_timing_context(self, candidates, model_route, *, db):
        if any(not item["rule"].get("timing_context") for item in candidates):
            return False
        share, approved = self._timing_context_sharing(candidates, model_route, db=db)
        return share or all((item["occurrence_id"], item["rule"]["timing_context"]) in approved for item in candidates)

    def _project_timing_context(self, context, projected, model_route):
        conditions = [item for key in ("eligible_items", "recheck_items") for item in context[key]
                      if isinstance(item.get("occurrence_id"), str)
                      and isinstance((item.get("rule") or {}).get("timing_context"), str)]
        if conditions:
            with self._store.connect() as db:
                db.execute("BEGIN")
                share, approved = self._timing_context_sharing(conditions, model_route, db=db)
            include_candidate_timing_context(context, projected, share=share, approved_contexts=approved)

    def _snapshot(self, admission, as_of, *, catalog=None, model_route=None, **observation_options):
        schedule = self.scheduler.snapshot(as_of) if self.scheduler is not None else {}
        observation = self._observation(as_of, **observation_options)
        domain = self._business_context(admission, as_of, catalog)
        relevant_ids = {item["id"] for item in domain["items"] if "title" in item}
        eligible = [item for value in schedule.get("eligible_items", ()) if
                    (item := _as_dict(value)) and (admission.source == "background" or item.get("id") in relevant_ids)]
        rechecks = []
        occurrences = admission.event.get("occurrence_ids", ())
        if occurrences and self.scheduler is not None and hasattr(self.scheduler, "recheck_items"):
            rechecks = [_as_dict(value) for value in self.scheduler.recheck_items(occurrences, as_of)]
        for item in eligible + rechecks:
            if isinstance(item.get("occurrence"), dict):
                item.setdefault("occurrence_id", item["occurrence"].get("id"))
        caps = self.display_capabilities() if callable(self.display_capabilities) else self.display_capabilities
        context = {
            **domain, **observation,
            "as_of": as_of.isoformat(),
            "timezone": self.timezone,
            "trigger_reasons": admission.event["trigger_reasons"],
            "eligible_items": eligible,
            "recheck_items": rechecks,
            "pending_proposals": list(self._pending_proposals(as_of)),
            "display_capabilities": caps or {},
            "recent_decisions": [
                {key: value for key, value in decision.items() if key not in _THINKING_DECISION_FIELDS}
                for decision in self._store.decisions(6, background_only=True, exclude_jev_defers=True)
            ] if admission.source == "user" or semantic_background_enabled() else [],
            "opportunity_id": schedule.get("opportunity_id"),
            "publication_cursor": schedule.get("publication_cursor"),
        }
        if "recent_contacts" in schedule:
            context["recent_contacts"] = schedule["recent_contacts"]
        if "current_phase" in schedule:
            context["current_phase"] = schedule["current_phase"]
        if elapsed := admission.event.get("phase_elapsed"):
            context["phase_elapsed"] = elapsed
        observed = context["current"]
        head = schedule.get("current")
        if schedule and observed and (head is None
                or observed.get("context_revision") != getattr(head, "context_revision", None)
                or observed.get("observed_at") != head.observed_at.isoformat()):
            context["current"], context["current_status"] = None, "context_changed"
            context["interruptibility"] = {"status": "context_changed", "current": None}
        observed_fields = {key: context[key] for key in OBSERVATION_CONTEXT_FIELDS if key in context}
        projected = project_business_result(context) | observed_fields
        if admission.source == "background":
            self._project_timing_context(context, projected, model_route)
        return projected, schedule

    @staticmethod
    def _authority_context(context, schedule):
        versions = {"settings:default": context["enabled_settings"]["version"]}
        for kind, values in (
            ("item", context["items"] + context["eligible_items"] + context["recheck_items"]),
            ("habit", context["habits"]),
            ("proposal", context["pending_proposals"]),
            ("phase", [phase for phase in (context["current_phase"], context.get("selected_phase"),
                                        context.get("phase_predecessor")) if phase]),
            ("interval", [context["selected_interval"]] if context.get("selected_interval") else []),
            ("recovery", [context["selected_recovery"]] if context.get("selected_recovery") else []),
        ):
            for value in values:
                identity = ref_id(value.get("id", value.get("task_id", value.get("proposal_id"))))
                version = value.get("version")
                if identity is not None and type(version) is int:
                    versions[f"{kind}:{identity}"] = version
                    versions.setdefault(identity, version)
                    occurrence = value.get("occurrence_id") or (value.get("occurrence") or {}).get("id")
                    if occurrence:
                        versions[f"occurrence:{occurrence}"] = version
        observed = context["current"] or {}
        return {
            "context_revision": observed.get("context_revision"),
            "observation_valid_until": observed.get("valid_until"),
            "observation_cursor": schedule.get("publication_cursor"),
            "observation_generation": schedule.get("producer_generation"),
            "opportunity_id": schedule.get("opportunity_id"),
            "expected_versions": versions,
        }

    def _call(self, admission, bound, context, grants, name, native_call_id, args, *,
              step_id=None, check_model_policy=None, catalog=None, model_route=None):
        if (not isinstance(name, str) or not isinstance(native_call_id, str) or not native_call_id
                or not isinstance(args, dict)):
            return {"call_id": native_call_id, "status": "rejected", "error_code": "INVALID_ARGUMENT"}
        name = canonical_tool_name(name)
        now = self.clock.wall_now()
        step_id = step_id or admission.step_id
        semantic = grants.get(name, {}).get("semantic_chat") is True
        invalid_fields = None
        try:
            args = validate_tool_args(name, args, relative_time=semantic)
            _validate_timing_context(args, (admission.user_intent or {}).get("utterance") or "")
            if semantic:
                args = materialize_chat_times(name, args, admission.created_at,
                                              admission.event.get("timezone", self.timezone))
                args = validate_tool_args(name, args)
        except ValidationError as exc:
            invalid_fields = [{"field": ".".join(map(str, error["loc"])), "code": error["type"]}
                              for error in exc.errors(include_url=False, include_context=False, include_input=False)][:8]
        except (KeyError, ValueError, TypeError) as exc:
            invalid_fields = [{"field": "timing", "code": str(exc)}] if semantic else []
        if invalid_fields is not None and not semantic:
            return {"call_id": native_call_id, "status": "rejected", "error_code": "INVALID_ARGUMENT"}
        conditions = _timing_context_targets(name, args, context) if admission.source == "background" else []
        if conditions:
            with self._store.connect() as db:
                db.execute("BEGIN")
                if not self._can_act_on_timing_context(conditions, model_route, db=db):
                    return {"call_id": native_call_id, "status": "rejected", "error_code": "NOT_AUTHORIZED"}
        timing_binding = None
        route_binding = verified_route_binding(model_route)
        if invalid_fields is None and semantic and route_binding is not None and (quote := _chat_timing_context(name, args)):
            timing_binding = (condition_digest(quote), *route_binding)

        def check_policy(db):
            if check_model_policy is not None:
                check_model_policy(db)
            if conditions and not self._can_act_on_timing_context(conditions, model_route, db=db):
                raise CloudRouteError("System 2 timing condition authorization changed")
            if timing_binding is not None:
                self._routes.check(model_route, db=db)

        attempt_target = _chat_attempt_target(name, args) if semantic else None
        command_id, prior = self._store.register_call(
            admission, step_id, native_call_id, name, args, now, validation_error=invalid_fields,
            attempt_target=attempt_target,
        )
        if prior is not None:
            if name not in READ_TOOLS:
                prior.setdefault("outcome", _tool_outcome(name, prior))
            return project_business_result({key: value for key, value in prior.items() if key != "_attempt_target"})
        authority = ToolAuthority(
            admission.admission_id, step_id, command_id, admission.generation, self.user_scope,
            "user" if admission.source == "user" else "agent", admission.event["trigger_ids"][0],
            admission.created_at, admission.expires_at,
            subject_refs=tuple(admission.event["subject_refs"]),
            context_revision=bound["context_revision"], observation_cursor=bound["observation_cursor"],
            observation_generation=bound["observation_generation"],
            observation_valid_until=datetime.fromisoformat(bound["observation_valid_until"])
            if bound["observation_valid_until"] else None,
            opportunity_id=bound["opportunity_id"],
            proposal_id=(admission.user_intent or {}).get("reply_to_proposal_id"),
            expected_versions=bound["expected_versions"],
            check_model_policy=check_policy if conditions or timing_binding is not None else check_model_policy,
            timing_context_binding=timing_binding,
        )
        result = self._execute(name, args, authority, context, admission, catalog, model_route)
        if name not in READ_TOOLS:
            result.setdefault("outcome", _tool_outcome(name, result))
        # Observation and other private read views need not survive the turn.
        persisted = {key: value for key, value in result.items()
                     if name not in READ_TOOLS or key in {"call_id", "status", "error_code"}}
        if attempt_target is not None:
            persisted["_attempt_target"] = attempt_target
        self._store.save_call_result(command_id, persisted)
        return result if name == "context.read" else project_business_result(result)

    def _read_scope(self, name, args, context, admission):
        """Limit model reads to current-context objects or a user-selected record."""
        intent = admission.user_intent or {}
        selected = ref_id(intent.get("selected_ref"))
        target = ref_id(args.get("id"))
        if name in {"item.get", "item.list"}:
            if name == "item.list" and admission.source == "user":
                return True
            visible = {ref_id(view.get("id")) for key in ("items", "eligible_items", "recheck_items")
                       for view in context.get(key, ())}
            return visible if name == "item.list" else target in visible
        if name in {"habit.get", "habit.list"} or (name == "settings.get" and args["scope"] == "habit"):
            if name == "habit.list" and admission.source == "user":
                return True
            visible = {ref_id(view.get("id")) for view in context["habits"]}
            return visible if name == "habit.list" else target in visible
        if name == "phase.get" or (name == "settings.get" and args["scope"] == "current"):
            return not target or target in {selected, (context["current_phase"] or {}).get("id")}
        if name == "command.get_result":
            command_id = args["command_id"]
            return any(
                call[0] == command_id for call in self._store.calls(admission.admission_id)
            )
        return True

    def _execute(self, name, args, authority, context, admission, catalog, model_route):
        try:
            if name == "context.read":
                query_now = self.clock.wall_now()
                at = datetime.fromisoformat(args["as_of"]) if args.get("as_of") else query_now
                history_start = datetime.fromisoformat(args["history_start"]) if args.get("history_start") else None
                history_end = datetime.fromisoformat(args["history_end"]) if args.get("history_end") else None
                window = args.get("activity_window")
                if window and not window_within_range(window, at, history_start, history_end):
                    return {"call_id": authority.call_id, "status": "rejected", "error_code": "INVALID_ARGUMENT"}
                if at > query_now or not at - timedelta(hours=1) <= (history_start or at - timedelta(hours=1)) < (
                    history_end or at
                ) <= at:
                    return {"call_id": authority.call_id, "status": "rejected", "error_code": "INVALID_ARGUMENT"}
                document_query = (args.get("include_document_source") is True if admission.source == "user"
                                  else semantic_background_enabled())
                observation_options = {"document_query": document_query,
                                       "history_start": None if window else history_start,
                                       "history_end": None if window else history_end,
                                       "include_capture_health": args.get("include_capture_health") is True}
                if args.get("as_of"):
                    business = {key: val for key, val in context.items() if key not in OBSERVATION_CONTEXT_FIELDS}
                    view = {**project_business_result(business),
                            **self._observation(at, historical=True, **observation_options),
                            "as_of": at.isoformat()}
                else:
                    view, _ = self._snapshot(admission, at, catalog=catalog, model_route=model_route,
                                             **observation_options)
                if window:
                    windows = view.get("activity_windows", {})
                    view = {"as_of": view["as_of"], "activity_windows": {
                        key: value for key, value in windows.items() if window in ("both", key)
                    }}
                return {"call_id": authority.call_id, "status": "applied", "view": view}
            permitted = self._read_scope(name, args, context, admission) if name in READ_TOOLS else True
            if permitted is False:
                return {"call_id": authority.call_id, "status": "rejected", "error_code": "NOT_AUTHORIZED"}
            if isinstance(permitted, set) and not permitted:
                return {"call_id": authority.call_id, "status": "applied", "view": []}
            result = _as_dict(self.gateway.execute(name, args, authority))
            result.setdefault("call_id", authority.call_id)
            if isinstance(permitted, set) and isinstance(result.get("view"), list):
                result["view"] = [view for view in result["view"] if ref_id(view.get("id")) in permitted]
            return result
        except (TimeoutError, sqlite3.Error, OSError, RuntimeError) as exc:
            log.warning("System 2 tool result unavailable (%s)", type(exc).__name__)
            result = self._lookup(authority.call_id)
            return result or {"call_id": authority.call_id, "status": "timeout", "error_code": "RESULT_UNKNOWN"}
        except (TypeError, ValueError):
            return {"call_id": authority.call_id, "status": "rejected", "error_code": "INVALID_ARGUMENT"}

    def _lookup(self, command_id):
        try:
            value = self.gateway.get_result(command_id, user_scope=self.user_scope)
        except (TimeoutError, sqlite3.Error, OSError):
            return None
        return _as_dict(value) if value is not None else None

    def _receipts(self, admission_id):
        receipts = []
        for command_id, name, declared_reason, recorded in self._store.calls(admission_id):
            if name in READ_TOOLS:
                continue
            if recorded is None or recorded.get("status") == "timeout":
                recorded = self._lookup(command_id) or recorded
            if recorded is None:
                recorded = {"call_id": command_id, "status": "timeout", "error_code": "RESULT_UNKNOWN"}
            declared_reason = normalize_observation_state(declared_reason)
            if declared_reason in _REASONS:
                recorded = {**recorded, "decision_reason": declared_reason}
            receipts.append((name, recorded))
        return receipts

    def _decision(self, admission, now, receipts, engine_reply, failure, context):
        refs = list(admission.event["subject_refs"])
        code = failure or "quiet"
        action = "quiet"
        result_ref = next_check = None
        level = None
        if receipts:
            name, result = receipts[-1]
            action = "quiet" if result.get("outcome") == "quiet" else name
            level = result.get("interruption_level")
            code = result.get("decision_reason") if _original_status(result) in _SUCCESS else None
            code = code or ("quiet" if action == "quiet" else _reason(result))
            result_ref = result.get("delivery_id") or result.get("subject_ref") or result.get("call_id")
            if result.get("subject_ref"):
                refs.append(result["subject_ref"])
            next_check = result.get("retry_at")
            explanation = (
                tr(*_REASONS.get(code, _ACTION_LABELS.get(action, _HANDLED)))
                if _original_status(result) in _SUCCESS
                else tr("这次未能完成该操作。", "The action could not be completed.")
            )
        elif failure:
            action = failure
            explanation = tr(*_REASONS.get(code, ("这次未能完成判断。", "This check could not be completed.")))
        else:
            if admission.source == "background" and engine_reply.text.startswith("{"):
                try:
                    parsed = json.loads(engine_reply.text)
                    proposed_code = normalize_observation_state(parsed.get("reason_code")) if isinstance(parsed, dict) else None
                    if isinstance(proposed_code, str) and proposed_code in _REASONS:
                        code = proposed_code
                except (ValueError, TypeError):
                    pass
            elif admission.source == "user":
                action = "reply"
            explanation = tr(*_REASONS[code])
        if admission.source == "background" and semantic_background_enabled() and not failure:
            if action == "quiet" or action in {"reminder.recheck", "observation.wait_fresh", "decision.recheck"}:
                level = "quiet"
        return {"decision_id": admission.admission_id, "trigger_ids": admission.event["trigger_ids"],
                "as_of": timestamp(now), "context_revision": (context.get("current") or {}).get("context_revision"),
                "action": action, "reason_code": code, "explanation": explanation,
                "subject_refs": refs, "next_check_at": next_check, "result_ref": result_ref,
                **({"interruption_level": level} if level else {}),
                "action_results": [
                    {key: result[key] for key in ("subject_ref", "delivery_id", "call_id", "error_code",
                                                  "retryable", "presentation_receipt", "interruption_level") if key in result}
                    | {"action": name, "outcome": _tool_outcome(name, result)} for name, result in receipts
                ]}

    def _user_reply(self, admission, receipts, reply, failure):
        if admission.source != "user":
            return None
        timezone = admission.event.get("timezone", self.timezone)
        if (admission.user_intent or {}).get("proposal_button") and receipts:
            return _with_reply_source(_result_reply(*receipts[-1], timezone), "program")
        actions = []
        parts = []
        for index, (name, result) in enumerate(receipts):
            target = result.get("_attempt_target")
            corrected = (
                target is not None
                and result.get("error_code") in _STALE | {"INVALID_ARGUMENT", "NOT_AUTHORIZED"}
                and any(later.get("_attempt_target") == target and _original_status(later) in _SUCCESS
                        for _, later in receipts[index + 1:])
            )
            if corrected:
                continue
            action = _result_reply(name, result, timezone)
            actions.append(action)
            source = "program" if action["status"] in _SUCCESS else "status"
            parts.append({"source": source, "text": action["text"]})
        if failure:
            parts.append({"source": "status", "text": tr(*_REASONS.get(failure, ("这次判断没有完成。", "This check could not be completed.")))})
        elif reply.text.strip():
            parts.append({"source": "model", "text": reply.text})
        if not parts:
            parts.append({"source": "status", "text": tr("这次没有收到答复。", "No reply was received.")})
        if not failure and len(actions) == len(parts) == 1:
            return {**actions[0], "parts": parts}
        status = failure
        if not status:
            if actions:
                successes = sum(action["status"] in _SUCCESS for action in actions)
                status = "applied" if successes == len(actions) else "partial" if successes else "rejected"
            else:
                status = "answered" if reply.text.strip() else "failed"
        return {"text": "\n".join(part["text"] for part in parts), "status": status,
                **({"actions": actions} if actions else {}), "parts": parts}

    def _finish_jev_defer(self, admission, as_of, save_defer):
        decision = self._decision(admission, as_of, (), EngineReply(""), None, {})
        decision.update(action="jev_defer", reason_code="jev_defer", run_outcome="jev_deferred",
                        explanation=tr("Jev 将本轮检查延后到下一个周期。", "Jev deferred this check to the next tick."),
                        finished_at=timestamp(self.clock.wall_now()))

        def before_finish(db):
            return (not self._background_suspended.is_set()
                    and not self.scheduler.jev_priority_pending(self.clock.wall_now(), db=db)
                    and save_defer(db))

        return self._store.finish(admission, decision, None, None, PROMPT_VERSION,
                                  expected_state="running", before_finish=before_finish)

    def _finish(self, admission, engine_reply, failure, context, as_of, *, button_result=None, real_review=None):
        current = self._store.state(admission.admission_id)
        receipts = self._receipts(admission.admission_id)
        if not receipts and button_result is not None:
            receipts = [("proposal.resolve", button_result)]
        if current.state in {"superseded", "interrupted"}:
            failure = current.state
            engine_reply = EngineReply("")
        reviewed_at = jev_review = None
        if not failure and real_review is not None:
            reviewed_at, jev_review = real_review
        response = self._user_reply(admission, receipts, engine_reply, failure)
        decision = self._decision(admission, as_of, receipts, engine_reply, failure, context)
        if failure:
            decision["failure"] = failure
            outcome = "interrupted" if failure in {"superseded", "interrupted"} else "failed"
        elif receipts:
            result = decision["action_results"][-1]["outcome"]
            outcome = result if isinstance(result, str) and result in THINKING_TOOL_OUTCOMES else "unknown"
        elif response is not None:
            outcome = "answered" if response["status"] == "answered" else "failed"
        else:
            outcome = "quiet"
        decision["run_outcome"] = outcome
        recover_wakes = review_scope = None
        if admission.source == "background" and semantic_background_enabled():
            recover_at = self.clock.wall_now()
            if failure == "scope_changed" and hasattr(self.scheduler, "schedule_scope_review"):
                def review_scope(db):
                    self.scheduler.schedule_scope_review(admission.admission_id,
                                                         trigger_ids=admission.event["trigger_ids"],
                                                         now=recover_at, db=db)
            elif (failure in {"interrupted", "model_unavailable", "expired_request"}
                  and hasattr(self.scheduler, "retry_wakes")):
                def recover_wakes(db):
                    self.scheduler.retry_wakes(admission.event["trigger_ids"], now=recover_at,
                                               immediate=failure == "interrupted", db=db)

        version = (engine_reply.metadata or {}).get("prompt_version", PROMPT_VERSION)
        decision["finished_at"] = timestamp(self.clock.wall_now())
        saved = self._store.finish(
            admission, decision, response, engine_reply.session_id, version,
            expected_state=current.state, recover_wakes=recover_wakes, review_scope=review_scope,
            model_reviewed_at=reviewed_at, jev_review=jev_review,
        )
        if saved and self._thinking is not None:
            reason = failure or decision["reason_code"]
            publish_thinking(
                self._thinking, admission.admission_id, "finished", action=decision["action"],
                outcome=outcome, reason_code=reason if reason in _THINKING_DECISION_REASONS else "unknown",
            )

    def _chat_after_commit(self, admission, intent, bound, subject_ref, version, catalog):
        context, schedule = self._snapshot(admission, self.clock.wall_now(), catalog=catalog)
        versions = self._authority_context(context, schedule)["expected_versions"]
        kind, _, identity = subject_ref.partition(":")

        def affected(key):
            return key in {subject_ref, identity} or (kind == "item" and key.startswith(f"occurrence:{identity}:"))

        # Carry forward this receipt's changes without swapping version guards on
        # unrelated objects that may have changed while the model was running.
        expected = {key: value for key, value in bound["expected_versions"].items() if not affected(key)}
        if type(version) is int:
            expected[subject_ref] = version
            if kind != "settings":
                expected[identity] = version
            expected.update((key, value) for key, value in versions.items() if affected(key) and value == version)
        updated = {**bound, "expected_versions": expected}
        return context, updated, chat_grants(intent, context)

    def _run(self, admission, as_of):
        if not admission.created_at <= as_of < admission.expires_at:
            self._finish(admission, EngineReply(""), "expired_request", {}, as_of)
            return
        intent = admission.user_intent if admission.source == "user" else None
        button = intent.get("proposal_button") if intent else None
        if not button:
            publish_thinking(self._thinking, admission.admission_id, "preparing")
        semantic_chat = intent is not None and not button
        semantic_background = admission.source == "background" and semantic_background_enabled()
        observation_generation = self.settings.read().observation_generation
        observation_marker = self._observation_privacy_marker()
        model_route = self._routes.snapshot(SYSTEM2)
        context, schedule = self._snapshot(admission, as_of, model_route=model_route, document_query=semantic_background)
        if semantic_chat:
            timezone = admission.event.get("timezone", self.timezone)
            intent = {**intent, "requested_at": admission.created_at.astimezone(resolve_timezone(timezone)).isoformat(),
                      "timezone": timezone}
            grants = chat_grants(intent, context)
        elif button:
            grants = proposal_button_grants(button)
        else:
            grants = background_grants(context)
        bound = self._authority_context(context, schedule)
        if not self._store.bind(admission, grants, bound):
            return
        if button:
            result = self._call(admission, bound, context, grants, "proposal.resolve", intent["message_id"], button,
                                step_id=f'ui:{intent["message_id"]}')
            self._finish(admission, EngineReply(""), None, context, as_of, button_result=result)
            return
        tool_lock = Lock()
        cached = {}
        catalog = {"items": set(), "habits": set()}
        needs_refresh = refreshed = False
        selection = select_prompt(admission.source, admission.event, context, grants,
                                  semantic_background=semantic_background)
        changed_scope = False
        active_contact_sent = False

        def needs_new_sections(current, current_grants):
            if not semantic_background or selection.version != SPLIT_PROMPT_VERSION:
                return False
            updated = select_prompt(admission.source, admission.event, current, current_grants,
                                    semantic_background=True)
            return updated.version != selection.version or not set(updated.section_names).issubset(selection.section_names)

        def bind(current, updated, new_grants):
            nonlocal context, bound
            if self._store.bind(admission, new_grants, updated):
                context, bound = current, updated
                grants.clear()
                grants.update(new_grants)

        def call_tool(name, call_id, args, *, step_id=None, check_model_policy=None):
            nonlocal needs_refresh, refreshed, changed_scope, active_contact_sent
            with tool_lock:
                try:
                    function = canonical_tool_name(name)
                    if function == "reminder.present" and isinstance(args, dict) and isinstance(args.get("presentation"), str):
                        args = validate_tool_args(function, args)
                    key = name, call_id, json_text(args)
                    previous = cached.get(key)
                except (TypeError, ValueError):
                    return {"call_id": call_id, "status": "rejected", "error_code": "INVALID_ARGUMENT"}
                if previous is not None:
                    return previous
                if changed_scope:
                    return {"call_id": call_id, "status": "rejected", "error_code": "STALE_CONTEXT"}
                proactive = semantic_background and selection.version == SPLIT_PROMPT_VERSION and function in {
                    "proposal.offer", "reminder.present", "pet.present",
                }
                if (proactive and function == "proposal.offer" and isinstance(args, dict)
                        and args.get("function") in ("phase.pause", "phase_pause")
                        and (not selection.focus_evidence_2m or not self._shares_background_text()
                             or not _pause_evidence_available(context))):
                    return {"call_id": call_id, "status": "rejected", "error_code": "STALE_CONTEXT"}
                presentation = (args.get("presentation") or {}) if isinstance(args, dict) else {}
                level = args.get("level") if function == "pet.present" and isinstance(args, dict) else (
                    presentation.get("level") if isinstance(presentation, dict) else None
                )
                active_contact = proactive and level not in ("quiet", "passive")
                if active_contact and active_contact_sent:
                    return {"call_id": call_id, "status": "rejected", "error_code": "NOT_AUTHORIZED",
                            "message": "本轮已发起主动提醒，其他候选可静默处理或安排复查。"}
                if (needs_refresh and not refreshed and function == "context.read"
                        and isinstance(args, dict) and not args.get("as_of")):
                    current, current_schedule = self._snapshot(admission, self.clock.wall_now(), catalog=catalog,
                                                               model_route=model_route)
                    new_grants = chat_grants(intent, current) if semantic_chat else background_grants(current)
                    if needs_new_sections(current, new_grants):
                        changed_scope = True
                        return {"call_id": call_id, "status": "rejected", "error_code": "STALE_CONTEXT"}
                    if semantic_chat or semantic_background or new_grants == grants:
                        # Refresh guards only for functions offered in the original turn.
                        bind(current, self._authority_context(current, current_schedule),
                             {name: value for name, value in new_grants.items() if name in grants})
                    refreshed = True
                result = self._call(admission, bound, context, grants, name, call_id, args, step_id=step_id,
                                    check_model_policy=check_model_policy, catalog=catalog, model_route=model_route)
                if (semantic_background and selection.version == SPLIT_PROMPT_VERSION and function == "context.read"
                        and not args.get("as_of") and not args.get("activity_window")
                        and isinstance(view := result.get("view"), dict)
                        and needs_new_sections(view, background_grants(view))):
                    changed_scope = True
                    return {"call_id": call_id, "status": "rejected", "error_code": "STALE_CONTEXT"}
                cached[key] = result
                if (active_contact and result.get("outcome") not in {"quiet", "deferred", "rejected"} and
                        (result.get("delivery_id") or result.get("status") in {"applied", "accepted", "timeout"})):
                    active_contact_sent = True
                if semantic_chat and result.get("status") == "applied" and function in {"item.list", "habit.list"}:
                    field = "items" if function == "item.list" else "habits"
                    candidates = {view["id"]: view for view in context[field]}
                    views = result.get("view") or []
                    catalog[field].update(view["id"] for view in views)
                    candidates.update((view["id"], view) for view in views)
                    current = {**context, field: list(candidates.values())}
                    updates = self._authority_context(current, {})["expected_versions"]
                    # A catalog read adds newly seen identities. Existing write guards
                    # change only after an explicit refresh or this turn's own writes.
                    updated = {**bound, "expected_versions": updates | bound["expected_versions"]}
                    bind(current, updated, chat_grants(intent, current))
                if (semantic_chat and function not in READ_TOOLS and result.get("outcome") == "committed"
                        and (subject_ref := result.get("subject_ref"))):
                    bind(*self._chat_after_commit(
                        admission, intent, bound, subject_ref, result.get("actual_version"), catalog,
                    ))
                needs_refresh = needs_refresh or result.get("error_code") in _STALE
                return result

        publication = None
        if self._thinking is not None and context["current"] is not None:
            producer, cursor = schedule.get("producer_generation"), schedule.get("publication_cursor")
            if isinstance(producer, str) and type(cursor) is int and cursor > 0:
                # _snapshot matches the current projection to the scheduler head.
                publication = (producer, cursor)
        request = TurnRequest(
            admission.admission_id, admission.step_id, selection.text + output_language_instruction(), json_text({
                "origin": admission.source,
                "semantic_chat": semantic_chat,
                "semantic_background": semantic_background,
                "event": admission.event,
                "context": context,
                "user_intent": intent,
                "grants": grants,
            }), self.user_scope, selection.version, admission.source, prompt_selection=selection,
            is_scope_current=lambda: not changed_scope and (
                admission.source != "background" or not self._background_suspended.is_set()),
            allowed_tools=tuple(sorted(READ_TOOLS | grants.keys())), expires_at=admission.expires_at,
            observation_generation=observation_generation, observation_privacy_marker=observation_marker,
            observation_document_query=semantic_background, model_route=model_route,
            observation_publication=publication, thinking=self._thinking,
        )
        failure = None
        try:
            response = self.engine.run(request, call_tool)
            reply = response if isinstance(response, EngineReply) else EngineReply(str(response or ""))
        except Exception as exc:
            log.info("System 2 model turn failed (%s)", type(exc).__name__)
            reply, failure = EngineReply(""), "model_unavailable"
        if changed_scope:
            reply, failure = EngineReply(""), "scope_changed"
        if not admission.created_at <= self.clock.wall_now() < admission.expires_at:
            reply, failure = EngineReply(""), "expired_request"
        if not self._stopping.is_set():
            review = None
            if admission.source == "background" and failure is None:
                review = (self.clock.wall_now(), self._jev.capture_real_review(
                    {**context, "jev_activity_scope": schedule.get("foreground_key")},
                ))
            self._finish(admission, reply, failure, context, as_of, real_review=review)

    def pump(self) -> bool:
        """Run one admission synchronously, with preference for proposal buttons."""
        return self._pump_lane(proposal_buttons=True) or self._pump_lane(proposal_buttons=False)

    def _pump_lane(self, *, proposal_buttons):
        lock = self._proposal_pump_lock if proposal_buttons else self._model_pump_lock
        if self._stopping.is_set() or not lock.acquire(blocking=False):
            return False
        try:
            now = self.clock.wall_now()
            for interrupted in self._store.interrupted(proposal_buttons=proposal_buttons):
                self._finish(interrupted, EngineReply(""), interrupted.state, {}, now)
            background = None if proposal_buttons else self._background(now)
            admission = self._store.claim(
                now, proposal_buttons=proposal_buttons, background=background,
                ack_wakes=self.scheduler.ack_wakes if background else None,
                claim_wakes=self._claim_wake_events if background and hasattr(self.scheduler, "claim_wakes") else None,
            )
            if admission is None:
                return False
            # A user command can commit between the polling sample and the claim.
            as_of = self.clock.wall_now()
            if self._thinking is not None:
                reasons = tuple(dict.fromkeys(
                    reason if isinstance(reason, str) and reason in _THINKING_WAKE_REASONS else "other"
                    for reason in admission.event["trigger_reasons"]
                ))
                publish_thinking(
                    self._thinking, admission.admission_id, "claimed",
                    source="local" if proposal_buttons else admission.source, reasons=reasons,
                )
            mode = "off"
            try:
                mode = self._jev.mode()
                pure_tick = admission.source == "background" and is_pure_tick(admission.event)
                if (pure_tick and hasattr(self.scheduler, "jev_tick_context")
                        and (mode != "active" or hasattr(self.scheduler, "jev_priority_pending"))):
                    if self._jev.start(admission, as_of, mode=mode):
                        publish_thinking(self._thinking, admission.admission_id, "finished", action="jev_defer",
                                         outcome="jev_deferred", reason_code="jev_defer")
                        return True
                else:
                    reason = ("user_event" if admission.source == "user" else
                              "scheduler_unsupported" if pure_tick else "event_wake")
                    self._jev.report(admission, "not_applicable", reason, mode=mode)
            except Exception as exc:
                log.info("Jev dispatch failed (%s)", type(exc).__name__)
                self._jev.report(admission, "local_error", "local_error", mode=mode)
            try:
                as_of = self.clock.wall_now()
                self._run(admission, as_of)
            except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
                log.warning("System 2 admission could not run (%s)", type(exc).__name__)
                self._finish(admission, EngineReply(""), "interrupted", {}, as_of)
            return True
        finally:
            lock.release()
