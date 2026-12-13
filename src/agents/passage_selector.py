"""One review-only selection, scoped to a verified installation profile and map."""
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from time import monotonic
from uuid import UUID

import httpx
from azure.ai.projects import AIProjectClient


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def digest(obj):
    return sha256(canonical(obj).encode()).hexdigest()


@dataclass(frozen=True)
class SelectorBinding:
    request_id: str
    map_sha256: str
    input_sha256: str
    definition_sha256: str
    version: str

    def metadata(self):
        return {"request_id": self.request_id, "map_sha256": self.map_sha256,
                "input_sha256": self.input_sha256, "definition_sha256": self.definition_sha256}

    def verify_scope(self, plan):
        if (self.request_id != plan.request_id or self.map_sha256 != plan.fingerprint
                or not re.fullmatch(r"[a-f0-9]{64}", self.definition_sha256)
                or not re.fullmatch(r"[1-9][0-9]{0,15}", self.version)):
            raise ValueError("Selector binding differs from the admitted request.")

    def body(self, plan, alert):
        self.verify_scope(plan)
        body = request_body(plan, alert)
        if digest(body) != self.input_sha256:
            raise ValueError("Selector input differs from its manifest.")
        return body


def request_body(plan, alert):
    return {"input": canonical({"alerta": {"nombre": alert.name, "descripcion": alert.description},
                                "opciones": plan.choices()}),
            "max_output_tokens": 512, "tool_choice": "none"}


def verify_recorded_input(plan, alert, fingerprint):
    """Reconstruct either wire contract when reading an existing reservation."""
    body = request_body(plan, alert)
    if digest(body) == fingerprint:
        return
    schema = {"type": "object", "properties": {"pasaje": {"type": "string", "enum": [*plan.choices(), "ninguno"]}},
              "required": ["pasaje"], "additionalProperties": False}
    body["text"] = {"format": {"type": "json_schema", "name": "seleccion_pasaje", "strict": True, "schema": schema}}
    if digest(body) != fingerprint:
        raise ValueError("Recorded selector input differs from its manifest.")


def _tokens(obj, key):
    value = obj.get(key)
    return value if type(value) is int and 0 <= value <= 2147483647 else None


def _id(value):
    return value if isinstance(value, str) and re.fullmatch(r"resp_[A-Za-z0-9_-]{1,120}", value) else None


def _request_identifier(value):
    if isinstance(value, str) and re.fullmatch(r"(?:[a-fA-F0-9]{32}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})", value):
        return value
    return None


def output_fingerprint(items, rid, reference):
    """Pin only the native fields used to decide a selection across POST and GET."""
    if not isinstance(items, list):
        return None
    projection = []
    for item in items:
        if not isinstance(item, dict):
            return None
        row = dict(type=item.get("type"), response_id=item.get("response_id", rid),
                   agent_reference=item.get("agent_reference", reference))
        if row["type"] == "message":
            blocks = item.get("content")
            if not isinstance(blocks, list) or not all(isinstance(b, dict) for b in blocks):
                return None
            row.update(status=item.get("status"), role=item.get("role"),
                       content=[(b.get("type"), b.get("text"), bool(b.get("annotations"))) for b in blocks])
        projection.append(row)
    try:
        return digest(projection)
    except (ValueError, RecursionError):
        return None


_ERROR_CODES = frozenset("""
invalid_request_error invalid_request invalid_payload invalid_value invalid_type invalid_parameter invalid_argument
unsupported_parameter unsupported_value invalid_json invalid_json_schema invalid_schema invalid_response_format
invalid_metadata missing_required_parameter missing_required_argument unknown_parameter unsupported_operation
model_not_found invalid_model model_error unsupported_model model_not_supported deploymentnotfound badrequest
bad_request badrequesterror invalidrequest invalidargument invalidparameter invalidrequesterror operationnotsupported
modelnotsupported content_filter content_policy_violation responsibleaipolicyviolation rate_limit_exceeded
tool_user_error tool_server_error server_error invalid_tool_choice tool_choice_not_allowed
context_length_exceeded string_too_long max_tokens_exceeded tokens_limit_reached
authentication_error permission_error error agent_error endpoint_error user_error usererror
""".split())
_ERROR_PARAMS = frozenset("""
input input[0] input[0].content text text.format text.format.type text.format.json_schema
text.format.schema text.format.schema.properties.pasaje text.format.strict text.format.name
response_format json_schema tool_choice tools tools[0] store metadata metadata.map_sha256
metadata.request_id metadata.input_sha256 metadata.definition_sha256 max_output_tokens max_tokens
model agent agent_reference x-agent-version-override version api-version instructions
parallel_tool_calls reasoning reasoning.effort conversation previous_response_id
""".split())


def _category(value, allowed):
    if value is None or value == "":
        return None
    if isinstance(value, str) and len(value) <= 90 and value.isascii() and value.lower() in allowed:
        return value.lower()
    return "other"


def _error_diagnostic(error):
    """Bounded, observational fields only. Never copy provider prose or infer a parameter from it."""
    inner = error.get("innererror") or error.get("inner_error")
    request_id = _request_identifier(error.get("request_id"))
    uid = UUID(request_id) if request_id else None
    return {
        "schema_version": "selector-error-v1",
        "code": _category(error.get("code"), _ERROR_CODES),
        "type": _category(error.get("type"), _ERROR_CODES),
        "param": _category(error.get("param"), _ERROR_PARAMS),
        "target": _category(error.get("target"), _ERROR_PARAMS),
        "inner": _category(inner.get("code"), _ERROR_CODES) if isinstance(inner, dict) else None,
        "request_id": str(uid) if uid and uid.int else None,
    }


def body_receipt(response, reference, metadata):
    raw = response.content
    data = None
    if len(raw) <= 2_000_000:
        try:
            data = response.json()
        except (ValueError, RecursionError):
            pass
    if not isinstance(data, dict):
        return {"format": "unreadable", "http_status": response.status_code}
    usage = data.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    output = data.get("output")
    output_hash = output_fingerprint(output, data.get("id"), reference)
    service = data.get("error")
    code = service.get("code") if isinstance(service, dict) else None
    native_status = data.get("status")
    tags = data.get("metadata")
    receipt = {"format": "json", "http_status": response.status_code, "response_id": _id(data.get("id")),
               "native_status": native_status if native_status in ("completed", "incomplete", "failed", "cancelled") else None,
               "output_sha256": output_hash, "has_error": service is not None,
               "agent_match": data.get("agent_reference") == reference,
               "metadata_match": isinstance(tags, dict) and all(tags.get(k) == v for k, v in metadata.items()),
               "input_tokens": _tokens(usage, "input_tokens"), "output_tokens": _tokens(usage, "output_tokens"),
               "mcp_calls": sum(x["type"] == "mcp_call" for x in output) if isinstance(output, list)
                            and all(isinstance(x, dict) and isinstance(x.get("type"), str) for x in output) else None,
               "service_code": code if code in ("invalid_request_error", "rate_limit_exceeded", "tool_user_error",
                                                "tool_server_error", "server_error") else ("other" if code else None)}
    if isinstance(service, dict):
        receipt["error_diagnostic"] = _error_diagnostic(service)
    return receipt


def observe_post(endpoint, credential, reference, binding, body, record, transport):
    """Persist headers before reading the body and provider fields before SDK parsing."""
    metadata = binding.metadata()
    headers = {"x-ms-client-request-id": binding.request_id, "x-agent-version-override": binding.version}
    target = f"{endpoint}/agents/{reference['name']}/endpoint/protocols/openai/responses"
    expected = dict(body, store=True, metadata=metadata)
    sent = False
    got_headers = False
    start = monotonic()

    def before(request):
        nonlocal sent
        if (sent or request.method != "POST" or str(request.url.copy_with(query=None)) != target
                or dict(request.url.params) != {"api-version": "v1"}
                or any(request.headers.get(k) != v for k, v in headers.items())
                or json.loads(request.content) != expected):
            raise ValueError("Unexpected selector dispatch.")
        sent = True

    def received(response):
        nonlocal got_headers
        record("headers", {"http_status": response.status_code, "elapsed_ms": round((monotonic()-start)*1000),
                           **{key: _request_identifier(response.headers.get(key)) for key in ("x-request-id", "apim-request-id", "x-ms-request-id")}})
        got_headers = True
        try:
            response.read()
        except httpx.TransportError:
            record("interrupted", {"at": "body", "elapsed_ms": round((monotonic()-start)*1000)})
            raise
        record("body", dict(body_receipt(response, reference, metadata), elapsed_ms=round((monotonic()-start)*1000)))

    with (AIProjectClient(endpoint=endpoint, credential=credential, allow_preview=True) as project,
          httpx.Client(transport=transport, follow_redirects=False, trust_env=False,
                       event_hooks={"request": [before], "response": [received]}) as http,
          project.get_openai_client(agent_name=reference["name"], http_client=http, max_retries=0, timeout=80) as client):
        try:
            return client.responses.create(**expected, extra_headers=headers)
        except Exception as exc:
            # The SDK wraps transport exceptions. A journal or validation error has a different meaning.
            if sent and not got_headers and isinstance(exc.__cause__, httpx.TransportError):
                record("interrupted", {"at": "before_headers", "elapsed_ms": round((monotonic()-start)*1000)})
            raise


def selection(doc, reference, binding, plan, receipt):
    rid = _id(doc.get("id"))
    usage = doc.get("usage") or {}
    metadata = doc.get("metadata")
    if (not rid or rid != receipt.get("response_id") or rid == plan.documentary_response_id
            or receipt.get("output_sha256") is None or output_fingerprint(doc.get("output"), rid, reference) != receipt["output_sha256"]
            or doc.get("agent_reference") != reference or doc.get("status") != "completed" or doc.get("error") is not None
            or not isinstance(metadata, dict) or any(metadata.get(k) != v for k, v in binding.metadata().items())
            or not isinstance(usage, dict) or _tokens(usage, "input_tokens") is None
            or _tokens(usage, "output_tokens") is None or usage["output_tokens"] > 512
            or (usage["input_tokens"], usage["output_tokens"]) != (receipt["input_tokens"], receipt["output_tokens"])):
        raise ValueError("Selector response identity or usage differs from its receipt.")
    items = doc.get("output")
    if not isinstance(items, list) or not all(isinstance(item, dict) and item.get("type") in ("message", "reasoning")
            and item.get("response_id", rid) == rid and item.get("agent_reference", reference) == reference for item in items):
        raise ValueError("Unexpected selector output.")
    messages = [i for i in items if i["type"] == "message"]
    if len(messages) != 1 or messages[0].get("role") != "assistant" or messages[0].get("status") != "completed":
        raise ValueError("Expected one completed selector message.")
    blocks = messages[0].get("content")
    if not isinstance(blocks, list) or len(blocks) != 1 or not isinstance(blocks[0], dict):
        raise ValueError("Expected a single selector block.")
    block = blocks[0]
    if block.get("type") != "output_text" or block.get("annotations") or not isinstance(block.get("text"), str):
        raise ValueError("Expected plain selection JSON.")
    text = block["text"]
    plan.resolve(recorded_fingerprint=plan.fingerprint, selection_response_id=rid, selection_json=text)
    return text


def retrieve(endpoint, credential, reference, rid, transport):
    with (AIProjectClient(endpoint=endpoint, credential=credential, allow_preview=True) as project,
          httpx.Client(transport=transport, follow_redirects=False, trust_env=False) as http,
          project.get_openai_client(agent_name=reference["name"], http_client=http, max_retries=0, timeout=80) as client):
        return client.responses.retrieve(rid, extra_headers={"x-agent-version-override": reference["version"]})
