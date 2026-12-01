"""Initial alert assessment, ending before procedure or channel dispatch."""
from typing import Never

from agent_framework import Executor, WorkflowBuilder, WorkflowContext, handler
from pydantic import BaseModel, ConfigDict

from src.agents.contracts import AlertTriageResult
from src.workflows.incident_resolution.executors.classification import ClassificationExecutor
from src.workflows.incident_resolution.executors.knowledge import KnowledgeExecutor
from src.workflows.incident_resolution.executors.triage import AlertTriageExecutor
from src.workflows.incident_resolution.models import TriagedAlertContext
from src.workflows.incident_resolution.routing import (
    route_to_knowledge_review, route_to_manual_analysis, route_to_procedure_execution,
)


class InitialTriageAssessment(BaseModel):
    """Source severity and identity are taken from the admitted event."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    alert_id: str
    source_severity: str | None
    triage: AlertTriageResult


class RecordAssessment(Executor):
    @handler
    async def record(self, message: TriagedAlertContext,
                     ctx: WorkflowContext[Never, InitialTriageAssessment]) -> None:
        alert = message.alert
        if message.classification.alert_id != alert.alert_id or message.knowledge.alert_id not in (None, alert.alert_id):
            raise ValueError("Agent response belongs to another alert.")
        if not any(route(message) for route in (route_to_manual_analysis, route_to_knowledge_review,
                                                 route_to_procedure_execution)):
            raise ValueError("Triage did not select a supported route.")
        await ctx.yield_output(InitialTriageAssessment(alert_id=alert.alert_id,
                               source_severity=alert.source_severity, triage=message.triage))


def build_initial_triage_workflow(agents, affinity, execution_store):
    if agents.deployment_fingerprint != affinity.foundry_sha256:
        raise ValueError("First-start agents differ from the admission configuration.")
    classification = ClassificationExecutor(agents, id="first-start-" + affinity.fingerprint,
                                           execution_affinity=affinity, execution_store=execution_store)
    knowledge = KnowledgeExecutor(agents=agents)
    triage = AlertTriageExecutor(agents=agents)
    terminal = RecordAssessment(id="record_triage")
    return (WorkflowBuilder(start_executor=classification, name="incident-initial-triage", output_from=[terminal])
            .add_edge(classification, knowledge).add_edge(knowledge, triage).add_edge(triage, terminal).build())
