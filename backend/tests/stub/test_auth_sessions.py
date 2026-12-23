import time

import jwt
import pytest
from fastapi.testclient import TestClient

from app.stub.main import create_app

SECRET = "test-only-hs256-secret-not-a-real-key-32bytes"
SUPABASE_URL = "https://auth.test.local"


def access_token(subject="usr_sarah"):
    now = int(time.time())
    return jwt.encode({
        "sub": subject,
        "exp": now + 600,
        "iat": now,
        "iss": f"{SUPABASE_URL}/auth/v1",
        "aud": "authenticated",
    }, SECRET, algorithm="HS256")


class AuthResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self.is_success = 200 <= status_code < 300
        self.body = body

    def json(self):
        return self.body


class FakeAuthClient:
    requests = []
    response = None

    def __init__(self, **_kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def post(self, url, headers, json=None):
        self.requests.append((url, headers, json))
        return self.response


@pytest.fixture
def auth_client(monkeypatch):
    FakeAuthClient.requests = []
    FakeAuthClient.response = AuthResponse(200, {
        "access_token": access_token(),
        "refresh_token": "rotated-refresh-token",
        "expires_in": 300,
    })
    monkeypatch.setattr("app.api.auth.httpx.AsyncClient", FakeAuthClient)
    env = {
        "APP_ENV": "test", "CHAIN_MODE": "offline", "DEMO_MODE": "false",
        "SUPABASE_URL": SUPABASE_URL, "SUPABASE_PUBLISHABLE_KEY": "test-publishable-key",
        "SUPABASE_JWT_SECRET": SECRET, "STAFF_JWT_AUDIENCE": "authenticated",
    }
    with TestClient(create_app(env)) as client:
        yield client


def test_password_sign_in_verifies_provisioned_staff_and_returns_session(auth_client):
    response = auth_client.post("/auth/sign-in", json={"email": "staff@example.org", "password": "correct-password"})
    assert response.status_code == 200
    assert response.json() == {
        "access_token": access_token(), "refresh_token": "rotated-refresh-token",
        "expires_in": 300, "token_type": "bearer",
    }
    url, headers, payload = FakeAuthClient.requests[-1]
    assert url == f"{SUPABASE_URL}/auth/v1/token?grant_type=password"
    assert headers["apikey"] == "test-publishable-key"
    assert payload == {"email": "staff@example.org", "password": "correct-password"}
    profile = auth_client.get("/hr/me", headers={"Authorization": f"Bearer {response.json()['access_token']}"})
    assert profile.status_code == 200
    assert profile.json()["role"] == "hr_reviewer"
    assert "hr.cases.assign_committee" in profile.json()["permissions"]


def test_refresh_rotates_session_and_rejects_unprovisioned_staff(auth_client):
    refreshed = auth_client.post("/auth/refresh", json={"refresh_token": "prior-refresh-token"})
    assert refreshed.status_code == 200
    assert FakeAuthClient.requests[-1][0].endswith("/token?grant_type=refresh_token")
    assert FakeAuthClient.requests[-1][2] == {"refresh_token": "prior-refresh-token"}

    FakeAuthClient.response = AuthResponse(200, {
        "access_token": access_token("unknown-staff"),
        "refresh_token": "unknown-refresh",
        "expires_in": 300,
    })
    rejected = auth_client.post("/auth/sign-in", json={"email": "other@example.org", "password": "password"})
    assert rejected.status_code == 401


def test_sign_in_errors_are_generic_and_missing_configuration_fails_closed(auth_client):
    FakeAuthClient.response = AuthResponse(400, {"msg": "email address not confirmed"})
    rejected = auth_client.post("/auth/sign-in", json={"email": "staff@example.org", "password": "wrong"})
    assert rejected.status_code == 401
    assert "confirmed" not in rejected.text

    unconfigured = create_app({"APP_ENV": "test", "CHAIN_MODE": "offline", "DEMO_MODE": "false"})
    response = TestClient(unconfigured).post("/auth/sign-in", json={"email": "staff@example.org", "password": "password"})
    assert response.status_code == 503


def test_sign_out_revokes_the_supabase_session(auth_client):
    FakeAuthClient.response = AuthResponse(204, {})
    response = auth_client.post("/auth/sign-out", headers={"Authorization": "Bearer current-access-token"})
    assert response.status_code == 204
    url, headers, _payload = FakeAuthClient.requests[-1]
    assert url == f"{SUPABASE_URL}/auth/v1/logout"
    assert headers["Authorization"] == "Bearer current-access-token"
    assert headers["apikey"] == "test-publishable-key"


def test_local_demo_staff_login_refresh_and_sign_out_are_isolated():
    env = {
        "APP_ENV": "development",
        "CHAIN_MODE": "offline",
        "DEMO_STAFF_AUTH_ENABLED": "true",
        "DEMO_STAFF_EMAIL": "hr.demo@example.test",
        "DEMO_STAFF_PASSWORD": "A-long-random-demo-password",
        "ALLOW_STUB_STAFF_AUTH": "false",
        "SUPABASE_URL": "https://supabase.example.test",
        "SUPABASE_SECRET_KEY": "configured-but-not-used-in-demo-mode",
    }
    with TestClient(create_app(env)) as client:
        health = client.get("/health").json()
        assert health["database"]["status"] == "not_configured"
        assert health["persistence"]["storage_type"] == "in_memory_process"
        rejected = client.post("/auth/sign-in", json={
            "email": "hr.demo@example.test", "password": "wrong-password",
        })
        assert rejected.status_code == 401

        signed_in = client.post("/auth/sign-in", json={
            "email": " HR.DEMO@example.test ", "password": "A-long-random-demo-password",
        })
        assert signed_in.status_code == 200
        first = signed_in.json()
        assert first["expires_in"] <= 15 * 60
        assert first["access_token"].startswith("incognito_demo_access_")
        assert first["refresh_token"].startswith("incognito_demo_refresh_")

        profile = client.get("/hr/me", headers={"Authorization": f"Bearer {first['access_token']}"})
        assert profile.status_code == 200
        assert profile.json()["role"] == "administrator"
        assert "hr.challenges.decide" in profile.json()["permissions"]

        refreshed = client.post("/auth/refresh", json={"refresh_token": first["refresh_token"]})
        assert refreshed.status_code == 200
        second = refreshed.json()
        assert second["access_token"] != first["access_token"]
        assert second["refresh_token"] != first["refresh_token"]
        assert client.get("/hr/me", headers={"Authorization": f"Bearer {first['access_token']}"}).status_code == 401
        assert client.post("/auth/refresh", json={"refresh_token": first["refresh_token"]}).status_code == 401

        signed_out = client.post("/auth/sign-out", headers={"Authorization": f"Bearer {second['access_token']}"})
        assert signed_out.status_code == 204
        assert client.get("/hr/me", headers={"Authorization": f"Bearer {second['access_token']}"}).status_code == 401


@pytest.mark.parametrize(
    "overrides",
    [
        {"APP_ENV": "production", "CHAIN_MODE": "live"},
        {"CHAIN_MODE": "live"},
        {"DEMO_STAFF_PASSWORD": "short"},
    ],
)
def test_local_demo_staff_login_rejects_unsafe_configuration(overrides):
    env = {
        "APP_ENV": "development",
        "CHAIN_MODE": "offline",
        "DEMO_STAFF_AUTH_ENABLED": "true",
        "DEMO_STAFF_EMAIL": "hr.demo@example.test",
        "DEMO_STAFF_PASSWORD": "A-long-random-demo-password",
        **overrides,
    }
    with pytest.raises(RuntimeError, match="DEMO_STAFF_AUTH_ENABLED|Demo staff auth"):
        create_app(env)
