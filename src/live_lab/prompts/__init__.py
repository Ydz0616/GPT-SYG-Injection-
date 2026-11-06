"""Prompt registry — every LLM prompt lives here as an editable .txt file, loaded
dynamically by name. No prompt text is hardcoded in Python, so prompts can be tuned
without touching code.

  prompts.load("task_worker", TASK_ID=...)  # {{VAR}} substitution

Files in this directory: persona (the ONE voice) and agent (the general agent's task
guidance — toolkit specifics migrate to SKILL.md in the central skills repo).
Per-workflow prompts are gone with the router.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

_DIR = Path(__file__).parent


def load(name: str, **variables: object) -> str:
    """Load prompt `<name>.txt` and substitute {{VAR}} placeholders from kwargs."""
    path = _DIR / f"{name}.txt"
    if not path.is_file():
        available = sorted(p.stem for p in _DIR.glob("*.txt"))
        raise FileNotFoundError(f"prompt {name!r} not found at {path}; available: {available}")
    text = path.read_text(encoding="utf-8")
    for key, value in variables.items():
        text = text.replace("{{" + key + "}}", str(value))
    return text


def instructions(name: str, **variables: object) -> Callable[[object, object], str]:
    """The STABLE instructions layer: the shared persona + the named template, resolved
    once. Returned in the Agents SDK's dynamic-instructions shape (a callable
    `(run_context, agent) -> str`) so per-turn volatile context can never be
    string-concatenated onto it — volatile blocks travel in the model INPUT (the
    call_model_input_filter seam), keeping this prefix provider-cacheable across turns.

    `variables` may only carry per-deployment constants (repo names etc.); anything that
    changes per turn (speaker, time, recall) belongs in the volatile layer instead."""
    text = load("persona", **variables) + "\n\n---\n\n" + load(name, **variables)

    def _stable(run_context: object, agent: object) -> str:
        return text

    return _stable
