"""Use the pinned Foundry SDK, a synthetic HTTP backend and independent SQL transactions."""
import asyncio
from hashlib import sha256
import json
from types import SimpleNamespace

from azure.core.credentials import AccessToken
import httpx
import pytest

from src.agents.knowledge_recovery import RecoveryReconciliationRequired, ReservedKnowledgeAgent
from tests.runtime.test_incident_first_start import case, execute
from tests.runtime.test_knowledge_recovery_store import recovery
from src.persistence.checkpoint_codec import WorkflowCheckpointCodec
from src.alert_worker import first_start_checkpoint_types
from src.workflows.incident_resolution.executors.knowledge import KnowledgeExecutor


class Credential:
    async def __aenter__(self): return self
    async def __aexit__(self, *exc): await self.close()
    async def get_token(self, *args, **kwargs):
        return AccessToken("fixture", 2100000000)
    async def close(self):
        pass


def document(mode):
    reference = {"type":"agent_reference", "name":"agent-knowledge", "version":"9" if mode == "version" else "3"}
    text = "malformed" if mode == "json" else json.dumps({"knowledge_found":False, "confidence":0})
    msg = {"type":"message", "id":"msg_test", "role":"assistant", "status":"completed",
           "content":[{"type":"output_text","text":text,"annotations":[]}]}
    usage = {"input_tokens":6001 if mode == "budget" else 140, "output_tokens":20, "total_tokens":160}
    entries=[msg]
    if mode == "tool":
        entries.insert(0, {"type":"mcp_call","server_label":"foreign","name":"wrong"})
    return {"object":"response", "id":"resp_test", "created_at":1700000000, "status":"completed",
            "model":"fixture","output":entries,"usage":None if mode == "missing" else usage,"agent_reference":reference}


@pytest.mark.parametrize("mode", ["ok", "400", "429", "timeout", "budget", "missing", "tool", "version", "json", "lost", "journal"])
def test_claim_wire_and_durable_events(case, recovery, mode):
    origin, make = recovery
    store = make(lost=mode == "lost")
    policy=SimpleNamespace(agent="agent-knowledge",version="3",server_label="documents",tool_name="lookup")
    deployment=SimpleNamespace(project_endpoint="https://test.services.ai.azure.com/api/projects/test",
                               catalog={"knowledge":SimpleNamespace(name=policy.agent,version=policy.version)},
                               fingerprint=case.scope.foundry_sha256)
    raw, = execute(case,"SELECT payload_json FROM workflow_checkpoints")[0]
    cp = WorkflowCheckpointCodec(allowed_types=frozenset(first_start_checkpoint_types())).decode(raw)
    prompt = KnowledgeExecutor._build_prompt(next(iter(cp.messages.values()))[0].data)
    wire=[]
    def answer(request):
        wire.append(request)
        assert request.url.path.endswith("/agents/agent-knowledge/endpoint/protocols/openai/responses")
        body=json.loads(request.content)
        assert body["max_tool_calls"] == 1 and body["max_output_tokens"] == 1536 and body["parallel_tool_calls"] is False
        assert request.headers["x-agent-version-override"] == "3"
        assert sha256(body["input"][0]["content"][0]["text"].encode()).hexdigest() == origin.prompt_sha256
        if mode in ("400","429"):
            code = "tool_user_error" if mode == "400" else "rate_limit_exceeded"
            return httpx.Response(int(mode),json={"error":{"code":code,"message":"private"}})
        if mode == "timeout":
            raise httpx.ReadTimeout("private")
        return httpx.Response(200,json=document(mode))
    runner=ReservedKnowledgeAgent(store=store,origin=origin,execution_id=case.eid,deployment=deployment,policy=policy,
                                  credential_factory=Credential,transport_factory=lambda:httpx.MockTransport(answer))
    with pytest.raises(ValueError):
        asyncio.run(runner.run_knowledge_with_response(prompt+"changed"))
    assert not execute(case,"SELECT * FROM e3_knowledge_recoveries")
    if mode == "journal":
        execute(case,"CREATE TRIGGER reject_send BEFORE INSERT ON e3_foundry_request_events WHEN NEW.phase='envio_reservado' BEGIN SELECT RAISE(ABORT,'journal down'); END")
    if mode == "ok":
        result, response=asyncio.run(runner.run_knowledge_with_response(prompt))
        assert not result.knowledge_found and response.response_id == response.raw_representation.raw_representation.id == "resp_test"
    else:
        with pytest.raises(Exception):
            asyncio.run(runner.run_knowledge_with_response(prompt))
    assert len(wire) == (0 if mode in ("lost","journal") else 1)
    attempt, client = execute(case,"SELECT recovery_attempt_id,client_request_id FROM e3_knowledge_recoveries")[0]
    if wire:
        assert wire[0].headers["x-ms-client-request-id"] == client
    items=execute(case,"SELECT phase,client_request_id,http_status,service_code,input_tokens,output_tokens,consumer_state "
                       "FROM e3_foundry_request_events WHERE attempt_id=? ORDER BY rowid",(attempt,))
    assert all(row[1] == client for row in items)
    if mode == "ok":
        assert [x[0] for x in items] == ["entrada_agente","envio_reservado","cabeceras","respuesta","salida_agente"]
        assert items[3][4:] == (140,20,"mcp_calls_0") and items[4][-1] == "validado_por_consumidor"
    if mode in ("400","429"):
        assert items[2][2] == int(mode) and items[3][3:] == ("tool_user_error" if mode == "400" else "rate_limit_exceeded", None,None,None)
        assert items[4][-1] == "FOUNDRY_HTTP_"+mode
    if mode in ("missing","budget","tool","version","json","timeout"):
        assert items[-1][-1] != "validado_por_consumidor"
    runner.store = make()
    count=len(wire)
    with pytest.raises(RecoveryReconciliationRequired):
        asyncio.run(runner.run_knowledge_with_response(prompt))
    assert len(wire)==count and execute(case,"SELECT COUNT(*) FROM e3_foundry_request_events WHERE attempt_id=?",(attempt,))==[(len(items),)]
