"""Verify documentary support for preparation in the first-start alert workflow."""
from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Annotated, Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

from src.agents.contracts import AlertTriageResult
from src.workflows.incident_resolution.alert_models import AlertSource, IncidentOrigin, NormalizedAlert


class ReviewedPassage(BaseModel):
    """The installation owner has reviewed this passage for this event and procedure."""
    model_config = ConfigDict(extra="forbid", frozen=True, str_min_length=1)
    source: AlertSource
    incident_origin: IncidentOrigin
    event_name: str
    event_description: str
    procedure_id: str
    procedure_version: str | None
    document_url: str
    snippet_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class TriageEvidencePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_min_length=1)
    server_label: str
    tool_name: str
    reviewed_passages: tuple[ReviewedPassage, ...]


class ProcedureEvidenceDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    proposed_route: Literal["procedure_execution"] = "procedure_execution"
    reason: Literal["supported", "missing_policy", "unavailable_evidence",
                    "unresolved_citation", "unsupported_event_or_step"]


@dataclass(frozen=True)
class RetrievedPassage:
    item_id: str
    uid: str
    url: str
    digest: str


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
    if (getattr(native, "status", None) != "completed" or not native.id
            or native.id != getattr(response, "response_id", None)):
        return None
    calls = [item for item in native.output if item.type == "mcp_call"]
    if len(calls) != 1:
        return None
    call = calls[0]
    if (call.name != policy.tool_name or call.server_label != policy.server_label
            or call.status != "completed" or call.error or not isinstance(call.output, str)):
        return None
    try:
        docs = json.loads(call.output, object_pairs_hook=_unique_keys)["documents"]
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
            passages.append(RetrievedPassage(item_id, uid, url, sha256(text.encode()).hexdigest()))
        return passages
    except (ValueError, KeyError, TypeError, RecursionError):
        return None


def verify_preparation(triage: AlertTriageResult, response, alert: NormalizedAlert,
                       policy: TriageEvidencePolicy | None):
    if triage.recommended_next_step != "procedure_execution":
        return triage, None
    reason = "missing_policy"
    resolved = {}
    if policy is not None:
        passages = _retrieved(response, policy)
        reason = "unavailable_evidence"
        if passages is not None:
            for ref in triage.source_documents:
                matches = [p for p in passages if ref in (p.item_id, p.uid)]
                if len(matches) == 1:
                    resolved[ref] = matches[0]
            reason = "unresolved_citation"
            if resolved and all(ref in resolved for ref in triage.source_documents):
                reason = "unsupported_event_or_step"
                for rule in policy.reviewed_passages:
                    if (rule.source == alert.source and rule.incident_origin == alert.incident_origin
                            and rule.event_name == alert.name and rule.event_description == alert.description
                            and rule.procedure_id == triage.procedure.id
                            and rule.procedure_version == triage.procedure.version
                            and any(p.url == _encoded_url(rule.document_url)
                                    and p.digest == rule.snippet_sha256 for p in resolved.values())):
                        return triage, ProcedureEvidenceDecision(reason="supported")
    updated = triage.model_dump()
    updated.update(recommended_next_step="knowledge_review", execution_eligible=False,
                   knowledge_coverage="partial", procedure_match="partial", source_documents=list(resolved),
                   missing_context=[*triage.missing_context, "Falta una cita verificable que respalde la actuación para este evento."])
    if not resolved:
        updated.update(corporate_criticality="unknown", criticality_source="unknown")
    return AlertTriageResult.model_validate(updated), ProcedureEvidenceDecision(reason=reason)
