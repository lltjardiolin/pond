"""Append-only audit trail (immutability enforced in the database)."""
import json

from psycopg import AsyncConnection


async def record(conn: AsyncConnection, *, action: str, outcome: str, actor_user_id=None, device_id=None,
                 integration_id: str | None = None, profile_key: str | None = None, target: str | None = None,
                 detail: dict | None = None) -> None:
    await conn.execute(
        """insert into audit_log (actor_user_id, device_id, action, integration_id, profile_key, target, outcome, detail)
           values (%s, %s, %s, %s, %s, %s, %s, %s)""",
        (actor_user_id, device_id, action, integration_id, profile_key, target, outcome, json.dumps(detail or {})),
    )
