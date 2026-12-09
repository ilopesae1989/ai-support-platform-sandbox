from dataclasses import asdict, replace
from hashlib import sha256
import json
from uuid import uuid4

import pytest

from src.config.knowledge_recovery_release import KnowledgeRecoveryBinding
from tests.runtime.test_incident_first_start import case, execute
from tests.runtime.test_knowledge_recovery_store import recovery


@pytest.fixture
def pair(case, recovery):
    origin, _ = recovery
    [(owner,)] = execute(case, "SELECT owner_token FROM incident_workflow_starts")
    executor = replace(case.scope, release=replace(case.scope.release, release_id="next", source_sha256="e"*64))
    binding = KnowledgeRecoveryBinding(case.scope, executor.fingerprint, case.eid, sha256(owner.encode()).hexdigest(), origin)
    return executor, binding


def test_pinned_binding_and_matching_checkpoint(tmp_path, pair, recovery, case):
    executor, binding = pair
    doc = dict(schema_version="knowledge-recovery-release-v1", **asdict(binding))
    path = tmp_path/"binding.json"
    raw = json.dumps(doc).encode()
    path.write_bytes(raw)
    parsed = KnowledgeRecoveryBinding.load(path, sha256(raw).hexdigest())
    assert parsed == binding
    parsed.verify_executor(executor)
    with pytest.raises(ValueError):
        KnowledgeRecoveryBinding.load(path, "0"*64)
    _, make = recovery
    with pytest.raises(ValueError, match="affinity"):
        make(scope=executor).resume_state(case.eid, binding.origin)
    store = make(binding=binding)
    assert store.resume_state(case.eid, binding.origin)[0] == "available"
    assert store.reserve(case.eid, binding.origin).state == "reserved"
    assert store.reserve(case.eid, binding.origin).state == "reconcile"
    assert execute(case,"SELECT COUNT(*) FROM e3_knowledge_recoveries")==[(1,)]


@pytest.mark.parametrize("difference", ["executor","environment","installation","foundry","procedure","source","release_id"])
def test_other_pair_rejected(pair, difference):
    executor, binding = pair
    if difference == "executor":
        binding = replace(binding, executor_affinity_sha256="c"*64)
    elif difference in {"environment","source","release_id"}:
        updates = {"environment":{"environment_sha256":"9"*64},"source":{"source_sha256":binding.admitted.release.source_sha256},
                   "release_id":{"release_id":binding.admitted.release.release_id}}
        executor = replace(executor,release=replace(executor.release, **updates[difference]))
        binding = replace(binding,executor_affinity_sha256=executor.fingerprint)
    else:
        changes = {"installation":{"installation_id":"other"},"foundry":{"foundry_sha256":"f"*64},"procedure":{"procedures_sha256":"e"*64}}
        executor = replace(executor,**changes[difference])
        binding = replace(binding,executor_affinity_sha256=executor.fingerprint)
    with pytest.raises(ValueError,match="pairing"):
        binding.verify_executor(executor)


@pytest.mark.parametrize("field",["owner","execution","checkpoint","original","graph","prompt"])
def test_other_admission_or_checkpoint_cannot_reserve(case,recovery,pair,field):
    _,binding=pair
    origin, make=recovery
    if field=="owner":
        binding=replace(binding,owner_sha256="a"*64)
    elif field=="execution":
        binding=replace(binding,execution_id="other")
    else:
        mismatch={"checkpoint":{"checkpoint_sha256":"b"*64},"original":{"original_attempt_id":str(uuid4())},
                  "graph":{"graph_sha256":"c"*64},"prompt":{"prompt_sha256":"d"*64}}
        origin=replace(origin,**mismatch[field])
    with pytest.raises(ValueError):
        make(binding=binding).reserve(case.eid,origin)
    assert execute(case,"SELECT COUNT(*) FROM e3_knowledge_recoveries")==[(0,)]
