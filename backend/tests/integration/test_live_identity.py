"""Genuine live-Supabase identity/invitation/enrollment tests.

Covers C1 enrollment anonymity, C2 invitation binding, H1 atomic acceptance,
H2 database-authoritative role source and H4 staff offboarding. All records use
zztest-<run_id>-... ids and are recorded in the run's artifact file.
"""
from __future__ import annotations

import hashlib
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import jwt
import pytest
from fastapi.testclient import TestClient

from app.core.supabase_identity import SupabaseIdentityRepository
from app.repositories.identity import (
    EnrollmentGrantRecord,
    InvitationRejected,
    StaffInvitationRecord,
    StaffRecord,
)
from app.stub.main import create_app
from tests.integration.live_support import LiveContext, new_client, readonly_connection


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _invitation(live: LiveContext, *, suffix: str, staff_id: str, role: str,
                token_hash: str, subject: str | None, email: str | None,
                ttl: float = 3600.0, name: str | None = None) -> StaffInvitationRecord:
    now = time.time()
    return StaffInvitationRecord(
        invitation_id=live.identity_marker(f"inv-{suffix}"),
        token_hash=token_hash,
        staff_id=staff_id,
        name=name or f"ZZTEST Invitee {live.config.run_id} {suffix}",
        role=role,
        title="ZZTEST Title",
        department="ZZTEST Department",
        created_at=now,
        expires_at=now + ttl,
        invited_email=email,
        bound_auth_subject=subject,
        created_by=live.identity_marker("hr-creator"),
    )


def test_c1_enrollment_grant_is_single_use_and_anonymized(live: LiveContext):
    token = secrets.token_urlsafe(24)
    grant_id = live.identity_marker("grant-ok")
    employee_ref = live.identity_marker("employee-ok")
    live.artifacts.record_grant(grant_id)
    now = time.time()
    record = EnrollmentGrantRecord(
        grant_id=grant_id, token_hash=_hash(token), employee_ref=employee_ref,
        created_at=now, expires_at=now + 3600.0,
    )
    created = live.identity.create_enrollment_grant(record)
    assert created.grant_id == grant_id
    assert created.employee_ref == employee_ref
    assert created.role == "employee"

    consumed = live.identity.consume_enrollment_grant(record.token_hash, time.time())
    assert consumed.grant_id == grant_id
    assert consumed.role == "employee"
    assert consumed.employee_ref is None
    assert consumed.used_at is not None and consumed.used_at % 3600 == 0

    with pytest.raises(InvitationRejected) as reused:
        live.identity.consume_enrollment_grant(record.token_hash, time.time())
    assert reused.value.reason == "enroll_used"

    # Expiry is checked on the database clock, independent of the caller's now.
    exp_token = secrets.token_urlsafe(24)
    exp_id = live.identity_marker("grant-expired")
    live.artifacts.record_grant(exp_id)
    exp_now = time.time()
    exp_record = EnrollmentGrantRecord(
        grant_id=exp_id, token_hash=_hash(exp_token),
        employee_ref=live.identity_marker("employee-expired"),
        created_at=exp_now, expires_at=exp_now + 0.6,
    )
    live.identity.create_enrollment_grant(exp_record)
    time.sleep(1.0)
    with pytest.raises(InvitationRejected) as expired:
        live.identity.consume_enrollment_grant(exp_record.token_hash, 0.0)
    assert expired.value.reason == "enroll_expired"

    # Direct read-only check over DATABASE_URL: service_role deliberately has no private-table privileges.
    with readonly_connection() as conn:
        row = conn.execute(
            "select employee_ref, used, consumed_at_bucket "
            "from incognito_private.enrollment_grants where grant_id = %s", (grant_id,)
        ).fetchone()
    assert row is not None
    assert row[0] is None and row[1] is True and row[2] is not None
    assert int(row[2].timestamp()) % 3600 == 0

    # Malformed hashes are rejected locally without a database call.
    with pytest.raises(InvitationRejected) as malformed:
        live.identity.consume_enrollment_grant("not-a-hash", time.time())
    assert malformed.value.reason == "enroll_invalid"


def test_c2_invitation_binds_subject_and_email(live: LiveContext):
    token = secrets.token_urlsafe(32)
    token_hash = _hash(token)
    subject = live.subject()
    staff_id = live.identity_marker("staff-bound")
    invitation_id = live.identity_marker("inv-bound")
    email = f"zztest-{live.config.run_id}-Bound@Example.COM"
    normalized_email = email.strip().lower()
    live.artifacts.record_invitation(invitation_id, staff_id)
    live.artifacts.record_staff(staff_id, subject, "committee_member")

    record = _invitation(live, suffix="bound", staff_id=staff_id, role="committee_member",
                         token_hash=token_hash, subject=subject.upper(), email=email)
    created = live.identity.create_staff_invitation(record)
    assert created.invitation_id == invitation_id
    assert created.invited_email == normalized_email
    assert created.bound_auth_subject == subject

    with pytest.raises(InvitationRejected) as wrong_subject:
        live.identity.accept_staff_invitation(token_hash, live.subject(), email, time.time())
    assert wrong_subject.value.reason == "invite_subject_mismatch"

    with pytest.raises(InvitationRejected) as wrong_email:
        live.identity.accept_staff_invitation(token_hash, subject, "other@example.com", time.time())
    assert wrong_email.value.reason == "invite_email_mismatch"

    accepted = live.identity.accept_staff_invitation(token_hash, subject.upper(), email.upper(), time.time())
    assert accepted.staff_id == staff_id
    assert accepted.subject == subject
    assert accepted.role == "committee_member"
    assert accepted.name == record.name
    assert accepted.title == record.title and accepted.department == record.department
    assert accepted.disabled_at is None

    with pytest.raises(InvitationRejected) as reused:
        live.identity.accept_staff_invitation(token_hash, subject, email, time.time())
    assert reused.value.reason == "invite_used"

    by_id = live.identity.get_staff(staff_id)
    by_subject = live.identity.get_staff_by_subject(subject.upper())
    assert by_id is not None and by_id.role == "committee_member"
    assert by_subject is not None and by_subject.staff_id == staff_id
    assert by_id.name == record.name and by_id.title == record.title


def test_c2_revoked_and_expired_invitations_rejected(live: LiveContext):
    rev_subject = live.subject()
    rev_staff = live.identity_marker("staff-revoked")
    rev_inv = live.identity_marker("inv-revoked")
    rev_token_hash = _hash(secrets.token_urlsafe(32))
    live.artifacts.record_invitation(rev_inv, rev_staff)
    live.artifacts.record_staff(rev_staff, rev_subject, "independent_reviewer")
    live.identity.create_staff_invitation(_invitation(
        live, suffix="revoked", staff_id=rev_staff, role="independent_reviewer",
        token_hash=rev_token_hash, subject=rev_subject, email=None))
    assert live.identity.revoke_staff_invitation(rev_inv) is True
    with pytest.raises(InvitationRejected) as revoked:
        live.identity.accept_staff_invitation(rev_token_hash, rev_subject, None, time.time())
    assert revoked.value.reason == "invite_revoked"

    exp_subject = live.subject()
    exp_staff = live.identity_marker("staff-expired")
    exp_inv = live.identity_marker("inv-expired")
    exp_token_hash = _hash(secrets.token_urlsafe(32))
    live.artifacts.record_invitation(exp_inv, exp_staff)
    live.artifacts.record_staff(exp_staff, exp_subject, "hr_reviewer")
    live.identity.create_staff_invitation(_invitation(
        live, suffix="expired", staff_id=exp_staff, role="hr_reviewer",
        token_hash=exp_token_hash, subject=exp_subject, email=None, ttl=0.6))
    time.sleep(1.0)
    with pytest.raises(InvitationRejected) as expired:
        live.identity.accept_staff_invitation(exp_token_hash, exp_subject, None, 0.0)
    assert expired.value.reason == "invite_expired"


def test_h1_concurrent_invitation_acceptance_is_atomic(live: LiveContext):
    token = secrets.token_urlsafe(32)
    token_hash = _hash(token)
    subject = live.subject()
    staff_id = live.identity_marker("staff-atomic")
    invitation_id = live.identity_marker("inv-atomic")
    email = f"zztest-{live.config.run_id}-atomic@example.com"
    live.artifacts.record_invitation(invitation_id, staff_id)
    live.artifacts.record_staff(staff_id, subject, "assigned_investigator")
    live.identity.create_staff_invitation(_invitation(
        live, suffix="atomic", staff_id=staff_id, role="assigned_investigator",
        token_hash=token_hash, subject=subject, email=email))

    import threading

    barrier = threading.Barrier(2)

    def attempt() -> tuple[str, str]:
        client = new_client(live.config)
        repo = SupabaseIdentityRepository(client, live.config.encryption_key)
        barrier.wait(timeout=10)
        try:
            record = repo.accept_staff_invitation(token_hash, subject, email, time.time())
            return "ok", record.staff_id
        except InvitationRejected as exc:
            return "rejected", exc.reason

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))

    successes = [value for status, value in results if status == "ok"]
    failures = [value for status, value in results if status == "rejected"]
    assert successes == [staff_id]
    assert failures == ["invite_used"]
    stored = live.identity.get_staff(staff_id)
    assert stored is not None and stored.role == "assigned_investigator" and stored.subject == subject


def test_h2_h4_role_is_from_db_and_disabled_staff_rejected(live: LiveContext, tmp_path):
    staff_id = live.identity_marker("staff-role")
    subject = live.subject()
    live.artifacts.record_staff(staff_id, subject, "hr_reviewer")
    live.identity.save_staff(StaffRecord(
        staff_id=staff_id, subject=subject, name="ZZTEST Role Staff", role="hr_reviewer",
        title="ZZTEST HR Reviewer", department="ZZTEST People",
    ))
    stored = live.identity.get_staff(staff_id)
    assert stored is not None and stored.role == "hr_reviewer"
    assert stored.name == "ZZTEST Role Staff" and stored.title == "ZZTEST HR Reviewer"
    assert stored.department == "ZZTEST People"

    jwt_secret = "zztest-live-integration-hs256-secret-not-production"
    issuer = f"https://zztest-{live.config.run_id}.local/auth/v1"
    audience = "authenticated"
    env = {
        "APP_ENV": "test",
        "CHAIN_MODE": "offline",
        "DEMO_MODE": "false",
        "ANCHOR_INTERVAL_S": "60",
        "ENCRYPTION_KEY": live.config.encryption_key_b64,
        "SUPABASE_URL": live.config.url,
        "SUPABASE_SECRET_KEY": live.config.secret_key,
        "SUPABASE_JWT_SECRET": jwt_secret,
        "STAFF_JWT_ISSUER": issuer,
        "STAFF_JWT_AUDIENCE": audience,
        "STUB_STATE_PATH": str(tmp_path / "state.json"),
    }
    app = create_app(dict(env), supabase_client=live.client, staff_repository=live.identity)
    now = int(time.time())
    token = jwt.encode({
        "sub": subject, "exp": now + 600, "iat": now, "iss": issuer, "aud": audience,
        "app_metadata": {"role": "administrator"}, "user_metadata": {"role": "administrator"},
    }, jwt_secret, algorithm="HS256")
    headers = {"Authorization": f"Bearer {token}"}

    # Do not start the app lifespan here: /hr/me only needs auth + the live identity repo, and starting the
    # offline chain would launch the background anchorer (an unrecorded live DB write path).
    client = TestClient(app)
    me = client.get("/hr/me", headers=headers)
    assert me.status_code == 200, me.text
    assert me.json()["id"] == staff_id
    assert me.json()["role"] == "hr_reviewer"  # JWT role claims ignored

    assert live.identity.set_staff_disabled(staff_id, True) is True
    disabled = live.identity.get_staff(staff_id)
    assert disabled is not None and disabled.disabled_at is not None
    rejected = client.get("/hr/me", headers=headers)
    assert rejected.status_code == 403
    assert rejected.json()["detail"]["reason"] == "staff_disabled"
