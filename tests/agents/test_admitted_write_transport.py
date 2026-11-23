"""The native approval POST for an admitted VM Start is sent once on HTTP 503."""
import json
from types import SimpleNamespace

import httpx
import pytest
from openai import InternalServerError

from agent_framework_foundry import _agent as foundry_sdk
from azure.ai.projects.aio import AIProjectClient
from src.agents.foundry_agents import FoundryAgents


@pytest.mark.asyncio
async def test_response_loss_does_not_retry_the_approval_post(monkeypatch):
    posts = []

    def handle(request):
        assert request.method == "POST" and request.url.host == "offline.invalid"
        body = json.loads(request.content)
        posts.append(body)
        if len(posts) == 1:
            return httpx.Response(200, json={
                "id": "resp_pause", "object": "response", "created_at": 1, "status": "completed",
                "model": "offline", "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
                "output": [{"id": "mcpr_one", "type": "mcp_approval_request", "server_label": "vm-write",
                            "name": "compute_vm_power-state", "arguments": '{"power-action":"start"}'}],
            })
        return httpx.Response(503, json={"error": {"message": "simulated unavailable"}})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False)
    monkeypatch.setattr(foundry_sdk, "create_foundry_feature_usage_http_client", lambda: http)
    monkeypatch.setattr(AIProjectClient, "_get_openai_api_key", lambda self, kwargs: "synthetic-offline")
    agents = FoundryAgents(project_endpoint="https://offline.invalid/api/projects/test",
                          credential=SimpleNamespace())
    invocation = None
    try:
        invocation = await agents.begin_azure_operations("synthetic", single_attempt=True)
        approval, = [content for message in invocation.response.messages for content in message.contents
                     if content.type == "function_approval_request"]
        with pytest.raises(Exception) as caught:
            await agents.continue_azure_operations(invocation=invocation, approval_request=approval, approved=True)
        error = caught.value
        while error.__cause__ is not None and not isinstance(error, InternalServerError):
            error = error.__cause__
        assert isinstance(error, InternalServerError) and error.status_code == 503
        assert len(posts) == 2
        assert posts[1]["previous_response_id"] == "resp_pause"
        assert posts[1]["input"] == [
            {"type": "mcp_approval_response", "approval_request_id": "mcpr_one", "approve": True}]
    finally:
        if invocation is not None:
            await invocation.agent.client.close()
        await http.aclose()
