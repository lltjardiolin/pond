"""Operator CLI: `uacc-admin migrate | bootstrap | probe`. Runs on the server only."""
import argparse
import asyncio
import json

from . import outbound
from .auth import create_bootstrap_token
from .config import get_settings
from .connectors.hermes import HermesConnector
from .db import make_pool, migrate
from .registry import Registry, load_config, probe, sync_config


async def _run(cmd: str, arg: str | None = None) -> None:
    if cmd == "store-secret":
        # Reads one value on stdin and writes it Fernet-encrypted to a 0600 file (for `vault:` secret refs).
        import os
        import sys
        from pathlib import Path
        from .vault import encrypt
        value = sys.stdin.readline().strip()
        if not arg or not value:
            raise SystemExit("usage: echo VALUE | uacc-admin store-secret /path/to/file.vault")
        target = Path(arg)
        tmp = target.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(encrypt(value))
        os.replace(tmp, target)
        print(f"stored {target}")
        return
    if cmd == "init-master":
        from .dispatch_sig import init_key
        from .vault import init_master
        print("master key created" if init_master() else "master key already exists; left unchanged")
        print("dispatch key created" if init_key() else "dispatch key already exists; left unchanged")
        return
    base = get_settings()
    settings = base.model_copy(update={"database_url": base.database_admin_url,
                                       "database_password_file": base.database_admin_password_file})
    pool = make_pool(settings)
    await pool.open()
    try:
        print("migrations applied:", await migrate(pool) or "none")
        integrations = load_config(settings.integrations_file, tailnet_suffix=settings.tailnet_suffix,
                                   webhook_hosts=settings.webhook_hosts)
        await sync_config(pool, integrations)
        if cmd == "init-app-role":
            import secrets as pysecrets
            from psycopg import sql
            pw_file = settings.database_password_file.parent / "pg_app_password"
            if pw_file.exists():
                password = pw_file.read_text().strip()
            else:
                password = pysecrets.token_urlsafe(24)
                fd = __import__("os").open(pw_file, __import__("os").O_WRONLY | __import__("os").O_CREAT | __import__("os").O_EXCL, 0o600)
                with __import__("os").fdopen(fd, "w") as f:
                    f.write(password)
            async with pool.connection() as conn:
                await conn.execute(sql.SQL("alter role uacc_app with login password {}").format(sql.Literal(password)))
            print(f"uacc_app ready; password in {pw_file}")
        if cmd == "bootstrap":
            token = await create_bootstrap_token(pool)
            print("One-time bootstrap token (valid 30 min, first passkey only):")
            print(token)
        elif cmd == "probe":
            async with outbound.client(settings) as client:  # the agents' address-checked transport
                hermes, registry = HermesConnector(client), Registry(integrations)
                for integration_id in registry.integration_ids():
                    print(json.dumps(await probe(pool, registry, hermes, integration_id)))
    finally:
        await pool.close()


def main() -> None:
    parser = argparse.ArgumentParser(prog="uacc-admin")
    parser.add_argument("command", choices=["migrate", "bootstrap", "probe", "init-master", "init-app-role",
                                            "store-secret"])
    parser.add_argument("arg", nargs="?")
    args = parser.parse_args()
    asyncio.run(_run(args.command, args.arg))


if __name__ == "__main__":
    main()
