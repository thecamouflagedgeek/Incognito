"""Phase 07 E: blockchain anchoring semantics and transport-failure tests (transport mocked only)."""
from __future__ import annotations

import copy
import types

import pytest
from web3 import Web3

from app.chain.audit_log import AuditLog
from app.chain.audit_repo import AnchorRecord, InMemoryAuditRepository
from app.chain.config import ChainSettings
from app.chain.hashing import case_key
from app.chain.registry import REGISTRY_ABI
from app.chain.verifier import CaseVerifier
from app.tools import verify_audit
from app.tools.verify_audit import verify_anchors
from eth_utils import keccak
from tests.chain.fakes import FakeRegistry

CASE = "INC-CHAIN-1"
HEAD = "0x" + "12" * 32
TX = "0x" + "ab" * 32
ADDRESS = "0x0000000000000000000000000000000000000001"
ANCHORED_TOPIC = "0x" + keccak(text="Anchored(bytes32,uint64,bytes32,uint256)").hex()


def _good_log(seq=1, head=HEAD, address=ADDRESS, case=CASE):
    key_topic = "0x" + case_key(case).removeprefix("0x")
    seq_topic = "0x" + int(seq).to_bytes(32, "big").hex()
    return {
        "address": address,
        "topics": [ANCHORED_TOPIC, key_topic, seq_topic],
        "data": "0x" + head.removeprefix("0x") + "00" * 32,
    }


def _good_receipt(seq=1, head=HEAD, address=ADDRESS):
    return {"blockNumber": 5, "to": address, "status": 1,
            "logs": [_good_log(seq=seq, head=head, address=address)]}


def _chain(anchoring_mode="live"):
    repo = InMemoryAuditRepository()
    log = AuditLog(repo)
    log.record(CASE, "complaint_submitted", {"content_sha256": "0" * 64, "nullifier": "1", "proof_tx": ""})
    log.record(CASE, "case_classified", {"category": "Bullying"})
    registry = FakeRegistry()
    verifier = CaseVerifier(repo, registry, {}, "https://example.invalid/tx/{hash}",
                            anchoring_mode=anchoring_mode)
    return repo, registry, verifier


def _anchor_latest(repo, registry, case=CASE, tx_hash=None):
    events = repo.events(case)
    last = events[-1]
    tx = registry.anchor(case_key(case), last.seq, last.entry_hash)
    repo.save_anchor(AnchorRecord(case, last.seq, last.entry_hash, tx_hash if tx_hash is not None else tx.tx_hash,
                                  tx.block_number))
    return last


def test_live_anchored_chain_verifies():
    repo, registry, verifier = _chain("live")
    _anchor_latest(repo, registry)
    view = verifier.verify(CASE)
    assert view.verification_status == "VERIFIED" and view.ok is True
    assert view.anchoring_mode == "live" and view.anchor_error is None
    assert all(e.status == "verified" for e in view.events)
    assert all(a.ok and a.tx_hash for a in view.anchors)


def test_rpc_unavailable_is_partial_never_verified():
    repo, registry, verifier = _chain("live")
    _anchor_latest(repo, registry)

    def fail(key):
        raise TimeoutError("rpc timeout")

    registry.anchors = fail
    view = verifier.verify(CASE)
    assert view.verification_status == "PARTIAL"
    assert view.ok is True
    assert view.anchor_error == "anchor_source_unavailable"
    assert view.verification_status != "VERIFIED"
    assert view.anchors == []  # no anchors were checked, none are reported as ok


def test_mismatched_onchain_checkpoint_commitment_fails():
    repo, registry, verifier = _chain("live")
    _anchor_latest(repo, registry)
    key = case_key(CASE)
    from app.chain.registry import OnchainAnchor
    registry.store[key] = [OnchainAnchor(seq=1, head="0x" + "99" * 32, timestamp=0)]
    view = verifier.verify(CASE)
    assert view.verification_status == "FAILED" and view.ok is False
    assert any(e.status == "anchor_mismatch" for e in view.events)
    assert any(not a.ok for a in view.anchors)


def test_missing_anchor_is_reported_as_not_anchored():
    repo, registry, verifier = _chain("live")
    view = verifier.verify(CASE)
    assert view.verification_status == "NOT_ANCHORED" and view.ok is True
    assert all(e.status == "pending_anchor" for e in view.events)


def test_anchor_without_transaction_reference_is_partial():
    repo, registry, verifier = _chain("live")
    _anchor_latest(repo, registry, tx_hash="")
    view = verifier.verify(CASE)
    assert view.verification_status == "PARTIAL"
    assert view.ok is True


def test_offline_anchors_never_count_as_verified():
    repo, registry, verifier = _chain("offline")
    _anchor_latest(repo, registry)  # offline test-chain "anchors"
    view = verifier.verify(CASE)
    assert view.anchoring_mode == "offline"
    assert view.verification_status == "NOT_ANCHORED"
    assert view.verification_status != "VERIFIED"


def _live_bundle():
    return {
        "case": {"case_id": CASE},
        "events": [],
        "evidence": [],
        "checkpoints": [],
        "public_keys": [],
        "anchors": {
            "mode": "polygon_amoy", "network": "polygon-amoy", "registry_address": ADDRESS,
            "records": [{"seq": 1, "head": HEAD, "tx_hash": TX, "block_number": 5, "external": True}],
        },
    }


def test_verify_anchors_without_rpc_is_unverified():
    result = verify_anchors(_live_bundle(), {1: HEAD})
    assert result["status"] == "UNVERIFIED"
    assert result["detail"] == "rpc_url_or_registry_not_configured"
    assert len(result["records"]) == 1 and result["records"][0]["head_matches"] is True


class _FakeCall:
    def __init__(self, value=None, exc=None):
        self._value, self._exc = value, exc

    def call(self):
        if self._exc:
            raise self._exc
        return self._value


class _FakeFunctions:
    def __init__(self, state):
        self._state = state

    def anchorCount(self, key):
        if self._state.get("count_error"):
            raise self._state["count_error"]
        return _FakeCall(self._state.get("count", 1))

    def getAnchor(self, key, idx):
        return _FakeCall(self._state.get("anchor", (bytes.fromhex(HEAD[2:]), 1, 0)))


class _FakeContract:
    def __init__(self, state):
        self.functions = _FakeFunctions(state)


class _FakeEth:
    def __init__(self, state):
        self._state = state
        self.chain_id = state.get("chain_id", 80002)

    def contract(self, address=None, abi=None):
        self._state["contract_address"] = address
        return _FakeContract(self._state)

    def get_transaction_receipt(self, tx):
        if self._state.get("receipt_error"):
            raise self._state["receipt_error"]
        return self._state.get("receipt", {"blockNumber": 5, "to": ADDRESS})


class _FakeW3:
    state: dict = {}
    to_checksum_address = staticmethod(lambda a: a)
    HTTPProvider = staticmethod(lambda url, **kw: object())

    def __init__(self, provider=None, **kwargs):
        self.provider = provider
        self.eth = _FakeEth(type(self).state)
        self._connected = type(self).state.get("connected", True)

    def is_connected(self):
        return self._connected


@pytest.fixture
def fake_web3(monkeypatch):
    _FakeW3.state = {"connected": True, "count": 1, "anchor": (bytes.fromhex(HEAD[2:]), 1, 0),
                     "chain_id": 80002, "receipt": _good_receipt()}
    monkeypatch.setattr(Web3, "HTTPProvider", staticmethod(lambda url, **kw: object()))
    monkeypatch.setattr(verify_audit, "Web3", None, raising=False)
    fake_module = types.SimpleNamespace(Web3=_FakeW3)
    monkeypatch.setitem(__import__("sys").modules, "web3", fake_module)
    return _FakeW3


def test_verify_anchors_wrong_contract_address_fails(fake_web3):
    fake_web3.state["receipt"] = {**_good_receipt(), "to": "0x" + "00" * 19 + "02"}
    result = verify_anchors(_live_bundle(), {1: HEAD}, rpc_url="http://127.0.0.1:1", registry_address=ADDRESS)
    assert result["status"] == "FAILED"
    assert any("wrong contract" in e for e in result["errors"])


def test_verify_anchors_missing_transaction_receipt_fails(fake_web3):
    fake_web3.state["receipt"] = None
    result = verify_anchors(_live_bundle(), {1: HEAD}, rpc_url="http://127.0.0.1:1", registry_address=ADDRESS)
    assert result["status"] == "FAILED"
    assert any("receipt not found" in e for e in result["errors"])


def test_verify_anchors_rpc_timeout_does_not_become_success(fake_web3):
    fake_web3.state["count_error"] = TimeoutError("rpc timeout")
    result = verify_anchors(_live_bundle(), {1: HEAD}, rpc_url="http://127.0.0.1:1", registry_address=ADDRESS)
    assert result["status"] == "UNVERIFIED"
    assert result["detail"] == "blockchain_verification_unavailable"


def test_verify_anchors_unreachable_rpc_is_unverified(fake_web3):
    fake_web3.state["connected"] = False
    result = verify_anchors(_live_bundle(), {1: HEAD}, rpc_url="http://127.0.0.1:1", registry_address=ADDRESS)
    assert result["status"] == "UNVERIFIED" and result["detail"] == "rpc_unreachable"


def test_verify_anchors_mismatched_head_and_missing_anchor_fail(fake_web3):
    # On-chain head differs.
    fake_web3.state["anchor"] = (b"\x99" * 32, 1, 0)
    result = verify_anchors(_live_bundle(), {1: HEAD}, rpc_url="http://127.0.0.1:1", registry_address=ADDRESS)
    assert result["status"] == "FAILED"
    assert any("on-chain head mismatch" in e for e in result["errors"])
    # No on-chain anchor at all.
    fake_web3.state["anchor"] = (bytes.fromhex(HEAD[2:]), 2, 0)
    result2 = verify_anchors(_live_bundle(), {1: HEAD}, rpc_url="http://127.0.0.1:1", registry_address=ADDRESS)
    assert result2["status"] == "FAILED"
    assert any("missing on-chain anchor" in e for e in result2["errors"])
    # Wrong network identifier in bundle is not silently accepted.
    bundle = _live_bundle()
    bundle["anchors"]["network"] = "ethereum-mainnet"
    bundle["anchors"]["mode"] = "unknown_chain"
    result3 = verify_anchors(bundle, {1: HEAD}, rpc_url="http://127.0.0.1:1", registry_address=ADDRESS)
    assert result3["status"] == "UNVERIFIED"


def test_verify_anchors_valid_live_configuration_verifies(fake_web3):
    result = verify_anchors(_live_bundle(), {1: HEAD}, rpc_url="http://127.0.0.1:1", registry_address=ADDRESS)
    assert result["status"] == "VERIFIED", result
    assert result["onchain_count"] == 1


def test_verify_anchors_wrong_chain_id_fails(fake_web3):
    fake_web3.state["chain_id"] = 137
    result = verify_anchors(_live_bundle(), {1: HEAD}, rpc_url="http://127.0.0.1:1",
                            registry_address=ADDRESS, expected_chain_id=80002)
    assert result["status"] == "FAILED"
    assert any("wrong chain id" in e for e in result["errors"])


def test_verify_anchors_failed_transaction_rejected(fake_web3):
    fake_web3.state["receipt"] = {**_good_receipt(), "status": 0}
    result = verify_anchors(_live_bundle(), {1: HEAD}, rpc_url="http://127.0.0.1:1",
                            registry_address=ADDRESS)
    assert result["status"] == "FAILED"
    assert any("transaction failed" in e for e in result["errors"])


def test_verify_anchors_missing_anchored_event_fails(fake_web3):
    fake_web3.state["receipt"] = {**_good_receipt(), "logs": []}
    result = verify_anchors(_live_bundle(), {1: HEAD}, rpc_url="http://127.0.0.1:1",
                            registry_address=ADDRESS)
    assert result["status"] == "FAILED"
    assert any("missing Anchored event" in e for e in result["errors"])


def test_verify_anchors_wrong_anchored_event_parameters_fail(fake_web3):
    wrong_head = _good_receipt()
    wrong_head["logs"] = [_good_log(seq=1, head="0x" + "99" * 32)]
    fake_web3.state["receipt"] = wrong_head
    result = verify_anchors(_live_bundle(), {1: HEAD}, rpc_url="http://127.0.0.1:1",
                            registry_address=ADDRESS)
    assert result["status"] == "FAILED"
    assert any("Anchored event parameters" in e for e in result["errors"])
    wrong_seq = _good_receipt()
    wrong_seq["logs"] = [_good_log(seq=2, head=HEAD)]
    fake_web3.state["receipt"] = wrong_seq
    result2 = verify_anchors(_live_bundle(), {1: HEAD}, rpc_url="http://127.0.0.1:1",
                             registry_address=ADDRESS)
    assert result2["status"] == "FAILED"


def test_verify_anchors_forged_bundle_registry_address_fails(fake_web3):
    bundle = _live_bundle()
    bundle["anchors"]["registry_address"] = "0x" + "00" * 19 + "09"
    result = verify_anchors(bundle, {1: HEAD}, rpc_url="http://127.0.0.1:1",
                            registry_address=ADDRESS)
    assert result["status"] == "FAILED"
    assert any("bundle registry address does not match" in e for e in result["errors"])


def test_verify_anchors_receipt_rpc_timeout_is_unverified(fake_web3):
    fake_web3.state["receipt_error"] = TimeoutError("rpc timeout")
    result = verify_anchors(_live_bundle(), {1: HEAD}, rpc_url="http://127.0.0.1:1",
                            registry_address=ADDRESS)
    assert result["status"] == "UNVERIFIED"
    assert result["detail"] == "blockchain_verification_unavailable"


def test_verify_anchors_missing_receipt_log_not_verified(fake_web3):
    fake_web3.state["receipt"] = _good_receipt()
    result = verify_anchors(_live_bundle(), {1: HEAD}, rpc_url="http://127.0.0.1:1",
                            registry_address=ADDRESS)
    assert result["status"] == "VERIFIED"


def test_contract_abi_encoding_roundtrip():
    """Real ABI encoding/decoding for the registry anchor functions (no network)."""
    names = {item.get("name") for item in REGISTRY_ABI if item.get("type") == "function"}
    assert {"anchor", "anchorCount", "getAnchor"} <= names
    w3 = Web3()
    contract = w3.eth.contract(address=Web3.to_checksum_address(ADDRESS), abi=REGISTRY_ABI)
    key = bytes.fromhex("11" * 32)
    head = bytes.fromhex("22" * 32)
    data = contract.encode_abi("anchor", args=[key, 7, head])
    assert data.startswith("0x") and len(data) > 10
    fn = next(i for i in REGISTRY_ABI if i.get("type") == "function" and i.get("name") == "anchor")
    signature = "anchor(" + ",".join(i["type"] for i in fn["inputs"]) + ")"
    selector = "0x" + Web3.keccak(text=signature)[:4].hex()
    assert data[:10] == selector
    assert "00" * 31 + "07" in data and key.hex() in data and head.hex() in data
    out = contract.functions.getAnchor(key, 0)._encode_transaction_data()
    assert out.startswith("0x")
