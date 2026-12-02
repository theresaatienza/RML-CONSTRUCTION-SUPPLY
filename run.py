import os
from app import app

if __name__ == "__main__":
    env_mode = (os.environ.get("FLASK_ENV") or os.environ.get("APP_ENV") or "development").strip().lower()
    debug_flag = env_mode != "production" and os.environ.get("FLASK_DEBUG", "1").lower() in ("1", "true", "yes")
    port = int(os.environ.get("PORT", "5000"))
    app.run(debug=debug_flag, host="0.0.0.0", port=port)
