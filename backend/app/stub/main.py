"""Compatibility entry point for the unified INCOGNITO application."""
from app.application import create_app
from app.core.config import get_settings

app = create_app()

__all__ = ["create_app", "get_settings", "app"]
