"""Exercise the consumer from its process entry point and serialize actual graph checkpoints."""
from dataclasses import replace
from functools import partial
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from agent_framework import InMemoryCheckpointStorage

from src import alert_worker as app
from src.config import release_identity
from src.persistence.azure_sql.checkpoint_storage import AzureSqlCheckpointStorage
from src.runtime.incident_first_start import validate_outcome
from src.workflows.incident_resolution.initial_triage import build_initial_triage_workflow
from tests.config.test_foundry_deployment import deployment_document, environment
from tests.config.test_f27_integrated_publication import bundle
from tests.runtime.test_incident_first_start import case, execute
from tests.workflows.incident_resolution.test_routing import create_context


class Checkpoints(InMemoryCheckpointStorage):
    def __init__(self):
        super().__init__()
        self.roundtrips = 0
        self.storage = AzureSqlCheckpointStorage(connection_factory=lambda: None,
             allowed_checkpoint_types=sorted(app.first_start_checkpoint_types()))

    async def save(self, checkpoint, *args, **kwargs):
        raw = self.storage._encode_checkpoint(checkpoint)
        restored = self.storage._decode_checkpoint(raw)
        assert restored.checkpoint_id == checkpoint.checkpoint_id
        self.roundtrips += 1
        return await super().save(restored, *args, **kwargs)


def worker(case, match, step, *, classification_id=None, knowledge_id="same", triage_changes=None):
    response = create_context(procedure_match=match, execution_eligible=step=="procedure_execution",
                              recommended_next_step=step, procedure_found=match!="none")
    calls = []
    class Agents:
        deployment_fingerprint = case.scope.foundry_sha256
        async def run_classification(self, prompt):
            assert case.alert.alert_id in prompt and case.worker.unconfirmed()==[case.eid]
            calls.append("classification")
            return response.classification.model_copy(update={"alert_id":classification_id or case.alert.alert_id})
        async def run_knowledge(self, prompt):
            calls.append("knowledge")
            return response.knowledge.model_copy(update={"alert_id":case.alert.alert_id if knowledge_id=="same" else knowledge_id})
        async def run_alert_triage_with_response(self, prompt):
            calls.append("triage")
            return response.triage.model_copy(update=triage_changes or {}), None
    return (app.AlertWorker(case.worker,partial(build_initial_triage_workflow,Agents(),case.scope,case.ledger),
                            Checkpoints(),"chat-from-installation"), calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["completed", "other_agent", "incomplete", "transport"])
async def test_malformed_triage_is_recorded_only_for_a_completed_agent_response(case, variant):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from src.agents.catalog import AgentKey
    from src.agents.foundry_agents import FoundryAgents

    agents = FoundryAgents("https://example.invalid", credential=Mock(),
                           deployment_fingerprint=case.scope.foundry_sha256)
    ctx = create_context(procedure_match="none", execution_eligible=False,
                         recommended_next_step="manual_analysis", procedure_found=False)
    agents.run_classification = AsyncMock(return_value=ctx.classification.model_copy(
        update={"alert_id": case.alert.alert_id}))
    agents.run_knowledge = AsyncMock(return_value=ctx.knowledge.model_copy(
        update={"alert_id": case.alert.alert_id}))
    definition = agents.get_definition(AgentKey.ALERT_TRIAGE)
    ref = dict(type="agent_reference", name=definition.name, version=definition.version)
    if variant == "other_agent":
        ref["name"] = "other"
    raw = SimpleNamespace(id="r", error=None, agent_reference=ref,
                          status="incomplete" if variant == "incomplete" else "completed")
    run = AsyncMock(return_value=SimpleNamespace(
        response_id="r", raw_representation=SimpleNamespace(raw_representation=raw),
        text='{"ai_opinion":"private\ntext"}'))
    if variant == "transport":
        run.side_effect = json.JSONDecodeError("transport", "", 0)
    agents._create_agent = lambda _: SimpleNamespace(run=run)
    w = app.AlertWorker(case.worker, partial(build_initial_triage_workflow, agents, case.scope, case.ledger),
                        Checkpoints(), "chat-from-installation")
    if variant == "completed":
        state = await w.consume(case.eid)
        assert state["state"] == "recorded" and await w.consume(case.eid) == state
        [(stored,)] = execute(case, "SELECT outcome_json FROM incident_workflow_starts")
        outcome = validate_outcome(json.loads(stored), case.alert.alert_id)
        request = outcome["request"]
        assert request["triage_error"] == "invalid_json" and "private" not in stored
        triage = request["triage"]
        assert triage["recommended_next_step"] == "manual_analysis" and not triage["execution_eligible"]
        assert triage["source_severity"] == case.alert.source_severity
        assert triage["corporate_criticality"] == "unknown" and triage["procedure"] is None
        triage["confidence"] = 0.9
        with pytest.raises(ValueError):
            validate_outcome(outcome, case.alert.alert_id)
    else:
        with pytest.raises(Exception):
            await w.consume(case.eid)
        assert (await w.consume(case.eid))["state"] == "unconfirmed"
    run.assert_awaited_once()


@pytest.mark.parametrize("match,step", [("none","manual_analysis"),("partial","knowledge_review"),("exact","procedure_execution")])
@pytest.mark.asyncio
async def test_worker_from_inbox_to_durable_outcome(case, match, step):
    w,calls=worker(case,match,step)
    state=await w.consume()
    assert state=={"execution_id":case.eid,"state":"recorded","outcome_kind":"initial_triage"}
    assert (await w.consume(case.eid))==state
    assert (await w.consume())=={"state":"idle"}
    assert calls==["classification","knowledge","triage"] and w.checkpoints.roundtrips>=3
    [(chat,raw)]=execute(case,"SELECT conversation_id,outcome_json FROM incident_workflow_starts")
    doc=validate_outcome(json.loads(raw),case.alert.alert_id)
    assert chat=="chat-from-installation" and doc["request"]["source_severity"]=="Sev1"
    result=doc["request"]["triage"]
    assert result["source_severity"] == case.alert.source_severity
    if step == "procedure_execution":
        assert result["recommended_next_step"] == "knowledge_review" and result["procedure_match"] == "partial"
        assert doc["request"]["procedure_evidence"] == {"proposed_route": step, "reason": "missing_policy"}
    else:
        assert result["recommended_next_step"] == step and result["procedure_match"] == match
        assert "procedure_evidence" not in doc["request"]
    assert "corporate_criticality" in result and "criticality_source" in result
    assert (result["procedure"] is not None)==(match!="none")


@pytest.mark.asyncio
@pytest.mark.parametrize(("ids", "expected_calls"), [
    ({"classification_id": "other"}, ["classification"]),
    ({"knowledge_id": "other"}, ["classification", "knowledge"]),
])
async def test_lost_or_mismatched_response_is_not_replayed(case, ids, expected_calls):
    w,calls=worker(case,"none","manual_analysis",**ids)
    with pytest.raises(Exception):await w.consume(case.eid)
    assert await w.consume()=={"state":"idle"}
    assert await w.consume(case.eid)=={"execution_id":case.eid,"state":"unconfirmed"}
    assert calls == expected_calls
    assert execute(case,"SELECT outcome_json FROM incident_workflow_starts")==[(None,)]


@pytest.mark.asyncio
async def test_ready_queue_after_interruption_checks_installed_conversation(case):
    assert case.admit()=="queued"
    w,calls=worker(case,"none","manual_analysis")
    with pytest.raises(ValueError):await w.consume()
    assert not calls and case.worker.ready()==[case.eid]
    assert (await replace(w,conversation_id="trusted-chat").consume())["state"]=="recorded"


@pytest.mark.asyncio
async def test_pending_scope_and_missing_history(case):
    execute(case,"UPDATE alert_inbox_v1 SET installation_id='other'")
    w,calls=worker(case,"none","manual_analysis")
    assert await w.consume()=={"state":"idle"}
    with pytest.raises(LookupError):await w.consume(case.eid)
    execute(case,"UPDATE alert_inbox_v1 SET installation_id=?",(case.scope.installation_id,))
    case.worker.admit_inbox_alert(case.eid,configured_conversation_id=w.conversation_id)
    execute(case,"DELETE FROM incident_workflow_starts")
    assert (await w.consume(case.eid))["state"]=="previously_admitted_without_start_record"
    assert not calls


def configuration(tmp_path):
    import json,hashlib
    env=environment(deployment_document()) | bundle(tmp_path)
    root=Path(app.__file__).resolve().parents[1]
    manifest=tmp_path/"release.json"
    manifest.write_text(json.dumps({"schema_version":"product-release-v1","release_id":"release-a",
             "source_sha256":release_identity.observe_source_digest(root),
             "environment_sha256":release_identity.observe_environment_digest()}))
    return env | {"RUNTIME_INSTALLATION_ID":"installation-a","RUNTIME_RELEASE_MANIFEST":str(manifest),
        "RUNTIME_RELEASE_SHA256":hashlib.sha256(manifest.read_bytes()).hexdigest(),
        "ALERT_TRIAGE_CONVERSATION_ID":"19:synthetic@thread.v2","AZURE_SQL_SERVER":"sample.database.windows.net",
        "AZURE_SQL_DATABASE":"sample","AZURE_SQL_MANAGED_IDENTITY_CLIENT_ID":"aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        "FOUNDRY_MANAGED_IDENTITY_CLIENT_ID":"bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"}


def test_configuration_and_cli_create_graph_without_io(tmp_path,monkeypatch,capsys):
    env=configuration(tmp_path)
    for k,v in env.items():monkeypatch.setenv(k,v)
    connect=Mock(side_effect=AssertionError("not during composition"))
    monkeypatch.setattr(app,"build_mssql_python_connection_factory",lambda _:connect)
    assert app.main(["--check-config"])==0 and '"state": "configured"' in capsys.readouterr().out
    connect.assert_not_called()


@pytest.mark.parametrize("key",["ALERT_TRIAGE_CONVERSATION_ID","RUNTIME_INSTALLATION_ID","FOUNDRY_DEPLOYMENT_JSON",
                                "PROCEDURE_CONFIGURATION_SHA256","RUNTIME_RELEASE_SHA256",
                                "FOUNDRY_MANAGED_IDENTITY_CLIENT_ID","AZURE_SQL_MANAGED_IDENTITY_CLIENT_ID"])
def test_missing_installation_config_before_sql(tmp_path,monkeypatch,key):
    env=configuration(tmp_path)
    del env[key]
    connect=Mock(side_effect=AssertionError("no SQL"))
    monkeypatch.setattr(app,"build_mssql_python_connection_factory",connect)
    with pytest.raises((ValueError,KeyError)):app.build_alert_worker(env)
    connect.assert_not_called()


@pytest.mark.asyncio
async def test_sdk_logged_checkpoint_failure_leaves_one_unconfirmed_start(case):
    w,calls=worker(case,"none","manual_analysis")
    class Unavailable(Checkpoints):
        async def save(self, checkpoint):
            raise OSError("synthetic checkpoint storage unavailable")
    w=replace(w,checkpoints=Unavailable())
    with pytest.raises(RuntimeError,match="Checkpoint save failed"):
        await w.consume(case.eid)
    assert case.worker.unconfirmed()==[case.eid] and case.worker.ready()==[]
    assert (await w.consume(case.eid))["state"]=="unconfirmed"
    assert execute(case,"SELECT outcome_json FROM incident_workflow_starts")==[(None,)]


@pytest.mark.parametrize("changes", [
    {"corporate_criticality": "high", "criticality_source": "corporate_matrix"},
    {"corporate_criticality": "high", "criticality_source": "corporate_matrix", "source_documents": ["  "]},
    {"criticality_source": "procedure"},
])
@pytest.mark.asyncio
async def test_unverified_criticality_is_recorded_as_unknown(case, changes):
    w, _ = worker(case, "none", "manual_analysis", triage_changes=changes)
    assert (await w.consume(case.eid))["state"] == "recorded"
    [(raw,)] = execute(case, "SELECT outcome_json FROM incident_workflow_starts")
    triage = json.loads(raw)["request"]["triage"]
    assert triage["source_severity"] == case.alert.source_severity
    assert (triage["corporate_criticality"], triage["criticality_source"]) == ("unknown", "unknown")


@pytest.mark.asyncio
async def test_historical_matrix_result_is_replayed_without_reassessment(case):
    w, calls = worker(case, "none", "manual_analysis", triage_changes={
        "corporate_criticality": "high", "criticality_source": "corporate_matrix",
        "source_documents": ["Escalation Matrix v2"],
    })
    first = await w.consume(case.eid)
    assert first["state"] == "recorded"
    [(raw,)] = execute(case, "SELECT outcome_json FROM incident_workflow_starts")
    doc = json.loads(raw)
    triage = doc["request"]["triage"]
    assert triage["procedure"] is None
    assert (triage["corporate_criticality"], triage["criticality_source"]) == ("unknown", "unknown")
    # Emulate an outcome already persisted by the preceding release.
    triage.update(corporate_criticality="high", criticality_source="corporate_matrix")
    historical = json.dumps(doc)
    execute(case, "UPDATE incident_workflow_starts SET outcome_json=?", (historical,))
    assert await w.consume(case.eid) == first
    assert calls == ["classification", "knowledge", "triage"]
    assert execute(case, "SELECT outcome_json FROM incident_workflow_starts") == [(historical,)]


@pytest.mark.asyncio
async def test_missing_source_severity_stays_missing(case):
    alert = case.alert.model_copy(update={"source_severity": None})
    execute(case, "UPDATE alert_inbox_v1 SET normalized_json=?", (alert.model_dump_json(),))
    w, _ = worker(case, "none", "manual_analysis")
    await w.consume(case.eid)
    [(raw,)] = execute(case, "SELECT outcome_json FROM incident_workflow_starts")
    request = json.loads(raw)["request"]
    assert request["source_severity"] is None and request["triage"]["source_severity"] is None


@pytest.mark.asyncio
async def test_procedure_claim_requires_a_document_reference(case):
    w, _ = worker(case, "exact", "procedure_execution", triage_changes={"source_documents": []})
    assert (await w.consume(case.eid))["state"] == "recorded"
    [(raw,)] = execute(case, "SELECT outcome_json FROM incident_workflow_starts")
    result = json.loads(raw)["request"]["triage"]
    assert result["recommended_next_step"] == "knowledge_review" and not result["execution_eligible"]



@pytest.mark.asyncio
@pytest.mark.parametrize("both_fields", [False, True])
async def test_contradictory_record_requires_reconciliation_without_rerunning(case, both_fields):
    w, calls = worker(case, "none", "manual_analysis")
    await w.consume(case.eid)
    [(raw,)] = execute(case, "SELECT outcome_json FROM incident_workflow_starts")
    doc = json.loads(raw)
    doc["request"]["triage"]["source_severity"] = "Sev4"
    if both_fields:
        doc["request"]["source_severity"] = "Sev4"
    execute(case, "UPDATE incident_workflow_starts SET outcome_json=?", (json.dumps(doc),))
    with pytest.raises(ValueError, match="source severit"):
        await w.consume(case.eid)
    assert calls == ["classification", "knowledge", "triage"]
    assert case.worker.ready() == []

def add_invalid_entries(case, count):
    from hashlib import sha256
    [(raw,)] = execute(case, "SELECT identity_json FROM alert_inbox_v1 WHERE execution_id=?", (case.eid,))
    for index in range(count):
        eid = f"a-invalid-{index:03d}"
        identity = json.dumps(dict(json.loads(raw), occurrence=eid))
        execute(case, "INSERT INTO alert_inbox_v1 VALUES (?,?,?,?,?,NULL)",
                (eid, case.scope.installation_id, "{}", identity, sha256(identity.encode("utf-16le")).digest()))


@pytest.mark.asyncio
async def test_poll_skips_invalid_pending_events_across_pages_and_reports_them(case):
    add_invalid_entries(case, 33)
    w, calls = worker(case, "none", "manual_analysis")
    response = await w.consume()
    assert response["state"] == "recorded" and response["execution_id"] == case.eid
    assert response["invalid_pending_count"] == 33 and response["first_invalid_id"] == "a-invalid-000"
    assert calls == ["classification", "knowledge", "triage"]
    assert execute(case, "SELECT COUNT(*) FROM alert_inbox_v1 WHERE admitted_at_utc IS NULL") == [(33,)]
    assert await w.consume() == {"state": "invalid_pending", "invalid_pending_count": 33,
                                 "first_invalid_id": "a-invalid-000"}
    with pytest.raises(ValueError):
        await w.consume("a-invalid-000")


@pytest.mark.asyncio
async def test_poll_propagates_database_failure_without_skipping(case, monkeypatch):
    w, calls = worker(case, "none", "manual_analysis")
    def unavailable(*args, **kwargs):
        raise ConnectionError("SQL unavailable")
    monkeypatch.setattr(case.worker, "admit_inbox_alert", unavailable)
    with pytest.raises(ConnectionError, match="SQL unavailable"):
        await w.consume()
    assert calls == [] and case.worker.ready() == []
