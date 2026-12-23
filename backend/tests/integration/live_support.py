"""Shared infrastructure for the live Supabase integration tests.

These tests are intentionally skipped unless ``INCOGNITO_DB_TESTS=1`` and the
real backend configuration is present (``SUPABASE_URL``, ``SUPABASE_SECRET_KEY``,
``ENCRYPTION_KEY``, ``DATABASE_URL``; optionally ``SUPABASE_STORAGE_BUCKET``).
``DATABASE_URL`` is used only for read-only pre-flight/row verification of
``incognito_private`` and ``zk_*`` tables, which service_role deliberately cannot
read. When enabled the tests use the same supabase-py service-role client and
repository classes as the backend -- no mocks or fakes.

Safety rules enforced here:
- Before the first write, a pre-flight inventory verifies every row in all
  public/private/chain tables and Storage objects is part of a test-marked
  report/storage tree. Any unmarked row stops the entire run.
- Every created report uses ``ZZTEST-<run_id>-<suffix>``; identity ids use
  ``zztest-<run_id>-...``; evidence is stored under
  ``reports/<test report row id>/...``.
- Every test record (exact row ids, storage paths, identity ids) is appended to
  ``backend/tests/integration/.test-artifacts-<run_id>.json`` (gitignored).
  Nothing is deleted or truncated automatically; cleanup of these exact ids is
  a separate explicitly approved step.
"""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.core.supabase_identity import SupabaseIdentityRepository
from app.core.supabase_repo import EVIDENCE_BUCKET, SupabaseRepository, report_row_id
from app.stub.store import Case, committee_entry, now, token_hash

REQUIRED_ENV = ("SUPABASE_URL", "SUPABASE_SECRET_KEY", "ENCRYPTION_KEY", "DATABASE_URL")
RUN_ID_RE = re.compile(r"^[0-9a-f]{12}$")
REPORT_MARKER_RE = re.compile(r"^ZZTEST-[0-9a-f]{8,32}-[A-Za-z0-9_-]+$")
IDENTITY_MARKER_RE = re.compile(r"^zztest-[0-9a-f]{8,32}-[A-Za-z0-9_-]+$")
STORAGE_PATH_RE = re.compile(
    r"^(?:reports|vault)/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/.+$"
)
PAGE_SIZE = 100
STORAGE_PAGE_SIZE = 100


class PreflightError(RuntimeError):
    """The live database/storage is not in a safe test-only state; stop before writing."""


def skip_reason() -> str | None:
    if os.getenv("INCOGNITO_DB_TESTS") != "1":
        return ("live DB tests disabled: set INCOGNITO_DB_TESTS=1 and provide SUPABASE_URL, "
                "SUPABASE_SECRET_KEY, ENCRYPTION_KEY, DATABASE_URL")
    missing = [name for name in REQUIRED_ENV if not (os.getenv(name) or "").strip()]
    if missing:
        return "live DB tests missing required env var(s): " + ", ".join(missing)
    return None


def _decode_key(value: str) -> bytes:
    try:
        raw = base64.urlsafe_b64decode(value)
    except Exception:
        raise ValueError("ENCRYPTION_KEY is not valid urlsafe base64") from None
    if len(raw) != 32:
        raise ValueError("ENCRYPTION_KEY must decode to exactly 32 bytes")
    return raw


@dataclass
class LiveConfig:
    url: str = field(repr=False)
    secret_key: str = field(repr=False)
    encryption_key: bytes = field(repr=False)
    encryption_key_b64: str = field(repr=False)
    bucket: str
    run_id: str


@dataclass
class LiveContext:
    config: LiveConfig
    client: Any
    repo: SupabaseRepository
    identity: SupabaseIdentityRepository
    artifacts: "ArtifactRecorder"

    def report_marker(self, suffix: str) -> str:
        return f"ZZTEST-{self.config.run_id}-{suffix}"

    def identity_marker(self, suffix: str) -> str:
        return f"zztest-{self.config.run_id}-{suffix}"

    @staticmethod
    def subject() -> str:
        return str(uuid.uuid4())


def load_live_config() -> LiveConfig:
    reason = skip_reason()
    if reason:
        raise RuntimeError(reason)
    url = os.environ["SUPABASE_URL"].strip().rstrip("/")
    secret_key = os.environ["SUPABASE_SECRET_KEY"].strip()
    key_b64 = os.environ["ENCRYPTION_KEY"].strip()
    bucket = (os.environ.get("SUPABASE_STORAGE_BUCKET") or "").strip() or EVIDENCE_BUCKET
    run_id = secrets.token_hex(6)  # 12 lowercase hex chars
    assert RUN_ID_RE.fullmatch(run_id)
    return LiveConfig(url=url, secret_key=secret_key, encryption_key=_decode_key(key_b64),
                      encryption_key_b64=key_b64, bucket=bucket, run_id=run_id)


def new_client(config: LiveConfig):
    from supabase import create_client

    return create_client(config.url, config.secret_key)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def make_test_case(case_id: str, description: str, status: str = "committee_assigned") -> Case:
    """A minimal marked Case matching app/stub/store + SupabaseRepository expectations."""
    payload = {
        "category": "Bullying",
        "categories": ["Bullying"],
        "title": f"ZZTEST report {case_id}",
        "description": description,
        "incident_date": "2026-10-09",
        "client_nonce": f"zztest-{secrets.token_hex(8)}",
        "subject_ref": f"SUBJ-{case_id}",
    }
    token = secrets.token_urlsafe(24)
    return Case(
        case_id=case_id,
        token_hash=token_hash(token),
        raw_payload=json.dumps(payload, separators=(",", ":")),
        status=status,
        created_at=now(),
        committee=[committee_entry("usr_marcus"), committee_entry("usr_david")],
        investigator_id="usr_elena",
        nullifier=f"zztest-{secrets.token_hex(8)}",
        proof_tx="0x" + "1" * 64,
        severity={"level": "high", "signals": ["ZZTEST signal"]},
        integrity_flags=[],
        subject_ref=payload["subject_ref"],
    )


@contextmanager
def readonly_connection():
    """Direct Postgres connection limited to read-only statements for inventory/verification."""
    dsn = (os.environ.get("DATABASE_URL") or "").strip()
    if not dsn:
        raise PreflightError("DATABASE_URL is required for read-only private/chain verification")
    import psycopg

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        # Make every transaction on this connection read-only before any statement runs.
        conn.read_only = True
        with conn.transaction():
            conn.execute("set local statement_timeout = '30s'")
            readonly = conn.execute("show transaction_read_only").fetchone()[0]
            if str(readonly).lower() not in ("on", "true", "1"):
                raise PreflightError("DATABASE_URL connection is not read-only")
            yield conn


class ArtifactRecorder:
    """Writes exact test artifact ids so an explicitly approved cleanup can use them."""

    def __init__(self, run_id: str, directory: Path):
        self.run_id = run_id
        self.path = Path(directory) / f".test-artifacts-{run_id}.json"
        self.data: dict[str, Any] = {
            "run_id": run_id,
            "created_at": _iso_now(),
            "preflight": None,
            "reports": [],
            "storage_objects": [],
            "rows": [],
            "identity": {"staff": [], "invitations": [], "enrollment_grants": []},
            "audit_events": [],
            "notes": [],
        }

    @staticmethod
    def _upsert(items: list[dict], key: str, value: Any, entry: dict) -> None:
        for item in items:
            if item.get(key) == value:
                item.update(entry)
                return
        items.append(entry)

    def set_preflight(self, summary: dict) -> None:
        self.data["preflight"] = summary
        self.flush()

    def note(self, message: str) -> None:
        self.data["notes"].append({"at": _iso_now(), "message": message})
        self.flush()

    def record_report(self, public_reference: str) -> None:
        self._upsert(self.data["reports"], "public_reference", public_reference, {
            "public_reference": public_reference,
            "report_row_id": report_row_id(public_reference),
        })
        self.flush()

    def record_storage_object(self, bucket: str, path: str) -> None:
        self._upsert(self.data["storage_objects"], "path", path, {"bucket": bucket, "path": path})
        self.flush()

    def record_row(self, table: str, row_id: Any, **extra: Any) -> None:
        existing = next((r for r in self.data["rows"]
                         if r.get("table") == table and r.get("id") == row_id), None)
        if existing is None:
            self.data["rows"].append({"table": table, "id": row_id, **extra})
        else:
            existing.update(extra)
        self.flush()

    def record_staff(self, staff_id: str, subject: str, role: str) -> None:
        self._upsert(self.data["identity"]["staff"], "staff_id", staff_id, {
            "staff_id": staff_id, "auth_subject": subject, "role": role,
        })
        self.flush()

    def record_invitation(self, invitation_id: str, staff_id: str) -> None:
        self._upsert(self.data["identity"]["invitations"], "invitation_id", invitation_id, {
            "invitation_id": invitation_id, "staff_id": staff_id,
        })
        self.flush()

    def record_grant(self, grant_id: str) -> None:
        self._upsert(self.data["identity"]["enrollment_grants"], "grant_id", grant_id, {
            "grant_id": grant_id,
        })
        self.flush()

    def record_audit_event(self, event_id: Any, report_id: str, event_type: str,
                           event_hash: str, seq: Any = None) -> None:
        self._upsert(self.data["audit_events"], "id", str(event_id), {
            "id": str(event_id), "report_id": report_id, "event_type": event_type,
            "event_hash": event_hash, "seq": seq,
        })
        self.flush()

    def flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, self.path)


def _fetch_all(client, table: str, columns: str, pk: str) -> list[dict]:
    rows: list[dict] = []
    offset = 0
    while True:
        res = (client.table(table).select(columns).order(pk)
               .range(offset, offset + PAGE_SIZE - 1).execute())
        batch = list(getattr(res, "data", None) or [])
        rows.extend(batch)
        if len(batch) < PAGE_SIZE:
            return rows
        offset += PAGE_SIZE


def _list_storage_objects(client, bucket: str) -> list[str]:
    """Recursively list every object path in the bucket using the service client."""
    paths: list[str] = []
    seen_prefixes: set[str] = set()

    def walk(prefix: str) -> None:
        if prefix in seen_prefixes:
            return
        seen_prefixes.add(prefix)
        offset = 0
        while True:
            items = client.storage.from_(bucket).list(
                prefix, options={"limit": STORAGE_PAGE_SIZE, "offset": offset}) or []
            if not items:
                break
            for item in items:
                name = str(item.get("name") or "")
                if not name:
                    continue
                full = f"{prefix}{name}"
                if item.get("id") is None:
                    walk(full.rstrip("/") + "/")
                else:
                    paths.append(full)
            if len(items) < STORAGE_PAGE_SIZE:
                break
            offset += STORAGE_PAGE_SIZE

    walk("")
    return sorted(paths)


def _check_direct_inventory(summary: dict) -> None:
    """Inventory private/chain tables over a read-only direct connection.

    supabase-py's service_role has no schema/table privileges on
    ``incognito_private`` or ``zk_*`` (by design), so these tables must be
    checked with the read-only DATABASE_URL before any committing test.
    """
    with readonly_connection() as conn:
        staff = conn.execute(
            "select staff_id from incognito_private.staff_identities").fetchall()
        invitations = conn.execute(
            "select invitation_id, staff_id from incognito_private.staff_invitations").fetchall()
        grants = conn.execute(
            "select grant_id, employee_ref from incognito_private.enrollment_grants").fetchall()
        zk_members = conn.execute("select count(*) from public.zk_members").fetchone()[0]
        zk_nullifiers = conn.execute("select count(*) from public.zk_nullifiers").fetchone()[0]
    if any(not IDENTITY_MARKER_RE.fullmatch(str(row[0] or "")) for row in staff):
        raise PreflightError("incognito_private.staff_identities contains a row without a zztest- marker")
    if any(not IDENTITY_MARKER_RE.fullmatch(str(row[0] or ""))
           or not IDENTITY_MARKER_RE.fullmatch(str(row[1] or "")) for row in invitations):
        raise PreflightError("incognito_private.staff_invitations contains a row without a zztest- marker")
    if any(not IDENTITY_MARKER_RE.fullmatch(str(row[0] or ""))
           or (row[1] is not None and not IDENTITY_MARKER_RE.fullmatch(str(row[1])))
           for row in grants):
        raise PreflightError("incognito_private.enrollment_grants contains a row without a zztest- marker")
    if zk_members or zk_nullifiers:
        raise PreflightError("public.zk_members/zk_nullifiers contain rows; they have no test-marker format")
    summary["private_and_chain_direct_inventory"] = "checked_read_only"
    summary["tables"].update({
        "incognito_private.staff_identities": len(staff),
        "incognito_private.staff_invitations": len(invitations),
        "incognito_private.enrollment_grants": len(grants),
        "public.zk_members": int(zk_members),
        "public.zk_nullifiers": int(zk_nullifiers),
    })


def preflight_live_state(client, config: LiveConfig) -> dict:
    """Stop before any write unless every observable existing row is test-marked."""
    summary: dict[str, Any] = {
        "checked_at": _iso_now(),
        "bucket": config.bucket,
        "tables": {},
        "marked_reports": 0,
        "storage_objects": 0,
    }
    reports = _fetch_all(client, "reports", "id,public_reference", "id")
    unmarked = [r for r in reports
                if not REPORT_MARKER_RE.fullmatch(str(r.get("public_reference") or ""))]
    if unmarked:
        raise PreflightError(
            f"public.reports contains {len(unmarked)} existing row(s) without a ZZTEST-<run>-<suffix> "
            "marker; refusing to write integration data")
    report_ids = {str(r["id"]) for r in reports}
    summary["marked_reports"] = len(reports)
    summary["tables"]["public.reports"] = len(reports)

    related = {
        "report_workflow": ("report_id", "report_id"),
        "evidence_items": ("id", "report_id"),
        "committee_challenges": ("id", "report_id"),
        "witness_invitations": ("id", "report_id"),
        "investigation_messages": ("id", "report_id"),
        "audit_events": ("id", "report_id"),
    }
    for table, (pk, report_col) in related.items():
        cols = ",".join(dict.fromkeys(
            [pk, report_col] + (["storage_object_path"] if table == "evidence_items" else [])
        ))
        rows = _fetch_all(client, table, cols, pk)
        bad = [r for r in rows if str(r.get(report_col) or "") not in report_ids]
        if bad:
            raise PreflightError(
                f"public.{table} contains {len(bad)} row(s) not linked to a ZZTEST-marked report; "
                "refusing to write integration data")
        if table == "evidence_items":
            bad_paths = [r for r in rows
                         if not any(str(r.get("storage_object_path") or "").startswith(prefix)
                                    for prefix in (f"reports/{r.get(report_col)}/",
                                                   f"vault/{r.get(report_col)}/"))]
            if bad_paths:
                raise PreflightError(
                    "public.evidence_items contains a storage path outside reports/<report_id>/; "
                    "refusing to write integration data")
        summary["tables"][f"public.{table}"] = len(rows)

    correlations = _fetch_all(client, "incident_correlations",
                              "id,report_id_a,report_id_b", "id")
    if any(str(r.get("report_id_a") or "") not in report_ids
           or str(r.get("report_id_b") or "") not in report_ids for r in correlations):
        raise PreflightError(
            "public.incident_correlations contains a row not linked to two ZZTEST-marked reports; "
            "refusing to write integration data")
    summary["tables"]["public.incident_correlations"] = len(correlations)

    object_paths = _list_storage_objects(client, config.bucket)
    for path in object_paths:
        match = STORAGE_PATH_RE.fullmatch(path)
        if match is None or match.group(1) not in report_ids:
            raise PreflightError(
                f"storage bucket {config.bucket} contains an object outside reports/<test report id>/; "
                "refusing to write integration data")
    summary["storage_objects"] = len(object_paths)

    _check_direct_inventory(summary)
    return summary


def make_live_client_and_context() -> tuple[LiveConfig, Any, LiveContext]:
    config = load_live_config()
    client = new_client(config)
    recorder = ArtifactRecorder(config.run_id, Path(__file__).resolve().parent)
    try:
        summary = preflight_live_state(client, config)
    except Exception as exc:
        recorder.note(f"pre-flight failed: {type(exc).__name__}: {exc}")
        raise
    recorder.set_preflight(summary)
    repo = SupabaseRepository(client, config.encryption_key, bucket=config.bucket)
    identity = SupabaseIdentityRepository(client, config.encryption_key)
    return config, client, LiveContext(config=config, client=client, repo=repo,
                                       identity=identity, artifacts=recorder)


__all__ = [
    "ArtifactRecorder", "LiveConfig", "LiveContext", "PreflightError",
    "IDENTITY_MARKER_RE", "REPORT_MARKER_RE", "make_live_client_and_context",
    "make_test_case", "new_client", "preflight_live_state", "readonly_connection",
    "skip_reason",
]
