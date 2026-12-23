"""Persistence boundaries. Workflow data and identity/invite data go through these interfaces.

Development and tests use the in-memory implementations. Production uses the Supabase adapters:
SupabaseWorkflowRepository wraps SupabaseRepository, and app/core/supabase_identity.py provides the private-schema
identity adapter.
"""
from app.repositories.identity import (
    STAFF_ROLES,
    EnrollmentGrantRecord,
    IdentityRepository,
    InMemoryIdentityRepository,
    InvitationRejected,
    StaffInvitationRecord,
    StaffRecord,
    is_uuid_subject,
    normalize_email,
    normalize_subject,
)
from app.repositories.workflow import (
    InMemoryWorkflowRepository,
    SupabaseWorkflowRepository,
    WorkflowRepository,
)

__all__ = [
    "STAFF_ROLES",
    "EnrollmentGrantRecord",
    "IdentityRepository",
    "InMemoryIdentityRepository",
    "InMemoryWorkflowRepository",
    "InvitationRejected",
    "StaffInvitationRecord",
    "StaffRecord",
    "SupabaseWorkflowRepository",
    "WorkflowRepository",
    "is_uuid_subject",
    "normalize_email",
    "normalize_subject",
]
