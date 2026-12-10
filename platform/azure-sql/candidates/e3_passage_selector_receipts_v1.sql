SET XACT_ABORT ON;
BEGIN TRY
    BEGIN TRANSACTION;
    IF OBJECT_ID(N'dbo.e3_passage_selector_receipts') IS NOT NULL
        THROW 51001, 'Existing selector receipt journal requires reconciliation.', 1;

    CREATE TABLE dbo.e3_passage_selector_receipts (
        request_id uniqueidentifier NOT NULL,
        reservation_stage tinyint NOT NULL CHECK (reservation_stage=1),
        event varchar(16) NOT NULL CHECK (event IN ('dispatch','headers','body','interrupted')),
        payload_json nvarchar(max) NOT NULL CHECK (ISJSON(payload_json)=1),
        recorded_utc datetime2(7) NOT NULL DEFAULT SYSUTCDATETIME(),
        PRIMARY KEY CLUSTERED (request_id,event),
        FOREIGN KEY (request_id,reservation_stage) REFERENCES dbo.e3_passage_review_events(request_id,stage)
    );
    COMMIT TRANSACTION;
END TRY
BEGIN CATCH
    IF XACT_STATE() <> 0 ROLLBACK TRANSACTION;
    THROW;
END CATCH;
