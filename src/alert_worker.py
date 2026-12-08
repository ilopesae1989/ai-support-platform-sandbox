"""Consume one durable alert from the installation configured for this process."""
import argparse
import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
import json
import os

from azure.identity.aio import ManagedIdentityCredential

from src.agents.catalog import AgentKey
from src.agents.knowledge_recovery import RecoveryGraphAgents
from src.agents.production_communication_runner import build_foundry_production_agents
from src.agents.production_settings import build_foundry_production_settings
from src.config.foundry_deployment import build_foundry_deployment_configuration
from src.config.procedure_configuration import build_procedure_configuration
from src.config.release_identity import build_execution_affinity
from src.persistence.azure_sql.checkpoint_storage import AzureSqlCheckpointStorage
from src.persistence.azure_sql.connection_provider import AzureSqlManagedIdentitySettings, build_mssql_python_connection_factory
from src.persistence.azure_sql.execution_store import AzureSqlExecutionStore
from src.persistence.azure_sql.first_start_store import AzureSqlFirstStartStore, InvalidInboxEvent
from src.persistence.azure_sql.passage_review_store import AzureSqlPassageReviewStore
from src.persistence.azure_sql.knowledge_recovery_store import AzureSqlKnowledgeRecoveryStore
from src.persistence.azure_sql.pending_approval_store import AzureSqlPendingApprovalStore
from src.runtime.execution_affinity import require_identifier
from src.runtime.incident_continuation_codec import ContinuationPayloadCodec
from src.runtime.incident_first_start import run_first_triage
from src.runtime.recovered_triage import run_recovered_triage
from src.runtime.procedure.authorized_approval import AuthorizedApprovalInvocation
from src.workflows.incident_resolution.checkpoint_storage import admitted_incident_checkpoint_allowed_types
from src.workflows.incident_resolution.initial_triage import build_initial_triage_workflow


@dataclass(frozen=True)
class AlertWorker:
    store: AzureSqlFirstStartStore
    workflow_factory: partial
    checkpoints: AzureSqlCheckpointStorage
    conversation_id: str
    passage_reviews: AzureSqlPassageReviewStore | None = None
    knowledge_recoveries: AzureSqlKnowledgeRecoveryStore | None = None
    recovery_agent_factory: Callable[..., RecoveryGraphAgents] | None = None

    async def recover(self, execution_id, origin):
        if self.recovery_agent_factory is None or self.knowledge_recoveries is None:
            raise ValueError("The installation has no Knowledge recovery policy.")
        return await run_recovered_triage(store=self.knowledge_recoveries, execution_id=execution_id, origin=origin,
                                          agent_factory=self.recovery_agent_factory, workflow_factory=self.workflow_factory)

    async def consume(self, execution_id=None):
        if execution_id is not None:
            return await self._consume_id(execution_id)
        ready = await asyncio.to_thread(self.store.ready)
        if ready:
            return await self._consume_id(ready[0])

        invalid_count = 0
        first_invalid = None
        async for candidate in self._pending_ids():
            try:
                result = await self._consume_id(candidate)
                break
            except InvalidInboxEvent:
                invalid_count += 1
                first_invalid = first_invalid or candidate
        else:
            result = {"state": "invalid_pending" if invalid_count else "idle"}
        if invalid_count:
            result.update(invalid_pending_count=invalid_count, first_invalid_id=first_invalid)
        return result

    async def _pending_ids(self):
        # Keep a finite scan even if new events continue to arrive.
        through = await asyncio.to_thread(self.store.last_pending_id)
        after = ""
        while through is not None and after != through:
            page = await asyncio.to_thread(self.store.pending_page, after, through)
            if not page:
                return
            for execution_id in page:
                yield execution_id
            after = page[-1]

    async def _consume_id(self, execution_id):
        require_identifier(execution_id, "execution_id")
        admission = await asyncio.to_thread(self.store.admit_inbox_alert, execution_id,
                                            configured_conversation_id=self.conversation_id)
        if admission == "previously_admitted_without_start_record":
            return {"execution_id":execution_id, "state":admission}
        if admission not in ("queued", "already_queued"):
            raise ValueError("Unknown admission result.")
        decision = await run_first_triage(store=self.store, execution_id=execution_id,
                                          workflow_factory=self.workflow_factory, checkpoint_storage=self.checkpoints)
        result = {"execution_id":execution_id, "state":decision.state}
        if decision.outcome is not None:
            result["outcome_kind"] = decision.outcome["kind"]
        return result


def first_start_checkpoint_types():
    return admitted_incident_checkpoint_allowed_types() | {
        "src.workflows.incident_resolution.initial_triage:InitialTriageAssessment",
        "src.workflows.incident_resolution.triage_evidence:ProcedureEvidenceDecision",
        "src.workflows.incident_resolution.triage_evidence:CitedCatalogStep",
        "src.workflows.incident_resolution.knowledge_evidence:KnowledgeEvidence",
        "src.workflows.incident_resolution.knowledge_evidence:UncitedCatalogMatch",
        "pydantic_core._pydantic_core:TzInfo",  # JSON-rehydrated alert timestamps with an offset.
    }


def build_alert_worker(environment):
    conversation = environment.get("ALERT_TRIAGE_CONVERSATION_ID")
    if type(conversation) is not str or not conversation or conversation != conversation.strip():
        raise ValueError("An exact trusted ALERT_TRIAGE_CONVERSATION_ID is required.")
    deployment = build_foundry_deployment_configuration(environment)
    procedures = build_procedure_configuration(environment)
    scope = build_execution_affinity(environment, deployment=deployment, procedures=procedures)
    if scope is None:
        raise ValueError("Configure the first-start release manifest, hash and installation.")
    evidence_policy = procedures.triage_evidence_policy()
    if evidence_policy is not None and evidence_policy.knowledge is not None:
        selected = deployment.catalog[AgentKey.KNOWLEDGE]
        expected = evidence_policy.knowledge
        if (selected.name, selected.version) != (expected.agent, expected.version):
            raise ValueError("Knowledge evidence policy requires the selected Knowledge agent name and version.")
    foundry = build_foundry_production_settings(environment)
    sql = AzureSqlManagedIdentitySettings(environment["AZURE_SQL_SERVER"], environment["AZURE_SQL_DATABASE"],
                                         environment["AZURE_SQL_MANAGED_IDENTITY_CLIENT_ID"])
    if not sql.managed_identity_client_id or not foundry.managed_identity_client_id:
        raise ValueError("First-start requires explicit SQL and Foundry managed identities.")
    agents = build_foundry_production_agents(foundry, catalog=deployment.catalog, deployment_fingerprint=deployment.fingerprint)
    connect = build_mssql_python_connection_factory(sql)
    # Review is an explicit operation after triage. Consuming an alert never reserves a selection.
    reviews = None
    if evidence_policy is not None and evidence_policy.knowledge is not None:
        reviews = AzureSqlPassageReviewStore(
            connection_factory=connect, execution_affinity=scope,
            deployment=deployment, procedures=procedures,
        )
    executions = AzureSqlExecutionStore(connection_factory=connect, execution_affinity=scope,
                    payload_codec=ContinuationPayloadCodec(invocation_type=AuthorizedApprovalInvocation),
                    approval_store=AzureSqlPendingApprovalStore(connection_factory=connect))
    recoveries = None
    recovery_factory = None
    if reviews is not None:
        recoveries = AzureSqlKnowledgeRecoveryStore(connection_factory=connect, execution_affinity=scope,
                        deployment=deployment, allowed_checkpoint_types=first_start_checkpoint_types())
        recovery_factory = partial(RecoveryGraphAgents, store=recoveries, deployment=deployment,
                                   evidence_policy=evidence_policy,
                                   credential_factory=partial(ManagedIdentityCredential, client_id=foundry.managed_identity_client_id))
    return AlertWorker(AzureSqlFirstStartStore(connection_factory=connect, execution_affinity=scope),
                       partial(build_initial_triage_workflow, agents=agents, affinity=scope, execution_store=executions,
                               evidence_policy=evidence_policy),
                       AzureSqlCheckpointStorage(connection_factory=connect, allowed_checkpoint_types=sorted(first_start_checkpoint_types())),
                       conversation, passage_reviews=reviews,
                       knowledge_recoveries=recoveries, recovery_agent_factory=recovery_factory)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check-config", action="store_true", help="Validate the installation and build the graph locally")
    mode.add_argument("--once", action="store_true", help="Process at most one queued or pending alert")
    mode.add_argument("--execution-id", help="Process this exact admitted or pending inbox ID")
    args = parser.parse_args(argv)
    worker = build_alert_worker(os.environ)
    if args.check_config:
        worker.workflow_factory()
        result = {"state":"configured"}
    else:
        result = asyncio.run(worker.consume(args.execution_id))
    print(json.dumps(result, sort_keys=True))
    return int(result["state"] not in ("idle", "configured", "recorded"))


if __name__ == "__main__":
    raise SystemExit(main())
