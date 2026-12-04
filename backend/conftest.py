"""Shared fixtures for the AEGIS pytest suite.

Spawn a throwaway ``aegis_pytest_<pid>`` Postgres database (in the already
running Docker Postgres), migrate it with alembic, and boot one or more
uvicorn servers against it with isolated environment. The dev ``aegis``
database is never touched. Teardown stops servers and drops the test DB.

In-process async tests share ONE event loop (suite-provided ``loop`` fixture)
because ``db/session.py`` builds its engine at import time; asyncpg pools are
loop-bound, so every in-process DB call must run on that same loop.
"""
import asyncio
import os
import socket
import subprocess
import time
import uuid
from pathlib import Path

import asyncpg
import httpx
import pytest

from testutils import unique_sid

BACKEND = Path(__file__).resolve().parent
VENV_PY = str(BACKEND / ".venv" / "bin" / "python")

POSTGRES_ADMIN_URL = os.getenv("TEST_PG_ADMIN_URL", "postgresql://aegis:aegis@localhost:5432/postgres")
DB_NAME = f"aegis_pytest_{os.getpid()}"
TEST_DB_URL = f"postgresql+asyncpg://aegis:aegis@localhost:5432/{DB_NAME}"

#: Env for the in-process REPO/MAIN (db/session builds the engine at import,
#: so DATABASE_URL must be in place before any ``db``/``main`` import).
os.environ["DATABASE_URL"] = TEST_DB_URL
# Default the in-process LLM to "no stub", but never over-ride an explicit
# choice: a test module that must not spend real API tokens sets this to "1"
# *before* importing the pipeline (llm/client.py reads it at import time).
# Overwriting unconditionally here made that impossible.
os.environ.setdefault("AEGIS_LLM_STUB", "0")
# Build 3 / Prompt 19: the suite authenticates like a real client would.
# Nothing else in the suite is allowed to bypass the role gate.
os.environ["AEGIS_SESSION_COOKIE"] = "aegis_session"
os.environ["HF_SIM_MODE"] = "svg"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ServerProc:
    def __init__(self, proc: subprocess.Popen, base_url: str, log_path: Path):
        self.proc = proc
        self.base_url = base_url
        self.log_path = log_path

    def logs(self) -> str:
        try:
            return self.log_path.read_text(errors="replace")
        except OSError:
            return "<no log captured>"


def _spawn_server(
    name: str, *, env_overrides: dict, database_url: str | None = None
) -> ServerProc:
    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = dict(os.environ)
    env.update(env_overrides)
    env.update(
        {
            "DATABASE_URL": database_url or TEST_DB_URL,
            "HF_SIM_MODE": "svg",
            "AEGIS_LLM_RETRY_DELAY": "0.01",
        }
    )
    log_path = BACKEND / ".pytest-server-logs" / f"{name}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w") as log:
        proc = subprocess.Popen(
            [VENV_PY, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
            cwd=str(BACKEND),
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    sp = ServerProc(proc, base_url, log_path)
    deadline = time.monotonic() + 60
    with httpx.Client(timeout=2.0) as client:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(
                    f"server {name} exited early rc={proc.returncode}\n{sp.logs()}"
                )
            try:
                r = client.get(f"{base_url}/health")
                if r.status_code == 200:
                    return sp
            except httpx.TransportError:
                pass
            time.sleep(0.2)
    proc.kill()
    raise RuntimeError(f"server {name} did not become healthy\n{sp.logs()}")


def _drop_database(dsn: str, name: str) -> None:
    async def _drop():
        conn = await asyncpg.connect(dsn=dsn)
        try:
            await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            await conn.close()

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_drop())
    finally:
        loop.close()


def _create_database(dsn: str, name: str) -> None:
    async def _create():
        conn = await asyncpg.connect(dsn=dsn)
        try:
            await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            await conn.execute(f'CREATE DATABASE "{name}"')
        finally:
            await conn.close()

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_create())
    finally:
        loop.close()


_SUITE_LOOP: asyncio.AbstractEventLoop | None = None


def _current_loop() -> asyncio.AbstractEventLoop:
    """The session loop, for sync tests that need one-off DB reads."""
    assert _SUITE_LOOP is not None, "the 'loop' fixture must be active"
    return _SUITE_LOOP


@pytest.fixture(scope="session")
def loop() -> asyncio.AbstractEventLoop:
    """One shared event loop for all in-process async work."""
    global _SUITE_LOOP
    _loop = asyncio.new_event_loop()
    asyncio.set_event_loop(_loop)
    _SUITE_LOOP = _loop
    yield _loop
    _loop.close()
    _SUITE_LOOP = None


@pytest.fixture(scope="session")
def test_db() -> str:
    """A freshly migrated throwaway Postgres database."""
    _create_database(POSTGRES_ADMIN_URL, DB_NAME)
    env = dict(os.environ)
    env["DATABASE_URL"] = TEST_DB_URL
    subprocess.run(
        [VENV_PY, "-m", "alembic", "upgrade", "head"],
        cwd=str(BACKEND),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    yield TEST_DB_URL
    _drop_database(POSTGRES_ADMIN_URL, DB_NAME)


@pytest.fixture(scope="session")
def server_stub(test_db, auth_accounts) -> ServerProc:
    """Backend server with the LLM stub on — used by HTTP/WS E2E tests.

    Depends on ``auth_accounts`` so the per-role fixture accounts exist before
    any test can call ``login``/``approve``.
    """
    sp = _spawn_server(
        "stub",
        env_overrides={"AEGIS_LLM_STUB": "1"},
    )
    try:
        yield sp
    finally:
        sp.proc.terminate()
        try:
            sp.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            sp.proc.kill()


@pytest.fixture(scope="session")
def server_dead_llm(test_db, auth_accounts) -> ServerProc:
    """Backend server pointed at an unreachable LLM provider (stub OFF).

    Negotiation failing here must fall back to the neutral resolution, still
    park conflicts for human approval, persist the error events, and complete
    — without any hung websocket.
    """
    sp = _spawn_server(
        "dead_llm",
        env_overrides={
            "AEGIS_LLM_STUB": "0",
            "LLM_PROVIDER": "ollama",
            "OLLAMA_BASE_URL": "http://127.0.0.1:1",
            "GROQ_API_KEY": "",
        },
    )
    try:
        yield sp
    finally:
        sp.proc.terminate()
        try:
            sp.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            sp.proc.kill()

# --------------------------------------------------------------------------- #
# Prompt 19 — identity fixtures
# --------------------------------------------------------------------------- #

#: A stable, known-strong password for every fixture account.
TEST_PASSWORD = "correct-horse-battery"


@pytest.fixture(scope="session")
def auth_accounts(test_db, loop):
    """Seed one account per role and return {role: {email, display_name, id}}.

    Uses the repository layer directly (fast, and it keeps the suite from
    needing an HTTP round-trip just to bootstrap), but the *login* still goes
    through the real endpoint so the cookie path is genuinely exercised.
    """
    import auth as _auth
    from db.repo import create_user

    accounts: dict[str, dict] = {}

    async def _seed():
        for role in ("admin", "approver", "operator", "viewer"):
            # Deterministic: testutils defaults to "admin@aegis.test" etc.
            email = f"{role}@aegis.test"
            user = await create_user(
                email=email,
                display_name=f"Pytest {role.title()}",
                password_hash=_auth.hash_password(TEST_PASSWORD),
                role=role,
            )
            accounts[role] = {
                "email": email,
                "display_name": user.display_name,
                "id": str(user.id),
            }

    loop.run_until_complete(_seed())
    return accounts


def login_headers(base_url: str, email: str, password: str = TEST_PASSWORD) -> dict:
    """Return a Cookie header for a real login against ``base_url``.

    Tests pass the result as ``headers=...`` on their HTTP calls, so the
    server sees exactly what a browser would.
    """
    with httpx.Client(timeout=15.0) as client:
        r = client.post(f"{base_url}/auth/login", json={"email": email, "password": password})
        assert r.status_code == 200, f"login failed: {r.status_code} {r.text}"
        token = r.cookies.get("aegis_session")
        assert token, "login did not set aegis_session"
        return {"Cookie": f"aegis_session={token}"}


# --------------------------------------------------------------------------- #
# Restart-replay harness (README's "restart-survival" claim, actually run)
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="session")
def restart_harness(test_db, auth_accounts) -> dict:
    """Boot a backend against its OWN database, then kill and restart it.

    Deliberately separate from ``server_stub``:

    * its own throwaway database, so restarting it cannot disturb the shared
      test DB used by the other suites;
    * ``AEGIS_LLM_STUB=1`` so the run is deterministic and token-free.

    The point is to prove the *state*, not the process: scenario row, events,
    conflicts, turns, resolutions and the human approval must all survive a
    hard process kill, because they live in Postgres rather than memory.
    """
    import asyncpg

    name = f"aegis_restart_{os.getpid()}"
    admin_url = POSTGRES_ADMIN_URL
    db_url = TEST_DB_URL.rsplit("/", 1)[0] + f"/{name}"

    _create_database(admin_url, name)
    env = dict(os.environ)
    env["DATABASE_URL"] = db_url
    subprocess.run(
        [VENV_PY, "-m", "alembic", "upgrade", "head"],
        cwd=str(BACKEND),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    # Seed the same deterministic accounts into the isolated DB.
    seed_env = dict(os.environ)
    seed_env["DATABASE_URL"] = db_url
    subprocess.run(
        [VENV_PY, "-c", SEED_SCRIPT],
        cwd=str(BACKEND),
        env=seed_env,
        check=True,
        capture_output=True,
        text=True,
    )

    first = _spawn_server(
        "restart_1", env_overrides={"AEGIS_LLM_STUB": "1"}, database_url=db_url
    )
    yield {"server": first, "db_url": db_url, "name": name, "spawn": _spawn_server}

    for proc in (first,):
        if proc.proc.poll() is None:
            proc.proc.terminate()
            try:
                proc.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.proc.kill()
    _drop_database(admin_url, name)


SEED_SCRIPT = """
import asyncio, os
import auth
from db.repo import create_user, DuplicateEmail

async def main():
    for role in ("admin", "approver", "operator", "viewer"):
        try:
            await create_user(
                email=f"{role}@aegis.test",
                display_name=f"Pytest {role.title()}",
                password_hash=auth.hash_password("correct-horse-battery"),
                role=role,
            )
        except DuplicateEmail:
            pass

asyncio.run(main())
"""
