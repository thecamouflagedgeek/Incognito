import hashlib
import secrets
import threading
from dataclasses import dataclass
from typing import Protocol

import psycopg


@dataclass(frozen=True)
class Member:
    index: int
    commitment: int
    root: int
    tx_hash: str


class ZkRepository(Protocol):
    def add_member(self, m: Member) -> None: ...
    def members(self) -> list[Member]: ...
    def has_commitment(self, commitment: int) -> bool: ...
    def nullifier_used(self, nullifier: int) -> bool: ...
    def save_nullifier(self, nullifier: int, scope: int, message: int, kind: str, tx_hash: str) -> None: ...


class InMemoryZkRepository:
    def __init__(self):
        self._members: dict[int, Member] = {}
        self._nullifiers: dict[int, tuple] = {}
        self._lock = threading.Lock()

    def add_member(self, m: Member) -> None:
        with self._lock:
            self._members[m.index] = m

    def members(self) -> list[Member]:
        return [self._members[i] for i in sorted(self._members)]

    def has_commitment(self, commitment: int) -> bool:
        return any(m.commitment == commitment for m in self._members.values())

    def nullifier_used(self, nullifier: int) -> bool:
        return nullifier in self._nullifiers

    def save_nullifier(self, nullifier, scope, message, kind, tx_hash) -> None:
        with self._lock:
            self._nullifiers[nullifier] = (scope, message, kind, tx_hash)


class PostgresZkRepository:
    def __init__(self, dsn: str):
        self._dsn = dsn

    def issue_invite(self, group_id: int) -> str:
        # Delivered once by the trusted issuer. No employee identifier or commitment is recorded.
        code = secrets.token_urlsafe(32)
        with psycopg.connect(self._dsn) as conn:
            conn.execute("insert into zk_invites (digest, group_id, expires_at) "
                         "values (%s, %s, now() + interval '24 hours')",
                         (hashlib.sha256(code.encode()).digest(), group_id))
        return code

    def redeem(self, group_id: int, code: str) -> bool:
        # Commit before the irreversible chain call. An ambiguous failure requires reissuance.
        with psycopg.connect(self._dsn) as conn:
            return conn.execute("delete from zk_invites where digest=%s and group_id=%s "
                                "and expires_at > clock_timestamp() returning 1",
                                (hashlib.sha256(code.encode()).digest(), group_id)).fetchone() is not None

    def reserve(self, proof, kind, group_id, case_ref, digest) -> bool:
        with psycopg.connect(self._dsn) as conn:
            return conn.execute(
                "insert into zk_nullifiers (nullifier, scope, message, kind, tx_hash, group_id, case_ref, payload_digest) "
                "values (%s,%s,%s,%s,'',%s,%s,%s) on conflict (nullifier) do nothing returning 1",
                (proof.nullifier, proof.scope, proof.message, kind, group_id, case_ref, digest)
            ).fetchone() is not None

    def confirm(self, nullifier: int, tx: str) -> None:
        with psycopg.connect(self._dsn) as conn:
            if conn.execute("update zk_nullifiers set tx_hash=%s where nullifier=%s and tx_hash=''",
                            (tx, nullifier)).rowcount != 1:
                raise RuntimeError("missing proof reservation")

    def confirmed(self, group_id, case_ref, nullifier, tx, digest) -> bool:
        with psycopg.connect(self._dsn) as conn:
            return conn.execute(
                "select 1 from zk_nullifiers where kind='complaint' and group_id=%s and case_ref=%s "
                "and nullifier=%s and tx_hash=%s and tx_hash<>'' and payload_digest=%s",
                (group_id, case_ref, nullifier, tx, digest)).fetchone() is not None

    def add_member(self, m: Member) -> None:
        with psycopg.connect(self._dsn) as conn:
            conn.execute(
                "insert into zk_members (member_index, identity_commitment, merkle_root, tx_hash) "
                "values (%s, %s, %s, %s)", (m.index, m.commitment, m.root, m.tx_hash))

    def members(self) -> list[Member]:
        with psycopg.connect(self._dsn) as conn:
            rows = conn.execute("select member_index, identity_commitment, merkle_root, tx_hash "
                                "from zk_members order by member_index").fetchall()
        return [Member(int(r[0]), int(r[1]), int(r[2]), r[3]) for r in rows]

    def has_commitment(self, commitment: int) -> bool:
        with psycopg.connect(self._dsn) as conn:
            return conn.execute("select 1 from zk_members where identity_commitment = %s",
                                (commitment,)).fetchone() is not None

    def nullifier_used(self, nullifier: int) -> bool:
        with psycopg.connect(self._dsn) as conn:
            return conn.execute("select 1 from zk_nullifiers where nullifier = %s",
                                (nullifier,)).fetchone() is not None

    def save_nullifier(self, nullifier, scope, message, kind, tx_hash) -> None:
        with psycopg.connect(self._dsn) as conn:
            conn.execute("insert into zk_nullifiers (nullifier, scope, message, kind, tx_hash) "
                         "values (%s, %s, %s, %s, %s)", (nullifier, scope, message, kind, tx_hash))
