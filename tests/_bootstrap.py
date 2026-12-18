"""Fail-closed test database setup, imported before any test imports the Flask app."""
import os
from pathlib import Path
from urllib.parse import urlparse


PROJECT_ROOT = Path(__file__).resolve().parents[1]
TEST_ENV_FILE = PROJECT_ROOT / ".env.test.example"
_INITIALIZED = False


def _remote_database_url(value):
    value = (value or "").strip()
    if not value:
        return False
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    return parsed.scheme in ("postgres", "postgresql") and host not in {
        "localhost", "127.0.0.1", "::1"
    }


def _read_env_file(path):
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def ensure_test_database():
    """Configure and initialize only an isolated SQLite database for tests."""
    global _INITIALIZED
    if _INITIALIZED:
        return

    inherited_url = os.environ.get("DATABASE_URL", "")
    if _remote_database_url(inherited_url):
        raise RuntimeError(
            "Tests stopped: DATABASE_URL points to a remote database. Unset it and use run_tests.py's isolated SQLite configuration."
        )

    if not TEST_ENV_FILE.is_file():
        raise RuntimeError("Tests stopped: .env.test.example is missing.")
    test_settings = _read_env_file(TEST_ENV_FILE)
    if _remote_database_url(test_settings.get("DATABASE_URL", "")):
        raise RuntimeError("Tests stopped: test environment DATABASE_URL points to a remote database.")

    test_db_value = os.environ.get("RML_TEST_DATABASE_PATH", "")
    if test_db_value:
        database_path = Path(test_db_value).resolve()
    else:
        database_path = (PROJECT_ROOT / "database" / "rml_test.sqlite3").resolve()

    database_dir = (PROJECT_ROOT / "database").resolve()
    if database_path.parent != database_dir or not database_path.name.startswith("rml_test"):
        raise RuntimeError("Tests stopped: test database path is outside the dedicated local test database directory.")

    # These values are set before importing config.py or the Flask application.
    os.environ["RML_ENV_FILE"] = str(TEST_ENV_FILE)
    os.environ["FLASK_ENV"] = "testing"
    os.environ["AUTO_INIT_DB"] = "0"
    os.environ["DATABASE_URL"] = ""
    os.environ["DATABASE_PATH"] = str(database_path)
    os.environ.setdefault("FLASK_SECRET_KEY", "rml-test-only-secret-key")
    os.environ["RML_TEST_MODE"] = "1"

    from config import Config

    if Config.AUTO_INIT_DB:
        raise RuntimeError("Tests stopped: AUTO_INIT_DB must be disabled before importing the Flask app.")
    if _remote_database_url(Config.DATABASE_URL):
        raise RuntimeError("Tests stopped: configured test database URL points to a remote database.")

    from app import app
    from app.models import init_db
    from app.models.database import DB_PATH, _is_postgres

    if _is_postgres() or Path(DB_PATH).resolve() != database_path:
        raise RuntimeError("Tests stopped: Flask database connection is not the dedicated local SQLite test database.")

    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    init_db(seed_demo=True)
    _INITIALIZED = True
