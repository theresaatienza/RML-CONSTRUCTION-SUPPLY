"""Clear temporary login lockout state for one explicitly selected user."""
import argparse
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app.models import get_db


def parse_args():
    parser = argparse.ArgumentParser(
        description="Reset login lockout state for exactly one existing user account."
    )
    parser.add_argument(
        "--user-id",
        type=int,
        required=True,
        help="ID of the single account whose temporary lockout state should be reset.",
    )
    args = parser.parse_args()
    if args.user_id <= 0:
        parser.error("--user-id must be a positive integer.")
    return args


def main():
    args = parse_args()
    conn = None
    try:
        conn = get_db()
        target = conn.execute(
            "SELECT id FROM users WHERE id = ?",
            (args.user_id,),
        ).fetchone()
        if target is None:
            print(f"Error: no user account exists with ID {args.user_id}.", file=sys.stderr)
            return 1

        cur = conn.execute(
            "UPDATE users SET failed_login_attempts = 0, locked_until = NULL WHERE id = ?",
            (args.user_id,),
        )
        if cur.rowcount != 1:
            conn.rollback()
            print(
                f"Error: expected to update exactly one account, but the database reported {cur.rowcount} rows. Changes rolled back.",
                file=sys.stderr,
            )
            return 1

        conn.commit()
        print(f"Reset login lock state for user ID {args.user_id}.")
        return 0
    except Exception as exc:
        if conn is not None:
            conn.rollback()
        print(f"Error: could not reset login lock state: {exc}", file=sys.stderr)
        return 1
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
