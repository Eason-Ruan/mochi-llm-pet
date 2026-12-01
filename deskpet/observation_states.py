"""Canonical desktop-usage states shared by Observation and its consumers."""

from typing import Literal, get_args


ObservationState = Literal["using", "available", "away", "unknown"]
OBSERVATION_STATES = get_args(ObservationState)


def normalize_observation_state(value):
    """Read the former persisted name as its current equivalent."""
    return "using" if value == "working" else value
