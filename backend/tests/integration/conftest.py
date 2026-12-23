"""Fixtures for the gated live-Supabase integration suite.

The suite skips cleanly unless ``INCOGNITO_DB_TESTS=1`` plus the required
SUPABASE_URL, SUPABASE_SECRET_KEY, ENCRYPTION_KEY, and DATABASE_URL variables
are provided. The first time any live test asks for ``live``, a read-only
pre-flight inventory runs before any write; it fails the session if unmarked
rows exist.
"""
from __future__ import annotations

import pytest

from tests.integration.live_support import make_live_client_and_context, skip_reason


@pytest.fixture(scope="session")
def live():
    reason = skip_reason()
    if reason:
        pytest.skip(reason)
    _config, _client, ctx = make_live_client_and_context()
    try:
        yield ctx
    finally:
        ctx.artifacts.flush()
