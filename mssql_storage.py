import os
import json
import pyodbc
import chatlog_crypto
from typing import Type, TypeVar
from microsoft_agents.hosting.core import Storage, StoreItem

StoreItemT = TypeVar("StoreItemT", bound=StoreItem)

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

class MssqlStorage(Storage):
    def __init__(self, connection_string: str = None):
        self.in_memory_fallback = {}
        if not connection_string:
            if not os.getenv("MSSQL_DATABASE"):
                connection_string = os.getenv("MSSQL_CONNECTION_STRING")
            
        if not connection_string:
            server = os.getenv("MSSQL_SERVER", "localhost")
            database = os.getenv("MSSQL_DATABASE", "master")
            user = os.getenv("MSSQL_USER")
            password = os.getenv("MSSQL_PASSWORD")
            
            driver = get_best_odbc_driver()
            trust = "TrustServerCertificate=yes;" if "Driver 18" in driver else ""
            
            if user and password:
                connection_string = f"Driver={{{driver}}};Server={server};Database={database};UID={user};PWD={password};{trust}"
            else:
                connection_string = f"Driver={{{driver}}};Server={server};Database={database};Trusted_Connection=yes;{trust}"
            
        self.conn_str = connection_string
        self._initialize_db()

    def _get_connection(self):
        return pyodbc.connect(self.conn_str, autocommit=True)

    def _initialize_db(self):
        server = os.getenv("MSSQL_SERVER", "localhost")
        database = os.getenv("MSSQL_DATABASE", "master")
        
        if database.lower() != "master":
            try:
                user = os.getenv("MSSQL_USER")
                password = os.getenv("MSSQL_PASSWORD")
                driver = get_best_odbc_driver()
                trust = "TrustServerCertificate=yes;" if "Driver 18" in driver else ""
                
                if user and password:
                    master_conn_str = f"Driver={{{driver}}};Server={server};Database=master;UID={user};PWD={password};{trust}"
                else:
                    master_conn_str = f"Driver={{{driver}}};Server={server};Database=master;Trusted_Connection=yes;{trust}"
                
                with pyodbc.connect(master_conn_str, autocommit=True) as conn:
                    with conn.cursor() as cursor:
                        cursor.execute("SELECT database_id FROM sys.databases WHERE name = ?", (database,))
                        if not cursor.fetchone():
                            print(f"[MssqlStorage] Creating database '{database}'...")
                            cursor.execute(f"CREATE DATABASE [{database}]")
            except Exception as e:
                print(f"[MssqlStorage] Database pre-creation warning: {e}")

        try:
            with self._get_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute("""
                    IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='BotState' AND xtype='U')
                    CREATE TABLE BotState (
                        Id NVARCHAR(450) PRIMARY KEY,
                        State NVARCHAR(MAX) NOT NULL,
                        UpdatedAt DATETIME2 DEFAULT GETDATE()
                    )
                    """)
                    
                    cursor.execute("""
                    IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='ActiveSessions' AND xtype='U')
                    CREATE TABLE ActiveSessions (
                        Email NVARCHAR(256) PRIMARY KEY,
                        SessionData NVARCHAR(MAX) NOT NULL,
                        UpdatedAt DATETIME2 DEFAULT GETDATE()
                    )
                    """)
                    
                    cursor.execute("""
                    IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='ChatLogs' AND xtype='U')
                    CREATE TABLE ChatLogs (
                        Id INT IDENTITY(1,1) PRIMARY KEY,
                        Email NVARCHAR(256) NOT NULL,
                        UserMessage NVARCHAR(MAX) NULL,
                        ViraResponse NVARCHAR(MAX) NULL,
                        Timestamp DATETIME2 DEFAULT GETDATE()
                    )
                    """)
                    
                    cursor.execute("""
                    IF NOT EXISTS (SELECT * FROM sys.columns WHERE object_id = OBJECT_ID('ChatLogs') AND name = 'Classification')
                    ALTER TABLE ChatLogs ADD Classification NVARCHAR(256) NULL;
                    """)

                    cursor.execute("""
                    IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='UserFeedback' AND xtype='U')
                    CREATE TABLE UserFeedback (
                        Id INT IDENTITY(1,1) PRIMARY KEY,
                        Email NVARCHAR(256) NOT NULL,
                        Rating NVARCHAR(50) NOT NULL,
                        Comments NVARCHAR(MAX) NULL,
                        ConversationId NVARCHAR(256) NULL,
                        ConversationHistory NVARCHAR(MAX) NULL,
                        IsEdited BIT DEFAULT 0,
                        EditedAt DATETIME2 NULL,
                        Timestamp DATETIME2 DEFAULT GETDATE()
                    )
                    """)

                    cursor.execute("""
                    IF NOT EXISTS (SELECT * FROM sys.columns WHERE object_id = OBJECT_ID('UserFeedback') AND name = 'ConversationId')
                    ALTER TABLE UserFeedback ADD ConversationId NVARCHAR(256) NULL;
                    """)

                    cursor.execute("""
                    IF NOT EXISTS (SELECT * FROM sys.columns WHERE object_id = OBJECT_ID('UserFeedback') AND name = 'ConversationHistory')
                    ALTER TABLE UserFeedback ADD ConversationHistory NVARCHAR(MAX) NULL;
                    """)

                    cursor.execute("""
                    IF NOT EXISTS (SELECT * FROM sys.columns WHERE object_id = OBJECT_ID('UserFeedback') AND name = 'IsEdited')
                    ALTER TABLE UserFeedback ADD IsEdited BIT DEFAULT 0;
                    """)

                    cursor.execute("""
                    IF NOT EXISTS (SELECT * FROM sys.columns WHERE object_id = OBJECT_ID('UserFeedback') AND name = 'EditedAt')
                    ALTER TABLE UserFeedback ADD EditedAt DATETIME2 NULL;
                    """)
        except Exception as e:
            print(f"[MssqlStorage] Database initialization warning/error: {e}")

    def save_session(self, email: str, session_data: dict) -> None:
        email = email.lower().strip()
        self.in_memory_fallback[email] = session_data
        json_data = json.dumps(session_data)
        try:
            with self._get_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute("""
                    MERGE INTO ActiveSessions AS Target
                    USING (SELECT ? AS Email, ? AS SessionData) AS Source
                    ON Target.Email = Source.Email
                    WHEN MATCHED THEN
                        UPDATE SET SessionData = Source.SessionData, UpdatedAt = GETDATE()
                    WHEN NOT MATCHED THEN
                        INSERT (Email, SessionData, UpdatedAt) VALUES (Source.Email, Source.SessionData, GETDATE());
                    """, (email, json_data))
        except Exception as e:
            print(f"[MssqlStorage] save_session error for {email}: {e}")

    def get_session(self, email: str) -> dict:
        email = email.lower().strip()
        if email in self.in_memory_fallback:
            return self.in_memory_fallback[email]
        try:
            with self._get_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute("SELECT SessionData FROM ActiveSessions WHERE Email = ?", (email,))
                    row = cursor.fetchone()
                    if row:
                        val = json.loads(row[0])
                        self.in_memory_fallback[email] = val
                        return val
        except Exception as e:
            print(f"[MssqlStorage] get_session error for {email}: {e}")
        return {}

    def get_all_sessions(self) -> dict:
        result = {}
        try:
            with self._get_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute("SELECT Email, SessionData FROM ActiveSessions")
                    rows = cursor.fetchall()
                    for row in rows:
                        email = row[0]
                        session_data = json.loads(row[1])
                        result[email] = session_data
                        self.in_memory_fallback[email.lower().strip()] = session_data
            return result
        except Exception as e:
            print(f"[MssqlStorage] get_all_sessions error: {e}")
        return self.in_memory_fallback

    async def read(
        self, keys: list[str], *, target_cls: Type[StoreItemT] | None = None, **kwargs
    ) -> dict[str, StoreItemT]:
        if not keys:
            raise ValueError("Storage.read(): Keys are required when reading.")
        if not target_cls:
            raise ValueError("Storage.read(): target_cls cannot be None.")

        result: dict[str, StoreItemT] = {}
        placeholders = ",".join("?" for _ in keys)
        query = f"SELECT Id, State FROM BotState WHERE Id IN ({placeholders})"
        
        try:
            with self._get_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute(query, keys)
                    rows = cursor.fetchall()
                    for row in rows:
                        key = row[0]
                        state_json = row[1]
                        state_data = json.loads(chatlog_crypto.decrypt(state_json, "State", "BotState"))
                        try:
                            result[key] = target_cls.from_json_to_store_item(state_data)
                        except AttributeError as error:
                            raise TypeError(
                                f"MssqlStorage.read(): could not deserialize item into {target_cls} class. Error: {error}"
                            )
        except Exception as e:
            print(f"[MssqlStorage] Read error: {e}")
            raise e
            
        return result

    async def write(self, changes: dict[str, StoreItemT]) -> None:
        if not changes:
            raise ValueError("MssqlStorage.write(): changes cannot be None")

        try:
            with self._get_connection() as conn:
                with conn.cursor() as cursor:
                    for key, store_item in changes.items():
                        if key == "":
                            raise ValueError("MssqlStorage.write(): key cannot be empty")
                        
                        json_data = chatlog_crypto.encrypt(json.dumps(store_item.store_item_to_json()), "State", "BotState")   # AES-128
                        cursor.execute("""
                        MERGE INTO BotState AS Target
                        USING (SELECT ? AS Id, ? AS State) AS Source
                        ON Target.Id = Source.Id
                        WHEN MATCHED THEN
                            UPDATE SET State = Source.State, UpdatedAt = GETDATE()
                        WHEN NOT MATCHED THEN
                            INSERT (Id, State, UpdatedAt) VALUES (Source.Id, Source.State, GETDATE());
                        """, (key, json_data))
        except Exception as e:
            print(f"[MssqlStorage] Write error: {e}")
            raise e

    async def delete(self, keys: list[str]) -> None:
        if not keys:
            raise ValueError("Storage.delete(): Keys are required when deleting.")

        placeholders = ",".join("?" for _ in keys)
        query = f"DELETE FROM BotState WHERE Id IN ({placeholders})"
        
        try:
            with self._get_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute(query, keys)
        except Exception as e:
            print(f"[MssqlStorage] Delete error: {e}")
            raise e

    def log_chat_message(self, email: str, user_message: str, vira_response: str, classification: str = None) -> None:
        email = (email or "anonymous").lower().strip()
        classification = (classification or "General Inquiry").strip()
        try:
            with self._get_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute("""
                    INSERT INTO ChatLogs (Email, UserMessage, ViraResponse, Timestamp, Classification)
                    VALUES (?, ?, ?, GETDATE(), ?);
                    """, (email, chatlog_crypto.encrypt(user_message, "UserMessage"),
                          chatlog_crypto.encrypt(vira_response, "ViraResponse"), classification))   # AES-128 (chatlog_crypto.py)
        except Exception as e:
            print(f"[MssqlStorage] log_chat_message error: {e}")

    def save_feedback(self, email: str, rating: str, comments: str = None, conversation_id: str = None, conversation_history: str = None) -> None:
        email = (email or "anonymous").lower().strip()
        rating = str(rating or "Unknown").strip()
        comments = str(comments or "").strip()
        try:
            with self._get_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute("""
                    INSERT INTO UserFeedback (Email, Rating, Comments, ConversationId, ConversationHistory, IsEdited, Timestamp)
                    VALUES (?, ?, ?, ?, ?, 0, GETDATE());
                    """, (email, rating, chatlog_crypto.encrypt(comments, "Comments", "UserFeedback"), conversation_id,
                          chatlog_crypto.encrypt(conversation_history, "ConversationHistory", "UserFeedback")))   # AES-128
        except Exception as e:
            print(f"[MssqlStorage] save_feedback error: {e}")

    def update_feedback(self, email: str, rating: str, comments: str = None, conversation_id: str = None, conversation_history: str = None) -> None:
        email = (email or "anonymous").lower().strip()
        rating = str(rating or "Unknown").strip()
        comments = str(comments or "").strip()
        try:
            with self._get_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute("""
                    UPDATE UserFeedback 
                    SET Rating = ?, Comments = ?,
                        ConversationId = COALESCE(?, ConversationId),
                        ConversationHistory = COALESCE(?, ConversationHistory),
                        IsEdited = 1,
                        EditedAt = GETDATE(),
                        Timestamp = GETDATE()
                    WHERE Id = (
                        SELECT TOP 1 Id FROM UserFeedback 
                        WHERE LOWER(TRIM(Email)) = ? 
                        ORDER BY Id DESC
                    );
                    """, (rating, chatlog_crypto.encrypt(comments, "Comments", "UserFeedback"), conversation_id,
                          chatlog_crypto.encrypt(conversation_history, "ConversationHistory", "UserFeedback"), email))   # AES-128
        except Exception as e:
            print(f"[MssqlStorage] update_feedback error: {e}")

    def delete_feedback(self, email: str) -> None:
        email = (email or "anonymous").lower().strip()
        try:
            with self._get_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute("""
                    DELETE FROM UserFeedback 
                    WHERE Id = (
                        SELECT TOP 1 Id FROM UserFeedback 
                        WHERE LOWER(TRIM(Email)) = ? 
                        ORDER BY Id DESC
                    );
                    """, (email,))
        except Exception as e:
            print(f"[MssqlStorage] delete_feedback error: {e}")

    def is_feedback_edited(self, email: str) -> bool:
        email = (email or "anonymous").lower().strip()
        try:
            with self._get_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute("""
                    SELECT TOP 1 IsEdited FROM UserFeedback 
                    WHERE LOWER(TRIM(Email)) = ? 
                    ORDER BY Id DESC
                    """, (email,))
                    row = cursor.fetchone()
                    if row and row[0]:
                        return bool(row[0])
        except Exception as e:
            print(f"[MssqlStorage] is_feedback_edited error: {e}")
        return False

