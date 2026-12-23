"""Repository interface for staff identities, staff invitations, and employee enrollment grants.

Only token hashes are stored. Every token is single-use and expires. Roles are assigned only from the invitation
record created by an authorised HR staff member; authentication resolves the role from the stored staff record, never
from token claims. Production uses SupabaseIdentityRepository (app/core/supabase_identity.py) over private-schema
service-role RPCs. The in-memory implementation below is for development and tests.
"""
from __future__ import annotations

import copy
import re
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

STAFF_ROLES = frozenset({
    "hr_reviewer", "assigned_investigator", "committee_member", "independent_reviewer", "administrator",
})
HASH_RE = re.compile(r"^[0-9a-f]{64}$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
HOUR_SECONDS = 3600


def normalize_email(email: str | None) -> str | None:
    """Canonical form used for invitation email binding: lowercase and trimmed."""
    if email is None:
        return None
    value = str(email).strip().lower()
    return value or None


def normalize_subject(subject: str | None) -> str | None:
    """Canonical form of a verified auth subject (lowercase/trimmed)."""
    if subject is None:
        return None
    value = str(subject).strip().lower()
    return value or None


def is_uuid_subject(subject: str | None) -> bool:
    value = normalize_subject(subject)
    return bool(value and UUID_RE.fullmatch(value))


class InvitationRejected(Exception):
    """The invitation or grant token is invalid, used, revoked, expired, or does not match the verified identity."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass
class StaffRecord:
    staff_id: str
    subject: str
    name: str
    role: str
    title: str
    department: str = ""
    disabled_at: float | None = None


@dataclass
class StaffInvitationRecord:
    invitation_id: str
    token_hash: str
    staff_id: str
    name: str
    role: str
    title: str
    department: str
    created_at: float
    expires_at: float
    used_at: float | None = None
    revoked_at: float | None = None
    invited_email: str | None = None
    bound_auth_subject: str | None = None
    created_by: str = ""
    used_by_auth_subject: str | None = None


@dataclass
class EnrollmentGrantRecord:
    grant_id: str
    token_hash: str
    employee_ref: str | None
    created_at: float
    expires_at: float
    used_at: float | None = None
    role: str = "employee"


def _new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(4).upper()}"


@runtime_checkable
class IdentityRepository(Protocol):
    def get_staff(self, staff_id: str) -> StaffRecord | None: ...

    def get_staff_by_subject(self, subject: str) -> StaffRecord | None: ...

    def save_staff(self, record: StaffRecord) -> None: ...

    def set_staff_disabled(self, staff_id: str, disabled: bool) -> bool: ...

    def create_staff_invitation(self, record: StaffInvitationRecord) -> StaffInvitationRecord: ...

    def revoke_staff_invitation(self, invitation_id: str) -> bool: ...

    def accept_staff_invitation(self, token_hash: str, subject: str, email: str | None,
                                now: float) -> StaffRecord: ...

    def create_enrollment_grant(self, record: EnrollmentGrantRecord) -> EnrollmentGrantRecord: ...

    def consume_enrollment_grant(self, token_hash: str, now: float) -> EnrollmentGrantRecord: ...


class InMemoryIdentityRepository:
    """Thread-safe in-memory identity repository for development and tests."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._staff_by_id: dict[str, StaffRecord] = {}
        self._staff_by_subject: dict[str, StaffRecord] = {}
        self._staff_invitations: dict[str, StaffInvitationRecord] = {}
        self._enrollment_grants: dict[str, EnrollmentGrantRecord] = {}

    def get_staff(self, staff_id: str) -> StaffRecord | None:
        with self._lock:
            return copy.deepcopy(self._staff_by_id.get(staff_id))

    def get_staff_by_subject(self, subject: str) -> StaffRecord | None:
        key = normalize_subject(subject)
        if key is None:
            return None
        with self._lock:
            return copy.deepcopy(self._staff_by_subject.get(key))

    def save_staff(self, record: StaffRecord) -> None:
        if record.role not in STAFF_ROLES:
            raise ValueError("unsupported staff role")
        subject = normalize_subject(record.subject)
        if not subject or not record.staff_id.strip():
            raise ValueError("invalid staff identity")
        stored = copy.deepcopy(record)
        stored.subject = subject
        with self._lock:
            conflicted = self._staff_by_subject.get(subject)
            if conflicted is not None and conflicted.staff_id != stored.staff_id:
                raise ValueError("auth subject is already bound")
            existing = self._staff_by_id.get(stored.staff_id)
            if existing is not None and existing.subject != subject:
                self._staff_by_subject.pop(existing.subject, None)
            self._staff_by_id[stored.staff_id] = copy.deepcopy(stored)
            self._staff_by_subject[subject] = copy.deepcopy(stored)

    def set_staff_disabled(self, staff_id: str, disabled: bool) -> bool:
        with self._lock:
            record = self._staff_by_id.get(staff_id)
            if record is None:
                return False
            record.disabled_at = time.time() if disabled else None
            self._staff_by_subject[record.subject] = copy.deepcopy(record)
            return True

    def create_staff_invitation(self, record: StaffInvitationRecord) -> StaffInvitationRecord:
        if record.role not in STAFF_ROLES:
            raise ValueError("unsupported staff role")
        if not HASH_RE.fullmatch(record.token_hash or ""):
            raise ValueError("invalid invitation token hash")
        stored = copy.deepcopy(record)
        stored.invited_email = normalize_email(record.invited_email)
        stored.bound_auth_subject = normalize_subject(record.bound_auth_subject)
        with self._lock:
            if stored.token_hash in self._staff_invitations:
                raise ValueError("duplicate invitation token")
            now = time.time()
            for existing in self._staff_invitations.values():
                if existing.staff_id == stored.staff_id and existing.used_at is None and existing.revoked_at is None:
                    if existing.expires_at <= now:
                        existing.revoked_at = now
                    else:
                        raise ValueError("invite_exists")
            self._staff_invitations[stored.token_hash] = stored
            return copy.deepcopy(stored)

    def revoke_staff_invitation(self, invitation_id: str) -> bool:
        with self._lock:
            for record in self._staff_invitations.values():
                if record.invitation_id == invitation_id:
                    if record.used_at is not None or record.revoked_at is not None:
                        return False
                    record.revoked_at = time.time()
                    return True
            return False

    def accept_staff_invitation(self, token_hash: str, subject: str, email: str | None,
                                now: float) -> StaffRecord:
        if not HASH_RE.fullmatch(token_hash or ""):
            raise InvitationRejected("invite_invalid")
        normalized_subject = normalize_subject(subject)
        if normalized_subject is None:
            raise InvitationRejected("invite_subject_invalid")
        subject = normalized_subject
        with self._lock:
            record = self._staff_invitations.get(token_hash)
            if record is None:
                raise InvitationRejected("invite_invalid")
            if record.revoked_at is not None:
                raise InvitationRejected("invite_revoked")
            if record.used_at is not None:
                raise InvitationRejected("invite_used")
            if record.expires_at <= now:
                raise InvitationRejected("invite_expired")
            if record.bound_auth_subject is not None and normalize_subject(record.bound_auth_subject) != subject:
                raise InvitationRejected("invite_subject_mismatch")
            if record.invited_email is not None and normalize_email(email) != record.invited_email:
                raise InvitationRejected("invite_email_mismatch")
            if subject in self._staff_by_subject or record.staff_id in self._staff_by_id:
                raise InvitationRejected("staff_exists")
            record.used_at = now
            record.used_by_auth_subject = subject
            staff = StaffRecord(
                staff_id=record.staff_id, subject=subject, name=record.name, role=record.role,
                title=record.title, department=record.department,
            )
            self._staff_by_id[staff.staff_id] = copy.deepcopy(staff)
            self._staff_by_subject[staff.subject] = copy.deepcopy(staff)
            return copy.deepcopy(staff)

    def create_enrollment_grant(self, record: EnrollmentGrantRecord) -> EnrollmentGrantRecord:
        if record.role != "employee" or not record.employee_ref:
            raise ValueError("invalid enrollment grant")
        if not HASH_RE.fullmatch(record.token_hash or ""):
            raise ValueError("invalid enrollment token hash")
        with self._lock:
            if record.token_hash in self._enrollment_grants:
                raise ValueError("duplicate enrollment token")
            self._enrollment_grants[record.token_hash] = copy.deepcopy(record)
            return copy.deepcopy(record)

    def consume_enrollment_grant(self, token_hash: str, now: float) -> EnrollmentGrantRecord:
        if not HASH_RE.fullmatch(token_hash or ""):
            raise InvitationRejected("enroll_invalid")
        with self._lock:
            record = self._enrollment_grants.get(token_hash)
            if record is None:
                raise InvitationRejected("enroll_invalid")
            if record.used_at is not None:
                raise InvitationRejected("enroll_used")
            if now >= record.expires_at:
                raise InvitationRejected("enroll_expired")
            # Exact clock above checks expiry/single-use; the retained timestamp is
            # coarsened to the hour and employee_ref is scrubbed so consumption is
            # not linked to an employee or timed against an on-chain enrollment.
            record.used_at = float(int(now // HOUR_SECONDS) * HOUR_SECONDS)
            record.employee_ref = None
            return copy.deepcopy(record)
