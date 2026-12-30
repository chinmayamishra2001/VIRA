"""End-to-end checks of VIRA Sign and Memos through the real pages, in a headless browser, against a LOCAL test
database. Each check is a script in this folder that prints "N/M passed"; this file starts the test server
(sign_server.py: made-up people, no email, Teams, directory or model calls, no scheduled jobs), runs each check with
the test data cleaned before and after, and fails when any step failed.

Opt in (they take a few minutes and need SQL Server and Edge or Chrome):
    set VIRA_E2E=1
    set VIRA_TEST_MSSQL_SERVER=MYPC\\SQLEXPRESS          (a local server; UAT, production and Azure are refused)
    set VIRA_TEST_MSSQL_DATABASE=VIRA_Test              (optional)
    set VIRA_E2E_BROWSER=C:\\path\\to\\msedge.exe         (optional; Edge's usual place by default)
    python -m pytest tests/e2e -v
"""
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
PORT = 8097
BROWSER = os.getenv("VIRA_E2E_BROWSER") or r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"


def _why_skip() -> str:
    if os.getenv("VIRA_E2E") != "1":
        return "end-to-end checks: set VIRA_E2E=1 (see tests/e2e/test_e2e.py)"
    where = (os.getenv("VIRA_TEST_MSSQL_SERVER", "") + " " + os.getenv("VIRA_TEST_MSSQL_DATABASE", "")).lower()
    if not where.strip() or any(w in where for w in ("uat", "prod", "database.windows.net")):
        return "end-to-end checks need VIRA_TEST_MSSQL_SERVER set to a LOCAL test database"
    if not Path(BROWSER).exists():
        return f"no browser at {BROWSER} (set VIRA_E2E_BROWSER)"
    return ""


pytestmark = pytest.mark.skipif(bool(_why_skip()), reason=_why_skip() or "-")


def _env() -> dict:
    return {**os.environ, "VIRA_E2E_DIR": str(HERE), "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}


def _run(script: str, timeout: int = 900) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(HERE / script)], cwd=str(HERE.parent.parent), env=_env(),
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)


def _port_open() -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", PORT)) == 0


@pytest.fixture(scope="module")
def server():
    if _port_open():
        pytest.fail(f"port {PORT} is already in use: stop whatever runs there first")
    (HERE / ".out").mkdir(exist_ok=True)
    log = open(HERE / ".out" / "server.log", "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, str(HERE / "sign_server.py")], cwd=str(HERE.parent.parent), env=_env(),
                            stdout=log, stderr=subprocess.STDOUT)
    try:
        for _ in range(120):
            if _port_open():
                break
            if proc.poll() is not None:
                pytest.fail(f"the test server stopped (see {HERE / '.out' / 'server.log'})")
            time.sleep(0.5)
        else:
            pytest.fail("the test server didn't start within a minute")
        yield
    finally:
        proc.terminate()
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
        _run("cleanup.py", 120)


@pytest.mark.parametrize("script", ["flow.py", "form_check.py", "memo_check.py", "seal_check.py", "phone_check.py"])
def test_check(server, script):
    cleaned = _run("cleanup.py", 120)
    assert cleaned.returncode == 0, cleaned.stdout + cleaned.stderr
    try:
        res = _run(script)
    finally:
        _run("cleanup.py", 120)
    out = res.stdout + res.stderr
    got = re.findall(r"(\d+)/(\d+) passed", out)
    failed = [line for line in out.splitlines() if line.startswith(("FAIL", "STEP FAILED", "Traceback"))]
    assert got, f"{script} didn't report a result:\n{out[-3000:]}"
    ok, total = map(int, got[-1])
    assert ok == total and total > 0, f"{script}: {ok}/{total} passed\n" + "\n".join(failed[:30])
