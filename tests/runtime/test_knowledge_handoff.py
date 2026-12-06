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


@pytest.mark.parametrize("variant", [
    "same_field", "also_summary", "other_marker", "other_url", "overlap",
    "summary_only", "missing_annotation", "other_field",
])
def test_repeated_reference_requires_distinct_locations_and_one_reviewed_passage(case, variant):
    data = case.result.model_dump()
    second = "【2:0†source】" if variant == "other_marker" else case.marker
    if variant == "same_field":
        data["documents"][0]["relevance_summary"] += " " + second
    elif variant == "summary_only":
        data["documents"][0]["relevance_summary"] = "No citation"
        data["knowledge_summary"] = case.marker + " " + second
    elif variant == "other_field":
        data["documents"][0]["name"] += second
    else:
        data["knowledge_summary"] = second
    text = json.dumps(data, ensure_ascii=False)
    annotations = []
    for start in (text.index(case.marker), text.rindex(second)):
        annotations.append(dict(type="url_citation", url=case.url, start_index=start,
                                end_index=start + len(case.marker)))
    if variant == "other_url":
        annotations[1]["url"] += "&allowUnsafeKeys=true"
    if variant == "overlap":
        annotations[1] = annotations[0]
    if variant == "missing_annotation":
        annotations.pop()
    case.block.update(text=text, annotations=annotations[::-1])
    result = KnowledgeResult.model_validate(data)
    decision = attest_knowledge(result, case.response, "A", case.policy)
    projected, decision = for_triage(result, decision, "A", case.policy)
    if variant in ("same_field", "also_summary", "other_marker"):
        assert decision.status == "cited" and decision.passage_hashes == (case.digest,)
        assert len(projected.documents) == 1 and projected.documents[0].relevance_summary == case.text
    else:
        assert decision.status == "unresolved" and not projected.documents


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


def remove_citation(case, claim):
    data = claim.model_dump()
    data["documents"][0]["relevance_summary"] = "Unverified opinion."
    case.block.update(text=json.dumps(data), annotations=[])
    return KnowledgeResult.model_validate(data)


@pytest.mark.parametrize("variant", [
    "unique","rows","edition","unversioned","origin","hash","excerpt","index",
    "ambiguous_step","marker","another_response","another_alert","new_policy",
])
def test_uncited_catalog_match_requires_unique_native_evidence_and_same_policy(case, variant):
    definition = case.policy.model_dump()
    rule = definition["documents"][0]
    rule["catalog_step"] = dict(procedure_id="PROC-42", procedure_version="2",
                                procedure_name="Restart assessment", step_id="check")
    claim = remove_citation(case, case.result)
    if variant == "rows":
        case.call["output"] = json.dumps({"documents":[case.row,case.row]})
    elif variant == "edition":
        rule["version"] = "2"
    elif variant == "unversioned":
        rule["version"] = None
        claim.documents[0].version = None
        case.block["text"] = claim.model_dump_json()
    elif variant == "origin":
        rule["blob_url"] += "/other"
    elif variant == "hash":
        rule["snippet_sha256"] = "f"*64
    elif variant == "excerpt":
        rule["excerpt"] = "Other instructions"
    elif variant == "index":
        definition["index"] = "another-index"
    elif variant == "ambiguous_step":
        definition["documents"] = [rule, {**rule, "catalog_step":{**rule["catalog_step"], "step_id":"other"}}]
    elif variant == "marker":
        claim = case.result
        case.block["text"] = json.dumps(claim.model_dump())
    elif variant == "another_response":
        case.call["response_id"] = "other-response"
    policy = KnowledgeEvidencePolicy.model_validate(definition)
    decision = attest_knowledge(claim, case.response, "A", policy)
    projected, decision = for_triage(claim, decision, "A", policy)
    if variant == "new_policy":
        policy = policy.model_copy(update={"index":"other"})
    alert_id = "B" if variant == "another_alert" else "A"
    projected, decision = for_triage(projected, decision, alert_id, policy)
    assert decision.status == "unresolved" and not decision.passage_hashes
    assert not projected.knowledge_found and not projected.documents
    if variant == "unique":
        match = decision.uncited_catalog_match
        assert match.document_id == "DOC-1" and match.procedure_id == "PROC-42"
        assert match.response_id == "r" and match.snippet_sha256 == case.digest
    else:
        assert decision.uncited_catalog_match is None


from tests.runtime.test_incident_first_start import case as worker_case


@pytest.mark.asyncio
@pytest.mark.parametrize(("linked","uncited"), [(False,False), (True,False), (True,True)])
async def test_worker_hands_reviewed_excerpt_to_triage_through_checkpointed_graph(worker_case,case,linked,uncited):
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
    if uncited:
        knowledge = remove_citation(case,knowledge)
        captured = create_context(procedure_match="exact",execution_eligible=True,
                                  recommended_next_step="procedure_execution",procedure_found=True)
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

    if linked:
        definition = case.policy.model_dump(mode="json")
        definition["documents"][0]["catalog_step"] = dict(procedure_id="PROC-42", procedure_version="2",
                                                         procedure_name="Restart assessment", step_id="check")
        case.policy = KnowledgeEvidencePolicy.model_validate(definition)
    options = TriageEvidencePolicy(knowledge=case.policy,server_label="triage",tool_name="retrieve",
                                   reviewed_passages=[])
    factory = partial(build_initial_triage_workflow,Agents(),worker_case.scope,worker_case.ledger,
                      evidence_policy=options)
    checkpoints = Checkpoints()
    worker = AlertWorker(worker_case.worker,factory,checkpoints,"trusted-test-conversation")
    state = await worker.consume()
    assert state["state"] == "recorded" and state["execution_id"] == worker_case.eid
    assert checkpoints.roundtrips >= 3 and len(prompts) == 1
    if uncited:
        from src.runtime.incident_first_start import validate_outcome
        from tests.runtime.test_incident_first_start import execute
        assert "PROC-42" not in prompts[0] and case.text not in prompts[0]
        assert (await worker.consume(execution_id=worker_case.eid))["state"] == "recorded"
        assert len(prompts) == 1
        saved, = execute(worker_case,"SELECT outcome_json FROM incident_workflow_starts")
        result = validate_outcome(json.loads(saved[0]),aid)
        request = result["request"]
        assert request["uncited_catalog_match"]["procedure_id"] == "PROC-42"
        assert not request["triage"]["execution_eligible"] and not request["triage"]["source_documents"]
        request["uncited_catalog_match"]["alert_id"] = "other"
        with pytest.raises(ValueError):
            validate_outcome(result,aid)
        return
    assert case.text in prompts[0] and "Unverified opinion" not in prompts[0]
    assert ('"procedure_id":"PROC-42"' in prompts[0]) is linked
    assert ('"document_id":"DOC-1"' in prompts[0]) is linked
    if linked:
        assert "documents[i].id" in prompts[0]
        assert "id o el uid" not in prompts[0]
        assert "Con source_documents vacío" in prompts[0]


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

@pytest.mark.parametrize("variant", ["valid", "old_version", "other_name", "absent_step", "document_id", "unpublished"])
def test_catalog_step_is_validated_when_loading_installation(tmp_path,case,variant):
    from src.config.procedure_configuration import build_procedure_configuration
    profile = case.policy.model_dump(mode="json")
    env = knowledge_profile_environment(tmp_path,case.policy)
    catalog_file = tmp_path / "catalog.json"
    catalog = json.loads(catalog_file.read_bytes())
    entry = next(item for item in catalog["procedures"] if item["lifecycle"] == "published")
    step = {"procedure_id":entry["procedure_id"], "procedure_name":entry["procedure_name"],
            "procedure_version":entry["procedure_version"], "step_id":entry["step_ids"][0]}
    if variant in ("old_version","other_name","absent_step","document_id"):
        key = {"old_version":"procedure_version","other_name":"procedure_name","absent_step":"step_id",
               "document_id":"procedure_id"}[variant]
        step[key] = "DOC-1" if variant=="document_id" else "unavailable"
    manifest_file = tmp_path / "manifest.json"
    manifest = json.loads(manifest_file.read_bytes())
    if variant == "unpublished":
        entry["lifecycle"] = "draft"
        catalog_file.write_text(json.dumps(catalog))
        manifest["files"]["catalog"]["sha256"] = sha256(catalog_file.read_bytes()).hexdigest()
    profile["documents"][0]["catalog_step"] = step
    evidence_file = tmp_path / "evidence.json"
    evidence = json.loads(evidence_file.read_bytes())
    evidence["knowledge"] = profile
    evidence_file.write_text(json.dumps(evidence))
    manifest["files"]["evidence"]["sha256"] = sha256(evidence_file.read_bytes()).hexdigest()
    manifest_file.write_text(json.dumps(manifest))
    env["PROCEDURE_CONFIGURATION_SHA256"] = sha256(manifest_file.read_bytes()).hexdigest()
    if variant == "valid":
        cfg = build_procedure_configuration(env)
        assert cfg.triage_evidence_policy().knowledge.documents[0].catalog_step.procedure_id == entry["procedure_id"]
    else:
        with pytest.raises(ValueError):
            build_procedure_configuration(env)


@pytest.mark.parametrize("variant", ["new_policy", "other_alert", "missing", "ambiguous"])
def test_undemonstrated_catalog_link_is_withheld(case,variant):
    from src.workflows.incident_resolution.executors.triage import AlertTriageExecutor
    profile = case.policy.model_dump(mode="json")
    doc = profile["documents"][0]
    doc["catalog_step"] = dict(procedure_id="PROC-42",procedure_name="Maintenance",procedure_version="1",step_id="1")
    if variant == "ambiguous":
        profile["documents"].append({**doc, "catalog_step":{**doc["catalog_step"],"procedure_id":"PROC-43"}})
    policy = KnowledgeEvidencePolicy.model_validate(profile)
    decision = attest_knowledge(case.result,case.response,"A",case.policy if variant == "new_policy" else policy)
    validated,checked = for_triage(case.result,None if variant=="missing" else decision,
                                  "B" if variant=="other_alert" else "A",policy)
    assert not validated.documents
    hint = AlertTriageExecutor._catalog_guidance(validated,checked,policy)
    assert "PROC-42" not in hint and "PROC-43" not in hint
