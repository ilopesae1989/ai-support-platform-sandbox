"""One fixed migration called by an Azure Container Apps Job using its own UAMI."""
from contextlib import closing
import os
from uuid import UUID
from src.persistence.azure_sql.connection_provider import AzureSqlManagedIdentitySettings, build_mssql_python_connection_factory

IDENTIDAD = """
SELECT DB_NAME(),dp.type,dp.sid,s.security_id,s.original_security_id,
    HAS_PERMS_BY_NAME(DB_NAME(),'DATABASE','CREATE TABLE'),
    HAS_PERMS_BY_NAME(N'dbo','SCHEMA','ALTER'),
    HAS_PERMS_BY_NAME(N'dbo','SCHEMA','VIEW DEFINITION'),
    HAS_PERMS_BY_NAME(N'dbo.workflow_checkpoints','OBJECT','REFERENCES'),
    HAS_PERMS_BY_NAME(N'dbo.e3_foundry_request_events','OBJECT','REFERENCES'),
    HAS_PERMS_BY_NAME(N'dbo.e3_install_knowledge_recovery_v1','OBJECT','EXECUTE'),
    HAS_PERMS_BY_NAME(N'dbo.e3_install_knowledge_recovery_v1','OBJECT','ALTER'),
    HAS_PERMS_BY_NAME(N'e3_knowledge_recovery_v1_ddl','USER','IMPERSONATE')
FROM sys.database_principals dp JOIN sys.dm_exec_sessions s ON s.session_id=@@SPID
WHERE dp.principal_id=DATABASE_PRINCIPAL_ID()
"""
def validar(row,db,sid):
    if row is None or tuple(row[:2])!=(db,'E') or not all(bytes(v)==sid for v in row[2:5]) or tuple(row[5:])!=(0,0,0,0,0,1,0,0):
        raise ValueError("Identidad o permisos del migrador distintos del contrato.")

def aplicar():
    env=os.environ
    db=env["AZURE_SQL_DATABASE"]
    client=env["AZURE_SQL_MANAGED_IDENTITY_CLIENT_ID"]
    trace=str(UUID(env["E3_SQL_PROBE_ID"]))
    config=AzureSqlManagedIdentitySettings(env["AZURE_SQL_SERVER"],db,client)
    with closing(build_mssql_python_connection_factory(config)()) as con:
        con.autocommit=True
        con.timeout=45
        with closing(con.cursor()) as c:
            c.execute(IDENTIDAD)
            validar(c.fetchone(),db,UUID(client).bytes_le)
            c.execute("""SET NOCOUNT ON; SET IMPLICIT_TRANSACTIONS OFF; SET LOCK_TIMEOUT 5000; SET XACT_ABORT ON;
                IF @@TRANCOUNT<>0 THROW 51401,'Unexpected transaction.',1;
                BEGIN TRY
                  BEGIN TRANSACTION;
                  DECLARE @rc int;
                  EXEC @rc=sys.sp_getapplock @Resource=N'e3:knowledge_recovery_v1:install',@LockMode='Exclusive',
                       @LockOwner='Transaction',@DbPrincipal='public',@LockTimeout=5000;
                  IF @rc<0 THROW 51402,'Migration lock is busy.',1;
                  DECLARE @trace nvarchar(36)=%(trace)s;
                  DECLARE @ticket nvarchar(36)=(SELECT CONVERT(nvarchar(36),value) FROM sys.extended_properties
                    WHERE class=1 AND major_id=OBJECT_ID(N'dbo.e3_install_knowledge_recovery_v1',N'P') AND minor_id=0
                      AND name=N'ai_support.promotion_id');
                  IF ISNULL(@ticket,'')<>@trace
                     THROW 51403,'Missing or different installation reservation.',1;
                  EXEC dbo.e3_install_knowledge_recovery_v1;
                  IF @@TRANCOUNT<>1 OR XACT_STATE()<>1 THROW 51404,'Unexpected state of migration.',1;
                  COMMIT TRANSACTION;
                END TRY
                BEGIN CATCH
                  IF XACT_STATE()<>0 ROLLBACK TRANSACTION;
                  THROW;
                END CATCH;
                DECLARE @depth int; SET @depth=@@TRANCOUNT;
                SELECT @depth;""",{"trace":trace})
            while c.description is None:
                if not c.nextset():raise ValueError("Acuse SQL ausente.")
            if tuple(c.fetchone())!=(0,):
                raise ValueError("Acuse de commit distinto.")
            while c.nextset():
                pass
            c.execute(IDENTIDAD)
            validar(c.fetchone(),db,UUID(client).bytes_le)
    print("MIGRACION_PR9_COMMIT_CONFIRMADO="+trace,flush=True)

if __name__=="__main__":
    aplicar()
