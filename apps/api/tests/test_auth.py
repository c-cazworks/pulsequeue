from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from app import auth, main

PASSWORD = "correct horse battery"  # noqa: S105 - a test value


class FakePool:
    """Just enough of asyncpg.Pool for sessions and the scenario switch."""

    def __init__(self) -> None:
        self.sessions: set[bytes] = set()

    async def fetchval(self, sql: str, *args: object) -> object:
        assert "FROM sessions" in sql
        return True if args[0] in self.sessions else None

    async def execute(self, sql: str, *args: object) -> None:
        if sql.startswith("INSERT INTO sessions"):
            self.sessions.add(args[0])  # type: ignore[arg-type]
        elif sql.startswith("DELETE FROM sessions"):
            self.sessions.discard(args[0])  # type: ignore[arg-type]

    async def fetchrow(self, _sql: str, *args: object) -> dict:
        return {"profile": args[0] if args else "healthy", "changed_at": datetime.now(UTC)}

    async def close(self) -> None:
        pass


@pytest.fixture
def pool() -> FakePool:
    return FakePool()


@pytest.fixture
def client(pool: FakePool, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    async def fake_create_pool() -> FakePool:
        return pool

    monkeypatch.setenv("CONSOLE_PASSWORD", PASSWORD)
    monkeypatch.setattr(main, "create_pool", fake_create_pool)
    with TestClient(main.app) as test_client:
        yield test_client


def switch(client: TestClient) -> int:
    return client.put("/api/scenario", json={"profile": "recover"}).status_code


def test_switching_needs_sign_in(client: TestClient) -> None:
    assert client.get("/api/session").json() == {"configured": True, "signed_in": False}
    assert switch(client) == 401


def test_sign_in_allows_switching_until_sign_out(client: TestClient, pool: FakePool) -> None:
    res = client.post("/api/session", json={"password": PASSWORD})
    assert res.status_code == 200
    cookie = res.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/api" in cookie
    assert client.get("/api/session").json()["signed_in"] is True
    assert switch(client) == 200

    stolen = client.cookies.get(auth.COOKIE)
    assert pool.sessions == {auth.token_hash(stolen)}  # the database keeps only the hash
    client.delete("/api/session")
    assert pool.sessions == set()
    client.cookies.set(auth.COOKIE, stolen, path="/api")  # replaying it no longer works
    assert switch(client) == 401


def test_wrong_password_is_rejected(client: TestClient) -> None:
    assert client.post("/api/session", json={"password": "guess"}).status_code == 401
    assert auth.COOKIE not in client.cookies
    assert switch(client) == 401


def test_forged_cookie_is_rejected(client: TestClient) -> None:
    client.cookies.set(auth.COOKIE, "made-up", path="/api")
    assert switch(client) == 401


def test_repeated_guesses_are_slowed(client: TestClient) -> None:
    for _ in range(auth.MAX_FAILURES):
        assert client.post("/api/session", json={"password": "guess"}).status_code == 401
    # Even the right password waits out the window, so guessing cannot continue.
    assert client.post("/api/session", json={"password": PASSWORD}).status_code == 429


def test_limiter_window_slides() -> None:
    limiter = auth.FailureLimiter()
    for _ in range(auth.MAX_FAILURES):
        limiter.record(0.0)
    assert limiter.blocked(1.0)
    assert not limiter.blocked(auth.FAILURE_WINDOW_SECONDS + 0.1)


@pytest.mark.parametrize("password", ["", "short"])
def test_switching_fails_closed_without_a_password(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, password: str
) -> None:
    monkeypatch.setenv("CONSOLE_PASSWORD", password)
    assert client.get("/api/session").json() == {"configured": False, "signed_in": False}
    assert client.post("/api/session", json={"password": password}).status_code == 403
    assert client.get("/api/scenario").json()["switchable"] is False
    assert switch(client) == 403
