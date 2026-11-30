"""Exercise the review runner returned by the production factory through the real SDK."""
import json
import time

import httpx
import pytest
from azure.core.credentials import AccessTokenInfo
from azure.identity import ManagedIdentityCredential

from src.agents.production_communication_runner import build_foundry_production_review_runner
from src.agents.production_settings import FoundryProductionSettings
from src.communication.contracts import CommunicationRequest, CommunicationResult
from src.review.agent_adapter import ReviewAgentAdapterError
from src.review.contracts import REQUIRED_REVIEW_CRITERIA
from src.review.policy import build_review_request, review_request_sha256

ENDPOINT = "https://reviewer-test.invalid/api/projects/synthetic"


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["ok", "older_version", "missing_version", "excess_input", "forbidden", "transient", "redirect_307", "redirect_308"])
async def test_review_endpoint(monkeypatch, scenario):
    monkeypatch.setenv("FOUNDRY_AGENT_REVIEWER_VERSION", "4")
    request = build_review_request(
        review_id="transport-test",
        context=CommunicationRequest(event_type="operation_rejected", alert_id="TEST-1",
            technical_domain="azure", corporate_criticality="unknown", affected_resource="route",
            technical_summary="No approval recorded.", status_summary="Request rejected.", escalation_required=False,
            procedure_id=None, procedure_name=None, escalation_team=None),
        candidate=CommunicationResult(headline="Rejected", summary="Request rejected.", details=["Approval denied."]),
    )
    envelope = {"request": request.model_dump(mode="json"), "request_sha256": review_request_sha256(request)}
    output = {"review_id": request.review_id, "request_sha256": envelope["request_sha256"],
              "criteria_version": request.criteria_version, "findings": [
                  {"criterion": criterion, "outcome": "pass", "reason": "Supported by the summary.",
                   "evidence_refs": ["/candidate/summary"]} for criterion in REQUIRED_REVIEW_CRITERIA]}
    sent = []
    async def respond(transport, req):
        sent.append(req)
        if scenario in {"redirect_307", "redirect_308"}:
            assert len(sent) == 1, "Reviewer must contact its endpoint only once"
            status = 307 if scenario == "redirect_307" else 308
            return httpx.Response(status, headers={"Location": "./responses"}, content=b"")
        if scenario in {"forbidden", "transient"}:
            return httpx.Response(403 if scenario == "forbidden" else 503, json={"error": {"code": "fixture"}})
        result = {"id":"resp_test", "object":"response", "status":"completed", "created_at":1, "model":"test",
                  "agent_reference":{"type":"agent_reference", "name":"agent-reviewer-sbx", "version":"4"},
                  "usage":{"input_tokens":3102, "output_tokens":601, "total_tokens":3703},
                  "output":[{"id":"msg_test","type":"message","role":"assistant","status":"completed",
                             "content":[{"type":"output_text","text":json.dumps(output),"annotations":[]}]}]}
        if scenario == "older_version":
            result["agent_reference"]["version"] = "3"
        if scenario == "missing_version":
            del result["agent_reference"]
        if scenario == "excess_input":
            result["usage"]["input_tokens"] = 6001
        return httpx.Response(200, json=result)
    def token(self, *scopes, **kwargs):
        assert scopes == ("https://ai.azure.com/.default",)
        return AccessTokenInfo("offline", int(time.time()) + 3600)

    monkeypatch.setattr(ManagedIdentityCredential, "get_token_info", token)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    run_review = build_foundry_production_review_runner(FoundryProductionSettings(
        project_endpoint=ENDPOINT, managed_identity_client_id="11111111-1111-4111-8111-111111111111"))
    if scenario == "ok":
        result = await run_review(request)
        assert result.request_sha256 == envelope["request_sha256"] and len(result.findings) == 7
    else:
        with pytest.raises(ReviewAgentAdapterError, match="runner_failed"):
            await run_review(request)

    call, = sent
    assert call.method == "POST"
    assert str(call.url) == ENDPOINT + "/agents/agent-reviewer-sbx/endpoint/protocols/openai/responses?api-version=v1"
    assert call.headers["x-agent-version-override"] == "4" and call.headers["authorization"] == "Bearer offline"
    assert json.loads(call.content) == {
        "input":[{"role":"user","type":"message","content":[{"type":"input_text","text":
            json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False)}]}],
        "store":False, "max_output_tokens":3072,
    }
