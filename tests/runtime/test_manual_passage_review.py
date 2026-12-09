"""Tests for the installation-controlled documentary review of a normal abstention."""
from contextlib import closing
from dataclasses import replace
from functools import partial
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.runtime.incident_first_start import triage_outcome
from src.workflows.incident_resolution.executors.triage import AlertTriageExecutor
from src.workflows.incident_resolution.initial_triage import InitialTriageAssessment, RecordAssessment
from src.workflows.incident_resolution.models import KnowledgeEnrichedAlertContext
from src.workflows.incident_resolution.passage_review import manual_review_request
from src.workflows.incident_resolution.triage_evidence import TriageEvidencePolicy, verify_preparation
from tests.runtime.test_incident_first_start import case
from tests.runtime.test_passage_review_store import sample, selection
from tests.runtime.test_triage_evidence import passage_review
from tests.workflows.incident_resolution.test_routing import create_context
from tests.workflows.incident_resolution.test_safe_communication_triage_integration import RecordingWorkflowContext


@pytest.fixture
def abstention(passage_review):
    _, args, row, call, block = passage_review
    message = create_context(procedure_match="none", execution_eligible=False,
                             recommended_next_step="manual_analysis", procedure_found=False)
    block.text = message.triage.model_dump_json()
    policy = TriageEvidencePolicy.model_validate(dict(args["policy"].model_dump(), manual_passage_review="manual_abstention_v1"))
    return SimpleNamespace(args=dict(args, policy=policy), original_policy=args["policy"], message=message,
                           row=row, call=call, block=block)


async def record(case, policy):
    agents = SimpleNamespace(run_alert_triage_with_response=AsyncMock(return_value=(case.message.triage, case.args["response"])))
    executor = AlertTriageExecutor(agents, knowledge_policy=policy.knowledge, review_policy=policy,
                                   assess_preparation=partial(verify_preparation, policy=policy))
    context = RecordingWorkflowContext()
    alert = case.message.alert
    await executor.triage_alert(KnowledgeEnrichedAlertContext(alert=alert, classification=case.message.classification,
                                                               knowledge=case.message.knowledge), context)
    final = SimpleNamespace(yield_output=AsyncMock())
    await RecordAssessment(id="record_triage").record(context.messages[0], final)
    agents.run_alert_triage_with_response.assert_awaited_once()
    return final.yield_output.await_args.args[0]


@pytest.mark.asyncio
async def test_two_installation_policies_keep_the_same_manual_disposition(abstention):
    case = abstention
    enabled = await record(case, case.args["policy"])
    disabled = await record(case, case.original_policy)
    assert enabled.triage == disabled.triage == case.message.triage
    assert "documentary_review_request" not in disabled.model_dump()
    assert "manual_passage_review" not in case.original_policy.model_dump()
    other_scope = replace(case.args["affinity"], installation_id="customer-2")
    with pytest.raises(ValueError):
        disabled.prepare_passage_review(**dict(case.args, policy=case.original_policy, affinity=other_scope))
    with pytest.raises(ValueError):
        enabled.prepare_passage_review(**dict(case.args, policy=case.original_policy, affinity=other_scope))
    assert enabled.prepare_passage_review(**case.args).purpose == "manual_abstention_v1"


@pytest.mark.parametrize("change", ["catalog_reference", "omitted", "annotated", "unknown_annotations", "wrong_tool", "no_rows",
                                    "ambiguous", "wrong_response", "escalation", "missing_step", "invalid_json"])
def test_negative_evidence_never_issues_a_host_request(abstention, change):
    c = abstention
    if change == "catalog_reference":
        c.message.triage.source_documents = ["doc"]
        c.block.text = c.message.triage.model_dump_json()
    elif change == "omitted":
        body = json.loads(c.block.text)
        del body["source_documents"]
        c.block.text = json.dumps(body)
    elif change == "annotated":
        c.block.annotations = [object()]
    elif change == "unknown_annotations":
        del c.block.annotations
    elif change == "wrong_tool":
        c.call.name = "foreign"
    elif change == "no_rows":
        c.call.output = '{"documents":[]}'
    elif change == "ambiguous":
        c.call.output = json.dumps({"documents": [c.row, c.row]})
    elif change == "wrong_response":
        c.args["response"].response_id = "other"
    elif change == "escalation":
        c.message.triage.escalation.required = True
        c.block.text = c.message.triage.model_dump_json()
    elif change == "missing_step":
        c.call.output = c.call.output.replace("Reviewed step.", "Different step.")
    else:
        c.block.text = "{"
    assert manual_review_request(c.message.triage, c.args["response"], c.args["policy"]) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["historical", "message_bytes", "retrieval_bytes", "invalid_json_fallback"])
async def test_replay_binds_both_originals_and_requires_host_receipt(abstention, change):
    c = abstention
    assessment = await record(c, c.args["policy"])
    if change == "invalid_json_fallback":
        with pytest.raises(ValueError):
            InitialTriageAssessment.model_validate(dict(assessment.model_dump(), triage_error="invalid_json"))
        return
    if change == "historical":
        assessment = InitialTriageAssessment.model_validate(assessment.model_dump(exclude={"documentary_review_request"}))
    elif change == "message_bytes":
        c.block.text += " "
    else:
        c.call.output += " "
    with pytest.raises(ValueError):
        assessment.prepare_passage_review(**c.args)


@pytest.mark.asyncio
async def test_host_request_survives_journal_reentry_without_rerouting(abstention, sample, tmp_path):
    c = abstention
    assessment = await record(c, c.args["policy"])
    outcome = json.dumps(triage_outcome(assessment, c.message.alert.alert_id))
    with closing(sqlite3.connect(tmp_path / "review.db")) as db, db:
        db.execute("UPDATE incident_workflow_starts SET outcome_json=? WHERE execution_id='wf-1'", (outcome,))
    sample.procedures.triage_evidence_policy = lambda: c.args["policy"]
    store = sample.store()
    assert store.read(*sample.params).state == "available"
    first = store.reserve(*sample.params)
    assert first.state == "reserved"
    assert store.reserve(*sample.params).state == "unconfirmed"
    binding, choice = selection(first)
    store.bind_response(*sample.params, **binding)
    card = store.finish(*sample.params, **binding, selection_json=choice).card
    assert card["purpose"] == "manual_abstention_v1" and card["review_only"]
    assert store.reserve(*sample.params).card == card
    assert sample.query("SELECT COUNT(*) FROM e3_passage_review_events") == [(3,)]
    assert sample.query("SELECT outcome_json FROM incident_workflow_starts WHERE execution_id='wf-1'") == [(outcome,)]


@pytest.mark.asyncio
async def test_worker_records_request_once_through_checkpointed_graph(abstention, case):
    from src.alert_worker import AlertWorker
    from src.workflows.incident_resolution.initial_triage import build_initial_triage_workflow
    from tests.runtime.test_alert_worker import Checkpoints

    c = abstention
    agents = SimpleNamespace(
        deployment_fingerprint=case.scope.foundry_sha256,
        run_classification=AsyncMock(return_value=c.message.classification.model_copy(update={"alert_id": case.alert.alert_id})),
        run_knowledge_with_response=AsyncMock(return_value=(c.message.knowledge.model_copy(update={"alert_id": case.alert.alert_id}), None)),
        run_alert_triage_with_response=AsyncMock(return_value=(c.message.triage, c.args["response"])),
    )
    checkpoints = Checkpoints()
    factory = partial(build_initial_triage_workflow, agents, case.scope, case.ledger, evidence_policy=c.args["policy"])
    worker = AlertWorker(case.worker, factory, checkpoints, "chat-from-installation")
    state = await worker.consume(case.eid)
    assert state["state"] == "recorded" and checkpoints.roundtrips > 0
    assert await worker.consume(case.eid) == state
    assert state["documentary_review"] == "manual_abstention_v1"
    with closing(sqlite3.connect(case.path)) as db:
        raw, = db.execute("SELECT outcome_json FROM incident_workflow_starts WHERE execution_id=?", (case.eid,)).fetchone()
    record = json.loads(raw)["request"]
    assert record["documentary_review_request"]["response_id"] == c.args["response"].response_id
    assert record["triage"]["recommended_next_step"] == "manual_analysis" and not record["triage"]["execution_eligible"]
    for role in (agents.run_classification, agents.run_knowledge_with_response, agents.run_alert_triage_with_response):
        role.assert_awaited_once()


def test_published_legacy_map_fingerprint(passage_review):
    record, args, *_ = passage_review
    plan = record.prepare_passage_review(**args)
    assert plan.purpose == "passage_review_v1"
    assert plan.fingerprint == "bcf250ef4a519180bc07d6766f2986f1d9efc1c1fc79e69a99ff36daeccd5acb"
