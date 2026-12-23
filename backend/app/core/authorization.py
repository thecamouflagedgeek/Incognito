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

POLICY_ROLES = {
    "hr.me": ALL_STAFF,
    "hr.cases.list": ALL_STAFF,
    "hr.cases.read": ALL_STAFF,
    "hr.cases.assign_committee": HR_ADMIN,
    "hr.cases.messages.read": ALL_STAFF,
    "hr.cases.messages.send": INVESTIGATION_TEAM,
    "hr.challenges.list": ALL_STAFF,
    "hr.challenges.read": ALL_STAFF,
    "hr.challenges.decide": INDEPENDENT_REVIEWERS,
    "hr.witnesses.list": ALL_STAFF,
    "hr.witnesses.summary": ALL_STAFF,
    "hr.witnesses.invite": INVESTIGATOR_OR_ADMIN,
    "hr.audit.read": ALL_STAFF,
    "hr.evidence.read": ALL_STAFF,
    "hr.evidence.vault.read": ALL_STAFF,
    "hr.evidence.verify": ALL_STAFF,
    "hr.cases.integrity": ALL_STAFF,
    "hr.cases.verification_bundle": ALL_STAFF,
    "hr.cases.checkpoint.create": SUPERVISORY,
    "hr.cases.checkpoints.list": ALL_STAFF,
    "hr.cases.related": ALL_STAFF,
    "hr.patterns.read": ALL_STAFF,
    "hr.cases.resolve": INVESTIGATION_TEAM,
    "hr.insights.read": SUPERVISORY,
    "hr.cases.export": EXPORT_ROLES,
    "hr.committee_pool.read": ALL_STAFF,
    "hr.staff.invite": HR_ADMIN,
    "hr.enrollment.invite": HR_ADMIN,
}

ROLE_DASHBOARD = {
    "hr_reviewer": "dashboard",
    "administrator": "dashboard",
    "assigned_investigator": "inbox",
    "independent_reviewer": "committee",
    "committee_member": "committee",
}

ROLE_DASHBOARD_PAGES = {
    "hr_reviewer": ("dashboard", "reports", "report_details", "committee", "witness", "inbox", "repeat_allegations"),
    "administrator": ("dashboard", "reports", "report_details", "committee", "witness", "inbox", "repeat_allegations"),
    "assigned_investigator": ("dashboard", "reports", "report_details", "witness", "inbox"),
    "independent_reviewer": ("dashboard", "reports", "report_details", "committee", "repeat_allegations"),
    "committee_member": ("dashboard", "reports", "report_details", "committee"),
}


def staff_capabilities(role: str) -> dict:
    """Return UI capabilities from the same server-owned staff role used by route policies."""
    return {
        "permissions": sorted(name for name, roles in POLICY_ROLES.items() if role in roles),
        "dashboard": ROLE_DASHBOARD.get(role, "dashboard"),
        "allowed_pages": list(ROLE_DASHBOARD_PAGES.get(role, ())),
    }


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
