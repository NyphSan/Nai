"""Stable narrow entry point for acquired-self persistence and projection.

The single rollout gate lives in companion_growth_store. This module deliberately
does not mirror the gate value, so callers cannot observe two conflicting flags.
"""
from __future__ import annotations

from typing import Any

import companion_growth_store as _growth


GrowthStoreError = _growth.GrowthStoreError


def self_growth_released() -> bool:
    """Read the one authoritative acquired-self rollout flag."""
    return _growth.SELF_GROWTH_RELEASED


def persist_acquired_self(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Delegate to the transactional implementation in the existing growth store."""
    return _growth.persist_acquired_self(*args, **kwargs)


def read_acquired_self(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Delegate to the read-only bounded projection in the existing growth store."""
    return _growth.read_acquired_self(*args, **kwargs)


__all__ = ["GrowthStoreError", "persist_acquired_self", "read_acquired_self", "self_growth_released"]
