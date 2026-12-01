import os
from flask import Flask, session
from config import Config
from app.models import init_db, get_db
from app.routes import main_bp, verify_bp


def create_app(config_class=Config):
    """Application factory creating and configuring the RML Construction Supply Flask instance."""
    base_dir = config_class.BASE_DIR
    flask_app = Flask(
        __name__,
        template_folder=os.path.join(base_dir, "templates"),
        static_folder=os.path.join(base_dir, "static"),
        static_url_path="/static",
    )
    flask_app.secret_key = config_class.SECRET_KEY
    flask_app.config["SESSION_COOKIE_HTTPONLY"] = config_class.SESSION_COOKIE_HTTPONLY
    flask_app.config["SESSION_COOKIE_SAMESITE"] = config_class.SESSION_COOKIE_SAMESITE
    flask_app.config["SESSION_COOKIE_SECURE"] = config_class.SESSION_COOKIE_SECURE
    flask_app.config["GOOGLE_CLIENT_ID"] = config_class.GOOGLE_CLIENT_ID
    flask_app.config["GOOGLE_CLIENT_SECRET"] = config_class.GOOGLE_CLIENT_SECRET
    flask_app.config["GOOGLE_REDIRECT_URI"] = config_class.GOOGLE_REDIRECT_URI

    os.makedirs(os.path.dirname(config_class.DATABASE_PATH), exist_ok=True)
    init_db()

    flask_app.register_blueprint(main_bp)
    flask_app.register_blueprint(verify_bp)

    @flask_app.context_processor
    def inject_globals():
        """Inject current user, cart item count, unread notification count, and Google Client ID into templates."""
        cart_count = 0
        unread_notifications_count = 0
        user = None
        if "user_id" in session:
            conn = get_db()
            user = conn.execute(
                """
                SELECT u.id, u.staff_id, u.name, u.email, u.phone, u.address,
                       u.role, u.is_active, u.created_at, u.avatar_url,
                       CASE WHEN u.role = 'customer' THEN (
                           SELECT COUNT(*)
                           FROM cart_items ci
                           JOIN products p ON ci.product_id = p.id
                           LEFT JOIN product_variations pv ON ci.variation_id = pv.id
                           WHERE ci.user_id = u.id
                             AND p.is_active = 1
                             AND (ci.variation_id IS NULL OR pv.is_available = 1)
                       ) ELSE 0 END AS _cart_count,
                       CASE WHEN u.role = 'customer' THEN (
                           SELECT COUNT(*) FROM notifications n WHERE n.user_id = u.id AND n.is_read = 0
                       ) ELSE 0 END AS _unread_count
                FROM users u
                WHERE u.id = ? AND u.is_active = 1
                """,
                (session["user_id"],),
            ).fetchone()
            conn.close()
            if not user:
                session.clear()
            elif user["role"] == "customer":
                cart_count = int(user["_cart_count"] or 0)
                unread_notifications_count = int(user["_unread_count"] or 0)
        google_client_id = (os.environ.get("GOOGLE_CLIENT_ID") or flask_app.config.get("GOOGLE_CLIENT_ID") or "").strip()
        google_client_secret = (os.environ.get("GOOGLE_CLIENT_SECRET") or flask_app.config.get("GOOGLE_CLIENT_SECRET") or "").strip()
        return dict(
            current_user=user,
            cart_count=cart_count,
            unread_notifications_count=unread_notifications_count,
            google_client_id=google_client_id,
            google_oauth_ready=bool(google_client_id and google_client_secret),
        )

    return flask_app


app = create_app()

__all__ = ["app", "create_app"]
