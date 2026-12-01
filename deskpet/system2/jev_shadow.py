"""Evaluate Jev on ordinary idle ticks in shadow or as a live System 2 gate."""

from datetime import datetime, timedelta
import json
import logging
from threading import Lock, Thread

from .admission import json_text, stable_id, timestamp
from .jev_api import JevClient, JevResult, effective_jev_mode, load_jev_settings
from .jev_projection import JevReview, capture_jev_review, project_jev_snapshot
from .protocol import publish_thinking
from .scheduler import TICK_INTERVAL


log = logging.getLogger(__name__)
_WAKE = "wake_system2"
_DEFER = "defer"
_DECISIONS = {
    _WAKE: "Send new actionable evidence, material contradictions, or relevant uncertainty to System 2. Examples include accumulated independent work evidence without a focus phase or two spaced, gap-free captures of unrelated entertainment during focus. Distinguish entertainment from course or research material related to the current focus.",
    _DEFER: "Wait until the next idle tick when there is no new actionable evidence, no candidate, or an existing matching offer, or when only a first independent unrelated-entertainment capture can safely wait for confirmation. Continuing work during a fitting focus phase can wait if activity coverage shows no meaningful gap.",
}
_ALREADY_HANDLED = {"no_candidate", "pending_offer"}
_MIN_DEFER_CONFIDENCE = 0.8
_MAX_DEFER_DURATION = timedelta(minutes=5)
_DEFER_CONTINUITY_WINDOW = timedelta(seconds=120)
_TRACE_STATUSES = {
    "not_applicable", "disabled", "bypassed", "unavailable", "discarded", "local_error", "ok",
    "cancelled", "timeout", "http_error", "transport_error", "invalid_response", "invalid_request", "client_error",
}
_TRACE_REASONS = _TRACE_STATUSES | {
    "user_event", "event_wake", "scheduler_unsupported", "tick_expired", "shadow_busy", "context_changed",
    "priority_wake", "deadline_near", "background_suspended", "observation_unavailable", "non_periodic",
    "schedule_unavailable", "phase_unavailable", "candidate_unavailable", "candidate_truncated",
    "candidate_context_unavailable",
    "feedback_unavailable", "evidence_incomplete", "state_too_large", "model_wake",
    "low_confidence", "defer_cap", "no_candidate", "pending_offer", "unchanged_snapshot", "model_defer",
}


def is_pure_tick(event: dict) -> bool:
    wakes = event.get("wakes", ())
    if (event.get("kind") != "background" or event.get("trigger_reasons") != ["tick"]
            or event.get("kinds") != ["tick"] or len(wakes) != 1
            or any(event.get(key) for key in ("subject_refs", "occurrence_ids", "phase_elapsed"))):
        return False
    wake = wakes[0]
    return bool(wake.get("event_id") and event.get("trigger_ids") == [wake["event_id"]]
                and wake.get("kind") == wake.get("reason") == "tick"
                and not any(wake.get(key) is not None for key in (
                    "occurrence_id", "publication_cursor", "producer_generation", "phase_elapsed", "task_version",
                    "after_cursor", "original_presentation", "retry_of_event_id", "scope_review_of",
                )) and not any(wake.get(key) for key in ("subject_refs", "change_categories", "carried_for_scope_review")))


def jev_cap_key(snapshot) -> str:
    review = snapshot.review
    return stable_id(review.phase, review.candidate, review.activity, review.feedback)


def _continued_defer_start(cap_key, previous_record, *, as_of: datetime, active_gate=False) -> datetime | None:
    if (not previous_record or previous_record.get("host_choice") != _DEFER
            or not active_gate and previous_record.get("cap_key") != cap_key):
        return None
    previous = datetime.fromisoformat(previous_record["tick_at"])
    if as_of <= previous or not active_gate and as_of > previous + _DEFER_CONTINUITY_WINDOW:
        return None
    try:
        started = datetime.fromisoformat(previous_record.get("defer_started_at"))
    except (TypeError, ValueError):
        # Earlier records only stored the tick of the accepted defer.
        return previous
    return started if started.utcoffset() is not None and started <= previous else previous


def jev_cap_reached(snapshot, previous_record, *, as_of: datetime) -> bool:
    if snapshot.local_defer_reason in _ALREADY_HANDLED:
        return False
    started = _continued_defer_start(jev_cap_key(snapshot), previous_record, as_of=as_of)
    return started is not None and as_of - started >= _MAX_DEFER_DURATION


def jev_defer_record(snapshot, previous_record, *, as_of: datetime) -> dict:
    cap_key = jev_cap_key(snapshot)
    started = _continued_defer_start(cap_key, previous_record, as_of=as_of) or as_of
    return dict(tick_at=timestamp(as_of), cap_key=cap_key, host_choice=_DEFER, defer_started_at=timestamp(started))


def adjudicate_jev(settings, client, snapshot, *, send_permitted, cap_reached=False, active_gate=False):
    if snapshot.skip_reason:
        return None, _WAKE, snapshot.skip_reason
    try:
        result = client.adjudicate(settings, snapshot.state, criteria=_DECISIONS, send_permitted=send_permitted)
    except Exception as exc:
        log.info("Jev evaluation failed (%s)", type(exc).__name__)
        return None, _WAKE, "client_error"
    if result.status != "ok":
        return result, _WAKE, result.status
    if result.choice not in _DECISIONS or type(result.confidence) not in (int, float) or not 0 <= result.confidence <= 1:
        return result, _WAKE, "invalid_response"
    if result.choice == _WAKE:
        return result, _WAKE, "model_wake"
    if not active_gate and result.confidence < _MIN_DEFER_CONFIDENCE:
        return result, _WAKE, "low_confidence"
    if cap_reached:
        return result, _WAKE, "defer_cap"
    return result, _DEFER, snapshot.local_defer_reason or "model_defer"


class JevShadow:
    # A desktop restart inside the same process can briefly leave the old
    # worker running. Scope the slot by the same database and user as DSH.
    _slots = set()
    _slots_lock = Lock()

    def __init__(self, store, clock, capture, stopping, *, settings_provider=None, mode_provider=None,
                 finish_defer=None, client=None, thinking=None):
        self._store = store
        self._clock = clock
        self._capture = capture
        self._stopping = stopping
        self._settings_provider = settings_provider if settings_provider is not None else self._load_settings
        self._settings_injected = settings_provider is not None
        self._mode_provider = mode_provider
        self._finish_defer = finish_defer
        self._client = client if client is not None else JevClient()
        self._thinking = thinking
        self._slot = self._store.path, self._store.scope
        self._epoch = 0

    def invalidate(self):
        with self._slots_lock:
            self._epoch += 1

    @staticmethod
    def _load_settings():
        return load_jev_settings(enabled=True)

    def mode(self, *, db=None):
        configured = self._mode_provider(db=db) if self._mode_provider is not None else None
        inherited = effective_jev_mode(configured)
        if configured is None and inherited == "off" and self._settings_injected:
            return "shadow"
        return inherited

    def capture_real_review(self, context):
        try:
            if self.mode() == "off":
                return None
            # Only closed-set categories and local digests are persisted.
            return capture_jev_review(context, share_text=False).to_dict()
        except Exception as exc:
            log.info("Jev real review capture failed (%s)", type(exc).__name__)
            return None

    def report(self, admission, status, reason, record=None, *, mode="shadow"):
        if self._thinking is None:
            return
        jev = {
            "mode": "active" if mode == "active" else "shadow",
            "status": status if isinstance(status, str) and status in _TRACE_STATUSES else "local_error",
            "host_reason": reason if isinstance(reason, str) and reason in _TRACE_REASONS else "local_error",
        }
        if record is not None:
            sent = record.get("sent_at") is not None
            jev["requested"] = sent
            if (choice := record.get("host_choice")) in (_WAKE, _DEFER):
                jev["host_choice"] = choice
            if sent:
                if (choice := record.get("model_choice")) in (_WAKE, _DEFER):
                    jev["model_choice"] = choice
                for key, upper in (("confidence", 1), ("latency_ms", 300_000)):
                    value = record.get(key)
                    if type(value) in (int, float) and 0 <= value <= upper:
                        jev[key] = value
        publish_thinking(self._thinking, admission.admission_id, "jev_finished", jev=jev)

    def start(self, admission, now, *, mode):
        if not is_pure_tick(admission.event):
            self.report(admission, "not_applicable", "event_wake", mode=mode)
            return False
        if mode == "off":
            self.report(admission, "disabled", "disabled", mode=mode)
            return False
        tick_at = datetime.fromisoformat(admission.event["wakes"][0]["at"])
        if not tick_at <= now < tick_at + TICK_INTERVAL:
            self.report(admission, "bypassed", "tick_expired", mode=mode)
            return False
        with self._slots_lock:
            available = self._slot not in self._slots and not self._stopping.is_set()
            if available:
                self._slots.add(self._slot)
            epoch = self._epoch
        if not available:
            self.report(admission, "bypassed", "shadow_busy", mode=mode)
            return False
        if mode == "active":
            return self._run(admission, tick_at, now, epoch, mode)
        try:
            Thread(target=self._run, args=(admission, tick_at, now, epoch, mode), name="mochi-jev-shadow",
                   daemon=True).start()
        except RuntimeError:
            with self._slots_lock:
                self._slots.discard(self._slot)
            log.info("Jev shadow worker could not start")
            self.report(admission, "local_error", "local_error", mode=mode)
        return False

    def _current(self, admission, epoch, *, db=None):
        with self._slots_lock:
            unchanged = epoch == self._epoch
        if (not unchanged or self._stopping.is_set()
                or not admission.created_at <= self._clock.wall_now() < admission.expires_at):
            return False
        if db is not None:
            return self._store.jev_tick_current(admission.admission_id, db=db)
        with self._store.connect() as db:
            return self._store.jev_tick_current(admission.admission_id, db=db)

    def _run(self, admission, tick_at, started, epoch, mode):
        record = {
            "mode": mode,
            "admission_id": admission.admission_id,
            "tick_at": timestamp(tick_at),
            "started_at": timestamp(started),
            "sent_at": None,
            "model_choice": None,
            "host_choice": _WAKE,
            "last_real_review_at": None,
        }
        try:
            try:
                settings = self._settings_provider()
                if not settings.enabled:
                    self.report(admission, "disabled", "disabled", mode=mode)
                    return False
                publish_thinking(self._thinking, admission.admission_id, "jev_started",
                                 jev={"mode": mode, "status": "started"})
                self._evaluate(admission, tick_at, epoch, settings, record)
            except Exception as exc:
                log.info("Jev evaluation failed (%s)", type(exc).__name__)
                record.update(status="local_error", host_choice=_WAKE, host_reason="local_error")
            record["completed_at"] = timestamp(self._clock.wall_now())
            if mode == "active" and record["host_choice"] == _DEFER:
                def save_defer(db):
                    return (self.mode(db=db) == mode and self._current(admission, epoch, db=db)
                            and self._insert_record(db, record))

                if self._finish_defer(admission, started, save_defer):
                    self.report(admission, record["status"], record["host_reason"], record, mode=mode)
                    return True
                self._discard(record)
            self._save(record)
            self.report(admission, record["status"], record["host_reason"], record, mode=mode)
        except Exception as exc:
            log.info("Jev record unavailable (%s)", type(exc).__name__)
            self.report(admission, "local_error", "local_error", mode=mode)
        finally:
            with self._slots_lock:
                self._slots.discard(self._slot)
        return False

    def _evaluate(self, admission, tick_at, epoch, settings, record):
        mode = record["mode"]
        active_gate = mode == "active"
        if not settings.available:
            record.update(status="unavailable", host_reason="unavailable")
            return
        record["model"] = settings.model
        if not self._current(admission, epoch):
            record.update(status="discarded", host_reason="context_changed")
            return
        with self._store.connect() as db:
            db.execute("BEGIN")
            last_review = self._store.jev_previous_review(admission.admission_id, db=db)
            previous = (self._previous_active(admission.admission_id, db=db) if active_gate
                        else self._previous(admission.admission_id, as_of=tick_at, db=db))
        review = None
        if last_review is not None:
            record["last_real_review_at"] = last_review["model_reviewed_at"]
            if last_review["jev_review"]:
                review = JevReview.from_dict(json.loads(last_review["jev_review"]))

        def capture():
            evidence = self._capture(admission, self._clock.wall_now(), active_gate=active_gate)
            if evidence.get("bypass"):
                return None, None, evidence["bypass"]
            snapshot = project_jev_snapshot(evidence["context"], next_tick_in_s=evidence["next_tick_in_s"],
                                            share_text=settings.share_text and evidence["share_text"],
                                            last_review=review, active_gate=active_gate)
            return snapshot, evidence["guard"], snapshot.skip_reason

        snapshot, guard, bypass = capture()
        if bypass:
            record.update(status="bypassed", host_reason=bypass)
            return
        if record["last_real_review_at"] is not None:
            snapshot.state["last_system2_review_at"] = record["last_real_review_at"]
        record["cap_key"] = jev_cap_key(snapshot)
        if active_gate:
            started = _continued_defer_start(record["cap_key"], previous, as_of=tick_at, active_gate=True)
            cap_reached = started is not None and tick_at - started >= _MAX_DEFER_DURATION
        else:
            cap_reached = jev_cap_reached(snapshot, previous, as_of=tick_at)

        def recheck():
            # Refresh policy and material facts beside dispatch and completion.
            # Routine observation publications do not change the projection fingerprint.
            if not self._current(admission, epoch) or self.mode() != mode or self._settings_provider() != settings:
                return False
            latest, current_guard, bypass = capture()
            return (not bypass and current_guard == guard and latest.fingerprint == snapshot.fingerprint
                    and self._current(admission, epoch))

        if not recheck():
            record.update(status="discarded", host_reason="context_changed")
            return
        result, choice, reason = adjudicate_jev(settings, self._client, snapshot, send_permitted=recheck,
                                                cap_reached=cap_reached, active_gate=active_gate)
        if isinstance(result, JevResult):
            record.update(model_choice=result.choice if result.choice in _DECISIONS else None,
                          confidence=result.confidence, input_tokens=result.input_tokens,
                          output_tokens=result.output_tokens, latency_ms=result.latency_ms,
                          model=result.model or settings.model, probabilities=result.probabilities,
                          http_status=result.http_status,
                          sent_at=timestamp(result.send_started_at) if result.send_started_at is not None else None)
        if reason == "cancelled" or not recheck():
            self._discard(record)
            return
        status = reason if reason in _TRACE_STATUSES else result.status
        record.update(status=status, host_choice=choice, host_reason=reason)
        if choice == _DEFER:
            if active_gate:
                record["defer_started_at"] = timestamp(started or tick_at)
            else:
                record.update(jev_defer_record(snapshot, previous, as_of=tick_at))

    @staticmethod
    def _create_table(db):
        db.execute("""CREATE TABLE IF NOT EXISTS s2_jev_shadow_records (
            user_scope TEXT NOT NULL, admission_id TEXT NOT NULL, record TEXT NOT NULL,
            PRIMARY KEY (user_scope, admission_id))""")

    @staticmethod
    def _has_table(db):
        return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='s2_jev_shadow_records'").fetchone()

    def _previous(self, admission_id, *, as_of, db):
        if not self._has_table(db):
            return None
        cutoff = timestamp(as_of - _DEFER_CONTINUITY_WINDOW)
        for row in db.execute("""SELECT a.event, r.record FROM s2_admissions AS a
            LEFT JOIN s2_jev_shadow_records AS r ON r.user_scope=a.user_scope AND r.admission_id=a.admission_id
            WHERE a.user_scope=? AND a.source='background' AND a.created_at>=?
              AND a.sequence < (SELECT sequence FROM s2_admissions WHERE admission_id=?)
            ORDER BY a.sequence DESC""", (self._store.scope, cutoff, admission_id)):
            if row["record"]:
                record = json.loads(row["record"])
                return record if record.get("mode", "shadow") == "shadow" else None
            # An omitted periodic result can fall within the continuity window.
            if not is_pure_tick(json.loads(row["event"])):
                return None
        return None

    def _previous_active(self, admission_id, *, db):
        if not self._has_table(db):
            return None
        row = db.execute("""SELECT r.record FROM s2_admissions AS a
            LEFT JOIN s2_jev_shadow_records AS r ON r.user_scope=a.user_scope AND r.admission_id=a.admission_id
                                                 AND a.state='complete'
            WHERE a.user_scope=? AND a.source='background'
              AND a.sequence < (SELECT sequence FROM s2_admissions WHERE admission_id=?)
            ORDER BY a.sequence DESC LIMIT 1""", (self._store.scope, admission_id)).fetchone()
        if row and row["record"]:
            record = json.loads(row["record"])
            if record.get("mode") == "active":
                return record
        return None

    @staticmethod
    def _discard(record):
        record.update(status="discarded", host_choice=_WAKE, host_reason="context_changed")
        record.pop("defer_started_at", None)

    def _insert_record(self, db, record):
        self._create_table(db)
        return db.execute("INSERT OR IGNORE INTO s2_jev_shadow_records VALUES (?, ?, ?)",
                          (self._store.scope, record["admission_id"], json_text(record))).rowcount == 1

    def _save(self, record):
        with self._store.write() as db:
            if record["status"] == "ok" and not self._store.jev_tick_current(record["admission_id"], db=db):
                self._discard(record)
            self._insert_record(db, record)

    def records(self, limit):
        with self._store.connect() as db:
            if not self._has_table(db):
                return ()
            return tuple(json.loads(row["record"]) for row in db.execute("""SELECT record
                FROM s2_jev_shadow_records WHERE user_scope=? ORDER BY rowid DESC LIMIT ?""",
                (self._store.scope, limit)))
