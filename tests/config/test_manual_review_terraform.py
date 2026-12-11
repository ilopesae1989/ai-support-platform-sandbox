"""Plan two installation profiles, then open the exact UTF-8 output with the production loader."""
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from src.config.procedure_configuration import HASH_KEY, PATH_KEY, build_procedure_configuration
from tests.config.test_f27_integrated_publication import bundle
from tests.runtime.test_triage_evidence import passage_review


@pytest.mark.skipif(not shutil.which("terraform"), reason="requires the local Terraform CLI")
@pytest.mark.parametrize("enabled,reference", [(False, False), (True, False), (False, True), (True, True)])
def test_planned_profile_is_consumed_by_the_worker(passage_review, tmp_path, enabled, reference, monkeypatch, record_property):
    monkeypatch.setenv("CHECKPOINT_DISABLE", "1")
    env = bundle(tmp_path)
    manifest_path = Path(env[PATH_KEY])
    manifest = json.loads(manifest_path.read_bytes())
    policy = passage_review[1]["policy"].model_dump(mode="json")
    procedure = json.loads((tmp_path / "catalog.json").read_bytes())["procedures"][-1]
    policy["knowledge"]["documents"][0]["catalog_step"] = {
        key: procedure[key] for key in ("procedure_id", "procedure_name", "procedure_version")
    } | {"step_id": procedure["step_ids"][0]}
    evidence = (json.dumps(policy, ensure_ascii=False, indent=2) + "\n").encode()
    evidence_path = tmp_path / "evidence.json"
    evidence_path.write_bytes(evidence)
    manifest["schema_version"] = "1.1"
    manifest["files"]["evidence"] = {"name": "evidence.json", "sha256": sha256(evidence).hexdigest()}
    base = json.dumps(manifest, indent=2).encode()
    manifest_path.write_bytes(base)
    env[HASH_KEY] = sha256(base).hexdigest()
    original = build_procedure_configuration(env)

    module = Path(__file__).resolve().parents[2] / "infra/terraform/azure-recreation/modules/triage_evidence_profile"
    shutil.copytree(module, tmp_path / "profile")
    root = {"module": {"profile": {"source": "./profile", "review_manual_abstentions": enabled,
                                   "base_manifest_json": '${file("manifest.json")}',
                                   "base_evidence_json": '${file("evidence.json")}'}},
            "output": {"profile": {"value": "${module.profile.profile}"}}}
    if reference:
        root["module"]["profile"]["review_catalog_references"] = True
    (tmp_path / "main.tf.json").write_text(json.dumps(root), encoding="utf-8")
    def terraform(*args):
        return subprocess.run(["terraform", *args], cwd=tmp_path, check=True, capture_output=True, timeout=60).stdout

    terraform("init", "-backend=false", "-input=false")
    terraform("plan", "-out=profile.plan", "-input=false", "-lock=false")
    plan = json.loads(terraform("show", "-json", "profile.plan"))
    assert not plan.get("resource_changes")
    rendered = plan["planned_values"]["outputs"]["profile"]["value"]
    manifest_path.write_bytes(rendered["manifest_json"].encode())
    evidence_path.write_bytes(rendered["evidence_json"].encode())
    env[HASH_KEY] = rendered["manifest_sha256"]
    configured = build_procedure_configuration(env)
    assert configured.triage_evidence_policy().manual_passage_review == ("manual_abstention_v1" if enabled else None)
    expected = "catalog_reference_review_v1" if reference else None
    assert configured.triage_evidence_policy().catalog_reference_review == expected
    assert (configured.fingerprint != original.fingerprint) is (enabled or reference)
    record_property("evidence_profile", json.dumps({
        "manual": enabled, "catalog": reference, "resources": len(plan.get("resource_changes") or []),
        "manifest_sha256": env[HASH_KEY], "evidence_sha256": sha256(evidence_path.read_bytes()).hexdigest(),
        "plan_sha256": sha256((tmp_path / "profile.plan").read_bytes()).hexdigest(),
        "config_sha256": configured.fingerprint,
    }))
    if not enabled and not reference:
        assert manifest_path.read_bytes() == base and evidence_path.read_bytes() == evidence
