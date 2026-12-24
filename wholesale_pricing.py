"""Administración tenant-scoped de listas de precios mayoristas."""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import wraps
from io import BytesIO

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required
from sqlalchemy import Index, UniqueConstraint, func, or_
from sqlalchemy.exc import IntegrityError

from app import Company, db, tenant_required
from services.ai_agent.usage_service import can_use_commercial_feature
from stockarmobile.helpers.dates import utcnow_naive

bp = Blueprint("wholesale_pricing", __name__, url_prefix="/precios-mayoristas")


class PriceList(db.Model):
    __tablename__ = "price_lists"
    __table_args__ = (
        UniqueConstraint("company_id", "code", name="uq_price_lists_company_code"),
        Index("ix_price_lists_company_active", "company_id", "active"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    code = db.Column(db.String(80), nullable=False)
    active = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    effective_from = db.Column(db.Date)
    effective_until = db.Column(db.Date)
    # Wholesale tariffs do not stack retail promotions unless a future policy explicitly enables it.
    allow_promotions = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow_naive)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow_naive, onupdate=utcnow_naive)

    items = db.relationship("PriceListItem", backref="price_list", cascade="all, delete-orphan", lazy="selectin")
    discount_rules = db.relationship(
        "PriceListDiscountRule",
        backref="price_list",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="PriceListDiscountRule.min_quantity",
    )
    company = db.relationship("Company")
    created_by = db.relationship("User")


class PriceListItem(db.Model):
    __tablename__ = "price_list_items"
    __table_args__ = (
        UniqueConstraint("price_list_id", "product_id", "min_quantity", name="uq_price_list_item_tier"),
        Index("ix_price_list_items_company_list_product", "company_id", "price_list_id", "product_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    price_list_id = db.Column(db.Integer, db.ForeignKey("price_lists.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    min_quantity = db.Column(db.Numeric(18, 3), nullable=False, default=Decimal("1.000"), server_default="1.000")
    unit_price = db.Column(db.Numeric(18, 2), nullable=False)
    # NULL means a fixed wholesale unit price. A percentage tier is evaluated
    # dynamically against the product's current retail price at sale/quote time.
    discount_percent = db.Column(db.Numeric(5, 2), nullable=True)
    active = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow_naive)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow_naive, onupdate=utcnow_naive)

    product = db.relationship("Product")
    company = db.relationship("Company")

    @property
    def effective_unit_price(self):
        """Current displayed price: fixed amount or percentage of current retail price."""
        if self.discount_percent is not None and self.product is not None:
            try:
                return _discounted_retail_price(
                    self.product, Decimal(str(self.discount_percent))
                )
            except ValueError:
                # Keep a valid stored amount visible if retail price was later removed.
                pass
        return self.unit_price


class PriceListDiscountRule(db.Model):
    """Quantity-based general percentage discount rules shared by a whole price list."""
    __tablename__ = "price_list_discount_rules"
    __table_args__ = (
        UniqueConstraint("price_list_id", "min_quantity", name="uq_price_list_discount_rule_tier"),
        Index("ix_price_list_discount_rules_company_list", "company_id", "price_list_id", "active"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    price_list_id = db.Column(db.Integer, db.ForeignKey("price_lists.id", ondelete="CASCADE"), nullable=False, index=True)
    min_quantity = db.Column(db.Numeric(18, 3), nullable=False, default=Decimal("1.000"))
    discount_percent = db.Column(db.Numeric(5, 2), nullable=False)
    active = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow_naive)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow_naive, onupdate=utcnow_naive)

    company = db.relationship("Company")


def _company_id():
    return int(getattr(current_user, "company_id", 0) or 0)


def _require_admin():
    if not current_user.is_authenticated or getattr(current_user, "role", None) != "admin" or not _company_id():
        abort(403)


def _wholesale_plan_required(view):
    """Require an active commercial plan with wholesale-pricing entitlement."""
    @wraps(view)
    def decorated(*args, **kwargs):
        _require_admin()
        company = Company.query.filter_by(id=_company_id(), active=True).first()
        if company is None:
            flash("No se encontró la empresa activa.", "danger")
            return redirect(url_for("dashboard.index"))
        access = can_use_commercial_feature(company, "wholesale_pricing")
        if not access.allowed:
            flash(
                access.reason or "Los precios mayoristas requieren el plan Negocio o superior.",
                "warning",
            )
            return redirect(url_for("company_billing.subscription_portal"))
        return view(*args, **kwargs)
    return decorated


def _slug(value):
    normalized = unicodedata.normalize("NFKD", str(value or "").strip().lower())
    normalized = "".join(char for char in normalized if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", "-", normalized).strip("-")[:80]


def _date_value(value):
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise ValueError("La fecha de vigencia no es válida.")


def _discounted_retail_price(product, discount_percent: Decimal) -> Decimal:
    """Return a rounded wholesale price derived from the current retail price."""
    retail_price = Decimal(str(getattr(product, "price", 0) or 0))
    if not retail_price.is_finite() or retail_price <= 0:
        raise ValueError(
            f"el producto {getattr(product, 'name', '') or getattr(product, 'barcode', '')} "
            "no tiene un precio minorista válido para calcular el descuento"
        )
    if not discount_percent.is_finite() or discount_percent <= 0 or discount_percent >= Decimal("100"):
        raise ValueError("el descuento debe ser mayor a 0% y menor a 100%")
    discounted_price = (
        retail_price * (Decimal("100") - discount_percent) / Decimal("100")
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if discounted_price <= 0:
        raise ValueError(
            f"el descuento del producto {getattr(product, 'name', '') or getattr(product, 'barcode', '')} "
            "genera un precio de cero después del redondeo"
        )
    return discounted_price


def price_list_is_current(price_list, *, today=None) -> bool:
    """Return whether a list is active and within its inclusive validity dates."""
    today = today or date.today()
    if price_list is None or not bool(getattr(price_list, "active", False)):
        return False
    starts = getattr(price_list, "effective_from", None)
    ends = getattr(price_list, "effective_until", None)
    if starts is not None and starts > today:
        return False
    if ends is not None and ends < today:
        return False
    return True


def active_price_lists(company_id: int, *, include_inactive: bool = False):
    query = PriceList.query.filter_by(company_id=int(company_id))
    if not include_inactive:
        today = date.today()
        query = query.filter(
            PriceList.active.is_(True),
            or_(PriceList.effective_from.is_(None), PriceList.effective_from <= today),
            or_(PriceList.effective_until.is_(None), PriceList.effective_until >= today),
        )
    return query.order_by(PriceList.name.asc(), PriceList.id.asc()).all()


@bp.get("/")
@tenant_required
@login_required
@_wholesale_plan_required
def index():
    _require_admin()
    from app import Product

    company_id = _company_id()
    lists = active_price_lists(company_id, include_inactive=True)
    selected_id = request.args.get("list_id", type=int)
    selected = next((row for row in lists if row.id == selected_id), None)
    if selected is None:
        selected = next((row for row in lists if row.active), None)
    products = (
        Product.query.filter_by(company_id=company_id, active=True)
        .order_by(Product.name.asc(), Product.id.asc())
        .limit(50)
        .all()
    )
    category_expr = func.trim(func.coalesce(Product.category, ""))
    category_rows = (
        db.session.query(category_expr, func.count(Product.id))
        .filter(Product.company_id == company_id, Product.active.is_(True))
        .group_by(category_expr)
        .order_by(category_expr.asc())
        .all()
    )
    category_options = [
        {
            "value": category if category else "__stockar_uncategorized__",
            "label": category if category else "Sin categoría",
            "count": int(count),
        }
        for category, count in category_rows
    ]
    active_products_count = Product.query.filter_by(company_id=company_id, active=True).count()
    general_rules = (
        PriceListDiscountRule.query.filter_by(
            company_id=company_id, price_list_id=selected.id, active=True
        ).order_by(PriceListDiscountRule.min_quantity.asc()).all()
        if selected is not None
        else []
    )
    rows = (
        PriceListItem.query.filter_by(company_id=company_id, price_list_id=selected.id)
        .join(Product, Product.id == PriceListItem.product_id)
        .order_by(Product.name.asc(), PriceListItem.min_quantity.asc())
        .all()
        if selected is not None
        else []
    )
    return render_template(
        "precios_mayoristas/index.html",
        lists=lists,
        selected_list=selected,
        products=products,
        category_options=category_options,
        active_products_count=active_products_count,
        price_rows=rows,
        general_rules=general_rules,
        today=date.today().isoformat(),
    )


@bp.post("/listas")
@tenant_required
@login_required
@_wholesale_plan_required
def create_list():
    _require_admin()
    company_id = _company_id()
    name = str(request.form.get("name") or "").strip()[:120]
    code = _slug(request.form.get("code") or name)
    try:
        effective_from = _date_value(request.form.get("effective_from"))
        effective_until = _date_value(request.form.get("effective_until"))
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("wholesale_pricing.index"))
    if not name or not code:
        flash("Ingresá un nombre para la lista.", "danger")
        return redirect(url_for("wholesale_pricing.index"))
    if effective_from and effective_until and effective_until < effective_from:
        flash("La fecha final no puede ser anterior a la fecha inicial.", "danger")
        return redirect(url_for("wholesale_pricing.index"))
    if PriceList.query.filter_by(company_id=company_id, code=code).first():
        flash("Ya existe una lista con ese código en tu empresa.", "warning")
        return redirect(url_for("wholesale_pricing.index"))
    row = PriceList(
        company_id=company_id,
        name=name,
        code=code,
        effective_from=effective_from,
        effective_until=effective_until,
        allow_promotions=request.form.get("allow_promotions") == "1",
        created_by_user_id=int(current_user.id),
    )
    db.session.add(row)
    db.session.commit()
    flash("Lista de precios creada. Cargá los precios por producto y asignala a los clientes correspondientes.", "success")
    return redirect(url_for("wholesale_pricing.index", list_id=row.id))


@bp.post("/listas/<int:list_id>/editar")
@tenant_required
@login_required
@_wholesale_plan_required
def edit_list(list_id):
    """Edit list metadata without changing its product tiers or discount rules."""
    _require_admin()
    company_id = _company_id()
    row = PriceList.query.filter_by(id=list_id, company_id=company_id).first_or_404()

    name = str(request.form.get("name") or "").strip()[:120]
    code = _slug(request.form.get("code") or name)
    try:
        effective_from = _date_value(request.form.get("effective_from"))
        effective_until = _date_value(request.form.get("effective_until"))
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))

    if not name or not code:
        flash("Ingresá un nombre y un código válidos para la lista.", "danger")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))
    if effective_from and effective_until and effective_until < effective_from:
        flash("La fecha final no puede ser anterior a la fecha inicial.", "danger")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))

    duplicate = PriceList.query.filter(
        PriceList.company_id == company_id,
        PriceList.code == code,
        PriceList.id != row.id,
    ).first()
    if duplicate is not None:
        flash("Ya existe otra lista con ese código en tu empresa.", "warning")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))

    row.name = name
    row.code = code
    row.effective_from = effective_from
    row.effective_until = effective_until
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash("Ya existe otra lista con ese código en tu empresa. No se guardaron cambios.", "warning")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "Wholesale price-list metadata update failed: company_id=%s list_id=%s",
            company_id, list_id,
        )
        flash("No se pudo actualizar la lista. No se guardaron cambios.", "danger")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))

    flash("Datos de la lista actualizados. Los precios y reglas existentes se conservaron.", "success")
    return redirect(url_for("wholesale_pricing.index", list_id=list_id))





@bp.post("/listas/<int:list_id>/reglas-generales")
@tenant_required
@login_required
@_wholesale_plan_required
def save_general_rule(list_id):
    """Create or edit a general quantity discount rule scoped to this company's list."""
    _require_admin()
    company_id = _company_id()
    price_list = PriceList.query.filter_by(id=list_id, company_id=company_id).first_or_404()
    rule_id = request.form.get("rule_id", type=int)
    try:
        quantity = Decimal(str(request.form.get("min_quantity") or "").replace(",", "."))
        percent = Decimal(str(request.form.get("discount_percent") or "").replace(",", "."))
        if not quantity.is_finite() or quantity <= 0:
            raise ValueError("La cantidad mínima debe ser mayor a cero.")
        if not percent.is_finite() or percent <= 0 or percent >= Decimal("100"):
            raise ValueError("El descuento debe ser mayor a 0% y menor a 100%.")
        quantity = quantity.quantize(Decimal("0.001"))
        percent = percent.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if quantity <= 0:
            raise ValueError("La cantidad mínima debe ser de al menos 0,001.")
        if percent <= 0 or percent >= Decimal("100"):
            raise ValueError("El descuento debe quedar entre 0,01% y 99,99%.")
    except (InvalidOperation, TypeError, ValueError) as exc:
        message = str(exc) if isinstance(exc, ValueError) and str(exc) else "Ingresá una cantidad y un porcentaje válidos."
        flash(message, "danger")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))

    if rule_id:
        rule = PriceListDiscountRule.query.filter_by(
            id=rule_id, company_id=company_id, price_list_id=price_list.id
        ).first_or_404()
    else:
        rule = None

    collision = PriceListDiscountRule.query.filter_by(
        company_id=company_id,
        price_list_id=price_list.id,
        min_quantity=quantity,
    ).first()
    if collision is not None and (rule is None or collision.id != rule.id):
        if rule is not None:
            flash(
                "Ya existe otra regla para esa cantidad mínima. Editá la regla existente para evitar escalas duplicadas.",
                "warning",
            )
            return redirect(url_for("wholesale_pricing.index", list_id=list_id))
        rule = collision

    if rule is None:
        rule = PriceListDiscountRule(
            company_id=company_id,
            price_list_id=price_list.id,
            min_quantity=quantity,
            discount_percent=percent,
            active=True,
        )
        db.session.add(rule)
    else:
        rule.min_quantity = quantity
        rule.discount_percent = percent
        rule.active = True
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "Could not save general wholesale discount rule: company_id=%s list_id=%s",
            company_id, price_list.id,
        )
        flash("No se pudo guardar la regla general. No se aplicaron cambios.", "danger")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))
    flash(
        f"Regla general guardada: {percent:.2f}% de descuento desde {quantity:g} unidades.",
        "success",
    )
    return redirect(url_for("wholesale_pricing.index", list_id=list_id))


@bp.post("/listas/<int:list_id>/reglas-generales/<int:rule_id>/eliminar")
@tenant_required
@login_required
@_wholesale_plan_required
def delete_general_rule(list_id, rule_id):
    _require_admin()
    company_id = _company_id()
    price_list = PriceList.query.filter_by(id=list_id, company_id=company_id).first_or_404()
    rule = PriceListDiscountRule.query.filter_by(
        id=rule_id, company_id=company_id, price_list_id=price_list.id
    ).first_or_404()
    db.session.delete(rule)
    db.session.commit()
    flash("Regla general eliminada. Las tarifas específicas por producto se conservan.", "success")
    return redirect(url_for("wholesale_pricing.index", list_id=list_id))


@bp.get("/productos/buscar")
@tenant_required
@login_required
@_wholesale_plan_required
def search_products():
    """Search active products within the current company for the individual selector."""
    _require_admin()
    from app import Product

    company_id = _company_id()
    term = str(request.args.get("q") or "").strip()[:100]
    query = Product.query.filter_by(company_id=company_id, active=True)
    if term:
        pattern = f"%{term}%"
        query = query.filter(or_(Product.name.ilike(pattern), Product.barcode.ilike(pattern)))
    matches = query.order_by(Product.name.asc(), Product.id.asc()).limit(50).all()
    return jsonify({
        "products": [
            {
                "id": int(product.id),
                "name": product.name or "",
                "barcode": product.barcode or "",
            }
            for product in matches
        ],
        "limit": 50,
    })



@bp.get("/listas/<int:list_id>/previsualizar-masivo")
@tenant_required
@login_required
@_wholesale_plan_required
def bulk_preview(list_id):
    """Count existing and missing tiers for a safe bulk-price operation."""
    _require_admin()
    from app import Product

    company_id = _company_id()
    price_list = PriceList.query.filter_by(id=list_id, company_id=company_id).first_or_404()
    mode = str(request.args.get("bulk_mode") or "").strip().lower()
    if mode not in {"all", "category"}:
        abort(400)
    try:
        quantity = Decimal(str(request.args.get("min_quantity") or "1").replace(",", "."))
        if not quantity.is_finite() or quantity <= 0:
            raise ValueError
        quantity = quantity.quantize(Decimal("0.001"))
    except (InvalidOperation, TypeError, ValueError):
        return jsonify({"error": "La cantidad mínima no es válida."}), 400

    products_query = Product.query.filter_by(company_id=company_id, active=True)
    category = None
    if mode == "category":
        category = str(request.args.get("category") or "").strip()[:120]
        if not category:
            return jsonify({"error": "Seleccioná una categoría."}), 400
        category_expr = func.trim(func.coalesce(Product.category, ""))
        if category == "__stockar_uncategorized__":
            products_query = products_query.filter(category_expr == "")
        else:
            products_query = products_query.filter(category_expr == category)

    total = products_query.count()
    existing_query = (
        PriceListItem.query
        .join(Product, Product.id == PriceListItem.product_id)
        .filter(
            PriceListItem.company_id == company_id,
            PriceListItem.price_list_id == price_list.id,
            PriceListItem.min_quantity == quantity,
            PriceListItem.active.is_(True),
            Product.company_id == company_id,
            Product.active.is_(True),
        )
    )
    if mode == "category":
        category_expr = func.trim(func.coalesce(Product.category, ""))
        if category == "__stockar_uncategorized__":
            existing_query = existing_query.filter(category_expr == "")
        else:
            existing_query = existing_query.filter(category_expr == category)

    already_priced = min(existing_query.count(), total)
    return jsonify({
        "total": int(total),
        "already_priced": int(already_priced),
        "missing": int(max(total - already_priced, 0)),
        "min_quantity": str(quantity),
    })


@bp.post("/listas/<int:list_id>/items")
@tenant_required
@login_required
@_wholesale_plan_required
def save_item(list_id):
    _require_admin()
    from app import Product

    company_id = _company_id()
    price_list = PriceList.query.filter_by(id=list_id, company_id=company_id).first_or_404()
    product_id = request.form.get("product_id", type=int)
    item_id = request.form.get("item_id", type=int)
    bulk_mode = str(request.form.get("bulk_mode") or "single").strip().lower()
    bulk_action = str(request.form.get("bulk_action") or "fill_missing").strip().lower()
    pricing_mode = str(request.form.get("pricing_mode") or "fixed").strip().lower()

    if pricing_mode not in {"fixed", "discount_percent"}:
        flash("Seleccioná un tipo de precio válido.", "danger")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))

    try:
        quantity = Decimal(str(request.form.get("min_quantity") or "1").replace(",", "."))
        if not quantity.is_finite() or quantity <= 0:
            raise ValueError("La cantidad mínima debe ser mayor a cero.")
        quantity = quantity.quantize(Decimal("0.001"))
    except (InvalidOperation, TypeError, ValueError) as exc:
        message = str(exc) if isinstance(exc, ValueError) and str(exc) else "Ingresá una cantidad mínima válida."
        flash(message, "danger")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))

    unit_price = None
    discount_percent = None
    if pricing_mode == "fixed":
        raw_price = str(request.form.get("unit_price") or "").strip().replace(",", ".")
        if raw_price:
            try:
                unit_price = Decimal(raw_price)
                if not unit_price.is_finite() or unit_price <= 0:
                    raise ValueError("El precio mayorista debe ser mayor a cero.")
                unit_price = unit_price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            except (InvalidOperation, TypeError, ValueError) as exc:
                message = str(exc) if isinstance(exc, ValueError) and str(exc) else "Ingresá un precio mayorista válido."
                flash(message, "danger")
                return redirect(url_for("wholesale_pricing.index", list_id=list_id))
    else:
        raw_percent = str(request.form.get("discount_percent") or "").strip().replace(",", ".")
        if raw_percent:
            try:
                discount_percent = Decimal(raw_percent)
                if (
                    not discount_percent.is_finite()
                    or discount_percent <= 0
                    or discount_percent >= Decimal("100")
                ):
                    raise ValueError("El descuento debe ser mayor a 0% y menor a 100%.")
                discount_percent = discount_percent.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            except (InvalidOperation, TypeError, ValueError) as exc:
                message = str(exc) if isinstance(exc, ValueError) and str(exc) else "Ingresá un porcentaje válido."
                flash(message, "danger")
                return redirect(url_for("wholesale_pricing.index", list_id=list_id))

    if bulk_mode in {"all", "category"}:
        if item_id:
            abort(400)
        if bulk_action not in {"fill_missing", "replace_existing"}:
            flash("Seleccioná una operación masiva válida.", "danger")
            return redirect(url_for("wholesale_pricing.index", list_id=list_id))

        products_query = Product.query.filter_by(company_id=company_id, active=True)
        category = None
        if bulk_mode == "category":
            category = str(request.form.get("category") or "").strip()[:120]
            if not category:
                flash("Seleccioná una categoría para aplicar el precio.", "danger")
                return redirect(url_for("wholesale_pricing.index", list_id=list_id))
            category_expr = func.trim(func.coalesce(Product.category, ""))
            if category == "__stockar_uncategorized__":
                products_query = products_query.filter(category_expr == "")
            else:
                products_query = products_query.filter(category_expr == category)
        products = products_query.order_by(Product.id.asc()).all()
        if not products:
            flash("No hay productos activos dentro de la selección indicada.", "warning")
            return redirect(url_for("wholesale_pricing.index", list_id=list_id))

        # Match a tier by list, company, product and quantity. Other tiers are
        # never changed. The safe default only fills products without that tier.
        existing_items = PriceListItem.query.filter_by(
            company_id=company_id,
            price_list_id=price_list.id,
            min_quantity=quantity,
        ).all()
        items_by_product = {int(item.product_id): item for item in existing_items}
        if bulk_action == "fill_missing":
            products_to_apply = [
                product for product in products
                if (
                    int(product.id) not in items_by_product
                    or not bool(items_by_product[int(product.id)].active)
                )
            ]
            if not products_to_apply:
                flash(
                    f"Los {len(products)} productos seleccionados ya tienen un tramo desde {quantity:g}. "
                    "No se modificó ningún precio. Elegí «Reemplazar precios existentes» si realmente querés cambiar esos importes.",
                    "info",
                )
                return redirect(url_for("wholesale_pricing.index", list_id=list_id))
        else:
            products_to_apply = products

        if pricing_mode == "fixed" and unit_price is None:
            flash(
                f"Hay {len(products_to_apply)} productos seleccionados para el tramo desde {quantity:g}. "
                "Ingresá el precio fijo que querés aplicar.",
                "warning",
            )
            return redirect(url_for("wholesale_pricing.index", list_id=list_id))
        if pricing_mode == "discount_percent" and discount_percent is None:
            flash("Ingresá el porcentaje de descuento sobre el precio minorista.", "warning")
            return redirect(url_for("wholesale_pricing.index", list_id=list_id))

        # Calculate all per-product prices before changing the session so a
        # missing retail price cannot leave a partially applied bulk operation.
        try:
            prices_by_product = {
                int(product.id): (
                    unit_price
                    if pricing_mode == "fixed"
                    else _discounted_retail_price(product, discount_percent)
                )
                for product in products_to_apply
            }
        except ValueError as exc:
            flash(f"No se aplicaron cambios: {exc}. Corregí los precios minoristas e intentá nuevamente.", "danger")
            return redirect(url_for("wholesale_pricing.index", list_id=list_id))

        created = 0
        updated = 0
        below_cost = 0
        try:
            for product in products_to_apply:
                applied_price = prices_by_product[int(product.id)]
                item = items_by_product.get(int(product.id))
                if item is None:
                    item = PriceListItem(
                        company_id=company_id,
                        price_list_id=price_list.id,
                        product_id=product.id,
                        min_quantity=quantity,
                        unit_price=applied_price,
                        discount_percent=discount_percent if pricing_mode == "discount_percent" else None,
                        active=True,
                    )
                    db.session.add(item)
                    items_by_product[int(product.id)] = item
                    created += 1
                else:
                    # Existing rows are touched only in explicit replace mode.
                    item.unit_price = applied_price
                    item.discount_percent = discount_percent if pricing_mode == "discount_percent" else None
                    item.active = True
                    updated += 1
                cost = Decimal(str(product.cost_price or 0))
                if cost > 0 and applied_price < cost:
                    below_cost += 1
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception(
                "Wholesale bulk price update failed: company_id=%s list_id=%s mode=%s action=%s",
                company_id, price_list.id, bulk_mode, bulk_action,
            )
            flash("No se pudieron guardar los precios masivos. No se aplicaron cambios parciales.", "danger")
            return redirect(url_for("wholesale_pricing.index", list_id=list_id))

        scope_label = (
            "todos los productos activos"
            if bulk_mode == "all"
            else (category if category != "__stockar_uncategorized__" else "Sin categoría")
        )
        amount_label = (
            f"un descuento del {discount_percent}% sobre el precio minorista"
            if pricing_mode == "discount_percent"
            else f"un precio fijo de {unit_price:.2f}"
        )
        if bulk_action == "fill_missing":
            flash(
                f"Se completaron/reactivaron los precios de {len(products_to_apply)} productos sin un tramo activo "
                f"desde {quantity:g} en {scope_label} con {amount_label} "
                f"({created} tramos nuevos y {updated} actualizados). Los precios activos que ya existían no se modificaron.",
                "success",
            )
        else:
            flash(
                f"Se aplicó {amount_label} desde {quantity:g} unidades a {len(products_to_apply)} productos "
                f"({created} tramos nuevos y {updated} actualizados) en {scope_label}.",
                "success",
            )
        if below_cost:
            flash(
                f"Atención: {below_cost} productos quedaron con precio mayorista por debajo de su costo. Revisá la rentabilidad.",
                "warning",
            )
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))

    if bulk_mode != "single":
        flash("Seleccioná un producto, todos los productos o una categoría válida.", "danger")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))

    product = Product.query.filter_by(id=product_id, company_id=company_id, active=True).first()
    if product is None:
        flash("El producto no pertenece a tu empresa o está inactivo.", "danger")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))
    if pricing_mode == "fixed":
        if unit_price is None:
            flash("Ingresá un precio mayorista válido.", "danger")
            return redirect(url_for("wholesale_pricing.index", list_id=list_id))
        applied_price = unit_price
    else:
        if discount_percent is None:
            flash("Ingresá un porcentaje de descuento válido.", "danger")
            return redirect(url_for("wholesale_pricing.index", list_id=list_id))
        try:
            applied_price = _discounted_retail_price(product, discount_percent)
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("wholesale_pricing.index", list_id=list_id))

    if item_id:
        item = PriceListItem.query.filter_by(
            id=item_id, company_id=company_id, price_list_id=price_list.id
        ).first()
        if item is None:
            abort(404)
        conflict = PriceListItem.query.filter(
            PriceListItem.price_list_id == price_list.id,
            PriceListItem.product_id == product_id,
            PriceListItem.min_quantity == quantity,
            PriceListItem.id != item.id,
        ).first()
        if conflict:
            flash("Ya existe un tramo para ese producto y cantidad mínima.", "warning")
            return redirect(url_for("wholesale_pricing.index", list_id=list_id))
        item.product_id = product_id
        item.min_quantity = quantity
        item.unit_price = applied_price
        item.discount_percent = discount_percent if pricing_mode == "discount_percent" else None
        item.active = True
    else:
        item = PriceListItem.query.filter_by(
            company_id=company_id,
            price_list_id=price_list.id,
            product_id=product_id,
            min_quantity=quantity,
        ).first()
        if item is None:
            item = PriceListItem(
                company_id=company_id,
                price_list_id=price_list.id,
                product_id=product_id,
                min_quantity=quantity,
                unit_price=applied_price,
                discount_percent=discount_percent if pricing_mode == "discount_percent" else None,
                active=True,
            )
            db.session.add(item)
        else:
            item.unit_price = applied_price
            item.discount_percent = discount_percent if pricing_mode == "discount_percent" else None
            item.active = True
    db.session.commit()
    cost = Decimal(str(product.cost_price or 0))
    if cost > 0 and applied_price < cost:
        flash(
            f"Precio mayorista guardado, pero queda por debajo del costo ({cost:.2f}). Revisá la rentabilidad antes de vender.",
            "warning",
        )
    else:
        flash("Precio mayorista guardado.", "success")
    return redirect(url_for("wholesale_pricing.index", list_id=list_id))


def _append_wholesale_excel_row_as_text(sheet, row):
    """Keep product identifiers and names literal in wholesale XLSX files."""
    sheet.append(row)
    for cell in sheet[sheet.max_row]:
        if isinstance(cell.value, str):
            cell.data_type = "s"


@bp.get("/listas/<int:list_id>/plantilla.xlsx")
@tenant_required
@login_required
@_wholesale_plan_required
def download_template(list_id):
    """Download a full active-product catalog ready for wholesale price entry."""
    _require_admin()
    from openpyxl import Workbook
    from app import Product

    company_id = _company_id()
    price_list = PriceList.query.filter_by(id=list_id, company_id=company_id).first_or_404()
    products = (
        Product.query.filter_by(company_id=company_id, active=True)
        .order_by(Product.name.asc(), Product.id.asc())
        .all()
    )
    product_ids = {int(product.id) for product in products}
    existing_rows = (
        PriceListItem.query.filter_by(company_id=company_id, price_list_id=price_list.id)
        .order_by(PriceListItem.product_id.asc(), PriceListItem.min_quantity.asc(), PriceListItem.id.asc())
        .all()
    )
    tiers_by_product = {}
    for item in existing_rows:
        if int(item.product_id) in product_ids:
            tiers_by_product.setdefault(int(item.product_id), []).append(item)

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Precios mayoristas"
    _append_wholesale_excel_row_as_text(
        sheet, ["barcode", "product_name", "min_quantity", "unit_price", "discount_percent", "active"]
    )
    for product in products:
        tiers = tiers_by_product.get(int(product.id), [])
        if tiers:
            for tier in tiers:
                is_percentage = tier.discount_percent is not None
                _append_wholesale_excel_row_as_text(sheet, [
                    product.barcode or "",
                    product.name or "",
                    float(tier.min_quantity or 1),
                    None if is_percentage else (float(tier.unit_price) if tier.unit_price is not None else None),
                    float(tier.discount_percent) if is_percentage else None,
                    bool(tier.active),
                ])
        else:
            # Blank fixed price and discount means "do not import until a value is entered".
            _append_wholesale_excel_row_as_text(
                sheet, [product.barcode or "", product.name or "", 1, None, None, True]
            )
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for column, width in (("A", 24), ("B", 36), ("C", 18), ("D", 18), ("E", 20), ("F", 12)):
        sheet.column_dimensions[column].width = width
    buffer = BytesIO()
    workbook.save(buffer)
    workbook.close()
    buffer.seek(0)
    return send_file(
        buffer,
        as_attachment=True,
        download_name=f"plantilla_precios_mayoristas_{price_list.code}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@bp.get("/listas/<int:list_id>/exportar.xlsx")
@tenant_required
@login_required
@_wholesale_plan_required
def export_list(list_id):
    _require_admin()
    from openpyxl import Workbook
    from sqlalchemy.orm import joinedload

    company_id = _company_id()
    price_list = PriceList.query.filter_by(id=list_id, company_id=company_id).first_or_404()
    rows = (
        PriceListItem.query.options(joinedload(PriceListItem.product))
        .filter_by(company_id=company_id, price_list_id=price_list.id)
        .order_by(PriceListItem.product_id.asc(), PriceListItem.min_quantity.asc())
        .all()
    )
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Precios mayoristas"
    _append_wholesale_excel_row_as_text(
        sheet, ["barcode", "product_name", "min_quantity", "unit_price", "discount_percent", "active"]
    )
    for row in rows:
        product = row.product
        if product is None or int(product.company_id) != company_id:
            continue
        is_percentage = row.discount_percent is not None
        _append_wholesale_excel_row_as_text(sheet, [
            product.barcode or "",
            product.name or "",
            float(row.min_quantity or 1),
            None if is_percentage else float(row.unit_price or 0),
            float(row.discount_percent) if is_percentage else None,
            bool(row.active),
        ])
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for column, width in (("A", 24), ("B", 36), ("C", 18), ("D", 18), ("E", 20), ("F", 12)):
        sheet.column_dimensions[column].width = width
    buffer = BytesIO()
    workbook.save(buffer)
    workbook.close()
    buffer.seek(0)
    return send_file(
        buffer,
        as_attachment=True,
        download_name=f"precios_mayoristas_{price_list.code}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@bp.post("/listas/<int:list_id>/importar.xlsx")
@tenant_required
@login_required
@_wholesale_plan_required
def import_list(list_id):
    _require_admin()
    from openpyxl import load_workbook
    from app import Product

    company_id = _company_id()
    price_list = PriceList.query.filter_by(id=list_id, company_id=company_id).first_or_404()
    upload = request.files.get("file")
    if upload is None or not upload.filename or not upload.filename.lower().endswith(".xlsx"):
        flash("Seleccioná un archivo Excel .xlsx.", "danger")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))
    raw = upload.read(5 * 1024 * 1024 + 1)
    if len(raw) > 5 * 1024 * 1024:
        flash("El archivo no puede superar los 5 MB.", "danger")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))
    try:
        workbook = load_workbook(BytesIO(raw), read_only=True, data_only=True)
        sheet = workbook.active
        values = list(sheet.iter_rows(values_only=True))
        workbook.close()
    except Exception:
        flash("No se pudo leer el Excel. Exportá primero la plantilla de la lista.", "danger")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))
    if not values:
        flash("El archivo Excel está vacío.", "danger")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))

    def normalize_header(value):
        raw_header = unicodedata.normalize("NFKD", str(value or "").strip().lower())
        raw_header = "".join(char for char in raw_header if not unicodedata.combining(char))
        return re.sub(r"[^a-z0-9]+", "_", raw_header).strip("_")

    header = [normalize_header(value) for value in values[0]]
    aliases = {
        "barcode": {"barcode", "codigo", "sku", "ean", "product_code"},
        "min_quantity": {"min_quantity", "cantidad_minima", "desde_cantidad", "min_qty"},
        "unit_price": {"unit_price", "precio_mayorista", "precio", "price"},
        "discount_percent": {"discount_percent", "descuento_porcentaje", "porcentaje_descuento", "discount_pct", "descuento_pct"},
        "active": {"active", "activo", "habilitado"},
    }
    positions = {}
    for index, value in enumerate(header):
        for canonical, options in aliases.items():
            if value in options:
                positions[canonical] = index
    missing = {"barcode", "min_quantity"} - set(positions)
    if missing or not ({"unit_price", "discount_percent"} & set(positions)):
        flash(
            "El Excel debe incluir código/sku, cantidad mínima y al menos una columna de precio fijo o descuento porcentual.",
            "danger",
        )
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))
    if len(values) > 10001:
        flash("El archivo admite hasta 10.000 filas de precios más el encabezado.", "danger")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))

    parsed_rows = []
    seen = set()
    errors = []
    for line_number, row in enumerate(values[1:], start=2):
        if not row or not any(value not in (None, "") for value in row):
            continue
        try:
            barcode = str(row[positions["barcode"]] or "").strip()[:50]
            raw_quantity = row[positions["min_quantity"]] if positions["min_quantity"] < len(row) else None
            raw_price = row[positions["unit_price"]] if "unit_price" in positions and positions["unit_price"] < len(row) else None
            raw_percent = row[positions["discount_percent"]] if "discount_percent" in positions and positions["discount_percent"] < len(row) else None
            price_blank = raw_price is None or (isinstance(raw_price, str) and not raw_price.strip())
            percent_blank = raw_percent is None or (isinstance(raw_percent, str) and not raw_percent.strip())
            # Blank price and discount mean "skip this row"; old five-column files
            # are still supported and are interpreted as fixed prices. Check blank
            # values first so catalog rows with no barcode and no price are harmless.
            if price_blank and percent_blank:
                continue
            if not barcode:
                raise ValueError("falta código/sku")
            if not price_blank and not percent_blank:
                raise ValueError("completá precio fijo o descuento porcentual, no ambos")
            if raw_quantity is None or (isinstance(raw_quantity, str) and not raw_quantity.strip()):
                raise ValueError("falta cantidad mínima")
            quantity = Decimal(str(raw_quantity).replace(",", "."))
            unit_price = None
            discount_percent = None
            if not percent_blank:
                discount_percent = Decimal(str(raw_percent).replace(",", "."))
                if (
                    not discount_percent.is_finite()
                    or discount_percent <= 0
                    or discount_percent >= Decimal("100")
                ):
                    raise ValueError("el descuento debe ser mayor a 0% y menor a 100%")
                discount_percent = discount_percent.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            else:
                unit_price = Decimal(str(raw_price).replace(",", "."))
                if not unit_price.is_finite() or unit_price <= 0:
                    raise ValueError("el precio debe ser mayor a cero")
                unit_price = unit_price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if not quantity.is_finite() or quantity <= 0:
                raise ValueError("la cantidad mínima debe ser mayor a cero")
            quantity = quantity.quantize(Decimal("0.001"))
            key = (barcode, quantity)
            if key in seen:
                raise ValueError("fila duplicada para el mismo código y cantidad mínima")
            seen.add(key)
            raw_active = row[positions["active"]] if "active" in positions and positions["active"] < len(row) else True
            active_value = str(raw_active or "").strip().lower()
            active = True if raw_active in (None, "") else (
                raw_active is True or active_value in {"1", "true", "si", "sí", "yes", "activo", "on"}
            )
            parsed_rows.append({
                "barcode": barcode,
                "quantity": quantity,
                "unit_price": unit_price,
                "discount_percent": discount_percent,
                "active": active,
            })
        except (InvalidOperation, TypeError, ValueError, IndexError) as exc:
            errors.append(f"Fila {line_number}: {exc}")
    if errors:
        flash("No se importó ningún precio. " + " · ".join(errors[:5]), "danger")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))
    if not parsed_rows:
        flash("No se encontraron filas de precios para importar.", "warning")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))

    products = {
        product.barcode: product
        for product in Product.query.filter_by(company_id=company_id, active=True)
        .filter(Product.barcode.in_(sorted({row["barcode"] for row in parsed_rows})))
        .all()
    }
    missing_codes = sorted({row["barcode"] for row in parsed_rows} - set(products))
    if missing_codes:
        flash("No se importó ningún precio. Códigos inexistentes o inactivos: " + ", ".join(missing_codes[:8]), "danger")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))
    below_cost_count = 0
    for row in parsed_rows:
        product = products[row["barcode"]]
        try:
            applied_price = (
                row["unit_price"]
                if row["discount_percent"] is None
                else _discounted_retail_price(product, row["discount_percent"])
            )
        except ValueError as exc:
            flash(f"No se importó ningún precio. {exc}. Corregí el precio minorista y volvé a importar.", "danger")
            return redirect(url_for("wholesale_pricing.index", list_id=list_id))
        row["applied_price"] = applied_price
        cost = Decimal(str(product.cost_price or 0))
        if cost > 0 and applied_price < cost:
            below_cost_count += 1

    # Load existing tiers in one query instead of a database lookup for each Excel row.
    existing_items = PriceListItem.query.filter_by(
        company_id=company_id, price_list_id=price_list.id
    ).all()
    items_by_key = {
        (int(item.product_id), Decimal(str(item.min_quantity)).quantize(Decimal("0.001"))): item
        for item in existing_items
    }

    try:
        updated = 0
        created = 0
        for row in parsed_rows:
            product = products[row["barcode"]]
            key = (int(product.id), row["quantity"])
            item = items_by_key.get(key)
            if item is None:
                item = PriceListItem(
                    company_id=company_id,
                    price_list_id=price_list.id,
                    product_id=product.id,
                    min_quantity=row["quantity"],
                    unit_price=row["applied_price"],
                    discount_percent=row["discount_percent"],
                    active=row["active"],
                )
                db.session.add(item)
                items_by_key[key] = item
                created += 1
            else:
                item.unit_price = row["applied_price"]
                item.discount_percent = row["discount_percent"]
                item.active = row["active"]
                updated += 1
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Wholesale price-list import failed: company_id=%s list_id=%s", company_id, list_id)
        flash("No se aplicó la importación. No se guardaron cambios.", "danger")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))

    summary = f"Importación aplicada a '{price_list.name}': {created} tramos creados y {updated} actualizados. Las filas que no aparecen en el archivo se conservaron."
    if below_cost_count:
        flash(summary + f" Atención: {below_cost_count} tramo(s) quedan por debajo del costo de producto.", "warning")
    else:
        flash(summary, "success")
    return redirect(url_for("wholesale_pricing.index", list_id=list_id))


@bp.post("/listas/<int:list_id>/items/<int:item_id>/desactivar")
@tenant_required
@login_required
@_wholesale_plan_required
def deactivate_item(list_id, item_id):
    _require_admin()
    item = PriceListItem.query.filter_by(
        id=item_id, company_id=_company_id(), price_list_id=list_id
    ).first_or_404()
    item.active = False
    db.session.commit()
    flash("Tramo de precio desactivado.", "success")
    return redirect(url_for("wholesale_pricing.index", list_id=list_id))


@bp.post("/listas/<int:list_id>/eliminar")
@tenant_required
@login_required
@_wholesale_plan_required
def delete_list(list_id):
    """Delete an unused list without leaving clients with a broken assignment."""
    _require_admin()
    from app import Client

    company_id = _company_id()
    row = PriceList.query.filter_by(id=list_id, company_id=company_id).first_or_404()
    assigned_count = Client.query.filter_by(
        company_id=company_id, price_list_id=row.id
    ).count()
    if assigned_count:
        flash(
            f"No se puede eliminar '{row.name}' porque está asignada a {assigned_count} cliente(s). "
            "Reasigná esos clientes a otra lista primero; si solo querés dejar de usarla, desactivala.",
            "warning",
        )
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))

    list_name = row.name
    try:
        # ORM cascades remove this list's product tiers and general discount rules.
        db.session.delete(row)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "Wholesale price-list delete failed: company_id=%s list_id=%s",
            company_id, list_id,
        )
        flash("No se pudo eliminar la lista. No se guardaron cambios.", "danger")
        return redirect(url_for("wholesale_pricing.index", list_id=list_id))

    flash(
        f"Lista '{list_name}' eliminada junto con sus tramos y reglas. No se modificaron productos ni ventas históricas.",
        "success",
    )
    return redirect(url_for("wholesale_pricing.index"))



@bp.post("/listas/<int:list_id>/estado")
@tenant_required
@login_required
@_wholesale_plan_required
def toggle_list(list_id):
    _require_admin()
    row = PriceList.query.filter_by(id=list_id, company_id=_company_id()).first_or_404()
    row.active = not bool(row.active)
    db.session.commit()
    flash("Lista activada." if row.active else "Lista desactivada.", "success")
    return redirect(url_for("wholesale_pricing.index", list_id=list_id))
