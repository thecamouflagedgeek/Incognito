"""Staff session endpoints for Supabase Auth and the isolated local demo."""
from __future__ import annotations

import math
import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from app.core.demo_staff_auth import DemoStaffAuth, is_demo_access_token, is_demo_refresh_token
from app.core.staff_auth import resolve_staff, verify_staff_token


class SignInIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=1024)


class RefreshIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    refresh_token: str = Field(min_length=1, max_length=4096)


def build_auth_router() -> APIRouter:
    router = APIRouter(prefix="/auth", tags=["auth"])

    def settings(request: Request) -> tuple[str, str]:
        url = request.app.state.supabase_auth_url
        key = request.app.state.supabase_publishable_key
        if not url or not key or key == "replace_me":
            raise HTTPException(503, {"reason": "auth_unavailable",
                                      "message": "Staff sign-in is not configured."})
        return url, key

    async def request_session(request: Request, grant: str, payload: dict) -> dict:
        url, key = settings(request)
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(
                    f"{url}/auth/v1/token?grant_type={grant}",
                    headers={"apikey": key, "Content-Type": "application/json"},
                    json=payload,
                )
        except httpx.HTTPError:
            raise HTTPException(503, {"reason": "auth_unavailable",
                                      "message": "The authentication service is temporarily unavailable."}) from None
        if response.status_code in (400, 401):
            raise HTTPException(401, {"reason": "invalid_credentials",
                                      "message": "Email or password is incorrect."})
        if response.status_code == 429:
            raise HTTPException(429, {"reason": "auth_rate_limited",
                                      "message": "Too many sign-in attempts. Try again shortly."})
        if not response.is_success:
            raise HTTPException(503, {"reason": "auth_unavailable",
                                      "message": "The authentication service is temporarily unavailable."})
        try:
            body = response.json()
        except ValueError:
            raise HTTPException(503, {"reason": "auth_unavailable",
                                      "message": "The authentication service returned an invalid response."}) from None
        if not isinstance(body, dict):
            raise HTTPException(503, {"reason": "auth_unavailable",
                                      "message": "The authentication service returned an invalid response."})
        access_token = body.get("access_token")
        refresh_token = body.get("refresh_token")
        expires_in = body.get("expires_in")
        if not isinstance(access_token, str) or not access_token or not isinstance(refresh_token, str) \
                or not refresh_token or isinstance(expires_in, bool) or not isinstance(expires_in, (int, float)) \
                or not math.isfinite(expires_in) or expires_in <= 0:
            raise HTTPException(503, {"reason": "auth_unavailable",
                                      "message": "The authentication service returned an invalid session."})
        claims = verify_staff_token(access_token, request.app.state.staff_auth)
        resolve_staff(claims, request.app.state.identity_repository,
                      getattr(request.app.state, "app_env", "production"))
        return {"access_token": access_token, "refresh_token": refresh_token,
                "expires_in": int(expires_in), "token_type": "bearer"}

    @router.post("/sign-in")
    async def sign_in(request: Request, body: SignInIn):
        demo_auth: DemoStaffAuth | None = getattr(request.app.state, "demo_staff_auth", None)
        if demo_auth is not None:
            if not demo_auth.credentials_match(body.email, body.password):
                raise HTTPException(401, {"reason": "invalid_credentials",
                                          "message": "Email or password is incorrect."})
            return demo_auth.sign_in()
        return await request_session(request, "password", {"email": body.email, "password": body.password})

    @router.post("/refresh")
    async def refresh(request: Request, body: RefreshIn):
        if is_demo_refresh_token(body.refresh_token):
            demo_auth: DemoStaffAuth | None = getattr(request.app.state, "demo_staff_auth", None)
            session = demo_auth.refresh(body.refresh_token) if demo_auth is not None else None
            if session is None:
                raise HTTPException(401, {"reason": "invalid_token",
                                          "message": "The staff session is missing, expired, or invalid."})
            return session
        if getattr(request.app.state, "demo_staff_auth", None) is not None:
            raise HTTPException(401, {"reason": "invalid_token",
                                      "message": "The staff session is missing, expired, or invalid."})
        return await request_session(request, "refresh_token", {"refresh_token": body.refresh_token})

    @router.post("/sign-out", status_code=204)
    async def sign_out(request: Request):
        authorization = request.headers.get("authorization", "")
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return Response(status_code=204)
        demo_auth: DemoStaffAuth | None = getattr(request.app.state, "demo_staff_auth", None)
        if is_demo_access_token(token.strip()):
            if demo_auth is not None:
                demo_auth.sign_out(token.strip())
            return Response(status_code=204)
        if demo_auth is not None:
            return Response(status_code=204)
        url, key = settings(request)
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(
                    f"{url}/auth/v1/logout",
                    headers={"apikey": key, "Authorization": f"Bearer {token.strip()}"},
                )
        except httpx.HTTPError:
            raise HTTPException(503, {"reason": "auth_unavailable",
                                      "message": "The authentication service is temporarily unavailable."}) from None
        if response.status_code >= 500:
            raise HTTPException(503, {"reason": "auth_unavailable",
                                      "message": "The authentication service is temporarily unavailable."})
        return Response(status_code=204)

    return router
