"""Live policy tests. FakeSemaphore exercises control flow only, never cryptographic validity."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.chain.semaphore import ProofIn, SemaphoreClient
from app.chain.signals import bytes32_text, issue_ticket, message_text, submission_scope, valid_ticket
from app.chain.zk_repo import Member, PostgresZkRepository
from app.chain.zk_service import ProofRejected, ZkService
from tests.chain.fakes import FakeSemaphore

KEY = b'test-only' * 4


@pytest.fixture
def setup():
    repo = Mock(spec=PostgresZkRepository)
    fixture = FakeSemaphore()
    fixture.members = [11, 22]
    sem = Mock(spec=SemaphoreClient, wraps=fixture)
    repo.members.return_value = [Member(0, 11, 1001, ''), Member(1, 22, 1002, '')]
    repo.nullifier_used.return_value = False
    repo.reserve.return_value = True
    return ZkService(sem, repo, 7), sem, repo


def submission(nullifier=42):
    ticket = issue_ticket(KEY, "complaint")
    payload = json.dumps({"client_nonce": ticket, "description": "synthetic report"})
    proof = ProofIn(merkle_tree_depth=16, merkle_tree_root=1002, nullifier=nullifier,
                    scope=bytes32_text(submission_scope(ticket)), message=bytes32_text(message_text(payload)),
                    points=list(range(8)))
    return proof, payload


def submit(zk, proof, payload):
    return zk.verify_submission(proof, payload, [], "complaint", case_ref="INC-TEST", ticket_key=KEY)


def test_separate_reports_and_atomic_conflict(setup):
    zk, sem, repo = setup
    first, second = submission(), submission(43)
    assert first[0].scope != second[0].scope
    for args in (first, second):
        assert submit(zk, *args).tx_hash
    assert repo.confirm.call_count == 2
    repo.reserve.return_value = False
    with pytest.raises(ProofRejected, match="replay"):
        submit(zk, *first)
    assert repo.confirm.call_count == 2


@pytest.mark.parametrize("problem,reason", [
    ("unauthorized", "invalid_proof"), ("stale_root", "unknown_root"),
    ("tamper", "message_mismatch"), ("scope", "scope_mismatch"),
    ("expired", "proof_expired"), ("timeout", "unknown_revert"), ("missing_tx", "verification_unavailable"),
])
def test_fail_closed(setup, monkeypatch, problem, reason):
    zk, sem, repo = setup
    proof, payload = submission()
    if problem == "unauthorized":
        sem.verify.return_value = False
    elif problem == "stale_root":
        proof.merkle_tree_root += 1
    elif problem == "tamper":
        payload += " "
    elif problem == "scope":
        proof.scope += 1
    elif problem == "expired":
        monkeypatch.setattr("app.chain.signals.time.time", lambda: 2**40)
    elif problem == "timeout":
        sem.verify.side_effect = TimeoutError()
    elif problem == "missing_tx":
        sem.validate = lambda *_: ""
    with pytest.raises(ProofRejected, match=reason):
        submit(zk, proof, payload)
    repo.confirm.assert_not_called()


def test_persistent_storage_rejects_simulated_verifier():
    with pytest.raises(ValueError):
        ZkService(FakeSemaphore(), PostgresZkRepository("unused"), 1)


def test_live_challenge_ticket_is_case_bound(setup):
    zk, _, _ = setup
    ticket = issue_ticket(KEY, "chl:target")
    payload = json.dumps({"client_nonce": ticket})
    proof, _ = submission()
    proof.message = bytes32_text(message_text(payload))
    proof.scope = bytes32_text("chl:target")
    with pytest.raises(ProofRejected, match="proof_expired"):
        zk.verify_submission(proof, payload, ["chl:other"], "challenge", case_ref="INC-TEST", ticket_key=KEY)
    assert zk.verify_submission(proof, payload, ["chl:target"], "challenge",
                                case_ref="INC-TEST", ticket_key=KEY).tx_hash


def test_ticket_rejects_substitution():
    ticket = issue_ticket(KEY, "chl:case1")
    assert not valid_ticket(KEY, "chl:case2", ticket)
    assert not valid_ticket(KEY, "chl:case1", ticket[:-4] + "AAAA")
    assert not valid_ticket(b"another group", "chl:case1", ticket)


def test_missing_receipt_cannot_verify(setup):
    zk, _, repo = setup
    repo.confirmed.return_value = False
    case = SimpleNamespace(case_id="INC-1", raw_payload="{}", proof_tx="0x123", nullifier="42")
    assert not zk.receipt_matches(case)
