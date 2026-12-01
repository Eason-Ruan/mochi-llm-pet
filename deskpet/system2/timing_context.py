"""Bind an explicit chat reminder condition to the verified model that received it."""

from hashlib import sha256


VAGUE_DELAY = "一会儿"
REMINDER_TIMES = ("remind_after", "target_at", "remind_by")


def verified_route_binding(snapshot):
    if snapshot is not None and snapshot.route is not None and snapshot.verified:
        return snapshot.route_generation, snapshot.consent_generation
    return None


def condition_digest(text: str) -> str:
    return sha256(text.encode()).hexdigest()
