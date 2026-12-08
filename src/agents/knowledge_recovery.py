"""Send Knowledge once under a committed reservation and retain its native SDK response."""
import asyncio
import json
from hashlib import sha256
import re
from uuid import UUID, uuid5

from agent_framework.foundry import FoundryAgent
from azure.ai.projects.aio import AIProjectClient
import httpx

from src.agents.catalog import AgentKey
from src.agents.contracts import KnowledgeResult
from src.agents.foundry_agents import FoundryAgents, InvalidTriageJson


class RecoveryReconciliationRequired(RuntimeError):
    """The reserved attempt may already have reached the service."""


class RecoveryRejected(ValueError):
    """A bounded reason suitable for the consumer event."""


def _identifier(value, pattern):
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


def _tokens(usage, key):
    value = usage.get(key)
    return value if type(value) is int and 0 <= value <= 2147483647 else None


class _ReservedTransport(httpx.AsyncBaseTransport):
    def __init__(self, inner, record, endpoint, definition, policy, client_id, message):
        self.inner = inner
        self.record = record
        self.url = f"{endpoint}/agents/{definition.name}/endpoint/protocols/openai/responses?api-version=v1"
        self.message = message
        self.policy = policy
        self.definition = definition
        self.client_id = client_id
        self.sent = False
        self.failure = None

    async def handle_async_request(self, request):
        if (self.sent or str(request.url) != self.url or request.method != "POST"
                or request.headers.get("x-ms-client-request-id") != self.client_id
                or request.headers.get("x-agent-version-override") != self.definition.version):
            raise RecoveryRejected("unexpected_request")
        # No await before claiming the one HTTP dispatch on this transport.
        self.sent = True
        content = [{"type": "input_text", "text": self.message}]
        expected = {"input": [{"type": "message", "role": "user", "content": content}], "model": "", "stream": False,
                    "max_output_tokens": 1536, "max_tool_calls": 1, "parallel_tool_calls": False}
        body = json.loads(await request.aread())
        if body != expected or type(body["max_tool_calls"]) is not int or body["stream"] is not False or body["parallel_tool_calls"] is not False:
            raise RecoveryRejected("unexpected_request_body")
        await self.record("envio_reservado")
        response = await self.inner.handle_async_request(request)
        try:
            headers = {}
            for header, field in (("x-request-id", "x_request_id"), ("apim-request-id", "apim_request_id"),
                                  ("x-ms-request-id", "x_ms_request_id")):
                headers[field] = _identifier(response.headers.get(header), r"(?:[a-fA-F0-9]{32}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})")
            await self.record("cabeceras", http_status=response.status_code, **headers)
            await response.aread()
            try:
                data = response.json() if len(response.content) <= 2_000_000 else None
            except (ValueError, RecursionError):
                data = None
            if type(data) is not dict:
                await self.record("respuesta", body_format="json_ilegible")
                raise RecoveryRejected("unreadable_response")
            usage = data.get("usage")
            usage = usage if isinstance(usage, dict) else {}
            inp, out = _tokens(usage, "input_tokens"), _tokens(usage, "output_tokens")
            output = data.get("output")
            valid_items = isinstance(output, list) and all(isinstance(item, dict) and isinstance(item.get("type"), str) for item in output)
            tools = [item for item in output if item["type"] == "mcp_call"] if valid_items else None
            rid = _identifier(data.get("id"), r"resp_[A-Za-z0-9_-]{1,140}")
            status = data.get("status")
            error = data.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            safe_codes = ("tool_user_error", "tool_server_error", "rate_limit_exceeded", "invalid_request_error", "server_error")
            reference = {"type":"agent_reference", "name":self.definition.name, "version":self.definition.version}
            match = data.get("agent_reference") == reference
            await self.record("respuesta", input_tokens=inp, output_tokens=out, response_id=rid,
                              response_status=status if status in ("completed", "failed", "incomplete", "cancelled") else None,
                              service_code=code if code in safe_codes else ("otro" if code else None),
                              body_format=("json_ref_coincide" if match else "json_ref_distinta") if response.status_code == 200 else "json_objeto",
                              consumer_state=f"mcp_calls_{len(tools)}" if tools is not None else None)
            if response.status_code != 200:
                raise RecoveryRejected(f"FOUNDRY_HTTP_{response.status_code}")
            if not (match and rid and status == "completed" and error is None):
                raise RecoveryRejected("unconfirmed_response")
            if inp is None or out is None or not 0 < inp <= 6000 or out > 1536:
                raise RecoveryRejected("usage_missing_or_over_budget")
            if (tools is None or len(tools) > 1 or any(item["type"] not in ("message", "reasoning", "mcp_call", "mcp_list_tools") for item in output)
                    or any((item.get("name"), item.get("server_label")) != (self.policy.tool_name, self.policy.server_label) for item in tools)):
                raise RecoveryRejected("unexpected_tool")
            return response
        except BaseException as exc:
            self.failure = str(exc) if isinstance(exc, RecoveryRejected) else "unconfirmed"
            await response.aclose()
            raise

    async def aclose(self):
        await self.inner.aclose()


class _ProjectForReservedRequest:
    """Supply the SDK's public project-client hook with a request-scoped HTTP client."""
    def __init__(self, project, http):
        self.project = project
        self.http = http

    def get_openai_client(self, **kwargs):
        return self.project.get_openai_client(**kwargs, http_client=self.http, max_retries=0)


class ReservedKnowledgeAgent:
    def __init__(self, *, store, origin, execution_id, deployment, policy, credential_factory, transport_factory=None):
        definition = deployment.catalog[AgentKey.KNOWLEDGE]
        if (definition.name, definition.version) != (policy.agent, policy.version):
            raise ValueError("Recovery policy differs from the selected Knowledge agent.")
        self.deployment_fingerprint = deployment.fingerprint
        if store.deployment_fingerprint != self.deployment_fingerprint:
            raise ValueError("Recovery store belongs to another deployment.")
        self.store, self.origin, self.execution_id = store, origin, execution_id
        self.endpoint, self.policy = deployment.project_endpoint, policy
        self.definition = definition
        self.credential_factory = credential_factory
        self.transport_factory = transport_factory

    async def run_knowledge_with_response(self, message):
        if sha256(message.encode("utf-8")).hexdigest() != self.origin.prompt_sha256:
            raise ValueError("Knowledge input differs from the classified checkpoint.")
        receipt = await asyncio.to_thread(self.store.reserve, self.execution_id, self.origin)
        if receipt.state != "reserved":
            raise RecoveryReconciliationRequired("Reconcile the recorded Knowledge attempt.")
        ids = (receipt.recovery_attempt_id, receipt.client_request_id)
        if len(set((*ids, self.origin.original_attempt_id))) != 3 or any(str(UUID(i)) != i for i in ids):
            raise ValueError("Invalid recovery request identity.")

        result, response = await self._request_for_role(message, receipt, self.definition, self.policy, receipt.client_request_id, AgentKey.KNOWLEDGE)
        self._validated_knowledge = receipt, response.response_id
        return result, response

    async def _request_for_role(self, message, receipt, definition, policy, client_id, role):
        async def record(phase, **fields):
            await asyncio.to_thread(self.store.record_event, self.execution_id, receipt, phase, role=role, **fields)

        await record("entrada_agente")
        inner = self.transport_factory() if self.transport_factory else httpx.AsyncHTTPTransport(retries=0, trust_env=False)
        wire = _ReservedTransport(inner, record, self.endpoint, definition, policy, client_id, message)
        try:
            async with (httpx.AsyncClient(transport=wire, follow_redirects=False, trust_env=False) as http,
                        self.credential_factory() as credential,
                        AIProjectClient(endpoint=self.endpoint, credential=credential, allow_preview=True) as project):
                agent = FoundryAgent(project_client=_ProjectForReservedRequest(project, http), agent_name=definition.name,
                                     agent_version=definition.version, allow_preview=True, timeout=120.0,
                                     default_headers={"x-ms-client-request-id": client_id,
                                                      "x-agent-version-override": definition.version},
                                     default_options={"extra_body":{"max_tool_calls":1, "parallel_tool_calls":False, "max_output_tokens":1536}})
                response = await agent.run(message)
                if role == AgentKey.ALERT_TRIAGE:
                    return FoundryAgents.parse_triage_response(definition, response)
                payload = FoundryAgents._parse_json(FoundryAgents._extract_json_text(response))
                result = KnowledgeResult.model_validate(payload)
        except InvalidTriageJson as exc:
            exc.response_id = response.response_id
            raise
        except BaseException:
            await record("salida_agente", consumer_state=wire.failure or "unconfirmed")
            raise
        await record("salida_agente", consumer_state="validado_por_consumidor")
        return result, response


class RecoveryGraphAgents(ReservedKnowledgeAgent):
    def __init__(self, *, deployment, evidence_policy, **kwargs):
        super().__init__(deployment=deployment, policy=evidence_policy.knowledge, **kwargs)
        self._triage = deployment.catalog[AgentKey.ALERT_TRIAGE]
        self._triage_policy = evidence_policy
        self._validated_knowledge = None
        self._terminal = None

    async def run_alert_triage_with_response(self, message):
        if self._validated_knowledge is None:
            raise RecoveryReconciliationRequired("Triage requires Knowledge from this invocation.")
        receipt, knowledge_id = self._validated_knowledge
        self._validated_knowledge = None
        client_id = str(uuid5(UUID(receipt.client_request_id), "alert_triage"))
        try:
            result, response = await self._request_for_role(
                message, receipt, self._triage, self._triage_policy, client_id, AgentKey.ALERT_TRIAGE)
        except InvalidTriageJson as exc:
            self._terminal = receipt, knowledge_id, exc.response_id, "invalid_json"
            raise
        self._terminal = receipt, knowledge_id, response.response_id, "validated"
        return result, response

    def finish(self, outcome):
        if self._terminal is None:
            raise RecoveryReconciliationRequired("The graph has no verified terminal response.")
        receipt, knowledge_id, triage_id, status = self._terminal
        return self.store.finish_recovery(self.execution_id, self.origin, receipt, knowledge_id, triage_id, status, outcome)
