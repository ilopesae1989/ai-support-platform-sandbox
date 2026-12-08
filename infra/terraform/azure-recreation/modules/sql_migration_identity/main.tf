terraform {
  required_providers {
    azapi = { source = "azure/azapi" }
  }
}

variable "name" {
  type = string
}

variable "resource_group_id" {
  type = string
}

variable "location" {
  type = string
}

variable "installation_id" {
  type = string
}

resource "azapi_resource" "this" {
  type      = "Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31"
  parent_id = var.resource_group_id
  name      = var.name
  location  = var.location
  body      = {}
  tags = {
    installation = var.installation_id
    managedBy    = "terraform"
    product      = "ai-support-platform"
    purpose      = "sql-schema-migrations"
  }
  response_export_values = ["properties.clientId", "properties.principalId", "properties.tenantId"]
}
