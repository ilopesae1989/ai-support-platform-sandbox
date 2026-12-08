terraform {
  required_version = ">= 1.5, < 2.0"
}

variable "target" {
  description = "Installation, Azure SQL database and SQL runtime identity for the recovery store."
  type = object({
    installation_id    = string
    database_id        = string
    runtime_client_id  = string
    migration_manifest = string
  })
  nullable = false

  validation {
    condition = (
      can(regex("^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$", var.target.installation_id)) &&
      can(regex("(?i)^/subscriptions/[0-9a-f-]+/resourceGroups/[^/]+/providers/Microsoft[.]Sql/servers/[^/]+/databases/[^/]+$", var.target.database_id)) &&
      can(regex("(?i)^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", var.target.runtime_client_id)) &&
      can(regex("^[0-9a-f]{64}$", var.target.migration_manifest))
    )
    error_message = "Supply the installation, a full SQL database resource ID, a runtime client UUID and the installed manifest SHA-256."
  }
}

output "runtime_access" {
  description = "Versioned recovery-store permission requirements bound to this installation."
  value = {
    target        = var.target
    policy        = jsondecode(file("${path.module}/politica.json"))
    policy_sha256 = filesha256("${path.module}/politica.json")
  }
}
