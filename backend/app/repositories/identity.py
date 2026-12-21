"""Repository interface for staff identities, staff invitations, and employee enrollment grants.

Only token hashes are stored. Every token is single-use and expires. No self-assigned roles: the role comes from
the invitation record created by an authorised HR staff member, or from the verified access token claims.
"""
from __future__ import annotations

import copy
import secrets
import threading
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

STAFF_ROLES = frozenset({
    "hr_reviewer", "assigned_investigator", "committee_member", "independent_reviewer", "administrator",
})


class InvitationRejected(Exception):
    """The invitation or grant token is invalid, used, or expired."""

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


@dataclass
class StaffInvitationRecord:
    invitation_id: str
    token_hash: str
    staff_id: str
    subject: str
    name: str
    role: str
    title: str
    department: str
    created_at: float
    expires_at: float
    used_at: float | None = None


@dataclass
class EnrollmentGrantRecord:
    grant_id: str
    token_hash: str
    employee_ref: str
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

    def create_staff_invitation(self, record: StaffInvitationRecord) -> None: ...

    def consume_staff_invitation(self, token_hash: str, now: float) -> StaffInvitationRecord: ...

    def create_enrollment_grant(self, record: EnrollmentGrantRecord) -> None: ...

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
        with self._lock:
            return copy.deepcopy(self._staff_by_subject.get(subject))

    def save_staff(self, record: StaffRecord) -> None:
        with self._lock:
            self._staff_by_id[record.staff_id] = copy.deepcopy(record)
            self._staff_by_subject[record.subject] = copy.deepcopy(record)

    def create_staff_invitation(self, record: StaffInvitationRecord) -> None:
        if record.role not in STAFF_ROLES:
            raise ValueError("unsupported staff role")
        with self._lock:
            if record.token_hash in self._staff_invitations:
                raise ValueError("duplicate invitation token")
            self._staff_invitations[record.token_hash] = copy.deepcopy(record)

    def consume_staff_invitation(self, token_hash: str, now: float) -> StaffInvitationRecord:
        with self._lock:
            record = self._staff_invitations.get(token_hash)
            if record is None:
                raise InvitationRejected("invite_invalid")
            if record.used_at is not None:
                raise InvitationRejected("invite_used")
            if now >= record.expires_at:
                raise InvitationRejected("invite_expired")
            record.used_at = now
            return copy.deepcopy(record)

    def create_enrollment_grant(self, record: EnrollmentGrantRecord) -> None:
        with self._lock:
            if record.token_hash in self._enrollment_grants:
                raise ValueError("duplicate enrollment token")
            self._enrollment_grants[record.token_hash] = copy.deepcopy(record)

    def consume_enrollment_grant(self, token_hash: str, now: float) -> EnrollmentGrantRecord:
        with self._lock:
            record = self._enrollment_grants.get(token_hash)
            if record is None:
                raise InvitationRejected("enroll_invalid")
            if record.used_at is not None:
                raise InvitationRejected("enroll_used")
            if now >= record.expires_at:
                raise InvitationRejected("enroll_expired")
            record.used_at = now
            return copy.deepcopy(record)
