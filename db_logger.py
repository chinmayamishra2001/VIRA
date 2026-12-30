import logging
import os
import pyodbc
import datetime

def get_best_odbc_driver():
    try:
        drivers = pyodbc.drivers()
        if "ODBC Driver 18 for SQL Server" in drivers:
            return "ODBC Driver 18 for SQL Server"
        if "ODBC Driver 17 for SQL Server" in drivers:
            return "ODBC Driver 17 for SQL Server"
    except Exception:
        pass
    return "SQL Server"

class MssqlLoggingHandler(logging.Handler):
    def __init__(self, connection_string: str = None):
        super().__init__()
        
        if not connection_string:
            if not os.getenv("MSSQL_DATABASE"):
                connection_string = os.getenv("MSSQL_CONNECTION_STRING")
            
        if not connection_string:
            server = os.getenv("MSSQL_SERVER", "LAGPRMS01\\SVTWBSQLEXPRESS")
            database = os.getenv("MSSQL_DATABASE", "VIRA_Test")
            user = os.getenv("MSSQL_USER")
            password = os.getenv("MSSQL_PASSWORD")
            
            driver = get_best_odbc_driver()
            trust = "TrustServerCertificate=yes;" if "Driver 18" in driver else ""
            
            if user and password:
                connection_string = f"Driver={{{driver}}};Server={server};Database={database};UID={user};PWD={password};{trust}"
            else:
                connection_string = f"Driver={{{driver}}};Server={server};Database={database};Trusted_Connection=yes;{trust}"
            
        self.conn_str = connection_string
        self._initialize_table()

    def _get_connection(self):
        return pyodbc.connect(self.conn_str, autocommit=True)

    def _initialize_table(self):
        try:
            with self._get_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute("""
                    IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='BotLogs' AND xtype='U')
                    CREATE TABLE BotLogs (
                        LogId INT IDENTITY(1,1) PRIMARY KEY,
                        Timestamp DATETIME2 DEFAULT GETDATE(),
                        Level NVARCHAR(50),
                        Logger NVARCHAR(100),
                        Message NVARCHAR(MAX),
                        Exception NVARCHAR(MAX) NULL,
                        ApiEndpoint NVARCHAR(250) NULL,
                        ResponseTimeMS INT NULL,
                        Status NVARCHAR(50) NULL
                    )
                    """)
        except Exception as e:
            print(f"[MssqlLoggingHandler] Table initialization warning/error: {e}")

    def emit(self, record):
        try:
            exception_str = None
            if record.exc_info:
                exception_str = logging.Formatter().formatException(record.exc_info)
            
            api_endpoint = getattr(record, "api_endpoint", None)
            response_time_ms = getattr(record, "response_time_ms", None)
            status = getattr(record, "status", None)
            
            message = self.format(record)
            
            query = """
            INSERT INTO BotLogs (Level, Logger, Message, Exception, ApiEndpoint, ResponseTimeMS, Status)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """
            
            with self._get_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute(
                        query, 
                        (
                            record.levelname, 
                            record.name, 
                            message, 
                            exception_str, 
                            api_endpoint, 
                            response_time_ms, 
                            status
                        )
                    )
        except Exception as e:
            self.handleError(record)
