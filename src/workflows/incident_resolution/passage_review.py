"""Documentary selection for human review. No invocation or routing."""
from dataclasses import dataclass, field
from hashlib import sha256
import json

from src.agents.contracts import AlertTriageResult
from src.runtime.execution_affinity import ExecutionAffinity, canonical_digest, require_identifier
from .knowledge_evidence import ReviewedKnowledgeDocument
from .triage_evidence import (
    ManualPassageReviewRequest, TriageEvidencePolicy, _encoded_url, _retrieved, _unique_keys, verify_preparation,
)
from .workflow_input import AdmittedIncidentWorkflowInput, incident_input_fingerprint


def _hash(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class _Option:
    row_sha256: str
    document: ReviewedKnowledgeDocument = field(repr=False)

    def trace(self):
        doc = self.document
        step = doc.catalog_step
        return {
            "row_sha256": self.row_sha256, "origin_sha256": _hash(_encoded_url(doc.blob_url)),
            "snippet_sha256": doc.snippet_sha256, "excerpt_sha256": _hash(doc.excerpt),
            "document_id": doc.document_id, "edition": doc.version,
            "procedure_id": step.procedure_id, "procedure_version": step.procedure_version,
            "step_id": step.step_id,
        }


def _options(rows, policy):
    options = []
    seen_ids, excerpts = set(), set()
    for row in rows:
        ids = {row.item_id, row.uid}
        if ids & seen_ids:
            raise ValueError("Ambiguous retrieval ID.")
        seen_ids.update(ids)
        matches = [doc for doc in policy.knowledge.documents
                   if (_encoded_url(doc.blob_url), doc.snippet_sha256) == (row.url, row.digest)]
        if not matches:
            continue
        if len(matches) != 1:
            raise ValueError("Ambiguous catalog passage.")
        doc, = matches
        if doc.catalog_step is None or not doc.version:
            continue
        if not doc.excerpt.strip() or doc.excerpt not in row.text or doc.excerpt in excerpts:
            raise ValueError("Missing or indistinguishable catalog excerpt.")
        excerpts.add(doc.excerpt)
        options.append(_Option(_hash(row.item_id), doc))
    return tuple(options)


def _original_message(native, *, explicit_annotations, uncited):
    messages = [item for item in native.output if item.type == "message"]
    if len(messages) != 1:
        raise ValueError("Expected one original assistant message.")
    msg, = messages
    if msg.status != "completed" or msg.role != "assistant" or len(msg.content) != 1:
        raise ValueError("Incomplete or ambiguous Triage message.")
    block, = msg.content
    annotations = getattr(block, "annotations", None)
    if block.type != "output_text" or annotations or (explicit_annotations and annotations != []):
        raise ValueError("Expected an unannotated Triage text.")
    proposal = json.loads(block.text, object_pairs_hook=_unique_keys)
    if not isinstance(proposal, dict) or (uncited and proposal.get("source_documents") != []):
        raise ValueError("Expected explicitly empty Triage citations.")
    return AlertTriageResult.model_validate(proposal, strict=True), block.text


def _uncited_message(native, *, explicit_annotations=False):
    return _original_message(native, explicit_annotations=explicit_annotations, uncited=True)


def is_rejected_proposal(triage, decision):
    return (getattr(decision, "reason", None) == "unresolved_citation"
            and decision.catalog_step is None and triage.recommended_next_step == "knowledge_review"
            and not triage.execution_eligible and not triage.source_documents
            and triage.procedure_found and triage.procedure is not None
            and triage.procedure_match == triage.knowledge_coverage == "partial"
            and triage.criticality_source == triage.corporate_criticality == "unknown"
            and not triage.escalation.required)


def _catalog_proposal(response, policy, rows):
    """First build the unique option independently. Never use a document ID to select a row."""
    if not policy.catalog_reference_review or not rows:
        raise ValueError("No catalog reference review.")
    native = response.raw_representation.raw_representation
    if not getattr(native, "agent_reference", None):
        raise ValueError("Expected agent-bound documentary items.")
    options = _options(rows, policy)
    if len(options) != 1:
        raise ValueError("Expected one independently verified catalog option.")
    doc = options[0].document
    proposal, text = _original_message(native, explicit_annotations=True, uncited=False)
    ref = doc.document_id
    if (proposal.recommended_next_step != "procedure_execution" or proposal.escalation.required
            or proposal.source_documents != [ref] or not ref.strip() or ref != ref.strip()
            or any(ref in (row.item_id, row.uid) for row in rows)
            or sum(d.document_id == ref for d in policy.knowledge.documents) != 1):
        raise ValueError("Expected one unambiguous catalog-only reference.")
    step, proc = doc.catalog_step, proposal.procedure
    if (not doc.version.strip() or not step.step_id.strip() or proc is None
            or (proc.id, proc.name, proc.version) != (step.procedure_id, step.procedure_name, step.procedure_version)):
        raise ValueError("Procedure identity differs from the reviewed step.")
    retrieval, = (item for item in native.output if item.type == "mcp_call")
    receipt = ManualPassageReviewRequest(
        purpose=policy.catalog_reference_review, response_id=response.response_id,
        message_sha256=_hash(text), retrieval_sha256=_hash(retrieval.output),
        catalog_policy_sha256=canonical_digest(policy.model_dump(mode="json")),
    )
    return proposal, options, receipt


def catalog_review_request(proposal, triage, decision, response, policy, alert):
    """Only the live assessment may issue this receipt. Replays can only check it."""
    if not policy or not policy.catalog_reference_review or not is_rejected_proposal(triage, decision):
        return None
    try:
        original, _, receipt = _catalog_proposal(response, policy, _retrieved(response, policy))
        if original == proposal and verify_preparation(original, response, alert, policy) == (triage, decision):
            return receipt
    except (ValueError, KeyError, TypeError, RecursionError, AttributeError):
        return None
    return None


def is_manual_abstention(triage):
    return (triage.recommended_next_step == "manual_analysis" and not triage.execution_eligible
            and not triage.source_documents and not triage.procedure_found and triage.procedure is None
            and triage.procedure_match == "none" and triage.knowledge_coverage == "none"
            and triage.criticality_source == triage.corporate_criticality == "unknown"
            and not triage.escalation.required)


def _receipt(response_id, message, retrieval):
    return ManualPassageReviewRequest(response_id=response_id, message_sha256=_hash(message),
                                      retrieval_sha256=_hash(retrieval.output))


def manual_review_request(triage, response, policy):
    """A positive host receipt permits a documentary review of this response only."""
    if not policy or not policy.manual_passage_review or not is_manual_abstention(triage):
        return None
    rows = _retrieved(response, policy)
    if not rows:
        return None
    native = response.raw_representation.raw_representation
    try:
        proposal, message = _uncited_message(native, explicit_annotations=True)
        if proposal != triage or not _options(rows, policy):
            return None
    except (ValueError, KeyError, TypeError, RecursionError, AttributeError):
        return None
    retrieval, = (item for item in native.output if item.type == "mcp_call")
    return _receipt(response.response_id, message, retrieval)


@dataclass(frozen=True)
class PassageReview:
    """Rebuild from trusted host records before resolving a saved selection."""
    request_id: str
    execution_id: str
    affinity_sha256: str
    input_sha256: str
    assessment_sha256: str
    policy_sha256: str
    documentary_response_id: str
    retrieval_sha256: str
    options: tuple[_Option, ...]
    purpose: str = "passage_review_v1"

    @classmethod
    def prepare(cls, assessment, *, admitted: AdmittedIncidentWorkflowInput, affinity: ExecutionAffinity,
                policy: TriageEvidencePolicy, response, expected_response_id: str, request_id: str):
        # The host obtains the expected response ID and scope from its execution journal.
        require_identifier(request_id, "request_id")
        alert = admitted.alert
        request = assessment.documentary_review_request
        if assessment.alert_id != alert.alert_id or assessment.source_severity != alert.source_severity:
            raise ValueError("Assessment does not match the admission.")
        catalog_review = request is not None and request.purpose == "catalog_reference_review_v1"
        if catalog_review:
            if (request.purpose != policy.catalog_reference_review
                    or not is_rejected_proposal(assessment.triage, assessment.procedure_evidence)):
                raise ValueError("Catalog review is outside the installation policy or assessment.")
        elif request is not None:
            if policy.manual_passage_review != request.purpose or not is_manual_abstention(assessment.triage):
                raise ValueError("Manual review is outside the installation policy or assessment.")
        elif (assessment.triage.recommended_next_step != "knowledge_review"
                or assessment.triage.execution_eligible or assessment.triage.source_documents
                or getattr(assessment.procedure_evidence, "reason", None) != "unresolved_citation"):
            raise ValueError("Expected an uncited review for the admitted alert.")
        if not policy.knowledge or not expected_response_id or response.response_id != expected_response_id:
            raise ValueError("Missing catalog or response identity mismatch.")
        rows = _retrieved(response, policy)
        if rows is None:
            raise ValueError("Unverifiable documentary response.")
        native = response.raw_representation.raw_representation
        retrieval, = (item for item in native.output if item.type == "mcp_call")
        if catalog_review:
            proposal, options, expected = _catalog_proposal(response, policy, rows)
            if expected != request:
                raise ValueError("Catalog review differs from the host receipt.")
        else:
            proposal, message = _uncited_message(native, explicit_annotations=request is not None)
            options = _options(rows, policy)
            if request is not None and (not is_manual_abstention(proposal) or not options
                                        or request != _receipt(expected_response_id, message, retrieval)):
                raise ValueError("Original message or retrieval differs from the host review request.")
        reviewed, decision = verify_preparation(proposal, response, alert, policy)
        reviewed = reviewed.model_copy(update={"source_severity": alert.source_severity})
        if reviewed != assessment.triage or decision != assessment.procedure_evidence:
            raise ValueError("Response does not reproduce the original assessment.")
        return cls(
            request_id=request_id, execution_id=admitted.execution_id, affinity_sha256=affinity.fingerprint,
            input_sha256=incident_input_fingerprint(admitted),
            assessment_sha256=canonical_digest(assessment.model_dump(mode="json")),
            policy_sha256=canonical_digest(policy.model_dump(mode="json")),
            documentary_response_id=expected_response_id, retrieval_sha256=_hash(retrieval.output),
            options=options, purpose=request.purpose if request else "passage_review_v1",
        )

    def _scope(self):
        return dict(purpose=self.purpose, request_id=self.request_id, execution_id=self.execution_id,
                    affinity_sha256=self.affinity_sha256, input_sha256=self.input_sha256,
                    assessment_sha256=self.assessment_sha256, policy_sha256=self.policy_sha256,
                    documentary_response_id=self.documentary_response_id, retrieval_sha256=self.retrieval_sha256)

    @property
    def fingerprint(self):
        return canonical_digest({**self._scope(), "options": [opt.trace() for opt in self.options]})

    def _labels(self):
        prefix = self.fingerprint[:16]
        return {f"{prefix}-{i}": opt for i, opt in enumerate(self.options, 1)}

    def choices(self):
        """Only approved excerpts and request-local labels may be offered."""
        return {label: opt.document.excerpt for label, opt in self._labels().items()}

    def resolve(self, *, recorded_fingerprint: str, selection_response_id: str, selection_json: str):
        """The trusted caller supplies the recorded fingerprint, never the model."""
        require_identifier(selection_response_id, "selection_response_id")
        if self.fingerprint != recorded_fingerprint or selection_response_id == self.documentary_response_id:
            raise ValueError("Selection belongs to another request.")
        payload = json.loads(selection_json, object_pairs_hook=_unique_keys)
        if not isinstance(payload, dict) or set(payload) != {"pasaje"} or type(payload["pasaje"]) is not str:
            raise ValueError("Invalid selection.")
        label = payload["pasaje"]
        options = self._labels()
        if label != "ninguno" and label not in options:
            raise ValueError("Selection outside this request.")
        return {**self._scope(), "map_sha256": recorded_fingerprint, "selection_response_id": selection_response_id,
                "selection_sha256": _hash(selection_json), "selection": label,
                "review_only": True, "match": None if label == "ninguno" else options[label].trace()}
