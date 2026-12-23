from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from dataclasses import dataclass


ACCESS_PREFIX = "incognito_demo_access_"
REFRESH_PREFIX = "incognito_demo_refresh_"
ACCESS_TTL_SECONDS = 15 * 60
SESSION_TTL_SECONDS = 8 * 60 * 60


@dataclass(frozen=True)
class _TokenRecord:
    family_id: str
    subject: str
    kind: str
    expires_at: float


class DemoStaffAuth:
    """In-memory, revocable sessions for the isolated local dashboard demo."""

    def __init__(self, email: str, password: str, subject: str) -> None:
        self._email = email.strip().lower()
        self._password = password
        self.subject = subject
        self._tokens: dict[str, _TokenRecord] = {}
        self._lock = threading.RLock()

    def credentials_match(self, email: str, password: str) -> bool:
        return (
            hmac.compare_digest(email.strip().lower().encode("utf-8"), self._email.encode("utf-8"))
            and hmac.compare_digest(password.encode("utf-8"), self._password.encode("utf-8"))
        )

    def sign_in(self) -> dict[str, str | int]:
        with self._lock:
            return self._issue_pair(self.subject, secrets.token_urlsafe(24), time.time() + SESSION_TTL_SECONDS)

    def refresh(self, token: str) -> dict[str, str | int] | None:
        with self._lock:
            record = self._get_record(token, REFRESH_PREFIX, "refresh")
            if record is None:
                return None
            self._revoke_family(record.family_id)
            return self._issue_pair(record.subject, record.family_id, record.expires_at)

    def access_subject(self, token: str) -> str | None:
        with self._lock:
            record = self._get_record(token, ACCESS_PREFIX, "access")
            return record.subject if record is not None else None

    def sign_out(self, token: str) -> None:
        with self._lock:
            if token.startswith(ACCESS_PREFIX):
                record = self._tokens.get(self._token_hash(token))
            else:
                record = None
            if record is not None and record.kind == "access":
                self._revoke_family(record.family_id)

    def _issue_pair(self, subject: str, family_id: str, session_expires_at: float) -> dict[str, str | int]:
        now = time.time()
        access_expires_at = min(now + ACCESS_TTL_SECONDS, session_expires_at)
        if access_expires_at <= now:
            raise ValueError("demo session has expired")

        access_token = ACCESS_PREFIX + secrets.token_urlsafe(32)
        refresh_token = REFRESH_PREFIX + secrets.token_urlsafe(32)
        self._tokens[self._token_hash(access_token)] = _TokenRecord(
            family_id, subject, "access", access_expires_at
        )
        self._tokens[self._token_hash(refresh_token)] = _TokenRecord(
            family_id, subject, "refresh", session_expires_at
        )
        return {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_in": max(1, int(access_expires_at - now)),
            "token_type": "bearer",
        }

    def _get_record(self, token: str, prefix: str, kind: str) -> _TokenRecord | None:
        if not token.startswith(prefix):
            return None
        record = self._tokens.get(self._token_hash(token))
        if record is None or record.kind != kind:
            return None
        if record.expires_at <= time.time():
            if kind == "refresh":
                self._revoke_family(record.family_id)
            else:
                self._tokens.pop(self._token_hash(token), None)
            return None
        return record

    def _revoke_family(self, family_id: str) -> None:
        expired = [key for key, record in self._tokens.items() if record.family_id == family_id]
        for key in expired:
            del self._tokens[key]

    @staticmethod
    def _token_hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_demo_access_token(token: str) -> bool:
    return token.startswith(ACCESS_PREFIX)


def is_demo_refresh_token(token: str) -> bool:
    return token.startswith(REFRESH_PREFIX)
