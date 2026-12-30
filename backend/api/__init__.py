# API routes
from .auth import router as auth_router
from .projects import router as projects_router
from .documents import router as documents_router
from .documents import drafts_router as documents_drafts_router
from .review import router as review_router
from .review import rule_docs_router as review_rule_docs_router
from .duplicate_check import router as duplicate_check_router
from .duplicate_check import capabilities_router as duplicate_check_capabilities_router
from .share import router as share_router
from .knowledge import router as knowledge_router
from .feedback import router as feedback_router
from .experience import router as experience_router
from .admin import router as admin_router
from .profile import router as profile_router
from .billing import router as billing_router
from .announcements import router as announcements_router
from .system_status import router as system_status_router
from .blind_check import router as blind_check_router
from .blind_check_scheme import router as blind_check_scheme_router
from .blind_check_official import router as blind_check_official_router
from .blind_check_annotate import router as blind_check_annotate_router
from .vsto_tools import router as vsto_tools_router
from .admin_sales import router as admin_sales_router
from .admin_bid_wizard import router as admin_bid_wizard_router
from .bid_draft import router as bid_draft_router
from .polish import router as polish_router
from .bid_wizard import router as bid_wizard_router
from .open import router as open_router

__all__ = [
    "auth_router",
    "projects_router",
    "documents_router",
    "documents_drafts_router",
    "review_router",
    "review_rule_docs_router",
    "duplicate_check_router",
    "duplicate_check_capabilities_router",
    "share_router",
    "knowledge_router",
    "feedback_router",
    "experience_router",
    "admin_router",
    "profile_router",
    "billing_router",
    "announcements_router",
    "system_status_router",
    "blind_check_router",
    "blind_check_scheme_router",
    "blind_check_official_router",
    "blind_check_annotate_router",
    "vsto_tools_router",
    "admin_sales_router",
    "admin_bid_wizard_router",
    "bid_draft_router",
    "polish_router",
    "bid_wizard_router",
    "open_router",
]
