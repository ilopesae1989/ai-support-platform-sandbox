locals {
  reviewer_agent_scope    = "${var.ref_foundry_res_14_id}/agents/agent-reviewer-sbx"
  reviewer_consumer_guid  = "eed3b665-ab3a-47b6-8f48-c9382fb1dad6"
  reviewer_role_namespace = "/subscriptions/${var.subscription_id}/providers/Microsoft.Authorization/roleDefinitions"
}

resource "azapi_resource" "reviewer_responses_write_definition" {
  type      = "Microsoft.Authorization/roleDefinitions@2022-04-01"
  parent_id = "/subscriptions/${var.subscription_id}"
  name      = uuidv5("url", lower("https://management.azure.com${var.ref_foundation_res_4_id}/customroles/reviewer-responses-write-v1"))
  body = {
    properties = {
      roleName         = "AI Support Platform - Reviewer Responses Write - Sandbox A"
      type             = "CustomRole"
      description      = "Crear respuestas en el recorrido de Reviewer v4 del sandbox A."
      assignableScopes = [var.ref_foundation_res_4_id]
      permissions = [{
        actions    = []
        notActions = []
        dataActions = [
          "Microsoft.CognitiveServices/accounts/AIServices/responses/write",
          "Microsoft.CognitiveServices/accounts/AIServices/agents/read",
        ]
        notDataActions = []
      }]
    }
  }
}

resource "azapi_resource" "reviewer_responses_write_assignment" {
  type      = "Microsoft.Authorization/roleAssignments@2022-04-01"
  parent_id = var.ref_foundry_res_14_id
  name      = uuidv5("url", lower(join("|", [var.ref_foundry_res_14_id, var.ref_identities_res_7_principal_id, azapi_resource.reviewer_responses_write_definition.id])))
  body = {
    properties = {
      principalId      = var.ref_identities_res_7_principal_id
      principalType    = "ServicePrincipal"
      roleDefinitionId = azapi_resource.reviewer_responses_write_definition.id
    }
  }
}

resource "azapi_resource" "reviewer_endpoint_consumer_assignment" {
  type      = "Microsoft.Authorization/roleAssignments@2022-04-01"
  parent_id = local.reviewer_agent_scope
  name      = uuidv5("url", lower(join("|", [local.reviewer_agent_scope, local.reviewer_consumer_guid, var.ref_identities_res_7_principal_id])))
  body = {
    properties = {
      principalId      = var.ref_identities_res_7_principal_id
      principalType    = "ServicePrincipal"
      roleDefinitionId = "${local.reviewer_role_namespace}/${local.reviewer_consumer_guid}"
    }
  }
}
