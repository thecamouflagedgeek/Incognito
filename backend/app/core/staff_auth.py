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
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import jwt
from fastapi import HTTPException, Request
from pydantic import BaseModel

from app.repositories.identity import STAFF_ROLES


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


def verify_staff_token(token: str, config: StaffAuthConfig) -> dict[str, Any]:
    """Verify a Supabase Auth compatible JWT. Raises HTTPException(401) for any invalid token."""
    if not token:
        raise _unauthorized()
    if not config.issuer:
        raise _unauthorized("auth_not_configured", "Staff auth issuer is not configured.")
    try:
        header = jwt.get_unverified_header(token)
        alg = header.get("alg")
        if config.jwt_secret:
            # Explicit legacy configuration. Never allow algorithm switching to asymmetric/none.
            if alg != "HS256":
                raise jwt.InvalidTokenError("unsupported signing algorithm")
            key, algorithms = config.jwt_secret, ["HS256"]
        else:
            if alg not in {"ES256", "RS256"}:
                raise jwt.InvalidTokenError("unsupported signing algorithm")
            if not config.jwks_url:
                raise jwt.InvalidTokenError("jwks url not configured")
            key = _jwks_client(config.jwks_url).get_signing_key_from_jwt(token).key
            algorithms = [alg]
        claims = jwt.decode(
            token, key, algorithms=algorithms,
            issuer=config.issuer, audience=config.audience,
            options={"require": ["exp", "sub", "iss", "aud"]},
        )
    except HTTPException:
        raise
    except Exception:
        raise _unauthorized("invalid_token", "The access token is missing, expired, or invalid.") from None
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise _unauthorized("invalid_token", "The access token has no valid subject.")
    return claims


def role_from_claims(claims: dict[str, Any]) -> str | None:
    role = claims.get("user_role")
    if role is None:
        app_metadata = claims.get("app_metadata")
        if isinstance(app_metadata, dict):
            role = app_metadata.get("role")
    return role if isinstance(role, str) else None


def resolve_staff(claims: dict[str, Any], repository, app_env: str) -> Staff:
    subject = claims["sub"]
    role = role_from_claims(claims)
    if role not in STAFF_ROLES:
        raise HTTPException(403, {"reason": "invalid_role",
                                  "message": "The access token does not carry a valid staff role."})
    record = repository.get_staff_by_subject(subject)
    if record is None:
        record = repository.get_staff(subject)
    if record is None:
        raise _unauthorized("unknown_staff", "No staff account is provisioned for this identity.")
    if record.role != role:
        raise HTTPException(403, {"reason": "role_mismatch",
                                  "message": "The token role does not match the provisioned staff role."})
    return Staff(id=record.staff_id, name=record.name, role=record.role, title=record.title)


def authenticate_staff(request: Request) -> Staff:
    """Resolve the acting staff member. Bearer JWT is the only credential outside development."""
    cached = getattr(request.state, "_staff_user", None)
    if cached is not None:
        return cached
    authorization = request.headers.get("authorization")
    if authorization:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise _unauthorized("invalid_token", "Use a Bearer access token.")
        claims = verify_staff_token(token.strip(), request.app.state.staff_auth)
        user = resolve_staff(claims, request.app.state.identity_repository,
                             getattr(request.app.state, "app_env", "production"))
        request.state._staff_user = user
        return user

    # Stand-in auth: development only. In production (and test) this block is unreachable.
    if getattr(request.app.state, "app_env", "production") == "development":
        admin_key = getattr(request.app.state, "admin_key", "")
        x_stub_admin = request.headers.get("x-stub-admin")
        x_staff_id = request.headers.get("x-staff-id")
        if admin_key and x_stub_admin and secrets.compare_digest(admin_key, x_stub_admin):
            record = request.app.state.identity_repository.get_staff(x_staff_id or "")
            if record is None:
                raise _unauthorized("unknown_staff", "Unknown staff identity.")
            user = Staff(id=record.staff_id, name=record.name, role=record.role, title=record.title)
            request.state._staff_user = user
            return user
        if x_stub_admin is not None or x_staff_id is not None:
            raise _unauthorized()

    raise _unauthorized()
