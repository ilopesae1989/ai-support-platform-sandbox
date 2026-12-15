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
    for name in (*builder.CONFIG, "plantilla.tf"):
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
