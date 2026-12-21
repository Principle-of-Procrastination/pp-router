"""Copy a pp-router SQLite database into an empty Postgres database.

    uv run python scripts/migrate_sqlite_to_pg.py --sqlite data/pprouter.db \
        --postgres postgresql://user:pass@host:5432/pprouter

The Postgres schema is brought to the current Alembic head first. Every table is
copied in foreign-key order inside one transaction; the copy is rolled back unless
every table's row count matches. The gateway must be stopped while this runs.
"""

import argparse
import asyncio
import sys
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import create_async_engine

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pprouter.config import Settings  # noqa: E402
from pprouter.db import migrate  # noqa: E402
from pprouter.models import Base  # noqa: E402

BATCH = 500
# Rows the migrations themselves write into an empty database (seed audit entries).
MIGRATION_SEEDED = {"audit_logs"}


async def counts(connection, tables):
    return {t.name: await connection.scalar(select(func.count()).select_from(t)) for t in tables}


async def copy(sqlite_path: Path, postgres_url: str, replace: bool) -> dict[str, int]:
    source_settings = Settings(database_path=sqlite_path)
    target_settings = Settings(database_path=sqlite_path, database_url_override=postgres_url)
    if not sqlite_path.exists():
        raise SystemExit(f"SQLite database not found: {sqlite_path}")
    await asyncio.to_thread(migrate, source_settings)
    await asyncio.to_thread(migrate, target_settings)
    tables = Base.metadata.sorted_tables
    source = create_async_engine(source_settings.database_url)
    target = create_async_engine(target_settings.database_url)
    try:
        async with source.connect() as src, target.begin() as dst:
            existing = await counts(dst, tables)
            occupied = [n for n, c in existing.items() if c and n not in MIGRATION_SEEDED]
            if occupied and not replace:
                raise SystemExit(
                    "Target already has data in: " + ", ".join(occupied)
                    + ". Use an empty database, or --replace to overwrite it."
                )
            for table in reversed(tables):
                await dst.execute(table.delete())
            expected = await counts(src, tables)
            for table in tables:
                result = await src.stream(select(table))
                async for rows in result.partitions(BATCH):
                    await dst.execute(table.insert(), [dict(r._mapping) for r in rows])
            copied = await counts(dst, tables)
            mismatched = {n: (expected[n], copied[n]) for n in expected if expected[n] != copied[n]}
            if mismatched:
                raise RuntimeError(f"Row counts differ, nothing committed: {mismatched}")
            return copied
    finally:
        await source.dispose()
        await target.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sqlite", required=True, type=Path)
    parser.add_argument("--postgres", required=True)
    parser.add_argument("--replace", action="store_true", help="overwrite a non-empty target")
    args = parser.parse_args()
    copied = asyncio.run(copy(args.sqlite.resolve(), args.postgres, args.replace))
    width = max(len(n) for n in copied)
    for name, count in copied.items():
        print(f"{name:<{width}}  {count}")
    print("Copied; every table's row count matches the source.")


if __name__ == "__main__":
    main()
