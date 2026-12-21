"""Compatibility entry point for the integration backend.

The canonical app factory now lives in app.application.create_app (also used by app.main:app).
Run: cd backend && ../.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
"""
from app.application import create_app

app = create_app()

__all__ = ["app", "create_app"]
