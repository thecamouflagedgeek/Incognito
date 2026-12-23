"""Phase 2 auth/authorization tests using in-memory repositories and fake JWT keys only.

No live Supabase, no database migrations, no network. Tokens are signed with a test-only HS256 secret or a generated
test RSA key (JWKS verification path, with the JWKS client faked).
"""
import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from app.chain.signals import challenge_scope_text
from app.core import staff_auth
from app.core.authorization import hr_guard
from app.core.staff_auth import StaffAuthConfig, authenticate_staff, create_dev_token, verify_staff_token
from app.core.supabase_identity import SupabaseIdentityRepository
from app.repositories.identity import InMemoryIdentityRepository, StaffRecord
from app.stub.main import create_app
from tests.stub.fake_supabase import FakeSupabase
from tests.stub.test_stub_api import auth, proof, submit

SECRET = "test-only-hs256-secret-not-a-real-key-32bytes"
ISSUER = "https://auth.test.local/auth/v1"
AUDIENCE = "authenticated"
STAFF_SUB = "11111111-1111-4111-8111-111111111111"
OTHER_SUB = "22222222-2222-4222-8222-222222222222"

BASE_ENV = {
    "CHAIN_MODE": "offline", "DEMO_MODE": "false", "APP_ENV": "test",
    "STUB_ADMIN_KEY": "adm", "ANCHOR_INTERVAL_S": "0.05",
    "SUPABASE_JWT_SECRET": SECRET, "STAFF_JWT_ISSUER": ISSUER, "STAFF_JWT_AUDIENCE": AUDIENCE,
    "STAFF_INVITE_TTL_SECONDS": "3600", "ENROLL_INVITE_TTL_SECONDS": "3600",
}


def make_token(sub: str, role: str, *, secret: str = SECRET, exp_delta: int = 600,
               issuer: str = ISSUER, audience: str = AUDIENCE, alg: str = "HS256", key=None) -> str:
    payload = {"sub": sub, "exp": int(time.time()) + exp_delta, "iat": int(time.time()),
               "iss": issuer, "aud": audience, "app_metadata": {"role": role}}
    return jwt.encode(payload, key if key is not None else secret, algorithm=alg)


def bearer(sub: str, role: str, **kwargs) -> dict:
    return {"Authorization": f"Bearer {make_token(sub, role, **kwargs)}"}


@pytest.fixture
def client():
    with TestClient(create_app(dict(BASE_ENV))) as c:
        yield c


@pytest.fixture
def case(client):
    r = submit(client).json()
    return r["case_id"], r["case_token"]


def file_challenge(client, case_id, token, member="usr_marcus"):
    cp = json.dumps({"member_id": member, "reason": "Professional relationship",
                     "explanation": "He is my direct skip-level manager.", "client_nonce": "c-123456789"})
    r = client.post(f"/reports/{case_id}/challenge", headers=auth(token),
                    json={"payload": cp, "proof": proof(cp, challenge_scope_text(case_id, member))})
    assert r.status_code == 201, r.text
    return r.json()["challenge_id"]


def test_valid_bearer_jwt_authenticates_staff(client):
    me = client.get("/hr/me", headers=bearer("usr_sarah", "hr_reviewer"))
    assert me.status_code == 200
    assert me.json() == {"id": "usr_sarah", "name": "Sarah Jenkins", "role": "hr_reviewer",
                         "title": "Senior HR Operations & Compliance Lead"}
    # Stand-in headers are development-only, so they are rejected when APP_ENV=test.
    assert client.get("/hr/me", headers={"X-Stub-Admin": "adm", "X-Staff-Id": "usr_sarah"}).status_code == 401
    assert client.get("/hr/me").status_code == 401


def test_missing_expired_forged_and_wrong_issuer_tokens_rejected(client):
    assert client.get("/hr/me", headers={"Authorization": "Bearer "}).status_code == 401
    assert client.get("/hr/me", headers=bearer("usr_sarah", "hr_reviewer", exp_delta=-10)).status_code == 401
    assert client.get("/hr/me", headers=bearer("usr_sarah", "hr_reviewer",
                                               secret="wrong-secret-that-is-long-enough-32b")).status_code == 401
    assert client.get("/hr/me", headers=bearer("usr_sarah", "hr_reviewer",
                                               issuer="https://other.local/auth/v1")).status_code == 401
    assert client.get("/hr/me", headers=bearer("usr_sarah", "hr_reviewer", audience="other")).status_code == 401


def test_wrong_role_and_role_from_record_not_token_claims(client, case):
    case_id, _ = case
    # Route policy uses the provisioned role, not the token's role claim.
    assert client.get("/hr/insights", headers=bearer("usr_elena", "assigned_investigator")).status_code == 403
    assert client.get("/hr/insights", headers=bearer("usr_elena", "administrator")).status_code == 403
    body = {"outcome": "substantiated", "summary": "Findings recorded after interviews.",
            "actions": ["Coaching"]}
    assert client.post(f"/hr/cases/{case_id}/resolve", headers=bearer("usr_marcus", "committee_member"),
                       json=body).status_code == 403
    assert client.post(f"/hr/cases/{case_id}/resolve", headers=bearer("usr_marcus", "administrator"),
                       json=body).status_code == 403
    # A token role claim that differs from the provisioned role is ignored; the record's role is returned.
    mismatch = client.get("/hr/me", headers=bearer("usr_sarah", "committee_member"))
    assert mismatch.status_code == 200 and mismatch.json()["role"] == "hr_reviewer"
    # An unknown claim role does not grant anything either.
    bad = client.get("/hr/me", headers=bearer("usr_sarah", "superadmin"))
    assert bad.status_code == 200 and bad.json()["role"] == "hr_reviewer"
    # A verified subject with no provisioned staff account is rejected.
    assert client.get("/hr/me", headers=bearer("usr_unknown", "hr_reviewer")).status_code == 401


def test_non_assigned_case_denied_and_audited(client, case):
    case_id, _ = case
    assert client.get("/hr/cases", headers=bearer("usr_priya", "committee_member")).json() == []
    denied = client.get(f"/hr/cases/{case_id}", headers=bearer("usr_priya", "committee_member"))
    assert denied.status_code == 403
    events = client.get("/hr/audit", headers=bearer("usr_sarah", "hr_reviewer"),
                        params={"case_id": case_id}).json()
    assert any(e["eventType"] == "access_denied_attempt" and "not_assigned" in e["details"] for e in events)


def test_challenged_and_revoked_members_denied_and_audited(client, case):
    case_id, token = case
    cid = file_challenge(client, case_id, token)
    marcus = bearer("usr_marcus", "committee_member")

    assert client.get("/hr/challenges", headers=marcus).json() == []
    assert client.get(f"/hr/challenges/{cid}", headers=marcus).status_code == 403
    challenged = client.get(f"/hr/cases/{case_id}", headers=marcus)
    assert challenged.status_code == 403 and "Challenged" in challenged.json()["detail"]["message"]

    events = client.get("/hr/audit", headers=bearer("usr_sarah", "hr_reviewer"),
                        params={"case_id": case_id}).json()
    assert any(e["eventType"] == "access_denied_attempt" and "challenged" in e["details"] for e in events)

    body = {"decision": "approve", "rationale": "Direct reporting line is a clear conflict."}
    decided = client.post(f"/hr/challenges/{cid}/decide", headers=bearer("usr_aris", "independent_reviewer"),
                          json=body)
    assert decided.status_code == 200

    revoked = client.get(f"/hr/cases/{case_id}", headers=marcus)
    assert revoked.status_code == 403 and "Revoked" in revoked.json()["detail"]["message"]
    events = client.get("/hr/audit", headers=bearer("usr_sarah", "hr_reviewer"),
                        params={"case_id": case_id}).json()
    assert any(e["eventType"] == "access_denied_attempt" and "revoked or denied" in e["details"]
               for e in events)


def test_staff_invitation_single_use_no_self_role_and_role_from_invite(client):
    sarah = bearer("usr_sarah", "hr_reviewer")
    invite = client.post("/hr/staff-invitations", headers=sarah, json={
        "staff_id": "usr_invited", "name": "Invited Reviewer", "title": "HR Reviewer",
        "department": "People", "role": "assigned_investigator"})
    assert invite.status_code == 201, invite.text
    token = invite.json()["token"]
    invitee = bearer("usr_invited", "assigned_investigator")

    # Acceptance requires a verified Bearer JWT; the token-only request is refused.
    assert client.post("/hr/onboarding/accept", json={"token": token}).status_code == 401
    # The invitee cannot assign their own role.
    self_role = client.post("/hr/onboarding/accept", headers=invitee,
                            json={"token": token, "role": "administrator"})
    assert self_role.status_code == 422
    accepted = client.post("/hr/onboarding/accept", headers=invitee, json={"token": token})
    assert accepted.status_code == 200
    assert accepted.json()["role"] == "assigned_investigator"
    reused = client.post("/hr/onboarding/accept", headers=invitee, json={"token": token})
    assert reused.status_code == 403 and reused.json()["detail"]["reason"] == "invite_used"

    # The provisioned account authenticates with its verified token; its database role is authoritative.
    me = client.get("/hr/me", headers=bearer("usr_invited", "committee_member"))
    assert me.status_code == 200 and me.json()["role"] == "assigned_investigator"

    # Non-HR staff cannot issue staff invitations.
    assert client.post("/hr/staff-invitations", headers=bearer("usr_elena", "assigned_investigator"),
                       json={"staff_id": "usr_x", "name": "X", "role": "hr_reviewer"}).status_code == 403


def test_staff_invitation_expiry():
    env = {**BASE_ENV, "STAFF_INVITE_TTL_SECONDS": "0"}
    with TestClient(create_app(dict(env))) as c:
        invite = c.post("/hr/staff-invitations", headers=bearer("usr_sarah", "hr_reviewer"), json={
            "staff_id": "usr_expired", "name": "Expired Invite", "role": "hr_reviewer"})
        assert invite.status_code == 201
        expired = c.post("/hr/onboarding/accept", headers=bearer("usr_expired", "hr_reviewer"),
                         json={"token": invite.json()["token"]})
        assert expired.status_code == 403 and expired.json()["detail"]["reason"] == "invite_expired"


def test_staff_invitation_bound_subject_email_and_revocation(client):
    sarah = bearer("usr_sarah", "hr_reviewer")
    bound = client.post("/hr/staff-invitations", headers=sarah, json={
        "staff_id": "usr_bound", "name": "Bound Reviewer", "role": "committee_member",
        "invited_email": "  Bound.Person@Example.COM ", "bound_auth_subject": STAFF_SUB.upper()})
    assert bound.status_code == 201, bound.text
    token = bound.json()["token"]

    wrong_subject = client.post("/hr/onboarding/accept", headers=bearer(OTHER_SUB, "committee_member"),
                                json={"token": token})
    assert wrong_subject.status_code == 403
    assert wrong_subject.json()["detail"]["reason"] == "invite_subject_mismatch"

    # Email-bound invitations require a trusted confirmed-email match; a missing lookup fails closed.
    no_lookup = client.post("/hr/onboarding/accept", headers=bearer(STAFF_SUB, "committee_member"),
                            json={"token": token})
    assert no_lookup.status_code == 403 and no_lookup.json()["detail"]["reason"] == "invite_email_mismatch"

    repo = client.app.state.identity_repository
    repo.verified_email_for_subject = lambda sub: "wrong@example.com" if sub == STAFF_SUB.lower() else None
    wrong_email = client.post("/hr/onboarding/accept", headers=bearer(STAFF_SUB, "committee_member"),
                              json={"token": token})
    assert wrong_email.status_code == 403 and wrong_email.json()["detail"]["reason"] == "invite_email_mismatch"

    repo.verified_email_for_subject = lambda sub: "bound.person@example.com"
    accepted = client.post("/hr/onboarding/accept", headers=bearer(STAFF_SUB, "committee_member"),
                           json={"token": token})
    assert accepted.status_code == 200 and accepted.json()["role"] == "committee_member"
    me = client.get("/hr/me", headers=bearer(STAFF_SUB, "independent_reviewer"))
    assert me.status_code == 200 and me.json()["id"] == "usr_bound"
    assert me.json()["role"] == "committee_member"

    # A revoked invitation cannot be accepted.
    invite = client.post("/hr/staff-invitations", headers=sarah, json={
        "staff_id": "usr_revoked", "name": "Revoked Reviewer", "role": "hr_reviewer"})
    assert invite.status_code == 201
    invitation_id = invite.json()["invitation_id"]
    assert client.app.state.identity_repository.revoke_staff_invitation(invitation_id) is True
    revoked = client.post("/hr/onboarding/accept", headers=bearer("usr_revoked", "hr_reviewer"),
                          json={"token": invite.json()["token"]})
    assert revoked.status_code == 403 and revoked.json()["detail"]["reason"] == "invite_revoked"

    # Invalid bindings are rejected at creation time.
    assert client.post("/hr/staff-invitations", headers=sarah, json={
        "staff_id": "usr_bad", "name": "Bad", "role": "hr_reviewer",
        "bound_auth_subject": "not-a-uuid"}).status_code == 422
    assert client.post("/hr/staff-invitations", headers=sarah, json={
        "staff_id": "usr_bad", "name": "Bad", "role": "hr_reviewer",
        "invited_email": "not-an-email"}).status_code == 422


def test_disabled_staff_rejected_on_every_protected_request(client):
    repo = client.app.state.identity_repository
    assert client.get("/hr/me", headers=bearer("usr_elena", "assigned_investigator")).status_code == 200
    assert repo.set_staff_disabled("usr_elena", True) is True
    disabled = client.get("/hr/me", headers=bearer("usr_elena", "assigned_investigator"))
    assert disabled.status_code == 403 and disabled.json()["detail"]["reason"] == "staff_disabled"
    assert client.get("/hr/cases", headers=bearer("usr_elena", "assigned_investigator")).status_code == 403
    assert repo.set_staff_disabled("usr_elena", False) is True
    assert client.get("/hr/me", headers=bearer("usr_elena", "assigned_investigator")).status_code == 200


def test_enrollment_invitation_is_single_use_and_expiring():
    with TestClient(create_app(dict(BASE_ENV))) as c:
        sarah = bearer("usr_sarah", "hr_reviewer")
        assert c.post("/zk/enroll", json={"commitment": "5"}).status_code == 403
        assert c.post("/hr/enrollment-invitations", headers=bearer("usr_elena", "assigned_investigator"),
                      json={"employee_ref": "EMP-1"}).status_code == 403
        grant = c.post("/hr/enrollment-invitations", headers=sarah, json={"employee_ref": "EMP-1"})
        assert grant.status_code == 201
        code = grant.json()["enroll_code"]
        first = c.post("/zk/enroll", json={"commitment": "5"}, headers={"X-Enroll-Code": code})
        assert first.status_code == 200 and first.json()["index"] == 0
        # Consumption scrubs the employee reference and stores only an hourly-coarsened timestamp.
        from app.stub.store import token_hash
        record = c.app.state.identity_repository._enrollment_grants[token_hash(code)]
        assert record.employee_ref is None and record.used_at is not None
        assert record.used_at % 3600 == 0
        reused = c.post("/zk/enroll", json={"commitment": "6"}, headers={"X-Enroll-Code": code})
        assert reused.status_code == 403 and reused.json()["detail"]["reason"] == "bad_enroll_code"
        assert c.post("/zk/enroll", json={"commitment": "6"}, headers={"X-Enroll-Code": "nope"}).status_code == 403

    with TestClient(create_app({**BASE_ENV, "ENROLL_INVITE_TTL_SECONDS": "0"})) as c:
        grant = c.post("/hr/enrollment-invitations", headers=bearer("usr_sarah", "hr_reviewer"),
                       json={"employee_ref": "EMP-2"})
        assert grant.status_code == 201
        expired = c.post("/zk/enroll", json={"commitment": "7"}, headers={"X-Enroll-Code": grant.json()["enroll_code"]})
        assert expired.status_code == 403 and expired.json()["detail"]["reason"] == "bad_enroll_code"


def test_route_without_policy_is_denied_by_default():
    mini = FastAPI()
    r = APIRouter(prefix="/hr", dependencies=[Depends(hr_guard)])

    @r.get("/unprotected")
    def unprotected():
        return {"ok": True}

    mini.include_router(r)
    resp = TestClient(mini).get("/hr/unprotected")
    assert resp.status_code == 403 and resp.json()["detail"]["reason"] == "default_denied"


def test_production_fails_closed_when_configuration_is_missing():
    with pytest.raises(RuntimeError):
        create_app({**BASE_ENV, "APP_ENV": "production", "CHAIN_MODE": "offline"})
    with pytest.raises(RuntimeError):
        create_app({"APP_ENV": "production", "CHAIN_MODE": "live"})
    with pytest.raises(RuntimeError):
        create_app({"APP_ENV": "production", "CHAIN_MODE": "live", "SUPABASE_URL": "https://example.supabase.co",
                    "SUPABASE_SECRET_KEY": "test-placeholder", "SUPABASE_JWT_SECRET": SECRET,
                    "STAFF_JWT_ISSUER": ISSUER})
    with pytest.raises(RuntimeError):
        create_app({"APP_ENV": "production", "CHAIN_MODE": "live", "SUPABASE_URL": "https://example.supabase.co",
                    "SUPABASE_SECRET_KEY": "test-placeholder", "SUPABASE_JWT_SECRET": SECRET,
                    "STAFF_JWT_ISSUER": ISSUER})


def test_production_wires_supabase_identity_repository():
    prod_env = {
        "APP_ENV": "production", "CHAIN_MODE": "live",
        "AMOY_RPC_URL": "http://127.0.0.1:8545", "RELAYER_PRIVATE_KEY": "0x" + "1" * 64,
        "DATABASE_URL": "postgresql://user:pass@localhost:5432/postgres", "SEMAPHORE_GROUP_ID": "1",
        "REGISTRY_ADDRESS": "0x" + "2" * 40,
        "SUPABASE_URL": "https://example.supabase.co", "SUPABASE_SECRET_KEY": "test-placeholder",
        "SUPABASE_JWT_SECRET": SECRET, "STAFF_JWT_ISSUER": ISSUER, "STAFF_JWT_AUDIENCE": AUDIENCE,
        "ENCRYPTION_KEY": "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
    }
    prod = create_app(dict(prod_env), supabase_client=FakeSupabase())
    assert isinstance(prod.state.identity_repository, SupabaseIdentityRepository)


def test_dev_token_minting_is_development_only():
    with TestClient(create_app({**BASE_ENV, "APP_ENV": "development"})) as dev:
        # No token and forged tokens still get 401.
        assert dev.get("/hr/cases").status_code == 401
        assert dev.get("/hr/me", headers={"Authorization": "Bearer not-a-token"}).status_code == 401
        forged = make_token("usr_sarah", "hr_reviewer", secret="wrong-secret-that-is-long-enough-32b")
        assert dev.get("/hr/me", headers={"Authorization": f"Bearer {forged}"}).status_code == 401

        minted = dev.post("/_stub/dev-token", json={"staff_id": "usr_sarah"})
        assert minted.status_code == 200, minted.text
        body = minted.json()
        assert body["token_type"] == "bearer" and 0 < body["expires_in"] <= 300
        dev_token = body["access_token"]
        me = dev.get("/hr/me", headers={"Authorization": f"Bearer {dev_token}"})
        assert me.status_code == 200 and me.json()["id"] == "usr_sarah"
        assert dev.get("/hr/cases", headers={"Authorization": f"Bearer {dev_token}"}).status_code == 200
        assert dev.post("/_stub/dev-token", json={"staff_id": "usr_missing"}).status_code == 404
        # Existing /_stub routes keep requiring the stub admin key; dev-token is the only bearer bootstrap.
        assert dev.get("/_stub/cases").status_code == 403
        assert dev.get("/_stub/cases", headers={"X-Stub-Admin": "adm"}).status_code == 200
        dev_secret = dev.app.state.staff_auth.dev_token_secret
        assert dev_secret

    prod_env = {
        "APP_ENV": "production", "CHAIN_MODE": "live",
        "AMOY_RPC_URL": "http://127.0.0.1:8545", "RELAYER_PRIVATE_KEY": "0x" + "1" * 64,
        "DATABASE_URL": "postgresql://user:pass@localhost:5432/postgres", "SEMAPHORE_GROUP_ID": "1",
        "REGISTRY_ADDRESS": "0x" + "2" * 40,
        "SUPABASE_URL": "https://example.supabase.co", "SUPABASE_SECRET_KEY": "test-placeholder",
        "SUPABASE_JWT_SECRET": SECRET, "STAFF_JWT_ISSUER": ISSUER, "STAFF_JWT_AUDIENCE": AUDIENCE,
        "ENCRYPTION_KEY": "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
        "STUB_ADMIN_KEY": "adm",
    }
    repo = InMemoryIdentityRepository()
    repo.save_staff(StaffRecord("usr_sarah", STAFF_SUB, "Sarah Jenkins", "hr_reviewer", "HR Lead"))
    prod = create_app(dict(prod_env), supabase_client=FakeSupabase(), staff_repository=repo)
    paths = set(prod.openapi()["paths"])
    assert "/_stub/dev-token" not in paths and "/_stub/cases" not in paths
    prod_client = TestClient(prod)
    assert prod_client.post("/_stub/dev-token", json={"staff_id": "usr_sarah"}).status_code == 404
    assert prod_client.get("/hr/me", headers={"Authorization": f"Bearer {dev_token}"}).status_code == 401
    assert prod_client.get("/hr/me").status_code == 401
    # Production requires a Supabase Auth UUID subject.
    assert prod_client.get("/hr/me", headers=bearer("usr_sarah", "hr_reviewer")).status_code == 401
    assert prod_client.get("/hr/me", headers=bearer(STAFF_SUB, "hr_reviewer")).status_code == 200


def test_production_rejects_dev_signing_secret_even_if_config_contains_it():
    mini = FastAPI()
    mini.state.app_env = "production"
    mini.state.admin_key = "adm"
    repo = InMemoryIdentityRepository()
    repo.save_staff(StaffRecord("usr_sarah", STAFF_SUB, "Sarah Jenkins", "hr_reviewer", "HR Lead"))
    mini.state.identity_repository = repo
    dev_secret = "development-only-secret-that-must-never-work-in-production"
    mini.state.staff_auth = StaffAuthConfig(jwt_secret=None, jwks_url="https://auth.test.local/jwks.json",
                                            issuer=ISSUER, audience=AUDIENCE, dev_token_secret=dev_secret)
    token, _ = create_dev_token(STAFF_SUB, "hr_reviewer", mini.state.staff_auth)

    @mini.get("/who")
    def who(request: Request):
        return {"id": authenticate_staff(request).id}

    assert TestClient(mini).get("/who", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_production_ignores_stub_headers_even_if_admin_key_is_set():
    mini = FastAPI()
    mini.state.app_env = "production"
    mini.state.admin_key = "adm"
    repo = InMemoryIdentityRepository()
    repo.save_staff(StaffRecord("usr_sarah", STAFF_SUB, "Sarah Jenkins", "hr_reviewer", "HR Lead"))
    mini.state.identity_repository = repo
    mini.state.staff_auth = StaffAuthConfig(jwt_secret=SECRET, issuer=ISSUER, audience=AUDIENCE)

    @mini.get("/who")
    def who(request: Request):
        return {"id": authenticate_staff(request).id}

    client = TestClient(mini)
    stub = client.get("/who", headers={"X-Stub-Admin": "adm", "X-Staff-Id": "usr_sarah"})
    assert stub.status_code == 401
    ok = client.get("/who", headers=bearer(STAFF_SUB, "hr_reviewer"))
    assert ok.status_code == 200 and ok.json()["id"] == "usr_sarah"


def test_jwks_asymmetric_verification_path(monkeypatch):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    token = make_token("usr_sarah", "hr_reviewer", alg="RS256", key=private_key)

    class FakeSigningKey:
        key = public_key

    class FakeJwksClient:
        def get_signing_key_from_jwt(self, _token):
            return FakeSigningKey()

    monkeypatch.setattr(staff_auth, "_jwks_client", lambda _url: FakeJwksClient())
    config = StaffAuthConfig(jwt_secret=None, jwks_url="https://auth.test.local/jwks.json",
                             issuer=ISSUER, audience=AUDIENCE)
    claims = verify_staff_token(token, config)
    assert claims["sub"] == "usr_sarah" and claims["app_metadata"]["role"] == "hr_reviewer"

    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    forged = make_token("usr_sarah", "hr_reviewer", alg="RS256", key=other_key)
    with pytest.raises(HTTPException) as exc:
        verify_staff_token(forged, config)
    assert exc.value.status_code == 401
