"""Run: cd backend && ../.venv/bin/uvicorn app.stub.main:app --host 0.0.0.0 --port 8000

CHAIN_MODE=offline (default): no chain, no DB, proofs not checked cryptographically. For UI work.
CHAIN_MODE=live: real Semaphore group + CaseAuditRegistry on Amoy (needs the repo .env and DATABASE_URL)."""
import base64
import hmac
import json
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.chain.config import ChainSettings
from app.chain.routes import EnrollIn, build_router
from app.chain.services import start_anchorer
from app.stub.api import build_admin_router, build_api_router
from app.stub.chain import build_stub_services
from app.stub.hr import build_hr_router
from app.core.supabase_repo import PersistenceError
from app.stub.store import StubStore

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


def enroll_guard(request: Request, body: EnrollIn, x_enroll_code: str | None = Header(default=None)):
    state = request.app.state
    if x_enroll_code:
        if state.chain_mode == "live":
            if state.chain.zk.redeem(x_enroll_code):
                return
        else:
            with state.store.lock:
                if x_enroll_code in state.enroll_codes:
                    state.enroll_codes.remove(x_enroll_code)
                    return
    raise HTTPException(403, {"reason": "bad_enroll_code"})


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


def create_app(env: dict[str, str] | None = None, supabase_client=None) -> FastAPI:
    """`supabase_client`: an already-built client (tests use an in-memory stand-in that enforces the schema)."""
    if env is None:
        root_dir = Path(__file__).resolve().parents[3]
        backend_dir = Path(__file__).resolve().parents[2]
        env = {
            **_load_dotenv(root_dir / ".env"),
            **_load_dotenv(backend_dir / ".env"),
            **os.environ,
        }
    mode = env.get("CHAIN_MODE", "offline")
    if mode not in ("offline", "live"):
        raise RuntimeError("CHAIN_MODE must be offline or live")
    app_env = env.get("APP_ENV", "development").lower()
    if app_env == "production" and mode == "offline":
        raise RuntimeError("CHAIN_MODE cannot be offline in production environment (APP_ENV=production)")

    is_prod = app_env == "production"
    demo_mode = mode == "offline" and (not is_prod) and env.get("DEMO_MODE", "true").lower() in ("true", "1", "yes")
    # Legacy plaintext evidence routes are a development/migration mechanism only. Production always
    # rejects them (no configuration can re-enable plaintext upload/retrieval in production).
    legacy_flag = env.get("ALLOW_LEGACY_PLAINTEXT_EVIDENCE", "true").lower() in ("true", "1", "yes")
    legacy_plaintext_allowed = mode == "offline" and not is_prod and legacy_flag
    legacy_v1_flag = env.get("ALLOW_LEGACY_ENVELOPE_V1", "false").lower() in ("true", "1", "yes")
    legacy_v1_allowed = mode == "offline" and not is_prod and legacy_v1_flag

    settings = ChainSettings.from_env({**_OFFLINE_DEFAULTS, **env} if mode == "offline" else env)
    key_str = env.get("ENCRYPTION_KEY", "").strip()
    key_bytes = None
    if key_str and key_str != "replace_with_32_byte_urlsafe_base64_key":
        try:
            decoded = base64.urlsafe_b64decode(key_str)
            if len(decoded) == 32:
                key_bytes = decoded
        except Exception:
            pass

    if mode == "live" and not key_bytes:
        raise RuntimeError("Live proof tickets require ENCRYPTION_KEY (32 bytes)")
    state_path = env.get("STUB_STATE_PATH")
    if not state_path and not is_prod and key_bytes:
        backend_dir = Path(__file__).resolve().parents[2]
        state_path = str(backend_dir / (".stub_state.json" if mode == "offline" else "live.stub_state.json"))

    supabase_repo = None
    supabase_url = env.get("SUPABASE_URL")
    supabase_key = env.get("SUPABASE_SECRET_KEY")
    # Configured means used: if Supabase cannot be used, the server still starts (enrolment, proofs and health keep
    # working) but every write is refused with 503 and /health says why. It never falls back to local data silently.
    supabase_down: str | None = None
    supabase_configured = supabase_client is not None or bool(
        supabase_url and supabase_key and supabase_key != "replace_me")
    if supabase_configured:
        from app.core.supabase_repo import SupabaseRepository
        if key_bytes is None:
            supabase_down = "ENCRYPTION_KEY missing or invalid; nothing is read or stored unencrypted"
        else:
            try:
                supabase_repo = (SupabaseRepository(supabase_client, key_bytes) if supabase_client is not None
                                 else SupabaseRepository.from_env(supabase_url, supabase_key, key_bytes))
            except Exception as exc:
                supabase_down = f"Supabase connection failed ({type(exc).__name__})"
    elif is_prod:
        raise RuntimeError("SUPABASE_URL and SUPABASE_SECRET_KEY are required in production (APP_ENV=production)")

    store = StubStore(
        state_path or None,
        key_bytes,
        seed_demo=demo_mode and not supabase_configured,  # demo data never stands in for a real database
        supabase=supabase_repo
    )
    if supabase_down:
        store.persistence_down = supabase_down

    # ---- encrypted evidence vault configuration ------------------------------------------------
    from app.vault.keys import KeyringError, RecipientKeyring
    from app.vault.service import VaultService
    from app.vault.storage import (LocalVaultStorage, SupabaseVaultStorage, UnavailableVaultStorage)

    vault_error = None
    authority_pem = None
    authority_path = env.get("VAULT_REGISTRY_AUTHORITY_KEY_PATH")
    if authority_path and Path(authority_path).exists():
        try:
            authority_pem = Path(authority_path).read_text(encoding="utf-8")
        except Exception:
            authority_pem = None
    elif env.get("VAULT_REGISTRY_AUTHORITY_KEY_B64"):
        authority_pem = env.get("VAULT_REGISTRY_AUTHORITY_KEY_B64")
    try:
        keyring_path = env.get("VAULT_KEYRING_PATH")
        if keyring_path and not authority_pem:
            raise KeyringError("registry authority public key is not configured "
                               "(VAULT_REGISTRY_AUTHORITY_KEY_PATH/_B64)")
        from app.vault.keys import load_keyring
        keyring = load_keyring(keyring_path, authority_pem)
    except KeyringError as exc:
        keyring = RecipientKeyring({})
        vault_error = f"keyring_invalid: {exc}"
    # Audit registry registration/rotation/revocation records (append-only log file if configured).
    for rec in getattr(keyring, "records", []):
        action = ("revoke" if rec.get("status") == "revoked"
                  else "rotate" if int(rec.get("key_version") or 1) > 1 else "register")
        entry = {"action": action, "authority_key_id": rec.get("authority_key_id"),
                 "recipient_id": rec.get("recipient_id"), "key_id": rec.get("key_id"),
                 "key_version": rec.get("key_version"), "issued_at": rec.get("issued_at")}
        import logging as _logging
        _logging.getLogger("incognito.vault.registry").info("key registry %s", entry)
        audit_log_path = env.get("VAULT_KEY_AUDIT_LOG_PATH")
        if audit_log_path:
            try:
                with open(audit_log_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, sort_keys=True) + "\n")
            except OSError:
                pass
    if supabase_repo is not None:
        vault_storage = SupabaseVaultStorage(supabase_repo)
    elif env.get("VAULT_STORAGE_PROVIDER") == "supabase":
        vault_storage = UnavailableVaultStorage("supabase vault storage is not connected")
        vault_error = vault_error or "vault_storage_unavailable"
    elif is_prod:
        vault_storage = UnavailableVaultStorage("production requires Supabase vault storage")
        vault_error = vault_error or "production_vault_storage_required"
    else:
        vault_dir = env.get("VAULT_STORAGE_DIR")
        if not vault_dir and not env.get("VAULT_STORAGE_PROVIDER"):
            backend_dir = Path(__file__).resolve().parents[2]
            vault_dir = str(backend_dir / ".vault_dev")
        vault_storage = (LocalVaultStorage(vault_dir) if vault_dir
                         else UnavailableVaultStorage("vault storage directory is not configured"))
    if not isinstance(vault_storage, UnavailableVaultStorage):
        store.vault_storage = vault_storage
    app_state_vault = VaultService(vault_storage, keyring)
    if vault_error:
        setattr(app_state_vault, "config_error", vault_error)

    # ---- signed audit checkpoint configuration -----------------------------------------------
    from app.chain.checkpoint_repo import (CheckpointService, InMemoryCheckpointRepository,
                                           SupabaseCheckpointRepository, UnavailableCheckpointRepository)
    from app.chain.checkpoints import CheckpointError, CheckpointSigner, load_signing_key, load_trusted_keys

    audit_signer = None
    audit_trusted = {}
    checkpoint_error = None
    try:
        loaded = load_signing_key(env.get("AUDIT_SIGNING_KEY_PATH"), env.get("AUDIT_SIGNING_KEY_B64"),
                                  env.get("AUDIT_SIGNING_KEY_ID"))
        if loaded is not None:
            audit_signer = CheckpointSigner(loaded[0], loaded[1])
        audit_trusted = load_trusted_keys(env.get("AUDIT_TRUSTED_KEYS_PATH"))
    except CheckpointError as exc:
        checkpoint_error = str(exc)
    if supabase_repo is not None:
        checkpoint_repo = SupabaseCheckpointRepository(supabase_repo)
    else:
        checkpoint_repo = InMemoryCheckpointRepository()
    checkpoints = CheckpointService(checkpoint_repo, audit_signer, audit_trusted)
    if checkpoint_error:
        checkpoints.config_error = checkpoint_error
    if not supabase_repo and store.persistent and hasattr(checkpoint_repo, "dump"):
        store.attach("audit_checkpoints", checkpoint_repo.dump, checkpoint_repo.load)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.chain = build_stub_services(settings, store, offline=mode == "offline")
        if app.state.chain.zk.live != (mode == "live"):
            raise RuntimeError("Proof verifier mode mismatch")
        if mode == "offline" and store.supabase is None:
            # Demo seed only: gives the seeded cases a starting audit trail. Never for real (Supabase) records,
            # whose audit history is loaded as stored.
            _init_offline_audit(app.state.chain, store)
        stop = start_anchorer(app.state.chain)
        yield
        stop()

    app = FastAPI(title="INCOGNITO integration stub", lifespan=lifespan)

    @app.exception_handler(PersistenceError)
    async def persistence_failed(request: Request, exc: PersistenceError):
        return JSONResponse(status_code=503, content={"detail": {
            "reason": "persistence_failed", "message": "The data store could not complete this request."}})
    app.state.store = store
    app.state.vault = app_state_vault
    app.state.checkpoints = checkpoints
    app.state.vault_config = {
        "storage_provider": vault_storage.provider,
        "production_storage": bool(getattr(vault_storage, "production", False)),
        "recipient_keys": len(keyring),
        "registry_authority_configured": bool(authority_pem),
        "legacy_plaintext_evidence_enabled": legacy_plaintext_allowed,
        "error": vault_error,
        "checkpoint_signing_configured": audit_signer is not None,
        "checkpoint_error": checkpoint_error,
        "trusted_audit_keys": len(audit_trusted),
    }
    app.state.supabase = supabase_repo
    app.state.chain_mode = mode
    domain = f"incognito:proof:v1:{settings.semaphore_address.lower()}:{settings.group_id}"
    app.state.ticket_key = hmac.digest(key_bytes, domain.encode(), "sha256") if mode == "live" else None
    app.state.is_production = is_prod
    app.state.allow_legacy_envelope_v1 = legacy_v1_allowed
    app.state.legacy_plaintext_evidence = legacy_plaintext_allowed
    # Staff authentication contract: a deployment installs `app.state.auth_provider` (an object with
    # verify(request) -> StaffPrincipal | None) from the completed staff-authentication project.
    # Until then the stub header identity is permitted only in non-production and only when
    # ALLOW_STUB_STAFF_AUTH is not disabled. Production without a provider fails closed.
    app.state.auth_provider = None
    app.state.stub_staff_auth_permitted = mode == "offline" and not is_prod and (
        env.get("ALLOW_STUB_STAFF_AUTH", "true").lower() in ("true", "1", "yes"))
    app.state.demo_permitted = (not is_prod) and demo_mode and mode == "offline"
    app.state.enroll_codes = ({c.strip() for c in env.get("STUB_ENROLL_CODES", "DEMO-INVITE").split(",") if c.strip()}
                              if mode == "offline" else set())
    app.state.admin_key = env.get("STUB_ADMIN_KEY", "adm" if not is_prod else "")
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
                       expose_headers=["X-Export-Id", "X-Content-SHA256", "Content-Disposition"])
    app.include_router(build_router(enroll_guard=enroll_guard, case_guard=case_guard))
    app.include_router(build_api_router())
    app.include_router(build_hr_router())
    if mode == "offline" and app.state.admin_key:
        app.include_router(build_admin_router())
    return app


app = create_app()
