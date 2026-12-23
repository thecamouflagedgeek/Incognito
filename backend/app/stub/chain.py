import secrets

from web3 import Web3

from app.chain.anchorer import Anchorer
from app.chain.audit_log import AuditLog
from app.chain.audit_repo import AnchorRecord, AuditEvent, InMemoryAuditRepository, PostgresAuditRepository
from app.chain.config import ChainSettings
from app.chain.registry import AnchorTx, OnchainAnchor, RegistryClient
from app.chain.semaphore import AddedMember, SemaphoreClient
from app.chain.services import ChainServices
from app.chain.verifier import CaseVerifier
from app.chain.web3_client import TxSender, make_w3
from app.chain.zk_repo import InMemoryZkRepository, Member, PostgresZkRepository
from app.chain.zk_service import ZkService
from app.core.supabase_audit import SupabaseAuditRepository, UnavailableAuditRepository
from app.core.supabase_repo import PersistenceError, report_row_id
from app.chain.hashing import case_key
from app.stub.store import StubStore


class _Revert(Exception):
    """Carries a custom-error selector the way web3 does, so revert_reason() maps it."""
    def __init__(self, signature: str):
        super().__init__(signature)
        self.data = Web3.to_hex(Web3.keccak(text=signature)[:4])


class OfflineSemaphore:
    """CHAIN_MODE=offline: accepts any well-formed proof (no cryptography) but keeps nullifier and duplicate-member
    semantics, so the app's UI flows and error handling can be built without the Flutter SDK or a chain.
    It never invents transaction hashes: offline proofs are not on-chain transactions."""

    def __init__(self):
        self.members: list[int] = []
        self.used: set[int] = set()

    def add_member(self, group_id, commitment):
        if commitment in self.members:
            raise _Revert("LeafAlreadyExists()")
        self.members.append(commitment)
        return AddedMember(index=len(self.members) - 1, commitment=commitment,
                           root=self.root(group_id), tx_hash="")

    def root(self, group_id):
        return len(self.members)

    def verify(self, group_id, proof):
        return True

    def validate(self, group_id, proof):
        if proof.nullifier in self.used:
            raise _Revert("Semaphore__YouAreUsingTheSameNullifierTwice()")
        self.used.add(proof.nullifier)
        return ""


class OfflineRegistry:
    def __init__(self):
        self.store: dict[str, list[OnchainAnchor]] = {}

    def anchor(self, case_key_hex, seq, head_hex):
        self.store.setdefault(case_key_hex, []).append(OnchainAnchor(seq=seq, head=head_hex, timestamp=0))
        # No simulated transaction hash is invented for the offline test chain.
        return AnchorTx(tx_hash="", block_number=0)

    def anchors(self, case_key_hex):
        return list(self.store.get(case_key_hex, []))


class _SavingAnchorer(Anchorer):
    """Saves the stub store after a sweep that anchored something, so a restart keeps the anchors."""

    def __init__(self, repo, registry, store: StubStore):
        super().__init__(repo, registry)
        self._store = store

    def run_once(self):
        done = super().run_once()
        if done:
            self._store.save()
        return done


def _persist_offline_chain(store: StubStore, semaphore: OfflineSemaphore, registry: OfflineRegistry,
                           zk_repo: InMemoryZkRepository, audit_repo: InMemoryAuditRepository | None) -> None:
    """Offline mode keeps the chain in memory; mirror it into the (encrypted) state file next to the cases, so the
    audit history, used nullifiers and anchors survive a restart together with the cases they belong to."""

    def dump() -> dict:
        with zk_repo._lock:
            d = {
                "members": list(semaphore.members), "used": list(semaphore.used),
                "zk_members": [vars(m) for m in zk_repo._members.values()],
                "nullifiers": [[n, *v] for n, v in zk_repo._nullifiers.items()],
            }
        if audit_repo is not None:  # with Supabase, the audit chain and its anchors live in audit_events instead
            with audit_repo._lock:
                d["anchors"] = {k: [[a.seq, a.head, a.timestamp] for a in v] for k, v in registry.store.items()}
                d["events"] = {c: [vars(e) for e in evs] for c, evs in audit_repo._events.items()}
                d["records"] = {c: [vars(r) for r in rs] for c, rs in audit_repo._anchors.items()}
        return d

    def load(d: dict) -> None:
        semaphore.members = list(d.get("members", []))
        semaphore.used = set(d.get("used", []))
        if audit_repo is not None:
            registry.store = {k: [OnchainAnchor(seq=a[0], head=a[1], timestamp=a[2]) for a in v]
                              for k, v in d.get("anchors", {}).items()}
        zk_repo._members = {m["index"]: Member(**m) for m in d.get("zk_members", [])}
        zk_repo._nullifiers = {n[0]: tuple(n[1:]) for n in d.get("nullifiers", [])}
        if audit_repo is None:
            return
        audit_repo._events = {c: [AuditEvent(**e) for e in evs] for c, evs in d.get("events", {}).items()}
        audit_repo._anchors = {c: [AnchorRecord(**r) for r in rs] for c, rs in d.get("records", {}).items()}

    store.attach("offline_chain", dump, load)


def build_stub_services(settings: ChainSettings, store: StubStore, offline: bool) -> ChainServices:
    """live: real Semaphore group + CaseAuditRegistry, Postgres for nullifiers/audit (DATABASE_URL required, because
    the on-chain group outlives the process). offline: everything in memory."""
    if offline:
        semaphore, registry = OfflineSemaphore(), OfflineRegistry()
        zk_repo, audit_repo = InMemoryZkRepository(), InMemoryAuditRepository()
        group_id = settings.group_id or 0
        if store.supabase is not None or store.persistence_down:
            try:
                if store.supabase is None:
                    raise PersistenceError("no database connection")
                audit_repo = SupabaseAuditRepository(store.supabase, {report_row_id(c): c for c in store.cases})
                if audit_repo.skipped:
                    store.persistence_problems.append(f"audit_events: {audit_repo.skipped} malformed row(s) skipped")
            except PersistenceError:
                # The audit log is unreadable: verification shows nothing (never a pass) and writes are refused.
                audit_repo = UnavailableAuditRepository()
                store.persistence_down = store.persistence_down or "audit log unavailable at startup"
                store.persistence_problems.append("audit_events: could not be read")
            # The offline test chain has no independent anchor store, so its "on-chain" heads are rebuilt from the
            # stored anchor rows. That keeps verification consistent across restarts; it proves nothing beyond the
            # database itself. CHAIN_MODE=live anchors to the real registry instead.
            for cid in store.cases:
                for a in audit_repo.anchors(cid):
                    registry.store.setdefault(case_key(cid), []).append(OnchainAnchor(seq=a.seq, head=a.head,
                                                                                      timestamp=0))
            if store.persistent:
                _persist_offline_chain(store, semaphore, registry, zk_repo, None)
        elif store.persistent:
            _persist_offline_chain(store, semaphore, registry, zk_repo, audit_repo)
    else:
        if not settings.database_url or settings.group_id is None:
            raise RuntimeError("CHAIN_MODE=live needs DATABASE_URL and SEMAPHORE_GROUP_ID")
        w3 = make_w3(settings.rpc_url)
        sender = TxSender(w3, settings.relayer_private_key, settings.min_priority_gwei)
        semaphore = SemaphoreClient(w3, sender, settings.semaphore_address)
        registry = RegistryClient(w3, sender, settings.registry_address)
        zk_repo = PostgresZkRepository(settings.database_url)
        if store.supabase is None and not store.persistence_down:
            audit_repo = PostgresAuditRepository(settings.database_url)
        else:
            # Supabase holds the canonical audit_events table; the 0040 layout does not exist there.
            try:
                if store.supabase is None:
                    raise PersistenceError("no database connection")
                audit_repo = SupabaseAuditRepository(store.supabase, {report_row_id(c): c for c in store.cases},
                                                     real_chain=True)
                if audit_repo.skipped:
                    store.persistence_problems.append(f"audit_events: {audit_repo.skipped} malformed row(s) skipped")
            except PersistenceError:
                audit_repo = UnavailableAuditRepository()
                store.persistence_down = store.persistence_down or "audit log unavailable at startup"
                store.persistence_problems.append("audit_events: could not be read")
        group_id = settings.group_id
    loaders = {"complaint_submitted": store.complaint_bytes, "evidence_sealed": store.evidence_bytes,
               "inbox_message": store.message_bytes}
    anchoring_mode = "offline" if offline else "live"
    return ChainServices(
        zk=ZkService(semaphore, zk_repo, group_id),
        audit=AuditLog(audit_repo),
        verifier=CaseVerifier(audit_repo, registry, loaders, settings.explorer_tx_url,
                              anchoring_mode=anchoring_mode),
        anchorer=_SavingAnchorer(audit_repo, registry, store),
        settings=settings,
    )
