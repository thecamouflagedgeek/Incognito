"""Verified staff principal contract for the vault and HR routes.

The completed staff-authentication project must install
``app.state.auth_provider = <provider>`` where ``provider.verify(request)`` returns either ``None``
(no valid credential) or a ``StaffPrincipal`` (or a dict with id/subject, name, role, title) derived
from a server-verified session or token. The provider must never trust ``X-Staff-Id`` or the stub
``X-Stub-Admin`` shared secret.

The vault consumes only this verified principal; it never treats a client-supplied staff id header
as authentication. Until a provider is installed, non-production may explicitly enable the stub
header stand-in (``ALLOW_STUB_STAFF_AUTH=true``); production fails closed. This is a documented
cross-developer dependency, not a claim of production authentication.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class StaffPrincipal:
    id: str
    name: str
    role: str
    title: str = ""
    source: str = "verified_auth"


class AuthProvider(Protocol):
    def verify(self, request: Any) -> StaffPrincipal | dict | None: ...
