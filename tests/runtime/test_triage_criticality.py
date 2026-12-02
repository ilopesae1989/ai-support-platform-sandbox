"""Corporate criticality needs its own cited rule on every first-triage route."""
from hashlib import sha256
import json

import pytest
from pydantic import ValidationError

from src.workflows.incident_resolution.triage_evidence import TriageEvidencePolicy, verify_preparation
from tests.runtime.test_triage_evidence import example


@pytest.fixture
def scenario():
    msg, policy, step, call, response = example()
    msg.triage.corporate_criticality = "high"
    msg.triage.criticality_source = "corporate_matrix"
    url = "https://example.invalid/matrix"
    text = "For this alert, corporate criticality is high."
    matrix = {
        "id": "item-2", "url": url,
        "content": json.dumps({"uid": "passage-2", "blob_url": url, "snippet": text}),
    }
    call.output = json.dumps({"documents": [step, matrix]})
    rule = {
        "source": msg.alert.source, "incident_origin": msg.alert.incident_origin,
        "event_name": msg.alert.name, "event_description": msg.alert.description,
        "source_severity": msg.alert.source_severity, "environment": msg.alert.environment,
        "criticality_source": "corporate_matrix", "corporate_criticality": "high",
        "document_url": url, "snippet_sha256": sha256(text.encode()).hexdigest(),
    }
    return msg, policy, response, call, step, matrix, rule


def with_rules(policy, *rules):
    return TriageEvidencePolicy.model_validate(policy.model_dump() | {"reviewed_criticalities": rules})


@pytest.mark.parametrize("route", ["procedure_execution", "knowledge_review", "manual_analysis", "human_escalation"])
def test_missing_criticality_rule_clears_both_fields_on_every_route(scenario, route):
    msg, policy, response, *_ = scenario
    msg.triage.recommended_next_step = route
    msg.triage.execution_eligible = route == "procedure_execution"
    msg.triage.escalation.required = route == "human_escalation"
    result, _ = verify_preparation(msg.triage, response, msg.alert, policy)
    assert (result.corporate_criticality, result.criticality_source) == ("unknown", "unknown")
    assert result.recommended_next_step == route
    assert msg.triage.corporate_criticality == "high"


@pytest.mark.parametrize("source", ["corporate_matrix", "escalation_matrix", "procedure"])
def test_cited_reviewed_level_is_independent_of_preparation(scenario, source):
    msg, policy, response, _, _, _, rule = scenario
    rule["criticality_source"] = msg.triage.criticality_source = source
    if source == "procedure":
        rule.update(procedure_id=msg.triage.procedure.id, procedure_version=msg.triage.procedure.version)
    msg.triage.source_documents = ["passage-2"]  # Only the impact statement, not the operational step.
    result, audit = verify_preparation(msg.triage, response, msg.alert, with_rules(policy, rule))
    assert (result.corporate_criticality, result.criticality_source) == ("high", source)
    assert audit.reason == "unsupported_event_or_step"
    assert result.recommended_next_step == "knowledge_review"


@pytest.mark.parametrize("case", ["uncited", "ambiguous_id", "different_url", "different_text", "different_event",
                                  "different_level", "different_source", "different_severity", "different_environment",
                                  "different_procedure", "different_version", "other_call", "conflict"])
def test_inapplicable_or_ambiguous_evidence_cannot_confirm_criticality(scenario, case):
    msg, policy, response, call, step, matrix, rule = scenario
    msg.triage.source_documents = ["passage-1", "passage-2"]
    rules = [rule]
    if case == "uncited":
        msg.triage.source_documents.remove("passage-2")
    elif case == "ambiguous_id":
        call.output = json.dumps({"documents": [step, matrix, matrix]})
    elif case == "different_url":
        rule["document_url"] += "/other"
    elif case == "different_text":
        rule["snippet_sha256"] = sha256(b"Other text").hexdigest()
    elif case == "different_event":
        rule["event_description"] += " (different event)"
    elif case == "different_level":
        rule["corporate_criticality"] = "low"
    elif case == "different_source":
        rule["criticality_source"] = "escalation_matrix"
    elif case == "different_severity":
        rule["source_severity"] = "Sev4"
    elif case == "different_environment":
        rule["environment"] = "another-installation-environment"
    elif case in ("different_procedure", "different_version"):
        rule.update(criticality_source="procedure", procedure_id=msg.triage.procedure.id,
                    procedure_version=msg.triage.procedure.version)
        msg.triage.criticality_source = "procedure"
        rule["procedure_id" if case == "different_procedure" else "procedure_version"] = "different"
    elif case == "other_call":
        response.response_id = "another-response"
    elif case == "conflict":
        rules.append(rule | {"corporate_criticality": "low"})
    result, _ = verify_preparation(msg.triage, response, msg.alert, with_rules(policy, *rules))
    assert (result.corporate_criticality, result.criticality_source) == ("unknown", "unknown")


def test_unknown_level_never_claims_a_verified_source(scenario):
    msg, policy, response, _, _, _, rule = scenario
    msg.triage.corporate_criticality = "unknown"
    msg.triage.source_documents = ["passage-2"]
    result, _ = verify_preparation(msg.triage, response, msg.alert, with_rules(policy, rule))
    assert (result.corporate_criticality, result.criticality_source) == ("unknown", "unknown")


@pytest.mark.parametrize("changes", [{"criticality_source": "procedure"},
                                     {"procedure_id": "unscoped-on-matrix"},
                                     {"criticality_source": "unknown"}, {"corporate_criticality": "unknown"}])
def test_invalid_criticality_rule_rejected_on_load(scenario, changes):
    _, policy, _, _, _, _, rule = scenario
    with pytest.raises(ValidationError):
        with_rules(policy, rule | changes)


def test_conflicting_returned_rule_cannot_be_hidden_by_omitting_its_citation(scenario):
    msg, policy, response, call, step, matrix, rule = scenario
    low_text = "For this alert, corporate criticality is low."
    low_url = "https://example.invalid/another-matrix"
    low = {"id": "item-3", "url": low_url,
           "content": json.dumps({"uid": "passage-3", "blob_url": low_url, "snippet": low_text})}
    low_rule = rule | {"corporate_criticality": "low", "document_url": low_url,
                       "snippet_sha256": sha256(low_text.encode()).hexdigest()}
    call.output = json.dumps({"documents": [step, matrix, low]})
    msg.triage.source_documents = ["passage-1", "passage-2"]
    result, audit = verify_preparation(msg.triage, response, msg.alert, with_rules(policy, rule, low_rule))
    assert (result.corporate_criticality, result.criticality_source) == ("unknown", "unknown")
    assert audit.reason == "supported"
