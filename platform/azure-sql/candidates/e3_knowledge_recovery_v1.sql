-- One recovery of a terminal Knowledge failure from the classified checkpoint.
-- The original first-start owner and original agent events remain intact.
SET XACT_ABORT ON;
BEGIN TRY
    BEGIN TRANSACTION;
    IF OBJECT_ID(N'dbo.e3_knowledge_recoveries') IS NOT NULL
        THROW 51001, 'Existing recovery table requires reconciliation.', 1;
    CREATE TABLE dbo.e3_knowledge_recoveries (
        execution_id nvarchar(128) COLLATE Latin1_General_100_BIN2 NOT NULL PRIMARY KEY,
        original_attempt_id uniqueidentifier NOT NULL,
        original_role varchar(32) NOT NULL CHECK (original_role='knowledge'),
        original_phase varchar(32) NOT NULL CHECK (original_phase='salida_agente'),
        checkpoint_id nvarchar(256) NOT NULL REFERENCES dbo.workflow_checkpoints(checkpoint_id),
        checkpoint_sha256 char(64) COLLATE Latin1_General_100_BIN2 NOT NULL,
        graph_sha256 char(64) COLLATE Latin1_General_100_BIN2 NOT NULL,
        prompt_sha256 char(64) COLLATE Latin1_General_100_BIN2 NOT NULL,
        affinity_sha256 char(64) COLLATE Latin1_General_100_BIN2 NOT NULL,
        owner_sha256 char(64) COLLATE Latin1_General_100_BIN2 NOT NULL,
        recovery_attempt_id uniqueidentifier NOT NULL UNIQUE,
        client_request_id uniqueidentifier NOT NULL UNIQUE,
        reserved_at_utc datetime2(7) NOT NULL DEFAULT SYSUTCDATETIME(),
        CHECK (original_attempt_id<>recovery_attempt_id),
        FOREIGN KEY (execution_id,original_attempt_id,original_role,original_phase)
          REFERENCES dbo.e3_foundry_request_events(execution_id,attempt_id,agent_role,phase)
    );
    COMMIT TRANSACTION;
END TRY
BEGIN CATCH
    IF XACT_STATE() <> 0 ROLLBACK TRANSACTION;
    THROW;
END CATCH;
