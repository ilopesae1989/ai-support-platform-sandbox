from hashlib import sha256
import json
from types import SimpleNamespace
from pathlib import Path

import pytest

from src.config.procedure_configuration import build_procedure_configuration, PATH_KEY, HASH_KEY
from src.workflows.incident_resolution.triage_evidence import TriageEvidencePolicy, verify_preparation
from tests.config.test_f27_integrated_publication import bundle
from tests.workflows.incident_resolution.test_routing import create_context


def example():
    msg = create_context(procedure_match="exact", execution_eligible=True,
                         recommended_next_step="procedure_execution", procedure_found=True)
    msg.triage.source_documents = ["passage-1"]
    url = "https://example.invalid/procedures/role change"
    rule = dict(source=msg.alert.source, incident_origin=msg.alert.incident_origin,
                event_name=msg.alert.name, event_description=msg.alert.description,
                procedure_id=msg.triage.procedure.id, procedure_version=msg.triage.procedure.version,
                document_url=url, snippet_sha256=sha256(b"Reviewed step.").hexdigest())
    policy = TriageEvidencePolicy(server_label="kb", tool_name="retrieve", reviewed_passages=[rule])
    doc = dict(id="item-1", url=url, content=json.dumps(dict(uid="passage-1",
               blob_url=url.replace(" ", "%20"), snippet="Reviewed step.")))
    call = SimpleNamespace(type="mcp_call", server_label="kb", name="retrieve", status="completed",
                           error=None, output=json.dumps({"documents": [doc]}))
    native = SimpleNamespace(id="r1", status="completed", output=[call])
    response = SimpleNamespace(response_id="r1", raw_representation=SimpleNamespace(raw_representation=native))
    return msg, policy, doc, call, response


@pytest.mark.parametrize(("variant", "expected"), [
    ("original", "supported"), ("outer_id", "supported"), ("bad_ref", "unresolved_citation"),
    ("partial_refs", "unresolved_citation"), ("duplicate_id", "unresolved_citation"),
    ("wrong_origins", "unavailable_evidence"), ("wrong_tool", "unavailable_evidence"),
    ("wrong_body", "unsupported_event_or_step"), ("wrong_event", "unsupported_event_or_step"),
    ("no_policy", "missing_policy"), ("wrong_response", "unavailable_evidence"),
    ("other_source", "unsupported_event_or_step"), ("no_evidence", "unavailable_evidence"),
    ("multi_call", "unavailable_evidence"), ("wrong_origin", "unsupported_event_or_step"),
    ("empty_docs", "unresolved_citation"),
])
def test_preparation_follows_only_reviewed_evidence(variant, expected):
    msg, policy, doc, call, response = example()
    docs = [doc]
    if variant == "outer_id": msg.triage.source_documents = [doc["id"]]
    if variant == "bad_ref": msg.triage.source_documents = ["passage1"]
    if variant == "partial_refs": msg.triage.source_documents.append("invented")
    if variant == "duplicate_id": docs.append(doc.copy())
    if variant == "wrong_origins": doc["url"] += "-other"
    if variant == "wrong_tool": call.name = "other"
    if variant == "wrong_body":
        doc["content"] = json.dumps({**json.loads(doc["content"]), "snippet": "Screenshot."})
    if variant == "wrong_event": msg.alert.description = "Routine maintenance."
    if variant == "no_policy": policy = None
    if variant == "wrong_response": response.response_id = "r2"
    if variant == "other_source": msg.alert.source = "email"
    if variant == "no_evidence": response = None
    if variant == "multi_call": response.raw_representation.raw_representation.output.append(call)
    if variant == "wrong_origin": msg.alert.incident_origin = "synthetic_demo"
    if variant == "empty_docs": docs = []
    call.output = json.dumps({"documents": docs})
    result, audit = verify_preparation(msg.triage, response, msg.alert, policy)
    assert audit.reason == expected and audit.proposed_route == "procedure_execution"
    allowed = expected == "supported"
    assert result.execution_eligible is allowed
    assert result.recommended_next_step == ("procedure_execution" if allowed else "knowledge_review")
    assert result.procedure == msg.triage.procedure
    assert msg.triage.recommended_next_step == "procedure_execution"


@pytest.mark.parametrize(("case", "reason"), [
    ("exact_id", "supported"),
    ("legacy_uid", "supported"),
    ("empty_policy", "unsupported_event_or_step"),
    ("other_call", "unavailable_evidence"),
    ("other_message", "unavailable_evidence"),
    ("other_agent_version", "unavailable_evidence"),
    ("missing_link", "unavailable_evidence"),
    ("retrieval_error", "unavailable_evidence"),
    ("response_error", "unavailable_evidence"),
    ("id_uid_collision", "unresolved_citation"),
    ("duplicate_id", "unresolved_citation"),
    ("previous_id", "unresolved_citation"),
])
def test_foundry_row_id_is_scoped_to_one_response_and_passage(case, reason):
    msg, policy, doc, call, response = example()
    native = response.raw_representation.raw_representation
    ref = {"name": "triage", "version": "2", "type": "agent_reference"}
    native.agent_reference = ref
    call.response_id = native.id
    call.agent_reference = ref.copy()
    message = SimpleNamespace(type="message", response_id=native.id, agent_reference=ref.copy())
    native.output.append(message)
    msg.triage.source_documents = [doc["id"]]
    payload = {"documents": [doc]}
    if case == "legacy_uid":
        msg.triage.source_documents = [json.loads(doc["content"])["uid"]]
    elif case == "empty_policy":
        policy = policy.model_copy(update={"reviewed_passages": ()})
    elif case == "other_call":
        call.response_id = "previous-response"
    elif case == "other_message":
        message.response_id = "previous-response"
    elif case == "other_agent_version":
        call.agent_reference["version"] = "1"
    elif case == "missing_link":
        del call.response_id
    elif case == "retrieval_error":
        payload["isError"] = True
    elif case == "response_error":
        native.error = {"code": "error"}
    elif case in ("id_uid_collision", "duplicate_id"):
        other = json.loads(doc["content"])
        other.update(uid=doc["id"] if case == "id_uid_collision" else "different", snippet="Other step")
        payload["documents"].append(dict(doc, content=json.dumps(other),
                                         id="second" if case == "id_uid_collision" else doc["id"]))
    elif case == "previous_id":
        msg.triage.source_documents = ["previous-item"]
    call.output = json.dumps(payload)
    result, decision = verify_preparation(msg.triage, response, msg.alert, policy)
    assert decision.reason == reason
    assert result.execution_eligible is (reason == "supported")
    expected = msg.triage.source_documents if reason in ("supported", "unsupported_event_or_step") else []
    assert result.source_documents == expected


def test_installation_snapshot_binds_exact_reviewed_evidence(tmp_path):
    env = bundle(tmp_path)
    old = build_procedure_configuration(env)
    assert old.triage_evidence_policy() is None
    manifest = Path(env[PATH_KEY])
    content = json.loads(manifest.read_bytes())
    policy = example()[1]
    evidence = manifest.parent / "evidence.json"
    evidence.write_text(policy.model_dump_json())
    content["schema_version"] = "1.1"
    content["files"]["evidence"] = {"name": evidence.name, "sha256": sha256(evidence.read_bytes()).hexdigest()}
    manifest.write_text(json.dumps(content))
    env[HASH_KEY] = sha256(manifest.read_bytes()).hexdigest()
    new = build_procedure_configuration(env)
    assert new.fingerprint != old.fingerprint and new.triage_evidence_policy() == policy
    evidence.write_text("{}")
    with pytest.raises(ValueError, match="digest mismatch"):
        build_procedure_configuration(env)
    assert new.triage_evidence_policy() == policy


def test_legacy_record_remains_readable_without_new_metadata():
    from src.runtime.incident_first_start import validate_outcome
    msg, *_ = example()
    request = dict(alert_id=msg.alert.alert_id, source_severity=msg.triage.source_severity,
                   triage=msg.triage.model_dump(mode="json"))
    legacy = {"kind": "initial_triage", "request": request}
    assert validate_outcome(legacy, msg.alert.alert_id) == legacy


@pytest.mark.parametrize(("case", "reason", "linked"), [
    ("correct", "supported", True),
    ("legacy_uid", "supported", True),
    ("empty", "unresolved_citation", False),
    ("document_id", "catalog_identity_mismatch", True),
    ("other_edition", "catalog_identity_mismatch", True),
    ("wrong_name", "catalog_identity_mismatch", True),
    ("no_rule", "unsupported_event_or_step", True),
    ("ambiguous_key", "catalog_conflict", False),
    ("other_response", "unavailable_evidence", False),
    ("different_steps", "catalog_conflict", False),
    ("rule_on_other_passage", "unsupported_event_or_step", True),
    ("same_step", "supported", True),
])
def test_cited_catalog_step_and_event_rule_must_agree(case, reason, linked):
    from agent_framework import WorkflowCheckpoint
    from src.alert_worker import first_start_checkpoint_types
    from src.persistence.checkpoint_codec import WorkflowCheckpointCodec
    from src.workflows.incident_resolution.initial_triage import InitialTriageAssessment

    msg, policy, doc, call, response = example()
    rule, = policy.reviewed_passages
    procedure = msg.triage.procedure
    step = dict(procedure_id=procedure.id, procedure_version=procedure.version,
                procedure_name=procedure.name, step_id="initial")
    document = dict(document_id="DOC", version="2", name="Source", blob_url=doc["url"],
                    snippet_sha256=rule.snippet_sha256, excerpt="Reviewed step.", catalog_step=step)
    config = policy.model_dump(mode="json")
    documents = [document]
    config["knowledge"] = dict(agent="knowledge", version="1", server_label="kb",
                               tool_name="retrieve", search_host="search.invalid", index="docs",
                               api_version="v1", documents=documents)
    if case != "legacy_uid":
        msg.triage.source_documents = [doc["id"]]
    if case == "empty":
        msg.triage.source_documents = []
    elif case == "document_id":
        procedure.id = document["document_id"]
        config["reviewed_passages"][0]["procedure_id"] = procedure.id
        msg.triage.corporate_criticality = "high"
        msg.triage.criticality_source = "procedure"
        config["reviewed_criticalities"] = [dict(
            config["reviewed_passages"][0], corporate_criticality="high", criticality_source="procedure",
            source_severity=msg.alert.source_severity, environment=msg.alert.environment)]
    elif case == "other_edition":
        procedure.version = "v2"
    elif case == "wrong_name":
        procedure.name = "Other name"
    elif case == "no_rule":
        config["reviewed_passages"] = []
    elif case == "ambiguous_key":
        documents.append(dict(document, document_id="SECOND"))
    elif case == "other_response":
        response.response_id = "r2"
    elif case in ("different_steps", "rule_on_other_passage", "same_step"):
        other_hash = sha256(b"Another passage.").hexdigest()
        chunk = dict(json.loads(doc["content"]), uid="uid2", snippet="Another passage.")
        other = dict(doc, id="item-2", content=json.dumps(chunk))
        call.output = json.dumps({"documents": [doc, other]})
        msg.triage.source_documents.append("item-2")
        config["reviewed_passages"][0]["snippet_sha256"] = other_hash
        if case != "rule_on_other_passage":
            step_id = "initial" if case == "same_step" else "other"
            documents.append(dict(document, snippet_sha256=other_hash, excerpt=chunk["snippet"],
                                  catalog_step=dict(step, step_id=step_id)))

    result, audit = verify_preparation(msg.triage, response, msg.alert, TriageEvidencePolicy.model_validate(config))
    assert audit.reason == reason
    assert result.execution_eligible is (reason == "supported")
    assert result.criticality_source == result.corporate_criticality == "unknown"
    assert (audit.catalog_step is not None) is linked
    if linked:
        assert audit.catalog_step.procedure_id == step["procedure_id"]
        assert audit.catalog_step.reference in result.source_documents
        if case == "same_step":
            assert audit.catalog_step.reference == "item-2"
    assessment = InitialTriageAssessment(alert_id=msg.alert.alert_id, triage=result,
                                         source_severity=msg.alert.source_severity, procedure_evidence=audit)
    assert InitialTriageAssessment.model_validate_json(assessment.model_dump_json()) == assessment
    if case == "correct":
        codec = WorkflowCheckpointCodec(allowed_types=frozenset(first_start_checkpoint_types()))
        checkpoint = WorkflowCheckpoint(workflow_name="initial", graph_signature_hash="test",
                                        state={"decision": audit})
        assert codec.decode(codec.encode(checkpoint)).state["decision"] == audit
        for field in ("alert_id", "reference", "procedure_id"):
            changed = assessment.model_dump(mode="json")
            changed["procedure_evidence"]["catalog_step"][field] = "foreign"
            with pytest.raises(ValueError):
                InitialTriageAssessment.model_validate(changed)


@pytest.fixture
def passage_review():
    from src.runtime.execution_affinity import ExecutionAffinity, ProductReleaseIdentity
    from src.workflows.incident_resolution.initial_triage import InitialTriageAssessment
    from src.workflows.incident_resolution.workflow_input import AdmittedIncidentWorkflowInput

    msg, policy, doc, call, response = example()
    rule, = policy.reviewed_passages
    step = dict(procedure_id="catalog", procedure_name="List", procedure_version="2", step_id="1")
    document = dict(document_id="doc", name="Title", version="1", blob_url=doc["url"],
                    snippet_sha256=rule.snippet_sha256, excerpt="Reviewed step.", catalog_step=step)
    profile = dict(agent="knowledge", version="1", server_label="kb", tool_name="retrieve",
                   search_host="search.invalid", index="docs", api_version="v1", documents=[document])
    policy = TriageEvidencePolicy.model_validate(dict(policy.model_dump(), knowledge=profile))
    msg.triage.source_documents = []
    block = SimpleNamespace(type="output_text", annotations=[], text=msg.triage.model_dump_json())
    native = response.raw_representation.raw_representation
    native.output.append(SimpleNamespace(type="message", status="completed", role="assistant", content=[block]))
    result, decision = verify_preparation(msg.triage, response, msg.alert, policy)
    record = InitialTriageAssessment(alert_id=msg.alert.alert_id, source_severity=msg.alert.source_severity,
                                     triage=result.model_copy(update={"source_severity": msg.alert.source_severity}),
                                     procedure_evidence=decision)
    admitted = AdmittedIncidentWorkflowInput(alert=msg.alert, conversation_id="chat", execution_id="wf-1")
    release = ProductReleaseIdentity(release_id="R1", source_sha256="a"*64, environment_sha256="b"*64)
    affinity = ExecutionAffinity(installation_id="customer-1", release=release,
                                 foundry_sha256="c"*64, procedures_sha256="d"*64)
    args = dict(affinity=affinity, admitted=admitted, response=response, policy=policy,
                expected_response_id=response.response_id, request_id="review-1")
    return record, args, doc, call, block


def select(plan, answer, fingerprint=None):
    return plan.resolve(recorded_fingerprint=fingerprint or plan.fingerprint,
                        selection_response_id="selection-1", selection_json=json.dumps({"pasaje": answer}))


def test_review_survives_reread_without_modifying_outcome_or_citations(passage_review):
    record, args, row, _, _ = passage_review
    saved = record.model_dump_json()
    plan = record.prepare_passage_review(**args)
    restored = type(record).model_validate_json(saved).prepare_passage_review(**args)
    assert restored == plan
    label, = plan.choices()
    receipt = select(restored, label, plan.fingerprint)
    assert receipt["review_only"] and receipt["match"]["procedure_id"] == "catalog"
    assert receipt["match"]["row_sha256"] == sha256(row["id"].encode()).hexdigest()
    assert receipt["documentary_response_id"] == "r1"
    assert select(plan, "ninguno")["match"] is None
    assert saved == record.model_dump_json() and record.triage.source_documents == []
    assert not record.triage.execution_eligible


@pytest.mark.parametrize("change", ["installation", "execution", "request", "policy", "rows", "tenant"])
def test_review_rejects_reuse_after_scope_change(passage_review, change):
    from dataclasses import replace
    record, args, row, call, _ = passage_review
    old = record.prepare_passage_review(**args)
    if change == "installation":
        args["affinity"] = replace(args["affinity"], installation_id="another-customer")
    elif change == "execution":
        args["admitted"] = replace(args["admitted"], execution_id="wf-2")
    elif change == "request":
        args["request_id"] = "review-2"
    elif change == "tenant":
        args["admitted"].alert.tenant_id = "another-tenant"
    elif change == "policy":
        args["policy"] = args["policy"].model_copy(update={"reviewed_passages": ()})
    else:
        call.output = json.dumps({"documents": [dict(row, id="another-id")]})
    current = record.prepare_passage_review(**args)
    label, = old.choices()
    with pytest.raises(ValueError):
        select(current, label)
    with pytest.raises(ValueError):
        select(current, "ninguno", old.fingerprint)


@pytest.mark.parametrize("change", ["response", "duplicate", "ambiguous", "missing_excerpt", "wrong_outcome",
                                     "not_empty", "annotation", "foreign_item"])
def test_review_requires_original_uncited_message_and_unique_passage(passage_review, change):
    record, args, row, call, block = passage_review
    if change == "response":
        args["expected_response_id"] = "other"
    elif change == "duplicate":
        call.output = json.dumps({"documents": [row, row]})
    elif change in ("ambiguous", "missing_excerpt"):
        config = args["policy"].model_dump(mode="json")
        docs = config["knowledge"]["documents"]
        if change == "ambiguous":
            docs.append(dict(docs[0], document_id="other"))
        else:
            docs[0]["excerpt"] = "Foreign text"
        args["policy"] = TriageEvidencePolicy.model_validate(config)
    elif change == "not_empty":
        block.text = json.dumps(dict(json.loads(block.text), source_documents=["unverified"]))
    elif change == "annotation":
        block.annotations = ["unverified"]
    elif change == "foreign_item":
        call.response_id = "wrong"
    else:
        block.text = json.dumps(dict(json.loads(block.text), technical_summary="different"))
    with pytest.raises(ValueError):
        record.prepare_passage_review(**args)


def test_review_rejects_unapproved_rows_and_extra_or_duplicate_selections(passage_review):
    record, args, row, call, _ = passage_review
    chunk = dict(json.loads(row["content"]), snippet="Unreviewed")
    call.output = json.dumps({"documents": [dict(row, content=json.dumps(chunk))]})
    plan = record.prepare_passage_review(**args)
    assert not plan.choices() and select(plan, "ninguno")["match"] is None
    for payload in ('{"pasaje":"B"}', '{"pasaje":"ninguno","eligible":true}',
                    '{"pasaje":"B","pasaje":"ninguno"}', '{"pasaje":false}'):
        with pytest.raises(ValueError):
            plan.resolve(recorded_fingerprint=plan.fingerprint, selection_response_id="s1", selection_json=payload)


def test_reordering_two_valid_options_invalidates_old_labels(passage_review):
    record, args, row, call, _ = passage_review
    text = "Another reviewed step."
    chunk = dict(json.loads(row["content"]), uid="second", snippet=text)
    other = dict(row, id="second-id", content=json.dumps(chunk))
    config = args["policy"].model_dump(mode="json")
    docs = config["knowledge"]["documents"]
    docs.append(dict(docs[0], excerpt=text, snippet_sha256=sha256(text.encode()).hexdigest(),
                     catalog_step=dict(docs[0]["catalog_step"], step_id="2")))
    args["policy"] = TriageEvidencePolicy.model_validate(config)
    call.output = json.dumps({"documents": [row, other]})
    first = record.prepare_passage_review(**args)
    label, second = first.choices()
    assert select(first, label)["match"]["step_id"] == "1"
    assert select(first, second)["match"]["step_id"] == "2"
    call.output = json.dumps({"documents": [other, row]})
    reordered = record.prepare_passage_review(**args)
    with pytest.raises(ValueError):
        select(reordered, label)
