"""Canonical INCOGNITO API entry point.

One app, one route layout:
- Employee contract routes at /: /reports, /categories, /classify, /zk/*, /audit/cases/*, /witness-invitations, /health
- HR staff routes: /hr/* (verified bearer JWT, explicit default-deny policies)
- Legacy service routes: /api/v1/*
- Development-only stand-ins: /_stub/* (APP_ENV=development only)
"""
from app.application import create_app
from app.core.config import get_settings

app = create_app()

__all__ = ["app", "get_settings"]
