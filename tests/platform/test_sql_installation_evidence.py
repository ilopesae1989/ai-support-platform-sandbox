"""Offline acceptance using independently constructed installation fixtures."""
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from uuid import NAMESPACE_DNS, uuid5

TOOL = Path(__file__).resolve().parents[2] / "platform/azure-sql/evidence/verify_installation.py"


def hashed(obj):
    return sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(obj, indent=2).encode()
    path.write_bytes(raw)
    return sha256(raw).hexdigest()


def fixture(root, name, planned=None):
    migration_id = "e3_knowledge_recovery_v1"
    subscription = str(uuid5(NAMESPACE_DNS, "subscription." + name))
    group = f"/subscriptions/{subscription}/resourceGroups/example"
    profile = dict(installation_id=name, database_resource_id=group+"/providers/Microsoft.Sql/servers/example/databases/mock",
                   job_resource_id=group+"/providers/Microsoft.App/jobs/example-"+name,
                   migration_client_id=str(uuid5(NAMESPACE_DNS, "migration."+name)),
                   runtime_client_id=str(uuid5(NAMESPACE_DNS, "runtime."+name)),
                   image="example.invalid/migration@sha256:"+hashed(name))
    target = dict(installation_id=name, database_id=profile["database_resource_id"],
                  runtime_client_id=profile["runtime_client_id"])
    migration = {key:value for key,value in profile.items() if key != "runtime_client_id"}
    migration["migration_id"] = migration_id
    release = hashed(migration)
    policy = dict(migration=migration_id, recovery_table="recoveries", events_table="events",
                  recovery_read=["id"],events_read=["id"],recovery_insert=True)
    access = dict(target=dict(target, migration_manifest=release),policy=policy)
    selector = dict(target=target,migration_id="e3_passage_selector_receipts_v1",
                    table="dbo.e3_passage_selector_receipts",runtime_privileges=["SELECT","INSERT"])
    docs = dict(migration_manifest=migration, runtime_access=access, selector_receipt_manifest=selector)
    if planned is not None:
        docs = planned
        migration, access, selector = (docs[key] for key in ("migration_manifest", "runtime_access", "selector_receipt_manifest"))
        release = hashed(migration)
        policy = access["policy"]
    evidence = root / "evidence"
    for role, doc in docs.items():
        write(evidence / (role+".json"), doc)
    schema = hashed(["schema",name])
    contract = hashed(access)
    job = "example-"+name+"-run"
    sql = dict(release=release,estado="instalada",estado_azure="Succeeded",ejecucion=job,
               correlacion="mock-"+name,esquema={"huella":schema})
    installs = dict(manifiesto=migration,manifiesto_sha256=release,recibo_sql=sql,
                    resultado="MIGRACION_PR9_DESDE_UAMI_Y_SEGUNDO_PASE_VERIFICADOS",
                    azure=dict(ejecucion=job,estado_azure="Succeeded",plantilla_verificada=True),
                    acuse_arm=dict(nombre=job,http=200),segundo_pase=dict(estado="VERSION_INSTALADA_RECONOCIDA",
                    misma_correlacion=True,jobs_iniciados=0,ddl=0,esquema_releido=sql["esquema"]))
    rec, sel = {}, {}
    def receipt(group, role, obj):
        return write(evidence/group/(role+".json"),obj)
    rec["instalacion"] = receipt("recovery","instalacion",installs)
    rec["medicion"] = receipt("recovery","medicion",dict(recibo_instalacion_sha256=rec["instalacion"],
          esquema_sha256=schema,job_arm=dict(cliente_sql=profile["runtime_client_id"])))
    rec["ensayo"] = receipt("recovery","ensayo",dict(recibo_previo_sha256=rec["medicion"],manifiesto_acceso=access,
          acceso_efectivo_restaurado=True,terraform=dict(contrato_sha256=contract),
          resultado="ACCESO_PR9_EN_TRANSACCION_Y_ROLLBACK_VERIFICADOS"))
    rights = dict(columnas={col:1 for col in policy["recovery_read"]},objeto=dict(INSERT=1, UPDATE=0, DELETE=0, ALTER=0, CONTROL=0))
    mark = dict(ensayo_sha256=rec["ensayo"],contrato_sha256=contract,migracion=sql["correlacion"],
                estado="instalado",esquema=schema,acl_instalada=hashed(rights),correlacion="finish-"+name)
    rec["promocion"] = receipt("recovery","promocion",dict(ensayo_sha256=rec["ensayo"],
          resultado="ACCESO_PR9_PROMOVIDO_Y_RELEIDO",correlacion_propuesta=mark["correlacion"],
          terraform=dict(contrato_sha256=contract),sesiones=dict(relectura=2,escritora=1),
          relectura_independiente=dict(estado="ACCESO_INSTALADO_VERIFICADO",sesion=2,marca=mark,
          acl_sha256=hashed(rights),permisos={policy["recovery_table"]:rights,policy["events_table"]:dict(columnas={col:1 for col in policy["events_read"]})})))
    delegated = dict(review_manifest=selector,migration_client_id=profile["migration_client_id"],
                     migration_job_id=profile["job_resource_id"],migration_image=profile["image"])
    batch = dict(rollback=1,error_sql=None,profundidad_final=0,xact_state_final=0)
    snapshot = {"catalogo": {"objeto_padre": 40, "principal_runtime": 8, "objeto_destino": None}}
    sel["reversion"] = receipt("selector","reversion",dict(antes=snapshot,despues=snapshot,lote=dict(batch,objeto_final=None),
          terraform=dict(manifiesto=selector)))
    sel["delegacion"] = receipt("selector","delegacion",dict(antes=snapshot,despues=snapshot,recibo_sha256=sel["reversion"],
          lote=dict(batch,tabla_final=None,modulo_final=None,principal_interno_final=None),terraform=dict(manifiesto=delegated)))
    sel["plan"] = receipt("selector","plan",dict(recibo_sha256=sel["delegacion"],release=dict(
          manifiesto_sha256=hashed(delegated),table=selector["table"],database_resource_id=target["database_id"])))
    catalog = dict(objeto=100,delegacion_retirada=True)
    probe = dict(promotion=hashed([name,"promotion"]),probe=hashed([name,"probe"]))
    sel["medicion"] = receipt("selector","medicion",dict(resultado="ACCESO_AL_DIARIO_DEL_SELECTOR_VERIFICADO_DESDE_LA_UAMI",
          recibo_sha256=probe["promotion"],paquete_sha256=probe["probe"],sql_antes=catalog,sql_despues=catalog,
          identidad_arm=dict(uami_asignada=True,client_id_verificado=True),escrituras_sql=0,jobs_iniciados=0,
          terraform_apply=0,inferencias_solicitadas=0,medicion=dict(objeto=100,base_coincide=True,
          alias_y_tipo_coinciden=True,sid_principal_coincide=True,sid_sesion_coincide=True,sid_original_coincide=True,
          rollback_confirmado=True,permisos=dict(SELECT=1,INSERT=1,UPDATE=0,DELETE=0,ALTER=0,CONTROL=0))))
    anchors = dict(schema_version="e3-sql-custody-v1",target=profile,manifests={k:hashed(v) for k,v in docs.items()},
                   receipts=dict(recovery=rec,selector=sel),selector_attestation=probe)
    write(root/"anchors.json",anchors)
    return anchors


class InstallationEvidence(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.a = self.root/"a"
        self.b = self.root/"b"
        self.anchors = fixture(self.a,"example-a")
        self.other = fixture(self.b,"example-b")

    def read(self, root, success=False):
        result = subprocess.run([sys.executable,"-I",str(TOOL),"--anchors",str(root/"anchors.json"),
                                 "--evidence",str(root/"evidence")],capture_output=True,check=False,text=True)
        self.assertEqual(result.returncode,0 if success else 1,result.stderr)
        if success:
            return json.loads(result.stdout)
        self.assertEqual(result.stdout,"")
        self.assertIn("Evidence rejected:",result.stderr)

    def test_each_installation_and_repeat(self):
        for root, name in [(self.a,"example-a"),(self.b,"example-b")]:
            result = self.read(root,True)
            self.assertEqual(result["installation_id"],name)
            self.assertEqual(result["receipt_count"],8)
            self.assertEqual(result,self.read(root,True))

    def test_swap_one_family(self):
        for family in ("recovery","selector"):
            with self.subTest(family=family):
                fixture(self.a,"example-a")
                shutil.copytree(self.b/"evidence"/family,self.a/"evidence"/family,dirs_exist_ok=True)
                self.read(self.a)
                self.anchors["receipts"][family]=self.other["receipts"][family]
                write(self.a/"anchors.json",self.anchors)
                self.read(self.a)
                self.anchors=fixture(self.a,"example-a")

    @unittest.skipUnless(shutil.which("terraform"), "Terraform is required to exercise the three producer modules")
    def test_receipts_match_planned_outputs(self):
        def planned_output(module, values, output):
            (module / "fixture.tfvars.json").write_text(json.dumps(values), encoding="utf-8")
            env = {k:v for k,v in os.environ.items() if not k.startswith(("TF_", "ARM_", "AZURE_"))}
            env["CHECKPOINT_DISABLE"] = "1"

            def terraform(*args):
                return subprocess.run(["terraform", *args], cwd=module, env=env, check=True,
                                      capture_output=True, timeout=60).stdout

            terraform("init", "-backend=false", "-input=false")
            terraform("plan", "-refresh=false", "-lock=false", "-input=false",
                      "-var-file=fixture.tfvars.json", "-out=out.tfplan")
            doc = json.loads(terraform("show", "-json", "out.tfplan"))
            self.assertFalse(doc.get("resource_changes") or doc.get("resource_drift") or doc.get("errored"))
            self.assertTrue(all(c["status"] == "pass" for c in doc.get("checks", [])))
            return doc["planned_values"]["outputs"][output]["value"]

        for root, name, anchors in ((self.a, "example-a", self.anchors), (self.b, "example-b", self.other)):
            with self.subTest(installation=name):
                modules = root / "modules"
                shutil.copytree(TOOL.parents[1], modules, ignore=shutil.ignore_patterns(".terraform", "__pycache__"))
                profile = anchors["target"]
                target = dict(installation_id=name, database_id=profile["database_resource_id"],
                              runtime_client_id=profile["runtime_client_id"])
                migration = planned_output(modules / "promotions/e3_knowledge_recovery_v1",
                                           {k:v for k,v in profile.items() if k != "runtime_client_id"}, "migration_manifest")
                access = planned_output(modules / "security/e3_knowledge_recovery_access_v1",
                                        {"target":dict(target, migration_manifest=hashed(migration))}, "runtime_access")
                selector = planned_output(modules / "promotions/e3_passage_selector_receipts_v1",
                                          {"target":target}, "selector_receipt_manifest")
                fixture(root, name, dict(migration_manifest=migration, runtime_access=access, selector_receipt_manifest=selector))
                self.assertEqual(self.read(root, True), self.read(root, True))

    def test_changed_bytes(self):
        path=self.a/"evidence/recovery/promocion.json"
        path.write_bytes(path.read_bytes()+b" ")
        self.read(self.a)

    def test_excess_privilege_with_updated_digest(self):
        path=self.a/"evidence/selector/medicion.json"
        data=json.loads(path.read_bytes())
        data["medicion"]["permisos"]["UPDATE"]=1
        self.anchors["receipts"]["selector"]["medicion"]=write(path,data)
        write(self.a/"anchors.json",self.anchors)
        self.read(self.a)

    def test_missing_receipt(self):
        (self.a/"evidence/selector/plan.json").unlink()
        self.read(self.a)

    def test_require_observed_catalog_on_both_rehearsals(self):
        baseline = {"objeto_padre": 40, "principal_runtime": 8, "objeto_destino": None}
        cases = [
            ({}, {}),
            ({"catalogo": {}}, {"catalogo": {}}),
            ({"catalogo": dict(baseline, objeto_destino=90)}, {"catalogo": dict(baseline, objeto_destino=90)}),
            ({"catalogo": dict(baseline, principal_runtime=False)}, {"catalogo": dict(baseline, principal_runtime=False)}),
            ({"catalogo": dict(baseline, observation=1)}, {"catalogo": dict(baseline, observation=True)}),
        ]
        directory = self.a / "evidence" / "selector"
        for role in ("reversion", "delegacion"):
            for before, after in cases:
                with self.subTest(role=role, before=before, after=after):
                    anchors = fixture(self.a, "example-a")
                    pins = anchors["receipts"]["selector"]
                    previous = None
                    for name in ("reversion", "delegacion", "plan"):
                        path = directory / (name + ".json")
                        report = json.loads(path.read_bytes())
                        if name == role:
                            report.update(antes=before, despues=after)
                        if previous is not None:
                            report["recibo_sha256"] = previous
                        previous = pins[name] = write(path, report)
                    write(self.a / "anchors.json", anchors)
                    self.read(self.a)

    def test_foreign_promotion_reference(self):
        self.anchors["selector_attestation"]["promotion"]=self.other["selector_attestation"]["promotion"]
        write(self.a/"anchors.json",self.anchors)
        self.read(self.a)

    def test_substituted_manifest(self):
        shutil.copyfile(self.b/"evidence/runtime_access.json",self.a/"evidence/runtime_access.json")
        self.read(self.a)

    def test_ambiguous_evidence(self):
        path=self.a/"evidence/selector/plan.json"
        raw=path.read_bytes().replace(b'{',b'{"release":null,',1)
        self.anchors["receipts"]["selector"]["plan"]=sha256(raw).hexdigest()
        path.write_bytes(raw)
        write(self.a/"anchors.json",self.anchors)
        self.read(self.a)


if __name__ == "__main__":
    unittest.main()
