from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from relay.config import Settings


class Database:
    def __init__(self, settings: Settings) -> None:
        self.engine: AsyncEngine = create_async_engine(
            settings.database_url.get_secret_value(),
            pool_pre_ping=True,
            pool_recycle=1800,
        )
        self.session_factory = async_sessionmaker(
            bind=self.engine,
            expire_on_commit=False,
            autoflush=False,
        )
        self._instance_connection: AsyncConnection | None = None

    async def acquire_instance_lock(self) -> None:
        """Hold one PostgreSQL advisory lock for the whole application lifetime."""
        if self.engine.dialect.name != "postgresql":
            return
        connection = await self.engine.connect()
        acquired = bool(
            await connection.scalar(
                text("SELECT pg_try_advisory_lock(:key)"),
                {"key": 0x544752454C415902},
            )
        )
        if not acquired:
            await connection.close()
            raise RuntimeError("another Telegram Relay application instance is already running")
        self._instance_connection = connection

    async def release_instance_lock(self) -> None:
        connection = self._instance_connection
        self._instance_connection = None
        if connection is not None:
            await connection.execute(
                text("SELECT pg_advisory_unlock(:key)"),
                {"key": 0x544752454C415902},
            )
            await connection.close()

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.session_factory() as session:
            try:
                yield session
                await session.commit()
            except BaseException:
                await session.rollback()
                raise

    async def close(self) -> None:
        await self.release_instance_lock()
        await self.engine.dispose()
