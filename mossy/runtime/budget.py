"""Per-task budget: how many model requests, tool calls and tokens one queued task may spend.

A task carries its budget in ``task.context["budget"]``::

    {"requests": 20, "tool_calls": 40, "total_tokens": 200_000}

Every field is optional. A field the task leaves out takes the worker default from the
environment (``PLATFORMER_TASK_REQUEST_LIMIT``, ``PLATFORMER_TASK_TOOL_CALLS_LIMIT``,
``PLATFORMER_TASK_TOKEN_LIMIT``). With nothing set anywhere the run gets no limits of ours and
Pydantic AI's own default applies (50 requests).
"""

from __future__ import annotations

import logging
import os
from typing import Any

from pydantic_ai.usage import RunUsage, UsageLimits

from mossy.runtime.models import Task

logger = logging.getLogger(__name__)

BUDGET_CONTEXT_KEY = "budget"

# budget field -> (UsageLimits argument, environment default)
_FIELDS: dict[str, tuple[str, str]] = {
    "requests": ("request_limit", "PLATFORMER_TASK_REQUEST_LIMIT"),
    "tool_calls": ("tool_calls_limit", "PLATFORMER_TASK_TOOL_CALLS_LIMIT"),
    "total_tokens": ("total_tokens_limit", "PLATFORMER_TASK_TOKEN_LIMIT"),
}


def _positive_int(value: Any, where: str) -> int | None:
    """A whole number above zero, or None (with a warning) for anything else."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        logger.warning("budget: %s must be a whole number above zero, got %r", where, value)
        return None
    try:
        number = int(str(value).strip())
    except ValueError:
        logger.warning("budget: %s must be a whole number above zero, got %r", where, value)
        return None
    if number < 1:
        logger.warning("budget: %s must be a whole number above zero, got %r", where, value)
        return None
    return number


def task_budget(task: Task) -> dict[str, int]:
    """The budget in force for ``task``: its own fields, then the environment defaults."""
    raw = task.context.get(BUDGET_CONTEXT_KEY)
    if raw is not None and not isinstance(raw, dict):
        logger.warning("budget: task %s has a budget that is not an object; ignored", task.id)
        raw = None
    own = raw or {}
    for name in own:
        if name not in _FIELDS:
            logger.warning("budget: task %s has unknown budget field %r; ignored", task.id, name)
    budget: dict[str, int] = {}
    for name, (_, env_name) in _FIELDS.items():
        value = _positive_int(own.get(name), f"task {task.id} {name}")
        if value is None:
            value = _positive_int(os.getenv(env_name), env_name)
        if value is not None:
            budget[name] = value
    return budget


def task_usage_limits(task: Task) -> UsageLimits | None:
    """Limits for the task's agent run, or None when no budget applies."""
    budget = task_budget(task)
    if not budget:
        return None
    return UsageLimits(**{_FIELDS[name][0]: value for name, value in budget.items()})


def usage_summary(run: Any) -> dict[str, int]:
    """What a finished run spent, in the budget's own terms, for ``task.result["usage"]``."""
    usage = run.usage
    if not isinstance(usage, RunUsage):  # a method before Pydantic AI made it a property
        usage = usage()
    return {
        "requests": usage.requests,
        "tool_calls": usage.tool_calls,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "total_tokens": usage.total_tokens,
    }
