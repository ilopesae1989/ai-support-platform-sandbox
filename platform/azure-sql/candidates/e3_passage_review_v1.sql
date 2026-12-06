SET XACT_ABORT ON;
SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
SET ANSI_PADDING ON;
SET ANSI_WARNINGS ON;
SET ARITHABORT ON;
SET CONCAT_NULL_YIELDS_NULL ON;
SET NUMERIC_ROUNDABORT OFF;
BEGIN TRY
    BEGIN TRANSACTION;
    IF OBJECT_ID(N'dbo.e3_passage_review_events') IS NOT NULL
        THROW 51001, 'Existing passage review journal requires reconciliation.', 1;

    CREATE TABLE dbo.e3_passage_review_events (
        execution_id nvarchar(128) COLLATE Latin1_General_100_BIN2 NOT NULL,
        attempt_id uniqueidentifier NOT NULL,
        agent_role varchar(32) NOT NULL CHECK (agent_role='alert_triage'),
        phase varchar(32) NOT NULL CHECK (phase='respuesta'),
        installation_id varchar(128) COLLATE Latin1_General_100_BIN2 NOT NULL,
        request_id uniqueidentifier NOT NULL,
        stage tinyint NOT NULL,
        previous_stage tinyint NULL,
        map_sha256 char(64) COLLATE Latin1_General_100_BIN2 NOT NULL,
        map_json nvarchar(max) NULL,
        selection_response_id varchar(128) COLLATE Latin1_General_100_BIN2 NULL,
        result_json nvarchar(max) NULL,
        recorded_utc datetime2(7) NOT NULL DEFAULT SYSUTCDATETIME(),
        PRIMARY KEY CLUSTERED (execution_id, stage),
        UNIQUE (request_id, stage),
        FOREIGN KEY (execution_id, attempt_id, agent_role, phase)
            REFERENCES dbo.e3_foundry_request_events(execution_id, attempt_id, agent_role, phase),
        FOREIGN KEY (execution_id, previous_stage)
            REFERENCES dbo.e3_passage_review_events(execution_id, stage),
        CHECK (LEN(map_sha256)=64 AND map_sha256 NOT LIKE '%[^0-9a-f]%'),
        CHECK (
            (stage=1 AND previous_stage IS NULL AND map_json IS NOT NULL AND ISJSON(map_json)=1
             AND selection_response_id IS NULL AND result_json IS NULL)
         OR (stage=2 AND previous_stage IS NOT NULL AND previous_stage=1 AND map_json IS NULL
             AND selection_response_id IS NOT NULL AND LEN(selection_response_id)>0 AND result_json IS NULL)
         OR (stage=3 AND previous_stage IS NOT NULL AND previous_stage=2 AND map_json IS NULL
             AND selection_response_id IS NULL AND result_json IS NOT NULL AND ISJSON(result_json)=1)
        )
    );
    CREATE UNIQUE INDEX UX_e3_passage_review_response
        ON dbo.e3_passage_review_events(installation_id,selection_response_id)
        WHERE selection_response_id IS NOT NULL;
    COMMIT TRANSACTION;
END TRY
BEGIN CATCH
    IF XACT_STATE() <> 0 ROLLBACK TRANSACTION;
    THROW;
END CATCH;
