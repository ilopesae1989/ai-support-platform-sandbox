SET XACT_ABORT ON;
BEGIN TRY
    BEGIN TRANSACTION;
    IF OBJECT_ID(N'dbo.e3_foundry_request_events') IS NOT NULL
        THROW 51001, 'La tabla de diagnostico requiere conciliacion.', 1;
    CREATE TABLE dbo.e3_foundry_request_events (
        execution_id nvarchar(128) COLLATE Latin1_General_100_BIN2 NOT NULL
            REFERENCES dbo.incident_workflow_starts(execution_id),
        attempt_id uniqueidentifier NOT NULL,
        agent_role varchar(32) NOT NULL CHECK (agent_role IN ('classification','knowledge','alert_triage')),
        agent_name varchar(128) NOT NULL,
        agent_version varchar(16) NOT NULL,
        phase varchar(32) NOT NULL CHECK (phase IN ('entrada_agente','envio_reservado','cabeceras','respuesta','salida_agente')),
        client_request_id uniqueidentifier NOT NULL,
        recorded_utc datetime2(7) NOT NULL DEFAULT SYSUTCDATETIME(),
        http_status smallint NULL CHECK (http_status BETWEEN 100 AND 599),
        apim_request_id varchar(64) NULL,
        x_request_id varchar(64) NULL,
        x_ms_request_id varchar(64) NULL,
        response_id varchar(160) NULL,
        response_status varchar(24) NULL,
        service_code varchar(80) NULL,
        inner_code varchar(80) NULL,
        body_format varchar(32) NULL,
        consumer_state varchar(80) NULL,
        input_tokens int NULL CHECK(input_tokens >= 0),
        output_tokens int NULL CHECK(output_tokens >= 0),
        PRIMARY KEY CLUSTERED (execution_id, attempt_id, agent_role, phase)
    );
    COMMIT TRANSACTION;
END TRY
BEGIN CATCH
    IF XACT_STATE() <> 0 ROLLBACK TRANSACTION;
    THROW;
END CATCH;
