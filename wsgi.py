"""Production WSGI entrypoint for RML Construction Supply.

Recommended single-worker start command (required for single-instance reservation expiry worker):
    gunicorn -w 1 --threads 8 --timeout 120 -b 0.0.0.0:$PORT wsgi:app
"""
from app import app

__all__ = ["app"]
