"""Run the unittest suite against a disposable, local SQLite database only."""
import os
import sys
import unittest
from pathlib import Path
from urllib.parse import urlparse


PROJECT_ROOT = Path(__file__).resolve().parent


def _is_remote_database_url(value):
    value = (value or "").strip()
    if not value:
        return False
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    return parsed.scheme in ("postgres", "postgresql") and host not in {
        "localhost", "127.0.0.1", "::1"
    }


def _test_database_url(test_env_file):
    for line in test_env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and line.startswith("DATABASE_URL="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def main():
    inherited_url = os.environ.get("DATABASE_URL", "")
    if _is_remote_database_url(inherited_url):
        print(
            "Tests stopped: DATABASE_URL is set to a remote database. No app import or database connection was attempted.",
            file=sys.stderr,
        )
        return 2

    test_env_file = PROJECT_ROOT / ".env.test.example"
    if not test_env_file.is_file():
        print("Tests stopped: .env.test.example is missing.", file=sys.stderr)
        return 2
    if _is_remote_database_url(_test_database_url(test_env_file)):
        print("Tests stopped: .env.test.example points to a remote database.", file=sys.stderr)
        return 2

    database_dir = (PROJECT_ROOT / "database").resolve()
    database_dir.mkdir(parents=True, exist_ok=True)
    database_path = (database_dir / f"rml_test_{os.getpid()}.sqlite3").resolve()
    if database_path.parent != database_dir or database_path.exists():
        print("Tests stopped: refusing an unexpected or pre-existing test database path.", file=sys.stderr)
        return 2

    # Set all test-only environment values before unittest imports test modules.
    os.environ["RML_ENV_FILE"] = str(test_env_file)
    os.environ["RML_TEST_DATABASE_PATH"] = str(database_path)
    os.environ["FLASK_ENV"] = "testing"
    os.environ["AUTO_INIT_DB"] = "0"
    os.environ["DATABASE_URL"] = ""
    os.environ["DATABASE_PATH"] = str(database_path)
    os.environ["FLASK_SECRET_KEY"] = "rml-test-only-secret-key"

    try:
        suite = unittest.defaultTestLoader.discover(
            str(PROJECT_ROOT / "tests"), top_level_dir=str(PROJECT_ROOT)
        )
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        return 0 if result.wasSuccessful() else 1
    finally:
        # Remove only the exact per-run SQLite file and SQLite sidecars created above.
        for path in (database_path, Path(str(database_path) + "-wal"), Path(str(database_path) + "-shm")):
            try:
                path.unlink()
            except FileNotFoundError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
