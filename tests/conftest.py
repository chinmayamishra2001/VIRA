"""Shared test setup. Database tests run only when asked (VIRA_DB_TESTS=1) and never against a UAT or production
server; they use their own test users and delete every row they made."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

TEST_OIDS = ("11111111-2222-3333-4444-777700000071", "11111111-2222-3333-4444-777700000072")
TEST_EMAILS = ("webmem-a@test.invalid", "webmem-b@test.invalid")


def _local_database() -> bool:
    where = " ".join(os.getenv(k, "") for k in ("MSSQL_SERVER", "MSSQL_DATABASE", "MSSQL_CONNECTION_STRING")).lower()
    return bool(where.strip()) and not any(word in where for word in ("uat", "prod", "database.windows.net"))


def _cleanup():
    import web_memory
    web_memory._ensure_tables()
    marks = ",".join("?" * len(TEST_OIDS))
    for sql, params in ((f"DELETE FROM dbo.WebChatMemory WHERE UserObjectId IN ({marks})", TEST_OIDS),
                        (f"DELETE FROM dbo.WebChatMemoryState WHERE UserObjectId IN ({marks})", TEST_OIDS),
                        (f"DELETE FROM dbo.WebChatMessages WHERE UserObjectId IN ({marks})", TEST_OIDS),
                        (f"DELETE FROM UserMemory WHERE UserKey IN ({marks})", TEST_EMAILS),
                        (f"DELETE FROM UserMemoryLog WHERE UserKey IN ({marks})", TEST_EMAILS),
                        (f"DELETE FROM UserMemorySettings WHERE UserKey IN ({marks})", TEST_EMAILS)):
        web_memory._db(sql, params)


@pytest.fixture
def db(monkeypatch, tmp_path):
    """The local test database, cleaned before and after; embeddings use the word stand-in (fast, fixed results)."""
    if os.getenv("VIRA_DB_TESTS") != "1" or not _local_database():
        pytest.skip("database tests: set VIRA_DB_TESTS=1 with a local test database")
    import embeddings
    import user_memory
    import webchat_module
    monkeypatch.setattr(embeddings, "_settings", lambda: {"endpoint": "", "key": "", "deployment": "", "dims": 0,
                                                          "model_dir": str(tmp_path)})     # the word stand-in: no model there
    user_memory._ensure_tables()
    webchat_module._ensure_table()
    _cleanup()
    yield
    _cleanup()
