import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_dotenv_file(dotenv_path=None):
    """Load key=value pairs from .env if present without overwriting existing environment variables."""
    target = dotenv_path or os.path.join(BASE_DIR, ".env")
    if os.path.exists(target):
        with open(target, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_dotenv_file(os.environ.get("RML_ENV_FILE") or None)


class Config:
    """Centralized configuration for the RML Construction Supply Flask application."""

    BASE_DIR = BASE_DIR
    ENV_MODE = (os.environ.get("FLASK_ENV") or os.environ.get("APP_ENV") or "development").strip().lower()
    IS_PRODUCTION = ENV_MODE == "production"
    IS_TESTING = ENV_MODE in ("test", "testing")
    _DEFAULT_DEV_SECRET = "rml-construction-supply-secret-key"
    _RAW_SECRET = (os.environ.get("FLASK_SECRET_KEY") or "").strip()
    if IS_PRODUCTION and (not _RAW_SECRET or _RAW_SECRET == _DEFAULT_DEV_SECRET or len(_RAW_SECRET) < 16):
        raise RuntimeError(
            "FLASK_SECRET_KEY must be set to a strong random value (16+ chars) when FLASK_ENV=production."
        )
    SECRET_KEY = _RAW_SECRET or _DEFAULT_DEV_SECRET
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    _RAW_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "").strip().lower()
    if _RAW_COOKIE_SECURE in ("1", "true", "yes"):
        SESSION_COOKIE_SECURE = True
    elif _RAW_COOKIE_SECURE in ("0", "false", "no"):
        SESSION_COOKIE_SECURE = False
    else:
        SESSION_COOKIE_SECURE = IS_PRODUCTION
    AUTO_INIT_DB = os.environ.get(
        "AUTO_INIT_DB", "0" if IS_PRODUCTION or IS_TESTING else "1"
    ).strip().lower() in ("1", "true", "yes")
    MAX_CONTENT_LENGTH = int(os.environ.get("MAX_CONTENT_LENGTH_MB", "10")) * 1024 * 1024
    TRUST_PROXY = os.environ.get("TRUST_PROXY", "").lower() in ("1", "true", "yes")
    GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
    GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
    GOOGLE_REDIRECT_URI = os.environ.get("GOOGLE_REDIRECT_URI", "")
    DATABASE_URL = os.environ.get("DATABASE_URL", "")
    if IS_PRODUCTION and not (DATABASE_URL.strip().startswith("postgres://") or DATABASE_URL.strip().startswith("postgresql://")):
        raise RuntimeError(
            "DATABASE_URL must be set to a PostgreSQL connection string when FLASK_ENV=production."
        )
    DATABASE_PATH = os.environ.get(
        "DATABASE_PATH",
        os.path.join(BASE_DIR, "database", "rml_database.db"),
    )
