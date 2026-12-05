"""Initial alert assessment, ending before procedure or channel dispatch."""
from typing import Literal, Never
from functools import partial

from agent_framework import Executor, WorkflowBuilder, WorkflowContext, handler
from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.agents.contracts import AlertTriageResult
from src.workflows.incident_resolution.executors.classification import ClassificationExecutor
from src.workflows.incident_resolution.executors.knowledge import KnowledgeExecutor
from src.workflows.incident_resolution.executors.triage import AlertTriageExecutor
from .triage_evidence import ProcedureEvidenceDecision, verify_preparation
from src.workflows.incident_resolution.models import (
    ClassifiedAlertContext, KnowledgeEnrichedAlertContext, TriagedAlertContext,
)
from src.workflows.incident_resolution.routing import (
    route_to_knowledge_review, route_to_manual_analysis, route_to_procedure_execution,
)



class InitialTriageAssessment(BaseModel):
    """Source severity and identity are taken from the admitted event."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    alert_id: str
    source_severity: str | None
    triage: AlertTriageResult
    procedure_evidence: ProcedureEvidenceDecision | None = Field(default=None, exclude_if=lambda value: value is None)
    triage_error: Literal["invalid_json"] | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def check_source_fields(self):
        if self.triage.source_severity != self.source_severity:
            raise ValueError("Stored source severities disagree.")
        claims_document = (self.triage.procedure_found
                           or self.triage.criticality_source != "unknown"
                           or self.triage.corporate_criticality != "unknown")
        if self.triage_error and (
            self.triage.recommended_next_step != "manual_analysis" or self.triage.execution_eligible
            or claims_document or self.triage.source_documents or self.procedure_evidence is not None
            or self.triage.escalation.required or self.triage.confidence != 0
        ):
            raise ValueError("Invalid triage output requires manual analysis without a procedure.")
        negative = self.procedure_evidence is not None and self.procedure_evidence.reason != "supported"
        if self.procedure_evidence is not None:
            expected_route = "knowledge_review" if negative else "procedure_execution"
            expected_eligibility = not negative
            if self.triage.recommended_next_step != expected_route or self.triage.execution_eligible != expected_eligibility:
                raise ValueError("Stored triage disagrees with its evidence decision.")
        needs_reference = claims_document and (not negative
            or self.triage.criticality_source != "unknown" or self.triage.corporate_criticality != "unknown")
        if needs_reference and not any(ref.strip() for ref in self.triage.source_documents):
            raise ValueError("A procedure or corporate criticality requires a document reference.")
        return self


def classification_matches_alert(message: ClassifiedAlertContext) -> bool:
    if message.classification.alert_id != message.alert.alert_id:
        raise ValueError("Classification belongs to another alert.")
    return True


def knowledge_matches_alert(message: KnowledgeEnrichedAlertContext) -> bool:
    if message.knowledge.alert_id not in (None, message.alert.alert_id):
        raise ValueError("Knowledge belongs to another alert.")
    return True


class RecordAssessment(Executor):
    @handler
    async def record(self, message: TriagedAlertContext,
                     ctx: WorkflowContext[Never, InitialTriageAssessment]) -> None:
        alert = message.alert
        if not any(route(message) for route in (route_to_manual_analysis, route_to_knowledge_review,
                                                 route_to_procedure_execution)):
            raise ValueError("Triage did not select a supported route.")
        assessment = InitialTriageAssessment(
            alert_id=alert.alert_id,
            procedure_evidence=getattr(message, "procedure_evidence", None),
            triage_error=getattr(message, "triage_error", None),
            source_severity=alert.source_severity,
            triage=message.triage.model_copy(update={"source_severity": alert.source_severity}),
        )
        await ctx.yield_output(assessment)


def build_initial_triage_workflow(agents, affinity, execution_store, *, evidence_policy=None):
    if agents.deployment_fingerprint != affinity.foundry_sha256:
        raise ValueError("First-start agents differ from the admission configuration.")
    classification = ClassificationExecutor(agents, id="first-start-" + affinity.fingerprint,
                                           execution_affinity=affinity, execution_store=execution_store)
    knowledge_policy = evidence_policy.knowledge if evidence_policy is not None else None
    knowledge = KnowledgeExecutor(agents=agents, evidence_policy=knowledge_policy)
    triage = AlertTriageExecutor(
        agents=agents, knowledge_policy=knowledge_policy,
        assess_preparation=partial(verify_preparation, policy=evidence_policy),
    )
    terminal = RecordAssessment(id="record_triage")
    return (WorkflowBuilder(start_executor=classification, name="incident-initial-triage", output_from=[terminal])
            .add_edge(classification, knowledge, condition=classification_matches_alert)
            .add_edge(knowledge, triage, condition=knowledge_matches_alert)
            .add_edge(triage, terminal).build())
