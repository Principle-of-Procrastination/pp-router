import fcntl
import time
import zlib
from pathlib import Path

import asyncpg
from alembic import command
from alembic.config import Config
from sqlalchemy import event, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from pprouter.config import ROOT, Settings
from pprouter.models import Attempt, GatewayRequest

# One gateway per database until rate and concurrency limits are shared (see security.Limits).
WRITER_LOCK_KEY = zlib.crc32(b"pp-router:single-writer")


def migrate(target: Path | Settings):
    settings = target if isinstance(target, Settings) else Settings(database_path=target)
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", settings.migration_url.replace("%", "%%"))
    if settings.is_sqlite:
        settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    command.upgrade(cfg, "head")
    if settings.is_sqlite:
        settings.database_path.chmod(0o600)


def insert(session, entity):
    """INSERT that supports on_conflict_do_nothing on the session's own dialect."""
    dialect = session.bind.dialect.name
    return (postgresql.insert if dialect == "postgresql" else sqlite.insert)(entity)


def lock_dsn(url: str) -> str:
    """The same database URL for a raw asyncpg connection. SQLAlchemy's asyncpg driver
    takes `?ssl=require` (the form PPROUTER_DATABASE_URL uses); asyncpg's own DSN parser
    only knows `sslmode`, so translate it."""
    rest = url.partition("://")[2]
    base, _, query = rest.partition("?")
    params = [p for p in query.split("&") if p]
    params = ["sslmode=" + p[4:] if p.startswith("ssl=") else p for p in params]
    return "postgresql://" + base + ("?" + "&".join(params) if params else "")


async def acquire_single_writer(settings: Settings):
    """Hold an exclusive lock so a second gateway on the same database refuses to start.

    Returns an async release function."""
    message = "Database already has a running gateway. Use one backend process."
    if settings.multi_process:

        async def release_nothing():
            pass

        return release_nothing
    if settings.is_sqlite:
        settings.database_path.parent.mkdir(parents=True, exist_ok=True)
        lock = open(str(settings.database_path) + ".lock", "a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            raise RuntimeError(message) from None

        async def release_file():
            lock.close()

        return release_file
    connection = await asyncpg.connect(lock_dsn(settings.database_url_override), timeout=10)
    if not await connection.fetchval("SELECT pg_try_advisory_lock($1)", WRITER_LOCK_KEY):
        await connection.close()
        raise RuntimeError(message)

    async def release_advisory():
        # Closing the session releases the advisory lock.
        await connection.close()

    return release_advisory


class Database:
    def __init__(self, settings: Settings):
        if settings.is_sqlite:
            self.engine = create_async_engine(settings.database_url, connect_args={"timeout": 5})

            @event.listens_for(self.engine.sync_engine, "connect")
            def sqlite_pragmas(connection, _):
                cursor = connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=5000")
                cursor.close()
        else:
            self.engine = create_async_engine(
                settings.database_url,
                pool_pre_ping=True,
                pool_size=10,
                max_overflow=10,
                connect_args={"timeout": 5, "command_timeout": 30},
            )

        self.session = async_sessionmaker(self.engine, expire_on_commit=False)

    async def recover(self, older_than: float | None = None):
        """Mark requests left running by a dead process as interrupted.

        With one gateway every running row is dead. With several, only rows older than
        the longest possible request can be, so pass that age as older_than."""
        async with self.session.begin() as session:
            for entity in (GatewayRequest, Attempt):
                stale = entity.status == "running"
                if older_than is not None:
                    stale = stale & (entity.started_at < time.time() - older_than)
                await session.execute(
                    update(entity)
                    .where(stale)
                    .values(
                        status="interrupted",
                        error_code="process_interrupted",
                        finished_at=time.time(),
                    )
                )

    async def close(self):
        await self.engine.dispose()
