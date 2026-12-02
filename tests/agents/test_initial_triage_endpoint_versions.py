from dataclasses import replace
import json
from time import time
from unittest.mock import patch

import httpx
import pytest
from azure.core.credentials import AccessToken

from src.agents.catalog import AgentKey, build_agent_catalog
from src.agents.foundry_agents import FoundryAgents


class OfflineCredential:
    async def get_token(self, *scopes, **kwargs):
        return AccessToken("fixture", int(time()) + 600)

    async def close(self):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize(("role", "version"), [
    (AgentKey.CLASSIFICATION, "1"),
    (AgentKey.KNOWLEDGE, "1"),
    (AgentKey.ALERT_TRIAGE, "11"),
    (AgentKey.ALERT_TRIAGE, "27"),
])
async def test_initial_triage_sends_catalog_version_to_dedicated_endpoint(role, version):
    catalog = dict(build_agent_catalog())
    catalog[role] = replace(catalog[role], version=version)
    client = FoundryAgents("https://example.invalid/api/projects/example",
                           credential=OfflineCredential(), allow_preview=True, catalog=catalog)
    definition = client.get_definition(role)
    captured = []

    def respond(request):
        captured.append(request)
        return httpx.Response(400, json={"error": {"message": "offline-fixture", "code": "fixture",
                                                   "type": "invalid_request_error"}})

    def transport():
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    with patch("agent_framework_foundry._agent.create_foundry_feature_usage_http_client", transport):
        with pytest.raises(Exception, match="offline-fixture"):
            await getattr(client, "run_" + role.value)("Synthetic transport fixture.")

    assert len(captured) == 1
    request = captured[0]
    assert request.method == "POST"
    assert request.url.path == f"/api/projects/example/agents/{definition.name}/endpoint/protocols/openai/responses"
    assert request.headers["x-agent-version-override"] == version
    assert "agent_reference" not in json.loads(request.content)
