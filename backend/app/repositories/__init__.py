"""Persistence boundaries. Workflow data and identity/invite data go through these interfaces.

Development and tests use the in-memory implementations. Production uses the Supabase adapter around the existing
SupabaseRepository, which is kept unchanged.
"""
from app.repositories.identity import (
    EnrollmentGrantRecord,
    IdentityRepository,
    InMemoryIdentityRepository,
    InvitationRejected,
    StaffInvitationRecord,
    StaffRecord,
)
from app.repositories.workflow import (
    InMemoryWorkflowRepository,
    SupabaseWorkflowRepository,
    WorkflowRepository,
)

__all__ = [
    "EnrollmentGrantRecord",
    "IdentityRepository",
    "InMemoryIdentityRepository",
    "InMemoryWorkflowRepository",
    "InvitationRejected",
    "StaffInvitationRecord",
    "StaffRecord",
    "SupabaseWorkflowRepository",
    "WorkflowRepository",
]
