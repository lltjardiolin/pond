"""Shared projection of native session lists into the sessions table."""
from datetime import UTC, datetime


def ts(value) -> datetime | None:
    return datetime.fromtimestamp(value, UTC) if isinstance(value, (int, float)) else None


async def upsert_sessions(conn, integration_id: str, profile_key: str, native: list[dict]) -> list[tuple[dict, dict]]:
    """Upsert native session summaries; returns (row, native) pairs where row has the UACC id."""
    out = []
    for s in native:
        row = await (await conn.execute(
            """insert into sessions (integration_id, profile_key, native_session_id, source, title,
                   parent_native_session_id, message_count, started_at, last_active_at, ended_at, synced_at)
               values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
               on conflict (integration_id, profile_key, native_session_id) do update set
                   source = excluded.source, title = excluded.title,
                   parent_native_session_id = excluded.parent_native_session_id,
                   message_count = excluded.message_count, last_active_at = excluded.last_active_at,
                   ended_at = excluded.ended_at, stale = false, synced_at = now()
               returning id, resume_verified""",
            (integration_id, profile_key, s["id"], s.get("source"), s.get("title"), s.get("parent_session_id"),
             s.get("message_count"), ts(s.get("started_at")), ts(s.get("last_active")),
             ts(s.get("ended_at"))))).fetchone()
        out.append((row, s))
    return out
