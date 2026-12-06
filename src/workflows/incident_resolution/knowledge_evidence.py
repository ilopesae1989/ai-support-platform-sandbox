"""Bind a Knowledge document to its native citation before passing it to Triage."""
from hashlib import sha256
import json
import re
from typing import Annotated, Literal
from urllib.parse import parse_qsl, quote, urlsplit

from pydantic import BaseModel, ConfigDict, Field

from src.agents.contracts import KnowledgeDocument, KnowledgeResult
from src.runtime.execution_affinity import canonical_digest


class _PolicyModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_min_length=1)


class CatalogStepReference(_PolicyModel):
    procedure_id: str
    procedure_name: str
    procedure_version: str
    step_id: str


class ReviewedKnowledgeDocument(_PolicyModel):
    document_id: str
    name: str
    version: str | None
    blob_url: str
    snippet_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    excerpt: str
    catalog_step: CatalogStepReference | None = Field(default=None, exclude_if=lambda value: value is None)


class KnowledgeEvidencePolicy(_PolicyModel):
    agent: str
    version: str
    server_label: str
    tool_name: str
    search_host: str
    index: str
    api_version: str
    documents: tuple[ReviewedKnowledgeDocument, ...] = Field(min_length=1)


class UncitedCatalogMatch(_PolicyModel):
    """A unique retrieved passage for human review, outside agent citations."""
    alert_id: str
    response_id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,160}$")]
    policy_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    snippet_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    document_id: str
    document_version: str
    procedure_id: str
    procedure_version: str
    step_id: str


class KnowledgeEvidence(_PolicyModel):
    status: Literal["cited", "abstained", "unresolved", "missing_checkpoint_evidence"]
    # A missing count means the tool supplied no parseable list of passages.
    retrieved_rows: int | None = Field(default=None, ge=0)
    passage_hashes: tuple[str, ...] = ()
    alert_id: str | None = None
    policy_sha256: str | None = None
    uncited_catalog_match: UncitedCatalogMatch | None = Field(default=None, exclude_if=lambda value: value is None)


def _fingerprint(policy):
    return canonical_digest(policy.model_dump(mode="json"))


def _members(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate JSON member")
    return values


def _json(text):
    return json.loads(text, object_pairs_hook=_members)


def _check(condition):
    if not condition:
        raise ValueError("Unresolved Knowledge evidence")


def _index_reference(url, uid, policy):
    _check(isinstance(uid, str) and re.fullmatch(r"[a-zA-Z0-9_=-]{1,1024}", uid))
    _check(isinstance(url, str) and url.startswith("https://") and "#" not in url
           and all(ord(c) > 32 and ord(c) != 127 for c in url))
    parsed = urlsplit(url)
    prefix = f"/indexes/{policy.index}/docs/"
    _check(parsed.netloc == policy.search_host and parsed.path in (prefix + uid, prefix + quote(uid, safe="")))
    params = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True, max_num_fields=3)
    values = dict(params)
    _check(len(values) == len(params) and values.keys() <= {"$select", "api-version", "allowUnsafeKeys"}
           and values.get("api-version") == policy.api_version
           and values.get("allowUnsafeKeys", "false") in ("true", "false"))
    if "$select" in values:
        fields = values["$select"].split(",")
        _check(len(fields) == len(set(fields)) and set(fields) <= {"uid", "blob_url", "snippet"})


_MARKER = re.compile(r"【[0-9]+:[0-9]+†source】")


def _located_annotation(text, data, annotation):
    """Locate this occurrence, even when the same citation is rendered twice."""
    start, end = annotation["start_index"], annotation["end_index"]
    _check(annotation["type"] == "url_citation" and type(start) is int and type(end) is int
           and 0 <= start < end <= len(text))
    marker = text[start:end]
    sentinel = "__native_knowledge_citation__"
    _check(_MARKER.fullmatch(marker) and sentinel not in text)
    edited = _json(text[:start] + sentinel + text[end:])
    for idx, doc in enumerate(data["documents"]):
        if edited["documents"][idx]["relevance_summary"] != doc["relevance_summary"]:
            return idx
    _check(edited["knowledge_summary"] != data["knowledge_summary"])
    return None


def _document_urls(text, data, annotations):
    """Require a direct citation per document. Summary citations may only repeat it."""
    spans = {m.span() for m in _MARKER.finditer(text)}
    by_document = {}
    by_marker = {}
    summary_urls = set()
    for annotation in annotations:
        idx = _located_annotation(text, data, annotation)
        start, end = annotation["start_index"], annotation["end_index"]
        _check((start, end) in spans)
        spans.remove((start, end))
        url = annotation["url"]
        marker = text[start:end]
        _check(isinstance(url, str) and by_marker.setdefault(marker, url) == url)
        if idx is None:
            summary_urls.add(url)
        else:
            _check(by_document.setdefault(idx, url) == url)
    _check(not spans and len(by_document) == len(data["documents"]))
    _check(summary_urls.issubset(by_document.values()))
    return by_document


def _review_match(rule, alert_id, response_id, policy):
    step = rule.catalog_step
    if step is None or rule.version is None:
        return None
    return UncitedCatalogMatch(
        alert_id=alert_id, response_id=response_id, policy_sha256=_fingerprint(policy),
        snippet_sha256=rule.snippet_sha256, document_id=rule.document_id, document_version=rule.version,
        procedure_id=step.procedure_id, procedure_version=step.procedure_version, step_id=step.step_id,
    )


def _bound_evidence(result, response, alert_id, policy):
    native = response.raw_representation.raw_representation
    raw = native.model_dump(mode="json", exclude_unset=True)
    ref = {"type": "agent_reference", "name": policy.agent, "version": policy.version}
    _check(raw["status"] == "completed" and not raw.get("error")
           and raw["id"] and raw["id"] == response.response_id and raw["agent_reference"] == ref)
    items = raw["output"]
    _check(all(i["type"] in ("reasoning", "message", "mcp_list_tools", "mcp_call")
               and i["response_id"] == raw["id"] and i["agent_reference"] == ref for i in items))
    call, = [i for i in items if i["type"] == "mcp_call"]
    message, = [i for i in items if i["type"] == "message"]
    block, = message["content"]
    _check(call["name"] == policy.tool_name and call["server_label"] == policy.server_label
           and call["status"] == "completed" and not call.get("error")
           and message["role"] == "assistant" and message["status"] == "completed" and block["type"] == "output_text")
    data = _json(block["text"])
    # Python equality treats booleans as numbers, so check the native JSON types first.
    KnowledgeResult.model_validate(data, strict=True)
    _check(data == result.model_dump() and result.alert_id == alert_id)
    body = call["output"]
    _check(isinstance(body, str))
    rows = None
    if body.strip(" \t\r\n"):
        payload = _json(body)
        rows = payload["documents"]
        _check(isinstance(rows, list) and not payload.get("isError") and not payload.get("error"))
    by_url = {}
    row_ids = set()
    document_keys = set()
    allowed_blobs = {doc.blob_url for doc in policy.documents}
    for row in rows or ():
        chunk = _json(row["content"])
        origin = quote(chunk["blob_url"], safe=":/?#[]@!$&'()*+,;=%")
        source_idx = row.get("knowledgeSourceIndex", 0)
        _check(type(source_idx) is int and source_idx == 0 and origin in allowed_blobs)
        _index_reference(row["url"], chunk["uid"], policy)
        _check(row["url"] not in by_url and isinstance(chunk["snippet"], str) and chunk["snippet"].strip())
        row_id = row["id"]
        _check(isinstance(row_id, str) and row_id.strip() and row_id not in row_ids and chunk["uid"] not in document_keys)
        row_ids.add(row_id)
        document_keys.add(chunk["uid"])
        by_url[row["url"]] = (origin, chunk["snippet"])
    count = len(rows) if rows is not None else None
    annotations = block["annotations"]
    _check(isinstance(annotations, list))
    if not result.knowledge_found:
        _check(not annotations)
        return KnowledgeEvidence(status="abstained", retrieved_rows=count)
    if not annotations and count == 1 and len(result.documents) == 1:
        # All native response, index and item checks above still apply. A missing
        # annotation can preserve a catalog lookup, never a citation or model text.
        rendered = json.dumps(data, ensure_ascii=False)
        _check("【" not in rendered and "】" not in rendered)
        origin, snippet = next(iter(by_url.values()))
        digest = sha256(snippet.encode()).hexdigest()
        rule, = [r for r in policy.documents if r.snippet_sha256 == digest]
        claim = result.documents[0]
        _check(rule.blob_url == origin and rule.excerpt in snippet
               and (rule.document_id, rule.version) == (claim.id, claim.version))
        match = _review_match(rule, alert_id, raw["id"], policy)
        if match is not None:
            return KnowledgeEvidence(status="unresolved", retrieved_rows=1, uncited_catalog_match=match)
    _check(rows and annotations)
    refs = {}
    for idx, url in _document_urls(block["text"], data, annotations).items():
        origin, snippet = by_url[url]
        digest = sha256(snippet.encode()).hexdigest()
        claim = result.documents[idx]
        rule, = [r for r in policy.documents if r.blob_url == origin and r.snippet_sha256 == digest
                 and r.document_id == claim.id and r.version == claim.version and r.excerpt in snippet]
        _check(digest not in refs.values())
        refs[idx] = rule.snippet_sha256
    return KnowledgeEvidence(status="cited", retrieved_rows=count, alert_id=alert_id, policy_sha256=_fingerprint(policy),
                             passage_hashes=tuple(refs[i] for i in range(len(refs))))


def attest_knowledge(result, response, alert_id, policy):
    try:
        return _bound_evidence(result, response, alert_id, policy)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
        return KnowledgeEvidence(status="unresolved")


def for_triage(result, decision, alert_id, policy):
    """Project only locally reviewed text, including when restoring a checkpoint."""
    if decision is None:
        decision = KnowledgeEvidence(status="missing_checkpoint_evidence")
    match = getattr(decision, "uncited_catalog_match", None)
    if match is not None:
        rules = [r for r in policy.documents if r.snippet_sha256 == match.snippet_sha256]
        claims = [(d.id, d.version) for d in result.documents]
        if (decision.status != "unresolved" or decision.passage_hashes or decision.retrieved_rows != 1
                or (result.knowledge_found and claims != [(match.document_id, match.document_version)])
                or match.alert_id != alert_id or len(rules) != 1
                or match != _review_match(rules[0], alert_id, match.response_id, policy)):
            decision = KnowledgeEvidence(status="unresolved")
    if (result.alert_id == alert_id == decision.alert_id and decision.status == "cited"
            and decision.policy_sha256 == _fingerprint(policy) and result.knowledge_found):
        docs = []
        for claim, digest in zip(result.documents, decision.passage_hashes):
            rules = [r for r in policy.documents if r.document_id == claim.id
                     and r.version == claim.version and r.snippet_sha256 == digest]
            if len(rules) == 1:
                rule = rules[0]
                docs.append(KnowledgeDocument(id=rule.document_id, version=rule.version,
                                              name=rule.name, relevance_summary=rule.excerpt))
        if (len(docs) == len(result.documents) == len(decision.passage_hashes)
                and len(docs) == len(set(decision.passage_hashes))
                and decision.retrieved_rows is not None and decision.retrieved_rows >= len(docs)):
            return KnowledgeResult(alert_id=alert_id, knowledge_found=True, documents=docs,
                                   knowledge_summary="Pasajes con cita nativa verificada.",
                                   confidence=result.confidence), decision
    if decision.status == "cited" or result.alert_id != alert_id:
        decision = KnowledgeEvidence(status="unresolved")
    reason = {"abstained": "Conocimiento se abstuvo.",
              "unresolved": "La atribución documental requiere revisión.",
              "missing_checkpoint_evidence": "El checkpoint carece de atribución documental."}[decision.status]
    return KnowledgeResult(alert_id=alert_id, knowledge_found=False, confidence=0, limitations=[reason]), decision
