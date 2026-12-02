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
