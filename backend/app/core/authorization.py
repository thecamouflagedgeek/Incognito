"""Explicit, default-deny authorization policies for every /hr/* route.

Each HR route declares a policy (name + allowed roles, or public for token-only onboarding). The router-level
hr_guard dependency refuses any route without a policy. Case-level checks (assignment, challenged, revoked) are
enforced in app.stub.hr and their denials are audited.
"""
from __future__ import annotations

from dataclasses import dataclass

from fastapi import HTTPException, Request

from app.core.staff_auth import Staff, authenticate_staff
from app.repositories.identity import STAFF_ROLES

ALL_STAFF = frozenset(STAFF_ROLES)
HR_ADMIN = frozenset({"hr_reviewer", "administrator"})
SUPERVISORY = frozenset({"hr_reviewer", "independent_reviewer", "administrator"})
INVESTIGATION_TEAM = frozenset({"assigned_investigator", "hr_reviewer", "administrator"})
INVESTIGATOR_OR_ADMIN = frozenset({"assigned_investigator", "administrator"})
INDEPENDENT_REVIEWERS = frozenset({"independent_reviewer", "administrator"})
EXPORT_ROLES = frozenset({"assigned_investigator", "hr_reviewer", "independent_reviewer", "administrator"})


@dataclass(frozen=True)
class Policy:
    name: str
    roles: frozenset[str] = frozenset()
    public: bool = False


def policy(name: str, roles: frozenset[str] = frozenset(), public: bool = False):
    """Attach an explicit access policy to a route handler."""
    def decorator(fn):
        fn.__hr_policy__ = Policy(name=name, roles=frozenset(roles), public=public)
        return fn
    return decorator


def audit_denial(request: Request, case_id: str | None, actor_id: str, reason: str) -> None:
    """Record an access denial in the Silent Audit when the case and audit service are available."""
    if not case_id:
        return
    store = getattr(request.app.state, "store", None)
    chain = getattr(request.app.state, "chain", None)
    if store is None or chain is None:
        return
    case = store.cases.get(case_id)
    if case is None:
        return
    chain.audit.record(case_id, "access_denied", {"member_id": actor_id, "reason": reason})
    store.save()


def current_staff(request: Request) -> Staff:
    return authenticate_staff(request)


def hr_guard(request: Request) -> None:
    route = request.scope.get("route")
    endpoint = getattr(route, "endpoint", None)
    declared: Policy | None = getattr(endpoint, "__hr_policy__", None)
    if declared is None:
        raise HTTPException(403, {"reason": "default_denied",
                                  "message": "No access policy is defined for this route."})
    if declared.public:
        return
    user = authenticate_staff(request)
    if declared.roles and user.role not in declared.roles:
        audit_denial(request, request.path_params.get("case_id"), user.id, f"role_not_allowed:{declared.name}")
        raise HTTPException(403, {"reason": "forbidden",
                                  "message": f"403: Forbidden - Role {user.role} cannot access {declared.name}."})
