import json

from agent_framework import (
    Executor,
    WorkflowContext,
    handler,
)

from ..knowledge_evidence import for_triage
from ..uncited_proposal import UncitedProcedureProposal, is_uncited_proposal
from ..passage_review import catalog_review_request, manual_review_request
from src.communication.context import (
    build_safe_communication_context,
)
from src.communication.context_state import (
    store_safe_communication_context,
)

from src.agents.foundry_agents import (
    FoundryAgents,
    InvalidTriageJson,
)
from src.agents.contracts import AlertTriageResult, EscalationInfo
from src.workflows.incident_resolution.models import (
    KnowledgeEnrichedAlertContext,
    TriagedAlertContext,
)



class AlertTriageExecutor(Executor):
    """
    Adaptador de workflow para el Alert Triage Agent.

    Responsabilidades:
    - recibir alerta + clasificación + conocimiento;
    - construir una petición controlada;
    - invocar agent-alert-triage-sbx mediante FoundryAgents;
    - recibir AlertTriageResult ya validado;
    - conservar toda la cadena cognitiva previa;
    - emitir TriagedAlertContext al siguiente executor.

    No ejecuta procedimientos.
    No ejecuta operaciones.
    No realiza HITL.
    No llama a MCP.
    No decide el routing del workflow.
    En el primer triaje aplica la política documental configurada por el workflow.
    """

    def __init__(
        self,
        agents: FoundryAgents,
        *,
        assess_preparation=None,
        knowledge_policy=None,
        review_policy=None,
        triage_definition=None,
    ) -> None:
        super().__init__(
            id="alert_triage"
        )

        self._agents = agents
        self._assess_preparation = assess_preparation
        self._knowledge_policy = knowledge_policy
        self._review_policy = review_policy
        self._triage_definition = triage_definition

    @handler
    async def triage_alert(
        self,
        context: KnowledgeEnrichedAlertContext,
        ctx: WorkflowContext[
            TriagedAlertContext
        ],
    ) -> None:
        catalog_guidance = ""
        if self._knowledge_policy is not None:
            knowledge, decision = for_triage(context.knowledge, getattr(context, "knowledge_evidence", None),
                                             context.alert.alert_id, self._knowledge_policy)
            context = context.model_copy(update={"knowledge": knowledge, "knowledge_evidence": decision})
            catalog_guidance = self._catalog_guidance(knowledge, decision, self._knowledge_policy)
        if getattr(self._review_policy, "catalog_reference_review", None):
            catalog_guidance += (
                "\nMantén separados los identificadores. document_id identifica el documento del catálogo. "
                "En source_documents copia únicamente documents[i].id de tu propia consulta de pasajes. "
                "Si solo conoces el identificador de catálogo, incluye source_documents=[] y explica la carencia."
            )
        prompt = self._build_prompt(context) + catalog_guidance

        evidence = None
        triage_error = None
        review_request = None
        uncited_proposal = None
        if self._assess_preparation is None:
            result = await self._agents.run_alert_triage(prompt)
        else:
            try:
                result, response = await self._agents.run_alert_triage_with_response(prompt)
            except InvalidTriageJson:
                triage_error = "invalid_json"
                result = AlertTriageResult(
                    alert_classification=context.classification.alert_classification,
                    technical_domain=context.classification.technical_domain,
                    affected_resource=context.alert.affected_resource,
                    affected_service=context.alert.service,
                    source_severity=context.alert.source_severity,
                    technical_summary="La respuesta de Triaje contiene JSON inválido. Revisar la alerta.",
                    corporate_criticality="unknown",
                    criticality_source="unknown",
                    procedure_found=False,
                    procedure_match="none",
                    execution_eligible=False,
                    knowledge_coverage="none",
                    recommended_next_step="manual_analysis",
                    escalation=EscalationInfo(required=False),
                    possible_false_positive="unknown",
                    confidence=0,
                )
            else:
                proposal = result
                result, evidence = self._assess_preparation(proposal, response, context.alert)
                if (evidence is None and self._triage_definition is not None and result == proposal
                        and is_uncited_proposal(proposal)
                        and not getattr(context.knowledge_evidence, "uncited_catalog_match", None)):
                    uncited_proposal = UncitedProcedureProposal.from_response(proposal, response, self._triage_definition)
                    result = uncited_proposal.manual_result(
                        source_severity=context.alert.source_severity, affected_resource=context.alert.affected_resource,
                        affected_service=context.alert.service,
                    )
                elif evidence is None:
                    review_request = manual_review_request(result, response, self._review_policy)
                elif not getattr(context.knowledge_evidence, "uncited_catalog_match", None):
                    review_request = catalog_review_request(
                        proposal, result, evidence, response, self._review_policy, context.alert,
                    )

        review_match = None
        if (self._knowledge_policy is not None and result.recommended_next_step == "knowledge_review"
                and not result.execution_eligible):
            review_match = getattr(context.knowledge_evidence, "uncited_catalog_match", None)
        triaged_context = TriagedAlertContext(
            alert=context.alert,
            classification=context.classification,
            knowledge=context.knowledge,
            triage=result,
            uncited_proposal=uncited_proposal,
            procedure_evidence=evidence,
            triage_error=triage_error,
            documentary_review_request=review_request,
            uncited_catalog_match=review_match,
        )

        safe_communication_context = (
            build_safe_communication_context(
                triaged_context
            )
        )

        store_safe_communication_context(
            ctx,
            safe_communication_context,
        )

        await ctx.send_message(
            triaged_context
        )

    @staticmethod
    def _catalog_guidance(knowledge, decision, policy):
        if not any(doc.catalog_step for doc in policy.documents):
            return ""
        links = []
        if decision.status == "cited":
            cited = {(doc.id, doc.version, digest) for doc, digest in zip(knowledge.documents, decision.passage_hashes)}
            for doc in policy.documents:
                if doc.catalog_step and (doc.document_id, doc.version, doc.snippet_sha256) in cited:
                    links.append({"document_id": doc.document_id, "document_version": doc.version,
                                  "catalog_step": doc.catalog_step.model_dump()})
        return (
            "\nReferencias de catálogo para los pasajes citados de Conocimiento:\n"
            + json.dumps(links, ensure_ascii=False, separators=(",", ":"))
            + "\nPara esos pasajes, document_id identifica la fuente. Si propones su procedimiento, "
              "usa el ID, nombre y versión de catalog_step. Una lista vacía indica que estos pasajes "
              "no aportan una identidad de catálogo. Justifica por separado la aplicabilidad al evento "
              "y la criticidad. Para cada pasaje utilizado de tu propia consulta, copia en "
              "source_documents el valor literal de documents[i].id. Si no puedes citarlo o "
              "solo conoces el ID del documento, registra la carencia en missing_context. "
              "Con source_documents vacío o sin identidad acreditada del procedimiento, "
              "devuelve execution_eligible=false, procedure_found=false, procedure=null, "
              "procedure_match=none y knowledge_coverage=none. En ese caso recomienda "
              "manual_analysis, salvo escalado documentado."
        )

    @staticmethod
    def _build_prompt(
        context: KnowledgeEnrichedAlertContext,
    ) -> str:
        alert = context.alert
        classification = context.classification
        knowledge = context.knowledge

        affected_resource = (
            classification.affected_resource
            or alert.affected_resource
            or "no especificado"
        )

        affected_service = (
            classification.affected_service
            or alert.service
            or "no especificado"
        )

        resource_type = (
            alert.resource_type
            or "no especificado"
        )

        source_severity = (
            alert.source_severity
            or "no especificada"
        )

        environment = (
            alert.environment
            or "no especificado"
        )

        operational_parameter_availability = {
            "subscription_id": (
                alert.subscription_id
                is not None
                and bool(
                    alert.subscription_id.strip()
                )
            ),

            "resource_group": (
                alert.resource_group
                is not None
                and bool(
                    alert.resource_group.strip()
                )
            ),

            "vm_name": (
                alert.vm_name
                is not None
                and bool(
                    alert.vm_name.strip()
                )
            ),

            "tenant_id": (
                alert.tenant_id
                is not None
                and bool(
                    alert.tenant_id.strip()
                )
            ),
        }

        available_operational_parameters = [
            parameter_name
            for parameter_name, available
            in operational_parameter_availability.items()
            if available
        ]

        missing_operational_parameters = [
            parameter_name
            for parameter_name, available
            in operational_parameter_availability.items()
            if not available
        ]

        available_operational_text = (
            ", ".join(
                available_operational_parameters
            )
            if available_operational_parameters
            else "ninguno"
        )

        missing_operational_text = (
            ", ".join(
                missing_operational_parameters
            )
            if missing_operational_parameters
            else "ninguno"
        )
        documents_text = (
            "\n".join(
                (
                    f"- {document.id or 'sin-id'}"
                    f" — {document.name}"
                    f" {document.version or ''}\n"
                    f"  {document.relevance_summary}"
                )
                for document in knowledge.documents
            )
            if knowledge.documents
            else (
                "No se ha encontrado información "
                "validada aplicable en la base "
                "de conocimiento corporativa."
            )
        )

        limitations_text = (
            "\n".join(
                f"- {limitation}"
                for limitation in knowledge.limitations
            )
            if knowledge.limitations
            else (
                "Ninguna limitación adicional "
                "documentada."
            )
        )

        knowledge_summary = (
            knowledge.knowledge_summary
            or "No disponible."
        )

        return f"""
Analiza la siguiente alerta:

Origen: {alert.source}
AlertId: {alert.alert_id}

Procedencia factual:
incident_origin: {alert.incident_origin}

Reglas de procedencia:
- incident_origin describe únicamente la procedencia factual del incidente.
- No concede autorización de ejecución.
- Utiliza esta señal únicamente para recuperación y razonamiento.
- La autorización operacional se valida posteriormente mediante capas deterministas Python.

Contexto factual normalizado:
environment: {environment}

Reglas del contexto factual normalizado:
- environment y la descripción de la incidencia proceden del NormalizedAlert tipado.
- Son hechos de contexto para recuperación y razonamiento.
- No conceden autorización operacional.
- Utiliza incident_origin y environment para evaluar la aplicabilidad documental cuando existan varios procedimientos.
- Un hecho explícitamente presente en esos campos puede considerarse disponible para evaluar aplicabilidad.
- No declares ese hecho ausente únicamente porque no esté repetido en la documentación recuperada.
- Si el procedimiento exige explícitamente una evidencia independiente, conserva esa exigencia como missing_context.

Nombre: {alert.name}
Severidad origen: {source_severity}
Recurso: {affected_resource}
Tipo de recurso: {resource_type}
Descripción: {alert.description}

Disponibilidad de contexto operacional tipado:

Parámetros disponibles:
{available_operational_text}

Parámetros no disponibles:
{missing_operational_text}

Reglas sobre este contexto:

- Esta sección indica exclusivamente disponibilidad.
- No contiene los valores operacionales autorizados.
- No inventes valores para ningún parámetro.
- No reconstruyas subscription_id, resource_group, vm_name ni tenant_id.
- La resolución de los valores exactos se realiza posteriormente
    mediante las capas deterministas Python.
- Utiliza esta información únicamente para determinar si el contexto
    requerido por el procedimiento está disponible.

Clasificación previa:
alert_classification: {classification.alert_classification}
technical_domain: {classification.technical_domain}
affected_resource: {affected_resource}
affected_service: {affected_service}

Conocimiento corporativo recuperado:

{documents_text}

Resumen del conocimiento:
{knowledge_summary}

Limitaciones de la recuperación:
{limitations_text}

Frontera de responsabilidad para execution_eligible:

- Evalúa si existe un procedimiento corporativo aplicable a la
    incidencia y si el contexto operacional requerido por dicho
    procedimiento está disponible.

- La autenticación y los permisos RBAC del backend de ejecución
    no forman parte de la cobertura documental del procedimiento.

- Si existe un procedimiento exacto que identifica la operación,
    sus parámetros requeridos y su criterio de verificación, no
    marques execution_eligible=false únicamente porque la
    documentación no describa credenciales o roles RBAC.

- La autorización técnica efectiva se valida posteriormente por
    las capas deterministas de seguridad y por el backend autorizado.

- La aprobación humana HITL tampoco es un prerrequisito disponible
    durante Triage. La aprobación se solicita posteriormente por el
    workflow, después de preparar el procedimiento y antes de la
    ejecución externa.

- No marques execution_eligible=false únicamente porque todavía no
    exista approval_id, ticket de aprobación, confirmación humana o
    evidencia de aprobación.

- Si el procedimiento exige aprobación humana antes de una operación
    WRITE, interpreta esa exigencia como una barrera posterior de
    ejecución gestionada por el workflow, no como missing_context de
    Triage.

- Un rechazo posterior del HITL impedirá la ejecución, pero no cambia
    que el procedimiento pueda ser exacto y elegible en esta etapa.

- Sí debes marcar execution_eligible=false cuando falte información
    operacional que el propio procedimiento necesite para determinar
    o parametrizar la operación, cuando exista un bloqueo explícito
    de política, cuando no se pueda determinar el paso aplicable o
    cuando el procedimiento no sea exacto.

- No inventes credenciales, permisos, parámetros ni precondiciones.

Clasifica la alerta utilizando exclusivamente los procedimientos
y matrices corporativas disponibles.

Devuelve únicamente la respuesta estructurada definida por tus
instrucciones.
""".strip()
