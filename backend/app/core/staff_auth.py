"""Staff authentication for the HR API.

- Bearer JWTs are verified before any identity or role is trusted.
- Supabase Auth compatible: asymmetric JWKS verification (ES256/RS256) by default, or an explicitly configured
  legacy HS256 secret (SUPABASE_JWT_SECRET). Missing, expired, or wrongly signed tokens are rejected.
- Identity (sub) and role come from the verified token and the provisioned staff record; client headers are never
  trusted outside development.
- The X-Stub-Admin + X-Staff-Id stand-in works only when APP_ENV=development. It is impossible in production.
"""
from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Any

import jwt
from fastapi import HTTPException, Request
from pydantic import BaseModel

from app.repositories.identity import STAFF_ROLES, is_uuid_subject, normalize_subject

DEV_TOKEN_ISSUER = "incognito-dev"
DEV_TOKEN_TTL_SECONDS = 300


class Staff(BaseModel):
    id: str
    name: str
    role: str
    title: str


@dataclass(frozen=True)
class StaffAuthConfig:
    jwt_secret: str | None = None
    jwks_url: str | None = None
    issuer: str | None = None
    audience: str = "authenticated"
    # Populated only for APP_ENV=development by create_app. Never read from environment in production.
    dev_token_secret: str | None = None

    @classmethod
    def from_env(cls, env: dict[str, str]) -> "StaffAuthConfig":
        supabase_url = (env.get("SUPABASE_URL") or "").strip().rstrip("/")
        jwks_url = (env.get("STAFF_JWKS_URL") or "").strip()
        issuer = (env.get("STAFF_JWT_ISSUER") or "").strip()
        if not jwks_url and supabase_url:
            jwks_url = f"{supabase_url}/auth/v1/.well-known/jwks.json"
        if not issuer and supabase_url:
            issuer = f"{supabase_url}/auth/v1"
        return cls(
            jwt_secret=(env.get("SUPABASE_JWT_SECRET") or "").strip() or None,
            jwks_url=jwks_url or None,
            issuer=issuer or None,
            audience=(env.get("STAFF_JWT_AUDIENCE") or "authenticated").strip(),
        )


@lru_cache(maxsize=8)
def _jwks_client(url: str):
    return jwt.PyJWKClient(url, cache_keys=True)


def _unauthorized(reason: str = "staff_auth_required", message: str = "Valid staff authentication is required."):
    return HTTPException(401, {"reason": reason, "message": message})


def create_dev_token(subject: str, role: str, config: StaffAuthConfig,
                     ttl_seconds: int = DEV_TOKEN_TTL_SECONDS) -> tuple[str, int]:
    """Mint a short-lived HS256 development token. Requires a dev_token_secret (development only)."""
    if not config.dev_token_secret:
        raise RuntimeError("development tokens are disabled")
    ttl = max(1, int(ttl_seconds))
    now = int(time.time())
    claims = {"sub": subject, "exp": now + ttl, "iat": now, "iss": DEV_TOKEN_ISSUER,
              "aud": config.audience, "app_metadata": {"role": role}}
    return jwt.encode(claims, config.dev_token_secret, algorithm="HS256"), ttl


def verify_staff_token(token: str, config: StaffAuthConfig) -> dict[str, Any]:
    """Verify a Supabase Auth compatible JWT. Raises HTTPException(401) for any invalid token."""
    if not token:
        raise _unauthorized()
    if not config.issuer and not config.dev_token_secret:
        raise _unauthorized("auth_not_configured", "Staff auth issuer is not configured.")
    try:
        header = jwt.get_unverified_header(token)
    except Exception:
        raise _unauthorized("invalid_token", "The access token is missing, expired, or invalid.") from None
    alg = header.get("alg")
    attempts: list[tuple[Any, str | None, list[str]]] = []
    if config.jwt_secret:
        # Explicit legacy configuration. Never allow algorithm switching to asymmetric/none.
        if alg == "HS256":
            attempts.append((config.jwt_secret, config.issuer, ["HS256"]))
    elif config.jwks_url and config.issuer:
        if alg in {"ES256", "RS256"}:
            try:
                key = _jwks_client(config.jwks_url).get_signing_key_from_jwt(token).key
                attempts.append((key, config.issuer, [alg]))
            except Exception:
                attempts = []
    if config.dev_token_secret and alg == "HS256":
        attempts.append((config.dev_token_secret, DEV_TOKEN_ISSUER, ["HS256"]))
    for key, issuer, algorithms in attempts:
        try:
            claims = jwt.decode(
                token, key, algorithms=algorithms,
                issuer=issuer, audience=config.audience,
                options={"require": ["exp", "sub", "iss", "aud"]},
            )
        except Exception:
            continue
        if not isinstance(claims.get("sub"), str) or not claims["sub"]:
            raise _unauthorized("invalid_token", "The access token has no valid subject.")
        return claims
    raise _unauthorized("invalid_token", "The access token is missing, expired, or invalid.")


def verify_request_token(request: Request) -> dict[str, Any]:
    """Verify the request's Bearer JWT using the app staff auth configuration (no auth header fallback)."""
    authorization = request.headers.get("authorization")
    if not authorization:
        raise _unauthorized()
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise _unauthorized("invalid_token", "Use a Bearer access token.")
    config = request.app.state.staff_auth
    if getattr(request.app.state, "app_env", "production") != "development" and config.dev_token_secret:
        # Defense in depth: even a misconfigured production app never accepts the development signing secret.
        config = replace(config, dev_token_secret=None)
    return verify_staff_token(token.strip(), config)


def resolve_staff(claims: dict[str, Any], repository, app_env: str) -> Staff:
    """Resolve the acting staff record from the verified token subject and database-authoritative role.

    Role claims in the JWT (including user_metadata/app_metadata) are ignored entirely: the role is read from the
    staff identity record, and disabled accounts are refused on every request.
    """
    subject = normalize_subject(claims.get("sub"))
    if subject is None:
        raise _unauthorized("invalid_token", "The access token has no valid subject.")
    if app_env == "production" and not is_uuid_subject(subject):
        raise _unauthorized("invalid_token", "The access token subject is not a valid Supabase Auth UUID.")
    record = repository.get_staff_by_subject(subject)
    if record is None:
        raise _unauthorized("unknown_staff", "No staff account is provisioned for this identity.")
    if normalize_subject(record.subject) != subject:
        raise _unauthorized("unknown_staff", "No staff account is provisioned for this identity.")
    if record.disabled_at is not None:
        raise HTTPException(403, {"reason": "staff_disabled",
                                  "message": "This staff account has been disabled."})
    if record.role not in STAFF_ROLES:
        raise HTTPException(403, {"reason": "invalid_role",
                                  "message": "The provisioned staff role is not valid."})
    return Staff(id=record.staff_id, name=record.name, role=record.role, title=record.title)


def authenticate_onboarding_subject(request: Request) -> str:
    """Verify a Bearer JWT for invitation acceptance before a staff record exists.

    The subject is taken only from a verified token; the client cannot supply or override a staff id.
    """
    claims = verify_request_token(request)
    subject = normalize_subject(claims.get("sub"))
    if subject is None:
        raise _unauthorized("invalid_token", "The access token has no valid subject.")
    if getattr(request.app.state, "app_env", "production") == "production" and not is_uuid_subject(subject):
        raise _unauthorized("invalid_token", "The access token subject is not a valid Supabase Auth UUID.")
    return subject


def authenticate_staff(request: Request) -> Staff:
    """Resolve acting staff from a configured trusted provider or a verified bearer JWT."""
    cached = getattr(request.state, "_staff_user", None)
    if cached is not None:
        return cached
    provider = getattr(request.app.state, "auth_provider", None)
    if provider is not None:
        try:
            principal = provider.verify(request)
        except Exception:
            principal = None
        if isinstance(principal, dict):
            staff_id = principal.get("id") or principal.get("subject")
            name, role, title = principal.get("name"), principal.get("role"), principal.get("title")
        else:
            staff_id = getattr(principal, "id", None) or getattr(principal, "subject", None)
            name = getattr(principal, "name", None)
            role = getattr(principal, "role", None)
            title = getattr(principal, "title", None)
        if not staff_id or role not in STAFF_ROLES:
            raise _unauthorized()
        user = Staff(id=staff_id, name=name or staff_id, role=role, title=title or "")
        request.state._staff_user = user
        return user
    authorization = request.headers.get("authorization")
    if authorization:
        claims = verify_request_token(request)
        user = resolve_staff(claims, request.app.state.identity_repository,
                             getattr(request.app.state, "app_env", "production"))
        request.state._staff_user = user
        return user

    # Stand-in auth: development only. In production (and test) this block is unreachable.
    if (getattr(request.app.state, "app_env", "production") == "development"
            and getattr(request.app.state, "stub_staff_auth_permitted", True)):
        admin_key = getattr(request.app.state, "admin_key", "")
        x_stub_admin = request.headers.get("x-stub-admin")
        x_staff_id = request.headers.get("x-staff-id")
        if admin_key and x_stub_admin and secrets.compare_digest(admin_key, x_stub_admin):
            record = request.app.state.identity_repository.get_staff(x_staff_id or "")
            if record is None:
                raise _unauthorized("unknown_staff", "Unknown staff identity.")
            if record.disabled_at is not None:
                raise HTTPException(403, {"reason": "staff_disabled",
                                          "message": "This staff account has been disabled."})
            user = Staff(id=record.staff_id, name=record.name, role=record.role, title=record.title)
            request.state._staff_user = user
            return user
        if x_stub_admin is not None or x_staff_id is not None:
            raise _unauthorized()

    raise _unauthorized()
