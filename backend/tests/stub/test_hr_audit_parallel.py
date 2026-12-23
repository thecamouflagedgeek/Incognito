"""The all-cases audit view must not check cases one at a time: each check makes network round trips."""
import threading

from app.stub import hr


def test_all_cases_audit_checks_cases_concurrently(monkeypatch):
    both_running = threading.Barrier(2, timeout=5)

    def slow_dtos(request, case):
        both_running.wait()  # times out unless the two cases are checked at the same time
        return [{"complaintId": case, "timestamp": case}]

    monkeypatch.setattr(hr, "audit_dtos", slow_dtos)
    rows = hr.audit_dtos_for_cases(None, ["a", "b"])
    assert [r["complaintId"] for r in rows] == ["b", "a"]
