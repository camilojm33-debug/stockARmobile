"""Premium multi-branch tenant context and access checks."""
from flask import abort, session
from flask_login import current_user

SESSION_KEY = "stockarmobile_active_branch_id"


def multibranch_enabled(company=None):
    if company is None:
        from app import Company
        company = Company.query.filter_by(id=getattr(current_user, "company_id", None)).first()
    if company is None:
        return False
    from services.ai_agent.usage_service import can_use_commercial_feature
    return bool(can_use_commercial_feature(company, "multi_branch").allowed)


def accessible_branches(company_id=None):
    from app import Branch, UserBranchAccess
    company_id = company_id or getattr(current_user, "company_id", None)
    if not company_id or not getattr(current_user, "is_authenticated", False):
        return []
    query = Branch.query.filter_by(company_id=int(company_id), active=True)
    if getattr(current_user, "role", None) not in {"admin", "superadmin"}:
        query = query.join(UserBranchAccess, UserBranchAccess.branch_id == Branch.id).filter(
            UserBranchAccess.user_id == int(current_user.id),
            UserBranchAccess.company_id == int(company_id),
        )
    return query.order_by(Branch.is_default.desc(), Branch.name.asc(), Branch.id.asc()).all()


def get_active_branch_id_for_company(company_id, *, require_feature=True):
    """Resolve the active branch for an explicit tenant, including SuperAdmin workflows."""
    if not getattr(current_user, "is_authenticated", False):
        return None
    try:
        company_id = int(company_id)
    except (TypeError, ValueError):
        return None
    if company_id <= 0:
        return None

    from stockarmobile.permissions import is_superadmin
    if not is_superadmin(current_user):
        from stockarmobile.tenant import get_current_company_id
        active_company_id = get_current_company_id(current_user)
        if active_company_id is None or int(active_company_id) != company_id:
            abort(403)

    from app import Company
    company = Company.query.filter_by(id=company_id, active=True).first()
    if company is None:
        abort(403)

    branches = accessible_branches(company_id)
    # Every tenant operates its existing single Casa central through the same
    # branch-aware stock ledger, even on non-Premium plans. Premium only unlocks
    # selection and creation of additional locations.
    if not multibranch_enabled(company):
        from app import Branch
        default_branch = Branch.query.filter_by(company_id=int(company_id), is_default=True, active=True).first()
        branches = [item for item in branches if default_branch is not None and int(item.id) == int(default_branch.id)]
    if not branches:
        # A legacy/test schema with no branch records keeps the old single-tenant
        # behavior. Once a company has branches, missing assignment is deny-by-default.
        from app import Branch
        branch_count = Branch.query.filter_by(company_id=int(company_id)).count()
        if branch_count > 0:
            abort(403)
        return None
    valid_ids = {int(item.id) for item in branches}
    try:
        selected = int(session.get(SESSION_KEY)) if session.get(SESSION_KEY) is not None else None
    except (TypeError, ValueError):
        selected = None
    if selected not in valid_ids:
        default = next((item for item in branches if item.is_default), branches[0])
        selected = int(default.id)
        session[SESSION_KEY] = selected
    return selected


def get_active_branch_id(*, require_feature=True):
    # Preserve the legacy active-company branch behavior for existing callers.
    # SuperAdmin flows that explicitly select a different company use
    # get_active_branch_id_for_company(company_id) instead.
    return get_active_branch_id_for_company(
        getattr(current_user, "company_id", None),
        require_feature=require_feature,
    )


def get_active_branch(*, branch_id=None, company_id=None):
    from app import Branch
    if branch_id is None:
        if company_id is not None:
            branch_id = get_active_branch_id_for_company(company_id)
        else:
            branch_id = get_active_branch_id()
    if branch_id is None:
        return None
    if company_id is None:
        company_id = getattr(current_user, "company_id", None)
    return Branch.query.filter_by(id=branch_id, company_id=company_id, active=True).first()


def get_default_branch_id(company_id):
    """Return the company's active default fulfillment branch without user context."""
    from app import Branch

    try:
        company_id = int(company_id)
    except (TypeError, ValueError):
        return None
    branch = Branch.query.filter_by(
        company_id=company_id, is_default=True, active=True
    ).order_by(Branch.id.asc()).first()
    if branch is None:
        branch = Branch.query.filter_by(
            company_id=company_id, active=True
        ).order_by(Branch.id.asc()).first()
    return int(branch.id) if branch is not None else None


def branch_id_for_record():
    return get_active_branch_id()
