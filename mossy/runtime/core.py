"""Mossy runtime: inbox, queue, worker agent, and task lifecycle."""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import Collection
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic_ai import Agent
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai_skills import SkillsCapability

from mossy.capabilities.file_sharing import file_sharing_capability
from mossy.capabilities.filesystem import filesystem_capability
from mossy.capabilities.freshdesk import freshdesk_capability
from mossy.capabilities.hitl import chat_hitl_capability, hitl_capability
from mossy.capabilities.jira import jira_capability
from mossy.capabilities.mcp_client import mcp_capabilities
from mossy.capabilities.github import github_capabilities
from mossy.capabilities.personality import personality_capability
from mossy.capabilities.shell import shell_capability
from mossy.capabilities.skill_access import denied_skills
from mossy.capabilities.system_queue import system_queue_capability
from mossy.capabilities.worker_state import worker_state_capability
from mossy.capabilities.wrike import wrike_capability
from mossy.duties.base import EnqueueRequest
from mossy.hitl.flow import HitlFlow
from mossy.hitl.store import ApprovalRequest
from mossy.runtime.agent_run import run_agent_with_utc
from mossy.runtime.budget import BUDGET_CONTEXT_KEY, task_usage_limits, usage_summary
from mossy.runtime.deps import RuntimeDeps
from mossy.runtime.models import Envelope, Priority, Task, TaskStatus
from mossy.runtime.queue import TaskQueue
from mossy.skills.selection import ChannelSkillOptions, SkillSelection, skills_capability

logger = logging.getLogger(__name__)


def worker_excluded_skills() -> set[str]:
    """Skills the queued worker must not receive, from ``PLATFORMER_WORKER_EXCLUDE_SKILLS``.

    Comma-separated skill names; a capability gated on an excluded skill goes with it. Unset or
    empty excludes nothing. Chat surfaces build their own capability lists and are unaffected;
    this narrows only the queue worker, which runs with nobody reading along.
    """
    raw = os.getenv("PLATFORMER_WORKER_EXCLUDE_SKILLS", "")
    return {name.strip() for name in raw.split(",") if name.strip()}


def worker_concurrency() -> int:
    """How many work loops pop the queue at once (``PLATFORMER_WORKER_CONCURRENCY``, default 1).

    Above 1, tasks and duty ``evaluate()`` calls run side by side on the event loop, so skills and
    duties must not rely on running one at a time. Invalid values give 1; below 1 is clamped to 1.
    """
    try:
        return max(1, int(os.getenv("PLATFORMER_WORKER_CONCURRENCY", "1").strip()))
    except ValueError:
        return 1


def _task_caller_ids(task: Task) -> frozenset[str] | None:
    raw = task.context.get("caller_ids")
    return None if raw is None else frozenset(raw)


class Runtime:
    def __init__(
        self,
        skills_root: Path | None = None,
        external_skills_root: Path | None = None,
        enable_duties: bool | None = None,
    ) -> None:
        pkg_root = Path(__file__).resolve().parents[1]   # the `mossy` package
        repo_root = Path(__file__).resolve().parents[2]  # repo root (one above the package)
        self.repo_root = repo_root
        # Internal skills ship inside the package; external/user skills live at the
        # repo-root `skills/` folder and override internal ones by name (loaded last).
        self.skills_root = skills_root or (pkg_root / "skills")
        self.external_skills_root = external_skills_root or (repo_root / "skills")
        self.skills_roots = [self.skills_root, self.external_skills_root]
        self.queue = TaskQueue()
        self.inbox: asyncio.Queue[Envelope] = asyncio.Queue()
        self.tasks: dict[str, Task] = {}
        self._dedupe_keys: set[str] = set()
        # When ``tasks`` began. Nothing removes a task from it, so counts over it are since then.
        self.started_at = datetime.now(UTC)
        if enable_duties is None:
            enable_duties = not bool(os.getenv("PLATFORMER_DISABLE_DUTIES"))
        self.enable_duties = enable_duties
        self._live_inbox = asyncio.Event()
        self._live_work = asyncio.Event()
        self._live_duties = asyncio.Event()
        self._worker_model = os.getenv("PLATFORMER_SKILL_MODEL", "openai:gpt-5.4-mini")
        self._worker: Agent[RuntimeDeps, str] | None = None
        self._channel_capabilities: dict[tuple[str, frozenset[str]], list[Any]] = {}
        # Tasks waiting for a person's approval. They are on disk, not in ``tasks`` or the queue.
        self.hitl = HitlFlow(self)

    def skills_capability(
        self,
        *,
        allow_skills: SkillSelection = "all",
        exclude_skills: Collection[str] | None = None,
        direct_scripts: bool = False,
        max_script_results: int | None = None,
    ) -> SkillsCapability:
        return skills_capability(
            self.skills_roots,
            allow=allow_skills,
            exclude=exclude_skills,
            auto_reload=not direct_scripts,
            direct_scripts=direct_scripts,
            max_script_results=max_script_results,
        )

    def shared_capabilities(
        self,
        *,
        allow_skills: SkillSelection = "all",
        exclude_skills: Collection[str] | None = None,
        direct_scripts: bool = False,
        max_script_results: int | None = None,
    ) -> list[Any]:
        capabilities: list[Any] = [
            personality_capability(),
            self.skills_capability(
                allow_skills=allow_skills,
                exclude_skills=exclude_skills,
                direct_scripts=direct_scripts,
                max_script_results=max_script_results,
            ),
        ]
        if self._allows_skill_tools(
            "filesystem",
            allow_skills=allow_skills,
            exclude_skills=exclude_skills,
        ):
            capabilities.append(filesystem_capability(self.repo_root))
        if self._allows_skill_tools(
            "system-queue",
            allow_skills=allow_skills,
            exclude_skills=exclude_skills,
        ):
            capabilities.append(system_queue_capability(self))
        if self._allows_skill_tools(
            "freshdesk",
            allow_skills=allow_skills,
            exclude_skills=exclude_skills,
        ):
            fd = freshdesk_capability()
            if fd is not None:
                capabilities.append(fd)
        if self._allows_skill_tools(
            "jira",
            allow_skills=allow_skills,
            exclude_skills=exclude_skills,
        ):
            jira = jira_capability()
            if jira is not None:
                capabilities.append(jira)
        if self._allows_skill_tools(
            "wrike",
            allow_skills=allow_skills,
            exclude_skills=exclude_skills,
        ):
            # Read only — which describes this capability, not what the agent can do with Wrike:
            # the shell tool reaches it too. See mossy/capabilities/wrike.py.
            wrike = wrike_capability()
            if wrike is not None:
                capabilities.append(wrike)
        if self._allows_skill_tools(
            "github",
            allow_skills=allow_skills,
            exclude_skills=exclude_skills,
        ):
            capabilities.extend(github_capabilities())
        # External MCP servers (MOSSY_MCP_SERVERS), e.g. Myco: each gated on its skill (default mcp).
        for skill, capability in mcp_capabilities():
            if self._allows_skill_tools(skill, allow_skills=allow_skills, exclude_skills=exclude_skills):
                capabilities.append(capability)
        if self._allows_skill_tools(
            "file-sharing",
            allow_skills=allow_skills,
            exclude_skills=exclude_skills,
        ):
            capabilities.append(file_sharing_capability(self.repo_root))
        if self._allows_skill_tools(
            "shell",
            allow_skills=allow_skills,
            exclude_skills=exclude_skills,
        ):
            capabilities.append(shell_capability())
        return capabilities

    def channel_capabilities(
        self,
        channel: str,
        *,
        caller_ids: frozenset[str] = frozenset(),
        exclude_skills: Collection[str] | None = None,
    ) -> list[Any]:
        """Capabilities for one chat caller on a channel.

        Applies the channel's ``<CHANNEL>_*`` skill options and per-user skill access. With no
        ``caller_ids`` the caller is anonymous, so every restricted skill is withheld. Cached per
        channel and set of excluded skills: callers with the same access share one list.
        """
        excluded = frozenset(exclude_skills or ()) | denied_skills(caller_ids)
        key = (channel, excluded)
        if key not in self._channel_capabilities:
            options = ChannelSkillOptions.from_env(channel)
            self._channel_capabilities[key] = self.shared_capabilities(
                allow_skills=options.allow_skills,
                exclude_skills=excluded,
                direct_scripts=options.direct_scripts,
                max_script_results=options.max_script_results,
            )
        return self._channel_capabilities[key]

    def approval_capabilities(
        self,
        channel: str,
        *,
        conversation: Any = None,
        caller_ids: frozenset[str] | None = None,
    ) -> list[Any]:
        """The approval tool for one chat conversation: a list to append, empty with no medium.

        Not part of ``channel_capabilities``, which is shared between callers: this one knows who
        is asking and where. ``conversation`` is the channel's own data, stored as it is given.
        """
        capability = chat_hitl_capability(
            self, channel=channel, conversation=conversation, caller_ids=caller_ids
        )
        return [] if capability is None else [capability]

    def _allows_skill_tools(
        self,
        skill_name: str,
        *,
        allow_skills: SkillSelection,
        exclude_skills: Collection[str] | None,
    ) -> bool:
        if exclude_skills and skill_name in exclude_skills:
            return False
        if allow_skills == "all":
            return True
        return skill_name in allow_skills

    @property
    def worker(self) -> Agent[RuntimeDeps, str]:
        if self._worker is None:
            self._worker = Agent(
                self._worker_model,
                deps_type=RuntimeDeps,
                retries=3,  # recover from a failed tool call instead of failing the task
                instructions=(
                    "You are Mossy's queued task worker. Each run begins with a line "
                    "'[System UTC now: …]' — treat it as the authoritative current time in UTC. "
                    "Resolve the active task by using skills when useful. Skills are loaded progressively: "
                    "select a relevant skill, load it, follow its instructions, and call record_task_result "
                    "when there is structured result data to save. Enqueue follow-up work only when the task "
                    "truly requires it."
                ),
            )
        return self._worker

    async def submit(self, envelope: Envelope) -> Task:
        task = self.task_from_envelope(envelope)
        self.tasks[task.id] = task
        await self.queue.push(task)
        return task

    async def submit_goal(
        self,
        goal: str,
        *,
        priority: int = int(Priority.AUTONOMOUS),
        depends_on: list[str] | None = None,
        context: dict[str, Any] | None = None,
        not_before: datetime | None = None,
    ) -> Task:
        task = Task(
            id=str(uuid.uuid4()),
            goal=goal.strip(),
            priority=priority,
            depends_on=depends_on or [],
            not_before=not_before,
            context=context or {},
        )
        self.tasks[task.id] = task
        await self.queue.push(task)
        return task

    async def submit_for_approval(self, envelope: Envelope, **options: Any) -> ApprovalRequest:
        """Store the task and show it to a person instead of queueing it.

        It enters the queue only once approved, unchanged. See ``mossy/hitl/flow.py``.
        """
        return await self.hitl.submit(envelope, **options)

    def task_from_envelope(self, envelope: Envelope) -> Task:
        priority = envelope.priority if envelope.priority is not None else int(Priority.USER_INPUT)
        context = dict(envelope.raw)
        context["source"] = envelope.source
        return Task(
            id=envelope.task_id or str(uuid.uuid4()),
            goal=envelope.payload.strip(),
            priority=int(priority),
            not_before=envelope.scheduled_for,
            context=context,
        )

    def get_task(self, task_id: str) -> Task | None:
        return self.tasks.get(task_id)

    def list_tasks(self, status: str | None = None) -> list[Task]:
        if status is None:
            return list(self.tasks.values())
        return [task for task in self.tasks.values() if task.status.value == status]

    def queue_depth(self) -> int:
        return self.queue.size()

    def cancel_task(self, task_id: str) -> Task | None:
        task = self.tasks.get(task_id)
        if task is None:
            return None
        if task.status in (TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED):
            return task
        task.status = TaskStatus.CANCELLED
        return task

    def healthy(self) -> bool:
        if not (self._live_inbox.is_set() and self._live_work.is_set()):
            return False
        if self.enable_duties and not self._live_duties.is_set():
            return False
        return True

    def _dedupe_seen(self, key: str) -> bool:
        if key in self._dedupe_keys:
            return True
        return any(task.dedupe_key == key for task in self.tasks.values())

    async def enqueue_request(self, request: EnqueueRequest) -> Task | None:
        """Push a duty-originated request onto the queue. None if deduped or invalid."""
        if request.dedupe_key and self._dedupe_seen(request.dedupe_key):
            return None

        extra = dict(request.context or {})
        extra["source"] = extra.get("source") or "duty"

        if request.kind == "evaluate_duty":
            duty_name = str(request.payload.get("duty") or extra.get("duty") or "").strip()
            if not duty_name:
                logger.warning("evaluate_duty request missing duty name")
                return None
            extra["kind"] = "evaluate_duty"
            extra["duty"] = duty_name
            extra["payload"] = request.payload
            task = Task(
                id=str(uuid.uuid4()),
                goal=f"[duty:{duty_name}]",
                priority=int(request.priority),
                not_before=request.not_before,
                dedupe_key=request.dedupe_key,
                context=extra,
            )
        elif request.kind == "goal":
            goal = (request.goal or str(request.payload.get("goal") or "")).strip()
            if not goal:
                logger.warning("goal request missing goal")
                return None
            task = Task(
                id=str(uuid.uuid4()),
                goal=goal,
                priority=int(request.priority),
                not_before=request.not_before,
                dedupe_key=request.dedupe_key,
                context=extra,
            )
        else:
            logger.warning("unknown enqueue kind %s", request.kind)
            return None

        self.tasks[task.id] = task
        if request.dedupe_key:
            self._dedupe_keys.add(request.dedupe_key)
        await self.queue.push(task)
        return task

    def _ready(self, task: Task) -> bool:
        if task.status == TaskStatus.CANCELLED:
            return True
        if task.not_before is not None and datetime.now(UTC) < task.not_before:
            return False
        for dep in task.depends_on:
            parent = self.tasks.get(dep)
            if parent is None or parent.status != TaskStatus.DONE:
                return False
        return True

    async def inbox_loop(self) -> None:
        self._live_inbox.set()
        while True:
            envelope = await self.inbox.get()
            await self.submit(envelope)

    async def work_loop(self) -> None:
        self._live_work.set()
        while True:
            task = await self.queue.pop(self._ready)
            if task.status == TaskStatus.CANCELLED:
                continue
            await self.execute(task)
            await self.think_next(task)

    async def execute(self, task: Task) -> None:
        task.status = TaskStatus.RUNNING
        task.error = None
        task.result = {}
        try:
            if task.context.get("kind") == "evaluate_duty":
                await self._execute_duty(task)
                return
            caller_ids = _task_caller_ids(task)
            deps = RuntimeDeps(runtime=self, task=task, caller_ids=caller_ids)
            # Absent unless a HITL medium is configured.
            approval = hitl_capability(self, task)
            capabilities = [
                worker_state_capability(task),
                *([approval] if approval is not None else []),
                *self.shared_capabilities(
                    exclude_skills=worker_excluded_skills() | denied_skills(caller_ids)
                ),
            ]
            # None leaves Pydantic AI's own default in force (see mossy/runtime/budget.py).
            run = await run_agent_with_utc(
                self.worker,
                task.goal,
                deps=deps,
                capabilities=capabilities,
                usage_limits=task_usage_limits(task),
            )
            task.result = {**(task.result or {}), "usage": usage_summary(run)}
            if run.output is not None:
                task.result = {**(task.result or {}), "model_output": run.output}
            task.status = TaskStatus.DONE
        except UsageLimitExceeded as exc:
            task.status = TaskStatus.FAILED
            task.error = str(exc)
            task.result = {**(task.result or {}), "error": str(exc), "budget_exceeded": True}
        except Exception as exc:  # noqa: BLE001
            task.status = TaskStatus.FAILED
            task.error = str(exc)
            task.result = {**(task.result or {}), "error": str(exc)}

    async def _execute_duty(self, task: Task) -> None:
        from mossy.duties import get_duty

        duty_name = str(task.context.get("duty") or "").strip()
        payload = dict(task.context.get("payload") or {})
        duty = get_duty(duty_name, self.repo_root)
        followups = await duty.evaluate(payload, self)
        for request in followups:
            enqueued = await self.enqueue_request(request)
            if enqueued:
                logger.info(
                    "Duty %s follow-up enqueued kind=%s id=%s",
                    duty.name,
                    request.kind,
                    enqueued.id,
                )
        task.result = {**(task.result or {}), "duty": duty.name}
        if followups:
            digest = (followups[0].context or {}).get("digest")
            if digest:
                task.result["digest"] = digest
        task.status = TaskStatus.DONE

    async def duty_loop(self) -> None:
        from mossy.duties import discover_duties

        self._live_duties.set()
        duties = discover_duties(self.repo_root)
        logger.info("Duties started: %s", [duty.name for duty in duties])
        while True:
            now = datetime.now(UTC)
            for duty in duties:
                try:
                    for request in await duty.check(now):
                        enqueued = await self.enqueue_request(request)
                        if enqueued:
                            logger.info(
                                "Duty %s enqueued kind=%s id=%s dedupe_key=%s",
                                duty.name,
                                request.kind,
                                enqueued.id,
                                request.dedupe_key,
                            )
                except Exception:
                    logger.exception("duty %s failed", duty.name)
            await asyncio.sleep(1)

    async def think_next(self, task: Task) -> None:
        if os.getenv("PLATFORMER_DISABLE_AUTONOMOUS"):
            return
        data = task.result or {}
        if task.status == TaskStatus.DONE and data.get("follow_up_goal"):
            # The model writes follow_up_context, so the caller and the budget come from the
            # parent task only: a run cannot widen its own follow-up.
            child_context = dict(data.get("follow_up_context") or {})
            for inherited in ("caller_ids", BUDGET_CONTEXT_KEY):
                child_context.pop(inherited, None)
                if inherited in task.context:
                    child_context[inherited] = task.context[inherited]
            child = Task(
                id=str(uuid.uuid4()),
                goal=str(data["follow_up_goal"]),
                priority=int(data.get("follow_up_priority", Priority.AUTONOMOUS)),
                depends_on=list(data.get("follow_up_depends_on") or []),
                not_before=data.get("follow_up_not_before"),
                context=child_context,
            )
            self.tasks[child.id] = child
            await self.queue.push(child)
        elif self.queue.is_empty():
            idle_goal = os.getenv("PLATFORMER_IDLE_GOAL", "").strip()
            if idle_goal and task.priority != Priority.IDLE:
                idle = Task(id=str(uuid.uuid4()), goal=idle_goal, priority=Priority.IDLE)
                self.tasks[idle.id] = idle
                await self.queue.push(idle)

    async def start(self) -> None:
        loops = [self.inbox_loop(), *(self.work_loop() for _ in range(worker_concurrency()))]
        if self.enable_duties:
            loops.append(self.duty_loop())
        await asyncio.gather(*loops)
