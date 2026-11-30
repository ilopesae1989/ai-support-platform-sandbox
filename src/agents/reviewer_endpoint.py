"""Invoke a versioned reviewer on its dedicated Foundry Responses endpoint."""
from dataclasses import dataclass

from azure.ai.projects.aio import AIProjectClient
from openai import DefaultAsyncHttpxClient


@dataclass(frozen=True)
class ReviewerEndpointRunner:
    project_endpoint: str
    credential: object
    agent_name: str
    agent_version: str

    async def run(self, text: str):
        async with (
            AIProjectClient(endpoint=self.project_endpoint, credential=self.credential) as project,
            DefaultAsyncHttpxClient(follow_redirects=False) as http_client,
            project.get_openai_client(
                agent_name=self.agent_name, http_client=http_client, max_retries=0
            ) as client,
        ):
            response = await client.responses.create(
                input=[{"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}],
                store=False,
                max_output_tokens=3072,
                extra_headers={"x-agent-version-override": self.agent_version},
            )

        reference = (response.model_extra or {}).get("agent_reference")
        if not isinstance(reference, dict) or (
            reference.get("name"), reference.get("version"), reference.get("type")
        ) != (self.agent_name, self.agent_version, "agent_reference"):
            raise ValueError("Foundry returned an unconfirmed reviewer version.")
        usage = response.usage
        if usage is None or not 0 < usage.input_tokens <= 6000 or not 0 <= usage.output_tokens <= 3072:
            raise ValueError("Reviewer token usage is missing or exceeds the configured limits.")
        if response.status != "completed" or any(item.type not in ("message", "reasoning") for item in response.output):
            raise ValueError("Incomplete or unexpected reviewer output.")
        messages = [item for item in response.output if item.type == "message"]
        if (len(messages) != 1 or messages[0].role != "assistant" or messages[0].status != "completed"
                or len(messages[0].content) != 1 or messages[0].content[0].type != "output_text"):
            raise ValueError("Expected a single reviewer text result.")
        return messages[0].content[0]
