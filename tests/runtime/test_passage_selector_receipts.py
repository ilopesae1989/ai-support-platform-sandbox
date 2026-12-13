"""Use the real sync Foundry SDK, an offline HTTP transport and the disk-backed review store."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
import json
import socket
import sqlite3

from azure.core.credentials import AccessToken
import httpx
import openai
import pytest

from src.agents import passage_selector as selector
from tests.runtime.test_passage_review_store import sample, sqlite_schema
from tests.runtime.test_triage_evidence import passage_review


class Credential:
    def get_token(self, *args, **kwargs):
        return AccessToken("fixture", 4000000000)


@pytest.fixture
def case(sample, passage_review, tmp_path, monkeypatch):
    def offline(*args):
        raise AssertionError("Unexpected network access")
    monkeypatch.setattr(socket.socket, "connect", offline)
    path = tmp_path / "review.db"
    with sqlite3.connect(path) as db:
        db.executescript(sqlite_schema("e3_passage_selector_receipts_v1.sql"))
    sample.store()._deployment.project_endpoint = "https://fixture.services.ai.azure.com/api/projects/example"
    plan = sample.store().read(*sample.params).plan
    alert = passage_review[1]["admitted"].alert
    body = selector.request_body(plan, alert)
    binding = selector.SelectorBinding(plan.request_id, plan.fingerprint, selector.digest(body), "a"*64, "18")
    reference = {"type": "agent_reference", "name": "triage", "version": "18"}
    rid = "resp_selector_example"
    reply = {"id": rid, "object": "response", "created_at": 1, "model": "fixture",
             "status": "completed", "error": None, "metadata": binding.metadata(), "agent_reference": reference,
             "output": [{"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
                         "content": [{"type": "output_text", "text": '{"pasaje":"ninguno"}', "annotations": []}]}],
             "usage": {"input_tokens": 103, "output_tokens": 13, "total_tokens": 116}}
    calls = []
    def handler(req):
        calls.append(req.method)
        assert req.headers["x-agent-version-override"] == binding.version
        if req.method == "POST":
            assert req.headers["x-ms-client-request-id"] == plan.request_id
            assert json.loads(req.content) == dict(body, metadata=binding.metadata(), store=True)
            assert set(body) == {"input", "tool_choice", "max_output_tokens"}
            assert body["tool_choice"] == "none" and body["max_output_tokens"] == 512
        return httpx.Response(200, json=reply, headers={"x-request-id":"b"*32, "authorization":"never-persist"})
    def run(fn=handler, pin=binding):
        return sample.store().select_passage(*sample.params, binding=pin, credential=Credential(),
                                              transport_factory=lambda: httpx.MockTransport(fn))
    def events():
        return {key: json.loads(raw) for key, raw in sample.query("SELECT event,payload_json FROM e3_passage_selector_receipts")}
    return sample, binding, reply, calls, handler, run, events


@pytest.mark.parametrize("pick", [True, False])
def test_success_and_redelivery(case, pick):
    sample, binding, reply, calls, _, run, events = case
    if pick:
        reply["output"][0]["content"][0]["text"] = json.dumps({"pasaje": binding.map_sha256[:16]+"-1"})
    state = run()
    assert state.state == "recorded" and state.card["review_only"] is True and bool(state.card["match"]) == pick
    assert run() == state and calls == ["POST","GET"]
    facts = events()
    assert set(facts) == {"dispatch","headers","body"}
    assert facts["headers"]["x-request-id"] == "b"*32 and facts["body"]["input_tokens"] == 103
    assert "error_diagnostic" not in facts["body"]
    assert facts["body"]["output_tokens"] == 13 and facts["body"]["mcp_calls"] == 0
    assert all(v not in json.dumps(facts) for v in ("never-persist", '{"pasaje"', '"opciones"', 'msg_1'))
    assert sample.query("SELECT outcome_json FROM incident_workflow_starts WHERE execution_id='wf-1'") == [(sample.outcome,)]


@pytest.mark.parametrize("defect", ["wrong_selection","wrong_metadata","tool","wrong_version","wrong_source_id"])
def test_surviving_receipt_is_not_a_card(case, defect):
    sample, binding, reply, calls, handler, run, events = case
    if defect == "wrong_selection": reply["output"][0]["content"][0]["text"] = '{"pasaje":"unlisted"}'
    if defect == "wrong_metadata": reply["metadata"]["request_id"]="not-ours"
    if defect == "tool": reply["output"]=[{"type":"mcp_call","id":"tool1"}]
    if defect == "wrong_version": reply["agent_reference"]["version"]="9"
    if defect == "wrong_source_id": reply["id"]=sample.params[1].response_id
    with pytest.raises(ValueError): run()
    assert "body" in events() and events()["body"]["http_status"]==200 and calls == ["POST"]
    assert sample.store().read(*sample.params).state=="unconfirmed"
    try: run()
    except ValueError: pass
    assert calls.count("POST")==1 and sample.store().read(*sample.params).state=="unconfirmed"


@pytest.mark.parametrize("status", [400,429,503])
def test_service_error(case,status):
    sample, _, _, _, _, run, events = case
    calls=[]
    def handler(req):
        calls.append(req.method)
        return httpx.Response(status, json={"error":{"code":"invalid_request_error","message":"secret"}})
    with pytest.raises(openai.APIStatusError): run(handler)
    assert run(handler).state == "unconfirmed" and calls == ["POST"]
    assert events()["headers"]["http_status"] == status
    assert events()["body"]["service_code"] == "invalid_request_error" and events()["body"]["input_tokens"] is None
    assert "secret" not in json.dumps(events())


def test_no_headers(case):
    _, _, _, _, _, run, events = case
    calls=[]
    def handler(req):
        calls.append(req.method)
        raise httpx.ReadTimeout("fixture",request=req)
    with pytest.raises(openai.APIConnectionError): run(handler)
    assert events()["interrupted"]["at"] == "before_headers" and "body" not in events()
    assert run(handler).state == "unconfirmed" and calls == ["POST"]


def test_headers_but_incomplete_body(case):
    _, _, _, _, _, run, events = case
    class Broken(httpx.SyncByteStream):
        def __iter__(self):
            yield b"{"
            raise httpx.ReadError("fixture")
    with pytest.raises(openai.APIConnectionError):run(lambda req:httpx.Response(200,stream=Broken()))
    assert set(events())=={"dispatch","headers","interrupted"} and events()["interrupted"]["at"]=="body"


def test_recover_after_failure_before_get(case):
    sample, _, _, calls, handler, run, events = case
    def interrupt(req):
        if req.method=="GET":
            raise httpx.ConnectError("fixture")
        return handler(req)
    with pytest.raises(openai.APIConnectionError):run(interrupt)
    assert set(events())=={"dispatch","headers","body"} and sample.store().read(*sample.params).state=="unconfirmed"
    assert run().state=="recorded" and calls == ["POST","GET"]


def test_legacy_and_conflict(case):
    sample, binding, _, calls, _, run, events = case
    with pytest.raises(ValueError): run(pin=replace(binding, input_sha256="b"*64))
    assert sample.store().read(*sample.params).state=="available"
    sample.store().reserve(*sample.params)
    assert run().state=="unconfirmed" and not events() and not calls


@pytest.mark.parametrize("history", ["fresh", "rejected", "awaiting_get", "recorded"])
def test_reading_pre_change_selector_tasks(case, passage_review, monkeypatch, history):
    sample, binding, reply, _, _, run, events = case
    store = sample.store()
    plan = store.read(*sample.params).plan
    body = selector.request_body(plan, passage_review[1]["admitted"].alert)
    schema = {"type": "object", "properties": {"pasaje": {"type": "string", "enum": [*plan.choices(), "ninguno"]}},
              "required": ["pasaje"], "additionalProperties": False}
    old_body = dict(body, text={"format": {"type": "json_schema", "name": "seleccion_pasaje",
                                          "strict": True, "schema": schema}})
    old_binding = replace(binding, input_sha256=selector.digest(old_body))
    reply["metadata"] = old_binding.metadata()
    calls = []

    def transport(req):
        calls.append(req.method)
        if req.method == "POST":
            assert json.loads(req.content) == dict(old_body, metadata=old_binding.metadata(), store=True)
            if history == "rejected":
                return httpx.Response(400, json={"error": {"code": "invalid_payload", "param": "text"}})
        elif history == "awaiting_get" and len(calls) == 2:
            raise httpx.ConnectError("lost GET")
        return httpx.Response(200, json=reply)

    if history == "fresh":
        with pytest.raises(ValueError, match="input differs"):
            run(transport, old_binding)
        assert not calls and not events()
        assert store.inspect_selection(*sample.params)["request"]["input_sha256"] == binding.input_sha256
        return

    with monkeypatch.context() as old:
        old.setattr(selector, "request_body", lambda plan, alert: old_body)
        if history == "recorded":
            assert run(transport, old_binding).state == "recorded"
        else:
            with pytest.raises(openai.APIError):
                run(transport, old_binding)
    assert store.inspect_selection(*sample.params)["request"]["input_sha256"] == old_binding.input_sha256
    before = len(calls)
    with pytest.raises(ValueError, match="original reservation"):
        run(transport, binding)
    result = run(transport, old_binding)
    assert calls[before:] == (["GET"] if history == "awaiting_get" else [])
    assert result.state == ("unconfirmed" if history == "rejected" else "recorded")
    assert run(transport, old_binding) == result and calls.count("POST") == 1


def test_competing_consumers(case):
    _, _, _, calls, _, run, _ = case
    with ThreadPoolExecutor(2) as pool:
        states = list(pool.map(lambda _:run().state,range(2)))
    assert "recorded" in states and calls.count("POST")==1


def test_changed_get_never_promoted(case):
    sample, _, reply, calls, handler, run, _ = case
    def changed(req):
        if req.method=="GET":
            other=deepcopy(reply)
            other["output"][0]["content"][0]["text"] = '{"pasaje": "ninguno"}'
            return httpx.Response(200,json=other)
        return handler(req)
    with pytest.raises(ValueError):run(changed)
    assert calls==["POST"] and sample.store().read(*sample.params).state=="unconfirmed"


def test_unreadable_body_keeps_http_receipt(case):
    sample, _, _, _, _, run, events = case
    def handler(req):
        return httpx.Response(200, content=b"{", headers={"Content-Type":"application/json"})
    with pytest.raises((ValueError, openai.APIError)):run(handler)
    assert events()["headers"]["http_status"] == 200 and events()["body"]["format"] == "unreadable"
    assert run(handler).state=="unconfirmed" and sample.store().read(*sample.params).response_id is None


def test_missing_migration_rolls_back_reservation(case, tmp_path):
    sample, _, _, calls, _, run, _ = case
    with sqlite3.connect(tmp_path/"review.db") as db:
        db.execute("DROP TABLE e3_passage_selector_receipts")
    with pytest.raises(sqlite3.DatabaseError):run()
    assert not calls and sample.store().read(*sample.params).state=="available"


def test_lost_dispatch_commit_ack(case):
    sample, binding, _, calls, handler, run, events = case
    with pytest.raises(OSError, match="Lost commit ACK"):
        sample.store(True).select_passage(*sample.params, binding=binding, credential=Credential(),
                                         transport_factory=lambda:httpx.MockTransport(handler))
    assert set(events())=={"dispatch"} and run().state=="unconfirmed" and not calls


def test_body_committed_but_ack_lost(case, monkeypatch):
    sample, _, _, calls, handler, run, events = case
    from contextlib import contextmanager
    store = sample.store()
    original_factory = store._starts._transaction
    count = 0
    @contextmanager
    def lose_third_ack():
        nonlocal count
        count += 1
        with original_factory() as cur:
            yield cur
        if count == 3:
            raise OSError("Unobserved body commit")
    monkeypatch.setattr(store._starts, "_transaction", lose_third_ack)
    with pytest.raises(openai.APIConnectionError):
        store.select_passage(*sample.params, binding=case[1], credential=Credential(),
                             transport_factory=lambda:httpx.MockTransport(handler))
    assert calls == ["POST"] and set(events())=={"dispatch","headers","body"}
    assert run().state == "recorded" and calls == ["POST","GET"]


def test_different_deployment_binding_on_redelivery(case):
    _, binding, _, calls, _, run, _ = case
    run()
    with pytest.raises(ValueError,match="original reservation"):
        run(pin=replace(binding, definition_sha256="b"*64))
    assert calls == ["POST","GET"]


def test_incidental_get_metadata_can_differ(case):
    _, _, reply, calls, handler, run, _ = case
    def changed(req):
        if req.method=="GET":
            other=deepcopy(reply)
            other["output"][0]["id"]="a_different_message_id"
            return httpx.Response(200,json=other)
        return handler(req)
    assert run(changed).state=="recorded" and calls==["POST"]


@pytest.mark.parametrize("code,param", [
    ("unsupported_parameter", "text.format"),
    ("invalid_value", "tool_choice"),
    ("invalid_metadata", "metadata"),
])
def test_selector_rejection_is_distinguishable_without_replay(case, code, param, record_property):
    sample, binding, _, _, _, run, events = case
    calls = []

    def reject(request):
        calls.append(request.method)
        payload = json.loads(request.content)
        assert payload.pop("metadata") == binding.metadata() and payload.pop("store") is True
        assert selector.digest(payload) == binding.input_sha256
        assert "text" not in payload and payload["tool_choice"] == "none"
        return httpx.Response(400, json={"error": {
            "code": code, "type": "invalid_request_error", "param": param, "message": "private-message",
            "details": [{"value": "private-value"}]}}, headers={"authorization": "private-token"})

    with pytest.raises(openai.BadRequestError):
        run(reject)
    facts = events()
    assert set(facts) == {"dispatch", "headers", "body"} and calls == ["POST"]
    assert "private-" not in json.dumps(facts)
    body = facts["body"]
    assert body["service_code"] == "other" and body["has_error"] is True
    assert body["http_status"] == facts["headers"]["http_status"] == 400
    assert all(body[k] is None for k in ("response_id", "input_tokens", "output_tokens", "mcp_calls"))
    expected = {"schema_version": "selector-error-v1", "code": code, "type": "invalid_request_error",
                "param": param, "target": None, "inner": None, "request_id": None}
    assert body["error_diagnostic"] == expected
    again = run(reject)
    assert again.state == "unconfirmed" and again.card is None and again.response_id is None
    assert calls == ["POST"] and facts == events()
    assert sample.query("SELECT stage FROM e3_passage_review_events") == [(1,)]
    assert sample.query("SELECT outcome_json FROM incident_workflow_starts WHERE execution_id='wf-1'") == [(sample.outcome,)]
    legacy = {k: v for k, v in body.items() if k not in ("elapsed_ms", "error_diagnostic")}
    record_property("selector_rejection", json.dumps({
        "diagnostic": body["error_diagnostic"], "legacy_sha256": selector.digest(legacy),
        "status": body["http_status"], "posts": calls.count("POST"), "gets": calls.count("GET"),
        "redelivery_posts": calls.count("POST") - 1, "card": again.card, "state": again.state,
        "input_tokens": body["input_tokens"], "output_tokens": body["output_tokens"], "mcp": body["mcp_calls"],
        "header_ms": facts["headers"]["elapsed_ms"], "body_ms": body["elapsed_ms"]}))


@pytest.mark.parametrize("key", ["innererror", "inner_error"])
def test_selector_error_does_not_infer_param_from_target_or_message(key):
    service = {"code": "BadRequest", "target": "text.format.schema", "message": "tool_choice",
               "request_id": "ABCDEF0123456789ABCDEF0123456789",
               key: {"code": "InvalidArgument", "message": "metadata"}}
    body = selector.body_receipt(httpx.Response(400, json={"error": service}), {}, {})
    assert body["error_diagnostic"] == {
        "schema_version": "selector-error-v1", "code": "badrequest", "type": None,
        "param": None, "target": "text.format.schema", "inner": "invalidargument",
        "request_id": "abcdef01-2345-6789-abcd-ef0123456789"}


@pytest.mark.parametrize("value", ["new-secret", "too-long" * 10000, "text.format\n", "toοl_choice",
                                   {"code": "secret"}, ["input"], 42, False, "0" * 32],
                         ids=["unknown", "long", "newline", "lookalike", "object", "list", "int", "bool", "zero"])
def test_selector_error_only_persists_bounded_categories(value):
    service = dict.fromkeys(("code", "type", "param", "target", "request_id"), value)
    service["innererror"] = {"code": value}
    receipt = selector.body_receipt(httpx.Response(400, json={"error": service}), {}, {})
    assert receipt["error_diagnostic"] == {
        "schema_version": "selector-error-v1", "code": "other", "type": "other", "param": "other",
        "target": "other", "inner": "other", "request_id": None}


@pytest.mark.parametrize("service", [None, "secret", True, ["secret"]])
def test_selector_other_shapes_do_not_copy_unstructured_errors(service):
    receipt = selector.body_receipt(httpx.Response(400, json={"error": service}), {}, {})
    assert "error_diagnostic" not in receipt and "secret" not in json.dumps(receipt)
    assert receipt["has_error"] is (service is not None)


def test_selector_existing_rejection_never_backfilled_or_dispatched(case, monkeypatch):
    sample, _, _, calls, _, run, events = case
    original = selector.body_receipt

    def legacy(*args):
        receipt = original(*args)
        receipt.pop("error_diagnostic", None)
        return receipt

    with monkeypatch.context() as context:
        context.setattr(selector, "body_receipt", legacy)
        with pytest.raises(openai.BadRequestError):
            run(lambda req: httpx.Response(400, json={"error": {"code": "invalid_metadata"}}))
    before = events()
    assert before["body"]["service_code"] == "other" and "error_diagnostic" not in before["body"]
    assert run().state == "unconfirmed" and not calls and events() == before
    assert sample.query("SELECT stage FROM e3_passage_review_events") == [(1,)]


@pytest.mark.parametrize("error", [
    {"message": "Invalid parameter text.format", "innererror": "diagnostic text"},
    {"code": None, "param": "", "request_id": "not-a-uuid", "type": None, "inner_error": []},
])
def test_selector_unknown_cause_stays_unknown(error):
    receipt = selector.body_receipt(httpx.Response(400, json={"error": error}), {}, {})
    assert receipt["error_diagnostic"] == {
        "schema_version": "selector-error-v1", "code": None, "type": None, "param": None,
        "target": None, "inner": None, "request_id": None}
