"""Verify procedure preparation and corporate criticality against invocation-local evidence."""
from dataclasses import dataclass, field
from hashlib import sha256
import json
from typing import Annotated, Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .knowledge_evidence import CatalogStepReference, KnowledgeEvidencePolicy
from src.runtime.execution_affinity import canonical_digest
from src.agents.contracts import AlertTriageResult, CorporateCriticality, CriticalitySource
from src.workflows.incident_resolution.alert_models import AlertSource, IncidentOrigin, NormalizedAlert


class ReviewedEventPassage(BaseModel):
    """A passage reviewed by the installation owner for a specific event."""
    model_config = ConfigDict(extra="forbid", frozen=True, str_min_length=1)
    source: AlertSource
    incident_origin: IncidentOrigin
    event_name: str
    event_description: str
    document_url: str
    snippet_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]

    def matches_event(self, alert: NormalizedAlert) -> bool:
        return (self.source == alert.source and self.incident_origin == alert.incident_origin
                and self.event_name == alert.name and self.event_description == alert.description)

    @property
    def passage_key(self) -> tuple[str, str]:
        return _encoded_url(self.document_url), self.snippet_sha256


class ReviewedPassage(ReviewedEventPassage):
    """The passage documents a step for this event and procedure."""
    procedure_id: str
    procedure_version: str | None


class ReviewedCriticality(ReviewedEventPassage):
    """The passage explicitly assigns this corporate level to the applicable alert."""
    corporate_criticality: CorporateCriticality
    criticality_source: CriticalitySource
    source_severity: str | None
    environment: str | None
    procedure_id: str | None = None
    procedure_version: str | None = None

    @model_validator(mode="after")
    def check_claim(self):
        if self.corporate_criticality == "unknown" or self.criticality_source == "unknown":
            raise ValueError("A reviewed criticality requires an explicit level and source.")
        if self.criticality_source == "procedure":
            if self.procedure_id is None:
                raise ValueError("A procedure criticality must identify its procedure.")
        elif self.procedure_id is not None or self.procedure_version is not None:
            raise ValueError("A matrix rule cannot declare procedure fields.")
        return self

    def applies_to(self, alert, procedure):
        return (self.matches_event(alert) and self.source_severity == alert.source_severity
                and self.environment == alert.environment
                and (self.criticality_source != "procedure" or
                     (procedure is not None and self.procedure_id == procedure.id
                      and self.procedure_version == procedure.version)))



class ManualPassageReviewRequest(BaseModel):
    """Host receipt for the unannotated message and its own retrieval."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    purpose: Literal["manual_abstention_v1", "catalog_reference_review_v1"] = "manual_abstention_v1"
    catalog_policy_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    response_id: Annotated[str, Field(min_length=1)]
    message_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    retrieval_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]

    @model_validator(mode="after")
    def check_receipt_kind(self):
        if (self.purpose == "catalog_reference_review_v1") != (self.catalog_policy_sha256 is not None):
            raise ValueError("Catalog review requires its own policy fingerprint.")
        return self


class TriageEvidencePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_min_length=1)
    server_label: str
    tool_name: str
    knowledge: KnowledgeEvidencePolicy | None = Field(default=None, exclude_if=lambda value: value is None)
    reviewed_passages: tuple[ReviewedPassage, ...]
    reviewed_criticalities: tuple[ReviewedCriticality, ...] = ()
    catalog_reference_review: Literal["catalog_reference_review_v1"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    manual_passage_review: Literal["manual_abstention_v1"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def check_review_catalog(self):
        if (self.manual_passage_review or self.catalog_reference_review) and not (
            self.knowledge and any(doc.catalog_step and doc.version for doc in self.knowledge.documents)
        ):
            raise ValueError("Manual passage review requires a versioned catalog step.")
        return self


class CitedCatalogStep(CatalogStepReference):
    """Catalog target of a cited passage, distinct from the model's proposal."""
    alert_id: str
    response_id: str
    reference: str
    policy_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    snippet_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    document_id: str
    document_version: str | None

    def agrees_with(self, procedure) -> bool:
        return procedure is not None and (
            procedure.id, procedure.version, procedure.name
        ) == (self.procedure_id, self.procedure_version, self.procedure_name)


class ProcedureEvidenceDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    proposed_route: Literal["procedure_execution"] = "procedure_execution"
    reason: Literal["supported", "missing_policy", "unavailable_evidence",
                    "unresolved_citation", "unsupported_event_or_step",
                    "catalog_conflict", "catalog_identity_mismatch"]
    catalog_step: CitedCatalogStep | None = Field(default=None, exclude_if=lambda value: value is None)


@dataclass(frozen=True)
class RetrievedPassage:
    item_id: str
    uid: str
    url: str
    digest: str
    text: str = field(repr=False)


def _unique_keys(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate member in retrieval evidence.")
    return result


def _encoded_url(value):
    # Keep URI delimiters and existing escapes distinct from their encoded forms.
    return quote(value, safe=":/?#[]@!$&'()*+,;=%")


def _retrieved(response, policy):
    # The pinned SDK nests the original Responses object inside ChatResponse.
    native = getattr(getattr(response, "raw_representation", None), "raw_representation", None)
    if (getattr(native, "status", None) != "completed" or getattr(native, "error", None)
            or not getattr(native, "id", None)
            or native.id != getattr(response, "response_id", None)):
        return None
    output = getattr(native, "output", None)
    if not isinstance(output, (list, tuple)):
        return None
    # Foundry agent endpoints bind each item to the response and agent version.
    # Older envelopes only carry the ID on the response itself.
    agent = getattr(native, "agent_reference", None)
    fallback_id = native.id if agent is None else None
    for item in output:
        if (getattr(item, "response_id", fallback_id) != native.id
                or getattr(item, "agent_reference", None) != agent):
            return None
    calls = [item for item in output if getattr(item, "type", None) == "mcp_call"]
    if len(calls) != 1:
        return None
    call = calls[0]
    if (getattr(call, "name", None) != policy.tool_name or getattr(call, "server_label", None) != policy.server_label
            or getattr(call, "status", None) != "completed" or getattr(call, "error", None)
            or not isinstance(getattr(call, "output", None), str)):
        return None
    try:
        payload = json.loads(call.output, object_pairs_hook=_unique_keys)
        if not isinstance(payload, dict) or payload.get("isError") or payload.get("error"):
            return None
        docs = payload["documents"]
        if not isinstance(docs, list):
            return None
        passages = []
        for doc in docs:
            chunk = json.loads(doc["content"], object_pairs_hook=_unique_keys)
            item_id, uid, url, blob, text = (doc["id"], chunk["uid"], doc["url"],
                                             chunk["blob_url"], chunk["snippet"])
            if not all(isinstance(s, str) and s.strip() for s in (item_id, uid, url, blob, text)):
                return None
            url = _encoded_url(url)
            if url != _encoded_url(blob):
                return None
            passages.append(RetrievedPassage(item_id, uid, url, sha256(text.encode()).hexdigest(), text))
        return passages
    except (ValueError, KeyError, TypeError, RecursionError):
        return None


def _verify_criticality(triage, alert, policy, passages, cited_keys):
    if triage.corporate_criticality == "unknown" and triage.criticality_source == "unknown":
        return triage
    if policy is not None and cited_keys:
        returned_keys = {(p.url, p.digest) for p in passages}
        applicable = [rule for rule in policy.reviewed_criticalities
                      if rule.applies_to(alert, triage.procedure) and rule.passage_key in returned_keys]
        # An uncited conflicting level in the same retrieval also requires review.
        levels = {rule.corporate_criticality for rule in applicable}
        if levels == {triage.corporate_criticality} and any(
            rule.criticality_source == triage.criticality_source and rule.passage_key in cited_keys
            for rule in applicable
        ):
            return triage
    return triage.model_copy(update={"corporate_criticality": "unknown", "criticality_source": "unknown"})


def _assess_cited_step(procedure, resolved, response_id, policy, alert):
    """Require an event rule on the same cited passage as a catalog link."""
    applicable = {
        rule.passage_key for rule in policy.reviewed_passages
        if rule.matches_event(alert) and rule.procedure_id == procedure.id
        and rule.procedure_version == procedure.version
    }
    cited = {(p.url, p.digest): ref for ref, p in resolved.items()}
    documents = policy.knowledge.documents if policy.knowledge else ()
    mapped = {}
    for doc in documents:
        key = (_encoded_url(doc.blob_url), doc.snippet_sha256)
        if key in cited and doc.catalog_step:
            if key in mapped:
                return ProcedureEvidenceDecision(reason="catalog_conflict")
            mapped[key] = doc

    if not mapped:
        reason = "supported" if applicable.intersection(cited) else "unsupported_event_or_step"
        return ProcedureEvidenceDecision(reason=reason)

    if len({doc.catalog_step for doc in mapped.values()}) > 1:
        return ProcedureEvidenceDecision(reason="catalog_conflict")

    # Several cited passages may document the same step. Retain the one
    # bearing the event rule when there is one.
    key = next((k for k in mapped if k in applicable), next(iter(mapped)))
    document = mapped[key]
    link = CitedCatalogStep(
        **document.catalog_step.model_dump(), alert_id=alert.alert_id, response_id=response_id,
        reference=cited[key], policy_sha256=canonical_digest(policy.model_dump(mode="json")),
        snippet_sha256=document.snippet_sha256, document_id=document.document_id,
        document_version=document.version,
    )
    if not link.agrees_with(procedure):
        reason = "catalog_identity_mismatch"
    elif key not in applicable:
        reason = "unsupported_event_or_step"
    else:
        reason = "supported"
    return ProcedureEvidenceDecision(reason=reason, catalog_step=link)


def verify_preparation(triage: AlertTriageResult, response, alert: NormalizedAlert,
                       policy: TriageEvidencePolicy | None):
    """Check each corporate criticality claim, then assess a proposed procedure if present."""
    preparing = triage.recommended_next_step == "procedure_execution"
    if not preparing and triage.corporate_criticality == "unknown" and triage.criticality_source == "unknown":
        return triage, None

    passages = _retrieved(response, policy) if policy is not None else None
    resolved = {}
    if passages:
        # In this profile a collision across the two namespaces is ambiguous.
        catalog_ids = ({d.document_id for d in policy.knowledge.documents}
                       if policy.catalog_reference_review else set())
        for ref in triage.source_documents:
            if ref in catalog_ids:
                continue
            matches = [p for p in passages if ref in (p.item_id, p.uid)]
            if len(matches) == 1:
                resolved[ref] = matches[0]
    cited_keys = {(p.url, p.digest) for p in resolved.values()}
    triage = _verify_criticality(triage, alert, policy, passages, cited_keys)
    if not preparing:
        return triage, None

    if policy is None:
        decision = ProcedureEvidenceDecision(reason="missing_policy")
    elif passages is None:
        decision = ProcedureEvidenceDecision(reason="unavailable_evidence")
    elif not resolved or not all(ref in resolved for ref in triage.source_documents):
        decision = ProcedureEvidenceDecision(reason="unresolved_citation")
    else:
        decision = _assess_cited_step(triage.procedure, resolved, response.response_id, policy, alert)
    if decision.reason == "supported":
        return triage, decision

    gaps = {
        "catalog_conflict": "Los pasajes citados tienen vínculos de catálogo ambiguos.",
        "catalog_identity_mismatch": "La propuesta difiere de la identidad del procedimiento del catálogo.",
        "unsupported_event_or_step": "Falta una regla aprobada que vincule este evento al paso citado.",
        "unresolved_citation": "Falta una cita unívoca del pasaje en la respuesta de Triaje.",
        "missing_policy": "Falta la política de evidencias de la instalación.",
        "unavailable_evidence": "Falta evidencia verificable de la consulta de Triaje.",
    }

    updated = triage.model_dump()
    if (triage.criticality_source == "procedure"
            and decision.reason in ("catalog_conflict", "catalog_identity_mismatch")):
        updated.update(corporate_criticality="unknown", criticality_source="unknown")
    updated.update(recommended_next_step="knowledge_review", execution_eligible=False,
                   knowledge_coverage="partial", procedure_match="partial", source_documents=list(resolved),
                   missing_context=[*triage.missing_context, gaps[decision.reason]])
    return AlertTriageResult.model_validate(updated), decision
