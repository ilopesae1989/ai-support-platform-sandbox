"""Initial triage with an uncited procedure claim. Only agent responses are simulated."""
from copy import deepcopy
from dataclasses import replace
from functools import partial
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from agent_framework import InMemoryCheckpointStorage
import pytest

from src.agents.catalog import AgentKey, FoundryAgentDefinition, build_agent_catalog
from src.agents.contracts import AlertTriageResult
from src.agents.foundry_agents import FoundryAgents
from src.runtime.incident_first_start import run_first_triage, validate_outcome
from src.workflows.incident_resolution.initial_triage import build_initial_triage_workflow
from src.workflows.incident_resolution.uncited_proposal import UncitedProcedureProposal, is_uncited_proposal
from tests.agents.test_initial_triage_endpoint_versions import OfflineCredential
from tests.runtime.test_incident_first_start import case
from tests.runtime.test_triage_evidence import passage_review
from tests.workflows.incident_resolution.test_routing import create_context


DEFINITION = FoundryAgentDefinition(AgentKey.ALERT_TRIAGE, "triage-test", "16")
RESPONSE_ID = "resp-test-uncited"


@pytest.fixture
def original_text():
    sample = create_context(procedure_match="exact", execution_eligible=False,
                            recommended_next_step="knowledge_review", procedure_found=True)
    data = sample.triage.model_dump()
    data.update(knowledge_coverage="partial", source_documents=[], technical_summary="Revisión de la suscripción.")
    return "  " + json.dumps(data, ensure_ascii=False, indent=2) + "\r\n"


def response_for(text, *, repeat_message_identity=True):
    ref = dict(type="agent_reference", name=DEFINITION.name, version=DEFINITION.version)
    rid = RESPONSE_ID
    block = SimpleNamespace(type="output_text", text=text, annotations=[])
    message = SimpleNamespace(type="message", role="assistant", status="completed", content=[block])
    if repeat_message_identity:
        message.response_id = rid
        message.agent_reference = ref.copy()
    native = SimpleNamespace(id=rid, status="completed", error=None, agent_reference=ref, output=[message])
    return SimpleNamespace(text=text, response_id=rid, raw_representation=SimpleNamespace(raw_representation=native))


def workflow(case, text, policy):
    sample = create_context(procedure_match="none", execution_eligible=False,
                            recommended_next_step="manual_analysis", procedure_found=False)
    alert_id = case.alert.alert_id
    agents = SimpleNamespace(deployment_fingerprint=case.scope.foundry_sha256,
        run_classification=AsyncMock(return_value=sample.classification.model_copy(update={"alert_id": alert_id})),
        run_knowledge_with_response=AsyncMock(return_value=(sample.knowledge.model_copy(update={"alert_id": alert_id}), None)),
        run_alert_triage_with_response=AsyncMock(return_value=FoundryAgents.parse_triage_response(
            DEFINITION, response_for(text, repeat_message_identity=False))))
    factory = partial(build_initial_triage_workflow, agents=agents, affinity=case.scope, execution_store=case.ledger,
                      evidence_policy=policy, triage_definition=DEFINITION)
    return factory, agents


def check_record(case, outcome, text):
    assert validate_outcome(outcome, case.alert.alert_id) == outcome
    assert outcome["kind"] == "initial_triage"
    record = outcome["request"]
    audit = record["uncited_proposal"]
    assert audit == dict(reason="procedure_claim_without_citations", agent=DEFINITION.name, version=DEFINITION.version,
                         response_id=RESPONSE_ID, message_sha256=sha256(text.encode()).hexdigest(),
                         original_text=text)
    assert record["triage"]["source_severity"] == case.alert.source_severity
    assert record["triage"]["recommended_next_step"] == "manual_analysis"
    assert record["triage"]["procedure"] is None and not record["triage"]["execution_eligible"]
    assert "documentary_review_request" not in record and "uncited_catalog_match" not in record


@pytest.mark.asyncio
async def test_manual_graph_and_redelivery(case, original_text, passage_review):
    case.admit()
    factory, agents = workflow(case, original_text, passage_review[1]["policy"])
    options = dict(store=case.worker, workflow_factory=factory, execution_id=case.eid,
                   checkpoint_storage=InMemoryCheckpointStorage())
    first = await run_first_triage(**options)
    check_record(case, first.outcome, original_text)
    assert (await run_first_triage(**options)).outcome == first.outcome
    for call in (agents.run_classification, agents.run_knowledge_with_response, agents.run_alert_triage_with_response):
        call.assert_awaited_once()
    for change in ("hash", "decision", "request"):
        altered = deepcopy(first.outcome)
        record = altered["request"]
        if change == "hash":
            record["uncited_proposal"]["original_text"] += " "
        elif change == "decision":
            record["triage"]["confidence"] = 0.9
        else:
            record["documentary_review_request"] = dict(response_id="other", message_sha256="a"*64, retrieval_sha256="b"*64)
        with pytest.raises(ValueError):
            validate_outcome(altered, case.alert.alert_id)


@pytest.mark.parametrize("change", ["wrong_agent", "wrong_item", "wrong_response", "incomplete", "duplicate",
                                   "annotations", "ambiguous_message", "implicit_citations", "different_proposal"])
def test_original_must_be_unambiguous_and_bound(original_text, change):
    response = response_for(original_text)
    proposal = AlertTriageResult.model_validate_json(original_text)
    native = response.raw_representation.raw_representation
    msg, = native.output
    block, = msg.content
    if change == "wrong_agent": native.agent_reference["version"] = "17"
    if change == "wrong_item": msg.agent_reference["name"] = "other"
    if change == "wrong_response": msg.response_id = "another-response"
    if change == "incomplete": native.status = "incomplete"
    if change == "duplicate": block.text = block.text.replace('"source_documents": [],', '"source_documents": [], "source_documents": [],')
    if change == "annotations": block.annotations = [{"type": "citation"}]
    if change == "ambiguous_message": native.output.append(msg)
    if change == "implicit_citations":
        data = json.loads(block.text)
        del data["source_documents"]
        block.text = json.dumps(data)
    if change == "different_proposal": proposal.technical_summary = "Another message."
    with pytest.raises(ValueError):
        UncitedProcedureProposal.from_response(proposal, response, DEFINITION)


@pytest.mark.parametrize("different", [
    {"source_documents": ["passage-1"]}, {"criticality_source": "procedure"},
    {"execution_eligible": True}, {"recommended_next_step": "manual_analysis"}, {"procedure_found": False},
])
def test_other_routes_are_preserved(original_text, different):
    proposal = AlertTriageResult.model_validate_json(original_text)
    assert not is_uncited_proposal(proposal.model_copy(update=different))


@pytest.mark.asyncio
@pytest.mark.parametrize(("item_metadata", "accepted"), [
    ({}, True),
    ({"response_id": RESPONSE_ID, "agent_reference": {"type": "agent_reference",
                                                       "name": DEFINITION.name, "version": DEFINITION.version}}, True),
    ({"response_id": RESPONSE_ID}, True),
    ({"agent_reference": {"type": "agent_reference", "name": DEFINITION.name}}, True),
    ({"agent_reference": {"type": "agent_reference", "name": DEFINITION.name,
                          "version": DEFINITION.version}}, True),
    ({"response_id": "another-response"}, False),
    ({"agent_reference": {"type": "agent_reference", "name": DEFINITION.name, "version": "other"}}, False),
    ({"agent_reference": {"type": "agent_reference", "name": "another-agent"}}, False),
    ({"agent_reference": {"type": "agent_reference"}}, False),
    ({"agent_reference": {"name": DEFINITION.name}}, False),
])
async def test_sdk_optional_message_identity(original_text, item_metadata, accepted):
    catalog = dict(build_agent_catalog())
    catalog[AgentKey.ALERT_TRIAGE] = replace(catalog[AgentKey.ALERT_TRIAGE],
                                              name=DEFINITION.name, version=DEFINITION.version)
    client = FoundryAgents("https://example.invalid/api/projects/example",
                           credential=OfflineCredential(), allow_preview=True, catalog=catalog)

    def respond(request):
        assert request.method == "POST"
        assert request.headers["x-agent-version-override"] == DEFINITION.version
        message = dict(type="message", id="msg_fixture", status="completed", role="assistant",
                       content=[dict(type="output_text", text=original_text, annotations=[])], **item_metadata)
        return httpx.Response(200, json=dict(
            object="response", id=RESPONSE_ID, status="completed", model="fixture", created_at=1,
            agent_reference=dict(type="agent_reference", name=DEFINITION.name, version=DEFINITION.version),
            output=[message], usage=dict(input_tokens=1, output_tokens=1, total_tokens=2),
        ))

    def local_client():
        return httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False)

    with patch("agent_framework_foundry._agent.create_foundry_feature_usage_http_client", local_client):
        proposal, response = await client.run_alert_triage_with_response("Synthetic alert.")
    if accepted:
        audit = UncitedProcedureProposal.from_response(proposal, response, DEFINITION)
        assert (audit.agent, audit.version, audit.response_id) == (DEFINITION.name, DEFINITION.version, RESPONSE_ID)
        assert audit.original_text == original_text
    else:
        with pytest.raises(ValueError, match="Original Triage message differs"):
            UncitedProcedureProposal.from_response(proposal, response, DEFINITION)
