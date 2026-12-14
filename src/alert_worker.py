"""Consume one durable alert from the installation configured for this process."""
import argparse
import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
import json
import os

from azure.identity import ManagedIdentityCredential as SyncManagedIdentityCredential
from azure.identity.aio import ManagedIdentityCredential

from src.agents.catalog import AgentKey
from src.agents.knowledge_recovery import RecoveryGraphAgents
from src.agents.production_communication_runner import build_foundry_production_agents
from src.agents.production_settings import build_foundry_production_settings
from src.config.foundry_deployment import build_foundry_deployment_configuration
from src.config.passage_selector_task import PROFILE_HASH_KEY, PassageSelectorTask
from src.config.knowledge_recovery_release import KnowledgeRecoveryBinding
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

    recovery_workflow_factory: Callable | None = None

    recovery_binding: KnowledgeRecoveryBinding | None = None

    passage_credential_factory: Callable | None = None

    def review_passage(self, execution_id, *, task=None):
        require_identifier(execution_id, "execution_id")
        if self.passage_reviews is None or self.passage_credential_factory is None:
            raise ValueError("The installation has no passage review policy.")
        if task is not None:
            if task.execution_id != execution_id:
                raise ValueError("Selector task is for another execution.")
            self.passage_reviews.verify_selector_profile(task)
        with self.passage_credential_factory() as credential:
            source = self.passage_reviews.documentary_response(execution_id, credential)
            if task is None:
                return self.passage_reviews.inspect_selection(execution_id, source)
            review = self.passage_reviews.select_passage(execution_id, source, binding=task.binding, credential=credential)
        return dict(state=review.state, execution_id=execution_id, request_id=review.plan.request_id,
                    map_sha256=review.plan.fingerprint, selection_response_id=review.response_id, card=review.card)

    def inspect_bound_recovery(self):
        binding = self.recovery_binding
        if binding is None or self.recovery_workflow_factory is None or self.knowledge_recoveries is None:
            raise ValueError("An explicit recovery release binding is required.")
        state, value = self.knowledge_recoveries.resume_state(binding.execution_id, binding.origin)
        graph = self.recovery_workflow_factory()
        if graph.graph_signature_hash != binding.origin.graph_sha256 or (
                state == "available" and graph.graph_signature_hash != value.graph_signature_hash):
            raise ValueError("Recovery graph differs from the original checkpoint.")
        return {"execution_id": binding.execution_id, "state": state,
                "executor_affinity_sha256": binding.executor_affinity_sha256,
                "admitted_affinity_sha256": binding.admitted.fingerprint,
                "graph_sha256": graph.graph_signature_hash}

    async def recover(self, execution_id, origin):
        if self.recovery_agent_factory is None or self.knowledge_recoveries is None:
            raise ValueError("The installation has no Knowledge recovery policy.")
        return await run_recovered_triage(store=self.knowledge_recoveries, execution_id=execution_id, origin=origin,
                                          agent_factory=self.recovery_agent_factory, workflow_factory=self.recovery_workflow_factory or self.workflow_factory)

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
            review = decision.outcome["request"].get("documentary_review_request")
            if result["outcome_kind"] == "initial_triage" and review:
                result["documentary_review"] = review["purpose"]
        return result


def first_start_checkpoint_types():
    return admitted_incident_checkpoint_allowed_types() | {
        "src.workflows.incident_resolution.initial_triage:InitialTriageAssessment",
        "src.workflows.incident_resolution.uncited_proposal:UncitedProcedureProposal",
        "src.workflows.incident_resolution.triage_evidence:ProcedureEvidenceDecision",
        "src.workflows.incident_resolution.triage_evidence:CitedCatalogStep",
        "src.workflows.incident_resolution.triage_evidence:ManualPassageReviewRequest",
        "src.workflows.incident_resolution.knowledge_evidence:KnowledgeEvidence",
        "src.workflows.incident_resolution.knowledge_evidence:UncitedCatalogMatch",
        "pydantic_core._pydantic_core:TzInfo",  # JSON-rehydrated alert timestamps with an offset.
    }


def build_alert_worker(environment, *, recovery_binding: KnowledgeRecoveryBinding | None = None):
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
    recovery_scope = scope
    if recovery_binding is not None:
        recovery_binding.verify_executor(scope)
        if evidence_policy is None or evidence_policy.knowledge is None:
            raise ValueError("The recovery binding requires a Knowledge evidence policy.")
        recovery_scope = recovery_binding.admitted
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
        recoveries = AzureSqlKnowledgeRecoveryStore(connection_factory=connect, execution_affinity=recovery_scope,
                        release_binding=recovery_binding,
                        deployment=deployment, allowed_checkpoint_types=first_start_checkpoint_types())
        recovery_factory = partial(RecoveryGraphAgents, store=recoveries, deployment=deployment,
                                   evidence_policy=evidence_policy,
                                   credential_factory=partial(ManagedIdentityCredential, client_id=foundry.managed_identity_client_id))
    return AlertWorker(AzureSqlFirstStartStore(connection_factory=connect, execution_affinity=scope),
                       partial(build_initial_triage_workflow, agents=agents, affinity=scope, execution_store=executions,
                               evidence_policy=evidence_policy, triage_definition=deployment.catalog[AgentKey.ALERT_TRIAGE]),
                       AzureSqlCheckpointStorage(connection_factory=connect, allowed_checkpoint_types=sorted(first_start_checkpoint_types())),
                       conversation, passage_reviews=reviews,
                       passage_credential_factory=partial(SyncManagedIdentityCredential, client_id=foundry.managed_identity_client_id),
                       knowledge_recoveries=recoveries, recovery_agent_factory=recovery_factory, recovery_binding=recovery_binding,
                       recovery_workflow_factory=partial(build_initial_triage_workflow, agents=agents, affinity=recovery_scope,
                           execution_store=None, evidence_policy=evidence_policy,
                           triage_definition=deployment.catalog[AgentKey.ALERT_TRIAGE]) if recovery_binding is not None else None)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check-config", action="store_true", help="Validate the installation and build the graph locally")
    mode.add_argument("--once", action="store_true", help="Process at most one queued or pending alert")
    mode.add_argument("--execution-id", help="Process this exact admitted or pending inbox ID")
    mode.add_argument("--inspect-recovery-binding", metavar="FILE", help="Verify one release pairing and read the checkpoint")
    mode.add_argument("--inspect-passage", metavar="EXECUTION_ID", help="Read the documentary map and selector input digest")
    mode.add_argument("--select-passage", metavar="FILE", help="Run the hash-pinned review-only selector task")
    parser.add_argument("--binding-sha256", help="Expected SHA-256 from the installation manifest")
    args = parser.parse_args(argv)
    if bool(args.inspect_recovery_binding or args.select_passage) != bool(args.binding_sha256):
        parser.error("--binding-sha256 is required only with a recovery or selector binding file")
    if args.inspect_recovery_binding:
        binding = KnowledgeRecoveryBinding.load(args.inspect_recovery_binding, args.binding_sha256)
        worker = build_alert_worker(os.environ, recovery_binding=binding)
        print(json.dumps(worker.inspect_bound_recovery(), sort_keys=True))
        return 0
    if args.select_passage:
        task = PassageSelectorTask.load(args.select_passage, args.binding_sha256, os.environ.get(PROFILE_HASH_KEY))
        result = build_alert_worker(os.environ).review_passage(task.execution_id, task=task)
        print(json.dumps(result, sort_keys=True))
        return 0 if result["state"] in {"recorded", "no_options"} else 2
    worker = build_alert_worker(os.environ)
    if args.inspect_passage:
        print(json.dumps(worker.review_passage(args.inspect_passage), sort_keys=True))
        return 0
    if args.check_config:
        worker.workflow_factory()
        result = {"state":"configured"}
    else:
        result = asyncio.run(worker.consume(args.execution_id))
    print(json.dumps(result, sort_keys=True))
    return int(result["state"] not in ("idle", "configured", "recorded"))


if __name__ == "__main__":
    raise SystemExit(main())
