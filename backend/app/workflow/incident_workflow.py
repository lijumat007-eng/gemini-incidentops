"""
The incident lifecycle as a Google ADK 2.x ``Workflow`` graph (ADK migration Phase 3, design D1/D2).

    START → intake → classify ──"escalate"──→ human_triage ──"discuss"──────────────────┐
                        │                                                              ▼
                        └─"analyze"→ (fetch_logs, fetch_deploys, fetch_runbooks) → join → scope → rca
                                                                                       │
                              ┌──────────────── "discuss" ─────────────────────────────┤
                              ▼                                                        │ "direct"
                          war_room ──"propose"──→ propose_fix ←────────────────────────┘
                              ▲                        │
                              │                        ▼
                              └──"discuss"──── approval_gate ──"approved"──→ remediation_executor → learning_card → END

Three nodes pause the run with an ADK ``RequestInput``: ``human_triage``, ``war_room`` and
``approval_gate``. The run *ends* at the pause and is resumed later by a ``run_async`` call that carries a
``FunctionResponse`` for the interrupt id. That resume can come minutes or hours later, and after a server
restart (the run lives in ``SqliteSessionService``).

The node bodies live on ``IncidentWorkflowGraph`` (``_wf_*`` methods) so they share its helpers. They never
take the per-incident lock: the caller that starts or resumes the run already holds it.

Every node returns an output (or a route). ADK rebuilds which nodes have finished from the events they
emit; a node that returns None emits none, so it would run again when a paused run is resumed (e.g. a second
ServiceNow ticket from ``intake``, or a second proposal from ``propose_fix``).

Safety (D2): ``remediation_executor`` has no model in it and is reachable only through the ``approved``
route of ``approval_gate``. Who may approve is decided by the API before it resumes the run.
"""
from typing import TYPE_CHECKING, Any

from google.adk.workflow import JoinNode, Workflow, node

if TYPE_CHECKING:
    from app.workflow.incident_graph import IncidentWorkflowGraph

WORKFLOW_APP_NAME = "incidentops-workflow"
WORKFLOW_USER_ID = "incidentops"
REQUEST_INPUT_NAME = "adk_request_input"


def triage_interrupt(incident_id: str) -> str:
    return f"triage-{incident_id}"


def war_room_interrupt(incident_id: str) -> str:
    return f"war-room-{incident_id}"


def approval_interrupt(proposal_id: str) -> str:
    return f"approval-{proposal_id}"


def build_incident_workflow(graph: "IncidentWorkflowGraph") -> Workflow:
    @node(name="intake")
    async def intake(ctx: Any, node_input: Any) -> Any:
        return await graph._wf_intake(ctx, node_input)

    @node(name="classify")
    async def classify(ctx: Any, node_input: Any) -> Any:
        return await graph._wf_classify(ctx)

    @node(name="human_triage", rerun_on_resume=True)
    async def human_triage(ctx: Any, node_input: Any):
        async for item in graph._wf_human_triage(ctx):
            yield item

    @node(name="fetch_logs")
    async def fetch_logs(ctx: Any, node_input: Any) -> Any:
        return await graph._wf_fetch_logs(ctx)

    @node(name="fetch_deploys")
    async def fetch_deploys(ctx: Any, node_input: Any) -> Any:
        return await graph._wf_fetch_deploys(ctx)

    @node(name="fetch_runbooks")
    async def fetch_runbooks(ctx: Any, node_input: Any) -> Any:
        return await graph._wf_fetch_runbooks(ctx)

    gather = JoinNode(name="gather_evidence")

    @node(name="scope_context")
    async def scope_context(ctx: Any, node_input: Any) -> Any:
        return await graph._wf_scope(ctx, node_input)

    @node(name="rca")
    async def rca(ctx: Any, node_input: Any) -> Any:
        return await graph._wf_rca(ctx)

    @node(name="war_room", rerun_on_resume=True)
    async def war_room(ctx: Any, node_input: Any):
        async for item in graph._wf_war_room(ctx):
            yield item

    @node(name="propose_fix")
    async def propose_fix(ctx: Any, node_input: Any) -> Any:
        return await graph._wf_propose(ctx)

    @node(name="approval_gate", rerun_on_resume=True)
    async def approval_gate(ctx: Any, node_input: Any):
        async for item in graph._wf_approval_gate(ctx):
            yield item

    @node(name="remediation_executor")
    async def remediation_executor(ctx: Any, node_input: Any) -> Any:
        return await graph._wf_execute(ctx, node_input)

    @node(name="learning_card")
    async def learning_card(ctx: Any, node_input: Any) -> Any:
        return await graph._wf_learning_card(ctx)

    return Workflow(
        name="incident_lifecycle",
        edges=[
            ("START", intake, classify, {"escalate": human_triage, "analyze": (fetch_logs, fetch_deploys, fetch_runbooks)}),
            (fetch_logs, gather),
            (fetch_deploys, gather),
            (fetch_runbooks, gather),
            (gather, scope_context, rca, {"discuss": war_room, "direct": propose_fix}),
            (human_triage, {"discuss": war_room}),
            (war_room, {"propose": propose_fix}),
            # repropose: a different remedy was chosen while approval was pending (e.g. force success).
            (propose_fix, approval_gate, {"approved": remediation_executor, "discuss": war_room, "repropose": propose_fix}),
            (remediation_executor, learning_card),
        ],
    )
