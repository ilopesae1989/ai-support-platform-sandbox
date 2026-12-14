"""Initial triage with an uncited procedure claim. Only agent responses are simulated."""
from copy import deepcopy
from functools import partial
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agent_framework import InMemoryCheckpointStorage
import pytest

from src.agents.catalog import AgentKey, FoundryAgentDefinition
from src.agents.contracts import AlertTriageResult
from src.agents.foundry_agents import FoundryAgents
from src.runtime.incident_first_start import run_first_triage, validate_outcome
from src.workflows.incident_resolution.initial_triage import build_initial_triage_workflow
from src.workflows.incident_resolution.uncited_proposal import UncitedProcedureProposal, is_uncited_proposal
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


def response_for(text):
    ref = dict(type="agent_reference", name=DEFINITION.name, version=DEFINITION.version)
    rid = RESPONSE_ID
    block = SimpleNamespace(type="output_text", text=text, annotations=[])
    message = SimpleNamespace(type="message", role="assistant", status="completed", response_id=rid,
                              agent_reference=ref.copy(), content=[block])
    native = SimpleNamespace(id=rid, status="completed", error=None, agent_reference=ref, output=[message])
    return SimpleNamespace(text=text, response_id=rid, raw_representation=SimpleNamespace(raw_representation=native))


def workflow(case, text, policy):
    sample = create_context(procedure_match="none", execution_eligible=False,
                            recommended_next_step="manual_analysis", procedure_found=False)
    alert_id = case.alert.alert_id
    agents = SimpleNamespace(deployment_fingerprint=case.scope.foundry_sha256,
        run_classification=AsyncMock(return_value=sample.classification.model_copy(update={"alert_id": alert_id})),
        run_knowledge_with_response=AsyncMock(return_value=(sample.knowledge.model_copy(update={"alert_id": alert_id}), None)),
        run_alert_triage_with_response=AsyncMock(return_value=FoundryAgents.parse_triage_response(DEFINITION, response_for(text))))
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
