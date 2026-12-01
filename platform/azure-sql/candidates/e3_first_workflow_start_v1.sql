-- First execution of an admitted alert. Existing executions are never adopted by this DDL.
SET XACT_ABORT ON;
BEGIN TRY
    BEGIN TRANSACTION;
    IF OBJECT_ID(N'dbo.incident_workflow_starts') IS NOT NULL
        THROW 51001, 'incident_workflow_starts already exists; reconcile its contract.', 1;
    CREATE TABLE dbo.incident_workflow_starts (
        execution_id nvarchar(128) COLLATE Latin1_General_100_BIN2 NOT NULL
            PRIMARY KEY REFERENCES dbo.incident_executions(execution_id),
        conversation_id nvarchar(max) NOT NULL CHECK (DATALENGTH(conversation_id) > 0),
        queued_at_utc datetime2(7) NOT NULL DEFAULT SYSUTCDATETIME(),
        owner_token uniqueidentifier NULL,
        reserved_at_utc datetime2(7) NULL,
        outcome_at_utc datetime2(7) NULL,
        outcome_json nvarchar(max) NULL,
        CHECK ((owner_token IS NULL AND reserved_at_utc IS NULL) OR
               (owner_token IS NOT NULL AND reserved_at_utc IS NOT NULL)),
        CHECK ((outcome_at_utc IS NULL AND outcome_json IS NULL) OR
               (owner_token IS NOT NULL AND outcome_at_utc IS NOT NULL AND outcome_json IS NOT NULL
                AND ISJSON(outcome_json) = 1))
    );
    COMMIT TRANSACTION;
END TRY
BEGIN CATCH
    IF XACT_STATE() <> 0 ROLLBACK TRANSACTION;
    THROW;
END CATCH;
