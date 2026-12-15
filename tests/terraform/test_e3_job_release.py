from base64 import b64encode
from copy import deepcopy
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

REPO = Path(__file__).resolve().parents[2]
ENTRY = REPO / "platform/container-apps/promotions/e3_job_release_v1/prepare_root.py"
spec = spec_from_file_location("e3_release_root", ENTRY)
builder = module_from_spec(spec)
spec.loader.exec_module(builder)


def synthetic(work, installation):
    old_root = work / "existing"
    old_root.mkdir()
    shutil.copyfile(ENTRY.parent / "legacy/plantilla.tf", old_root / "plantilla.tf")
    for name in builder.CONFIG:
        (old_root / name).write_text("{}\n" if name.endswith(".json") else "# synthetic\n")
    declaration = {"resource": {"azapi_resource": {"consumidor_e3": {
        "type": "Microsoft.App/jobs@2025-07-01", "name": installation,
        "tags": {"installation": installation}, "body": "${local.cuerpo_propuesto}",
    }}}}
    builder.write_json(old_root / builder.JOB_FILE, declaration)
    settings = [{"identity": f"/Synthetic/{installation}/{key}", "lifecycle": life}
                for key, life in (("runtime", "Main"), ("pull", "None"))]
    observed = [dict(row, identity=row["identity"].lower()) for row in reversed(settings)]
    repository = installation + ".example.invalid/worker"
    profile = {"terraform_dir": "existing", "job_body_file": "body.json", "container_name": "worker",
               "repository": repository, "identity_settings": observed}
    for role, char in (("source", "1"), ("target", "2")):
        path = work / (role + ".json")
        builder.write_json(path, {"schema_version": "product-release-v1", "release_id": installation + char,
                                 "source_sha256": char * 64, "environment_sha256": char * 64})
        profile[role] = {"digest": "sha256:" + char * 64, "manifest_file": path.name,
                         "manifest_sha256": sha256(path.read_bytes()).hexdigest()}
    env = [{"name": "E3_RELEASE_BASE64", "value": b64encode((work/"source.json").read_bytes()).decode()},
           {"name": "CUSTOM", "secretRef": installation}, {"name": "RUNTIME_RELEASE_SHA256", "value": profile["source"]["manifest_sha256"]}]
    body = {"properties": {"configuration": {"identitySettings": settings}, "template": {"containers": [
        {"name": "worker", "image": repository + "@" + profile["source"]["digest"], "env": env}
    ]}}}
    builder.write_json(work / "body.json", body)
    builder.write_json(work / "profile.json", profile)
    return declaration, body, profile


def test_bind_and_preserve(tmp_path):
    declaration, body, profile = synthetic(tmp_path, "one")
    dest = tmp_path / "candidate"
    builder.prepare(tmp_path / "profile.json", dest)
    bound = json.loads((dest / builder.JOB_FILE).read_bytes())
    bound["resource"]["azapi_resource"]["consumidor_e3"]["body"] = "${local.cuerpo_propuesto}"
    assert bound == declaration
    adjusted = json.loads((dest / "job-body.json").read_bytes())
    assert adjusted["properties"]["configuration"]["identitySettings"] == profile["identity_settings"]
    assert adjusted["properties"]["template"] == body["properties"]["template"]
    assert (dest / "source-release.json").read_bytes() == (tmp_path / "source.json").read_bytes()
    assert json.loads((tmp_path / "body.json").read_bytes()) == body
    with pytest.raises(ValueError):
        builder.prepare(tmp_path / "profile.json", dest)


@pytest.mark.parametrize("problem", ["duplicate", "lifecycle", "foreign", "manifest", "extra-root"])
def test_refuse_inconsistent_input(tmp_path, problem):
    _, _, profile = synthetic(tmp_path, "one")
    rows = profile["identity_settings"]
    if problem == "duplicate":
        rows.append(rows[0])
    elif problem == "lifecycle":
        rows[0]["lifecycle"] = "All"
    elif problem == "foreign":
        rows[0]["identity"] += "-foreign"
    elif problem == "manifest":
        profile["target"]["manifest_sha256"] = "0" * 64
    else:
        (tmp_path / "existing/unrelated.tf").write_text('resource "terraform_data" "other" {}')
    builder.write_json(tmp_path / "profile.json", profile)
    with pytest.raises(ValueError):
        builder.prepare(tmp_path / "profile.json", tmp_path / "candidate")
    assert not (tmp_path / "candidate").exists()


@pytest.mark.parametrize("installation", ["east", "west"])
def test_release_body_with_terraform(tmp_path, installation):
    tf = shutil.which("terraform")
    if not tf:
        pytest.skip("Terraform CLI required for the local consumer")
    _, body, profile = synthetic(tmp_path, installation)
    dest = tmp_path / "candidate"
    builder.prepare(tmp_path / "profile.json", dest)
    # Use the generated composition with a built-in consumer in a private local backend.
    (dest / builder.JOB_FILE).unlink()
    (dest / "test.tf").write_text('resource "terraform_data" "job" { input = jsonencode(module.promocion_e4.body) }')
    env = {k:v for k,v in os.environ.items() if not k.startswith("TF_")}
    env["CHECKPOINT_DISABLE"] = "1"

    def run(*args, expected=0):
        proc = subprocess.run([tf, *args], env=env, cwd=dest, capture_output=True, timeout=60)
        assert proc.returncode == expected, proc.stderr.decode(errors="replace")
        return proc.stdout

    run("init", "-backend=false", "-input=false")
    run("apply", "-auto-approve", "-input=false")
    result = json.loads(json.loads(run("show", "-json"))["values"]["root_module"]["resources"][0]["values"]["input"])
    wanted = deepcopy(body)
    wanted["properties"]["configuration"]["identitySettings"] = profile["identity_settings"]
    container = wanted["properties"]["template"]["containers"][0]
    container["image"] = profile["repository"] + "@" + profile["target"]["digest"]
    container["env"][0]["value"] = b64encode((tmp_path/"target.json").read_bytes()).decode()
    container["env"][2]["value"] = profile["target"]["manifest_sha256"]
    assert result == wanted
    builder.write_json(dest / "job-body.json", result)
    run("plan", "-detailed-exitcode", "-input=false")

def test_refuse_additional_resource_within_supported_template(tmp_path):
    synthetic(tmp_path, "one")
    with (tmp_path / "existing/plantilla.tf").open("a") as out:
        out.write('resource "terraform_data" "keep" { input = "persist" }')
    with pytest.raises(ValueError, match="plantilla.tf"):
        builder.prepare(tmp_path / "profile.json", tmp_path / "candidate")
    assert not (tmp_path / "candidate").exists()


@pytest.mark.parametrize("role", ["source", "target"])
@pytest.mark.parametrize("problem", ["duplicate", "oversize", "numeric_hash", "reserved", "extra"])
def test_reject_invalid_manifest_with_matching_sha(tmp_path, role, problem):
    _, _, profile = synthetic(tmp_path, "one")
    path = tmp_path / profile[role]["manifest_file"]
    raw = path.read_bytes()
    if problem == "duplicate":
        raw = b'{"schema_version":"product-release-v1",' + raw[1:]
    elif problem == "oversize":
        raw += b" " * (65537 - len(raw))
    else:
        doc = json.loads(raw)
        if problem == "numeric_hash":
            doc["source_sha256"] = int("2" * 64)
        elif problem == "reserved":
            doc["release_id"] = "LaTeSt"
        else:
            doc["extra"] = "unreviewed"
        raw = json.dumps(doc).encode()
    path.write_bytes(raw)
    profile[role]["manifest_sha256"] = sha256(raw).hexdigest()
    builder.write_json(tmp_path / "profile.json", profile)
    with pytest.raises(ValueError):
        builder.prepare(tmp_path / "profile.json", tmp_path / "candidate")
    assert not (tmp_path / "candidate").exists()


@pytest.mark.parametrize("git_marker", ["file", "directory"])
def test_private_destination_outside_worktrees(tmp_path, git_marker):
    synthetic(tmp_path, "one")
    checkout = tmp_path / "other-checkout"
    checkout.mkdir()
    if git_marker == "file":
        (checkout / ".git").write_text("gitdir: ../worktrees/synthetic")
    else:
        (checkout / ".git").mkdir()
    with pytest.raises(ValueError, match="checkout"):
        builder.prepare(tmp_path / "profile.json", checkout / "private" / "generated")
    assert not (checkout / "private").exists()


def test_saved_plan_scope(tmp_path):
    scope_spec = spec_from_file_location("e3_review_plan", ENTRY.with_name("verify_plan.py"))
    verifier = module_from_spec(scope_spec)
    scope_spec.loader.exec_module(verifier)
    row = {"address": verifier.ADDRESS, "mode": "managed", "change": {
        "actions": ["update"], "before": {"id": "job"}, "after": {"id": "job"}}}
    plan = {"format_version": "1.2", "errored": False, "resource_changes": [row]}
    assert verifier.verify_scope(plan) == "update"
    noop = deepcopy(plan)
    noop["resource_changes"][0]["change"]["actions"] = ["no-op"]
    assert verifier.verify_scope(noop) == "no-op"
    extra = dict(row, address="terraform_data.keep", change={"actions": ["delete"]})
    for invalid in (
        dict(plan, resource_changes=[row, extra]),
        dict(plan, resource_changes=[]),
        dict(plan, resource_changes=[dict(row, previous_address="azapi_resource.other")]),
        dict(plan, resource_changes=[dict(row, change=dict(row["change"], actions=["delete", "create"]))]),
        dict(plan, resource_drift=[extra]),
        dict(plan, deferred_changes=[row]),
        dict(plan, checks=[{"status": "unknown"}]),
        dict(plan, output_changes={"other": {"actions": ["delete"]}}),
        dict(plan, errored=True),
    ):
        with pytest.raises(ValueError):
            verifier.verify_scope(invalid)


def test_hcl_also_rejects_duplicate_in_direct_consumer(tmp_path):
    tf = shutil.which("terraform")
    if not tf:
        pytest.skip("Terraform CLI required for the local consumer")
    _, _, profile = synthetic(tmp_path, "one")
    dest = tmp_path / "candidate"
    builder.prepare(tmp_path / "profile.json", dest)
    (dest / builder.JOB_FILE).unlink()
    (dest / "test.tf").write_text('resource "terraform_data" "job" { input = module.promocion_e4.body }')
    path = dest / "target-release.json"
    raw = b'{"schema_version":"product-release-v1",' + path.read_bytes()[1:]
    path.write_bytes(raw)
    vars_path = dest / "installation.auto.tfvars.json"
    values = json.loads(vars_path.read_bytes())
    values["installation_release"]["target"]["manifest_sha256"] = sha256(raw).hexdigest()
    builder.write_json(vars_path, values)
    env = {k: v for k, v in os.environ.items() if not k.startswith("TF_")}
    env["CHECKPOINT_DISABLE"] = "1"
    subprocess.run([tf, "init", "-backend=false", "-input=false"], cwd=dest, env=env, check=True,
                   capture_output=True, timeout=60)
    proc = subprocess.run([tf, "plan", "-input=false", "-no-color"], cwd=dest, env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 1
    assert "Each OCI digest and exact manifest" in proc.stderr
