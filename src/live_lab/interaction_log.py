"""What the model was told, journaled per call. HL writes it to Postgres; the lab keeps it
in memory and, with LIVE_LAB_JOURNAL_DIR set, appends it to one JSONL file per call."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_SECRET = re.compile(
    r"\b(?:sk|pk|rk)[-_][A-Za-z0-9_-]{8,}|\b(?:ghp_|github_pat_|xox[baprs]-)[A-Za-z0-9_-]{12,}",
    re.IGNORECASE,
)
_SECRET_FIELD = re.compile(
    r"(?:^|[_-])(?:secret|password|token|authorization|api[_-]?key|private[_-]?key)"
    r"(?:$|[_-])", re.IGNORECASE,
)
_ENTRIES: dict[str, list[dict[str, Any]]] = {}


def safe_interaction_content(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: ("[key]" if _SECRET_FIELD.search(str(k))
                    else safe_interaction_content(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [safe_interaction_content(v) for v in value]
    if isinstance(value, str):
        return _SECRET.sub("[key]", value)
    return value


@dataclass(frozen=True)
class InteractionJournal:
    pool: Any
    scope_id: str
    person_id: str
    _dir: str = field(default_factory=lambda: os.environ.get("LIVE_LAB_JOURNAL_DIR", ""))

    def append(self, kind: str, payload: dict, *, event_id: str = "") -> int:
        content = json.dumps(safe_interaction_content(payload), ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False)
        digest = hashlib.sha256(content.encode()).hexdigest()
        event_id = event_id or uuid.uuid4().hex
        entries = _ENTRIES.setdefault(self.scope_id, [])
        for entry in entries:
            if entry["event_id"] == event_id:
                if (entry["person_id"], entry["kind"], entry["content_hash"]) != (
                        self.person_id, kind, digest):
                    raise ValueError("interaction_event_collision")
                return entry["id"]
        entry = {"id": len(entries) + 1, "event_id": event_id, "person_id": self.person_id,
                 "kind": kind, "payload": json.loads(content), "content_hash": digest,
                 "created": time.time()}
        entries.append(entry)
        if self._dir:
            path = Path(self._dir) / (re.sub(r"[^A-Za-z0-9_.-]", "_", self.scope_id) + ".jsonl")
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry["id"]

    def entries(self, *, kind: str | None = None) -> list[dict[str, Any]]:
        return [dict(e) for e in _ENTRIES.get(self.scope_id, [])
                if kind is None or e["kind"] == kind and e["person_id"] == self.person_id]
