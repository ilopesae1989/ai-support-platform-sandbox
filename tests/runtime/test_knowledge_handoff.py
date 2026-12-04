import json
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.agents.contracts import KnowledgeResult
from src.workflows.incident_resolution.knowledge_evidence import (
    KnowledgeEvidencePolicy, attest_knowledge, for_triage,
)


@pytest.fixture
def case():
    text = "Reviewed instructions for a simulated alert."
    digest = sha256(text.encode()).hexdigest()
    rule = dict(document_id="DOC-1", name="Runbook", version="1", blob_url="https://docs.example/a",
                snippet_sha256=digest, excerpt=text)
    policy = KnowledgeEvidencePolicy(agent="pilot", version="3", server_label="docs", tool_name="retrieve",
                                     search_host="search.example", index="docs", api_version="v1", documents=[rule])
    marker = "【1:0†source】"
    doc = dict(id="DOC-1", version="1", name="untrusted label", relevance_summary="Unverified opinion. "+marker)
    result = KnowledgeResult(alert_id="A", knowledge_found=True, documents=[doc], knowledge_summary="unverified",
                             limitations=["untrusted"], confidence=0.8)
    message = json.dumps(result.model_dump(),ensure_ascii=False)
    start = message.index(marker)
    url = "https://search.example/indexes/docs/docs/key?api-version=v1"
    block = dict(type="output_text",text=message, annotations=[dict(type="url_citation",url=url,
                 start_index=start,end_index=start+len(marker))])
    row = dict(id="row-1",url=url,content=json.dumps(dict(uid="key",blob_url=rule["blob_url"],snippet=text)))
    ref = dict(type="agent_reference",name="pilot",version="3")
    common = dict(response_id="r",agent_reference=ref,status="completed")
    call = dict(type="mcp_call",**common,server_label="docs",name="retrieve",output=json.dumps({"documents":[row]}))
    body = dict(status="completed",id="r",agent_reference=ref,
                output=[call, dict(type="message",**common, role="assistant",content=[block])])
    native = Mock()
    native.model_dump.return_value=body
    response = SimpleNamespace(response_id="r",raw_representation=SimpleNamespace(raw_representation=native))
    return SimpleNamespace(**locals())


def test_cited_passage_is_projected_from_reviewed_text(case):
    decision = attest_knowledge(case.result,case.response,"A",case.policy)
    projected, restored = for_triage(case.result,decision,"A",case.policy)
    assert restored.status == "cited" and restored.retrieved_rows == 1
    assert projected.documents[0].name == "Runbook" and projected.documents[0].relevance_summary == case.text
    assert not projected.limitations and "unverified" not in projected.model_dump_json().lower()
    assert for_triage(projected,restored,"A",case.policy) == (projected,restored)


@pytest.mark.parametrize(("field", "wire_value"), [
    ("knowledge_found", 1),
    ("confidence", True),
])
def test_native_citation_requires_json_types_from_knowledge_contract(case, field, wire_value):
    payload = json.loads(case.block["text"])
    payload[field] = wire_value
    text = json.dumps(payload, ensure_ascii=False)
    start = text.index(case.marker)
    case.block.update(text=text)
    case.block["annotations"][0].update(start_index=start, end_index=start + len(case.marker))

    result = KnowledgeResult.model_validate(payload)
    decision = attest_knowledge(result, case.response, "A", case.policy)
    projected, _ = for_triage(result, decision, "A", case.policy)

    assert decision.status == "unresolved"
    assert not projected.documents


@pytest.mark.parametrize("change",["duplicate","foreign_host","changed_excerpt","uncited","another_response",
                                   "different_event","not_reviewed","different_field"])
def test_unresolved_evidence_stays_out_of_triage(case,change):
    row=case.row.copy()
    rows=[row]
    if change == "duplicate":
        rows.append(dict(row,id="row-2",url=row["url"]+"&allowUnsafeKeys=true"))
    if change == "foreign_host":
        row["url"]=row["url"].replace("search.example","other.example")
        case.block["annotations"][0]["url"]=row["url"]
    if change == "changed_excerpt":
        chunk=json.loads(row["content"])
        chunk["snippet"]+="!"
        row["content"]=json.dumps(chunk)
    if change == "uncited":
        case.block["annotations"]=[]
    if change == "another_response":
        case.call["response_id"]="other"
    if change == "not_reviewed":
        case.policy=case.policy.model_copy(update={"documents":(case.policy.documents[0].model_copy(
            update={"excerpt":"forged excerpt"}),)})
    if change == "different_field":
        d=case.result.documents[0].model_copy(update={"relevance_summary":"no citation"})
        case.result=case.result.model_copy(update={"documents":[d],"knowledge_summary":case.marker})
        case.block["text"]=json.dumps(case.result.model_dump(),ensure_ascii=False)
        start=case.block["text"].index(case.marker)
        case.block["annotations"][0].update(start_index=start,end_index=start+len(case.marker))
    case.call["output"]=json.dumps({"documents":rows})
    decision=attest_knowledge(case.result,case.response,"B" if change=="different_event" else "A",case.policy)
    projected,_=for_triage(case.result,decision,"A",case.policy)
    assert decision.status=="unresolved" and not projected.documents and not projected.knowledge_found


@pytest.mark.parametrize("body,status,count",[("\n","abstained",None),('{"documents":[]}',"abstained",0),
                                              ('{}',"unresolved",None)])
def test_abstention_preserves_observability(case,body,status,count):
    result=KnowledgeResult(alert_id="A",knowledge_found=False,confidence=0)
    case.block.update(text=json.dumps(result.model_dump()),annotations=[])
    case.call["output"]=body
    decision=attest_knowledge(result,case.response,"A",case.policy)
    assert (decision.status,decision.retrieved_rows)==(status,count)


def test_checkpoint_requires_evidence_bound_to_same_policy_and_alert(case):
    decision=attest_knowledge(case.result,case.response,"A",case.policy)
    changed=case.policy.model_copy(update={"version":"4"})
    for record,aid,policy in ((None,"A",case.policy),(decision,"B",case.policy),(decision,"A",changed)):
        projected,_=for_triage(case.result,record,aid,policy)
        assert not projected.knowledge_found and not projected.documents


def test_checkpoint_codec_restores_attribution_and_rejects_unlisted_types(case):
    from agent_framework import WorkflowCheckpoint, WorkflowCheckpointException
    from src.alert_worker import first_start_checkpoint_types
    from src.persistence.checkpoint_codec import WorkflowCheckpointCodec
    decision = attest_knowledge(case.result,case.response,"A",case.policy)
    entry = WorkflowCheckpoint(workflow_name="incident-initial-triage",graph_signature_hash="fixture",
                               state={"evidence":decision})
    allowed = frozenset(first_start_checkpoint_types())
    codec = WorkflowCheckpointCodec(allowed_types=allowed)
    data = codec.encode(entry)
    assert codec.decode(data).state["evidence"] == decision
    restricted = WorkflowCheckpointCodec(allowed_types=allowed - {
        "src.workflows.incident_resolution.knowledge_evidence:KnowledgeEvidence"})
    with pytest.raises(WorkflowCheckpointException):
        restricted.decode(data)


from tests.runtime.test_incident_first_start import case as worker_case


@pytest.mark.asyncio
async def test_worker_hands_reviewed_excerpt_to_triage_through_checkpointed_graph(worker_case,case):
    from functools import partial
    from src.alert_worker import AlertWorker
    from src.workflows.incident_resolution.initial_triage import build_initial_triage_workflow
    from src.workflows.incident_resolution.triage_evidence import TriageEvidencePolicy
    from tests.runtime.test_alert_worker import Checkpoints
    from tests.workflows.incident_resolution.test_routing import create_context

    aid = worker_case.alert.alert_id
    captured = create_context(procedure_match="none",execution_eligible=False,
                              recommended_next_step="manual_analysis",procedure_found=False)
    knowledge = case.result.model_copy(update={"alert_id":aid})
    text = json.dumps(knowledge.model_dump(),ensure_ascii=False)
    start = text.index(case.marker)
    case.block["text"] = text
    case.block["annotations"][0].update(start_index=start,end_index=start+len(case.marker))
    prompts = []

    class Agents:
        deployment_fingerprint = worker_case.scope.foundry_sha256

        async def run_classification(self,prompt):
            return captured.classification.model_copy(update={"alert_id":aid})

        async def run_knowledge_with_response(self,prompt):
            return knowledge,case.response

        async def run_alert_triage_with_response(self,prompt):
            prompts.append(prompt)
            return captured.triage,None

    options = TriageEvidencePolicy(knowledge=case.policy,server_label="triage",tool_name="retrieve",
                                   reviewed_passages=[])
    factory = partial(build_initial_triage_workflow,Agents(),worker_case.scope,worker_case.ledger,
                      evidence_policy=options)
    checkpoints = Checkpoints()
    worker = AlertWorker(worker_case.worker,factory,checkpoints,"trusted-test-conversation")
    state = await worker.consume()
    assert state["state"] == "recorded" and state["execution_id"] == worker_case.eid
    assert checkpoints.roundtrips >= 3 and len(prompts) == 1
    assert case.text in prompts[0] and "Unverified opinion" not in prompts[0]


def knowledge_profile_environment(tmp_path, policy):
    from pathlib import Path
    from tests.runtime.test_alert_worker import configuration

    env = configuration(tmp_path)
    manifest_path = Path(env["PROCEDURE_CONFIGURATION_MANIFEST"])
    manifest = json.loads(manifest_path.read_bytes())
    policy_bytes = json.dumps({
        "server_label": "triage", "tool_name": "retrieve", "reviewed_passages": [],
        "knowledge": policy.model_dump(mode="json"),
    }).encode()
    (tmp_path / "evidence.json").write_bytes(policy_bytes)
    manifest["schema_version"] = "1.1"
    manifest["files"]["evidence"] = {"name": "evidence.json", "sha256": sha256(policy_bytes).hexdigest()}
    manifest_bytes = json.dumps(manifest).encode()
    manifest_path.write_bytes(manifest_bytes)
    env["PROCEDURE_CONFIGURATION_SHA256"] = sha256(manifest_bytes).hexdigest()
    return env


@pytest.mark.parametrize("difference", ["name", "version", None])
def test_check_config_compares_knowledge_policy_with_deployment(tmp_path, monkeypatch, capsys, case, difference):
    from src import alert_worker

    target = {"name": "agent-knowledge-test", "version": "3"}
    policy = case.policy.model_copy(update={"agent": target["name"], "version": target["version"]})
    env = knowledge_profile_environment(tmp_path, policy)
    deployment = json.loads(env["FOUNDRY_DEPLOYMENT_JSON"])
    if difference == "name":
        target["name"] = "agent-knowledge-other"
    if difference == "version":
        target["version"] = "1"
    deployment["agents"]["knowledge"] = target
    env["FOUNDRY_DEPLOYMENT_JSON"] = json.dumps(deployment)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    if difference is None:
        assert alert_worker.main(["--check-config"]) == 0
        assert json.loads(capsys.readouterr().out) == {"state": "configured"}
    else:
        with pytest.raises(ValueError, match="Knowledge evidence policy"):
            alert_worker.main(["--check-config"])
        sql = Mock(side_effect=AssertionError("SQL must not be initialized for an inconsistent installation"))
        monkeypatch.setattr(alert_worker, "build_mssql_python_connection_factory", sql)
        with pytest.raises(ValueError, match="Knowledge evidence policy"):
            alert_worker.main(["--execution-id", "unused"])
        sql.assert_not_called()
