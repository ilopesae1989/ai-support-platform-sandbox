"""One recovery claim across independent transactions on an admitted, failed workflow."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from functools import partial
from hashlib import sha256
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src.agents.catalog import AgentKey
from src.alert_worker import first_start_checkpoint_types
from src.persistence.azure_sql.knowledge_recovery_store import AzureSqlKnowledgeRecoveryStore, KnowledgeRecoveryOrigin
from src.runtime.incident_first_start import run_first_triage, triage_outcome
from src.workflows.incident_resolution.executors.knowledge import KnowledgeExecutor
from src.workflows.incident_resolution.initial_triage import InitialTriageAssessment, build_initial_triage_workflow
from src.workflows.incident_resolution.uncited_proposal import UncitedProcedureProposal
from tests.runtime.test_alert_worker import Checkpoints
from tests.runtime.test_incident_first_start import case, execute
from tests.runtime.test_passage_review_store import Connection, Cursor, sqlite_schema
from tests.runtime.test_uncited_proposal import original_text
from tests.workflows.incident_resolution.test_routing import create_context


class RecoveryCursor(Cursor):
    def execute(self, sql, parameters):
        if "SELECT TOP (2)" in sql:
            sql = sql.replace("SELECT TOP (2)", "SELECT").replace("JSON_VALUE", "json_extract").replace("=N'", "='")
            sql = sql.replace(" COLLATE Latin1_General_100_BIN2", "") + " LIMIT 2"
        if "OUTPUT inserted.execution_id" in sql:
            sql = (sql.replace("OUTPUT inserted.execution_id", "").replace("SYSUTCDATETIME()", "CURRENT_TIMESTAMP")
                   .replace("CONVERT(uniqueidentifier,%(token)s)", "%(token)s") + " RETURNING execution_id")
        return super().execute(sql, parameters)


class RecoveryConnection(Connection):
    def cursor(self):
        return self.db.cursor(factory=RecoveryCursor)


@pytest.fixture
def recovery(case):
    case.admit()
    classification = create_context(procedure_match="none", execution_eligible=False,
                                    recommended_next_step="manual_analysis", procedure_found=False).classification
    agents = SimpleNamespace(deployment_fingerprint=case.scope.foundry_sha256,
                             run_classification=AsyncMock(return_value=classification.model_copy(
                                 update={"alert_id":case.alert.alert_id})),
                             run_knowledge=AsyncMock(side_effect=RuntimeError("knowledge failure")))
    checkpoints = Checkpoints()
    with pytest.raises(Exception):
        asyncio.run(run_first_triage(store=case.worker, execution_id=case.eid, checkpoint_storage=checkpoints,
                    workflow_factory=partial(build_initial_triage_workflow, agents, case.scope, case.ledger)))
    agents.run_classification.assert_awaited_once()
    agents.run_knowledge.assert_awaited_once()
    saved = asyncio.run(checkpoints.list_checkpoints(workflow_name="incident-initial-triage"))
    cp, = [item for item in saved if item.state.get("incident_execution_id") == case.eid]
    raw = checkpoints.storage._encode_checkpoint(cp)
    msg, = cp.messages["first-start-" + case.scope.fingerprint]
    original = str(uuid4())
    origin = KnowledgeRecoveryOrigin(original, cp.checkpoint_id, sha256(raw.encode()).hexdigest(),
                                     cp.graph_signature_hash, sha256(KnowledgeExecutor._build_prompt(msg.data).encode()).hexdigest())
    catalog = {role:SimpleNamespace(name="agent-"+role,version=ver) for role,ver in (("classification","1"),("knowledge","3"))}
    with closing(sqlite3.connect(case.path)) as db, db:
        db.execute("CREATE TABLE workflow_checkpoints (checkpoint_id TEXT PRIMARY KEY,workflow_name,payload_json)")
        db.execute("INSERT INTO workflow_checkpoints VALUES (?,?,?)", (cp.checkpoint_id, cp.workflow_name,raw))
        db.executescript(sqlite_schema("e3_foundry_request_events_v1.sql"))
        db.executescript(sqlite_schema("e3_knowledge_recovery_v1.sql"))
        for role, definition in catalog.items():
            success = role == "classification"
            client = str(uuid4())
            for stage in ("entrada_agente","envio_reservado","cabeceras","respuesta","salida_agente"):
                db.execute("""INSERT INTO e3_foundry_request_events(execution_id,attempt_id,agent_role,agent_name,
                        agent_version,phase,client_request_id,http_status,response_id,response_status,service_code,consumer_state)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (case.eid,original,role,definition.name,definition.version,stage,client,
                         (200 if success else 400) if stage=="cabeceras" else None,
                         "resp_fixture" if stage=="respuesta" and success else None,
                         "completed" if stage=="respuesta" and success else None,
                         "tool_user_error" if stage=="respuesta" and not success else None,
                         ("validado_por_consumidor" if success else "FOUNDRY_HTTP_400") if stage=="salida_agente" else None))
    catalog["alert_triage"] = SimpleNamespace(name="agent-triage", version="15")
    def store(*,lost=False,scope=case.scope,binding=None):
        return AzureSqlKnowledgeRecoveryStore(connection_factory=partial(RecoveryConnection,case.path,lost),
                   execution_affinity=scope, release_binding=binding, deployment=SimpleNamespace(fingerprint=scope.foundry_sha256,catalog=catalog),
                   allowed_checkpoint_types=first_start_checkpoint_types())
    return origin, store


def test_competing_claims_and_replay(case, recovery):
    origin, store = recovery
    assert store().inspect(case.eid, origin).state == "available"
    with ThreadPoolExecutor(4) as pool:
        claims = list(pool.map(lambda _:store().reserve(case.eid, origin),range(4)))
    assert sorted(x.state for x in claims) == ["reconcile"]*3+["reserved"]
    received = store().inspect(case.eid, origin)
    assert {(x.recovery_attempt_id,x.client_request_id) for x in claims} == {(received.recovery_attempt_id,received.client_request_id)}
    assert len({origin.original_attempt_id,received.recovery_attempt_id,received.client_request_id}) == 3
    assert execute(case,"SELECT COUNT(*) FROM e3_foundry_request_events") == [(10,)]
    [(first_owner, outcome)] = execute(case,"SELECT owner_token,outcome_json FROM incident_workflow_starts")
    assert outcome is None
    assert execute(case,"SELECT owner_sha256 FROM e3_knowledge_recoveries")==[(sha256(first_owner.encode()).hexdigest(),)]
    with pytest.raises(ValueError):
        store().reserve(case.eid,replace(origin,prompt_sha256="1"*64))
    execute(case,"UPDATE incident_workflow_starts SET owner_token=?",(str(uuid4()),))
    with pytest.raises(ValueError):
        store().inspect(case.eid,origin)


def test_lost_commit_ack_is_never_another_send(case,recovery):
    origin,store=recovery
    with pytest.raises(OSError):
        store(lost=True).reserve(case.eid,origin)
    reread = store().reserve(case.eid,origin)
    assert reread.state=="reconcile" and reread==store().inspect(case.eid,origin)
    assert execute(case,"SELECT COUNT(*) FROM e3_knowledge_recoveries")==[(1,)]


@pytest.mark.parametrize("change",["no_owner","outcome","installation","release","attempt","checkpoint","bytes","graph","prompt",
                                   "missing_phase","new_role","unknown_effect","success","agent","version","response","client"])
def test_foreign_or_unconfirmed_input_blocks_reservation(case,recovery,change):
    origin, make = recovery
    store=make()
    if change in {"no_owner","outcome"}:
        execute(case,"UPDATE incident_workflow_starts SET "+("owner_token=NULL" if change=="no_owner" else "outcome_json='{}'"))
    elif change in {"installation","release"}:
        scope = replace(case.scope,installation_id="other") if change=="installation" else replace(case.scope,release=replace(case.scope.release,release_id="new"))
        store=make(scope=scope)
    elif change in {"attempt","checkpoint","bytes","graph","prompt"}:
        field={"attempt":"original_attempt_id","checkpoint":"checkpoint_id","bytes":"checkpoint_sha256","graph":"graph_sha256","prompt":"prompt_sha256"}[change]
        origin=replace(origin,**{field:str(uuid4()) if change in {"attempt","checkpoint"} else "f"*64})
    elif change=="missing_phase":
        execute(case,"DELETE FROM e3_foundry_request_events WHERE phase='respuesta' AND agent_role='knowledge'")
    elif change=="new_role":
        execute(case,"UPDATE e3_foundry_request_events SET agent_role='alert_triage' WHERE agent_role='knowledge' AND phase='cabeceras'")
    else:
        setter={"unknown_effect":"service_code=NULL","success":"response_status='completed'","agent":"agent_name='other'",
                "version":"agent_version='35'","response":"response_id='resp_original'","client":"client_request_id='other'"}[change]
        execute(case,"UPDATE e3_foundry_request_events SET "+setter+" WHERE agent_role='knowledge' AND phase='respuesta'")
    with pytest.raises((ValueError,LookupError)):
        store.reserve(case.eid,origin)
    assert execute(case,"SELECT COUNT(*) FROM e3_knowledge_recoveries")==[(0,)]

def test_terminal_marker_requires_atomic_outcome(case, recovery):
    origin, make = recovery
    store = make()
    winner = store.reserve(case.eid, origin)
    for state in ("validado_por_consumidor", "invalid_json"):
        with pytest.raises(ValueError, match="commit with its outcome"):
            store.record_event(case.eid, winner, "salida_agente", role=AgentKey.ALERT_TRIAGE, consumer_state=state)
    assert store.resume_state(case.eid, origin) == ("reconcile", None)


@pytest.fixture
def observed_recovery(case, recovery):
    origin, make = recovery
    store = make()
    winner = store.reserve(case.eid, origin)
    for role in (AgentKey.KNOWLEDGE, AgentKey.ALERT_TRIAGE):
        store.record_event(case.eid, winner, "entrada_agente", role=role)
        store.record_event(case.eid, winner, "envio_reservado", role=role)
        store.record_event(case.eid, winner, "cabeceras", role=role, http_status=200)
        store.record_event(case.eid, winner, "respuesta", role=role, response_id="resp_"+role.value, response_status="completed")
    store.record_event(case.eid, winner, "salida_agente", consumer_state="validado_por_consumidor")
    return origin, make, winner


def test_failed_final_update_rolls_back_marker_and_lost_ack_recovers(case, observed_recovery):
    origin, make, winner = observed_recovery
    store = make()
    triage = create_context(procedure_match="none", execution_eligible=False, recommended_next_step="manual_analysis",
                            procedure_found=False).triage.model_copy(update={"source_severity":case.alert.source_severity})
    assessment = InitialTriageAssessment(alert_id=case.alert.alert_id, source_severity=case.alert.source_severity, triage=triage)
    outcome = triage_outcome(assessment, case.alert.alert_id)
    args = (case.eid, origin, winner, "resp_knowledge", "resp_alert_triage", "validated", outcome)
    execute(case, "CREATE TRIGGER broken BEFORE UPDATE OF outcome_json ON incident_workflow_starts BEGIN SELECT RAISE(ABORT,'fault'); END")
    with pytest.raises(sqlite3.IntegrityError):
        store.finish_recovery(*args)
    assert execute(case, "SELECT count(*) FROM e3_foundry_request_events WHERE attempt_id=?", (winner.recovery_attempt_id,)) == [(9,)]
    assert store.resume_state(case.eid, origin) == ("reconcile", None)
    execute(case, "DROP TRIGGER broken")
    with pytest.raises(OSError):
        make(lost=True).finish_recovery(*args)
    assert make().resume_state(case.eid, origin) == ("recorded", outcome)
    assert store.finish_recovery(*args) == outcome
    execute(case, "UPDATE e3_foundry_request_events SET consumer_state='invalid_json' WHERE agent_role='alert_triage' AND phase='salida_agente'")
    with pytest.raises(ValueError, match="Unconfirmed terminal receipt"):
        store.resume_state(case.eid, origin)


@pytest.mark.parametrize(("field", "other"), [
    ("response_id", "resp_another"), ("agent", "another-agent"), ("version", "14"),
])
def test_uncited_proposal_matches_recovery_journal_on_write_and_read(
    case, observed_recovery, original_text, field, other
):
    origin, make, winner = observed_recovery
    alert = case.alert
    proposal = UncitedProcedureProposal(
        reason="procedure_claim_without_citations", agent="agent-triage", version="15",
        response_id="resp_alert_triage", original_text=original_text,
        message_sha256=sha256(original_text.encode("utf-8")).hexdigest(),
    )
    manual = proposal.manual_result(source_severity=alert.source_severity,
                                   affected_resource=alert.affected_resource, affected_service=alert.service)
    assessment = InitialTriageAssessment(alert_id=alert.alert_id, source_severity=alert.source_severity,
                                         triage=manual, uncited_proposal=proposal)
    correct = triage_outcome(assessment, alert.alert_id)
    different = triage_outcome(assessment.model_copy(update={
        "uncited_proposal": proposal.model_copy(update={field: other})
    }), alert.alert_id)
    args = (case.eid, origin, winner, "resp_knowledge", "resp_alert_triage", "validated")
    with pytest.raises(ValueError, match="proposal.*journal"):
        make().finish_recovery(*args, different)
    assert make().resume_state(case.eid, origin) == ("reconcile", None)
    assert make().finish_recovery(*args, correct) == correct
    assert make().resume_state(case.eid, origin) == ("recorded", correct)

    # A row from a previous release can already contain inconsistent audit metadata.
    execute(case, "UPDATE incident_workflow_starts SET outcome_json=? WHERE execution_id=?",
            (json.dumps(different), case.eid))
    with pytest.raises(ValueError, match="proposal.*journal"):
        make().resume_state(case.eid, origin)
