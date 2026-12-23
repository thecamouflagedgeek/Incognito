"""Supabase-backed identity, invitation, and enrollment-grant repository.

The sensitive tables live in the non-exposed ``incognito_private`` schema. This adapter never reads or writes those
tables directly: it calls the service-role-only SECURITY DEFINER RPCs in ``public`` that pin ``search_path`` and
schema-qualify their table references. Name, title, and department are encrypted here with the same AES-256-GCM
service used for reports, binding the ciphertext to the staff id and field purpose. Invitation and enrollment tokens
are only ever sent as SHA-256 lowercase hex hashes; the plaintext token is returned to the caller once.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

from app.core.supabase_repo import PersistenceError
from app.repositories.identity import (
    HASH_RE,
    STAFF_ROLES,
    EnrollmentGrantRecord,
    InvitationRejected,
    StaffInvitationRecord,
    StaffRecord,
    is_uuid_subject,
    normalize_email,
    normalize_subject,
)
from app.services.encryption_service import EncryptedField, EncryptionService

logger = logging.getLogger("incognito.identity")

_INVITE_ACCEPT_REASONS = (
    "invite_invalid", "invite_revoked", "invite_used", "invite_expired",
    "invite_subject_invalid", "invite_subject_mismatch", "invite_email_mismatch", "staff_exists",
)
_INVITE_CREATE_REASONS = (
    "invite_exists", "invite_invalid", "invite_invalid_email", "invite_invalid_creator", "invite_invalid_ttl",
)
_GRANT_CONSUME_REASONS = ("enroll_invalid", "enroll_used", "enroll_expired")
_GRANT_CREATE_REASONS = ("grant_exists", "enroll_invalid", "enroll_invalid_ttl")


def _reason_in(exc: Exception, reasons: tuple[str, ...]) -> str | None:
    pieces = []
    for attr in ("message", "details", "hint", "code"):
        value = getattr(exc, attr, None)
        if value:
            pieces.append(str(value))
    pieces.append(str(exc))
    text = " ".join(pieces).lower()
    for reason in sorted(reasons, key=len, reverse=True):
        if re.search(rf"(?<![a-z0-9_]){re.escape(reason)}(?![a-z0-9_])", text):
            return reason
    return None


def _parse_ts(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _unwrap_json(data: Any, name: str) -> dict:
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return {}
    if isinstance(data, list):
        if not data:
            return {}
        data = data[0]
    if isinstance(data, dict) and len(data) == 1 and name in data and isinstance(data[name], (dict, str)):
        inner = data[name]
        if isinstance(inner, str):
            try:
                inner = json.loads(inner)
            except ValueError:
                return {}
        return inner if isinstance(inner, dict) else {}
    return data if isinstance(data, dict) else {}


def _rows(data: Any) -> list[dict]:
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    if isinstance(data, dict):
        return [data]
    return []


class SupabaseIdentityRepository:
    """Production identity repository over the private-schema service-role RPCs."""

    def __init__(self, client: Any, encryption_key: bytes):
        if not encryption_key or len(encryption_key) != 32:
            raise PersistenceError("Identity persistence requires a 32-byte ENCRYPTION_KEY")
        self.client = client
        self._crypto = EncryptionService(encryption_key)

    # ---- RPC plumbing ---------------------------------------------------------------------------------------------

    def _rpc(self, name: str, params: dict, what: str,
             rejection_type: type[Exception] | None = None,
             rejection_reasons: tuple[str, ...] = ()) -> Any:
        try:
            response = self.client.rpc(name, params).execute()
        except Exception as exc:
            reason = _reason_in(exc, rejection_reasons) if rejection_type is not None else None
            if reason is not None and rejection_type is not None:
                raise rejection_type(reason) from None
            logger.error("Supabase RPC %s failed: %s", name, type(exc).__name__)
            raise PersistenceError(f"{what} failed") from exc
        return getattr(response, "data", None)

    # ---- encrypted staff profile fields ---------------------------------------------------------------------------

    def _enc_optional(self, value: str | None, staff_id: str, field: str) -> str | None:
        if not value:
            return None
        return self._crypto.encrypt_field(value, "staff", staff_id, field).ciphertext

    def _dec_optional(self, value: str | None, staff_id: str, field: str) -> str:
        if value is None:
            return ""
        try:
            encrypted = EncryptedField(value, f"staff:{staff_id}:{field}")
            return self._crypto.decrypt_field(encrypted, "staff", staff_id, field)
        except Exception as exc:
            logger.error("Staff field decryption failed: %s", type(exc).__name__)
            raise PersistenceError("staff record could not be decrypted") from exc

    def _staff_from_row(self, row: dict) -> StaffRecord:
        staff_id = str(row["staff_id"])
        return StaffRecord(
            staff_id=staff_id,
            subject=str(row["auth_subject"]),
            name=self._dec_optional(row.get("name_ciphertext"), staff_id, "name"),
            role=str(row["role"]),
            title=self._dec_optional(row.get("title_ciphertext"), staff_id, "title"),
            department=self._dec_optional(row.get("department_ciphertext"), staff_id, "department"),
            disabled_at=_parse_ts(row.get("disabled_at")),
        )

    # ---- staff identities -----------------------------------------------------------------------------------------

    def get_staff(self, staff_id: str) -> StaffRecord | None:
        data = self._rpc("get_staff_identity", {"p_staff_id": staff_id}, "load staff identity")
        rows = _rows(data)
        return self._staff_from_row(rows[0]) if rows else None

    def get_staff_by_subject(self, subject: str) -> StaffRecord | None:
        subject_key = normalize_subject(subject)
        if not subject_key or not is_uuid_subject(subject_key):
            return None
        data = self._rpc("resolve_staff_identity", {"p_sub": subject_key}, "resolve staff identity")
        rows = _rows(data)
        return self._staff_from_row(rows[0]) if rows else None

    def save_staff(self, record: StaffRecord) -> None:
        staff_id = record.staff_id.strip()
        subject = normalize_subject(record.subject)
        if not subject or not is_uuid_subject(subject):
            raise ValueError("auth subject must be a UUID")
        if not staff_id or record.role not in STAFF_ROLES:
            raise ValueError("invalid staff identity")
        self._rpc("save_staff_identity", {
            "p_staff_id": staff_id,
            "p_auth_subject": subject,
            "p_name_ciphertext": self._enc_optional(record.name, staff_id, "name"),
            "p_role": record.role,
            "p_title_ciphertext": self._enc_optional(record.title, staff_id, "title"),
            "p_department_ciphertext": self._enc_optional(record.department, staff_id, "department"),
        }, "save staff identity")

    def set_staff_disabled(self, staff_id: str, disabled: bool) -> bool:
        data = self._rpc("set_staff_disabled", {"p_staff_id": staff_id, "p_disabled": bool(disabled)},
                         "update staff active state")
        if isinstance(data, list):
            return bool(data and data[0])
        if isinstance(data, dict) and "set_staff_disabled" in data:
            return bool(data["set_staff_disabled"])
        return bool(data)

    # ---- staff invitations ----------------------------------------------------------------------------------------

    def create_staff_invitation(self, record: StaffInvitationRecord) -> StaffInvitationRecord:
        staff_id = record.staff_id.strip()
        if not staff_id or record.role not in STAFF_ROLES or not HASH_RE.fullmatch(record.token_hash or ""):
            raise ValueError("invite_invalid")
        bound_subject = normalize_subject(record.bound_auth_subject) if record.bound_auth_subject else None
        if bound_subject is not None and not is_uuid_subject(bound_subject):
            raise ValueError("invite_invalid")
        ttl = float(record.expires_at) - float(record.created_at)
        data = self._rpc("create_staff_invitation", {
            "p_invitation_id": record.invitation_id.strip(),
            "p_token_hash": record.token_hash,
            "p_staff_id": staff_id,
            "p_name_ciphertext": self._enc_optional(record.name, staff_id, "name"),
            "p_role": record.role,
            "p_title_ciphertext": self._enc_optional(record.title, staff_id, "title"),
            "p_department_ciphertext": self._enc_optional(record.department, staff_id, "department"),
            "p_invited_email": normalize_email(record.invited_email),
            "p_bound_auth_subject": bound_subject,
            "p_created_by": record.created_by.strip(),
            "p_ttl_seconds": ttl,
        }, "create staff invitation", ValueError, _INVITE_CREATE_REASONS)
        result = _unwrap_json(data, "create_staff_invitation")
        return StaffInvitationRecord(
            invitation_id=str(result.get("invitation_id") or record.invitation_id),
            token_hash=record.token_hash,
            staff_id=str(result.get("staff_id") or record.staff_id),
            name=record.name,
            role=str(result.get("role") or record.role),
            title=record.title,
            department=record.department,
            created_at=_parse_ts(result.get("created_at")) or record.created_at,
            expires_at=_parse_ts(result.get("expires_at")) or record.expires_at,
            invited_email=result.get("invited_email", normalize_email(record.invited_email)),
            bound_auth_subject=result.get("bound_auth_subject", bound_subject),
            created_by=record.created_by,
        )

    def revoke_staff_invitation(self, invitation_id: str) -> bool:
        data = self._rpc("revoke_staff_invitation", {"p_invitation_id": invitation_id}, "revoke staff invitation")
        if isinstance(data, list):
            return bool(data and data[0])
        if isinstance(data, dict) and "revoke_staff_invitation" in data:
            return bool(data["revoke_staff_invitation"])
        return bool(data)

    def accept_staff_invitation(self, token_hash: str, subject: str, email: str | None,
                                now: float) -> StaffRecord:
        if not HASH_RE.fullmatch(token_hash or ""):
            raise InvitationRejected("invite_invalid")
        subject_key = normalize_subject(subject)
        if not subject_key or not is_uuid_subject(subject_key):
            raise InvitationRejected("invite_subject_invalid")
        data = self._rpc("accept_staff_invitation", {
            "p_token_hash": token_hash,
            "p_sub": subject_key,
            "p_email": normalize_email(email),
        }, "accept staff invitation", InvitationRejected, _INVITE_ACCEPT_REASONS)
        result = _unwrap_json(data, "accept_staff_invitation")
        if not result:
            raise PersistenceError("accept staff invitation failed")
        return self._staff_from_row(result)

    # ---- trusted confirmed email lookup (email-bound invitations) -------------------------------------------------

    def verified_email_for_subject(self, subject: str) -> str | None:
        """Return the normalized confirmed email from Supabase Auth admin, or None if unverified/unavailable.

        JWT email claims are never trusted for binding. The Auth admin lookup is authoritative and requires a
        confirmed email (`email_confirmed_at`), not merely a pending or unconfirmed address.
        """
        subject_key = normalize_subject(subject)
        if not subject_key or not is_uuid_subject(subject_key):
            return None
        auth = getattr(self.client, "auth", None)
        admin = getattr(auth, "admin", None)
        get_user = getattr(admin, "get_user_by_id", None)
        if not callable(get_user):
            return None
        try:
            response = get_user(subject_key)
        except Exception as exc:
            logger.error("Supabase Auth user lookup failed: %s", type(exc).__name__)
            return None
        user = response.get("user") if isinstance(response, dict) else getattr(response, "user", response)
        if isinstance(user, dict):
            user_id = user.get("id")
            email = user.get("email")
            confirmed = user.get("email_confirmed_at")
        else:
            user_id = getattr(user, "id", None)
            email = getattr(user, "email", None)
            confirmed = getattr(user, "email_confirmed_at", None)
        if not user_id or str(user_id).lower() != subject_key:
            return None
        if not confirmed:
            return None
        return normalize_email(email)

    # ---- enrollment grants ---------------------------------------------------------------------------------------

    def create_enrollment_grant(self, record: EnrollmentGrantRecord) -> EnrollmentGrantRecord:
        if record.role != "employee" or not record.employee_ref or not HASH_RE.fullmatch(record.token_hash or ""):
            raise ValueError("invalid enrollment grant")
        ttl = float(record.expires_at) - float(record.created_at)
        data = self._rpc("create_enrollment_grant", {
            "p_grant_id": record.grant_id.strip(),
            "p_token_hash": record.token_hash,
            "p_employee_ref": record.employee_ref,
            "p_ttl_seconds": ttl,
        }, "create enrollment grant", ValueError, _GRANT_CREATE_REASONS)
        result = _unwrap_json(data, "create_enrollment_grant")
        return EnrollmentGrantRecord(
            grant_id=str(result.get("grant_id") or record.grant_id),
            token_hash=record.token_hash,
            employee_ref=result.get("employee_ref", record.employee_ref),
            created_at=_parse_ts(result.get("created_at")) or record.created_at,
            expires_at=_parse_ts(result.get("expires_at")) or record.expires_at,
            used_at=None,
            role=str(result.get("role") or "employee"),
        )

    def consume_enrollment_grant(self, token_hash: str, now: float) -> EnrollmentGrantRecord:
        if not HASH_RE.fullmatch(token_hash or ""):
            raise InvitationRejected("enroll_invalid")
        data = self._rpc("consume_enrollment_grant", {"p_token_hash": token_hash},
                         "consume enrollment grant", InvitationRejected, _GRANT_CONSUME_REASONS)
        result = _unwrap_json(data, "consume_enrollment_grant")
        if not result:
            raise PersistenceError("consume enrollment grant failed")
        return EnrollmentGrantRecord(
            grant_id=str(result.get("grant_id") or ""),
            token_hash=token_hash,
            employee_ref=None,
            created_at=0.0,
            expires_at=0.0,
            used_at=_parse_ts(result.get("consumed_at_bucket")),
            role=str(result.get("role") or "employee"),
        )


__all__ = ["SupabaseIdentityRepository"]
