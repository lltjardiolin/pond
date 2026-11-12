"""Connection pool and forward-only SQL migrations."""
from pathlib import Path

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from .config import Settings

MIGRATIONS = Path(__file__).parent / "migrations"


def make_pool(settings: Settings) -> AsyncConnectionPool:
    # Small pool: the host is shared with other services (08 report: pool max 10).
    return AsyncConnectionPool(
        settings.dsn(), min_size=1, max_size=10, open=False, kwargs={"row_factory": dict_row}
    )


async def migrate(pool: AsyncConnectionPool) -> list[str]:
    """Apply every migrations/NNN_*.sql not yet recorded, each in its own transaction."""
    applied = []
    async with pool.connection() as conn:
        await conn.execute(
            "create table if not exists schema_migrations "
            "(version text primary key, applied_at timestamptz not null default now())"
        )
        done = {r["version"] for r in await (await conn.execute("select version from schema_migrations")).fetchall()}
        for path in sorted(MIGRATIONS.glob("*.sql")):
            if path.stem in done:
                continue
            async with conn.transaction():
                await conn.execute(path.read_text())
                await conn.execute("insert into schema_migrations (version) values (%s)", (path.stem,))
            applied.append(path.stem)
    return applied
