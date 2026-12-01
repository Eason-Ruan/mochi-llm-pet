"""The read-only Observation snapshot consumed by System 2."""

from __future__ import annotations

from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
import json
import math
from pathlib import Path
import sqlite3
from threading import Lock
import time
from typing import Literal
import unicodedata

from deskpet.observation_states import OBSERVATION_STATES, normalize_observation_state

from .documents import document_source_allowed, is_mochi_app, native_document_source, sanitize_document_name
from .realtime import CLOCK_TOLERANCE_S, boot_id as system_boot_id, clocks_agree
from .state import Observation, _KINDS, _REASONS
from .vision import (
    cloud_screen_text, multimodal_summary, validated_scene_elements, validated_screen_summary, validated_visible_changes,
)

_HOUR = timedelta(hours=1)
_FOCUS_WINDOW = timedelta(minutes=2)
_GAP = timedelta(seconds=45)
_RECENT_LIMIT = 3
_SEGMENT_LIMIT = 8
_KEEP_LATEST = 4
VISUAL_OBSERVATION_LIMIT = 4
CurrentStatus = Literal["fresh", "expired", "context_changed", "no_data"]
# Compare historical publications without rewriting the read-only log.
_SQL_STATE = "(CASE state WHEN 'working' THEN 'using' ELSE state END)"
CAPTURE_HEALTH_STATUSES = {"ready", "skipped", "source_restricted", "capture_failed", "model_failed", "filtered"}
CAPTURE_HEALTH_REASONS = {
    "capture_disabled", "privacy_excluded", "screen_locked", "mochi_foreground", "private_window",
    "foreground_unavailable", "browser_url_unavailable", "lock_state_unavailable", "window_unavailable",
    "video_source", "recipient_unavailable", "foreground_changed_during_capture", "waiting_for_visual_change",
    "screen_recording_permission_denied", "filtered_desktop_unavailable", "desktop_privacy_restricted",
    "desktop_display_inventory_unverified", "desktop_window_inventory_unverified", "desktop_session_unverified",
    "desktop_inventory_changed", "desktop_no_visible_windows",
    "foreground_context_only", "unfiltered_desktop_unavailable",
}
CAPTURE_HEALTH_TIMES = ("last_ready_at", "last_failure_at", "last_skipped_at")


def _timestamp(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("Observation timestamps must be timezone-aware")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


@dataclass(frozen=True)
class SummarySample:
    observed_at: datetime
    summary: str


@dataclass(frozen=True)
class ActivityDetail:
    observed_at: datetime
    activity_id: int
    app_name: str | None = None
    domain: str | None = None
    activity_kind: str = "unknown"
    summary: str | None = None
    document_name: str | None = None
    document_source: str | None = None
    scene_elements: tuple[str, ...] = ()
    visible_changes: tuple[str, ...] = ()
    late: bool = False
    confirmed_through: datetime | None = None
    document_change_at: datetime | None = None
    visual: bool = False
    hidden: bool = False
    capture_id: str | None = None
    screen_kind: str | None = None


@dataclass(frozen=True)
class _ActivitySpan:
    started_at: datetime
    ended_at: datetime
    recorded_fraction: float
    detail: ActivityDetail
    frames: tuple[ActivityDetail, ...]


@dataclass(frozen=True)
class _ActivityTimeline:
    spans: tuple[_ActivitySpan, ...] = ()
    complete: bool = False


@dataclass(frozen=True)
class CurrentContext:
    observed_at: datetime | None = None
    app_name: str | None = None
    screen_locked: bool | None = None
    idle_s: float | None = None
    activity_id: int | None = None
    domain: str | None = None


@dataclass(frozen=True)
class HistorySegment:
    first_observed_at: datetime
    last_observed_at: datetime
    activity_kind: str
    state: str
    sample_count: int
    summary: str | None
    summary_samples: tuple[SummarySample, ...] = ()

    def to_dict(self, *, share_summary: bool = True) -> dict:
        state = normalize_observation_state(self.state)
        result = {
            "first_observed_at": self.first_observed_at.isoformat(),
            "last_observed_at": self.last_observed_at.isoformat(),
            "activity_kind": self.activity_kind if self.activity_kind in _KINDS else "unknown",
            "state": state if state in OBSERVATION_STATES else "unknown",
            "sample_count": self.sample_count if type(self.sample_count) is int else 0,
        }
        if share_summary:
            result["summary"] = self.summary
            result["summary_samples"] = [
                {"observed_at": sample.observed_at.isoformat(), "summary": sample.summary}
                for sample in self.summary_samples
            ]
        return result


def _observation_projection(obs: Observation, *, current: bool, share_summary: bool) -> dict:
    result = {
        "observed_at": obs.observed_at.isoformat(),
        "activity_kind": obs.activity_kind if obs.activity_kind in _KINDS else "unknown",
        "state": obs.state if obs.state in OBSERVATION_STATES else "unknown",
        "reason_codes": [reason for reason in obs.reason_codes if reason in _REASONS],
    }
    if current:
        result["valid_until"] = obs.valid_until.isoformat() if obs.valid_until is not None else None
        result["context_revision"] = obs.context_revision if type(obs.context_revision) is int else None
    if share_summary:
        result["summary"] = obs.summary
    return result


@dataclass(frozen=True)
class ObservationHistory:
    recent: tuple[Observation, ...]
    segments: tuple[HistorySegment, ...]
    gaps: tuple[tuple[datetime, datetime], ...]
    total_samples: int
    state_counts: tuple[tuple[str, int], ...]
    gap_count: int
    omitted_segment_count: int

    def to_dict(self, *, share_summary: bool = True) -> dict:
        return {
            "recent": [
                _observation_projection(obs, current=False, share_summary=share_summary)
                for obs in self.recent
            ],
            "segments": [segment.to_dict(share_summary=share_summary) for segment in self.segments],
            "gaps": [
                {"last_observed_at": last.isoformat(), "next_observed_at": following.isoformat()}
                for last, following in self.gaps
            ],
            "stats": {
                "total_samples": self.total_samples if type(self.total_samples) is int else 0,
                "state_counts": {state: count for state, count in self.state_counts
                                 if state in OBSERVATION_STATES and type(count) is int},
                "gap_count": self.gap_count if type(self.gap_count) is int else 0,
                "omitted_segment_count": self.omitted_segment_count if type(self.omitted_segment_count) is int else 0,
            },
        }


@dataclass(frozen=True)
class ObservationContext:
    as_of: datetime
    current: Observation | None
    current_status: CurrentStatus
    history: ObservationHistory
    current_context: CurrentContext = CurrentContext()
    activities: tuple[ActivityDetail, ...] = ()
    capture_health: dict | None = None
    history_start: datetime | None = None
    history_end: datetime | None = None
    recent_activities: tuple[ActivityDetail, ...] | None = None
    current_visual: ActivityDetail | None = None
    activity_timeline: _ActivityTimeline | None = None
    realtime_confirmed: bool = False
    document_names: frozenset[str] = frozenset()

    @classmethod
    def empty(cls, as_of: datetime) -> ObservationContext:
        return cls(as_of, None, "no_data", _history([], None), activity_timeline=_ActivityTimeline())

    def to_dict(self) -> dict:
        return project_observation_context(self, share_summary=True)


@dataclass(frozen=True)
class RealtimeHead:
    current: Observation | None
    current_status: CurrentStatus
    publication_cursor: int | None = None
    producer_generation: str | None = None
    foreground_key: str | None = None
    scene_invalidated: bool = False


@dataclass(frozen=True)
class RealtimeBridge:
    head: RealtimeHead
    departure_serial: int | None = None
    departure_through_cursor: int | None = None
    departure_reason: str | None = None


OBSERVATION_CONTEXT_FIELDS = frozenset({
    "current", "current_status", "history", "current_context", "last_observed_activity", "interruptibility",
    "history_1h", "capture_health", "activity_windows", "focus_evidence_2m",
})


def _detail_projection(detail: ActivityDetail, *, share_summary: bool, document_sources: tuple[str, ...],
                       include_document_source: bool) -> dict:
    observed_at = detail.observed_at.isoformat()
    result = {"observed_at": observed_at,
              "activity_kind": detail.activity_kind if detail.activity_kind in _KINDS else "unknown"}
    if share_summary:
        result.update(summary=detail.summary, scene_elements=list(detail.scene_elements),
                      visible_changes=list(detail.visible_changes))
        if detail.summary:
            result["summary_observed_at"] = observed_at
        if detail.visual:
            result["scene_observed_at"] = observed_at
        if detail.visible_changes:
            result["change_observed_at"] = observed_at
    if (detail.document_name and detail.document_source
            and document_source_allowed(detail.document_source, document_sources)):
        result["document_name"] = detail.document_name
        if detail.document_change_at is not None:
            result["document_change"] = {"type": "unsaved_changes_appeared",
                                         "observed_at": detail.document_change_at.isoformat()}
        if include_document_source:
            result["document_source"] = detail.document_source
    return result


def _activity_history(details: tuple[ActivityDetail, ...], *, retained: tuple[ActivityDetail, ...],
                      share_summary: bool, document_sources: tuple[str, ...], include_document_source: bool) -> dict:
    segments: list[dict] = []
    gaps: list[dict] = []
    previous = None
    previous_visual = None
    allowed = set(retained)
    withheld = False
    for detail in details:
        if detail not in allowed:
            withheld = True
            continue
        timestamp = detail.observed_at.isoformat()
        previous_coverage = (previous.confirmed_through or previous.observed_at) if previous is not None else None
        gap = previous_coverage is not None and (withheld or detail.observed_at - previous_coverage > _GAP)
        if gap:
            last_seen = max(previous.observed_at, min(previous_coverage, detail.observed_at))
            gaps.append({"last_observed_at": last_seen.isoformat(), "next_observed_at": timestamp})
        visual_changed = detail.visual and previous_visual is not None and (
            set(previous_visual.scene_elements) != set(detail.scene_elements)
            or previous_visual.activity_kind != detail.activity_kind
            or previous_visual.screen_kind != detail.screen_kind
            or ((previous_visual.late or detail.late) and previous_visual.summary != detail.summary)
        )
        if (previous is None or gap or previous.activity_id != detail.activity_id
                or visual_changed or previous.document_name != detail.document_name):
            segment = _detail_projection(detail, share_summary=share_summary, document_sources=document_sources,
                                         include_document_source=include_document_source)
            segment.pop("observed_at")
            segment.update(first_observed_at=timestamp, last_observed_at=timestamp, sample_count=1)
            segments.append(segment)
            previous_visual = None
        else:
            segment = segments[-1]
            segment["last_observed_at"] = timestamp
            segment["sample_count"] += 1
            if share_summary:
                if detail.summary and (detail.visual or not segment["summary"]):
                    segment["summary"] = detail.summary
                    segment["summary_observed_at"] = timestamp
                if detail.visual:
                    segment["activity_kind"] = detail.activity_kind
                    segment["scene_elements"] = list(detail.scene_elements)
                if detail.visible_changes:
                    segment["visible_changes"] = list(detail.visible_changes)
        if share_summary and detail.visible_changes:
            segments[-1]["change_observed_at"] = timestamp
        if share_summary and detail.visual:
            segment["scene_observed_at"] = timestamp
            if detail.capture_id is not None and not detail.late:
                # Keep each ready capture's evidence paired with its own time.
                observations = segment.setdefault("visual_observations", [])
                if not observations or observations[-1]["observed_at"] != timestamp:
                    observations.append({
                        "observed_at": timestamp,
                        "activity_kind": detail.activity_kind if detail.activity_kind in _KINDS else "unknown",
                        "summary": detail.summary,
                        "scene_elements": list(detail.scene_elements),
                    })
                    del observations[:-VISUAL_OBSERVATION_LIMIT]
        if detail.document_change_at is not None and "document_name" in segments[-1]:
            segments[-1]["document_change"] = {"type": "unsaved_changes_appeared",
                                               "observed_at": detail.document_change_at.isoformat()}
        previous = detail
        if detail.visual:
            previous_visual = detail
        withheld = False
    return {"segments": segments[-_SEGMENT_LIMIT:], "gaps": gaps[-_SEGMENT_LIMIT:],
            "stats": {"total_samples": len(retained), "gap_count": len(gaps),
                      "omitted_segment_count": max(0, len(segments) - _SEGMENT_LIMIT)}}


def _excluded(detail: ActivityDetail, apps: tuple[str, ...], domains: tuple[str, ...]) -> bool:
    app = (detail.app_name or "").casefold()
    domain = (detail.domain or "").casefold()
    return (detail.hidden or any(part in app for part in apps)
            or any(domain == host or domain.endswith(f".{host}") for host in domains))


def _name_key(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _without_document_name(value: str | None, names: frozenset[str]) -> str | None:
    if value and names:
        key = _name_key(value)
        if any(name in key for name in names):
            return None
    return value


def _scrub_document_text(value: dict | list, names: frozenset[str]) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if key in {"summary", "foreground_app"} and isinstance(child, str):
                value[key] = _without_document_name(child, names)
            elif isinstance(child, (dict, list)):
                _scrub_document_text(child, names)
    else:
        for child in value:
            if isinstance(child, (dict, list)):
                _scrub_document_text(child, names)


def _activity_window(spans: tuple[_ActivitySpan, ...], end: datetime, duration_s: int,
                     document_names: frozenset[str]) -> dict:
    start = end - timedelta(seconds=duration_s)
    seconds = dict.fromkeys(_KINDS, 0.0)
    representatives = []
    for span in spans:
        left, right = max(span.started_at, start), min(span.ended_at, end)
        if right <= left or span.recorded_fraction <= 0:
            continue
        # A frame labels the remainder of its own continuous foreground activity,
        # until another ready category or a recorded foreground boundary.
        active = span.detail
        best = None
        for following in (*span.frames, None):
            if following is not None and following.observed_at <= left:
                active = following
                continue
            boundary = min(right, following.observed_at) if following is not None else right
            classified_s = (boundary - left).total_seconds() * span.recorded_fraction
            seconds[active.activity_kind] += classified_s
            if (classified_s > 0 and active.observed_at >= start
                    and (summary := _without_document_name(active.summary, document_names))):
                rank = (classified_s, active.observed_at)
                if best is None or rank > best[0]:
                    best = (rank, {"observed_at": active.observed_at.isoformat(),
                                   "activity_kind": active.activity_kind, "summary": summary})
            if boundary == right:
                break
            left, active = boundary, following
        if best is not None:
            span_s = (right - max(span.started_at, start)).total_seconds() * span.recorded_fraction
            representatives.append(((span_s, span.started_at, span.detail.activity_id), best[1]))
    seconds = {kind: round(value, 6) for kind, value in seconds.items()}
    seconds["unobserved"] = max(0, round(duration_s - sum(seconds.values()), 6))
    # Rounding fractional recorded durations must preserve the full denominator.
    if (excess := round(sum(seconds.values()) - duration_s, 6)) > 0:
        largest = max(_KINDS, key=seconds.__getitem__)
        seconds[largest] = round(seconds[largest] - excess, 6)
    return {
        "from_at": start.isoformat(), "to_at": end.isoformat(), "duration_s": duration_s, "seconds": seconds,
        "percent": {kind: round(100 * value / duration_s, 2) for kind, value in seconds.items()},
        "representative_summaries": [item for _, item in sorted(
            representatives, key=lambda entry: entry[0], reverse=True,
        )[:2]],
    }


def _focus_evidence(context: ObservationContext, timeline: _ActivityTimeline,
                    spans: tuple[_ActivitySpan, ...]) -> dict:
    end = context.as_of
    start = end - _FOCUS_WINDOW
    gaps = []
    captures = []
    covered = start
    signals = context.current_context
    for span in spans:
        captures.extend(frame for frame in span.frames if start <= frame.observed_at <= end)
        if span.ended_at < start or span.started_at > end:
            continue
        left, right = max(span.started_at, start), min(span.ended_at, end)
        # Small wall/monotonic drift is expected. A material deficit leaves the
        # covered locations uncertain, so it cannot bridge the focus evidence.
        unconfirmed = (right - left).total_seconds() * (1 - span.recorded_fraction)
        if not span.frames or span.recorded_fraction <= 0 or unconfirmed > CLOCK_TOLERANCE_S:
            continue
        if (context.realtime_confirmed and signals.activity_id == span.detail.activity_id
                and signals.observed_at == span.ended_at):
            # The validated sampler clock can bridge the tail to this admission.
            # This never contributes time to the historical activity windows.
            right = end
        if right <= left:
            continue
        if left > covered:
            gaps.append((covered, left))
        covered = max(covered, right)
    if covered < end:
        gaps.append((covered, end))
    return {
        "from_at": start.isoformat(), "to_at": end.isoformat(), "complete": timeline.complete,
        "gaps": [{"from_at": left.isoformat(), "to_at": right.isoformat()} for left, right in gaps],
        "visual_observations": [
            {
                "observed_at": frame.observed_at.isoformat(), "activity_kind": frame.activity_kind,
                "summary": frame.summary,
                "scene_elements": list(frame.scene_elements), "late": frame.late,
            }
            for frame in sorted(captures, key=lambda detail: (detail.observed_at, detail.activity_id))
        ],
    }


def _restrict_legacy_summaries(view: dict) -> None:
    if "summary" in view:
        view["summary"] = cloud_screen_text(view["summary"], summary=True)
    for value in view.values():
        if isinstance(value, dict):
            _restrict_legacy_summaries(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    _restrict_legacy_summaries(item)


def project_observation_context(
    context: ObservationContext, *, share_summary: bool = False, document_sources: tuple[str, ...] = (),
    excluded_apps: tuple[str, ...] = (), excluded_domains: tuple[str, ...] = (), paused: bool = False,
    suppress_details: bool = False, include_capture_health: bool = False, include_document_source: bool = False,
    historical: bool = False, restrict_legacy_summaries: bool = False,
) -> dict:
    """Allowlist the System 2 context, including only explicitly shared descriptions."""
    current_signals = context.current_context if not paused else CurrentContext()
    protected = paused or suppress_details or current_signals.screen_locked is True
    share_summary = share_summary and not protected
    document_sources = document_sources if not protected else ()
    current = None if protected else context.current
    status = "context_changed" if protected else context.current_status
    now = current_signals.observed_at
    foreground = current_signals.app_name if share_summary or is_mochi_app(current_signals.app_name) else None
    if foreground and _excluded(ActivityDetail(context.as_of, 0, foreground, current_signals.domain),
                                excluded_apps, excluded_domains):
        foreground = None
    details = () if paused else tuple(detail for detail in context.activities
                                     if not _excluded(detail, excluded_apps, excluded_domains))
    recent_details = context.recent_activities if context.recent_activities is not None else details
    document_names = context.document_names.union(
        name
        for detail in (*context.activities, *recent_details, context.current_visual)
        if detail is not None and detail.document_name and (name := _name_key(detail.document_name))
    )
    history = (_history([], None) if paused else context.history).to_dict(share_summary=share_summary)
    if not paused and (context.activities or excluded_apps or excluded_domains):
        # Legacy descriptions have no source metadata to recheck against exclusions.
        history = context.history.to_dict(share_summary=False)
    if restrict_legacy_summaries:
        _restrict_legacy_summaries(history)
    latest = None if paused else next((detail for detail in reversed(recent_details)
                                       if not _excluded(detail, excluded_apps, excluded_domains)), None)
    visual = context.current_visual if current is not None else None
    if (visual is not None and not _excluded(visual, excluded_apps, excluded_domains)
            and (latest is None or (latest.activity_id == visual.activity_id
                 and not latest.visual and latest.document_change_at is None))):
        latest = visual
    if latest is not None:
        activity = _detail_projection(latest, share_summary=share_summary, document_sources=document_sources,
                                      include_document_source=include_document_source)
        visual_is_current = (current is not None
                             and (current.valid_until is not None or current.visual_capture_id == latest.capture_id))
        activity["relation"] = (
            "current" if not protected and not latest.late and current_signals.activity_id == latest.activity_id
            and (not latest.visual or visual_is_current) else "previous"
        )
    elif not context.activities and not recent_details and not paused and not excluded_apps and not excluded_domains:
        legacy = max((item for item in ((*context.history.recent, context.current)
                                        if context.current else context.history.recent)),
                     key=lambda item: item.observed_at, default=None)
        activity = _observation_projection(legacy, current=False, share_summary=share_summary) if legacy else None
        if activity is not None:
            activity["relation"] = "current" if legacy is current else "previous"
            if restrict_legacy_summaries:
                _restrict_legacy_summaries(activity)
    else:
        activity = None
    if context.activities:
        history_1h = _activity_history(context.activities, retained=details, share_summary=share_summary,
                                      document_sources=document_sources, include_document_source=include_document_source)
    else:
        history_1h = {key: data for key, data in history.items() if key != "recent"}
    interrupt = _observation_projection(current, current=True, share_summary=False) if current and not historical else None
    result = {
        "as_of": context.as_of.isoformat(),
        "current": _observation_projection(
            current, current=True, share_summary=share_summary and not context.activities and not excluded_apps
            and not excluded_domains,
        ) if current else None,
        "current_status": status,
        "history": history,
        "current_context": {"observed_at": now.isoformat() if now else None,
                            "foreground_app": foreground if not protected else None,
                            "screen_locked": current_signals.screen_locked,
                            "idle_s": current_signals.idle_s},
        "last_observed_activity": activity,
        "interruptibility": {"status": status if not historical else "context_changed", "current": interrupt},
        "history_1h": {**history_1h,
                        "from_at": (context.history_start or context.as_of - _HOUR).isoformat(),
                        "to_at": (context.history_end or context.as_of).isoformat()},
    }
    if include_capture_health:
        result["capture_health"] = context.capture_health if not protected else None
    if (timeline := context.activity_timeline) is not None:
        spans = tuple(span for span in timeline.spans
                      if share_summary and not _excluded(span.detail, excluded_apps, excluded_domains))
        result["activity_windows"] = {
            name: _activity_window(spans, context.as_of, seconds, document_names)
            for name, seconds in (("last_15m", 900), ("last_60m", 3600))
        }
        if share_summary and not historical and (spans or not timeline.spans):
            result["focus_evidence_2m"] = _focus_evidence(context, timeline, spans)
    if restrict_legacy_summaries and result["current"] is not None:
        _restrict_legacy_summaries(result["current"])
    if document_names:
        # Document names travel through their separately authorized structured
        # field. Omitted or compressed rows may still identify text to remove.
        _scrub_document_text(result, document_names)
    return result


def _decode(row: sqlite3.Row) -> Observation:
    return Observation(
        row["activity_kind"], row["state"], row["summary"], tuple(json.loads(row["reason_codes"])),
        datetime.fromisoformat(row["observed_at"]),
        None if _row_value(row, "scene_scoped") == 1 else datetime.fromisoformat(row["valid_until"]),
        row["context_revision"], _row_value(row, "visual_capture_id"),
    )


def _current(row: sqlite3.Row | None, as_of: datetime) -> tuple[Observation | None, CurrentStatus]:
    if row is None:
        return None, "no_data"
    observation = _decode(row)
    if observation.valid_until is not None and observation.valid_until <= as_of:
        return None, "expired"
    if observation.valid_until is None and datetime.fromisoformat(row["valid_until"]) < as_of:
        return None, "context_changed"
    if "invalidated_at" not in row.keys():
        # Old databases do not record publication or context invalidation.
        return None, "context_changed"
    invalidated_at = row["invalidated_at"]
    if invalidated_at and datetime.fromisoformat(invalidated_at) <= as_of:
        return None, "context_changed"
    return observation, "fresh"


def _history(rows: list[sqlite3.Row], current_id: int | None) -> ObservationHistory:
    observations = [_decode(row) for row in rows]
    counts = Counter(obs.state for obs in observations)
    segments: list[HistorySegment] = []
    priorities: list[int] = []
    gaps: list[tuple[datetime, datetime]] = []
    for obs in observations:
        previous = segments[-1] if segments else None
        gap = previous is not None and obs.observed_at - previous.last_observed_at > _GAP
        description = " ".join(obs.summary.split()) if obs.summary else ""
        sample = SummarySample(obs.observed_at, description) if description else None
        if gap:
            gaps.append((previous.last_observed_at, obs.observed_at))
        if previous and not gap and (previous.activity_kind, previous.state) == (obs.activity_kind, obs.state):
            samples = previous.summary_samples
            if sample is not None:
                if not samples:
                    samples = (sample,)
                elif samples[0].summary != sample.summary:
                    samples = (samples[0], sample)
            segments[-1] = replace(
                previous, last_observed_at=obs.observed_at, sample_count=previous.sample_count + 1,
                summary=obs.summary if sample is not None else previous.summary,
                summary_samples=samples,
            )
            continue
        changed_kind = previous is not None and previous.activity_kind != obs.activity_kind
        priorities.append(2 if obs.state in {"available", "away"} else int(changed_kind))
        segments.append(HistorySegment(obs.observed_at, obs.observed_at, obs.activity_kind, obs.state, 1,
                                       obs.summary if sample is not None else None, (sample,) if sample else ()))

    omitted = max(0, len(segments) - _SEGMENT_LIMIT)
    if omitted:
        boundary = len(segments) - _KEEP_LATEST
        older = sorted(range(boundary), key=lambda index: (priorities[index], index), reverse=True)
        selected = sorted(older[:_SEGMENT_LIMIT - _KEEP_LATEST]) + list(range(boundary, len(segments)))
        segments = [segments[index] for index in selected]
    recent = tuple(obs for row, obs in zip(rows, observations) if row["observation_id"] != current_id)
    return ObservationHistory(
        recent[-_RECENT_LIMIT:], tuple(segments), tuple(gaps[-_SEGMENT_LIMIT:]), len(observations),
        tuple((state, counts[state]) for state in OBSERVATION_STATES), len(gaps), omitted,
    )


def _columns(connection: sqlite3.Connection | None, table: str) -> set[str]:
    return {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")} if connection else set()


def _known_time(value: str | None) -> datetime | None:
    if value is None:
        return None
    stamp = datetime.fromisoformat(value)
    return stamp if stamp.utcoffset() is not None else None


def _row_value(row: sqlite3.Row, name: str):
    return row[name] if name in row.keys() else None


def _tokens(value: str | None) -> tuple[str, ...]:
    if value is None:
        return ()
    parts = json.loads(value)
    return tuple(item for item in parts[:8] if isinstance(item, str)) if isinstance(parts, list) else ()


def _legacy_activity_kind(connection, frame: sqlite3.Row, as_of: datetime) -> str:
    columns = _columns(connection, "effective_observations")
    if "published_at" in columns:
        row = connection.execute("""
            SELECT activity_kind FROM effective_observations WHERE observed_at = ? AND published_at <= ?
            ORDER BY observation_id DESC LIMIT 1
        """, (frame["captured_at"], _timestamp(as_of))).fetchone()
        if row is not None and row[0] in _KINDS:
            return row[0]
    return "unknown"


def _activity_rows(connection, since: datetime, until: datetime) -> list[sqlite3.Row]:
    return connection.execute("""
        SELECT * FROM activities WHERE ended_at >= ? AND started_at <= ? ORDER BY started_at, activity_id
    """, (_timestamp(since), _timestamp(until))).fetchall()


def _screen_rows(connection, as_of: datetime, since: datetime, until: datetime,
                 screen_columns: set[str]) -> dict[int, list[sqlite3.Row]]:
    screens_by_activity: dict[int, list[sqlite3.Row]] = {}
    if screen_columns:
        available = "AND (processed_at IS NULL OR processed_at <= ?)" if "processed_at" in screen_columns else ""
        params = (_timestamp(since), _timestamp(until))
        for row in connection.execute(f"""
            SELECT * FROM screen_observations WHERE captured_at > ? AND captured_at <= ? AND status = 'ready'
            {available} ORDER BY captured_at, rowid
        """, params + (_timestamp(as_of),) if available else params):
            screens_by_activity.setdefault(row["activity_id"], []).append(row)
    return screens_by_activity


def _foreground_detail(row: sqlite3.Row, started: datetime, coverage: datetime | None = None) -> ActivityDetail:
    app = row["app_name"]
    status = _row_value(row, "document_status")
    source = _row_value(row, "document_source")
    name = sanitize_document_name(_row_value(row, "document_name"), source) if status == "identified" else None
    known_source = native_document_source(app, None)
    seen_kind = {"app:vscode": "ide", "app:microsoft-word": "document",
                 "app:microsoft-excel": "document"}.get(known_source, "unknown")
    if name and source.startswith("domain:"):
        seen_kind = "document"
    return ActivityDetail(started, row["activity_id"], app, row["domain"],
                          summary=multimodal_summary(seen_kind, ()), document_name=name, document_source=source,
                          confirmed_through=coverage,
                          hidden=row["screen_locked"] == 1 or is_mochi_app(app) or status == "private_window")


def _visual_detail(connection, frame: sqlite3.Row, base: ActivityDetail, captured_at: datetime,
                   as_of: datetime) -> ActivityDetail:
    source = _row_value(frame, "document_source")
    name = sanitize_document_name(_row_value(frame, "document_name"), source)
    elements = validated_scene_elements(_tokens(_row_value(frame, "scene_elements")))
    changes = validated_visible_changes(_tokens(_row_value(frame, "visible_changes")))
    kind = _row_value(frame, "activity_kind")
    summary = multimodal_summary(frame["screen_kind"], elements)
    if kind not in _KINDS:
        kind = _legacy_activity_kind(connection, frame, as_of)
        summary = cloud_screen_text(frame["screen_summary"], summary=True) or summary
    if _row_value(frame, "unfiltered_desktop") == 1:
        summary = validated_screen_summary(frame["screen_summary"])
    return replace(base, observed_at=captured_at, activity_kind=kind, summary=summary,
                   document_name=base.document_name or (name if source else None),
                   document_source=base.document_source if base.document_name else source,
                   scene_elements=elements, visible_changes=changes,
                   late=_row_value(frame, "realtime_eligible") == 0,
                   visual=True, capture_id=frame["capture_id"], screen_kind=frame["screen_kind"])


def _activity_details(connection, *, as_of: datetime, since: datetime, until: datetime,
                      inputs: tuple[list[sqlite3.Row], dict[int, list[sqlite3.Row]]] | None = None
                      ) -> tuple[ActivityDetail, ...]:
    if inputs is None:
        if not _columns(connection, "activities"):
            return ()
        inputs = (_activity_rows(connection, since, until),
                  _screen_rows(connection, as_of, since, until, _columns(connection, "screen_observations")))
    activities, screens_by_activity = inputs
    details: list[ActivityDetail] = []
    for row in activities:
        started = _known_time(row["started_at"])
        if started is None:
            continue
        sampled = _known_time(row["system_sampled_at"])
        coverage = sampled if sampled is not None and sampled <= until else None
        base = _foreground_detail(row, started, coverage)
        if base.hidden:
            if since < started <= until:
                details.append(ActivityDetail(started, base.activity_id, hidden=True))
            continue
        frames = screens_by_activity.get(base.activity_id, ())
        if not base.app_name and not frames:  # Legacy recording intervals have no OS app.
            continue
        name = base.document_name
        change = (_known_time(_row_value(row, "document_change_at"))
                  if name and _row_value(row, "document_change") == "unsaved_changes_appeared" else None)
        change = change if change is not None and since < change <= until else None
        if change is not None:
            details.append(replace(base, observed_at=change, document_change_at=change))
        if not frames:
            if since < started <= until:
                details.append(base)
        latest_capture = None
        latest_unfiltered = False
        # Keep the screen timestamp as evidence, with the start as a scope boundary.
        # A late response can enrich that segment without changing the live head.
        for frame in frames:
            captured_at = _known_time(frame["captured_at"])
            if captured_at is None:
                continue
            latest_capture = captured_at
            latest_unfiltered = _row_value(frame, "unfiltered_desktop") == 1
            detail = _visual_detail(connection, frame, base, captured_at, as_of)
            details.append(replace(detail, document_change_at=change
                                   if change is not None and change <= captured_at else None))
        if sampled is not None and max(started, since, latest_capture or started, change or started) < sampled <= until:
            if not frames or (name and not latest_unfiltered):
                details.append(replace(base, observed_at=sampled, document_change_at=change))
    return tuple(sorted(details, key=lambda detail: (detail.observed_at, detail.activity_id)))


def _activity_timeline(connection, *, as_of: datetime, since: datetime,
                       activities: list[sqlite3.Row], screens: dict[int, list[sqlite3.Row]],
                       screen_columns: set[str], policy_generation: int | None,
                       document_names: set[str]) -> _ActivityTimeline:
    columns = _columns(connection, "realtime_observation_head")
    floor = None
    if "policy_generation" in columns:
        head = connection.execute("SELECT * FROM realtime_observation_head WHERE singleton = 1").fetchone()
        if head is not None:
            floor = _row_value(head, "policy_activity_floor")
            if policy_generation is not None and (head["policy_generation"] != policy_generation or floor is None):
                return _ActivityTimeline()

    spans = []
    focus_start = as_of - _FOCUS_WINDOW
    complete = {"processed_at", "realtime_eligible"} <= screen_columns
    available = "AND (processed_at IS NULL OR processed_at <= ?)" if "processed_at" in screen_columns else ""
    next_start = None
    for row in sorted(activities, key=lambda item: item["activity_id"], reverse=True):
        if floor is not None and row["activity_id"] < floor:
            break
        started, ended = _known_time(row["started_at"]), _known_time(row["ended_at"])
        if started is None or ended is None:
            continue
        following = next_start
        # Ownership follows the recorded order even when the wall clock moves
        # backward. Old rows cannot resume across a newer foreground boundary.
        next_start = min(started, following) if following is not None else started
        if following is not None and started >= following:
            continue
        base = _foreground_detail(row, started)
        frames = screens.get(base.activity_id, ())
        if base.hidden:
            continue
        if screen_columns and started < since < min(ended, following or ended):
            # A single indexed predecessor can classify a continuous carry-in.
            # It is never emitted as a two-minute capture.
            params = (base.activity_id, _timestamp(started), _timestamp(since))
            carry = connection.execute(f"""
                SELECT * FROM screen_observations
                WHERE activity_id = ? AND captured_at >= ? AND captured_at <= ? AND status = 'ready'
                {available} ORDER BY captured_at DESC, rowid DESC LIMIT 1
            """, params + (_timestamp(as_of),) if available else params).fetchone()
            if carry is not None:
                frames = (carry, *frames)
                if name := _row_value(carry, "document_name"):
                    document_names.add(_name_key(name))
        decoded = []
        for frame in frames:
            at = _known_time(frame["captured_at"])
            # A later owner, including a privacy interval, ends the prior
            # frame's eligible scope even if older wall-time rows overlap.
            if at is None or not started <= at <= as_of or (following is not None and at >= following):
                continue
            processed = _known_time(_row_value(frame, "processed_at"))
            eligible = _row_value(frame, "realtime_eligible")
            verified = processed is not None and at <= processed <= as_of and eligible in (0, 1)
            if at >= focus_start and not verified:
                complete = False
            decoded.append(replace(_visual_detail(connection, frame, base, at, as_of),
                                   late=not verified or not eligible))
        wall_s = (ended - started).total_seconds()
        recorded_s = row["duration_s"]
        fraction = min(1.0, recorded_s / wall_s) if wall_s > 0 and math.isfinite(recorded_s) and recorded_s > 0 else 0
        if following is not None:
            # A newer foreground wins overlap, including a privacy boundary.
            ended = min(ended, following)
        if base.app_name or base.domain or decoded:
            left = started if base.app_name or base.domain else decoded[0].observed_at
            spans.append(_ActivitySpan(left, ended, fraction, base, tuple(decoded)))
    return _ActivityTimeline(tuple(reversed(spans)), complete)


def _read_activity_history(connection, as_of: datetime, since: datetime, until: datetime,
                           policy_generation: int | None
                           ) -> tuple[tuple[ActivityDetail, ...], _ActivityTimeline | None, frozenset[str]]:
    full = since == as_of - _HOUR and until == as_of
    if not _columns(connection, "activities"):
        return (), _ActivityTimeline() if full else None, frozenset()
    rows = _activity_rows(connection, since, until)
    screen_columns = _columns(connection, "screen_observations")
    screens = _screen_rows(connection, as_of, since, until, screen_columns)
    activities = _activity_details(connection, as_of=as_of, since=since, until=until, inputs=(rows, screens))
    document_names = {
        _name_key(name)
        for row in rows for item in (row, *screens.get(row["activity_id"], ()))
        if (name := _row_value(item, "document_name"))
    }
    timeline = (_activity_timeline(connection, as_of=as_of, since=since, activities=rows, screens=screens,
                                   screen_columns=screen_columns, policy_generation=policy_generation,
                                   document_names=document_names)
                if full else None)
    document_names.discard("")
    return activities, timeline, frozenset(document_names)


def _recent_activity_details(connection, *, as_of: datetime, since: datetime, until: datetime,
                             details: tuple[ActivityDetail, ...]) -> tuple[ActivityDetail, ...] | None:
    if since != as_of - _HOUR or until != as_of:
        details = _activity_details(connection, as_of=as_of, since=as_of - _HOUR, until=as_of)
        if any(not detail.hidden for detail in details):
            return details
    elif any(not detail.hidden for detail in details):
        return None  # The history already contains the latest evidence.
    columns = _columns(connection, "activities")
    if not columns:
        return ()
    private = "AND document_status IS NOT 'private_window'" if "document_status" in columns else ""
    row = connection.execute(f"""
        SELECT started_at FROM activities
        WHERE started_at <= ? AND screen_locked IS NOT 1 AND app_name IS NOT NULL AND lower(app_name) != 'mochi'
        {private} ORDER BY ended_at DESC, activity_id DESC LIMIT 1
    """, (_timestamp(as_of - _HOUR),)).fetchone()
    started = _known_time(row["started_at"]) if row else None
    if started is None:
        return ()
    return _activity_details(connection, as_of=as_of, since=started - timedelta(microseconds=1), until=as_of)


def _current_visual_detail(connection, current: Observation | None, *, as_of: datetime,
                           details: tuple[ActivityDetail, ...]) -> ActivityDetail | None:
    if current is None or current.visual_capture_id is None:
        return None
    capture_id = current.visual_capture_id
    detail = next((item for item in details if item.capture_id == capture_id), None)
    if detail is not None:
        return detail
    # A continuously owned scene can predate the requested history range.
    row = connection.execute("SELECT captured_at FROM screen_observations WHERE capture_id=?", (capture_id,)).fetchone()
    captured_at = _known_time(row[0]) if row is not None else None
    if captured_at is None or captured_at > as_of:
        return None
    capture = _activity_details(connection, as_of=as_of, since=captured_at - timedelta(microseconds=1), until=captured_at)
    return next((item for item in capture if item.capture_id == capture_id), None)


def _capture_health(connection, as_of: datetime) -> dict | None:
    if not _columns(connection, "observation_capture_health"):
        return None
    row = connection.execute("""
        SELECT * FROM observation_capture_health WHERE singleton = 1 AND sampled_at <= ?
    """, (_timestamp(as_of),)).fetchone()
    if row is None or row["status"] not in CAPTURE_HEALTH_STATUSES:
        return None
    health = {"status": row["status"], "observed_at": row["sampled_at"]}
    reason = _row_value(row, "reason")
    if reason in CAPTURE_HEALTH_REASONS:
        health["reason"] = reason
    for key in CAPTURE_HEALTH_TIMES:
        stamp = _known_time(_row_value(row, key))
        if stamp is not None and stamp <= as_of:
            health[key] = stamp.isoformat()
    return health


class ObservationContextReader:
    """Read a transactionally consistent context without invoking either model."""

    def __init__(self, path: Path | str, *, boot_id: str | None = None):
        self.path = Path(path).resolve()
        self._boot_id = boot_id
        self._clock_guard = Lock()
        self._highest_cursor = 0
        self._rejected_cursor: int | None = None
        self._invalidated_cursor: int | None = None
        self._latest_read: tuple[tuple[str, int], datetime, float] | None = None

    @contextmanager
    def _snapshot(self, *, realtime: bool = False, busy_timeout_s: float = 0):
        try:
            connection = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True,
                                         timeout=busy_timeout_s if realtime else 5)
        except sqlite3.OperationalError:
            if self.path.exists():
                raise
            yield None
            return
        with closing(connection):
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN")
            yield connection

    @staticmethod
    def _tables(connection: sqlite3.Connection | None) -> tuple[bool, bool]:
        columns = _columns(connection, "effective_observations")
        return bool(columns), "published_at" in columns and "invalidated_at" in columns

    @staticmethod
    def _latest(connection: sqlite3.Connection, stamp: str, managed: bool) -> sqlite3.Row | None:
        if managed:
            return connection.execute("""
                SELECT * FROM effective_observations
                WHERE published_at <= ? AND observed_at <= ?
                ORDER BY published_at DESC, observation_id DESC LIMIT 1
            """, (stamp, stamp)).fetchone()
        return connection.execute("""
            SELECT * FROM effective_observations WHERE observed_at <= ?
            ORDER BY observed_at DESC, observation_id DESC LIMIT 1
        """, (stamp,)).fetchone()

    def read_current(self, as_of: datetime) -> tuple[Observation | None, CurrentStatus]:
        """Reconstruct the current row at a historical wall timestamp."""
        stamp = _timestamp(as_of)
        with self._snapshot() as connection:
            exists, managed = self._tables(connection)
            row = self._latest(connection, stamp, managed) if exists else None
            return _current(row, as_of)

    @staticmethod
    def _history_rows(connection, stamp: str, since: datetime, until: datetime,
                      exists: bool, managed: bool) -> list[sqlite3.Row]:
        if managed:
            return connection.execute("""
                SELECT * FROM effective_observations
                WHERE observed_at > ? AND observed_at <= ? AND published_at <= ?
                ORDER BY observed_at, observation_id
            """, (_timestamp(since), _timestamp(until), stamp)).fetchall()
        if not exists:
            return []
        # Legacy ISO timestamps can omit fractional seconds. Apply
        # the exact exclusive lower bound after decoding the rows.
        legacy_rows = connection.execute("""
            SELECT * FROM effective_observations WHERE observed_at >= ? AND observed_at <= ?
        """, (since.replace(microsecond=0).isoformat(), _timestamp(until))).fetchall()
        return sorted(
            (row for row in legacy_rows if datetime.fromisoformat(row["observed_at"]) > since),
            key=lambda row: (datetime.fromisoformat(row["observed_at"]), row["observation_id"]),
        )

    @staticmethod
    def _history_range(as_of, history_start, history_end):
        until = history_end if history_end is not None else as_of
        since = history_start if history_start is not None else as_of - _HOUR
        _timestamp(since)
        _timestamp(until)
        if not as_of - _HOUR <= since < until <= as_of:
            raise ValueError("Observation history range must be within the last hour")
        return since, until

    @staticmethod
    def _historical_signals(connection, as_of: datetime) -> CurrentContext:
        if not _columns(connection, "activities"):
            return CurrentContext()
        row = connection.execute("""
            SELECT * FROM activities WHERE started_at <= ? ORDER BY started_at DESC, activity_id DESC LIMIT 1
        """, (_timestamp(as_of),)).fetchone()
        if row is None:
            return CurrentContext()
        sampled = _known_time(row["system_sampled_at"])
        started = _known_time(row["started_at"])
        if started is None:
            return CurrentContext()
        lock = row["screen_locked"]
        if sampled is None or not as_of - _GAP < sampled <= as_of:
            ended = _known_time(row["ended_at"])
            if not (ended is not None and started <= as_of <= ended or as_of - _GAP < started <= as_of):
                return CurrentContext()
            return CurrentContext(started, row["app_name"], None if lock is None else bool(lock), activity_id=row["activity_id"],
                                  domain=row["domain"])
        return CurrentContext(sampled, row["app_name"], None if lock is None else bool(lock), row["idle_s"],
                              row["activity_id"], row["domain"])

    def read_observation_context(self, as_of: datetime, *, history_start: datetime | None = None,
                                 history_end: datetime | None = None,
                                 policy_generation: int | None = None) -> ObservationContext:
        stamp = _timestamp(as_of)
        as_of = as_of.astimezone(UTC)
        since, until = self._history_range(as_of, history_start, history_end)
        with self._snapshot() as connection:
            exists, managed = self._tables(connection)
            latest = self._latest(connection, stamp, managed) if exists else None
            rows = self._history_rows(connection, stamp, since, until, exists, managed)
            current, status = _current(latest, as_of)
            signals = self._historical_signals(connection, as_of)
            activities, timeline, names = _read_activity_history(connection, as_of, since, until, policy_generation)
            recent = _recent_activity_details(connection, as_of=as_of, since=since, until=until, details=activities)
            health = _capture_health(connection, as_of)
            visual = _current_visual_detail(connection, current, as_of=as_of, details=recent or activities)
        current_id = latest["observation_id"] if current is not None else None
        return ObservationContext(as_of, current, status, _history(rows, current_id), signals, activities,
                                  health, since, until, recent, visual, activity_timeline=timeline, document_names=names)

    def read_privacy_marker(self) -> tuple[str | None, int, bool | None]:
        """Read the producer's lock interval without depending on a current estimator result."""
        with self._snapshot(realtime=True, busy_timeout_s=0.1) as connection:
            if "screen_locked" not in _columns(connection, "realtime_observation_head"):
                return None, 0, None
            head = connection.execute("SELECT * FROM realtime_observation_head WHERE singleton = 1").fetchone()
            if head is None or head["boot_id"] != (self._boot_id or system_boot_id()):
                return None, 0, None
            status = head["screen_locked"]
        return head["generation"], _row_value(head, "lock_epoch") or 0, bool(status) if status in (0, 1) else None

    def _live_signals(self, connection, at: datetime, mono: float, policy_generation: int | None) -> CurrentContext:
        if "system_sampled_at" not in _columns(connection, "realtime_observation_head"):
            return CurrentContext()
        head = connection.execute("SELECT * FROM realtime_observation_head WHERE singleton = 1").fetchone()
        if head is None or head["boot_id"] != (self._boot_id or system_boot_id()):
            return CurrentContext()
        locked = head["screen_locked"]
        sampled = _known_time(head["sampled_at"])
        sampled_mono, deadline = head["sampled_monotonic_s"], head["sample_deadline_s"]
        if (head["policy_generation"] != policy_generation or sampled is None or sampled > at or sampled_mono is None
                or deadline is None or not sampled_mono <= mono <= deadline
                or not clocks_agree(at, mono, sampled, sampled_mono)):
            return CurrentContext(screen_locked=True if locked == 1 else None)
        system_at = _known_time(head["system_sampled_at"])
        input_fresh = system_at is not None and 0 <= (at - system_at).total_seconds() <= deadline - sampled_mono
        idle = head["idle_s"] if input_fresh else None
        locked = locked if input_fresh or locked == 1 else None
        domain = None
        if head["activity_id"] is not None and _columns(connection, "activities"):
            activity = connection.execute("SELECT domain FROM activities WHERE activity_id = ?",
                                          (head["activity_id"],)).fetchone()
            domain = activity[0] if activity is not None else None
        return CurrentContext(sampled, head["app_name"], None if locked is None else bool(locked), idle,
                              head["activity_id"], domain)

    def _live_head(
        self, connection, at: datetime, monotonic_s: float, *, policy_generation: int | None = None,
        visible_at: datetime | None = None,
    ) -> RealtimeHead:
        exists, managed = self._tables(connection)
        if not exists:
            return RealtimeHead(None, "no_data")
        has_head = managed and connection.execute("""
            SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'realtime_observation_head'
        """).fetchone()
        head = connection.execute("SELECT * FROM realtime_observation_head WHERE singleton = 1").fetchone() if has_head else None
        if head is None:
            any_rows = connection.execute("SELECT 1 FROM effective_observations LIMIT 1").fetchone()
            return RealtimeHead(None, "context_changed" if any_rows else "no_data")
        generation, cursor = head["generation"], head["publication_cursor"]
        if cursor is None:
            return RealtimeHead(None, "no_data", producer_generation=generation)
        row = connection.execute("SELECT * FROM effective_observations WHERE observation_id = ?", (cursor,)).fetchone()
        changed = RealtimeHead(None, "context_changed", cursor, generation)
        invalidated = replace(changed, scene_invalidated=True)
        head_policy = head["policy_generation"] if "policy_generation" in head.keys() else None
        if head_policy != policy_generation:
            return invalidated
        required = ("sampled_at", "sampled_monotonic_s", "sample_deadline_s", "published_monotonic_s")
        scene_scoped = row is not None and _row_value(row, "scene_scoped") == 1
        if not scene_scoped:
            required += ("valid_until_monotonic_s",)
        trusted_boot = self._boot_id or system_boot_id()
        with self._clock_guard:
            # An older read transaction may resume after a different thread
            # has already observed a later publication or its invalidation.
            if cursor < self._highest_cursor:
                return changed
            self._highest_cursor = cursor
            if (self._invalidated_cursor == cursor or row is not None and row["invalidated_at"] is not None
                    or trusted_boot and head["boot_id"] and trusted_boot != head["boot_id"]):
                self._invalidated_cursor = cursor
                return invalidated
            if (self._rejected_cursor == cursor or row is None or not trusted_boot or not head["boot_id"]
                    or any(head[field] is None for field in required)):
                self._rejected_cursor = cursor
                return changed
            published_s, sampled_s = head["published_monotonic_s"], head["sampled_monotonic_s"]
            if not math.isfinite(monotonic_s) or monotonic_s < max(published_s, sampled_s):
                # A writer may have committed after the caller read its clock.
                return changed
            published = datetime.fromisoformat(row["published_at"])
            sampled = datetime.fromisoformat(head["sampled_at"])
            if visible_at is not None and (published > visible_at or (not scene_scoped and sampled > visible_at)):
                return changed
            token = generation, cursor
            previous = self._latest_read
            rollback = previous is not None and previous[0] == token and monotonic_s >= previous[2] and at < previous[1]
            wall_lead = (max(published, sampled) - at).total_seconds()
            if not rollback and 0 < wall_lead <= CLOCK_TOLERANCE_S:
                # The wall and monotonic reads can straddle a concurrent sample.
                return changed
            # The writer checks continuity between native samples. A scene can
            # outlive ordinary wall clock slew measured from its publication.
            if (rollback or published > at or not clocks_agree(at, monotonic_s, sampled, sampled_s)
                    or (not scene_scoped and not clocks_agree(at, monotonic_s, published, published_s))):
                if scene_scoped:
                    self._invalidated_cursor = cursor
                    return invalidated
                self._rejected_cursor = cursor
                return changed
            observation = _decode(row)
            if observation.valid_until is not None and (
                observation.valid_until <= at or monotonic_s >= head["valid_until_monotonic_s"]
            ):
                return RealtimeHead(None, "expired", cursor, generation)
            if monotonic_s > head["sample_deadline_s"]:
                self._invalidated_cursor = cursor
                return invalidated
            if previous is None or previous[0] != token or monotonic_s >= previous[2]:
                self._latest_read = token, at, monotonic_s
        return RealtimeHead(observation, "fresh", cursor, generation, _row_value(row, "foreground_key"))

    def prior_wait_evidence(self, cursor, generation):
        """Read the local state paired with a decision when a new publication won the race."""
        if not cursor or generation is None:
            return None
        with self._snapshot(realtime=True) as db:
            if db is None or not _columns(db, "realtime_observation_head"):
                return None
            head = db.execute("SELECT generation, publication_cursor FROM realtime_observation_head").fetchone()
            if (head is None or head["generation"] != generation or head["publication_cursor"] is None
                    or head["publication_cursor"] <= cursor):
                return None
            row = db.execute("SELECT * FROM effective_observations WHERE observation_id=?", (cursor,)).fetchone()
            if row is None or _row_value(row, "producer_generation") not in (None, generation):
                return None
            locked = _row_value(row, "screen_locked")
            return {
                "activity_state": normalize_observation_state(row["state"]),
                "activity_context": [row["activity_kind"], _row_value(row, "foreground_key")],
                "lock_state": bool(locked) if locked in (0, 1) else None,
            }

    def same_published_state(self, first, last, *, revision, state, generation):
        """Check the entire publication interval, including away-and-back transitions."""
        with self._snapshot(realtime=True) as db:
            if db is None or first is None or last is None or first >= last:
                return False
            head = db.execute("SELECT generation, publication_cursor FROM realtime_observation_head").fetchone()
            if not head or tuple(head) != (generation, last):
                return False
            count, different, original = db.execute(f"""
                SELECT count(*), sum({_SQL_STATE} != ?), max(CASE WHEN observation_id=? THEN context_revision END)
                FROM effective_observations WHERE observation_id BETWEEN ? AND ?
                """, (normalize_observation_state(state), first, first, last)).fetchone()
            return count == last - first + 1 and not different and original == revision

    def presentation_context_changed(self, first, last, *, revision, generation, now,
                                     allow_same_work_transition=False):
        """Read only local activity facts that could invalidate a queued presentation."""
        with self._snapshot(realtime=True) as db:
            if db is None:
                return False
            head = db.execute("SELECT * FROM realtime_observation_head WHERE singleton=1").fetchone()
            if head is None:
                return False
            original = db.execute("SELECT * FROM effective_observations WHERE observation_id=?", (first,)).fetchone()
            if original is None or (revision is not None and revision != original["context_revision"]):
                return False
            state = normalize_observation_state(original["state"])
            activity_id = _row_value(original, "activity_id")
            foreground = _row_value(original, "foreground_key")
            bound_work = (allow_same_work_transition and revision is not None and activity_id is not None
                          and foreground and _row_value(original, "screen_locked") == 0
                          and _row_value(original, "scene_scoped") == 1
                          and _row_value(original, "producer_generation") == generation
                          and original["activity_kind"] == "work" and state in {"using", "available"})
            if bound_work:
                # Check every publication, including detours between model/GUI reads.
                # A new publication may have committed since the caller sampled the head.
                latest = head["publication_cursor"]
                if (head["generation"] != generation or latest is None or latest < last
                        or head["activity_id"] != activity_id or _row_value(head, "screen_locked") != 0):
                    return True
                count = db.execute(f"""SELECT count(*) FROM effective_observations
                    WHERE observation_id BETWEEN ? AND ? AND producer_generation=? AND activity_id=?
                    AND foreground_key=? AND screen_locked=0 AND scene_scoped=1 AND invalidated_at IS NULL
                    AND activity_kind='work' AND {_SQL_STATE} IN ('using','available','unknown')""",
                    (first, latest, generation, activity_id, foreground)).fetchone()[0]
                if count != latest - first + 1:
                    return True
            else:
                if (head["generation"], head["publication_cursor"]) != (generation, last) or first >= last:
                    return False
                if _row_value(original, "scene_scoped") == 1 and db.execute("""
                    SELECT 1 FROM effective_observations WHERE observation_id>=? AND observation_id<?
                    AND scene_scoped=1 AND producer_generation=? AND invalidated_at IS NOT NULL LIMIT 1
                """, (first, last, generation)).fetchone() is not None:
                    return True
                if db.execute(f"""SELECT 1 FROM effective_observations
                    WHERE observation_id>? AND observation_id<=? AND {_SQL_STATE}<>?
                    AND (state='away' OR (?<>'unknown' AND state<>'unknown')) LIMIT 1""",
                    (first, last, state, state)).fetchone() is not None:
                    return True
            activity_id = head["activity_id"]
            if activity_id is None or not _columns(db, "screen_observations"):
                return False
            original_at = datetime.fromisoformat(original["observed_at"])
            if not original_at <= now:
                return False
            since = original_at if bound_work else max(original_at, now - _GAP)
            meeting = db.execute("""SELECT screen_kind FROM screen_observations
                WHERE activity_id=? AND captured_at>? AND captured_at<=? AND processed_at<=?
                AND status='ready' AND realtime_eligible=1 AND (NOT ? OR screen_kind='meeting')
                ORDER BY captured_at DESC LIMIT 1""",
                (activity_id, _timestamp(since), _timestamp(now), _timestamp(now), bool(bound_work))).fetchone()
            if meeting is None or meeting[0] != "meeting":
                return False
            # A meeting already visible to the model is part of its decision.
            previous = db.execute("""SELECT screen_kind FROM screen_observations
                WHERE captured_at>? AND captured_at<=? AND processed_at<=?
                AND status='ready' AND realtime_eligible=1 AND (NOT ? OR activity_id=?)
                ORDER BY captured_at DESC LIMIT 1""",
                (_timestamp(original_at - _GAP), _timestamp(original_at), _timestamp(original_at),
                 bool(bound_work), activity_id)).fetchone()
            return previous is None or previous[0] != "meeting"

    def read_realtime_head(
        self, as_of: datetime | None = None, *, monotonic_s: float | None = None,
        policy_generation: int | None = None,
    ) -> RealtimeHead:
        """Validate the latest committed head against paired realtime clocks."""
        at = as_of if as_of is not None else datetime.now(UTC)
        _timestamp(at)
        mono = monotonic_s if monotonic_s is not None else time.monotonic()
        with self._snapshot(realtime=True) as connection:
            return self._live_head(connection, at, mono, policy_generation=policy_generation)

    def read_realtime_bridge(
        self, as_of: datetime, *, monotonic_s: float, policy_generation: int | None = None,
    ) -> RealtimeBridge:
        """Read the live head and a replayable watermark of intervening departures."""
        _timestamp(as_of)
        with self._snapshot(realtime=True) as connection:
            head = self._live_head(connection, as_of, monotonic_s, policy_generation=policy_generation)
            if connection is None or not connection.execute("""
                SELECT 1 FROM sqlite_master WHERE name='realtime_observation_departure' AND type='table'
            """).fetchone():
                return RealtimeBridge(head)
            departure = connection.execute("""
                SELECT serial, through_cursor, reason, boot_id, policy_generation
                FROM realtime_observation_departure WHERE singleton = 1
            """).fetchone()
            if (departure is None or departure["boot_id"] != (self._boot_id or system_boot_id())
                    or departure["policy_generation"] != policy_generation):
                return RealtimeBridge(head)
            return RealtimeBridge(
                head, departure["serial"], departure["through_cursor"], normalize_observation_state(departure["reason"]),
            )

    def read_realtime_current(
        self, as_of: datetime | None = None, *, monotonic_s: float | None = None,
        policy_generation: int | None = None,
    ) -> tuple[Observation | None, CurrentStatus]:
        head = self.read_realtime_head(as_of, monotonic_s=monotonic_s, policy_generation=policy_generation)
        return head.current, head.current_status

    def read_realtime_context(
        self, as_of: datetime | None = None, *, monotonic_s: float | None = None,
        policy_generation: int | None = None, include_current: bool = True, busy_timeout_s: float = 0,
        history_start: datetime | None = None, history_end: datetime | None = None,
        current_at: datetime | None = None,
    ) -> ObservationContext:
        """Read the validated live head and wall-time history in one transaction."""
        at = as_of if as_of is not None else datetime.now(UTC)
        stamp = _timestamp(at)
        at = at.astimezone(UTC)
        mono = monotonic_s if monotonic_s is not None else time.monotonic()
        live_at = current_at if current_at is not None else at
        since, until = self._history_range(at, history_start, history_end)
        with self._snapshot(realtime=True, busy_timeout_s=busy_timeout_s) as connection:
            head = (self._live_head(connection, live_at, mono, policy_generation=policy_generation, visible_at=at)
                    if include_current else RealtimeHead(None, "context_changed"))
            exists, managed = self._tables(connection)
            rows = self._history_rows(connection, stamp, since, until, exists, managed)
            signals = self._live_signals(connection, live_at, mono, policy_generation) if include_current else CurrentContext()
            if signals.observed_at is not None and signals.observed_at > at:
                signals = CurrentContext(screen_locked=True if signals.screen_locked else None)
            activities, timeline, names = _read_activity_history(connection, at, since, until, policy_generation)
            recent = _recent_activity_details(connection, as_of=at, since=since, until=until, details=activities)
            health = _capture_health(connection, at)
            visual = _current_visual_detail(connection, head.current, as_of=at, details=recent or activities)
        current_id = head.publication_cursor if head.current is not None else None
        return ObservationContext(at, head.current, head.current_status, _history(rows, current_id), signals,
                                  activities, health, since, until, recent, visual, activity_timeline=timeline,
                                  realtime_confirmed=signals.observed_at is not None and signals.screen_locked is False,
                                  document_names=names)
