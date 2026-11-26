"""The production factory enables preview globally. The Reviewer must still select its explicit version."""
import json
from types import SimpleNamespace

import httpx
import pytest
from agent_framework_foundry import _agent as sdk
from azure.ai.projects.aio import AIProjectClient

from src.agents.catalog import AgentKey, FoundryAgentDefinition
from src.agents.foundry_agents import FoundryAgents


@pytest.mark.asyncio
async def test_reviewer_sends_explicit_version_with_factory_preview(monkeypatch):
    name = "agent-reviewer-sbx"
    endpoint = "https://reviewer-test.invalid/api/projects/synthetic"
    observed = []

    def record(request):
        observed.append((request.method, str(request.url), json.loads(request.content)))
        return httpx.Response(200, json={
            "id": "resp_test", "object": "response", "status": "completed",
            "created_at": 1, "model": "test", "tools": [], "parallel_tool_calls": False,
            "tool_choice": "none", "output": [{"id": "msg_test", "type": "message",
                "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": "ok", "annotations": []}]}],
        })

    definition = FoundryAgentDefinition(AgentKey.REVIEWER, name, "4")
    async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as http:
        monkeypatch.setattr(sdk, "create_foundry_feature_usage_http_client", lambda: http)
        monkeypatch.setattr(AIProjectClient, "_get_openai_api_key", lambda self, kwargs: "offline")
        agents = FoundryAgents(project_endpoint=endpoint, credential=SimpleNamespace(),
                              catalog={AgentKey.REVIEWER: definition}, allow_preview=True)
        agent = agents._create_agent(agents.get_definition(AgentKey.REVIEWER))
        try:
            await agent.run("synthetic transport test")
        finally:
            await agent.client.close()

    (method, url, body), = observed
    assert method == "POST"
    assert url == endpoint + "/openai/v1/responses"
    assert body["agent_reference"] == {"type": "agent_reference", "name": name, "version": "4"}
