"""First entry to the incident graph, for qualified informational triage outcomes."""
import asyncio
from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

from src.workflows.incident_resolution.initial_triage import InitialTriageAssessment
from src.workflows.incident_resolution.models import KnowledgeReviewRequest, ManualAnalysisRequest
from src.workflows.incident_resolution.workflow_input import AdmittedIncidentWorkflowInput


@dataclass(frozen=True)
class StartDecision:
    state: Literal["reserved", "unconfirmed", "recorded"]
    workflow_input: AdmittedIncidentWorkflowInput
    outcome: dict | None = None


_OUTCOME_TYPES = {"manual_analysis": ManualAnalysisRequest, "knowledge_review": KnowledgeReviewRequest,
                  "initial_triage": InitialTriageAssessment}


def triage_outcome(data, alert_id):
    kinds = {model: kind for kind, model in _OUTCOME_TYPES.items()}
    if type(data) not in kinds or data.alert_id != alert_id:
        raise ValueError("Unexpected output or different alert; reconcile the run.")
    return {"kind": kinds[type(data)], "request": data.model_dump(mode="json")}


def validate_outcome(doc, alert_id):
    if not isinstance(doc, dict) or set(doc) != {"kind", "request"}:
        raise ValueError("Invalid recorded triage outcome.")
    if doc["kind"] not in _OUTCOME_TYPES:
        raise ValueError("Unknown triage outcome.")
    value = _OUTCOME_TYPES[doc["kind"]].model_validate(doc["request"])
    if triage_outcome(value, alert_id) != doc:
        raise ValueError("Triage outcome differs from the admitted alert or stored contract.")
    return doc


class _RunCheckpointStorage:
    """Track save failures for this run even when the SDK logs them and continues."""
    def __init__(self, storage):
        self.storage = storage
        self.save_error = None

    def __getattr__(self, name):
        return getattr(self.storage, name)

    async def save(self, checkpoint):
        try:
            return await self.storage.save(checkpoint)
        except Exception as exc:
            self.save_error = exc
            raise

    def verify(self):
        if self.save_error is not None:
            raise RuntimeError("Checkpoint save failed; reconcile the reserved start.") from self.save_error


async def run_first_triage(*, store, execution_id, workflow_factory, checkpoint_storage):
    """Return a prior result, signal an unresolved start, or invoke the graph once.

    The stored conversation was fixed on admission. The graph factory is local and effect-free.
    Each call has a fresh token. A subsequent call can never act as its predecessor.
    """
    if checkpoint_storage is None:
        raise ValueError("Explicit checkpoint storage is required.")
    token = str(uuid4())
    workflow = workflow_factory()
    decision = await asyncio.to_thread(store.reserve, execution_id, token)
    if decision.state != "reserved":
        return decision
    admitted = decision.workflow_input
    result = None
    checkpoints = _RunCheckpointStorage(checkpoint_storage)
    async for event in workflow.run(admitted, stream=True, checkpoint_storage=checkpoints):
        checkpoints.verify()
        if event.type == "request_info":
            raise ValueError("Approval checkpoint requires the HITL host; reconcile this execution.")
        if event.type in ("error", "failed", "executor_failed"):
            raise RuntimeError("The workflow reported a failure; reconcile this execution.")
        if event.type == "output":
            if result is not None:
                raise ValueError("More than one terminal output; reconcile this execution.")
            result = triage_outcome(event.data, admitted.alert.alert_id)
    checkpoints.verify()
    if result is None:
        raise ValueError("Missing terminal triage output; reconcile this execution.")
    await asyncio.to_thread(store.finish, execution_id, token, result)
    return StartDecision("recorded", admitted, result)


async def consume_next_first_start(*, store, workflow_factory, checkpoint_storage):
    """Poll a scoped page and attempt its first entry. Other workers may claim it first."""
    page = await asyncio.to_thread(store.ready)
    if not page:
        return None
    return await run_first_triage(store=store, execution_id=page[0], workflow_factory=workflow_factory,
                                  checkpoint_storage=checkpoint_storage)
