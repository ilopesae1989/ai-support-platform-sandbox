"""Resume only the classified first-start checkpoint, ending at the durable initial assessment."""
import asyncio

from agent_framework import InMemoryCheckpointStorage

from src.agents.knowledge_recovery import RecoveryReconciliationRequired
from src.runtime.incident_first_start import _RunCheckpointStorage, triage_outcome


async def run_recovered_triage(*, store, execution_id, origin, agent_factory, workflow_factory):
    def result(state, outcome=None):
        return {"execution_id": execution_id, "state": state, "outcome": outcome}

    state, value = await asyncio.to_thread(store.resume_state, execution_id, origin)
    if state != "available":
        return result(state, value)
    checkpoint = value
    agents = agent_factory(execution_id=execution_id, origin=origin)
    workflow = workflow_factory(agents=agents)
    if workflow.graph_signature_hash != origin.graph_sha256 or checkpoint.graph_signature_hash != workflow.graph_signature_hash:
        raise ValueError("The recovery graph must match the admitted graph.")
    # Keep the original checkpoint immutable. On a partial send the next caller reconciles SQL.
    local = _RunCheckpointStorage(InMemoryCheckpointStorage())
    anchor = await local.save(checkpoint)
    if anchor != origin.checkpoint_id:
        raise ValueError("Unexpected classified checkpoint.")
    alert_id = next(iter(checkpoint.messages.values()))[0].data.alert.alert_id
    outcome = None
    async for event in workflow.run(checkpoint_id=anchor, checkpoint_storage=local, stream=True):
        local.verify()
        if event.type in ("request_info", "error", "failed", "executor_failed"):
            raise RecoveryReconciliationRequired("Reconcile the recovery events before proceeding.")
        if event.type == "output":
            if outcome is not None:
                raise ValueError("Expected one terminal assessment.")
            outcome = triage_outcome(event.data, alert_id)
    local.verify()
    if outcome is None:
        raise RecoveryReconciliationRequired("No terminal assessment was received.")
    return result("recorded", await asyncio.to_thread(agents.finish, outcome))
