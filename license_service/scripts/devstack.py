#!/usr/bin/env python3
"""Reproducible, fully-local dev stack for the Trove license service.

No Docker and no admin required: downloads the Python deps as a local wheelhouse
and a **portable PostgreSQL** (Zonky embedded-postgres binaries), initializes a
throwaway cluster, applies the Alembic migrations, and runs the service/tests
against that real Postgres.

Everything lands in one durable directory (default: ``%LOCALAPPDATA%\\trove-devstack``
on Windows, ``~/.trove-devstack`` elsewhere; override with ``--dest`` or
``$TROVE_DEVSTACK``). That directory is disposable — delete it to start clean.

Usage:
    python license_service/scripts/devstack.py setup        # download + install + init DB
    python license_service/scripts/devstack.py start|stop|status
    python license_service/scripts/devstack.py url          # print the DB URL
    python license_service/scripts/devstack.py migrate      # alembic upgrade head
    python license_service/scripts/devstack.py serve        # run uvicorn (foreground)
    python license_service/scripts/devstack.py test         # pytest against the local DB

`setup` is idempotent and accepts ``--jar <path>`` to reuse an already-downloaded
Zonky jar instead of fetching it.

NOTE: the portable binaries are Windows-amd64 (this project's platform). On other
OSes, install PostgreSQL yourself and point TROVE_TEST_DATABASE_URL / TROVE_DATABASE_URL at it.
"""

from __future__ import annotations

import argparse
import glob
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
import zipfile
from pathlib import Path

PG_VERSION = "16.4.0"
ZONKY_JAR_URL = (
    "https://repo1.maven.org/maven2/io/zonky/test/postgres/"
    f"embedded-postgres-binaries-windows-amd64/{PG_VERSION}/"
    f"embedded-postgres-binaries-windows-amd64-{PG_VERSION}.jar"
)
PORT = int(os.environ.get("TROVE_DEVSTACK_PORT", "54329"))
DB_USER = "trove"
DB_NAME = "trove"

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICE_DIR = REPO_ROOT / "license_service"
# Run as a script, sys.path[0] is this script's own dir, so `import
# license_service` (e.g. in serve(), to mint the signing key) would fail with
# ModuleNotFoundError. Put the repo root on the path for this process too; the
# uvicorn subprocess already gets it via PYTHONPATH.
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
REQS_DEV = SERVICE_DIR / "requirements-dev.txt"


def dest_dir(explicit: str | None = None) -> Path:
    if explicit:
        base = Path(explicit)
    elif os.environ.get("TROVE_DEVSTACK"):
        base = Path(os.environ["TROVE_DEVSTACK"])
    elif os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "trove-devstack"
    else:
        base = Path.home() / ".trove-devstack"
    base.mkdir(parents=True, exist_ok=True)
    return base


def paths(dest: Path) -> dict:
    return {
        "pgsql": dest / "pgsql",
        "bin": dest / "pgsql" / "bin",
        "data": dest / "pgdata",
        "wheelhouse": dest / "wheelhouse",
        "log": dest / "pg.log",
        "keyfile": dest / "service_ed25519.key",
    }


def exe(bin_dir: Path, name: str) -> str:
    return str(bin_dir / (name + (".exe" if os.name == "nt" else "")))


def db_url(driver: bool = True) -> str:
    scheme = "postgresql+psycopg" if driver else "postgresql"
    return f"{scheme}://{DB_USER}@localhost:{PORT}/{DB_NAME}"


def run(cmd, **kw):
    print("  $ " + " ".join(str(c) for c in cmd))
    # No popup console windows on Windows: pg_ctl/initdb/postgres/uvicorn are
    # console apps, and launched from a windowless parent each would flash a
    # terminal. CREATE_NO_WINDOW suppresses that for every spawn routed here.
    if os.name == "nt":
        kw["creationflags"] = kw.get("creationflags", 0) | subprocess.CREATE_NO_WINDOW
    return subprocess.run(cmd, **kw)


# --- setup steps -----------------------------------------------------------

def install_wheels(p: dict) -> None:
    """Build an offline wheelhouse + install. Best-effort: a slow/failed download
    does not block the (already-installed) deps or the Postgres setup."""
    print("== deps: build local wheelhouse + install (wheels-only) ==")
    p["wheelhouse"].mkdir(parents=True, exist_ok=True)
    try:
        run([sys.executable, "-m", "pip", "download", "--only-binary=:all:",
             "-r", str(REQS_DEV), "-d", str(p["wheelhouse"])], check=True)
        run([sys.executable, "-m", "pip", "install", "--no-index",
             "--find-links", str(p["wheelhouse"]), "-r", str(REQS_DEV)], check=True)
    except subprocess.CalledProcessError as exc:
        print(f"  WARNING: wheelhouse build/install failed ({exc}); "
              "deps may already be installed. Re-run `pip install -r "
              f"{REQS_DEV.name}` if imports fail.")


def _copy_msvc_runtime(bin_dir: Path) -> None:
    """Zonky's Windows binaries need the MSVC runtime; copy it in if missing."""
    needed = ["vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll"]
    search = [Path(sys.base_prefix), Path(sys.prefix),
              Path(r"C:\Program Files"), Path(r"C:\Program Files (x86)")]
    for dll in needed:
        if (bin_dir / dll).exists():
            continue
        for root in search:
            if not root.exists():
                continue
            hits = glob.glob(str(root / "**" / dll), recursive=True)
            if hits:
                shutil.copy2(hits[0], bin_dir / dll)
                print(f"  copied runtime {dll} <- {hits[0]}")
                break
        else:
            print(f"  WARNING: {dll} not found; initdb may fail with 0xC0000135")


def install_postgres(p: dict, jar: str | None) -> None:
    if (p["bin"] / ("initdb.exe" if os.name == "nt" else "initdb")).exists():
        print("== postgres binaries already present ==")
    else:
        print("== postgres: download + extract portable binaries ==")
        if os.name != "nt":
            sys.exit("Portable binaries here are Windows-only; install Postgres yourself.")
        jar_path = Path(jar) if jar else (p["pgsql"].parent / "pg.jar")
        if not jar_path.exists():
            print(f"  downloading {ZONKY_JAR_URL}")
            urllib.request.urlretrieve(ZONKY_JAR_URL, jar_path)
        tmp = p["pgsql"].parent / "_jar_tmp"
        with zipfile.ZipFile(jar_path) as z:
            txz = [n for n in z.namelist() if n.endswith(".txz")][0]
            z.extract(txz, tmp)
        p["pgsql"].mkdir(parents=True, exist_ok=True)
        with tarfile.open(tmp / txz, "r:xz") as t:
            t.extractall(p["pgsql"])
        shutil.rmtree(tmp, ignore_errors=True)
    if os.name == "nt":
        _copy_msvc_runtime(p["bin"])


def init_cluster(p: dict) -> None:
    if (p["data"] / "PG_VERSION").exists():
        print("== cluster already initialized ==")
        return
    print("== initdb (trust auth, user 'trove') ==")
    run([exe(p["bin"], "initdb"), "-D", str(p["data"]), "-U", DB_USER,
         "-A", "trust", "-E", "UTF8", "--no-locale"], check=True)


def is_running(p: dict) -> bool:
    r = subprocess.run([exe(p["bin"], "pg_ctl"), "-D", str(p["data"]), "status"],
                       capture_output=True, text=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return r.returncode == 0


def start(p: dict) -> None:
    if is_running(p):
        print(f"== already running on :{PORT} ==")
        return
    print(f"== starting postgres on :{PORT} ==")
    run([exe(p["bin"], "pg_ctl"), "-D", str(p["data"]), "-l", str(p["log"]),
         "-o", f"-p {PORT} -c listen_addresses=localhost", "-w", "start"], check=True)


def stop(p: dict) -> None:
    run([exe(p["bin"], "pg_ctl"), "-D", str(p["data"]), "-m", "fast", "stop"])


def ensure_db() -> None:
    import psycopg

    for _ in range(20):
        try:
            with psycopg.connect(
                f"postgresql://{DB_USER}@localhost:{PORT}/postgres", autocommit=True
            ) as c:
                if not c.execute(
                    "SELECT 1 FROM pg_database WHERE datname=%s", (DB_NAME,)
                ).fetchone():
                    c.execute(f"CREATE DATABASE {DB_NAME}")
                    print(f"  created database {DB_NAME}")
                else:
                    print(f"  database {DB_NAME} present")
            return
        except Exception:
            time.sleep(0.5)
    sys.exit("could not connect to Postgres to create the database")


def migrate() -> None:
    print("== alembic upgrade head ==")
    env = {**os.environ, "TROVE_DATABASE_URL": db_url()}
    run([sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(SERVICE_DIR), env=env, check=True)


def serve(p: dict) -> None:
    if not p["keyfile"].exists():
        from license_service import _crypto as c  # type: ignore

        p["keyfile"].write_text(c.b64u_encode(c.gen_private_seed()), encoding="utf-8")
    # A stable local admin token so the admin console works out of the box in
    # dev. Persist it next to the signing key; override with TROVE_ADMIN_TOKEN.
    admin_token = os.environ.get("TROVE_ADMIN_TOKEN")
    if not admin_token:
        tok_file = p["keyfile"].parent / "admin_token.txt"
        if not tok_file.exists():
            import secrets

            tok_file.write_text(secrets.token_hex(16), encoding="utf-8")
        admin_token = tok_file.read_text(encoding="utf-8").strip()
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO_ROOT),
        "TROVE_DATABASE_URL": db_url(),
        "TROVE_SERVICE_PRIVKEY": p["keyfile"].read_text(encoding="utf-8").strip(),
        "TROVE_ADMIN_TOKEN": admin_token,
    }
    print(f"== serving on http://127.0.0.1:8900 (DB {db_url()}) ==")
    print("   website : http://127.0.0.1:8900/            (anonymous onboarding + status)")
    print("   admin   : http://127.0.0.1:8900/admin       (operator console)")
    print(f"   admin token: {admin_token}")
    run([sys.executable, "-m", "uvicorn", "--factory",
         "license_service.app:create_app", "--host", "127.0.0.1", "--port", "8900"],
        cwd=str(REPO_ROOT), env=env)


def test() -> None:
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT),
           "TROVE_TEST_DATABASE_URL": db_url()}
    run([sys.executable, "-m", "pytest", str(REPO_ROOT / "tests" / "trove"), "-q"],
        cwd=str(REPO_ROOT), env=env, check=False)


def main() -> None:
    ap = argparse.ArgumentParser(description="Trove local dev stack (no Docker).")
    ap.add_argument("command",
                    choices=["setup", "start", "stop", "status", "url", "migrate", "serve", "test"])
    ap.add_argument("--dest", help="durable install dir (default %LOCALAPPDATA%/trove-devstack)")
    ap.add_argument("--jar", help="path to an already-downloaded Zonky jar (skips download)")
    args = ap.parse_args()

    dest = dest_dir(args.dest)
    p = paths(dest)
    print(f"# dev stack dir: {dest}")

    if args.command == "url":
        print(db_url())
    elif args.command == "status":
        print("RUNNING" if is_running(p) else "STOPPED")
    elif args.command == "start":
        start(p)
    elif args.command == "stop":
        stop(p)
    elif args.command == "migrate":
        migrate()
    elif args.command == "serve":
        serve(p)
    elif args.command == "test":
        test()
    elif args.command == "setup":
        # Postgres first (it's what makes testing work); wheelhouse last and
        # best-effort so a slow download never blocks a working DB.
        install_postgres(p, args.jar)
        init_cluster(p)
        start(p)
        ensure_db()
        migrate()
        install_wheels(p)
        print("\nOK. Local Postgres is up. Next:")
        print(f"  DB URL : {db_url()}")
        print(f"  serve  : python {Path(__file__).name} serve")
        print(f"  test   : python {Path(__file__).name} test")


if __name__ == "__main__":
    main()
