"""Bounded, read-only projection of System 2 progress for the desktop."""

from __future__ import annotations

from collections import OrderedDict, deque
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from threading import Lock

from deskpet.i18n import tr
from deskpet.observation_states import OBSERVATION_STATES, normalize_observation_state
from deskpet.observation_v2.context import ObservationContextReader, _current, _name_key, _without_document_name
from deskpet.observation_v2.documents import is_mochi_app
from deskpet.observation_v2.realtime import sample_realtime_clock
from deskpet.observation_v2.routes import VISION, _capability_probe_version
from deskpet.observation_v2.vision import cloud_screen_text, redact_text, validated_screen_summary
from deskpet.settings import SettingsStore

from .admission import stable_id
from .jev_shadow import is_pure_tick
from .protocol import THINKING_TOOL_ERRORS, THINKING_TOOL_OUTCOMES
from .tool_schema import canonical_tool_name, tool_definitions


_WINDOW = timedelta(minutes=5)
_LIMIT = 50
_EVENT_LIMIT = 24
_SUMMARY_LIMIT = 150
_LOCK_ACTIVITY_LIMIT = 1024
_TIMEOUT = 0.02
_STAGES = {
    "claimed", "preparing", "observation_bound", "model_requested", "tool_started",
    "tool_finished", "model_reviewed", "finished", "jev_started", "jev_finished",
}
_SOURCES = {"background", "user", "local"}
_REASONS = {
    "tick", "resume", "phase_elapsed", "focus_released", "window_estimate", "window_open", "window_close",
    "scheduled_recheck", "focus_suggestion", "pet_presentation", "reminder_recheck",
    "presentation_context_changed", "user_message", "proposal_button", "other",
}
_ERRORS = THINKING_TOOL_ERRORS | {
    "BUSY", "IDEMPOTENCY_MISMATCH", "MODEL_AUTHORIZATION_CHANGED", "NEEDS_CONFIRMATION",
    "REPLAN_BUDGET_EXHAUSTED", "RESULT_PENDING", "TOOL_BUDGET_EXHAUSTED", "UNSUPPORTED_CHANNEL",
}
_FAILURES = {"interrupted", "superseded", "model_unavailable", "scope_changed", "expired_request"}
_DECISIONS = _FAILURES | {value.lower() for value in _ERRORS} | {
    "quiet", "busy", "focus_active", "not_fresh", "no_eligible_items", "no_meaningful_change",
    "awaiting_response", "recent_refusal", "habit_successor_started", "meeting_preparation",
    "time_sensitive", "available", "using", "accepted", "applied", "pending", "duplicate", "rejected", "timeout",
    "jev_defer",
}
_TOOLS = {definition.canonical_name for definition in tool_definitions}
_ACTIONS = _TOOLS | _FAILURES | {"quiet", "reply", "jev_defer"}
_OUTCOMES = THINKING_TOOL_OUTCOMES | {"shown", "interrupted", "answered"}
_RUN_OUTCOMES = _OUTCOMES | {"jev_deferred"}
_TOOL_STATUSES = _OUTCOMES | {"applied", "pending", "running", "timeout", "success", "ok"}
_KINDS = {"work", "study", "leisure", "other", "unknown"}
_STATE_REASONS = {
    "using": {"sustained_activity"}, "available": {"activity_transition", "input_recovered"},
    "away": {"screen_locked"}, "unknown": {"insufficient_signals"},
}
_CURRENT_STATUSES = {"fresh", "no_data", "expired", "context_changed"}
_OBSERVATION_READS = {"current", "history", "current_and_history", "empty"}
_JEV_MODES = {"shadow", "active"}
_JEV_CHOICES = {"wake_system2", "defer"}
_JEV_STATUSES = {
    "no_record", "disabled", "started", "evaluating", "not_applicable", "unavailable", "bypassed",
    "discarded", "local_error", "client_error", "ok", "timeout", "cancelled", "http_error",
    "invalid_request", "invalid_response", "transport_error",
}
_JEV_REASONS = _JEV_STATUSES | {
    "low_confidence", "defer_cap", "model_wake", "model_defer", "no_candidate", "pending_offer",
    "context_changed", "priority_wake", "deadline_near", "observation_unavailable", "background_suspended",
    "phase_unavailable", "candidate_unavailable", "candidate_truncated", "feedback_unavailable",
    "tick_expired", "shadow_busy", "non_periodic", "schedule_unavailable", "evidence_incomplete",
    "state_too_large", "unchanged_snapshot", "user_event", "event_wake", "scheduler_unsupported",
}
_PRESENTERS = {"proposal.offer", "reminder.present", "pet.present"}
_PRESENTATION_STATES = {
    "displayed": "shown", "painted": "shown", "badge_shown": "shown", "delivered": "reported_delivered",
    "queued": "pending_display", "permitted": "pending_display", "claimed": "pending_display",
    "submitting": "pending_display", "submitted": "pending_display", "scheduled": "pending_display",
    "revoked": "revoked", "cancelled": "revoked", "failed": "failed", "unavailable": "failed",
    "unknown": "unknown", "sound_requested": "sound_requested",
}
_CHANNELS = {"pet_card", "pet_badge", "qt", "os_notification", "reminder_menu"}
_RESPONSES = {"accepted", "refused", "dismissed", "acknowledged", "snoozed"}


def _choice(value, choices):
    return value if isinstance(value, str) and value in choices else None


def _time(value):
    try:
        at = datetime.fromisoformat(value) if isinstance(value, str) else value
        return at.astimezone(UTC) if isinstance(at, datetime) and at.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def _iso(value):
    at = _time(value)
    return at.isoformat(timespec="microseconds") if at is not None else None


def _digest(value: str) -> str:
    return sha256(value.encode(errors="replace")).hexdigest()[:24]


def _generation(value):
    return _digest(value) if isinstance(value, str) and 0 < len(value) <= 160 else None


def _number(value, limit):
    return value if type(value) in (int, float) and 0 <= value <= limit else None


def _integer(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def _token(value):
    return value if isinstance(value, str) and 0 < len(value) <= 160 else None


def _object(value):
    try:
        result = json.loads(value) if isinstance(value, str) else value
    except (ValueError, RecursionError):
        return {}
    return result if isinstance(result, dict) else {}


def _reasons(values):
    return list(dict.fromkeys(value for value in (values if isinstance(values, (list, tuple)) else ())[:_EVENT_LIMIT]
                              if _choice(value, _REASONS)))


def _observation(value):
    value = _object(value)
    if not (at := _iso(value.get("observed_at"))):
        return None
    return {
        "observed_at": at,
        "activity_kind": _choice(value.get("activity_kind"), _KINDS) or "unknown",
        "state": _choice(normalize_observation_state(value.get("state")), OBSERVATION_STATES) or "unknown",
        "producer_generation": _generation(value.get("producer_generation")),
        "cursor": _integer(value.get("cursor")),
        "policy_generation": _integer(value.get("policy_generation")),
        "lock_epoch": _integer(value.get("lock_epoch")),
    }


def _observation_view(status, current=None, *, summary=None):
    view = {"status": status, "observed_at": None, "state": None, "activity_kind": None,
            "state_reason": None, "summary": summary}
    if current is not None:
        state = _choice(normalize_observation_state(current.state), OBSERVATION_STATES)
        reason = next((reason for reason in current.reason_codes if _choice(reason, _STATE_REASONS.get(state, ()))), None)
        view.update(observed_at=_iso(current.observed_at), state=state,
                    activity_kind=_choice(current.activity_kind, _KINDS), state_reason=reason)
    return view


def _vision_binding(route_epoch):
    return next(((route, consent) for role, route, consent, permission, verified, present in route_epoch
                 if role == VISION and permission == 1 and present == 1
                 and verified == _capability_probe_version(VISION)), None)


def _scrub_visual_summary(visual, settings):
    if (visual is None or visual["document_status"] == "private_window" or visual["screen_locked"] == 1
            or is_mochi_app(visual["app_name"])):
        return None
    apps, domains = settings.observation_excluded_apps, settings.observation_excluded_domains
    app = (visual["app_name"] or "").casefold()
    domain = (visual["domain"] or "").casefold()
    if ((apps and not app) or (domains and not domain)
            or any(name in app for name in apps)
            or any(domain == host or domain.endswith(f".{host}") for host in domains)):
        return None
    summary = validated_screen_summary(visual["screen_summary"])
    names = frozenset(_name_key(visual[key]) for key in ("document_name", "visual_document") if visual[key])
    clean = _without_document_name(redact_text(summary), names) if summary else None
    return clean if not clean or len(clean) <= _SUMMARY_LIMIT else clean[:_SUMMARY_LIMIT - 1].rstrip() + "…"


def _jev(value, *, fallback="no_record"):
    value = _object(value)
    status = _choice(value.get("status"), _JEV_STATUSES) or fallback
    requested = value.get("requested") is True or _time(value.get("sent_at")) is not None
    mode = _choice(value.get("mode"), _JEV_MODES)
    if mode is None and status not in {"disabled", "not_applicable", "no_record"}:
        mode = "shadow"
    return {
        "mode": mode,
        "status": "evaluating" if status == "started" else status,
        "requested": requested,
        "model_choice": _choice(value.get("model_choice"), _JEV_CHOICES) if requested else None,
        "host_choice": _choice(value.get("host_choice"), _JEV_CHOICES),
        "host_reason": _choice(value.get("host_reason"), _JEV_REASONS),
        "confidence": _number(value.get("confidence"), 1) if requested else None,
        "latency_ms": _number(value.get("latency_ms"), 300_000) if requested else None,
        "started_at": _iso(value.get("started_at")),
        "completed_at": _iso(value.get("completed_at")),
    }


def _run(run_id, source=None, reasons=(), **fields):
    return {
        "id": run_id, "source": source, "reasons": list(reasons), "woke_at": None, "started_at": None,
        "ended_at": None, "model_reviewed_at": None, "elapsed_ms": None, "stage": "queued", "action": None,
        "tool": None, "tool_status": None, "error_code": None, "outcome": None, "effect_outcome": None,
        "reason_code": None,
        "next_check_at": None, "jev": _jev(None), "initial_observation": None,
        "initial_observation_status": "unknown", "initial_observation_reason": None,
        "presentation": None, "events": [], **fields,
    }


class ThinkingTrace:
    """Keep only allowlisted recent progress. A run is keyed by its admission."""

    def __init__(self, clock):
        self._clock = clock
        self._lock = Lock()
        self._runs = OrderedDict()

    def record(self, run_id: str, stage: str, **fields):
        if not _token(run_id) or not _choice(stage, _STAGES):
            return
        with self._lock:
            at = _iso(fields.get("event_wall_at"))
            mono = fields.get("event_monotonic_s")
            if at is None or type(mono) not in (int, float) or not 0 <= mono < float("inf"):
                at = _iso(self._clock.wall_now())
                mono = self._clock.monotonic_now()
            if at is None:
                return
            entry = self._runs.get(run_id)
            if entry is None:
                if stage != "claimed":
                    return
                reasons = _reasons(fields.get("reasons"))
                source = _choice(fields.get("source"), _SOURCES)
                if source == "user" and "proposal_button" in reasons:
                    source = "local"
                run = _run(run_id, source, reasons, woke_at=at, started_at=at, stage="claimed")
                entry = (run, mono, deque(maxlen=_EVENT_LIMIT), deque(maxlen=_EVENT_LIMIT))
                self._runs[run_id] = entry
                while len(self._runs) > _LIMIT:
                    self._runs.popitem(last=False)
            elif stage == "claimed":
                return
            run, started, events, seen = entry
            if run["stage"] == "finished" and stage not in {"jev_started", "jev_finished"}:
                return

            detail = {}
            call_key = _token(fields.get("call_key"))
            step = _integer(fields.get("step"))
            request = _generation(fields.get("request_id")) or _integer(fields.get("request_id"))
            worker = _generation(fields.get("worker_generation")) or _integer(fields.get("worker_generation"))
            key = (stage, _generation(call_key), step, worker, request)
            if stage == "observation_bound" and run["initial_observation_status"] != "unknown":
                return
            if call_key or step is not None:
                if key in seen:
                    return
                active_step = next((item[2] for item in reversed(seen) if item[0] == "model_requested"
                                    and item[3:] == (worker, request)), None)
                if step is not None and active_step is not None and step < active_step:
                    return
            elif events and events[-1]["stage"] == stage:
                return

            age = _number(mono - started, 24 * 3600)
            elapsed = round(age * 1000) if age is not None else None
            if stage == "observation_bound":
                initial = _observation(fields.get("initial_observation"))
                run.update(initial_observation=initial, initial_observation_status="bound" if initial else "absent",
                           initial_observation_reason=_choice(fields.get("observation_status"), _CURRENT_STATUSES))
            elif stage in {"tool_started", "tool_finished"}:
                name = fields.get("tool")
                tool = _choice(canonical_tool_name(name), _TOOLS) if isinstance(name, str) else None
                if tool is None:
                    return
                detail = {"tool": tool, "status": _choice(fields.get("status"), _TOOL_STATUSES),
                          "error_code": _choice(fields.get("error_code"), _ERRORS),
                          "outcome": _choice(fields.get("outcome"), _OUTCOMES)}
                if (stage == "tool_finished" and tool == "context.read"
                        and detail["status"] in {"applied", "ok", "success", "committed"}):
                    observation_read = _choice(fields.get("observation_read"), _OBSERVATION_READS)
                    if observation_read is not None and detail["error_code"] is None:
                        detail["observation_read"] = observation_read
                run.update(tool=tool, tool_status=detail["status"], error_code=detail["error_code"])
            elif stage == "model_reviewed":
                run["model_reviewed_at"] = at
            elif stage == "finished":
                run.update(ended_at=at, elapsed_ms=elapsed, action=_choice(fields.get("action"), _ACTIONS),
                           outcome=_choice(fields.get("outcome"), _RUN_OUTCOMES),
                           reason_code=_choice(normalize_observation_state(fields.get("reason_code")), _DECISIONS))
            elif stage == "jev_started":
                if run["jev"]["status"] != "no_record":
                    return
                value = _object(fields.get("jev"))
                run["jev"] = _jev({"mode": value.get("mode"), "status": "started", "started_at": at})
            elif stage == "jev_finished":
                if run["jev"]["status"] not in {"no_record", "evaluating"}:
                    return
                value = _object(fields.get("jev"))
                mode = _choice(value.get("mode"), _JEV_MODES) or run["jev"]["mode"]
                run["jev"] = _jev({**value, "mode": mode, "completed_at": value.get("completed_at") or at,
                                   "started_at": value.get("started_at") or run["jev"]["started_at"]})
            if stage not in {"jev_started", "jev_finished"}:
                run["stage"] = stage
            seen.append(key)
            events.append({"seq": events[-1]["seq"] + 1 if events else 1, "stage": stage, "at": at,
                           "elapsed_ms": elapsed, **detail})

    def _snapshot(self, cutoff):
        with self._lock:
            copies = {key: {**run, "events": list(events)}
                      for key, (run, _, events, _) in self._runs.items() if events and events[-1]["at"] >= cutoff}
        return deepcopy(copies)


class ThinkingReader:
    """Combine local trace data, scoped durable results and desktop Observations."""

    def __init__(self, path, *, clock, settings, observation_reader, lock_probe, trace, sleeping=None):
        self._path = Path(path).expanduser().resolve()
        self._clock = clock
        self._scope = settings.user_scope
        self._trace = trace
        self._lock_probe = lock_probe
        self._sleeping = sleeping or (lambda: False)
        reader = getattr(observation_reader, "reader", observation_reader)
        # The realtime reader keeps cursor validation state. Keep it separate
        # from the scheduler, which samples its own clock before acquiring it.
        self._observation_reader = ObservationContextReader(reader.path, boot_id=reader._boot_id) if (
            type(reader) is ObservationContextReader
        ) else reader

    def _connect(self):
        connection = sqlite3.connect(self._path.as_uri() + "?mode=ro", uri=True, timeout=_TIMEOUT)
        connection.row_factory = sqlite3.Row
        return connection

    @staticmethod
    def _table(db, table):
        return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None

    def _privacy(self, db):
        settings = SettingsStore.read_at(self._path, user_scope=self._scope, db=db)
        route_epoch = ()
        if self._table(db, "observation_cloud_routes"):
            route_epoch = tuple(tuple(row) for row in db.execute("""
                SELECT role, route_generation, consent_generation, permission, verified, route IS NOT NULL
                FROM observation_cloud_routes WHERE user_scope=? ORDER BY role
            """, (self._scope,)))
        return settings, route_epoch

    def _desktop(self):
        try:
            if self._sleeping():
                return "sleeping"
            locked = self._lock_probe() if self._lock_probe is not None else None
        except (OSError, RuntimeError, ValueError):
            locked = None
        return "locked" if locked is True else "active" if locked is False else "permission_unavailable"

    def _marker(self):
        read = getattr(self._observation_reader, "read_privacy_marker", None)
        return read() if read is not None else (None, 0, None)

    def _scene_summary(self, head, at, settings, route_epoch):
        if not settings.observation_screenshots:
            return None
        current = head.current
        apps, domains = settings.observation_excluded_apps, settings.observation_excluded_domains
        if settings.observation_screen_scope != "all_displays_unfiltered":
            return cloud_screen_text(current.summary, summary=True) if not apps and not domains else None
        reader = self._observation_reader
        vision_binding = _vision_binding(route_epoch)
        if type(reader) is not ObservationContextReader or current.visual_capture_id is None or vision_binding is None:
            return None
        # Only the screen frame bound to the validated current publication.
        # OCR, window titles and previous frames are outside this read.
        with reader._snapshot(realtime=True) as db:
            if db is None:
                return None
            visual = db.execute("""
                SELECT s.screen_summary, s.document_name AS visual_document, a.document_name,
                       a.app_name, a.domain, a.document_status, a.screen_locked
                FROM realtime_observation_head h
                JOIN effective_observations o ON o.observation_id=h.publication_cursor
                JOIN screen_observations s ON s.capture_id=o.visual_capture_id
                JOIN activities a ON a.activity_id=s.activity_id
                WHERE h.generation=? AND h.publication_cursor=? AND h.policy_generation=?
                    AND s.capture_id=? AND s.status='ready' AND s.realtime_eligible=1
                    AND s.unfiltered_desktop=1 AND s.processed_at<=?
                    AND s.vision_user_scope=? AND s.vision_route_generation=? AND s.vision_consent_generation=?
            """, (head.producer_generation, head.publication_cursor, settings.observation_generation,
                  current.visual_capture_id, _iso(at), self._scope, *vision_binding)).fetchone()
        return _scrub_visual_summary(visual, settings)

    def _latest_observation(self, privacy):
        desktop = self._desktop()
        status = desktop if desktop != "active" else "no_data"
        latest = _observation_view(status)
        marker = (None, 0, None)
        if desktop != "active":
            return latest, desktop, marker
        if privacy is None:
            latest["status"] = "permission_unavailable"
            return latest, desktop, marker
        settings, route_epoch = privacy
        if settings.observation_paused:
            latest["status"] = "paused"
            return latest, desktop, marker
        read = getattr(self._observation_reader, "read_realtime_head", None)
        sample = sample_realtime_clock(self._clock.wall_now, self._clock.monotonic_now) if read is not None else None
        if sample is None:
            return latest, desktop, marker

        marker = self._marker()
        if marker[2] is True:
            latest["status"] = "locked"
            return latest, "locked", marker
        head = read(sample[0], monotonic_s=sample[1], policy_generation=settings.observation_generation)
        summary = None
        if head.current is not None and head.current_status == "fresh":
            try:
                summary = self._scene_summary(head, sample[0], settings, route_epoch)
            except (OSError, sqlite3.Error, ValueError):
                # A missing legacy frame does not invalidate a well-formed state.
                pass
        after = self._marker()
        desktop = self._desktop()
        if desktop == "active" and after[2] is True:
            desktop = "locked"
        if (desktop != "active" or after != marker
                or (marker[0] is not None and head.producer_generation not in {None, marker[0]})):
            latest["status"] = desktop if desktop != "active" else "context_changed"
            return latest, desktop, after
        marker = (head.producer_generation or marker[0], marker[1], marker[2])

        with closing(self._connect()) as check:
            check.execute("BEGIN")
            new_privacy = self._privacy(check)
        if _privacy_key(new_privacy) != _privacy_key(privacy):
            latest["status"] = "paused" if new_privacy[0].observation_paused else "context_changed"
            return latest, desktop, (None, 0, None)

        latest["status"] = _choice(head.current_status, _CURRENT_STATUSES) or "no_data"
        current = head.current
        if latest["status"] == "fresh" and current is not None and current.observed_at <= sample[0]:
            latest = _observation_view("fresh", current,
                                       summary=summary or _coarse_summary(current.activity_kind, current.state))
        return latest, desktop, marker

    def _review_scene_summary(self, db, row, observed, published, settings, route_epoch):
        if not settings.observation_screenshots or row["visual_capture_id"] is None:
            return None
        unfiltered = settings.observation_screen_scope == "all_displays_unfiltered"
        visual = db.execute("""
            SELECT s.screen_summary, s.document_name AS visual_document, a.document_name,
                   a.app_name, a.domain, a.document_status, a.screen_locked,
                   a.started_at, s.captured_at, s.processed_at,
                   s.vision_user_scope, s.vision_route_generation, s.vision_consent_generation
            FROM screen_observations s JOIN activities a ON a.activity_id=s.activity_id
            WHERE s.capture_id=? AND s.activity_id=? AND s.status='ready' AND s.realtime_eligible=1
                AND s.unfiltered_desktop=? AND a.screen_locked=0
        """, (row["visual_capture_id"], row["activity_id"], unfiltered)).fetchone()
        if visual is None:
            return None
        started, captured, processed = (_time(visual[key]) for key in ("started_at", "captured_at", "processed_at"))
        if (None in (started, captured, processed)
                or not (started <= captured <= observed and captured <= processed <= published)):
            return None
        if unfiltered:
            vision = _vision_binding(route_epoch)
            if (vision is None or visual["vision_user_scope"] != self._scope
                    or (visual["vision_route_generation"], visual["vision_consent_generation"]) != vision):
                return None
            return _scrub_visual_summary(visual, settings)
        if not settings.observation_excluded_apps and not settings.observation_excluded_domains:
            return cloud_screen_text(_scrub_visual_summary(visual, settings), summary=True)
        return None

    def _read_review_observation(self, at, privacy, marker):
        reader = self._observation_reader
        if type(reader) is not ObservationContextReader or not marker[0] or marker[2] is not False:
            return _observation_view("permission_unavailable")
        settings, route_epoch = privacy
        with reader._snapshot(realtime=True) as db:
            if db is None:
                return _observation_view("no_data")
            head = db.execute("""
                SELECT activity_id, publication_cursor FROM realtime_observation_head
                WHERE singleton=1 AND generation=? AND lock_epoch=? AND screen_locked=0 AND policy_generation=?
            """, (marker[0], marker[1], settings.observation_generation)).fetchone()
            if head is None:
                return _observation_view("context_changed")
            # Read the publication that was visible at this instant, including
            # its later-recorded validity boundary. Never fall back to a prior row
            # if this publication was invalidated.
            row = db.execute("""
                SELECT o.observation_id, o.activity_kind, o.state, NULL AS summary, o.reason_codes,
                       o.context_revision, o.observed_at, o.published_at, o.valid_until, o.invalidated_at,
                       o.scene_scoped, o.visual_capture_id, o.producer_generation, o.activity_id, o.screen_locked,
                       a.activity_id AS owner_id, a.document_status, a.app_name
                FROM effective_observations o LEFT JOIN activities a ON a.activity_id=o.activity_id
                WHERE o.published_at<=? ORDER BY o.published_at DESC, o.observation_id DESC LIMIT 1
            """, (_iso(at),)).fetchone()
            if row is None:
                return _observation_view("no_data")
            observed, published = _time(row["observed_at"]), _time(row["published_at"])
            if (row["producer_generation"] != marker[0] or row["screen_locked"] != 0
                    or head["publication_cursor"] is None or row["observation_id"] > head["publication_cursor"]
                    or observed is None or published is None or not observed <= published <= at
                    or row["document_status"] == "private_window" or is_mochi_app(row["app_name"])):
                return _observation_view("context_changed")
            if marker[1]:
                # Each lock begins a recorded Activity in the same transaction
                # as the epoch change. Use its ordered ID, which survives wall
                # clock corrections. A missing owner cannot prove continuity.
                first, last = row["owner_id"], head["activity_id"]
                if (first is None or last is None or not 0 <= last - first <= _LOCK_ACTIVITY_LIMIT
                        or db.execute("""
                            SELECT 1 FROM activities
                            WHERE activity_id > ? AND activity_id <= ? AND screen_locked=1 LIMIT 1
                        """, (first, last)).fetchone() is not None):
                    return _observation_view("context_changed")
            current, status = _current(row, at)
            if current is None:
                return _observation_view(status)
            summary = self._review_scene_summary(db, row, observed, published, settings, route_epoch)
            return _observation_view(status, current, summary=summary)

    def _admissions(self, db, runs, cutoff, now):
        if not self._table(db, "s2_admissions"):
            return
        decisions = self._table(db, "s2_decisions")
        reviewed = (decisions and db.execute(
            "SELECT 1 FROM pragma_table_info('s2_decisions') WHERE name='model_reviewed_at'"
        ).fetchone() is not None)
        statuses = ("queued", "running", "complete", "interrupted", "superseded")
        admission_rows = db.execute(f"""
            SELECT a.admission_id, a.source, a.created_at, a.expires_at, a.state, a.event,
                   {'d.record' if decisions else 'NULL'} AS decision,
                   {'d.model_reviewed_at' if reviewed else 'NULL'} AS model_reviewed_at
            FROM s2_admissions a
            {'LEFT JOIN s2_decisions d ON d.decision_id=a.admission_id AND d.user_scope=a.user_scope' if decisions else ''}
            WHERE a.user_scope=? AND a.state IN (?,?,?,?,?)
            ORDER BY a.sequence DESC LIMIT ?
        """, (self._scope, *statuses, _LIMIT))
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for row in admission_rows:
            run_id = row["admission_id"]
            if not _token(run_id):
                continue
            event = _object(row["event"])
            decision = _object(row["decision"])
            created = _iso(row["created_at"])
            reviewed_at = _iso(row["model_reviewed_at"])
            ended = _iso(decision.get("finished_at"))
            if run_id not in runs and all(at is None or at < cutoff for at in (created, reviewed_at, ended)):
                continue
            reasons = _reasons(event.get("trigger_reasons"))
            source = _choice(row["source"], _SOURCES)
            if source == "user" and "proposal_button" in reasons:
                source = "local"
            trace = runs.get(run_id)
            wakes = event.get("wakes")
            wake_times = [_iso(item.get("at")) for item in wakes if isinstance(item, dict)
                          and not item.get("carried_for_scope_review")] if isinstance(wakes, list) else []
            woke = min((at for at in wake_times if at is not None), default=created)
            run = trace or _run(run_id, source, reasons)
            run.update(source=source, reasons=reasons or run["reasons"], woke_at=woke,
                       model_reviewed_at=reviewed_at or run["model_reviewed_at"])
            if source == "background" and row["state"] != "queued":
                # A background admission is inserted in the same transaction as its claim.
                run["started_at"] = run["started_at"] or created
            if row["state"] in {"interrupted", "superseded"}:
                run.update(stage=row["state"], outcome="interrupted", reason_code=row["state"])
            elif row["state"] == "complete":
                run["stage"] = "finished"
            elif row["state"] == "running" and run["stage"] == "queued":
                run["stage"] = "claimed"
            if row["state"] in {"running", "queued"}:
                expires = _iso(row["expires_at"])
                if expires is not None and expires <= now:
                    run.update(stage="expired", outcome="failed", reason_code="expired_request")
            if ended is not None and (run["started_at"] is None or ended >= run["started_at"]):
                run["ended_at"] = run["ended_at"] or ended
            if decision:
                reply_outcome = None
                if (source == "user" and decision.get("action") == "reply" and decision.get("run_outcome") is None
                        and "s2_ui_outbox" in tables):
                    # Older decisions kept reply status only in the scoped UI
                    # receipt. Select the closed-set status without reading its text.
                    receipt = db.execute("""
                        SELECT json_extract(payload,'$.status') AS status FROM s2_ui_outbox
                        WHERE user_scope=? AND answer_id=? AND json_valid(payload)
                    """, (self._scope, "s2r-" + stable_id(run_id))).fetchone()
                    reply_outcome = _choice(receipt["status"], {"answered", "failed"}) if receipt else None
                _apply_decision(run, decision, reply_outcome=reply_outcome)
            if "s2_jev_shadow_records" in tables:
                jev = db.execute("SELECT record FROM s2_jev_shadow_records WHERE user_scope=? AND admission_id=?",
                                 (self._scope, run_id)).fetchone()
                if jev:
                    run["jev"] = _jev(jev["record"])
            if run["jev"]["status"] == "no_record" and source in {"background", "user", "local"}:
                if source != "background" or not _pure_tick(event):
                    run["jev"] = _jev({"status": "not_applicable",
                                       "host_reason": "event_wake" if source == "background" else "user_event"})
            run["presentation"] = self._presentation(db, tables, run, event, decision)
            runs[run_id] = run

    def _queued_wakes(self, db, runs, cutoff, now):
        if not self._table(db, "system2_wakes"):
            return
        for wake in db.execute("""
            SELECT event_id, reason, at FROM system2_wakes
            WHERE user_scope=? AND state='pending' AND at>=? AND at<=?
                AND (valid_until IS NULL OR valid_until>?) ORDER BY at DESC LIMIT ?
        """, (self._scope, cutoff, now, now, _LIMIT)):
            at = _iso(wake["at"])
            if at is not None and _token(wake["event_id"]):
                key = "wake-" + _digest(wake["event_id"])
                runs[key] = _run(key, "background", _reasons([wake["reason"]]), woke_at=at)

    def _presentation(self, db, tables, run, event, decision):
        results = [(item.get("action"), item) for item in _results(decision)]
        # A tool effect can commit before model review or the final decision.
        if {"s2_calls", "system2_command_receipts"} <= tables:
            for row in db.execute("""
                SELECT c.function, COALESCE(r.result,c.result) AS receipt
                FROM s2_calls c LEFT JOIN system2_command_receipts r ON r.command_id=c.command_id AND r.user_scope=?
                WHERE c.admission_id=? AND c.function IN ('proposal.offer','proposal.resolve','reminder.present','pet.present')
                ORDER BY c.rowid LIMIT ?
            """, (self._scope, run["id"], _EVENT_LIMIT)):
                results.append((row["function"], _object(row["receipt"])))
        for action, result in reversed(results):
            if action == "proposal.resolve" and result.get("status") == "applied":
                return {"status": "resolved", "channel": None, "shown_at": None,
                        "response": "accepted" if _choice(result.get("resolved_function"), _TOOLS) else None,
                        "timer_started": result.get("resolved_function") == "phase.start"}
            delivery_id = result.get("delivery_id")
            if _choice(action, _PRESENTERS) and _token(delivery_id):
                projected = self._delivery(db, tables, _choice(action, _PRESENTERS), delivery_id, result, event)
                if projected is not None:
                    return projected
        return None

    def _delivery(self, db, tables, action, delivery_id, result, event):
        if result.get("status") == "duplicate":
            return None
        row = None
        if action == "proposal.offer" and {"system2_proposal_presentations", "system2_proposals"} <= tables:
            has_paint_time = db.execute("""
                SELECT 1 FROM pragma_table_info('system2_proposal_presentations') WHERE name='painted_at'
            """).fetchone() is not None
            row = db.execute(f"""
                SELECT p.state, p.channel, p.proposal_version, p.presentation_generation,
                       {'p.painted_at' if has_paint_time else 'NULL'} AS painted_at,
                       s.view, s.resolution FROM system2_proposal_presentations p
                JOIN system2_proposals s ON s.id=p.proposal_id AND s.user_scope=p.user_scope
                WHERE p.user_scope=? AND p.delivery_id=?
            """, (self._scope, delivery_id)).fetchone()
            if row is not None:
                proposal = _object(row["view"])
                generation = _integer(result.get("presentation_generation"))
                expected_version = _integer(result.get("actual_version"))
                queued = result.get("presentation_queued")
                if generation is None and queued is None:
                    trigger_ids = event.get("trigger_ids")
                    if (not isinstance(trigger_ids, list) or proposal.get("origin_trigger") not in trigger_ids
                            or expected_version not in {None, row["proposal_version"]}
                            or row["presentation_generation"] != 1):
                        return None
                elif (queued is not True or generation != row["presentation_generation"]
                      or expected_version != row["proposal_version"]):
                    return None
        elif action == "pet.present" and "system2_pet_intents" in tables:
            row = db.execute("SELECT state, 'qt' AS channel FROM system2_pet_intents WHERE user_scope=? AND delivery_id=?",
                             (self._scope, delivery_id)).fetchone()
        elif action == "reminder.present" and {"presentations", "system2_reminder_authority"} <= tables:
            row = db.execute("""
                SELECT COALESCE(p.state,a.state) AS state, p.channel, p.updated_at
                FROM system2_reminder_authority a LEFT JOIN presentations p ON a.delivery_id=p.delivery_id
                WHERE a.user_scope=? AND a.delivery_id=?
            """, (self._scope, delivery_id)).fetchone()
        if row is None:
            status = "pending_display" if result.get("outcome") == "pending_display" else "unknown"
            return {"status": status, "channel": None, "shown_at": None, "response": None, "timer_started": False}

        status = _PRESENTATION_STATES.get(row["state"], "unknown")
        channel = _choice(row["channel"], _CHANNELS)
        contact = None
        if "system2_contacts" in tables:
            contact = db.execute("""
                SELECT at, response, response_at, exposure FROM system2_contacts WHERE user_scope=? AND delivery_id=?
            """, (self._scope, delivery_id)).fetchone()
        shown_at = None
        if status in {"shown", "reported_delivered"}:
            if action == "proposal.offer":
                shown_at = _iso(row["painted_at"])
            elif "updated_at" in row.keys():
                shown_at = _iso(row["updated_at"])
            elif contact and contact["exposure"] in {"painted", "reported_delivered"}:
                shown_at = _iso(contact["at"])
        timer_started = False
        if action == "proposal.offer" and _object(row["view"]).get("state") == "accepted":
            resolution = _object(row["resolution"])
            timer_started = (resolution.get("status") == "applied"
                             and resolution.get("resolved_function") == "phase.start")
        return {"status": status, "channel": channel, "shown_at": shown_at,
                "response": _choice(contact["response"], _RESPONSES) if contact else None,
                "response_at": _iso(contact["response_at"]) if contact else None, "timer_started": timer_started}

    def snapshot(self, *, review_at=None):
        now_at = _time(self._clock.wall_now())
        now = _iso(now_at)
        cutoff = _iso(now_at - _WINDOW)
        runs = self._trace._snapshot(cutoff)
        privacy = None
        try:
            with closing(self._connect()) as db:
                db.execute("BEGIN")
                privacy = self._privacy(db)
                self._admissions(db, runs, cutoff, now)
                self._queued_wakes(db, runs, cutoff, now)
        except (OSError, sqlite3.Error, TypeError, ValueError):
            pass

        try:
            latest, desktop, marker = self._latest_observation(privacy)
        except (OSError, sqlite3.Error, TypeError, ValueError, AttributeError):
            desktop, marker = self._desktop(), (None, 0, None)
            latest = _observation_view("no_data" if desktop == "active" else desktop)

        review = None
        if review_at is not None:
            at = _time(review_at)
            if desktop != "active" or latest["status"] in {"paused", "permission_unavailable"}:
                review = _observation_view(desktop if desktop != "active" else latest["status"])
            elif at is None or not now_at - _WINDOW <= at <= now_at:
                review = _observation_view("no_data")
            elif privacy is None or marker[2] is not False:
                review = _observation_view("permission_unavailable")
            else:
                try:
                    review = self._read_review_observation(at, privacy, marker)
                except (OSError, sqlite3.Error, TypeError, ValueError, IndexError):
                    review = _observation_view("no_data")
                # The Observation store and the scoped business store are
                # separate. Fence both views again before returning a review.
                try:
                    after = self._marker()
                    with closing(self._connect()) as check:
                        check.execute("BEGIN")
                        new_privacy = self._privacy(check)
                    new_desktop = self._desktop()
                    if after[2] is True:
                        new_desktop = "locked"
                    if new_desktop != "active" or after != marker or _privacy_key(new_privacy) != _privacy_key(privacy):
                        if new_desktop != "active":
                            status = new_desktop
                        else:
                            status = "paused" if new_privacy[0].observation_paused else "context_changed"
                        latest = review = _observation_view(status)
                        desktop, marker, privacy = new_desktop, after, new_privacy
                except (OSError, sqlite3.Error, TypeError, ValueError, AttributeError):
                    latest = review = _observation_view("permission_unavailable")
                    marker, privacy = (None, 0, None), None

        generation = _generation(marker[0])
        policy_generation = privacy[0].observation_generation if privacy is not None else None
        for run in runs.values():
            initial = run["initial_observation"]
            if initial is None:
                continue
            if (desktop != "active" or latest["status"] in {"paused", "permission_unavailable"} or generation is None
                    or initial["producer_generation"] != generation
                    or initial["policy_generation"] not in {None, policy_generation}
                    or initial["lock_epoch"] not in {None, marker[1]}):
                run.update(initial_observation=None, initial_observation_status="withheld",
                           initial_observation_reason="context_changed")
            else:
                run["initial_observation"] = {key: value for key, value in initial.items()
                                              if key not in {"policy_generation", "lock_epoch"}}

        token = _digest(repr((_privacy_key(privacy), marker, desktop)))
        ordered = sorted(runs.values(), key=lambda run: (run["woke_at"] or run["started_at"] or "", run["id"]))
        snapshot = {"now": now, "desktop_status": desktop, "privacy_token": token, "runs": ordered[-_LIMIT:],
                    "observation": latest}
        if review is not None:
            snapshot["review_observation"] = review
        return snapshot


def _privacy_key(privacy):
    if privacy is None:
        return None
    settings, route_epoch = privacy
    return settings.observation_paused, settings.observation_generation, route_epoch


def _pure_tick(event):
    try:
        return is_pure_tick(event)
    except (AttributeError, KeyError, TypeError):
        return False


def _coarse_summary(kind, state):
    if state == "away":
        return tr("刚才没有检测到互动。", "Recent desktop interaction was quiet.")
    if kind == "work":
        return tr("最近活动与工作有关。", "Recent activity was work-related.")
    if kind == "study":
        return tr("最近活动与学习有关。", "Recent activity was study-related.")
    if kind == "leisure":
        return tr("最近活动与休闲有关。", "Recent activity was leisure-related.")
    return None


def _results(decision):
    values = decision.get("action_results")
    return [value for value in values[-_EVENT_LIMIT:] if isinstance(value, dict)] if isinstance(values, list) else []


def _apply_decision(run, decision, *, reply_outcome=None):
    action = _choice(decision.get("action"), _ACTIONS)
    failure = _choice(decision.get("failure"), _FAILURES)
    reason = failure or _choice(normalize_observation_state(decision.get("reason_code")), _DECISIONS)
    results = _results(decision)
    result = results[-1] if results else {}
    next_check_at = _iso(decision.get("next_check_at"))
    effect_outcome = _choice(result.get("outcome"), _OUTCOMES)
    outcome = _choice(decision.get("run_outcome"), _RUN_OUTCOMES) or reply_outcome or effect_outcome
    if run["stage"] in {"interrupted", "superseded"}:
        outcome = "interrupted"
    elif failure:
        outcome = "interrupted" if failure in {"interrupted", "superseded"} else "failed"
    elif outcome is None:
        if action in _FAILURES:
            outcome = "interrupted" if action in {"interrupted", "superseded"} else "failed"
        elif action == "quiet":
            outcome = "quiet"
    run.update(action=action, reason_code=reason or run["reason_code"], outcome=outcome or run["outcome"],
               effect_outcome=effect_outcome, next_check_at=next_check_at)
    if result:
        run["error_code"] = _choice(result.get("error_code"), _ERRORS)
