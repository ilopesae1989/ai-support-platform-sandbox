"""Model SQL Server via SQLite transactions. Check the real graph with offline agent doubles."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from functools import partial
import hashlib
import json
import re
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

import pytest
from agent_framework import InMemoryCheckpointStorage

from src.config.procedure_configuration import build_procedure_configuration
from src.ingestion.azure_monitor import AzureMonitorAlertSourceAdapter
from src.persistence.azure_sql import first_start_store as sql
from src.runtime.incident_execution import AdmissionClosedError, IncidentExecutionConflictError
from src.runtime.incident_first_start import consume_next_first_start, run_first_triage, triage_outcome
from src.workflows.incident_resolution.workflow import build_incident_resolution_workflow
from src.workflows.incident_resolution.models import ManualAnalysisRequest
from tests.config.test_procedure_configuration_snapshot import bundle
from tests.functions.test_azure_monitor_http_ingress import _payload
from tests.runtime.test_incident_execution_queue import affinity, stores
from tests.workflows.incident_resolution.test_routing import create_context


class Cursor:
    def __init__(self, connection):
        self.cursor = connection.cursor()

    def execute(self, query, params):
        if query == sql._MARK:
            query = """UPDATE alert_inbox_v1 SET admitted_at_utc=CURRENT_TIMESTAMP
            WHERE execution_id=:execution AND installation_id=:installation AND admitted_at_utc IS NULL
            AND EXISTS (SELECT 1 FROM incident_executions WHERE execution_id=:execution AND
            input_sha256=:input_hash AND affinity_sha256=:affinity) RETURNING execution_id"""
        query = re.sub(r" WITH \(UPDLOCK,\s*HOLDLOCK\)", "", query).replace("dbo.", "")
        query = re.sub(r"%\((\w+)\)s", r":\1", query).replace("SYSUTCDATETIME()", "CURRENT_TIMESTAMP")
        query = query.replace("CONVERT(varchar(36),s.owner_token)", "s.owner_token")
        query = query.replace("CONVERT(uniqueidentifier,:token)", ":token")
        if "OUTPUT inserted.execution_id" in query:
            query = query.replace("OUTPUT inserted.execution_id", "") + " RETURNING execution_id"
        if "SELECT TOP (1)" in query:
            query = query.replace("SELECT TOP (1)", "SELECT") + " LIMIT 1"
        if "SELECT TOP (32)" in query:
            query = query.replace("SELECT TOP (32)", "SELECT") + " LIMIT 32"
        self.cursor.execute(query, params)
        return self

    def fetchone(self): return self.cursor.fetchone()
    def fetchall(self): return self.cursor.fetchall()
    def close(self): self.cursor.close()


class Connection:
    autocommit = False

    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None, timeout=15)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("BEGIN IMMEDIATE")

    def cursor(self): return Cursor(self.db)
    def commit(self): self.db.commit()
    def rollback(self): self.db.rollback()
    def close(self): self.db.close()


@pytest.fixture
def case(tmp_path):
    procedures = build_procedure_configuration(bundle(tmp_path))
    scope = replace(affinity(), procedures_sha256=procedures.fingerprint)
    ledger, _, path = stores(tmp_path, scope)
    factory = partial(Connection, path)
    worker = sql.AzureSqlFirstStartStore(connection_factory=factory, execution_affinity=scope)
    payload = _payload()
    payload["data"]["essentials"]["severity"] = "Sev1"
    alert = AzureMonitorAlertSourceAdapter().normalize(payload)
    eid = "wf-" + str(uuid4())
    identity = json.dumps(dict(installation=scope.installation_id, source_instance="monitor-a",
                               source=alert.source, occurrence=alert.alert_id.lower(), transition="Fired"))
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
        CREATE TABLE alert_inbox_v1 (execution_id TEXT PRIMARY KEY, installation_id TEXT, normalized_json TEXT,
                                    identity_json TEXT, event_key BLOB, admitted_at_utc TEXT);
        CREATE TABLE incident_workflow_starts (execution_id TEXT PRIMARY KEY REFERENCES incident_executions(execution_id),
              conversation_id TEXT NOT NULL, owner_token TEXT, reserved_at_utc TEXT, outcome_at_utc TEXT, outcome_json TEXT);""")
        db.execute("INSERT INTO alert_inbox_v1 VALUES (?,?,?,?,?,NULL)",
                   (eid, scope.installation_id, alert.model_dump_json(), identity, hashlib.sha256(identity.encode("utf-16le")).digest()))
        db.commit()
    return SimpleNamespace(path=path, eid=eid, worker=worker, scope=scope, factory=factory,
                           procedures=procedures, ledger=ledger, alert=alert,
                           admit=partial(worker.admit_inbox_alert, eid, configured_conversation_id="trusted-chat"))


def execute(case, stmt, params=()):
    with closing(sqlite3.connect(case.path)) as conn:
        result = conn.execute(stmt, params).fetchall()
        conn.commit()
        return result


def test_atomic_rollback_and_replay(case):
    execute(case, "CREATE TRIGGER broken BEFORE INSERT ON incident_workflow_starts BEGIN SELECT RAISE(ABORT,'fault'); END")
    with pytest.raises(sqlite3.IntegrityError): case.admit()
    assert execute(case, "SELECT * FROM incident_executions") == []
    assert execute(case, "SELECT admitted_at_utc FROM alert_inbox_v1") == [(None,)]
    execute(case, "DROP TRIGGER broken")
    assert case.admit() == "queued" and case.admit() == "already_queued"
    with pytest.raises(IncidentExecutionConflictError):
        case.worker.admit_inbox_alert(case.eid, configured_conversation_id="another-chat")
    assert case.worker.ready() == [case.eid]


def test_drain_and_no_historical_backfill(case):
    case.ledger.begin_drain()
    with pytest.raises(AdmissionClosedError): case.admit()
    execute(case, "DELETE FROM incident_admission_drains")
    assert case.admit() == "queued"
    execute(case, "DELETE FROM incident_workflow_starts")
    assert case.admit() == "previously_admitted_without_start_record"
    assert case.worker.ready() == []


@pytest.mark.parametrize("change", ["installation", "release"])
def test_scoped_worker(case, change):
    case.admit()
    new = replace(case.scope, installation_id="another") if change == "installation" else replace(case.scope, foundry_sha256="e"*64)
    worker = sql.AzureSqlFirstStartStore(connection_factory=case.factory, execution_affinity=new)
    assert worker.ready() == [] and worker.unconfirmed() == []
    with pytest.raises((LookupError, ValueError)): worker.reserve(case.eid, str(uuid4()))
    assert case.worker.ready() == [case.eid]


def test_reservation_and_outcome_ownership(case):
    case.admit()
    tokens = [str(uuid4()) for _ in range(8)]
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda token: case.worker.reserve(case.eid, token), tokens))
    assert sorted(x.state for x in results) == ["reserved"] + ["unconfirmed"]*7
    token = tokens[next(i for i, decision in enumerate(results) if decision.state == "reserved")]
    assert case.worker.unconfirmed() == [case.eid]
    assert case.worker.ready() == []
    outcome = triage_outcome(ManualAnalysisRequest(alert_id=case.alert.alert_id, reason="no_procedure",
                            technical_domain="azure", missing_context=[]), case.alert.alert_id)
    with pytest.raises(ValueError): case.worker.finish(case.eid, str(uuid4()), outcome)
    case.worker.finish(case.eid, token, outcome)
    case.worker.finish(case.eid, token, outcome)
    with pytest.raises(ValueError):
        case.worker.finish(case.eid, token, {**outcome,"request":{**outcome["request"],"reason":"human_escalation_required"}})
    fresh = sql.AzureSqlFirstStartStore(connection_factory=case.factory, execution_affinity=case.scope)
    assert fresh.reserve(case.eid, str(uuid4())).outcome == outcome
    assert fresh.unconfirmed() == []


@pytest.mark.parametrize("fault", ["wrong_payload", "wrong_chat"])
def test_changed_input_cannot_run(case, fault):
    case.admit()
    if fault == "wrong_chat":
        execute(case, "UPDATE incident_workflow_starts SET conversation_id='other'")
    else:
        execute(case, "UPDATE alert_inbox_v1 SET normalized_json=?", (case.alert.model_copy(update={"name":"changed"}).model_dump_json(),))
    with pytest.raises(ValueError, match="differs"): case.worker.reserve(case.eid, str(uuid4()))


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["interrupted", "request_info", "no_output", "executor_failed"])
async def test_uncertain_start_never_auto_repeats(case, fault):
    case.admit()
    runs = []
    class Broken:
        async def run(self, *args, **kwargs):
            runs.append(1)
            if fault == "interrupted": raise TimeoutError("no response")
            if fault in ("request_info", "executor_failed"): yield SimpleNamespace(type=fault)
    opts = dict(store=case.worker, workflow_factory=Broken, checkpoint_storage=InMemoryCheckpointStorage())
    with pytest.raises((TimeoutError, ValueError, RuntimeError)):
        await consume_next_first_start(**opts)
    assert case.worker.unconfirmed() == [case.eid] and await consume_next_first_start(**opts) is None
    assert (await run_first_triage(execution_id=case.eid, **opts)).state == "unconfirmed"
    assert runs == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize(("match","next_step","reason"), [
    ("none","manual_analysis","no_procedure"),
    ("partial","knowledge_review","partial_procedure_match"),
])
async def test_real_graph_admission_to_recorded_triage(case, match, next_step, reason):
    case.admit()
    sample = create_context(procedure_match=match, execution_eligible=False, recommended_next_step=next_step,
                            procedure_found=(match != "none"))
    aid = case.alert.alert_id
    calls = []
    class Agents:
        deployment_fingerprint = case.scope.foundry_sha256
        async def run_classification(self, message):
            assert aid in message and case.ledger.get_execution(case.eid) and case.worker.unconfirmed() == [case.eid]
            calls.append("classification")
            return sample.classification.model_copy(update={"alert_id":aid,"technical_domain":"azure","affected_resource":None})
        async def run_knowledge(self, message):
            assert aid in message
            calls.append("knowledge")
            return sample.knowledge.model_copy(update={"alert_id":aid})
        async def run_alert_triage(self, message):
            assert aid in message
            calls.append("alert_triage")
            return sample.triage.model_copy(update={"source_severity":"Sev1","technical_domain":"azure","affected_resource":None})
    factory = partial(build_incident_resolution_workflow, agents=Agents(), execution_affinity=case.scope,
                      affinity_procedures=case.procedures, execution_store=case.ledger)
    opts = dict(store=case.worker, workflow_factory=factory, checkpoint_storage=InMemoryCheckpointStorage())
    result = await consume_next_first_start(**opts)
    assert result.outcome["kind"] == next_step and result.outcome["request"]["reason"] == reason
    assert result.workflow_input.execution_id == case.eid and result.workflow_input.conversation_id == "trusted-chat"
    assert (await run_first_triage(execution_id=case.eid, **opts)).outcome == result.outcome
    assert calls == ["classification","knowledge","alert_triage"]


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [True, False])
async def test_lost_confirmation_on_finish(case, monkeypatch, committed):
    case.admit()
    runs = []
    outcome = ManualAnalysisRequest(alert_id=case.alert.alert_id, reason="no_procedure", technical_domain="azure", missing_context=[])
    class Successful:
        async def run(self, *args, **kwargs):
            runs.append(1)
            yield SimpleNamespace(type="output",data=outcome)
    finish = case.worker.finish
    def uncertain(*args):
        if committed:
            finish(*args)
        raise TimeoutError("lost confirmation")
    monkeypatch.setattr(case.worker, "finish", uncertain)
    opts = dict(store=case.worker, workflow_factory=Successful, checkpoint_storage=InMemoryCheckpointStorage())
    with pytest.raises(TimeoutError): await consume_next_first_start(**opts)
    result = await run_first_triage(execution_id=case.eid, **opts)
    assert result.state == ("recorded" if committed else "unconfirmed")
    assert runs == [1]


@pytest.mark.parametrize("change", ["different_occurrence", "different_transition"])
def test_azure_monitor_envelope_must_identify_the_normalized_event(case, change):
    update = ({"alert_id": "other-incident"} if change == "different_occurrence" else
              {"raw_attributes": {**case.alert.raw_attributes, "monitorCondition": "Resolved"}})
    alert = case.alert.model_copy(update=update)
    execute(case, "UPDATE alert_inbox_v1 SET normalized_json=?", (alert.model_dump_json(),))
    with pytest.raises(ValueError):
        case.admit()
    assert execute(case, "SELECT admitted_at_utc FROM alert_inbox_v1") == [(None,)]
    assert execute(case, "SELECT execution_id FROM incident_executions") == []
    assert case.worker.ready() == []
