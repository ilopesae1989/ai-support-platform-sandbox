"""Invoke the worker CLI with a real SDK, a synthetic HTTP transport and a SQL fixture on disk."""
from contextlib import nullcontext
from copy import deepcopy
from hashlib import sha256
import json
from time import monotonic

import httpx
import pytest

from src import alert_worker as app
from src.config.passage_selector_task import PROFILE_HASH_KEY
from src.runtime.execution_affinity import canonical_digest
from tests.runtime.test_passage_review_store import sample
from tests.runtime.test_passage_selector_receipts import Credential, case
from tests.runtime.test_triage_evidence import passage_review


@pytest.fixture
def invocation(case, monkeypatch, tmp_path, capsys):
    sample, binding, reply, _, _, _, _ = case
    eid, original = sample.params
    store = sample.store()
    worker = app.AlertWorker(None, None, None, "test", passage_reviews=store,
                             passage_credential_factory=lambda: nullcontext(Credential()))
    monkeypatch.setattr(app, "build_alert_worker", lambda env: worker)
    source = original.raw_representation.raw_representation
    def fields(obj):
        return {k:v for k,v in vars(obj).items() if not callable(v)}
    doc = json.loads(json.dumps(source, default=fields))
    doc.update(object="response", model="fixture", created_at=1, error=None)
    calls = []
    def http(transport, req):
        version = req.headers["x-agent-version-override"]
        calls.append((req.method,version,req.url.path))
        if req.url.path.endswith("/"+source.id):
            assert req.method=="GET" and version=="17"
            return httpx.Response(200,json=doc)
        assert version=="18"
        if req.method=="POST":
            assert json.loads(req.content)["metadata"]==binding.metadata()
            assert req.headers["x-ms-client-request-id"]==binding.request_id
        else:
            assert req.method=="GET" and req.url.path.endswith("/"+reply["id"])
        return httpx.Response(200,json=reply)
    monkeypatch.setattr(httpx.HTTPTransport,"handle_request",http)
    def cli(*args):
        code=app.main(args)
        return code,json.loads(capsys.readouterr().out)
    code,inspected=cli("--inspect-passage",eid)
    assert code==0 and inspected["options"]==1 and inspected["state"]=="available"
    assert inspected["request"]==dict(execution_id=eid,request_id=binding.request_id,map_sha256=binding.map_sha256,
                                     input_sha256=binding.input_sha256)
    profile={k:inspected[k] for k in ("installation_id","affinity_sha256","agent_name","documentary_version")}
    profile.update(selector_version=binding.version,definition_sha256=binding.definition_sha256)
    task=dict(schema_version="passage-selector-task-v1",profile=profile,request=inspected["request"])
    monkeypatch.setenv(PROFILE_HASH_KEY,canonical_digest(profile))
    def select(data=task, raw=None, pin=None):
        data=json.dumps(data).encode() if raw is None else raw
        file=tmp_path/"task.json"
        file.write_bytes(data)
        return cli("--select-passage",str(file),"--binding-sha256",pin or sha256(data).hexdigest())
    return select,task,calls,sample,doc,reply,inspected


@pytest.mark.parametrize("pick",[True,False])
def test_cli_selection_and_redelivery(invocation,pick,record_property):
    select,task,calls,sample,_,reply,_=invocation
    if pick:
        reply["output"][0]["content"][0]["text"]=json.dumps({"pasaje":task["request"]["map_sha256"][:16]+"-1"})
    start=monotonic()
    code,result=select()
    assert code==0 and result["state"]=="recorded" and result["card"]["review_only"] is True
    assert bool(result["card"]["match"])==pick
    first_calls=len(calls)
    assert select()==(code,result)
    assert [(method,version) for method,version,_ in calls]==[("GET","17"),("GET","17"),("POST","18"),("GET","18"),("GET","17")]
    assert sample.query("SELECT stage FROM e3_passage_review_events ORDER BY stage")==[(1,),(2,),(3,)]
    receipts={name:json.loads(body) for name,body in sample.query("SELECT event,payload_json FROM e3_passage_selector_receipts")}
    assert set(receipts)=={"dispatch","headers","body"}
    assert (receipts["body"]["input_tokens"],receipts["body"]["output_tokens"],receipts["body"]["mcp_calls"])==(103,13,0)
    assert sample.query("SELECT outcome_json FROM incident_workflow_starts WHERE execution_id='wf-1'")==[(sample.outcome,)]
    metrics = dict(selector_posts=sum(m=="POST" for m,_,_ in calls),
                   redelivery_posts=sum(m=="POST" for m,_,_ in calls[first_calls:]),
                   documentary_gets=sum(v=="17" and m=="GET" for m,v,_ in calls),
                   selector_gets=sum(v=="18" and m=="GET" for m,v,_ in calls),
                   simulated_input_tokens=receipts["body"]["input_tokens"],
                   simulated_output_tokens=receipts["body"]["output_tokens"],
                   simulated_mcp_calls=receipts["body"]["mcp_calls"], elapsed_ms=round((monotonic()-start)*1000))
    record_property("selector_offline",json.dumps(metrics,sort_keys=True))



def test_cli_old_reservation(invocation):
    select,_,calls,sample,*_=invocation
    assert sample.store().reserve(*sample.params).state=="reserved"
    code,result=select()
    assert code==2 and result["state"]=="unconfirmed" and result["card"] is None
    assert all(method=="GET" and version=="17" for method,version,_ in calls)
    assert sample.query("SELECT event FROM e3_passage_selector_receipts")==[]


@pytest.mark.parametrize("bad",["profile_pin","task_pin","other_install","other_agent","other_doc_version","other_affinity",
                                "other_execution","wrong_map","wrong_input","wrong_request","original_id","original_version",
                                "original_failed","unknown_member","duplicate_member","no_profile"])
def test_worker_rejects_mismatch_before_dispatch(invocation,monkeypatch,bad):
    select,task,calls,sample,doc,*_=invocation
    task=deepcopy(task)
    profile=task["profile"]; request=task["request"]
    if bad=="no_profile":monkeypatch.delenv(PROFILE_HASH_KEY)
    if bad=="profile_pin":profile["selector_version"]="20"
    if bad in {"other_install","other_agent","other_doc_version","other_affinity"}:
        key,new={"other_install":("installation_id","other"),"other_agent":("agent_name","other"),
                 "other_doc_version":("documentary_version","4"),"other_affinity":("affinity_sha256","0"*64)}[bad]
        profile[key]=new
        monkeypatch.setenv(PROFILE_HASH_KEY,canonical_digest(profile))
    if bad=="other_execution":request["execution_id"]="wf-2"
    if bad=="wrong_map":request["map_sha256"]="f"*64
    if bad=="wrong_input":request["input_sha256"]="a"*64
    if bad=="wrong_request":request["request_id"]="00000000-0000-4000-8000-000000000001"
    if bad=="original_id":doc["id"]="r2"
    if bad=="original_version":doc["agent_reference"]["version"]="3"
    if bad=="original_failed":doc["status"]="failed"
    if bad=="unknown_member":task["command"]="noop"
    raw=json.dumps(task).replace('"profile":','"profile":null,"profile":').encode() if bad=="duplicate_member" else None
    with pytest.raises(ValueError):
        select(task,raw=raw,pin="1"*64 if bad=="task_pin" else None)
    if bad in {"no_profile","profile_pin","task_pin","other_install","other_agent","other_doc_version","other_affinity",
               "unknown_member","duplicate_member"}:
        assert len(calls)==1  # The fixture's original inspection.
    assert not any(method=="POST" for method,*_ in calls)
    assert sample.query("SELECT * FROM e3_passage_review_events")==[]


def test_ordinary_mode_excludes_selector_binding():
    with pytest.raises(SystemExit) as exc:app.main(["--once","--binding-sha256","1"*64])
    assert exc.value.code==2
