"""Per-task budget: limits from the task and the environment, usage on the result, follow-ups."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from mossy.channels.http.app import create_app
from mossy.runtime.budget import task_budget, task_usage_limits
from mossy.runtime.core import Runtime
from mossy.runtime.deps import RuntimeDeps
from mossy.runtime.models import Priority, Task, TaskStatus

_ENV = (
    "PLATFORMER_TASK_REQUEST_LIMIT",
    "PLATFORMER_TASK_TOOL_CALLS_LIMIT",
    "PLATFORMER_TASK_TOKEN_LIMIT",
)


@pytest.fixture(autouse=True)
def _no_budget_env(monkeypatch):
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)


def _task(budget=None, **context) -> Task:
    if budget is not None:
        context["budget"] = budget
    return Task(id="t", goal="anything", priority=int(Priority.BACKGROUND), context=context)


def _execute(task: Task, respond) -> None:
    """Run ``task`` through the real ``execute`` with a scripted model and one tool."""
    agent = Agent(FunctionModel(respond), deps_type=RuntimeDeps)

    @agent.tool_plain
    def look() -> str:
        return "seen"

    async def scenario() -> None:
        with patch.object(Runtime, "worker", new=property(lambda self: agent)), patch.object(
            Runtime, "shared_capabilities", lambda self, **options: []
        ):
            await Runtime(enable_duties=False).execute(task)

    asyncio.run(scenario())


def _always_calls_the_tool(messages, info) -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart(tool_name="look", args={}, tool_call_id="1")])


def _answers_at_once(messages, info) -> ModelResponse:
    return ModelResponse(parts=[TextPart(content="done")])


def test_no_budget_leaves_the_run_without_limits_of_ours() -> None:
    assert task_budget(_task()) == {}
    assert task_usage_limits(_task()) is None


def test_task_fields_override_environment_defaults(monkeypatch) -> None:
    monkeypatch.setenv("PLATFORMER_TASK_REQUEST_LIMIT", "30")
    monkeypatch.setenv("PLATFORMER_TASK_TOKEN_LIMIT", "100000")
    task = _task({"requests": 5, "tool_calls": 8})
    assert task_budget(task) == {"requests": 5, "tool_calls": 8, "total_tokens": 100000}
    limits = task_usage_limits(task)
    assert (limits.request_limit, limits.tool_calls_limit, limits.total_tokens_limit) == (
        5,
        8,
        100000,
    )


def test_a_token_only_budget_keeps_the_default_request_limit() -> None:
    limits = task_usage_limits(_task({"total_tokens": 1000}))
    assert limits.total_tokens_limit == 1000
    assert limits.request_limit == 50


@pytest.mark.parametrize("bad", [0, -3, "many", True, 2.5, None])
def test_an_invalid_field_falls_back_to_the_environment(monkeypatch, bad) -> None:
    monkeypatch.setenv("PLATFORMER_TASK_REQUEST_LIMIT", "7")
    assert task_budget(_task({"requests": bad, "dollars": 3})) == {"requests": 7}


def test_a_budget_that_is_not_an_object_is_ignored() -> None:
    assert task_budget(_task("lots")) == {}


def test_an_invalid_environment_default_is_ignored(monkeypatch) -> None:
    monkeypatch.setenv("PLATFORMER_TASK_REQUEST_LIMIT", "plenty")
    assert task_usage_limits(_task()) is None


def test_a_task_over_its_budget_fails_and_says_why() -> None:
    task = _task({"requests": 2})
    _execute(task, _always_calls_the_tool)
    assert task.status == TaskStatus.FAILED
    assert task.result["budget_exceeded"] is True
    assert "request_limit" in task.error


def test_the_environment_default_stops_a_task_without_a_budget(monkeypatch) -> None:
    monkeypatch.setenv("PLATFORMER_TASK_TOOL_CALLS_LIMIT", "1")
    task = _task()
    _execute(task, _always_calls_the_tool)
    assert task.status == TaskStatus.FAILED
    assert task.result["budget_exceeded"] is True


def test_a_finished_task_reports_what_it_spent() -> None:
    task = _task({"requests": 2})
    _execute(task, _answers_at_once)
    assert task.status == TaskStatus.DONE, task.error
    assert "budget_exceeded" not in task.result
    usage = task.result["usage"]
    assert usage["requests"] == 1
    assert usage["tool_calls"] == 0
    assert usage["total_tokens"] == usage["input_tokens"] + usage["output_tokens"]


def test_a_follow_up_inherits_the_parents_budget_not_the_models(monkeypatch) -> None:
    monkeypatch.delenv("PLATFORMER_DISABLE_AUTONOMOUS", raising=False)

    async def scenario(parent: Task) -> Task:
        runtime = Runtime(enable_duties=False)
        parent.status = TaskStatus.DONE
        parent.result = {
            "follow_up_goal": "next step",
            "follow_up_context": {"budget": {"requests": 9999}, "note": "kept"},
        }
        await runtime.think_next(parent)
        (child,) = runtime.tasks.values()
        return child

    child = asyncio.run(scenario(_task({"requests": 3})))
    assert child.context == {"budget": {"requests": 3}, "note": "kept"}

    child = asyncio.run(scenario(_task()))
    assert child.context == {"note": "kept"}


def test_http_run_carries_the_budget_into_the_task(monkeypatch) -> None:
    monkeypatch.delenv("MOSSY_API_KEY", raising=False)
    monkeypatch.delenv("HTTP_API_KEY", raising=False)
    runtime = Runtime(enable_duties=False)
    app = create_app(
        runtime,
        enable_agui=False,
        enable_aui=False,
        enable_mcp=False,
        enable_a2a=False,
        enable_teams=False,
    )
    client = TestClient(app)
    with_budget = client.post("/run", json={"payload": "dig", "budget": {"requests": 4}}).json()
    without = client.post("/run", json={"payload": "dig"}).json()
    assert runtime.tasks[with_budget["task_id"]].context["budget"] == {"requests": 4}
    assert "budget" not in runtime.tasks[without["task_id"]].context
