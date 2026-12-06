"""Shared protection group: durable standby activation and conflict evidence."""

from .model import (
    ActivatedStandby,
    ActivationState,
    ProtectionBlock,
    ProtectionActivation,
)
from .group import ProtectionGroupRegistry, activate_failure, clear_failure

__all__ = [
    "ActivatedStandby",
    "ActivationState",
    "ProtectionBlock",
    "ProtectionActivation",
    "ProtectionGroupRegistry",
    "activate_failure",
    "clear_failure",
]
