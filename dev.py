"""Start everything on this machine with one command: python dev.py

If DATABASE_URL is not set, this uses a private Postgres in .pgdata on port 54329, made with the Postgres
programs already installed here. It never touches another Postgres server. With Docker, use `docker compose up`.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / ".pgdata"
PORT = "54329"


def postgres_bin() -> Path:
    if found := shutil.which("initdb"):
        return Path(found).parent
    candidates = [
        *Path("C:/Program Files/PostgreSQL").glob("*/bin"),
        *Path("/usr/lib/postgresql").glob("*/bin"),
        *Path("/opt/homebrew/opt").glob("postgresql*/bin"),
    ]
    usable = [c for c in candidates if any(c.glob("initdb*"))]
    if not usable:
        sys.exit("Postgres is not installed. Install it, use `docker compose up`, or set DATABASE_URL.")
    return max(usable, key=lambda path: int("".join(filter(str.isdigit, path.parent.name)) or 0))


def start_postgres() -> None:
    programs = postgres_bin()
    quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "stdin": subprocess.DEVNULL}
    if not DATA.exists():
        print("Creating a private Postgres in .pgdata ...")
        with tempfile.TemporaryDirectory() as folder:
            password = Path(folder) / "password"
            password.write_text("careloop")
            subprocess.run(
                [programs / "initdb", "-D", DATA, "-U", "careloop", f"--pwfile={password}", "-A", "scram-sha-256",
                 "-E", "UTF8", "--locale=C"],
                check=True, **quiet,
            )  # fmt: skip
    if subprocess.run([programs / "pg_ctl", "-D", DATA, "status"], **quiet).returncode:
        options = f"-p {PORT} -c listen_addresses=127.0.0.1"
        subprocess.run(
            [programs / "pg_ctl", "-D", DATA, "-o", options, "-l", DATA / "server.log", "-w", "start"],
            check=True, **quiet,
        )  # fmt: skip
    environment = os.environ | {"PGPASSWORD": "careloop"}
    connection = ["-h", "127.0.0.1", "-p", PORT, "-U", "careloop"]
    # Fails harmlessly when the database already exists.
    subprocess.run([programs / "createdb", *connection, "careloop"], env=environment, **quiet)


def main() -> None:
    from careloop.config import get_settings
    from careloop.db import migrate

    if f":{PORT}/" in get_settings().database_url:
        start_postgres()
    migrate()
    subprocess.run([sys.executable, "-m", "careloop", "seed", "--if-empty"], cwd=ROOT, check=True)
    if "--setup-only" in sys.argv:
        return
    os.environ["RUN_WORKER_IN_WEB"] = "true"
    get_settings.cache_clear()
    print("\nOpen http://127.0.0.1:8000 and log in as admin, staff or demo. Password: careloop-dev\n")
    import uvicorn

    uvicorn.run("careloop.web.app:create_app", factory=True, host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()
