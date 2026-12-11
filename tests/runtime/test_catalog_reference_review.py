"""Catalog labels can lead to human review only, under a separate installation policy."""
from contextlib import closing
from functools import partial
from hashlib import sha256
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.agents import passage_selector
from src.runtime.incident_first_start import triage_outcome
from src.workflows.incident_resolution.initial_triage import InitialTriageAssessment
from src.workflows.incident_resolution.triage_evidence import TriageEvidencePolicy
from tests.runtime.test_incident_first_start import case
from tests.runtime.test_manual_passage_review import record
from tests.runtime.test_passage_review_store import sample, sqlite_schema
from tests.runtime.test_passage_selector_receipts import Credential
from tests.runtime.test_triage_evidence import passage_review
from tests.workflows.incident_resolution.test_routing import create_context


PURPOSE = "catalog_reference_review_v1"


@pytest.fixture
def catalog(passage_review, sample):
    _, args, row, call, block = passage_review
    message = create_context(procedure_match="exact", execution_eligible=True,
                             recommended_next_step="procedure_execution", procedure_found=True)
    message.triage.source_documents = ["document-A"]
    block.text = message.triage.model_dump_json()
    base = args["policy"].model_dump()
    doc, = base["knowledge"]["documents"]
    procedure = message.triage.procedure
    doc.update(document_id="document-A", catalog_step=dict(procedure_id=procedure.id, procedure_name=procedure.name,
               procedure_version=procedure.version, step_id="1"))
    base["manual_passage_review"] = "manual_abstention_v1"
    old = TriageEvidencePolicy.model_validate(base)
    policy = TriageEvidencePolicy.model_validate(dict(base, catalog_reference_review=PURPOSE))
    rows = [dict(id=f"item-{n}", url=f"https://example.invalid/{n}",
                 content=json.dumps(dict(uid=f"chunk-{n}", blob_url=f"https://example.invalid/{n}", snippet="Unreviewed.")))
            for n in range(2, 5)]
    rows.insert(2, row)
    call.output = json.dumps({"documents": rows})
    return SimpleNamespace(args=dict(args, policy=policy), original=old, message=message, block=block,
                           rows=rows, row=row, call=call, native=args["response"].raw_representation.raw_representation)


@pytest.mark.asyncio
async def test_catalog_reference_is_never_a_citation_or_a_procedure_approval(catalog):
    c = catalog
    old = await record(c, c.original)
    result = await record(c, c.args["policy"])
    assert old.documentary_review_request is None
    assert old.model_dump() == result.model_dump(exclude={"documentary_review_request"})
    assert result.documentary_review_request.purpose == PURPOSE
    assert result.procedure_evidence.reason == "unresolved_citation"
    assert result.triage.recommended_next_step == "knowledge_review"
    assert not result.triage.execution_eligible and not result.triage.source_documents
    assert c.message.triage.source_documents == ["document-A"]
    plan = result.prepare_passage_review(**c.args)
    assert plan.purpose == PURPOSE and list(plan.choices().values()) == ["Reviewed step."]
    assert "document-A" not in passage_selector.request_body(plan, c.message.alert)["input"]
    with pytest.raises(ValueError):
        old.prepare_passage_review(**c.args)
    with pytest.raises(ValueError):
        result.prepare_passage_review(**dict(c.args, policy=c.original))


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    "other", "case", "space", "multiple", "duplicate", "mixed", "id_collision", "uid_collision",
    "two_rows", "duplicate_id", "duplicate_doc", "another_option", "edition", "step", "excerpt", "origin",
    "body", "other_tool", "no_agent", "foreign_item", "annotation", "missing_annotations", "duplicate_key",
    "omitted", "other_message", "procedure_id", "procedure_name", "procedure_version", "escalation",
])
async def test_uncertain_or_untrusted_document_cannot_create_review(catalog, change):
    c = catalog
    policy = c.args["policy"]
    data = policy.model_dump()
    docs = list(data["knowledge"]["documents"])
    doc = docs[0]
    triage = c.message.triage
    invalid = dict(other=["arbitrary"], case=["DOCUMENT-A"], space=["document-A "],
                   multiple=["document-A", "foreign"], duplicate=["document-A"]*2, mixed=["document-A", "item-1"])
    if change in invalid:
        triage.source_documents = invalid[change]
    elif change == "id_collision":
        c.row["id"] = "document-A"
    elif change == "uid_collision":
        c.row["content"] = c.row["content"].replace("passage-1", "document-A")
    elif change == "two_rows":
        c.rows.append(dict(c.row, id="other-row", content=c.row["content"].replace("passage-1", "other")))
    elif change == "duplicate_id":
        c.rows[0]["id"] = c.row["id"]
    elif change == "duplicate_doc":
        docs.append(dict(doc, version="2", blob_url="https://example.invalid/elsewhere"))
    elif change == "another_option":
        docs.append(dict(doc, document_id="document-B", blob_url=c.rows[0]["url"], excerpt="Unreviewed.",
                         snippet_sha256=sha256(b"Unreviewed.").hexdigest()))
    elif change in ("edition", "step"):
        doc["version" if change == "edition" else "catalog_step"] = None
        docs.append(dict(doc, document_id="other", version="1", blob_url="https://example.invalid/elsewhere",
                         catalog_step=policy.knowledge.documents[0].catalog_step.model_dump()))
    elif change == "excerpt": doc["excerpt"] = "Other excerpt"
    elif change == "origin": doc["blob_url"] += "-changed"
    elif change == "body": c.row["content"] = c.row["content"].replace("Reviewed step.", "Reviewed step!")
    elif change == "other_tool": c.call.name = "other"
    elif change == "no_agent":
        for item in [c.native, *c.native.output]:
            del item.agent_reference
    elif change == "foreign_item": c.call.response_id = "other"
    elif change == "annotation": c.block.annotations = [object()]
    elif change == "missing_annotations": del c.block.annotations
    elif change == "escalation": triage.escalation.required = True
    elif change.startswith("procedure_"): setattr(triage.procedure, change.split("_")[1], "wrong")
    c.block.text = triage.model_dump_json()
    if change == "duplicate_key": c.block.text = '{"source_documents":[],' + c.block.text[1:]
    if change == "omitted": c.block.text = triage.model_dump_json(exclude={"source_documents"})
    if change == "other_message": c.block.text = c.block.text.replace("Test.", "Test changed.")
    data["knowledge"]["documents"] = docs
    c.call.output = json.dumps({"documents": c.rows})
    result = await record(c, TriageEvidencePolicy.model_validate(data))
    assert result.documentary_review_request is None
    assert not result.triage.execution_eligible
    if change.endswith("collision"):
        assert not result.triage.source_documents


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["message", "retrieval", "policy", "host", "purpose", "evidence", "error", "reference"])
async def test_original_and_receipt_bound_on_reentry(catalog, change):
    c = catalog
    assessment = await record(c, c.args["policy"])
    assert assessment.documentary_review_request
    doc = assessment.model_dump()
    if change == "message": c.block.text += " "
    if change == "retrieval": c.call.output += " "
    if change == "policy":
        c.args["policy"] = c.args["policy"].model_copy(update={"manual_passage_review": None})
    if change == "host": del doc["documentary_review_request"]
    if change == "purpose": doc["documentary_review_request"]["purpose"] = "manual_abstention_v1"
    if change == "evidence": doc["procedure_evidence"]["reason"] = "unsupported_event_or_step"
    if change == "error": doc["triage_error"] = "invalid_json"
    if change == "reference": doc["triage"]["source_documents"] = ["document-A"]
    with pytest.raises(ValueError):
        InitialTriageAssessment.model_validate(doc).prepare_passage_review(**c.args)


@pytest.mark.asyncio
async def test_native_reference_follows_ordinary_preparation(catalog):
    c = catalog
    triage = c.message.triage
    triage.source_documents = ["item-1"]
    c.block.text = triage.model_dump_json()
    result = await record(c, c.args["policy"])
    assert result.triage.source_documents == ["item-1"] and result.documentary_review_request is None
    assert result.procedure_evidence.reason == "supported" and result.triage.execution_eligible


@pytest.mark.asyncio
async def test_worker_checkpoints_the_receipt_and_does_not_repeat_triage(catalog, case):
    from src.alert_worker import AlertWorker
    from src.workflows.incident_resolution.initial_triage import build_initial_triage_workflow
    from tests.runtime.test_alert_worker import Checkpoints

    c = catalog
    agents = SimpleNamespace(
        deployment_fingerprint=case.scope.foundry_sha256,
        run_classification=AsyncMock(return_value=c.message.classification.model_copy(update={"alert_id": case.alert.alert_id})),
        run_knowledge_with_response=AsyncMock(return_value=(c.message.knowledge.model_copy(update={"alert_id": case.alert.alert_id}), None)),
        run_alert_triage_with_response=AsyncMock(return_value=(c.message.triage, c.args["response"])),
    )
    checkpoints = Checkpoints()
    factory = partial(build_initial_triage_workflow, agents, case.scope, case.ledger, evidence_policy=c.args["policy"])
    worker = AlertWorker(case.worker, factory, checkpoints, "chat-test")
    state = await worker.consume(case.eid)
    assert state["state"] == "recorded" and checkpoints.roundtrips > 0
    assert state["documentary_review"] == PURPOSE
    assert await worker.consume(case.eid) == state
    for role in (agents.run_classification, agents.run_knowledge_with_response, agents.run_alert_triage_with_response):
        role.assert_awaited_once()
    assert "Mantén separados los identificadores" in agents.run_alert_triage_with_response.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("pick", [True, False])
async def test_review_only_selection_with_receipts_and_redelivery(catalog, sample, tmp_path, pick, record_property):
    c = catalog
    assessment = await record(c, c.args["policy"])
    outcome = json.dumps(triage_outcome(assessment, c.message.alert.alert_id))
    with closing(sqlite3.connect(tmp_path / "review.db")) as db, db:
        db.executescript(sqlite_schema("e3_passage_selector_receipts_v1.sql"))
        db.execute("UPDATE incident_workflow_starts SET outcome_json=? WHERE execution_id='wf-1'", (outcome,))
    sample.procedures.triage_evidence_policy = lambda: c.args["policy"]
    store = sample.store()
    store._deployment.project_endpoint = "https://fixture.services.ai.azure.com/api/projects/example"
    info = store.inspect_selection(*sample.params)
    assert info["options"] == 1 and info["state"] == "available"
    req = info["request"]
    binding = passage_selector.SelectorBinding(req["request_id"], req["map_sha256"], req["input_sha256"], "a"*64, "18")
    chosen = binding.map_sha256[:16]+"-1" if pick else "ninguno"
    reply = dict(id="resp_catalog_review", object="response", model="fixture", created_at=1, status="completed",
                 agent_reference=dict(type="agent_reference", name="triage", version="18"),
                 metadata=binding.metadata(), error=None,
                 output=[dict(type="message", role="assistant", id="msg_1", status="completed",
                              content=[dict(type="output_text", text=json.dumps({"pasaje": chosen}), annotations=[])])],
                 usage=dict(input_tokens=103, output_tokens=13, total_tokens=116))
    calls = []

    def handler(request):
        calls.append(request.method)
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["tool_choice"] == "none"
            assert json.loads(body["input"])["opciones"] == {binding.map_sha256[:16]+"-1": "Reviewed step."}
        return httpx.Response(200, json=reply)

    def select():
        return sample.store().select_passage(*sample.params, binding=binding, credential=Credential(),
                                              transport_factory=lambda: httpx.MockTransport(handler))

    state = select()
    assert state.state == "recorded" and state.card["purpose"] == PURPOSE
    assert state.card["review_only"] is True and bool(state.card["match"]) == pick
    assert select() == state and calls == ["POST", "GET"]
    assert sample.query("SELECT stage FROM e3_passage_review_events ORDER BY stage") == [(1,), (2,), (3,)]
    receipts = {name: json.loads(data) for name, data in sample.query("SELECT event,payload_json FROM e3_passage_selector_receipts")}
    assert set(receipts) == {"dispatch", "headers", "body"}
    assert receipts["body"]["mcp_calls"] == 0
    assert sample.query("SELECT outcome_json FROM incident_workflow_starts WHERE execution_id='wf-1'") == [(outcome,)]
    record_property("catalog_review", json.dumps(dict(
        options=info["options"], native_rows=len(c.rows), original_refs=len(c.message.triage.source_documents),
        verified_refs=len(assessment.triage.source_documents), executable=assessment.triage.execution_eligible,
        disposition=assessment.triage.recommended_next_step, purpose=state.card["purpose"], review_only=state.card["review_only"],
        choice="selected" if pick else "abstained", simulated_posts=calls.count("POST"), redelivery_posts=len(calls[2:]),
        simulated_gets=calls.count("GET"), receipts=sorted(receipts), outcome_sha256=sha256(outcome.encode()).hexdigest(),
    )))
