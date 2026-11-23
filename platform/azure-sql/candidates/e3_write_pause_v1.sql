-- Additive candidate for admitted VM Start. No adoption of historical claims.
SET XACT_ABORT ON;
BEGIN TRANSACTION;
CREATE TABLE dbo.incident_write_pauses (
    operation_id NVARCHAR(256) NOT NULL PRIMARY KEY REFERENCES dbo.operation_dispatch_claims(operation_id),
    execution_id NVARCHAR(128) COLLATE Latin1_General_100_BIN2 NOT NULL REFERENCES dbo.incident_executions(execution_id),
    record_sha256 CHAR(64) COLLATE Latin1_General_100_BIN2 NOT NULL,
    record_json NVARCHAR(MAX) NOT NULL CHECK (ISJSON(record_json) = 1 AND DATALENGTH(record_json) <= 32768)
);
CREATE INDEX IX_write_pauses_execution ON dbo.incident_write_pauses(execution_id, operation_id);
COMMIT TRANSACTION;
