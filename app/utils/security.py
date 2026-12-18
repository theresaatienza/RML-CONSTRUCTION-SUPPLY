from datetime import datetime, timedelta, timezone
from functools import wraps
import math
from flask import flash, jsonify, redirect, request, session, url_for
from app.models.database import get_db

MANILA_TZ = timezone(timedelta(hours=8))
LOCKOUT_THRESHOLD = 5
LOCKOUT_MINUTES = 15


def now_manila():
    """Return current Asia/Manila (UTC+8) naive datetime aligned with database timestamps."""
    return datetime.now(MANILA_TZ).replace(tzinfo=None)


def _parse_lockout_timestamp(val):
    """Parse stored lockout timestamp (string or datetime, naive Manila or tz-aware) into naive Manila datetime."""
    if val is None:
        return None
    if isinstance(val, datetime):
        if val.tzinfo is not None:
            return val.astimezone(MANILA_TZ).replace(tzinfo=None)
        return val
    raw = str(val).strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            return parsed.astimezone(MANILA_TZ).replace(tzinfo=None)
        return parsed
    except ValueError:
        pass
    try:
        return datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _verify_live_session_user():
    """Verify the session user still exists and is active in the database, syncing live role."""
    uid = session.get("user_id")
    if not uid:
        return None
    conn = get_db()
    user = conn.execute(
        "SELECT id, name, email, role, is_active FROM users WHERE id = ?",
        (uid,),
    ).fetchone()
    conn.close()
    if not user or not user["is_active"]:
        session.clear()
        return None
    if session.get("role") != user["role"]:
        session["role"] = user["role"]
    if user["name"] and session.get("user_name") != user["name"]:
        session["user_name"] = user["name"]
    return user


def login_required(role=None):
    """Ensure user is logged in, active in DB, verify role, and prevent cross-portal access."""
    def decorator(f):
        @wraps(f)
        def wrapped(*args, **kwargs):
            is_api = request.path.startswith("/api/")
            had_session = "user_id" in session
            live_user = _verify_live_session_user()
            if not live_user:
                if is_api:
                    msg = (
                        "Your session ended because this account is inactive or suspended."
                        if had_session
                        else "Authentication required."
                    )
                    return jsonify({"ok": False, "error": msg}), 401
                if had_session:
                    flash("Your session ended because this account is inactive or suspended.", "danger")
                else:
                    flash("Please sign in to continue.", "warning")
                if role in ("admin", "staff", "strict_admin"):
                    return redirect(url_for("main.admin_login"))
                elif role == "driver":
                    return redirect(url_for("main.driver_login"))
                else:
                    next_target = request.full_path if (request.query_string and request.query_string.strip()) else request.path
                    if next_target.endswith("?"):
                        next_target = next_target[:-1]
                    return redirect(url_for("main.login", next=next_target))

            user_role = live_user["role"]
            if role:
                if isinstance(role, (list, tuple, set)):
                    allowed_roles = set(role)
                elif role == "strict_admin":
                    allowed_roles = {"admin"}
                elif role in ("admin", "staff"):
                    allowed_roles = {"admin", "staff"}
                else:
                    allowed_roles = {role}

                if user_role not in allowed_roles:
                    if is_api:
                        return jsonify({"ok": False, "error": "Access denied. Insufficient permissions."}), 403
                    if allowed_roles in ({"admin", "staff"}, {"admin"}):
                        flash("Access denied. Restricted to authorized administrators.", "danger")
                        target = url_for("main.admin_login")
                    elif allowed_roles == {"driver"}:
                        flash("Access denied. Restricted to delivery drivers.", "danger")
                        target = url_for("main.driver_login")
                    else:
                        flash("Access denied. Insufficient permissions for this resource.", "danger")
                        target = url_for("main.login")
                    if user_role == "customer":
                        return redirect(url_for("main.customer_catalog"))
                    elif user_role == "driver":
                        return redirect(url_for("main.driver_dashboard"))
                    elif user_role in ("admin", "staff"):
                        return redirect(url_for("main.admin_dashboard"))
                    return redirect(target)
            return f(*args, **kwargs)
        return wrapped
    return decorator


def check_login_rate_limit(conn, user_row, now=None):
    """Checks if account is temporarily locked (5 failed attempts -> 15 min lock) and auto-clears expired locks."""
    if not user_row:
        return False, 0

    row_keys = user_row.keys() if hasattr(user_row, "keys") else ()
    user_id = user_row["id"] if "id" in row_keys else None
    locked_until_val = user_row["locked_until"] if "locked_until" in row_keys else None
    attempts_val = user_row["failed_login_attempts"] if "failed_login_attempts" in row_keys else 0

    if conn is not None and user_id is not None:
        try:
            fresh = conn.execute(
                "SELECT failed_login_attempts, locked_until FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if fresh is not None:
                attempts_val = fresh["failed_login_attempts"]
                locked_until_val = fresh["locked_until"]
        except Exception:
            pass

    ref_now = now if now is not None else now_manila()

    if locked_until_val:
        locked_until = _parse_lockout_timestamp(locked_until_val)
        if locked_until is not None and ref_now < locked_until:
            diff_sec = (locked_until - ref_now).total_seconds()
            rem_min = max(1, int(math.ceil(diff_sec / 60.0)))
            return True, rem_min
        # Lockout has expired (or was malformed) -> clear lock and reset counter immediately
        if conn is not None and user_id is not None:
            conn.execute(
                "UPDATE users SET failed_login_attempts = 0, locked_until = NULL WHERE id = ?",
                (user_id,),
            )
            conn.commit()
        return False, 0

    # Guard against stale failed_login_attempts >= threshold when no active lock exists
    if conn is not None and user_id is not None and int(attempts_val or 0) >= LOCKOUT_THRESHOLD:
        conn.execute(
            "UPDATE users SET failed_login_attempts = 0 WHERE id = ?",
            (user_id,),
        )
        conn.commit()

    return False, 0


def record_login_failure(conn, user_id, now=None):
    """Increments failed_login_attempts (starting fresh if prior lockout expired). Locks for 15 minutes at 5 failures."""
    if not user_id:
        return
    ref_now = now if now is not None else now_manila()
    row = conn.execute(
        "SELECT failed_login_attempts, locked_until FROM users WHERE id = ?",
        (user_id,),
    ).fetchone()

    base_attempts = int((row["failed_login_attempts"] if row else 0) or 0)
    existing_lock = _parse_lockout_timestamp(row["locked_until"]) if row else None

    if existing_lock is not None:
        if ref_now < existing_lock:
            # Already actively locked; preserve existing expiration without extending indefinitely
            return
        # Prior lockout expired -> start a fresh 5-attempt window
        base_attempts = 0
    elif base_attempts >= LOCKOUT_THRESHOLD:
        base_attempts = 0

    current_attempts = base_attempts + 1
    if current_attempts >= LOCKOUT_THRESHOLD:
        locked_until = (ref_now + timedelta(minutes=LOCKOUT_MINUTES)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "UPDATE users SET failed_login_attempts = ?, locked_until = ? WHERE id = ?",
            (current_attempts, locked_until, user_id),
        )
    else:
        conn.execute(
            "UPDATE users SET failed_login_attempts = ?, locked_until = NULL WHERE id = ?",
            (current_attempts, user_id),
        )
    conn.commit()


def reset_login_failures(conn, user_id):
    """Resets failed attempts and unlocks account after successful authentication."""
    if not user_id:
        return
    conn.execute(
        "UPDATE users SET failed_login_attempts = 0, locked_until = NULL WHERE id = ?",
        (user_id,),
    )
    conn.commit()


def log_access_event(conn, action, affected_user, performed_by_id, performed_by_name, details=""):
    """Helper to safely record an access or permission management event."""
    try:
        aff_id = None
        aff_name = ""
        aff_email = ""
        aff_role = ""
        if affected_user is not None:
            try:
                aff_id = affected_user["id"]
            except Exception:
                pass
            try:
                aff_name = affected_user["name"] or ""
            except Exception:
                pass
            try:
                aff_email = affected_user["email"] or ""
            except Exception:
                pass
            try:
                aff_role = affected_user["role"] or ""
            except Exception:
                pass

        ip = request.headers.get("X-Forwarded-For", request.remote_addr or "127.0.0.1")
        if ip and "," in ip:
            ip = ip.split(",")[0].strip()

        conn.execute(
            """
            INSERT INTO access_logs (action, affected_user_id, affected_user_name, affected_user_email, affected_user_role, performed_by, performed_by_name, details, ip_address)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (action, aff_id, aff_name, aff_email, aff_role, performed_by_id, performed_by_name, details, ip),
        )
    except Exception:
        pass


def customer_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        live_user = _verify_live_session_user()
        if not live_user:
            flash("Please sign in to continue.", "warning")
            return redirect(url_for("main.login"))
        if live_user["role"] != "customer":
            flash("Customer account access required.", "danger")
            return redirect(url_for("main.home"))
        return f(*args, **kwargs)

    return wrapped
