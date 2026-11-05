"""The lab has no task ledger (no database); the bridge only reads it when root.pool is set."""

from __future__ import annotations

from typing import Any


def get(pool: Any, task_id: str) -> dict | None:
    return None


def list_for(pool: Any, **_: Any) -> list[dict]:
    return []


def finish(pool: Any, task_id: str, **_: Any) -> None:
    return None
