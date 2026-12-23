"""SupabaseIdentityRepository adapter tests against a tiny RPC/auth fake (no network, no live project)."""
import base64
from types import SimpleNamespace

import pytest

from app.core.supabase_identity import SupabaseIdentityRepository
from app.repositories.identity import (
    EnrollmentGrantRecord,
    InvitationRejected,
    StaffInvitationRecord,
    StaffRecord,
)
from app.services.encryption_service import EncryptedField, EncryptionError, EncryptionService

KEY_B64 = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
KEY = base64.urlsafe_b64decode(KEY_B64)
STAFF_SUB = "11111111-1111-4111-8111-111111111111"
OTHER_SUB = "22222222-2222-4222-8222-222222222222"
TOKEN_HASH = "a" * 64


class ApiFailure(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class _Result:
    def __init__(self, data):
        self.data = data


class _RpcCall:
    def __init__(self, client, name, params):
        self.client, self.name, self.params = client, name, params

    def execute(self):
        self.client.calls.append((self.name, dict(self.params)))
        handler = self.client.handlers.get(self.name)
        if handler is None:
            return _Result(None)
        result = handler(self.params) if callable(handler) else handler
        if isinstance(result, Exception):
            raise result
        return _Result(result)


class FakeIdentityClient:
    def __init__(self, handlers=None):
        self.handlers = handlers or {}
        self.calls: list[tuple[str, dict]] = []
        self.lookup_calls: list[str] = []
        self.lookup_result = None
        self.lookup_error = None
        self.auth = SimpleNamespace(admin=SimpleNamespace(get_user_by_id=self._get_user))

    def rpc(self, name, params=None):
        return _RpcCall(self, name, params or {})

    def _get_user(self, uid):
        self.lookup_calls.append(uid)
        if self.lookup_error is not None:
            raise self.lookup_error
        return self.lookup_result


def enc(plaintext: str, staff_id: str, field: str) -> str:
    return EncryptionService(KEY).encrypt_field(plaintext, "staff", staff_id, field).ciphertext


def test_save_staff_encrypts_profile_fields_and_requires_uuid_subject():
    client = FakeIdentityClient()
    repo = SupabaseIdentityRepository(client, KEY)
    repo.save_staff(StaffRecord("staff-1", STAFF_SUB.upper(), "Sensitive Name", "hr_reviewer",
                                "Sensitive Title", "Sensitive Department"))
    name, params = client.calls[-1]
    assert name == "save_staff_identity"
    assert params["p_staff_id"] == "staff-1" and params["p_auth_subject"] == STAFF_SUB
    assert params["p_role"] == "hr_reviewer"
    for field, plaintext in (("name", "Sensitive Name"), ("title", "Sensitive Title"),
                             ("department", "Sensitive Department")):
        ciphertext = params[f"p_{field}_ciphertext"]
        assert plaintext not in ciphertext
        decrypted = EncryptionService(KEY).decrypt_field(
            EncryptedField(ciphertext, f"staff:staff-1:{field}"), "staff", "staff-1", field)
        assert decrypted == plaintext
    # AAD binds the staff id: the same ciphertext cannot be moved to another staff record.
    with pytest.raises(EncryptionError):
        EncryptionService(KEY).decrypt_field(
            EncryptedField(params["p_name_ciphertext"], "staff:other:name"), "staff", "other", "name")
    with pytest.raises(ValueError):
        repo.save_staff(StaffRecord("staff-2", "usr_not_uuid", "Name", "hr_reviewer", ""))
    calls_before = len(client.calls)
    assert repo.get_staff_by_subject("usr_not_uuid") is None
    assert len(client.calls) == calls_before


def test_create_invitation_normalizes_bindings_and_returns_db_times():
    response = {
        "invitation_id": "INV-1", "staff_id": "staff-inv", "role": "committee_member",
        "invited_email": "person@example.com", "bound_auth_subject": STAFF_SUB,
        "created_at": "2026-12-21T10:00:00+00:00", "expires_at": "2026-12-22T10:00:00+00:00",
    }
    client = FakeIdentityClient({"create_staff_invitation": response})
    repo = SupabaseIdentityRepository(client, KEY)
    record = StaffInvitationRecord(
        invitation_id="INV-1", token_hash=TOKEN_HASH, staff_id="staff-inv", name="Invited Person",
        role="committee_member", title="", department="", created_at=0.0, expires_at=3600.0,
        invited_email=" Person@Example.COM ", bound_auth_subject=STAFF_SUB.upper(), created_by="staff-hr")
    created = repo.create_staff_invitation(record)
    _, params = client.calls[-1]
    assert params["p_invited_email"] == "person@example.com"
    assert params["p_bound_auth_subject"] == STAFF_SUB
    assert params["p_created_by"] == "staff-hr" and params["p_ttl_seconds"] == 3600.0
    assert params["p_name_ciphertext"] and "Invited Person" not in params["p_name_ciphertext"]
    assert created.invited_email == "person@example.com"
    assert created.created_at > 0 and created.expires_at - created.created_at == 86400
    assert created.bound_auth_subject == STAFF_SUB


def test_accept_invitation_decrypts_identity_and_maps_database_rejections():
    client = FakeIdentityClient({
        "accept_staff_invitation": {
            "staff_id": "staff-inv", "auth_subject": STAFF_SUB,
            "name_ciphertext": enc("Invited Person", "staff-inv", "name"),
            "role": "assigned_investigator",
            "title_ciphertext": enc("Investigator", "staff-inv", "title"),
            "department_ciphertext": None, "disabled_at": None,
        }
    })
    repo = SupabaseIdentityRepository(client, KEY)
    staff = repo.accept_staff_invitation(TOKEN_HASH, STAFF_SUB.upper(), " Person@Example.COM ", 123)
    assert staff.staff_id == "staff-inv" and staff.subject == STAFF_SUB
    assert staff.name == "Invited Person" and staff.title == "Investigator" and staff.department == ""
    assert staff.role == "assigned_investigator" and staff.disabled_at is None
    _, params = client.calls[-1]
    assert params == {"p_token_hash": TOKEN_HASH, "p_sub": STAFF_SUB, "p_email": "person@example.com"}

    client.handlers["accept_staff_invitation"] = ApiFailure("invite_expired")
    with pytest.raises(InvitationRejected) as exc:
        repo.accept_staff_invitation(TOKEN_HASH, STAFF_SUB, None, 123)
    assert exc.value.reason == "invite_expired"

    calls_before = len(client.calls)
    with pytest.raises(InvitationRejected) as exc:
        repo.accept_staff_invitation("NOT-A-HASH", STAFF_SUB, None, 123)
    assert exc.value.reason == "invite_invalid"
    with pytest.raises(InvitationRejected) as exc:
        repo.accept_staff_invitation(TOKEN_HASH, "not-a-uuid", None, 123)
    assert exc.value.reason == "invite_subject_invalid"
    assert len(client.calls) == calls_before


def test_enrollment_grant_create_and_consume_scrub_employee_ref():
    client = FakeIdentityClient({
        "create_enrollment_grant": {
            "grant_id": "ENR-1", "employee_ref": "EMP-9", "role": "employee",
            "created_at": "2026-12-21T10:00:00+00:00", "expires_at": "2026-12-22T10:00:00+00:00",
        },
        "consume_enrollment_grant": {
            "grant_id": "ENR-1", "role": "employee", "consumed_at_bucket": "2026-12-21T11:00:00+00:00",
        },
    })
    repo = SupabaseIdentityRepository(client, KEY)
    created = repo.create_enrollment_grant(EnrollmentGrantRecord(
        grant_id="ENR-1", token_hash=TOKEN_HASH, employee_ref="EMP-9", created_at=0.0, expires_at=7200.0))
    assert created.employee_ref == "EMP-9" and created.role == "employee"
    _, params = client.calls[-1]
    assert params["p_ttl_seconds"] == 7200.0 and params["p_employee_ref"] == "EMP-9"
    consumed = repo.consume_enrollment_grant(TOKEN_HASH, 999)
    assert consumed.employee_ref is None and consumed.grant_id == "ENR-1"
    assert consumed.used_at is not None and consumed.used_at % 3600 == 0

    client.handlers["consume_enrollment_grant"] = ApiFailure("enroll_expired")
    with pytest.raises(InvitationRejected) as exc:
        repo.consume_enrollment_grant(TOKEN_HASH, 999)
    assert exc.value.reason == "enroll_expired"


def test_verified_email_requires_confirmed_matching_auth_user():
    client = FakeIdentityClient()
    repo = SupabaseIdentityRepository(client, KEY)
    client.lookup_result = SimpleNamespace(
        user=SimpleNamespace(id=STAFF_SUB, email=" Person@Example.COM ",
                             email_confirmed_at="2026-12-21T09:00:00Z",
                             user_metadata={"role": "administrator"}))
    assert repo.verified_email_for_subject(STAFF_SUB.upper()) == "person@example.com"
    assert client.lookup_calls == [STAFF_SUB]

    client.lookup_result = SimpleNamespace(
        user=SimpleNamespace(id=STAFF_SUB, email="person@example.com", email_confirmed_at=None))
    assert repo.verified_email_for_subject(STAFF_SUB) is None

    client.lookup_result = SimpleNamespace(
        user=SimpleNamespace(id=OTHER_SUB, email="person@example.com", email_confirmed_at="2026-12-21T09:00:00Z"))
    assert repo.verified_email_for_subject(STAFF_SUB) is None

    client.lookup_error = RuntimeError("auth unavailable")
    assert repo.verified_email_for_subject(STAFF_SUB) is None
    assert repo.verified_email_for_subject("not-a-uuid") is None
