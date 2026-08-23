"""LangGraph Postgres checkpointer — one shared, connection-pooled saver for
the app, same singleton pattern as src/graph/connection.py's Neo4j driver.

Live finding 2026-08-22, superseding the original plan's §3 recommendation:
AsyncPostgresSaver (psycopg3 async) cannot actually run in this app's event
loop on Windows — uvicorn's own loop factory
(uvicorn/loops/asyncio.py::asyncio_loop_factory) hardcodes
asyncio.ProactorEventLoop on win32 with no config override, and psycopg's
async mode refuses to run on anything but a SelectorEventLoop. Setting the
event-loop *policy* in main.py has no effect either — uvicorn constructs
the loop directly via that factory function, never consulting the ambient
policy. This is a hard platform incompatibility, not a config problem.

Fix: the plain sync PostgresSaver + sync psycopg ConnectionPool instead -
zero event-loop involvement at all, so it's unaffected by which loop
uvicorn picked. Every call into it (including this module's own setup)
goes through asyncio.to_thread, matching this codebase's own established
convention (llm_client.complete, sentence-transformers embed) even more
literally than the original async-native plan did: on this platform,
psycopg's async path genuinely has no viable route, which is exactly the
condition query.py's own docstring reserves to_thread for.

Second Postgres driver alongside the existing asyncpg pool (src/db.py) —
independent connections, same Supabase Postgres, no shared state. Pool
kept small (max 5), same reasoning as before: a second connection-pool
footprint against Supabase's own connection limits.
"""

from urllib.parse import urlsplit, urlunsplit

import asyncio

from langgraph.checkpoint.postgres import PostgresSaver
from psycopg_pool import ConnectionPool

from src.config import settings

_pool: ConnectionPool | None = None
_saver: PostgresSaver | None = None


def _psycopg_dsn() -> str:
    """settings.postgres_dsn's query string (`?ssl=require`) is asyncpg's
    own spelling, not libpq's `sslmode=require` - passing it to psycopg
    as-is either gets silently ignored or rejected depending on the param;
    stripped here and passed explicitly via the pool's own kwargs instead."""
    parts = urlsplit(settings.postgres_dsn)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _open_and_setup() -> PostgresSaver:
    pool = ConnectionPool(
        _psycopg_dsn(),
        min_size=1,
        max_size=5,
        kwargs={"autocommit": True, "prepare_threshold": 0, "sslmode": "require"},
    )
    saver = PostgresSaver(conn=pool)
    saver.setup()
    global _pool
    _pool = pool
    return saver


async def get_checkpointer() -> PostgresSaver:
    """Opens the pool + runs the checkpointer's own idempotent .setup() on
    first call (creates its checkpoints/checkpoint_blobs/checkpoint_writes
    tables if missing — safe every boot, same as init_schema()'s Neo4j
    constraints). All blocking psycopg I/O wrapped in to_thread so this
    stays a well-behaved async call for main.py's lifespan. Call once at
    startup; subsequent calls just return the cached instance."""
    global _saver
    if _saver is None:
        _saver = await asyncio.to_thread(_open_and_setup)
    return _saver


async def close_checkpointer() -> None:
    global _pool, _saver
    if _pool is not None:
        await asyncio.to_thread(_pool.close)
    _pool = None
    _saver = None
