"""The legacy Project.batches JSON column must be migrated into the
batch_assignments table and then dropped (single source of truth)."""
import json

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel.ext.asyncio.session import AsyncSession


@pytest.mark.asyncio
async def test_legacy_batches_json_is_migrated_and_dropped(tmp_path, monkeypatch):
    from app import database

    db_path = tmp_path / "legacy.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")

    # Old schema with the legacy JSON column, holding one project's batches
    async with engine.begin() as conn:
        await conn.execute(text("""
            CREATE TABLE projects (
                id INTEGER PRIMARY KEY, name VARCHAR NOT NULL,
                mode VARCHAR NOT NULL, k_verifiers INTEGER NOT NULL,
                created_at DATETIME, batches JSON, owner_id INTEGER NOT NULL
            )
        """))
        await conn.execute(text(
            "INSERT INTO projects VALUES "
            "(1, 'P', 'split', 1, '2024-01-01', :b, 1)"
        ).bindparams(b=json.dumps({"alice": ["i1", "i2"], "bob": ["i3"]}))
        )

    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(
        database,
        "async_session_factory",
        async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False),
    )

    await database.init_db()

    async with database.async_session_factory() as session:
        rows = (await session.exec(text(
            "SELECT project_id, annotator_username, item_id "
            "FROM batch_assignments ORDER BY item_id"
        ))).all()
        assert list(rows) == [
            (1, "alice", "i1"),
            (1, "alice", "i2"),
            (1, "bob", "i3"),
        ]

        cols = {c[1] for c in (await session.exec(text(
            "PRAGMA table_info(projects)"
        ))).all()}
        assert "batches" not in cols, "legacy column should be dropped"

    # Running init_db again must be idempotent
    await database.init_db()
