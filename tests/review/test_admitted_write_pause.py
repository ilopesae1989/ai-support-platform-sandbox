"""Interruption tests on the real governed WRITE executor, using an offline transport."""
import asyncio
from contextlib import closing
from dataclasses import replace
import hashlib
import json
import multiprocessing
import os
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.attestation.governor_outbox import GovernorAttestationPublisher, fingerprint
from src.runtime.write_pause import WritePause
from src.workflows.incident_resolution.executors.azure_operations import AzureOperationsExecutor
from src.workflows.incident_resolution.mcp_receipt_trust import canonical_subject_v1
from src.workflows.incident_resolution.operation_dispatch_ledger import OperationAlreadyDispatchedError
from src.workflows.incident_resolution.vm_start_approval_binding import CheckpointApprovedVmStartBindingReader
from src.workflows.incident_resolution.vm_start_foundry_binding import GovernedVmStartRoute
from tests.review import test_vm_start_dispatch_inventory as inventory
from tests.workflows.incident_resolution import test_azure_mcp_approval_guard as guard


def deployment():
    doc = inventory.deployment_document("a")
    doc["project_endpoint"] = "https://offline.services.ai.azure.com/api/projects/customer-a"
    return inventory.build_foundry_deployment_configuration(inventory.environment(doc))


def setup_case(folder):
    dep = deployment()
    scope, root, cp, op = inventory.evidence(dep)
    (folder / "checkpoints").mkdir()
    for doc in (root, cp):
        inventory.write_cp(folder, doc)
    store, approvals, path = inventory.stores(folder, scope)
    inventory.prepare(store, approvals, decision="approve")
    job = store.claim_next(worker_id="original")
    store.claim_approval(approval_id=job.approval_id, worker_id="original", expected_attempt_count=1,
                         approval_store=approvals, approved=True)
    return dep, scope, path, op


def read_events(folder):
    file = folder / "calls"
    return file.read_text().splitlines() if file.exists() else []


def event(folder, value):
    with (folder / "calls").open("a", encoding="ascii") as log:
        log.write(value + "\n")
        log.flush()
        os.fsync(log.fileno())


class Outbox:
    def __init__(self, folder):
        self.folder = folder

    def insert_once(self, key, raw):
        with (self.folder / "outbox").open("xb") as stream:
            stream.write(raw)


def run_writer(folder, cut):
    dep = deployment()
    scope, _, cp, op = inventory.evidence(dep)
    store, approvals, path = inventory.stores(folder, scope)
    binding = dep.write_binding
    state = cp["state"]["procedure_runtime_state"]
    raw = guard._verified_vm_start_request().model_dump(mode="json")
    raw.update(operation_id=op, workflow_id=state["workflow_id"], approval_id=state["approval_id"],
               alert_id=state["alert_id"], procedure_id=state["procedure"]["id"],
               procedure_version=state["procedure"]["version"], step_id=state["step"]["id"],
               target_resource=state["step"]["target_resource"], resolved_parameters=state["resolved_parameters"])
    request = guard.VerifiedAzureOperationRequest.model_validate(raw)
    args = {"subscription": "sub", "resource-group": "group", "vm-name": "vm", "power-action": "start"}
    response, native = guard._first_approval_response(raw_server_label=binding.server_label, raw_arguments=args)

    class Checkpoints:
        async def load(self, checkpoint_id):
            return SimpleNamespace(**json.loads((folder / "checkpoints" / (checkpoint_id + ".json")).read_bytes()))

    class Transport(guard._FakeAzureOperationsAgents):
        project_endpoint = dep.project_endpoint

        async def begin_azure_operations(self, prompt, *, agent_definition, single_attempt):
            assert single_attempt and agent_definition == binding.agent_definition
            event(folder, "begin")
            return await super().begin_azure_operations(prompt)

        async def continue_azure_operations(self, *, invocation, approval_request, approved):
            assert invocation is self.invocation and approval_request is native and approved is True
            event(folder, "send")
            if cut == "after_send":
                os._exit(74)
            return SimpleNamespace(response=self.final_response)

    from tests.test_foundry_backend_attestor import setup
    pins = setup().job
    write = dict(agent_name=binding.agent_definition.name, agent_version=binding.agent_definition.version,
                 server_label=binding.server_label, revision="offline-r1", image="sha256:" + "4"*64)
    pub = GovernorAttestationPublisher(outbox=Outbox(folder), project_endpoint=dep.project_endpoint,
        installation_id="b" if cut == "foreign" else "a", backend_pins={"compute_vm_power-state": pins.backend,
        "group_list": pins.backend}, attestor_pin=pins.attestor, fingerprint_key=b"k"*32,
        deployment_pins={"group_list": write, "compute_vm_power-state": write})

    if cut == "before_send":
        record = store.record_write_pause
        def crash_after_commit(pause):
            record(pause)
            os._exit(73)
        store.record_write_pause = crash_after_commit
    elif cut == "ambiguous":
        class LostCommitAck(sqlite3.Connection):
            def commit(self):
                super().commit()
                raise TimeoutError("lost commit acknowledgement")
        def connect():
            conn = sqlite3.connect(path, factory=LostCommitAck)
            conn.execute("PRAGMA foreign_keys=ON")
            return conn
        store._connect = connect

    executor = AzureOperationsExecutor(agents=Transport(response), operation_dispatch_ledger=inventory.SqliteOperationDispatchLedger(path),
        vm_start_route=GovernedVmStartRoute(binding, CheckpointApprovedVmStartBindingReader(
            store=approvals, checkpoint_storage=Checkpoints())), execution_store=store, attestation_publisher=pub)
    asyncio.run(executor.handle(request, AsyncMock()))


@pytest.mark.parametrize(("cut", "exitcode", "sends"), [("before_send", 73, 0), ("after_send", 74, 1)])
def test_reopen_in_another_process_keeps_the_pause_and_cannot_send_again(tmp_path, cut, exitcode, sends):
    dep, scope, path, op = setup_case(tmp_path)
    worker = multiprocessing.get_context("spawn").Process(target=run_writer, args=(tmp_path, cut))
    worker.start()
    try:
        worker.join(45)
        assert worker.exitcode == exitcode
    finally:
        if worker.is_alive():
            worker.kill()
            worker.join()
        worker.close()
    args = dict(database=path, checkpoints=tmp_path / "checkpoints", consumer=scope, vm_start_deployment=dep)
    row, = inventory.sqlite_inventory_page(**args)["executions"]
    obs, = row["vm_start_pauses"]["observations"]
    assert obs["operation_id"] == op and obs["pause_response_id"] and obs["mcp_request_id"]
    expected = {"subscription":"sub", "resource-group":"group", "vm-name":"vm", "power-action":"start"}
    assert obs["arguments_hmac"] == fingerprint(b"k"*32, "arguments", canonical_subject_v1(expected))
    assert row["vm_start_dispatch"]["status"] == "dispatch_attributed_effect_unconfirmed"
    assert row["resolution_receipt"]["status"] == row["rejection_receipt"]["status"] == "absent"
    with pytest.raises(OperationAlreadyDispatchedError):
        run_writer(tmp_path, "replay")
    assert read_events(tmp_path) == ["begin"] + ["send"] * sends
    assert not (tmp_path / "outbox").exists()


def test_ambiguous_commit_is_visible_without_sending(tmp_path):
    dep, scope, path, op = setup_case(tmp_path)
    with pytest.raises(TimeoutError, match="lost commit"):
        run_writer(tmp_path, "ambiguous")
    with closing(sqlite3.connect(path)) as db:
        raw, digest = db.execute("SELECT record_json, record_sha256 FROM incident_write_pauses").fetchone()
    pause = WritePause.decode(raw, digest)
    assert pause.operation_id == op and json.loads(raw)["installation_id"] == "a"
    store, _, _ = inventory.stores(tmp_path, scope)
    with pytest.raises(sqlite3.IntegrityError):
        store.record_write_pause(pause)
    with pytest.raises(sqlite3.IntegrityError):
        store.record_write_pause(replace(pause, pause_response_id="different"))
    with pytest.raises(ValueError, match="different release"):
        store.record_write_pause(replace(pause, installation_id="b"))
    with pytest.raises(OperationAlreadyDispatchedError):
        run_writer(tmp_path, "replay")
    assert read_events(tmp_path) == ["begin"] and not (tmp_path / "outbox").exists()


def test_foreign_governor_fails_before_claim_and_success_preserves_final_outbox(tmp_path):
    dep, scope, path, op = setup_case(tmp_path)
    with pytest.raises(ValueError, match="installation"):
        run_writer(tmp_path, "foreign")
    assert read_events(tmp_path) == []
    run_writer(tmp_path, "success")
    job = json.loads((tmp_path / "outbox").read_bytes())
    assert job["operation"]["operation_id"] == op and job["operation"]["response_id"] == "resp-final-001"
    assert read_events(tmp_path) == ["begin", "send"]
    with closing(sqlite3.connect(path)) as db, db:
        raw, = db.execute("SELECT record_json FROM incident_write_pauses").fetchone()
        altered = replace(WritePause.decode(raw, hashlib.sha256(raw.encode()).hexdigest()), installation_id="other").encode()
        db.execute("UPDATE incident_write_pauses SET record_json=?, record_sha256=?",
                   (altered, hashlib.sha256(altered.encode()).hexdigest()))
    row, = inventory.sqlite_inventory_page(database=path, checkpoints=tmp_path / "checkpoints",
        consumer=scope, vm_start_deployment=dep)["executions"]
    assert row["vm_start_pauses"] == {"status": "review_required"}
