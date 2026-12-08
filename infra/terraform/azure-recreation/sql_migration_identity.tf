variable "sql_migration_identity" {
  description = "Deployment identity for SQL schema migrations in this installation."
  type = object({
    name            = string
    location        = string
    installation_id = string
  })
  nullable = false
  default = {
    name            = "id-sql-migration-icenter-sbx"
    location        = "northeurope"
    installation_id = "icenter-sandbox-a"
  }
}

module "sql_migration_identity" {
  source            = "./modules/sql_migration_identity"
  name              = var.sql_migration_identity.name
  resource_group_id = module.foundation.res_3_id
  location          = var.sql_migration_identity.location
  installation_id   = var.sql_migration_identity.installation_id
}
