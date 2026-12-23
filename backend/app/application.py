"""Single application factory and route layout for INCOGNITO.

Route groups:
- Employee/reporter API (shared employee contract): /reports, /categories, /classify, /zk/*, /audit/cases/*,
  /witness-invitations.
- HR staff API: /hr/* (default-deny policies in app.core.authorization; verified staff JWT).
- Legacy /api/v1 routers kept for their Supabase-backed services.
- Development-only stand-ins: /_stub/* and X-Stub-Admin/X-Staff-Id auth (APP_ENV=development only).

Persistence:
- Workflow data: repository interface (InMemoryWorkflowRepository for dev/tests; SupabaseWorkflowRepository wraps the
  unchanged SupabaseRepository in production).
- Staff/invites/enrollment: IdentityRepository. Production wires SupabaseIdentityRepository automatically over the
  shared Supabase client (private-schema service-role RPCs) and fails closed if configuration is missing; development
  and tests use the in-memory repository.
"""
from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api import audit as legacy_audit
from app.api.auth import build_auth_router
from app.api import challenges as legacy_challenges
from app.api import committees as legacy_committees
from app.api import credentials as legacy_credentials
from app.api import exports as legacy_exports
from app.api import integrations as legacy_integrations
from app.api import messages as legacy_messages
from app.api import notifications as legacy_notifications
from app.api import reports as legacy_reports
from app.api import witnesses as legacy_witnesses
from app.chain.config import ChainSettings
from app.chain.routes import build_router
from app.chain.services import start_anchorer
from app.core.config import get_settings
from app.core.demo_staff_auth import DemoStaffAuth
from app.core.staff_auth import StaffAuthConfig
from app.core.supabase_repo import PersistenceError
from app.repositories.identity import (EnrollmentGrantRecord, InMemoryIdentityRepository, InvitationRejected,
                                       StaffRecord)
from app.repositories.workflow import InMemoryWorkflowRepository, SupabaseWorkflowRepository, WorkflowRepository
from app.stub.api import build_admin_router, build_api_router
from app.stub.chain import build_stub_services
from app.stub.hr import build_hr_router
from app.stub.store import STAFF, StubStore, token_hash

logger = logging.getLogger("incognito.api")

_OFFLINE_DEFAULTS = {"AMOY_RPC_URL": "offline", "RELAYER_PRIVATE_KEY": "0x" + "0" * 63 + "1",
                     "SEMAPHORE_GROUP_ID": "0", "ANCHOR_INTERVAL_S": "1"}


def _load_dotenv(path: Path) -> dict[str, str]:
    env = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def _read_env(env: dict[str, str] | None) -> dict[str, str]:
    if env is not None:
        return dict(env)
    root_dir = Path(__file__).resolve().parents[2]
    backend_dir = Path(__file__).resolve().parents[1]
    return {
        **_load_dotenv(root_dir / ".env"),
        **_load_dotenv(backend_dir / ".env"),
        **os.environ,
    }


def _decode_key(key_str: str) -> bytes | None:
    key_str = (key_str or "").strip()
    if not key_str or key_str == "replace_with_32_byte_urlsafe_base64_key":
        return None
    try:
        decoded = base64.urlsafe_b64decode(key_str)
    except Exception:
        return None
    return decoded if len(decoded) == 32 else None


def enroll_guard(request: Request, x_enroll_code: str | None = Header(default=None)):
    """Only eligible employees can enrol: a single-use, expiring enrollment grant issued by HR."""
    if not x_enroll_code:
        raise HTTPException(403, {"reason": "bad_enroll_code"})
    try:
        request.app.state.identity_repository.consume_enrollment_grant(token_hash(x_enroll_code), time.time())
    except InvitationRejected as exc:
        raise HTTPException(403, {"reason": "bad_enroll_code",
                                  "message": f"Enrollment code rejected: {exc.reason}."}) from None


def case_guard(request: Request, case_id: str, authorization: str | None = Header(default=None)):
    token = authorization.removeprefix("Bearer ").strip() if authorization else ""
    if not token or request.app.state.store.case_by_token(case_id, token) is None:
        raise HTTPException(404, {"reason": "case_not_found"})


def _init_offline_audit(chain, store: StubStore) -> None:
    for case in store.cases.values():
        if not chain.verifier.events(case.case_id):
            chain.audit.record(case.case_id, "complaint_submitted", {
                "content_sha256": "0" * 64, "nullifier": case.nullifier, "proof_tx": case.proof_tx})
            if case.committee:
                chain.audit.record(case.case_id, "committee_assigned", {
                    "member_ids": [m["member_id"] for m in case.committee]})
            for ch in case.challenges:
                chain.audit.record(case.case_id, "challenge_filed", {
                    "challenge_id": ch.challenge_id, "member_id": ch.member_id, "proof_tx": ch.proof_tx})
                if ch.status != "pending_review":
                    chain.audit.record(case.case_id, "challenge_decided", {
                        "challenge_id": ch.challenge_id, "decision": ch.status, "reviewer_id": ch.reviewer_id or "usr_aris"})
            for m in case.messages:
                chain.audit.record(case.case_id, "inbox_message", {
                    "message_id": m.message_id, "direction": "in" if m.sender == "you" else "out"})
            if case.resolution:
                chain.audit.record(case.case_id, "resolution_recorded", case.resolution)


def _seed_identity_repository(repository) -> None:
    for sid, s in STAFF.items():
        repository.save_staff(StaffRecord(staff_id=sid, subject=sid, name=s["name"], role=s["role"],
                                          title=s["title"], department=s.get("department", "")))


def _seed_dev_enrollment_codes(repository, env: dict[str, str]) -> None:
    codes = [c.strip() for c in env.get("STUB_ENROLL_CODES", "DEMO-INVITE").split(",") if c.strip()]
    expires = time.time() + max(3600.0, float(env.get("ENROLL_INVITE_TTL_SECONDS", "86400")))
    for code in codes:
        try:
            repository.create_enrollment_grant(EnrollmentGrantRecord(
                grant_id="ENR-DEV", token_hash=token_hash(code), employee_ref="dev-employee",
                created_at=time.time(), expires_at=expires))
        except ValueError:
            pass


def create_app(env: dict[str, str] | None = None, supabase_client=None,
               repository: WorkflowRepository | None = None,
               staff_repository=None) -> FastAPI:
    """Build the unified INCOGNITO app.

    `supabase_client`: an already-built client (tests use an in-memory stand-in that enforces the schema).
    `repository` / `staff_repository`: explicit persistence overrides (tests and production wiring).
    """
    env = _read_env(env)
    mode = env.get("CHAIN_MODE", "offline")
    if mode not in ("offline", "live"):
        raise RuntimeError("CHAIN_MODE must be offline or live")
    app_env = env.get("APP_ENV", "development").lower()
    if app_env not in ("development", "test", "production"):
        raise RuntimeError("APP_ENV must be development, test, or production")
    is_prod = app_env == "production"
    test_marker = (env.get("INCOGNITO_TEST_MARKER") or "").strip()
    if test_marker and (app_env != "development" or not re.fullmatch(r"ZZTEST-[0-9a-f]{12}", test_marker)):
        raise RuntimeError("INCOGNITO_TEST_MARKER is development-only and must be ZZTEST-<12 lowercase hex>")
    if is_prod and mode == "offline":
        raise RuntimeError("CHAIN_MODE cannot be offline in production environment (APP_ENV=production)")

    demo_mode = (not is_prod) and env.get("DEMO_MODE", "true").lower() in ("true", "1", "yes")
    demo_staff_auth_enabled = env.get("DEMO_STAFF_AUTH_ENABLED", "false").lower() in ("true", "1", "yes")
    if demo_staff_auth_enabled and (app_env != "development" or mode != "offline"):
        raise RuntimeError("DEMO_STAFF_AUTH_ENABLED requires APP_ENV=development and CHAIN_MODE=offline")
    demo_staff_email = (env.get("DEMO_STAFF_EMAIL") or "").strip().lower()
    demo_staff_password = env.get("DEMO_STAFF_PASSWORD") or ""
    if demo_staff_auth_enabled and (
        not demo_staff_email or "@" not in demo_staff_email or len(demo_staff_password) < 16
    ):
        raise RuntimeError("Demo staff auth requires DEMO_STAFF_EMAIL and a DEMO_STAFF_PASSWORD of at least 16 characters")
    key_bytes = _decode_key(env.get("ENCRYPTION_KEY", ""))
    if mode == "live" and key_bytes is None:
        raise RuntimeError("Live proof tickets require ENCRYPTION_KEY (32 bytes)")

    supabase_url = (env.get("SUPABASE_URL") or "").strip()
    supabase_key = (env.get("SUPABASE_SECRET_KEY") or "").strip()
    supabase_configured = not demo_staff_auth_enabled and (
        supabase_client is not None or bool(supabase_url and supabase_key and supabase_key != "replace_me")
    )

    auth_config = StaffAuthConfig.from_env(env)

    if is_prod:
        # Fail closed: required production configuration must be present. Never fall back to memory.
        if not supabase_url or not supabase_key or supabase_key == "replace_me":
            raise RuntimeError("SUPABASE_URL and SUPABASE_SECRET_KEY are required in production (APP_ENV=production)")
        if key_bytes is None:
            raise RuntimeError("ENCRYPTION_KEY is required in production (APP_ENV=production)")
        if not (auth_config.jwt_secret or auth_config.jwks_url) or not auth_config.issuer:
            raise RuntimeError("Staff JWT verification is not configured in production "
                               "(set SUPABASE_URL for JWKS or SUPABASE_JWT_SECRET for legacy HS256)")

    settings = ChainSettings.from_env({**_OFFLINE_DEFAULTS, **env} if mode == "offline" else env)
    state_path = None if demo_staff_auth_enabled else env.get("STUB_STATE_PATH")
    if not demo_staff_auth_enabled and not state_path and not is_prod and key_bytes:
        state_path = str(Path(__file__).resolve().parents[1] / ".stub_state.json")

    supabase_down: str | None = None
    supabase_client_obj = supabase_client
    workflow_repo: WorkflowRepository
    if supabase_configured:
        if key_bytes is None:
            supabase_down = "ENCRYPTION_KEY missing or invalid; nothing is read or stored unencrypted"
            if is_prod:
                raise RuntimeError(supabase_down)
            workflow_repo = repository or InMemoryWorkflowRepository()
        else:
            try:
                from app.core.supabase_repo import EVIDENCE_BUCKET, SupabaseRepository
                if supabase_client_obj is None:
                    from supabase import create_client  # imported lazily: the server key never leaves this process
                    supabase_client_obj = create_client(supabase_url, supabase_key)
                inner = SupabaseRepository(supabase_client_obj, key_bytes,
                                           os.getenv("SUPABASE_STORAGE_BUCKET", EVIDENCE_BUCKET))
                workflow_repo = repository or SupabaseWorkflowRepository(inner)
            except Exception as exc:
                if is_prod:
                    raise RuntimeError(f"Supabase persistence could not start in production ({type(exc).__name__})") from None
                supabase_down = f"Supabase connection failed ({type(exc).__name__})"
                workflow_repo = repository or InMemoryWorkflowRepository()
    else:
        workflow_repo = repository or InMemoryWorkflowRepository()

    identity_repo = staff_repository
    if identity_repo is None:
        if is_prod:
            if supabase_client_obj is None:
                raise RuntimeError("A durable staff/identity repository is required in production; "
                                   "in-memory storage is not allowed")
            from app.core.supabase_identity import SupabaseIdentityRepository
            identity_repo = SupabaseIdentityRepository(supabase_client_obj, key_bytes)
        else:
            identity_repo = InMemoryIdentityRepository()
            _seed_identity_repository(identity_repo)
    if demo_staff_auth_enabled:
        identity_repo.save_staff(StaffRecord(
            staff_id="local-demo-hr-admin",
            subject="local-demo-hr-admin",
            name="Local Demo HR Admin",
            role="administrator",
            title="Demo HR Administrator",
            department="Local Demo",
        ))
    if app_env == "development":
        _seed_dev_enrollment_codes(identity_repo, env)

    # Only a database-backed repository is passed to the store's database write path. Development keeps the
    # existing local in-memory/encrypted-file mode; production always uses its configured repository.
    store_repo = workflow_repo if (supabase_configured or is_prod) else None
    if supabase_down:
        store_repo = None
    store = StubStore(
        state_path or None,
        key_bytes,
        seed_demo=demo_mode and not supabase_configured,
        supabase=store_repo,
    )
    if supabase_down:
        store.persistence_down = supabase_down

    # The vault stores only client-encrypted ciphertext. Production requires the connected private
    # Supabase storage adapter; local files are explicitly development/test-only.
    from app.vault.keys import KeyringError, RecipientKeyring, load_keyring
    from app.vault.service import VaultService
    from app.vault.storage import LocalVaultStorage, SupabaseVaultStorage, UnavailableVaultStorage

    vault_error = None
    authority_pem = None
    authority_path = env.get("VAULT_REGISTRY_AUTHORITY_KEY_PATH")
    if authority_path and Path(authority_path).exists():
        try:
            authority_pem = Path(authority_path).read_text(encoding="utf-8")
        except OSError:
            vault_error = "registry_authority_unreadable"
    elif env.get("VAULT_REGISTRY_AUTHORITY_KEY_B64"):
        authority_pem = env["VAULT_REGISTRY_AUTHORITY_KEY_B64"]
    try:
        if env.get("VAULT_KEYRING_PATH") and not authority_pem:
            raise KeyringError("registry authority public key is not configured")
        keyring = load_keyring(env.get("VAULT_KEYRING_PATH"), authority_pem)
    except KeyringError:
        keyring = RecipientKeyring({})
        vault_error = vault_error or "keyring_invalid"
    audit_log_path = env.get("VAULT_KEY_AUDIT_LOG_PATH")
    if audit_log_path:
        try:
            with open(audit_log_path, "a", encoding="utf-8") as audit_file:
                for record in keyring.records:
                    entry = {
                        "action": ("revoke" if record.get("status") == "revoked" else
                                   "rotate" if int(record.get("key_version") or 1) > 1 else "register"),
                        "authority_key_id": record.get("authority_key_id"),
                        "recipient_id": record.get("recipient_id"),
                        "key_id": record.get("key_id"),
                        "key_version": record.get("key_version"),
                        "issued_at": record.get("issued_at"),
                    }
                    audit_file.write(json.dumps(entry, sort_keys=True) + "\n")
        except OSError:
            logger.warning("Vault key lifecycle audit log could not be written")

    if store_repo is not None:
        vault_storage = SupabaseVaultStorage(store_repo)
    elif env.get("VAULT_STORAGE_PROVIDER") == "supabase":
        vault_storage = UnavailableVaultStorage("Supabase vault storage is not connected")
        vault_error = vault_error or "vault_storage_unavailable"
    elif is_prod:
        vault_storage = UnavailableVaultStorage("production requires Supabase vault storage")
        vault_error = vault_error or "production_vault_storage_required"
    else:
        vault_dir = env.get("VAULT_STORAGE_DIR") or str(Path(__file__).resolve().parents[1] / ".vault_dev")
        vault_storage = LocalVaultStorage(vault_dir)
    if not isinstance(vault_storage, UnavailableVaultStorage):
        store.vault_storage = vault_storage
    vault = VaultService(vault_storage, keyring)
    if vault_error:
        vault.config_error = vault_error

    from app.chain.checkpoint_repo import (CheckpointService, InMemoryCheckpointRepository,
                                           SupabaseCheckpointRepository, UnavailableCheckpointRepository)
    from app.chain.checkpoints import CheckpointError, CheckpointSigner, load_signing_key, load_trusted_keys

    audit_signer = None
    audit_trusted = {}
    checkpoint_error = None
    try:
        loaded_key = load_signing_key(env.get("AUDIT_SIGNING_KEY_PATH"), env.get("AUDIT_SIGNING_KEY_B64"),
                                      env.get("AUDIT_SIGNING_KEY_ID"))
        if loaded_key is not None:
            audit_signer = CheckpointSigner(loaded_key[0], loaded_key[1])
        audit_trusted = load_trusted_keys(env.get("AUDIT_TRUSTED_KEYS_PATH"))
    except CheckpointError:
        checkpoint_error = "checkpoint_key_configuration_invalid"
    if store_repo is not None:
        checkpoint_repo = SupabaseCheckpointRepository(store_repo)
    elif supabase_configured or is_prod:
        checkpoint_repo = UnavailableCheckpointRepository()
    else:
        checkpoint_repo = InMemoryCheckpointRepository()
    checkpoints = CheckpointService(checkpoint_repo, audit_signer, audit_trusted)
    if checkpoint_error:
        checkpoints.config_error = checkpoint_error
    if store_repo is None and store.persistent and hasattr(checkpoint_repo, "dump"):
        store.attach("audit_checkpoints", checkpoint_repo.dump, checkpoint_repo.load)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.chain = build_stub_services(settings, store, offline=mode == "offline")
        if mode == "offline" and store.supabase is None:
            _init_offline_audit(app.state.chain, store)
        stop = start_anchorer(app.state.chain)
        yield
        stop()

    app = FastAPI(title="INCOGNITO API", version="0.1.0",
                  description="Privacy-first reporting API with unified employee, HR, and chain routes.",
                  lifespan=lifespan)

    @app.exception_handler(PersistenceError)
    async def persistence_failed(request: Request, exc: PersistenceError):
        return JSONResponse(status_code=503, content={"detail": {
            "reason": "persistence_failed", "message": "The data store could not complete this request."}})

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError):
        sanitized_errors = []
        for error in exc.errors():
            sanitized = {k: v for k, v in error.items() if k not in ("input", "ctx")}
            sanitized_errors.append(sanitized)
        return JSONResponse(status_code=422, content={"detail": sanitized_errors})

    @app.exception_handler(Exception)
    async def safe_unhandled_error(request: Request, exc: Exception):
        logger.error("Unhandled request error")
        return JSONResponse(status_code=500, content={"detail": {
            "code": "internal_error", "message": "An internal error occurred"}})

    app.state.store = store
    app.state.supabase = store_repo
    app.state.repository = workflow_repo
    app.state.identity_repository = identity_repo
    app.state.demo_staff_auth = (
        DemoStaffAuth(demo_staff_email, demo_staff_password, "local-demo-hr-admin")
        if demo_staff_auth_enabled else None
    )
    app.state.staff_auth = auth_config
    app.state.supabase_auth_url = supabase_url.rstrip("/")
    app.state.supabase_publishable_key = (env.get("SUPABASE_PUBLISHABLE_KEY") or "").strip()
    app.state.app_env = app_env
    app.state.test_report_marker = test_marker
    app.state.chain_mode = mode
    app.state.is_production = is_prod
    domain = f"incognito:proof:v1:{settings.semaphore_address.lower()}:{settings.group_id}"
    app.state.ticket_key = hmac.digest(key_bytes, domain.encode(), "sha256") if mode == "live" and key_bytes else None
    app.state.vault = vault
    app.state.checkpoints = checkpoints
    app.state.vault_config = {
        "storage_provider": vault_storage.provider,
        "production_storage": bool(getattr(vault_storage, "production", False)),
        "recipient_keys": len(keyring),
        "registry_authority_configured": bool(authority_pem),
        "legacy_plaintext_evidence_enabled": (mode == "offline" and not is_prod and
            env.get("ALLOW_LEGACY_PLAINTEXT_EVIDENCE", "true").lower() in ("true", "1", "yes")),
        "error": vault_error,
        "checkpoint_signing_configured": audit_signer is not None,
        "checkpoint_error": checkpoint_error,
        "trusted_audit_keys": len(audit_trusted),
    }
    app.state.allow_legacy_envelope_v1 = mode == "offline" and not is_prod and env.get(
        "ALLOW_LEGACY_ENVELOPE_V1", "false").lower() in ("true", "1", "yes")
    app.state.legacy_plaintext_evidence = app.state.vault_config["legacy_plaintext_evidence_enabled"]
    app.state.auth_provider = None  # optional trusted provider; JWT/database auth remains the default
    app.state.stub_staff_auth_permitted = mode == "offline" and not is_prod and env.get(
        "ALLOW_STUB_STAFF_AUTH", "true").lower() in ("true", "1", "yes")
    app.state.demo_permitted = (not is_prod) and demo_mode and mode == "offline"
    app.state.admin_key = ((env.get("STUB_ADMIN_KEY") or "").strip() if app_env == "development" else "")
    app.state.staff_invite_ttl_seconds = float(env.get("STAFF_INVITE_TTL_SECONDS", "86400"))
    app.state.enroll_invite_ttl_seconds = float(env.get("ENROLL_INVITE_TTL_SECONDS", "86400"))
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
                       expose_headers=["X-Export-Id", "X-Content-SHA256", "Content-Disposition"])

    @app.get("/health", tags=["health"])
    def health(request: Request):
        chain = getattr(request.app.state, "chain", None)
        s = getattr(chain, "settings", None)
        return {
            "ok": True,
            "status": "ok",
            "environment": app_env,
            "chain_mode": getattr(request.app.state, "chain_mode", mode),
            "group_id": getattr(s, "group_id", None),
            "registry": getattr(s, "registry_address", None) or None,
            # ok: the process is up. database: what the data store can do right now (fault isolation report).
            "database": {
                "configured": store.supabase is not None or store.persistence_down is not None,
                "status": ("down" if store.persistence_down else
                           "degraded" if store.persistence_problems else
                           "ok" if store.supabase is not None else "not_configured"),
                "writes": store.persistence_down is None,
                "reason": store.persistence_down,
                "problems": list(store.persistence_problems),
            },
            "persistence": {
                "durable": store.is_durable,
                "storage_type": "encrypted_file" if store.is_durable else "in_memory_process",
                "state_path": str(store.path) if store.is_durable else None,
            },
            "demo_permitted": getattr(request.app.state, "demo_permitted", False),
            "vault": getattr(request.app.state, "vault_config", {}),
            "complaint_submissions_enabled": False,
            "note": "Synthetic/local API readiness only; no production data operations are enabled.",
        }

    app.include_router(build_router(enroll_guard=enroll_guard, case_guard=case_guard))
    app.include_router(build_auth_router())
    app.include_router(build_api_router())
    app.include_router(build_hr_router())
    if app_env == "development" and mode == "offline" and app.state.admin_key:
        app.include_router(build_admin_router())
    for legacy_router in (legacy_reports.router, legacy_credentials.router, legacy_committees.router,
                          legacy_challenges.router, legacy_witnesses.router, legacy_messages.router,
                          legacy_audit.router, legacy_notifications.router, legacy_exports.router,
                          legacy_integrations.router):
        app.include_router(legacy_router, prefix="/api/v1")
    return app


__all__ = ["create_app", "get_settings"]
