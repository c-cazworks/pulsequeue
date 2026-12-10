import asyncio
import base64
import hashlib
import hmac
import logging
import os
import secrets
from pathlib import Path

import asyncpg

from app.db import password_source
from app.observability import configure_logging

logger = logging.getLogger(__name__)
SCHEMA_PATH = Path(__file__).with_name("schema.sql")
LOCK_KEY = 7_301_001  # arbitrary; serializes concurrent migrators
MIN_APP_PASSWORD_LENGTH = 12

# What the API and worker need, and nothing else: no DDL, no TRUNCATE, no other tables.
APP_PRIVILEGES = {
    "events": "SELECT, INSERT, UPDATE, DELETE",
    "attempts": "SELECT, INSERT, DELETE",
    "scenario": "SELECT, UPDATE",
    "alerts": "SELECT, INSERT, UPDATE, DELETE",
    "sessions": "SELECT, INSERT, DELETE",
}


def scram_verifier(password: str, iterations: int = 4096) -> str:
    """Postgres's SCRAM-SHA-256 verifier, so the plaintext password never reaches the server.

    Postgres normalizes non-ASCII passwords (SASLprep) before hashing; ASCII-only avoids that.
    """
    if not password.isascii():
        raise ValueError("the app database password must be ASCII")
    salt = secrets.token_bytes(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    client_key = hmac.new(salted, b"Client Key", "sha256").digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", "sha256").digest()

    def b64(raw: bytes) -> str:
        return base64.b64encode(raw).decode()

    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


async def grant_app_role(conn: asyncpg.Connection, role: str, password: str) -> None:
    """Create or update the login role the API and worker use, limited to APP_PRIVILEGES.

    Runs as the schema owner. Revokes first, so a privilege removed here is removed there too.
    """
    if len(password) < MIN_APP_PASSWORD_LENGTH:
        raise ValueError(f"APP_DB_PASSWORD must be at least {MIN_APP_PASSWORD_LENGTH} characters")
    if role == await conn.fetchval("SELECT current_user"):
        raise ValueError("APP_DB_USER must differ from the migrating (owner) user")
    ident = await conn.fetchval("SELECT quote_ident($1)", role)
    schema = await conn.fetchval("SELECT quote_ident(current_schema())")
    verifier = await conn.fetchval("SELECT quote_literal($1)", scram_verifier(password))
    exists = await conn.fetchval("SELECT EXISTS (SELECT FROM pg_roles WHERE rolname = $1)", role)
    # Every attribute defaults to NO (superuser, createdb, createrole, replication, bypassrls).
    verb = "ALTER" if exists else "CREATE"
    await conn.execute(f"{verb} ROLE {ident} LOGIN PASSWORD {verifier}")
    await conn.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA {schema} FROM {ident}")
    await conn.execute(f"REVOKE CREATE ON SCHEMA {schema} FROM {ident}")
    await conn.execute(f"GRANT USAGE ON SCHEMA {schema} TO {ident}")
    for table, privileges in APP_PRIVILEGES.items():
        await conn.execute(f"GRANT {privileges} ON {schema}.{table} TO {ident}")


async def apply_schema(conn: asyncpg.Connection, app_role: tuple[str, str] | None = None) -> None:
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", LOCK_KEY)
        await conn.execute(SCHEMA_PATH.read_text(encoding="utf-8"))
        if app_role:
            await grant_app_role(conn, *app_role)


def app_role_from_env() -> tuple[str, str] | None:
    """APP_DB_USER and APP_DB_PASSWORD: both or neither."""
    user = os.environ.get("APP_DB_USER", "")
    password = os.environ.get("APP_DB_PASSWORD", "")
    if bool(user) != bool(password):
        raise SystemExit("set both APP_DB_USER and APP_DB_PASSWORD, or neither")
    return (user, password) if user else None


async def main() -> None:
    configure_logging()
    app_role = app_role_from_env()
    conn = await asyncpg.connect(timeout=10, command_timeout=60, password=password_source())
    try:
        await apply_schema(conn, app_role)
    finally:
        await conn.close()
    if app_role:
        logger.info("schema applied; app role %s granted", app_role[0])
    else:
        logger.info("schema applied")


if __name__ == "__main__":
    asyncio.run(main())
