"""Tenant-, branch-, seller- and permission-scoped global search."""

from flask_login import current_user


def _can_search_endpoint(endpoint: str) -> bool:
    """Mirror the permission that protects the page linked by each result."""
    role = (getattr(current_user, "role", None) or "").strip().lower()
    # SuperAdmin has no single active tenant context in the company application.
    # Never let the generic search helper query without an explicit tenant.
    if role == "superadmin":
        return False
    if role == "admin":
        return True

    from app import _user_has_permission
    from stockarmobile.permissions import EMPLOYEE_ADMIN_ONLY, employee_endpoint_permission

    required = employee_endpoint_permission(endpoint, "GET")
    if not required or required == EMPLOYEE_ADMIN_ONLY:
        return False
    return bool(_user_has_permission(current_user, required))


def global_search(term):
    """Return only records the current actor can open in the active tenant/branch."""
    if not getattr(current_user, "is_authenticated", False):
        return []

    from app import (
        CashSession,
        Client,
        Product,
        PurchaseOrder,
        Sale,
        Supplier,
        scope_query_to_company,
    )
    from stockarmobile.branch_context import get_active_branch_id
    from stockarmobile.tenant import get_current_company_id

    company_id = get_current_company_id(current_user)
    if company_id is None:
        return []

    q = (term or "").strip()
    if not q:
        return []
    like = f"%{q}%"
    role = (getattr(current_user, "role", None) or "").strip().lower()
    is_admin = role == "admin"

    # Product and client records are company-wide master data in StockArMobile;
    # their pages enforce their own module permission and use tenant scoping.
    can_products = _can_search_endpoint("products.index")
    can_clients = _can_search_endpoint("clients.index")
    can_sales = _can_search_endpoint("sales.index")
    can_purchases = _can_search_endpoint("purchases.index")
    can_cash = _can_search_endpoint("cash.index")

    active_branch_id = get_active_branch_id()
    results = []

    if can_products:
        product_query = scope_query_to_company(
            Product.query.filter(
                Product.active.is_(True),
                (Product.name.ilike(like))
                | (Product.barcode.ilike(like))
                | (Product.brand.ilike(like)),
            ),
            Product,
        )
        for product in product_query.order_by(Product.name).limit(8):
            results.append({
                "type": "Producto",
                "title": product.name,
                "subtitle": product.barcode,
                "url": "/productos/",
            })

    if can_clients:
        client_query = scope_query_to_company(
            Client.query.filter(
                Client.active.is_(True),
                (Client.name.ilike(like))
                | (Client.email.ilike(like))
                | (Client.whatsapp.ilike(like)),
            ),
            Client,
        )
        for client in client_query.order_by(Client.name).limit(6):
            results.append({
                "type": "Cliente",
                "title": client.name,
                "subtitle": client.whatsapp or client.email or "",
                "url": "/clientes/",
            })

    if can_sales and q.isdigit():
        sale_query = scope_query_to_company(
            Sale.query.filter(Sale.id == int(q)),
            Sale,
        )
        if active_branch_id is not None:
            sale_query = sale_query.filter(Sale.branch_id == active_branch_id)
        if not is_admin:
            sale_query = sale_query.filter(Sale.seller_id == current_user.id)
        sale = sale_query.first()
        if sale:
            results.append({
                "type": "Venta",
                "title": f"Venta #{sale.id}",
                "subtitle": sale.customer or "",
                "url": f"/ventas/{sale.id}",
            })

    # Purchases and suppliers are administrator-only endpoints for employees.
    if can_purchases:
        purchase_query = (
            scope_query_to_company(
                PurchaseOrder.query.join(
                    Supplier,
                    PurchaseOrder.supplier_id == Supplier.id,
                    isouter=True,
                ),
                PurchaseOrder,
            )
            .filter(Supplier.name.ilike(like))
        )
        if active_branch_id is not None:
            purchase_query = purchase_query.filter(PurchaseOrder.branch_id == active_branch_id)
        for purchase in purchase_query.order_by(PurchaseOrder.date.desc()).limit(5):
            results.append({
                "type": "Compra",
                "title": f"Compra #{purchase.id}",
                "subtitle": purchase.supplier.name if purchase.supplier else "",
                "url": "/compras/",
            })

        supplier_query = scope_query_to_company(
            Supplier.query.filter(
                Supplier.active.is_(True),
                Supplier.name.ilike(like),
            ),
            Supplier,
        )
        for supplier in supplier_query.order_by(Supplier.name).limit(5):
            results.append({
                "type": "Proveedor",
                "title": supplier.name,
                "subtitle": supplier.whatsapp or supplier.email or "",
                "url": "/compras/",
            })

    if can_cash:
        cash_query = scope_query_to_company(
            CashSession.query.filter(CashSession.status.ilike(like)),
            CashSession,
        )
        if active_branch_id is not None:
            cash_query = cash_query.filter(CashSession.branch_id == active_branch_id)
        if not is_admin:
            cash_query = cash_query.filter(CashSession.user_id == current_user.id)
        for cash in cash_query.order_by(CashSession.opened_at.desc()).limit(3):
            results.append({
                "type": "Caja",
                "title": f"Caja #{cash.id}",
                "subtitle": cash.status,
                "url": "/caja/",
            })

    return results[:20]
