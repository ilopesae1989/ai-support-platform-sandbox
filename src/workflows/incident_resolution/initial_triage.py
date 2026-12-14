"""Initial alert assessment, ending before procedure or channel dispatch."""
from typing import Literal, Never
from functools import partial

from agent_framework import Executor, WorkflowBuilder, WorkflowContext, handler
from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.agents.contracts import AlertTriageResult
from src.workflows.incident_resolution.executors.classification import ClassificationExecutor
from src.workflows.incident_resolution.executors.knowledge import KnowledgeExecutor
from src.workflows.incident_resolution.executors.triage import AlertTriageExecutor
from .triage_evidence import ManualPassageReviewRequest, ProcedureEvidenceDecision, verify_preparation
from .uncited_proposal import UncitedProcedureProposal
from .knowledge_evidence import UncitedCatalogMatch
from .passage_review import PassageReview, is_manual_abstention, is_rejected_proposal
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
    uncited_proposal: UncitedProcedureProposal | None = Field(default=None, exclude_if=lambda value: value is None)
    documentary_review_request: ManualPassageReviewRequest | None = Field(default=None, exclude_if=lambda value: value is None)
    triage_error: Literal["invalid_json"] | None = Field(default=None, exclude_if=lambda value: value is None)
    uncited_catalog_match: UncitedCatalogMatch | None = Field(default=None, exclude_if=lambda value: value is None)

    def prepare_passage_review(self, *, admitted, affinity, policy, response, expected_response_id, request_id):
        """Build a separate reviewer request from the admission and the original Triage response."""
        return PassageReview.prepare(
            self, admitted=admitted, affinity=affinity, policy=policy, response=response,
            expected_response_id=expected_response_id, request_id=request_id,
        )

    @model_validator(mode="after")
    def check_source_fields(self):
        if self.triage.source_severity != self.source_severity:
            raise ValueError("Stored source severities disagree.")
        if self.uncited_proposal is not None:
            expected = self.uncited_proposal.manual_result(
                source_severity=self.source_severity, affected_resource=self.triage.affected_resource,
                affected_service=self.triage.affected_service,
            )
            if (self.triage != expected or self.triage_error or self.procedure_evidence
                    or self.uncited_catalog_match or self.documentary_review_request):
                raise ValueError("Uncited procedure evidence requires the host manual decision alone.")
        if self.documentary_review_request:
            if self.triage_error or self.uncited_catalog_match:
                raise ValueError("Incompatible evidence for documentary review.")
            if self.documentary_review_request.purpose == "catalog_reference_review_v1":
                if not is_rejected_proposal(self.triage, self.procedure_evidence):
                    raise ValueError("Catalog review requires a rejected procedure proposal.")
            elif self.procedure_evidence or not is_manual_abstention(self.triage):
                raise ValueError("Documentary review requires a valid manual abstention.")
        match = self.uncited_catalog_match
        if match is not None and (match.alert_id != self.alert_id or self.triage.execution_eligible
                                  or self.triage.recommended_next_step != "knowledge_review"):
            raise ValueError("An uncited catalog match is only available for review of the same alert.")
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
            link = getattr(self.procedure_evidence, "catalog_step", None)
            reason = self.procedure_evidence.reason
            if link is not None:
                if (link.alert_id != self.alert_id or link.reference not in self.triage.source_documents
                        or reason not in ("supported", "unsupported_event_or_step", "catalog_identity_mismatch")):
                    raise ValueError("Catalog link requires a resolved citation for this alert.")
                if link.agrees_with(self.triage.procedure) != (reason != "catalog_identity_mismatch"):
                    raise ValueError("Catalog link disagrees with the procedure evidence decision.")
            elif reason == "catalog_identity_mismatch":
                raise ValueError("Catalog mismatch requires the cited catalog step.")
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
            documentary_review_request=message.documentary_review_request,
            uncited_proposal=getattr(message, "uncited_proposal", None),
            triage_error=getattr(message, "triage_error", None),
            uncited_catalog_match=getattr(message, "uncited_catalog_match", None),
            source_severity=alert.source_severity,
            triage=message.triage.model_copy(update={"source_severity": alert.source_severity}),
        )
        await ctx.yield_output(assessment)


def build_initial_triage_workflow(agents, affinity, execution_store, *, evidence_policy=None, triage_definition=None):
    if agents.deployment_fingerprint != affinity.foundry_sha256:
        raise ValueError("First-start agents differ from the admission configuration.")
    classification = ClassificationExecutor(agents, id="first-start-" + affinity.fingerprint,
                                           execution_affinity=affinity, execution_store=execution_store)
    knowledge_policy = evidence_policy.knowledge if evidence_policy is not None else None
    knowledge = KnowledgeExecutor(agents=agents, evidence_policy=knowledge_policy)
    triage = AlertTriageExecutor(
        agents=agents, knowledge_policy=knowledge_policy, review_policy=evidence_policy,
        triage_definition=triage_definition,
        assess_preparation=partial(verify_preparation, policy=evidence_policy),
    )
    terminal = RecordAssessment(id="record_triage")
    return (WorkflowBuilder(start_executor=classification, name="incident-initial-triage", output_from=[terminal])
            .add_edge(classification, knowledge, condition=classification_matches_alert)
            .add_edge(knowledge, triage, condition=knowledge_matches_alert)
            .add_edge(triage, terminal).build())
