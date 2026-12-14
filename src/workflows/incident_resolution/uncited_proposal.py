"""Preserve an unsupported procedure claim alongside the host's manual decision."""
from hashlib import sha256
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.agents.contracts import AlertTriageResult, EscalationInfo
from .passage_review import _original_message
from .triage_evidence import _unique_keys


REVIEW_REASON = "Triaje declaró un procedimiento sin aportar una referencia documental."


def is_uncited_proposal(triage):
    return (triage.recommended_next_step == "knowledge_review" and not triage.execution_eligible
            and triage.procedure_found and triage.procedure is not None and not triage.source_documents
            and triage.criticality_source == triage.corporate_criticality == "unknown"
            and not triage.escalation.required)


class UncitedProcedureProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    reason: Literal["procedure_claim_without_citations"]
    agent: str = Field(min_length=1)
    version: str = Field(min_length=1)
    response_id: str = Field(min_length=1)
    message_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    original_text: str = Field(repr=False)

    def original(self):
        data = json.loads(self.original_text, object_pairs_hook=_unique_keys)
        if not isinstance(data, dict) or data.get("source_documents") != []:
            raise ValueError("Expected explicitly empty procedure citations.")
        return AlertTriageResult.model_validate(data, strict=True)

    @model_validator(mode="after")
    def check_original(self):
        if sha256(self.original_text.encode("utf-8")).hexdigest() != self.message_sha256:
            raise ValueError("Stored Triage message digest differs.")
        if not is_uncited_proposal(self.original()):
            raise ValueError("Original message does not claim an uncited procedure.")
        return self

    @classmethod
    def from_response(cls, proposal, response, definition):
        native = getattr(getattr(response, "raw_representation", None), "raw_representation", None)
        reference = {"type": "agent_reference", "name": definition.name, "version": definition.version}
        if (getattr(native, "status", None) != "completed" or getattr(native, "error", None)
                or not getattr(native, "id", None) or native.id != response.response_id
                or getattr(native, "agent_reference", None) != reference):
            raise ValueError("Original Triage response differs from the configured agent or invocation.")
        original, text = _original_message(native, explicit_annotations=True, uncited=True)
        message, = (item for item in native.output if item.type == "message")
        # Foundry can omit the item's attribution. Its verified parent owns this unique message.
        item_reference = getattr(message, "agent_reference", reference)
        if (original != proposal or getattr(message, "response_id", native.id) != native.id
                or not isinstance(item_reference, dict)
                or item_reference.get("type") != reference["type"]
                or item_reference.get("name") != definition.name
                or item_reference.get("version", definition.version) != definition.version):
            raise ValueError("Original Triage message differs from the consumed proposal or invocation.")
        return cls(reason="procedure_claim_without_citations", agent=definition.name, version=definition.version,
                   response_id=native.id, message_sha256=sha256(text.encode("utf-8")).hexdigest(), original_text=text)

    def manual_result(self, *, source_severity, affected_resource, affected_service):
        proposal = self.original()
        return AlertTriageResult(
            alert_classification=proposal.alert_classification, technical_domain=proposal.technical_domain,
            affected_resource=affected_resource, affected_service=affected_service, source_severity=source_severity,
            technical_summary=REVIEW_REASON, corporate_criticality="unknown", criticality_source="unknown",
            procedure_found=False, procedure_match="none", execution_eligible=False, knowledge_coverage="none",
            recommended_next_step="manual_analysis", escalation=EscalationInfo(required=False),
            possible_false_positive="unknown", missing_context=[REVIEW_REASON], confidence=0,
        )
