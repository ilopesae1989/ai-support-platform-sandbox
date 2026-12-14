"""Verify recovered Triage attribution across transactions in a local SQL Server Developer."""
from contextlib import closing
from copy import deepcopy
from functools import partial
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src.agents.catalog import AgentKey
from src.alert_worker import first_start_checkpoint_types
from src.persistence.azure_sql.checkpoint_storage import AzureSqlCheckpointStorage
from src.persistence.azure_sql.knowledge_recovery_store import AzureSqlKnowledgeRecoveryStore, KnowledgeRecoveryOrigin
from src.runtime.incident_first_start import run_first_triage, triage_outcome
from src.workflows.incident_resolution.executors.knowledge import KnowledgeExecutor
from src.workflows.incident_resolution.initial_triage import InitialTriageAssessment, build_initial_triage_workflow
from src.workflows.incident_resolution.uncited_proposal import UncitedProcedureProposal
from tests.persistence.azure_sql.test_uncited_proposal_sql_server import DDL, sql_alert, sql_case
from tests.runtime.test_uncited_proposal import original_text
from tests.workflows.incident_resolution.test_routing import create_context

pytestmark = pytest.mark.local_container


@pytest.mark.asyncio
async def test_recovery_proposal_follows_its_journal(sql_case, original_text):
    case = sql_case
    checkpoint_types = sorted(first_start_checkpoint_types())
    checkpoints = AzureSqlCheckpointStorage(connection_factory=case.factory, allowed_checkpoint_types=checkpoint_types)
    classification = create_context(procedure_match="none", execution_eligible=False,
                                    recommended_next_step="manual_analysis", procedure_found=False).classification
    agents = SimpleNamespace(
        deployment_fingerprint=case.scope.foundry_sha256,
        run_classification=AsyncMock(return_value=classification.model_copy(update={"alert_id": case.alert.alert_id})),
        run_knowledge=AsyncMock(side_effect=RuntimeError("Synthetic initial Knowledge failure")),
    )
    with pytest.raises(RuntimeError, match="workflow reported a failure"):
        await run_first_triage(store=case.worker, execution_id=case.eid, checkpoint_storage=checkpoints,
                               workflow_factory=partial(build_initial_triage_workflow, agents, case.scope, case.ledger))
    saved = await checkpoints.list_checkpoints(workflow_name="incident-initial-triage")
    checkpoint, = [cp for cp in saved if cp.state.get("incident_execution_id") == case.eid]
    original_attempt = str(uuid4())
    catalog = {role: SimpleNamespace(name=role.value, version="1") for role in (
        AgentKey.CLASSIFICATION, AgentKey.KNOWLEDGE, AgentKey.ALERT_TRIAGE
    )}
    with closing(case.factory(autocommit=True)) as db, closing(db.cursor()) as cursor:
        for name in ("e3_foundry_request_events_v1.sql", "e3_knowledge_recovery_v1.sql"):
            cursor.execute((DDL / "candidates" / name).read_text(encoding="utf-8-sig"))
        raw, = cursor.execute("SELECT payload_json FROM dbo.workflow_checkpoints WHERE checkpoint_id=%(id)s",
                              {"id": checkpoint.checkpoint_id}).fetchone()
        for role in (AgentKey.CLASSIFICATION, AgentKey.KNOWLEDGE):
            success = role == AgentKey.CLASSIFICATION
            client_id = str(uuid4())
            observed = {
                "entrada_agente": {}, "envio_reservado": {}, "cabeceras": {"http": 200 if success else 400},
                "respuesta": {"rid": "resp_initial", "status": "completed"} if success else {"code": "tool_user_error"},
                "salida_agente": {"state": "validado_por_consumidor" if success else "FOUNDRY_HTTP_400"},
            }
            for phase, fields in observed.items():
                values = dict(eid=case.eid, attempt=original_attempt, role=role.value, client=client_id,
                              phase=phase, http=None, rid=None, status=None, code=None, state=None)
                values.update(fields)
                cursor.execute("""INSERT dbo.e3_foundry_request_events
                    (execution_id,attempt_id,agent_role,agent_name,agent_version,phase,client_request_id,
                     http_status,response_id,response_status,service_code,consumer_state)
                    VALUES (%(eid)s,%(attempt)s,%(role)s,%(role)s,'1',%(phase)s,%(client)s,
                            %(http)s,%(rid)s,%(status)s,%(code)s,%(state)s)""", values)
    message, = checkpoint.messages["first-start-" + case.scope.fingerprint]
    origin = KnowledgeRecoveryOrigin(
        original_attempt, checkpoint.checkpoint_id, sha256(raw.encode()).hexdigest(),
        checkpoint.graph_signature_hash, sha256(KnowledgeExecutor._build_prompt(message.data).encode()).hexdigest(),
    )
    store = AzureSqlKnowledgeRecoveryStore(
        connection_factory=case.factory, execution_affinity=case.scope, allowed_checkpoint_types=checkpoint_types,
        deployment=SimpleNamespace(fingerprint=case.scope.foundry_sha256, catalog=catalog),
    )
    winner = store.reserve(case.eid, origin)
    for role in (AgentKey.KNOWLEDGE, AgentKey.ALERT_TRIAGE):
        for phase in ("entrada_agente", "envio_reservado"):
            store.record_event(case.eid, winner, phase, role=role)
        store.record_event(case.eid, winner, "cabeceras", role=role, http_status=200)
        store.record_event(case.eid, winner, "respuesta", role=role,
                           response_id="resp_" + role.value, response_status="completed")
    store.record_event(case.eid, winner, "salida_agente", consumer_state="validado_por_consumidor")

    alert = case.alert
    triage = catalog[AgentKey.ALERT_TRIAGE]
    audit = UncitedProcedureProposal(
        reason="procedure_claim_without_citations", agent=triage.name, version=triage.version,
        response_id="resp_alert_triage", original_text=original_text,
        message_sha256=sha256(original_text.encode("utf-8")).hexdigest(),
    )
    manual = audit.manual_result(source_severity=alert.source_severity,
                                 affected_resource=alert.affected_resource, affected_service=alert.service)
    outcome = triage_outcome(InitialTriageAssessment(
        alert_id=alert.alert_id, source_severity=alert.source_severity, triage=manual, uncited_proposal=audit,
    ), alert.alert_id)
    finish = partial(store.finish_recovery, case.eid, origin, winner, "resp_knowledge", "resp_alert_triage", "validated")
    discrepancies = []
    for field, value in (("agent", "other"), ("version", "2"), ("response_id", "resp_other")):
        different = deepcopy(outcome)
        different["request"]["uncited_proposal"][field] = value
        discrepancies.append(different)
        with pytest.raises(ValueError, match="proposal.*journal"):
            finish(different)
        assert store.resume_state(case.eid, origin) == ("reconcile", None)
    assert finish(outcome) == outcome
    assert finish(outcome) == outcome
    assert store.resume_state(case.eid, origin) == ("recorded", outcome)
    for different in discrepancies:
        # Seed the shape a release predating the attribution check could have stored.
        with closing(case.factory(autocommit=True)) as db, closing(db.cursor()) as cursor:
            cursor.execute("UPDATE dbo.incident_workflow_starts SET outcome_json=%(doc)s WHERE execution_id=%(eid)s",
                           {"doc": json.dumps(different), "eid": case.eid})
        with pytest.raises(ValueError, match="proposal.*journal"):
            store.resume_state(case.eid, origin)
