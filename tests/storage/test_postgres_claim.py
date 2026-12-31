"""SQL-level unit tests for PostgresRunRepository.claim_next without a live DB."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import timedelta

from agentevals.storage.repos.postgres import PostgresRunRepository


class _FakeConn:
    def __init__(self) -> None:
        self.executed: list[str] = []
        self.fetched: list[str] = []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, sql: str, *args) -> None:
        self.executed.append(sql)

    async def fetchrow(self, sql: str, *args):
        self.fetched.append(sql)
        return None


class _FakePool:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn

    @asynccontextmanager
    async def acquire(self):
        yield self._conn


async def test_claim_next_sql_excludes_uploaded_targets():
    conn = _FakeConn()
    repo = PostgresRunRepository(pool=_FakePool(conn), schema="agentevals")  # type: ignore[arg-type]

    claimed = await repo.claim_next(worker_id="w1", lease=timedelta(seconds=30), max_attempts=3)

    assert claimed is None
    assert len(conn.fetched) == 1
    claim_sql = conn.fetched[0]
    assert "spec->'target'->>'kind' IS DISTINCT FROM 'uploaded'" in claim_sql
    assert "FOR UPDATE SKIP LOCKED" in claim_sql
