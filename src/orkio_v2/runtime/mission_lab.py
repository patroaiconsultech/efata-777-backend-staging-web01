"""EFATA-DG02 R02. Internal, synchronous, side-effect-free specialist lab."""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable
from uuid import uuid4

from .contracts import CanonicalTurnContext, ContextContribution
from .orchestration import (AgentConsultRequest, ConsultReason, OrchestrationRun,
                            add_consult, add_contribution)


@dataclass(frozen=True)
class Mission:
    mission_id: str
    tenant_id: str
    user_id: str
    thread_id: str
    owner_agent_id: str
    execution_id: str
    correlation_id: str


@dataclass(frozen=True)
class Task:
    task_id: str
    agent_id: str
    capability: str


@dataclass(frozen=True)
class Approval:
    mission: Mission
    task: Task
    approval_id: str


@dataclass(frozen=True)
class AgentContribution:
    task: Task
    message: ContextContribution
    authorization_ref: str
    evidence: tuple[str, ...]
    started_at: datetime
    status: str = "completed"
    cost_provenance: str = "local_fixture"


@dataclass(frozen=True)
class Execution:
    mission: Mission
    contributions: tuple[AgentContribution, ...]
    run: OrchestrationRun
    synthesis: str


def delegate(turn: CanonicalTurnContext, mission: Mission, tasks: tuple[Task, ...],
             approvals: tuple[Approval, ...],
             registry: dict[tuple[str, str], Callable[[], tuple[str, str]]]) -> Execution:
    """Only trusted server adapters provide turn, approvals and registry. No public route."""
    expected = Mission(mission.mission_id, turn.tenant_id, turn.user_id, turn.thread_id,
                       turn.turn_owner_agent_id, turn.execution_id, turn.request_id)
    if (mission != expected or not all(vars(mission).values()) or
            not turn.execution_allowed or not turn.ownership_locked):
        raise PermissionError("mission scope or execution denied")
    if (not 2 <= len(tasks) <= 8 or len({t.task_id for t in tasks}) != len(tasks)
            or len({t.agent_id for t in tasks}) != len(tasks)):
        raise ValueError("team size or duplicate assignment")
    authorized = {a.task: a.approval_id for a in approvals if a.mission == mission}
    work = []
    run = OrchestrationRun(turn)
    for task in tasks:
        handler = registry.get((task.agent_id, task.capability))
        if not all(vars(task).values()) or not authorized.get(task) or handler is None:
            raise PermissionError("assignment denied")
        request = AgentConsultRequest(task.task_id, turn.execution_id, turn.tenant_id,
                                      turn.thread_id, turn.turn_owner_agent_id,
                                      turn.turn_owner_agent_id, task.capability,
                                      ConsultReason.CAPABILITY_REQUIRED, task.agent_id)
        run = add_consult(run, request)
        work.append((task, authorized[task], handler))
    rows = []
    for task, grant, handler in work:
        started = datetime.now(timezone.utc)
        content, source = handler()
        if not content.strip() or not source.strip():
            raise ValueError("missing content or evidence")
        message = ContextContribution(str(uuid4()), turn.execution_id, turn.thread_id,
                                      turn.tenant_id, task.agent_id, turn.turn_owner_agent_id,
                                      turn.turn_owner_agent_id, task.capability, content,
                                      datetime.now(timezone.utc))
        run = add_contribution(run, message)
        rows.append(AgentContribution(task, message, grant, (source,), started))
    synthesis = "\n".join(f"{r.task.agent_id}: {r.message.content} [{r.evidence[0]}]" for r in rows)
    return Execution(mission, tuple(rows), run, synthesis)
