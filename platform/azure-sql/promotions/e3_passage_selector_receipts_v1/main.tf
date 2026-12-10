terraform {
  required_version = ">= 1.5, < 2.0"
}

variable "target" {
  type = object({
    installation_id   = string
    database_id       = string
    runtime_client_id = string
  })
  nullable = false
  validation {
    condition = (
      can(regex("^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$", var.target.installation_id)) &&
      can(regex("(?i)^/subscriptions/[0-9a-f-]{36}/resourceGroups/[^/]+/providers/Microsoft[.]Sql/servers/[^/]+/databases/[^/]+$", var.target.database_id)) &&
      can(regex("(?i)^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", var.target.runtime_client_id))
    )
    error_message = "Supply the installation, a SQL database resource ID and the runtime identity client ID."
  }
}

output "selector_receipt_manifest" {
  value = {
    target             = var.target
    migration_id       = "e3_passage_selector_receipts_v1"
    table              = "dbo.e3_passage_selector_receipts"
    ddl_sha256         = filesha256("${path.module}/../../candidates/e3_passage_selector_receipts_v1.sql")
    reservation_table  = "dbo.e3_passage_review_events"
    runtime_privileges = ["SELECT", "INSERT"]
  }
}
