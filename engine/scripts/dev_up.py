"""One command from a clone to a running, seeded engine.

The manual path is five commands across two terminals — start PostgreSQL, bootstrap
the roles, migrate, serve, seed — and each one has a failure a first-time user hits:
a stale virtualenv from an earlier attempt, a socket URL that is not ``localhost:5432``,
a database nobody created, an environment variable the next script does not read. This
runs the same sequence in the same order and prints the only two things a person needs:

    .venv/bin/python scripts/dev_up.py        # or: make dev
    # console:   http://127.0.0.1:8000/console
    # admin key: ak_dev_...

Development only. It starts the bundled dev PostgreSQL (a ``dev`` extra) when no
database URL is supplied, creates a throwaway synthetic tenant, and echoes a key to
the terminal. The image path does none of those things.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

ENGINE = Path(__file__).resolve().parent.parent
STATE = ENGINE / ".adapt-sandbox.json"
DEFAULT_MASTER_KEY = "dev-master-key-32-bytes-long-xxxx"
DEFAULT_PEPPER = "dev-pepper-synthetic-only"


def _say(message: str) -> None:
    print(message, flush=True)


def _run(cmd: list[str], env: dict[str, str], label: str) -> int:
    _say(f"\n— {label}")
    result = subprocess.run(cmd, cwd=str(ENGINE), env=env, check=False)
    if result.returncode != 0:
        print(f"error: {label} failed (exit {result.returncode})", file=sys.stderr)
    return result.returncode


def _with_role(url: str, role: str, database: str) -> str:
    """Rewrite the user and database of a connection URL, keeping host and query.

    Works for a TCP URL and for the socket URL the bundled server prints —
    ``postgresql://postgres:@/postgres?host=/tmp/adapt_pg_dev`` — where the host is
    empty and the socket path lives in the query string.
    """
    parts = urlsplit(url)
    host = parts.netloc.rsplit("@", 1)[-1]
    netloc = f"{role}:{password_for(role)}@{host}"
    return urlunsplit((parts.scheme, netloc, f"/{database}", parts.query, parts.fragment))


def password_for(role: str) -> str:
    """Password for a dev role; empty is correct for socket/trust auth."""
    name = "ADAPT_OWNER_PASSWORD" if role == "adapt_owner" else "ADAPT_APP_PASSWORD"
    return os.environ.get(name, "")


def _start_bundled_postgres(env: dict[str, str]) -> tuple[subprocess.Popen[str], str]:
    _say("— starting the bundled PostgreSQL (dev only)")
    proc = subprocess.Popen(
        [sys.executable, "scripts/dev_postgres.py"],
        cwd=str(ENGINE),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    if proc.stdout is None:  # pragma: no cover - PIPE always yields a stream
        raise SystemExit("error: could not read the PostgreSQL URL")
    url = proc.stdout.readline().strip()
    if not url.startswith("postgresql://"):
        print("error: the bundled server did not print a URL", file=sys.stderr)
        raise SystemExit(1)
    _say(f"  {url}")
    return proc, url


def _wait_for_health(base: str, server: subprocess.Popen[str], timeout: float = 45.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if server.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(f"{base}/v1/health", timeout=1) as response:
                if response.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            time.sleep(0.25)
    return False


def _state(path: Path) -> dict[str, object]:
    if not path.exists():
        return {}
    raw: object = json.loads(path.read_text())
    if not isinstance(raw, dict):
        return {}
    return {str(key): value for key, value in raw.items()}


def _print_handoff(base: str, state: dict[str, object], seeded: bool) -> None:
    learners = state.get("learners")
    detail = "run `.venv/bin/adapt sandbox seed` in another shell"
    if isinstance(learners, dict) and learners:
        detail = f"learner {next(iter(learners.values()))}"
    _say("")
    _say("=" * 70)
    _say(f"console      {base}/console")
    _say(f"detail view  {detail}")
    key = str(state.get("key", ""))
    if key:
        _say(f"admin key    {key}")
    _say("=" * 70)
    if not seeded:
        _say("nothing is seeded yet.")
    _say("Ctrl-C to stop.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--slug", default="adapt-dev")
    parser.add_argument("--database", default="adapt")
    parser.add_argument("--postgres-url", default=os.environ.get("ADAPT_TEST_DATABASE_URL", ""))
    parser.add_argument("--no-seed", action="store_true")
    args = parser.parse_args(argv)

    port = int(args.port)
    database = str(args.database)
    slug = str(args.slug)
    env = dict(os.environ)
    env.setdefault("ADAPT_ENV", "development")
    env.setdefault("ADAPT_MASTER_KEY", DEFAULT_MASTER_KEY)
    env.setdefault("ADAPT_KEY_PEPPER", DEFAULT_PEPPER)

    postgres: subprocess.Popen[str] | None = None
    server: subprocess.Popen[str] | None = None
    try:
        admin_url = str(args.postgres_url)
        if admin_url:
            _say(f"— using the database you supplied\n  {admin_url}")
        else:
            postgres, admin_url = _start_bundled_postgres(env)

        env["ADAPT_BOOTSTRAP_DATABASE_URL"] = admin_url
        env["ADAPT_TEST_DATABASE_URL"] = admin_url
        env["ADAPT_DATABASE_NAME"] = database
        if _run([sys.executable, "scripts/bootstrap_db.py"], env, "creating roles and database"):
            return 1

        env["ADAPT_MIGRATION_DATABASE_URL"] = _with_role(admin_url, "adapt_owner", database)
        if _run([sys.executable, "-m", "alembic", "upgrade", "head"], env, "migrating"):
            return 1

        env["ADAPT_DATABASE_URL"] = _with_role(admin_url, "adapt_app", database)
        base = f"http://127.0.0.1:{port}"
        cli = Path(sys.executable).with_name("adapt")
        entry = [str(cli)] if cli.exists() else [sys.executable, "-m", "adapt_engine.cli"]

        _say(f"\n— serving on {base}")
        server = subprocess.Popen(
            [*entry, "sandbox", "console", "--port", str(port)],
            cwd=str(ENGINE),
            env=env,
            text=True,
        )
        if not _wait_for_health(base, server):
            print("error: the app did not answer /v1/health", file=sys.stderr)
            return 1

        state = _state(STATE)
        seeded = bool(state.get("key")) and str(state.get("slug", "")) == slug
        if not args.no_seed and not seeded:
            if _run([*entry, "sandbox", "seed", "--slug", slug], env, "seeding the sandbox"):
                return 1
            state = _state(STATE)
            seeded = bool(state.get("key"))
        _print_handoff(base, state, seeded)

        while server.poll() is None:
            time.sleep(0.2)
        return int(server.returncode or 0)
    except KeyboardInterrupt:
        _say("\nstopping")
        return 0
    finally:
        for proc in (server, postgres):
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
