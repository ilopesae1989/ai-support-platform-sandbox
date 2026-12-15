"""Read-only custody and target checks for the two E3 SQL evidence chains."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
from uuid import UUID

ROLES = {
    "recovery": ("instalacion", "medicion", "ensayo", "promocion"),
    "selector": ("reversion", "delegacion", "plan", "medicion"),
}
MANIFESTS = ("migration_manifest", "runtime_access", "selector_receipt_manifest")


def require(ok, label):
    if not ok:
        raise ValueError(label)


def unique_pairs(items):
    result = {}
    for key, value in items:
        require(key not in result, "duplicate JSON member")
        result[key] = value
    return result


def decode(raw):
    obj = json.loads(raw, object_pairs_hook=unique_pairs)
    require(isinstance(obj, dict), "expected a JSON object")
    return obj


def digest(raw):
    return sha256(raw).hexdigest()


def manifest_hash(manifest):
    raw = json.dumps(manifest, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    return digest(raw.encode("ascii"))


def read_checked(path, pin):
    raw = path.read_bytes()
    require(digest(raw) == pin, "custody digest differs for " + path.name)
    return decode(raw)


def read_chain(root, name, pins):
    require(set(pins) == set(ROLES[name]), name + " receipt roles")
    return {role: read_checked(root / name / (role + ".json"), pins[role]) for role in ROLES[name]}


def verify_targets(profile, migration, access, selector):
    for field in ("installation_id", "database_resource_id", "migration_client_id", "job_resource_id", "image"):
        require(isinstance(profile[field], str) and profile[field] and migration[field] == profile[field],
                "recovery target " + field)
    require(UUID(profile["migration_client_id"]) != UUID(profile["runtime_client_id"]), "separate SQL identities")
    target = dict(installation_id=profile["installation_id"], database_id=profile["database_resource_id"],
                  runtime_client_id=profile["runtime_client_id"])
    require(selector["target"] == target, "selector target")
    require(access["target"] == dict(target, migration_manifest=manifest_hash(migration)), "runtime access target")
    require(migration["migration_id"] == access["policy"]["migration"] == "e3_knowledge_recovery_v1",
            "recovery migration")
    require(selector["migration_id"] == "e3_passage_selector_receipts_v1"
            and selector["table"] == "dbo.e3_passage_selector_receipts"
            and selector["runtime_privileges"] == ["SELECT", "INSERT"], "selector contract")


def verify_recovery(reports, pins, migration, access):
    installed, measured, tested, promoted = (reports[key] for key in ROLES["recovery"])
    sql = installed["recibo_sql"]
    release = manifest_hash(migration)
    require(installed["manifiesto"] == migration and installed["manifiesto_sha256"] == sql["release"] == release,
            "installed recovery manifest")
    job = sql["ejecucion"]
    require(job.startswith(migration["job_resource_id"].rsplit("/", 1)[-1] + "-") and
            job == installed["azure"]["ejecucion"] == installed["acuse_arm"]["nombre"] and
            sql["estado"] == "instalada" and installed["azure"]["estado_azure"] == "Succeeded",
            "recovery migration job")
    require(measured["recibo_instalacion_sha256"] == pins["instalacion"] and
            measured["job_arm"]["cliente_sql"] == access["target"]["runtime_client_id"], "measured recovery target")
    contract = manifest_hash(access)
    require(tested["recibo_previo_sha256"] == pins["medicion"] and tested["manifiesto_acceso"] == access
            and tested["terraform"]["contrato_sha256"] == contract and tested["acceso_efectivo_restaurado"] is True,
            "recovery rehearsal")
    final = promoted["relectura_independiente"]
    mark = final["marca"]
    require(promoted["ensayo_sha256"] == mark["ensayo_sha256"] == pins["ensayo"] and
            mark["contrato_sha256"] == promoted["terraform"]["contrato_sha256"] == contract and
            mark["migracion"] == sql["correlacion"] and mark["estado"] == "instalado" and
            final["estado"] == "ACCESO_INSTALADO_VERIFICADO" and
            final["sesion"] == promoted["sesiones"]["relectura"] != promoted["sesiones"]["escritora"],
            "recovery promotion and independent read")


    second = installed["segundo_pase"]
    require(installed["resultado"] == "MIGRACION_PR9_DESDE_UAMI_Y_SEGUNDO_PASE_VERIFICADOS"
            and installed["acuse_arm"]["http"] == 200 and installed["azure"]["plantilla_verificada"] is True
            and sql["estado_azure"] == "Succeeded" and second["estado"] == "VERSION_INSTALADA_RECONOCIDA"
            and second["misma_correlacion"] is True and second["jobs_iniciados"] == second["ddl"] == 0
            and second["esquema_releido"] == sql["esquema"], "recovery second pass")
    require(measured["esquema_sha256"] == mark["esquema"] == sql["esquema"]["huella"]
            and mark["acl_instalada"] == final["acl_sha256"] and mark["correlacion"] == promoted["correlacion_propuesta"]
            and tested["resultado"] == "ACCESO_PR9_EN_TRANSACCION_Y_ROLLBACK_VERIFICADOS"
            and promoted["resultado"] == "ACCESO_PR9_PROMOVIDO_Y_RELEIDO", "recovery access chain")
    policy = access["policy"]
    for table, columns in (("recovery_table", "recovery_read"), ("events_table", "events_read")):
        rights = final["permisos"][policy[table]]
        require(all(rights["columnas"][col] == 1 for col in policy[columns]), "recovery column access")
    rights = final["permisos"][policy["recovery_table"]]["objeto"]
    require(rights["INSERT"] == int(policy["recovery_insert"])
            and all(rights[key] == 0 for key in ("UPDATE", "DELETE", "ALTER", "CONTROL")), "recovery privileges")


def verify_selector(reports, anchors, profile, manifest):
    rollback, delegation, plan, measured = (reports[key] for key in ROLES["selector"])
    pins = anchors["receipts"]["selector"]
    delegated = delegation["terraform"]["manifiesto"]
    require(rollback["terraform"]["manifiesto"] == delegated["review_manifest"] == manifest, "selector manifests")
    require(delegation["recibo_sha256"] == pins["reversion"] and plan["recibo_sha256"] == pins["delegacion"],
            "selector receipt chain")
    require(delegated["migration_client_id"] == profile["migration_client_id"] and
            delegated["migration_job_id"] == profile["job_resource_id"] and delegated["migration_image"] == profile["image"],
            "selector migration target")
    release = plan["release"]
    require(release["manifiesto_sha256"] == manifest_hash(delegated) and
            release["database_resource_id"] == profile["database_resource_id"] and release["table"] == manifest["table"],
            "selector planned release")
    for report in (rollback, delegation):
        batch = report["lote"]
        before = report["antes"]
        catalog = before["catalogo"]
        for field in ("objeto_padre", "principal_runtime"):
            require(type(catalog[field]) is int and catalog[field] > 0, "selector catalog " + field)
        require(catalog["objeto_destino"] is None, "selector table already present at rehearsal")
        require(manifest_hash(before) == manifest_hash(report["despues"]), "selector catalog changed on rollback")
        require(type(batch["rollback"]) in (int, bool) and batch["rollback"] == 1 and batch["error_sql"] is None
                and batch["profundidad_final"] == batch["xact_state_final"] == 0,
                "selector rehearsal rollback")
    for key, field in (("promotion", "recibo_sha256"), ("probe", "paquete_sha256")):
        pin = anchors["selector_attestation"][key]
        require(re.fullmatch("[0-9a-f]{64}", pin) and measured[field] == pin, "selector attestation " + key)
    require(rollback["lote"]["objeto_final"] is None and all(delegation["lote"][item] is None
            for item in ("tabla_final", "modulo_final", "principal_interno_final")), "selector rollback objects")
    require(measured["resultado"] == "ACCESO_AL_DIARIO_DEL_SELECTOR_VERIFICADO_DESDE_LA_UAMI"
            and all(measured[field] == 0 for field in
                    ("escrituras_sql", "jobs_iniciados", "terraform_apply", "inferencias_solicitadas")),
            "selector probe outcome")
    before = measured["sql_antes"]
    measurement = measured["medicion"]
    require(before == measured["sql_despues"] and before["delegacion_retirada"] is True and
            measurement["objeto"] == before["objeto"] and measured["identidad_arm"] ==
            {"uami_asignada": True, "client_id_verificado": True}, "selector runtime identity and catalog")
    flags = ("base_coincide", "alias_y_tipo_coinciden", "sid_principal_coincide", "sid_sesion_coincide",
             "sid_original_coincide", "rollback_confirmado")
    require(all(measurement[k] is True for k in flags), "selector session")
    require(measurement["permisos"] == dict(SELECT=1, INSERT=1, UPDATE=0, DELETE=0, ALTER=0, CONTROL=0),
            "selector permissions")


def verify(installation, root):
    require(installation["schema_version"] == "e3-sql-custody-v1", "custody format")
    pins = installation["receipts"]
    require(set(pins) == set(ROLES), "receipt families")
    expected = installation["manifests"]
    require(set(expected) == set(MANIFESTS), "manifest names")
    profile = installation["target"]
    manifests = []
    for name in MANIFESTS:
        obj = decode((root / (name + ".json")).read_bytes())
        require(manifest_hash(obj) == expected[name], "expected manifest " + name)
        manifests.append(obj)
    migration, access, selector = manifests
    verify_targets(profile, migration, access, selector)
    verify_recovery(read_chain(root, "recovery", pins["recovery"]), pins["recovery"], migration, access)
    verify_selector(read_chain(root, "selector", pins["selector"]), installation, profile, selector)
    return dict(result="verified", installation_id=profile["installation_id"], receipt_count=8,
                selector_promotion="referenced_by_runtime_probe", manifests=expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--anchors", required=True, type=Path, help="Trusted installation custody record")
    parser.add_argument("--evidence", required=True, type=Path, help="Private evidence directory")
    args = parser.parse_args()
    try:
        result = verify(decode(args.anchors.read_bytes()), args.evidence)
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as error:
        print("Evidence rejected:", error, file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
