"""Create the two database roles, and point the database at the owner.

This runs *before* Alembic, as an administrator: a migration cannot create the
role that owns its own tables. It is idempotent and re-asserts the role
attributes, because a role created by hand with ``BYPASSRLS`` would silently
defeat every policy in the schema.

Environment:
    ADAPT_BOOTSTRAP_DATABASE_URL  admin connection
    ADAPT_DATABASE_NAME           database to create-owned-by adapt_owner
                                  (default: the database in the admin URL)
    ADAPT_OWNER_PASSWORD          optional; omit for socket/trust auth
    ADAPT_APP_PASSWORD            optional; omit for socket/trust auth

The admin connection falls back to ``ADAPT_TEST_DATABASE_URL`` and then
``ADAPT_MIGRATION_DATABASE_URL``, because the README told first-time users to
export one of those and this script then refused to run — a documented path that
could not be followed. Fallbacks are printed, never silent.

If ``ADAPT_DATABASE_NAME`` names a database that does not exist, it is created
and owned by ``adapt_owner``. It used to be a warning, which left the documented
``.../adapt`` URL unrunnable against a fresh cluster: the app role can connect to
a database nobody created. ``CREATE DATABASE`` cannot run inside a transaction,
so that step uses its own autocommit connection.
"""

from __future__ import annotations

import os
import sys

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from adapt_engine.db.roles import APP_ROLE, OWNER_ROLE, ensure_roles


def _admin_url() -> tuple[str, str]:
    """The first administrative URL that is set, and which variable supplied it."""
    for name in (
        "ADAPT_BOOTSTRAP_DATABASE_URL",
        "ADAPT_TEST_DATABASE_URL",
        "ADAPT_MIGRATION_DATABASE_URL",
    ):
        value = os.environ.get(name, "").strip()
        if value:
            return value, name
    return "", ""


def _database_exists(engine: Engine, name: str) -> bool:
    with engine.connect() as conn:
        found = conn.execute(
            text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": name}
        ).scalar_one_or_none()
    return found is not None


def _create_database(engine: Engine, name: str) -> None:
    # CREATE DATABASE cannot run inside a transaction block, so it gets a
    # connection of its own with autocommit. The name is an identifier, not a
    # value: it is quoted the way Postgres expects, and the role is a constant.
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text(f'CREATE DATABASE "{name}" OWNER {OWNER_ROLE}'))


def main() -> int:
    admin_url, source = _admin_url()
    if not admin_url:
        print(
            "error: no administrative connection. Set ADAPT_BOOTSTRAP_DATABASE_URL "
            "(or ADAPT_TEST_DATABASE_URL) to a superuser URL — the bundled server prints one.",
            file=sys.stderr,
        )
        return 1
    if source != "ADAPT_BOOTSTRAP_DATABASE_URL":
        print(f"using {source} as the administrative connection")

    parsed = make_url(admin_url)
    database_name = os.environ.get("ADAPT_DATABASE_NAME", "").strip() or (parsed.database or "")

    engine = create_engine(admin_url, future=True)
    try:
        # Roles first, in their own transaction: on a fresh cluster the owner role
        # does not exist yet, and CREATE DATABASE ... OWNER needs it to exist. The
        # order is the whole reason a first run used to fail on a clean machine.
        with engine.begin() as conn:
            ensure_roles(
                conn,
                owner_password=os.environ.get("ADAPT_OWNER_PASSWORD") or None,
                app_password=os.environ.get("ADAPT_APP_PASSWORD") or None,
            )
        if database_name and not _database_exists(engine, database_name):
            _create_database(engine, database_name)
            print(f"database {database_name}: created, owner {OWNER_ROLE}")
        with engine.begin() as conn:
            if database_name:
                # Owning the database is what lets adapt_owner create tables
                # (and the Alembic version table) without being superuser.
                current_owner = conn.execute(
                    text("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = :n"),
                    {"n": database_name},
                ).scalar_one_or_none()
                if current_owner is not None and current_owner != OWNER_ROLE:
                    conn.execute(text(f'ALTER DATABASE "{database_name}" OWNER TO {OWNER_ROLE}'))
                    print(f"database {database_name}: owner {current_owner} -> {OWNER_ROLE}")
                elif current_owner is None:
                    print(f"warning: database {database_name} does not exist", file=sys.stderr)
        print(f"roles ready: {OWNER_ROLE} (owner, migrations), {APP_ROLE} (runtime, DML only)")
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
