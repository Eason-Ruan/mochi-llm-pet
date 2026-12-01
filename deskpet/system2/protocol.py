"""Messages shared by the System 2 host, model engine, and desktop."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from sqlite3 import Connection
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from deskpet.observation_v2.routes import CloudRouteSnapshot

    from .prompt import PromptSelection


@dataclass(frozen=True, slots=True)
class TurnRequest:
    admission_id: str
    step_id: str
    system_prompt: str
    input_json: str
    user_scope: str
    prompt_version: str
    source: str
    allowed_tools: tuple[str, ...] | None = None
    expires_at: datetime | None = None
    observation_generation: int | None = None
    observation_privacy_marker: tuple[str | None, int, bool | None] | None = None
    observation_document_query: bool = False
    prompt_selection: PromptSelection | None = None
    is_scope_current: Callable[[], bool] | None = field(default=None, repr=False, compare=False)
    model_route: CloudRouteSnapshot | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class EngineReply:
    text: str
    answer_id: str | None = None
    session_id: str | None = None
    metadata: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class ToolAuthority:
    admission_id: str
    step_id: str
    call_id: str
    intent_generation: int
    user_scope: str
    origin: str
    trigger_id: str
    created_at: datetime
    expires_at: datetime
    subject_refs: tuple[str, ...] = ()
    context_revision: int | None = None
    observation_cursor: int | None = None
    observation_generation: str | None = None
    observation_valid_until: datetime | None = None
    opportunity_id: str | None = None
    proposal_id: str | None = None
    expected_versions: dict[str, int] = field(default_factory=dict)
    check_model_policy: Callable[[Connection], None] | None = field(default=None, repr=False, compare=False)
    timing_context_binding: tuple[str, int, int] | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class UiEvent:
    sequence: int
    kind: str
    answer_id: str
    reply_to_message_id: str
    payload: dict[str, Any]
