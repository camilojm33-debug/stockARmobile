"""Portal de suscripcion para empresas (tenant) y webhook publico de Mercado Pago."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import wraps
from io import BytesIO
from math import isfinite
from pathlib import Path
import json
import os
import secrets
import string
import uuid

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, send_file, session, url_for
from flask_login import current_user, login_required
from PIL import Image
from sqlalchemy import case, func
from sqlalchemy.exc import IntegrityError
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from app import Payment, company_admin_required, csrf, tenant_required
from config.billing_config import load_billing_config
from services.billing_service import BillingService
from services.backup_service import BackupService
from services.business_billing_service import BusinessBillingService
from services.company_security_service import CompanySecurityService
from services.plan_service import PlanService
from services.plan_usage_service import PlanUsageService
from services.payment_flow import ai_subscription_payment_filter, payment_flow_label, standard_subscription_payment_filter
from services.referral_service import ReferralService
from services.subscription_service import SubscriptionService
from services.webhook_service import WebhookService
from stockarmobile.helpers.dates import parse_date_yyyy_mm_dd
from stockarmobile.helpers.numbers import safe_float
from stockarmobile.permissions import EMPLOYEE_ADMIN_ONLY

bp = Blueprint("company_billing", __name__)

_ARCA_PLAN_TABS = frozenset({
    "electronica",
    "fiscal",
    "comprobantes",
    "numeracion",
    "puntos-venta",
    "plantillas",
    "emision",
    "reportes",
})
_ARCA_PLAN_GATED_ENDPOINTS = frozenset({
    # Legacy Mi Empresa billing editor also writes fiscal identity, A/B/C
    # enablement and points-of-sale; keep it behind the same ARCA entitlement.
    "company_billing.company_settings_billing_save",
    "company_billing.company_settings_billing_pos_add",
    "company_billing.company_settings_billing_numbering_reset",
    "company_billing.business_billing_save_fiscal",
    "company_billing.business_billing_save_numbering",
    "company_billing.business_billing_reset_numbering",
    "company_billing.business_billing_pos_add",
    "company_billing.business_billing_pos_update",
    "company_billing.business_billing_pos_toggle",
    "company_billing.business_billing_save_templates",
    "company_billing.business_billing_save_emission",
    "company_billing.business_billing_save_electronic",
})


def _arca_plan_access(company):
    from services.ai_agent.usage_service import can_use_commercial_feature

    return can_use_commercial_feature(company, "arca")


def _arca_plan_denial(access):
    message = getattr(access, "reason", None) or (
        "La facturación electrónica ARCA está disponible desde el plan Negocio."
    )
    if _wants_json_response() or "/api/" in (request.path or ""):
        return jsonify({
            "success": False,
            "error": message,
            "required_plan": "business",
        }), 403
    flash(message, "warning")
    return redirect(url_for("company_billing.business_billing_hub", tab="electronica"))


@bp.before_request
def _enforce_arca_commercial_plan():
    """Gate fiscal configuration and ARCA operations without touching Mercado Pago."""
    if not current_user.is_authenticated:
        return None

    endpoint = request.endpoint or ""
    if endpoint == "company_billing.business_billing_hub":
        return None  # The view renders an upgrade panel for locked fiscal tabs.

    # Existing fiscal PDFs remain available as read-only legal records after a
    # downgrade. Configuration, status APIs and every ARCA write/issue route
    # still require the commercial entitlement.
    fiscal_pdf_read_only = (
        endpoint == "company_billing.arca_fiscal_document_pdf"
        and request.method == "GET"
    )
    gated = (
        (endpoint.startswith("company_billing.arca_fiscal_") and not fiscal_pdf_read_only)
        or endpoint in _ARCA_PLAN_GATED_ENDPOINTS
    )
    if not gated and endpoint == "company_billing.business_billing_save_documents":
        # Keep non-fiscal business document settings available; only A/B/C
        # authorization types are part of the ARCA plan entitlement.
        gated = any(
            bool(request.form.get(f"doc_{document_type}"))
            for document_type in ("factura_a", "factura_b", "factura_c")
        )
    if not gated:
        return None

    company_id = getattr(current_user, "company_id", None)
    if not company_id:
        return None  # Existing route decorators retain their normal tenant checks.

    from app import Company
    company = Company.query.filter_by(id=company_id, active=True).first()
    if company is None:
        return None

    access = _arca_plan_access(company)
    if access.allowed:
        return None
    return _arca_plan_denial(access)


ALLOWED_LOGO_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
MAX_LOGO_SIZE_BYTES = 3 * 1024 * 1024
MAX_LOGO_DIMENSION_PX = 600


def _wants_json_response() -> bool:
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


def _checkout_redirect_response(checkout_url: str, *, return_url: str | None = None):
    if _wants_json_response():
        payload = {"success": True, "redirect_url": checkout_url}
        if return_url:
            payload["return_url"] = return_url
        return jsonify(payload)
    return redirect(checkout_url)


def _checkout_error_response(message: str, target: str, *, status_code: int = 400):
    if _wants_json_response():
        return jsonify({"success": False, "error": message}), status_code
    flash(message, "danger")
    return redirect(target)


def _save_company_logo(upload, company_id):
    """Valida y guarda el logo de una empresa de forma aislada por company_id."""
    filename = (upload.filename or "").strip()
    if not filename:
        raise ValueError("Selecciona un archivo de logo para subir.")

    extension = Path(filename).suffix.lower()
    if extension not in ALLOWED_LOGO_EXTENSIONS:
        raise ValueError("Formato no permitido. Usa PNG, JPG, JPEG o WEBP.")

    upload.stream.seek(0, os.SEEK_END)
    size = upload.stream.tell()
    upload.stream.seek(0)
    if size <= 0:
        raise ValueError("El archivo está vacío.")
    if size > MAX_LOGO_SIZE_BYTES:
        raise ValueError("El logo supera el tamaño máximo de 3 MB.")

    # No confiar solo en la extension: validar que el contenido sea una imagen
    # real y volver a codificarla descarta payloads/metadatos maliciosos.
    try:
        probe = Image.open(upload.stream)
        probe.verify()
        upload.stream.seek(0)
        image = Image.open(upload.stream)
        image.load()
    except Exception as exc:
        raise ValueError("El archivo no es una imagen válida.") from exc

    has_alpha = image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info)
    image = image.convert("RGBA" if has_alpha else "RGB")
    image.thumbnail((MAX_LOGO_DIMENSION_PX, MAX_LOGO_DIMENSION_PX), Image.LANCZOS)

    # Preserve the requested PNG format so transparent and non-transparent
    # PNG uploads keep a predictable MIME type after safe re-encoding.
    if extension == ".png":
        save_format, save_extension = "PNG", ".png"
    elif extension == ".webp":
        save_format, save_extension = "WEBP", ".webp"
    else:
        save_format, save_extension = "JPEG", ".jpg"

    upload_dir = Path(current_app.static_folder) / "uploads" / "companies" / str(company_id)
    upload_dir.mkdir(parents=True, exist_ok=True)
    unique_name = f"logo_{uuid.uuid4().hex[:12]}{save_extension}"
    destination = upload_dir / unique_name
    image.save(destination, format=save_format, optimize=True)
    return f"/static/uploads/companies/{company_id}/{unique_name}"


@bp.get("/company-logo/<token>")
def company_logo_public(token):
    from app import Company

    normalized = (token or "").strip()
    if not normalized:
        return "", 404
    company = Company.query.filter_by(logo_public_token=normalized).first()
    if company is None:
        return "", 404

    payload = getattr(company, "logo_data", None)
    mime_type = (getattr(company, "logo_mime_type", None) or "").strip() or "application/octet-stream"

    if not payload:
        legacy = (getattr(company, "logo", None) or "").strip()
        prefix = f"/static/uploads/companies/{company.id}/"
        if legacy.startswith(prefix):
            relative = legacy[len("/static/"):]
            candidate = Path(current_app.static_folder or "") / relative
            try:
                if candidate.is_file():
                    payload = candidate.read_bytes()
                    mime_type = _logo_mime_type_from_path(candidate)
                else:
                    payload = None
            except OSError:
                payload = None

    if not payload:
        return "", 404

    response = send_file(BytesIO(payload), mimetype=mime_type, max_age=86400)
    response.headers["Cache-Control"] = "public, max-age=86400, immutable"
    return response


def _logo_mime_type_from_path(path):
    suffix = Path(path).suffix.lower()
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
    }.get(suffix, "application/octet-stream")


def _delete_company_logo_file(logo_path, company_id):
    if not logo_path:
        return
    # Defensa en profundidad: nunca borrar nada fuera del directorio de esta empresa.
    expected_prefix = f"/static/uploads/companies/{company_id}/"
    if not logo_path.startswith(expected_prefix):
        return
    relative = logo_path[len("/static/"):]
    absolute = Path(current_app.static_folder) / relative
    try:
        if absolute.is_file():
            absolute.unlink()
    except OSError:
        pass

EMPLOYEE_PERMISSIONS = [
    ("inventory", "Inventario"),
    ("sales", "Ventas"),
    ("sales_apply_discounts", "Aplicar descuentos manuales en ventas"),
    ("crm", "CRM comercial"),
    ("quotes_view", "Ver presupuestos"),
    ("quotes_create", "Crear presupuestos"),
    ("quotes_edit", "Editar presupuestos"),
    ("quotes_delete", "Eliminar presupuestos"),
    ("quotes_duplicate", "Duplicar presupuestos"),
    ("quotes_share_whatsapp", "Compartir presupuestos por WhatsApp"),
    ("quotes_email", "Enviar presupuestos por email"),
    ("quotes_convert", "Convertir presupuestos"),
    ("quotes_print", "Imprimir presupuestos"),
    ("quotes_download_pdf", "Descargar PDF de presupuestos"),
    ("quotes_view_other_sellers", "Ver presupuestos de otros vendedores"),
    ("quotes_modify_prices", "Modificar precios en presupuestos"),
    ("quotes_apply_discounts", "Aplicar descuentos en presupuestos"),
    ("quotes_anulate", "Anular presupuestos"),
    ("clients", "Clientes"),
    ("reports", "Reportes"),
    ("cash", "Caja"),
    ("economic_stats", "Puede visualizar estadísticas económicas"),
    ("ai_access", "Agentes IA"),
    ("billing", "Facturación del negocio"),
    ("arca_pos", "Facturación ARCA desde POS (emitir/consultar A, B y C)"),
]

BILLING_DOCUMENT_TYPES = [
    ("factura_a", "Factura A"),
    ("factura_b", "Factura B"),
    ("factura_c", "Factura C"),
    ("nota_credito", "Nota de Credito"),
    ("nota_debito", "Nota de Debito"),
    ("remito", "Remito"),
    ("presupuesto", "Presupuesto"),
    ("recibo", "Recibo"),
]


def _normalize_pos_number(raw_value):
    digits = "".join(ch for ch in str(raw_value or "") if ch.isdigit())
    if not digits:
        return "00001"
    return digits[-5:].zfill(5)


def _default_billing_config(company):
    enabled_docs = {key: key in {"factura_b", "factura_c", "presupuesto", "recibo"} for key, _ in BILLING_DOCUMENT_TYPES}
    return {
        "fiscal": {
            "tax_id": (getattr(company, "tax_id", None) or "").strip(),
            "legal_name": (getattr(company, "legal_name", None) or getattr(company, "name", None) or "").strip(),
            "iva_condition": "Consumidor Final",
            "iva_condition_id": None,
            "activity_start": "",
            "tax_profile": "Monotributo",
            "gross_income": "",
            "jurisdiction": "",
        },
        "documents_enabled": enabled_docs,
        "points_of_sale": [
            {
                "number": "00001",
                "description": "Casa central",
                "branch": "Casa central",
                "active": True,
            }
        ],
        "active_pos": "00001",
        "numbering": {
            "factura_a": "00001-00000001",
            "factura_b": "00001-00000001",
            "factura_c": "00001-00000001",
            "nota_credito": "00001-00000001",
            "nota_debito": "00001-00000001",
            "remito": "00001-00000001",
            "presupuesto": "00001-00000001",
            "recibo": "00001-00000001",
        },
        "print_template": {
            "logo": (getattr(company, "logo", None) or "").strip(),
            "footer": "Gracias por su compra.",
            "commercial_terms": "Pago contado.",
            "observations": "",
            "show_qr": True,
            "show_barcode": False,
            "format_a4": True,
            "format_ticket_58": False,
            "format_ticket_80": True,
        },
        "electronic": {
            "status": "coming_soon",
            "connected": False,
            "certificate": "",
            "certificate_expires_at": "",
            "environment": "homologacion",
        },
    }


def _load_company_billing_config(company, company_preferences):
    defaults = _default_billing_config(company)
    stored = company_preferences.get("billing_business") if isinstance(company_preferences, dict) else None
    if not isinstance(stored, dict):
        stored = {}

    fiscal = defaults["fiscal"].copy()
    fiscal.update(stored.get("fiscal") or {})

    docs = defaults["documents_enabled"].copy()
    docs.update(stored.get("documents_enabled") or {})
    docs = {key: bool(docs.get(key)) for key, _ in BILLING_DOCUMENT_TYPES}

    points_raw = stored.get("points_of_sale")
    points_of_sale = []
    if isinstance(points_raw, list):
        for row in points_raw:
            if not isinstance(row, dict):
                continue
            number = _normalize_pos_number(row.get("number"))
            description = (str(row.get("description") or "").strip() or f"Punto de venta {number}")[:80]
            points_of_sale.append({
                "number": number,
                "description": description,
                "branch": (str(row.get("branch") or "Casa central").strip() or "Casa central")[:80],
                "active": bool(row.get("active", True)),
            })
    if not points_of_sale:
        points_of_sale = defaults["points_of_sale"]

    active_pos = _normalize_pos_number(stored.get("active_pos") or points_of_sale[0].get("number"))
    if not any(item.get("number") == active_pos for item in points_of_sale):
        active_pos = points_of_sale[0].get("number")

    numbering = defaults["numbering"].copy()
    numbering.update(stored.get("numbering") or {})
    for key, _ in BILLING_DOCUMENT_TYPES:
        current = str(numbering.get(key) or "").strip()
        numbering[key] = current if current else f"{active_pos}-00000001"

    print_template = defaults["print_template"].copy()
    print_template.update(stored.get("print_template") or {})
    print_template["show_qr"] = bool(print_template.get("show_qr"))
    print_template["show_barcode"] = bool(print_template.get("show_barcode"))
    print_template["format_a4"] = bool(print_template.get("format_a4", True))
    print_template["format_ticket_58"] = bool(print_template.get("format_ticket_58"))
    print_template["format_ticket_80"] = bool(print_template.get("format_ticket_80", True))

    electronic = defaults["electronic"].copy()
    electronic.update(stored.get("electronic") or {})
    # Old free-text certificate/CAE fields are deliberately hidden. All ARCA
    # secrets now live in the encrypted fiscal credential vault only.
    for legacy_field in ("certificate", "certificate_pem", "private_key", "private_key_pem", "cae", "caea"):
        electronic.pop(legacy_field, None)
    electronic["connected"] = False
    electronic["status"] = "managed_by_fiscal_gateway"
    electronic["environment"] = str(electronic.get("environment") or "homologacion")

    return {
        "fiscal": fiscal,
        "documents_enabled": docs,
        "points_of_sale": points_of_sale,
        "active_pos": active_pos,
        "numbering": numbering,
        "print_template": print_template,
        "electronic": electronic,
    }


def _business_billing_status(config):
    fiscal = config.get("fiscal") or {}
    required_fields = [
        (fiscal.get("tax_id") or "").strip(),
        (fiscal.get("legal_name") or "").strip(),
        (fiscal.get("iva_condition") or "").strip(),
    ]
    filled = sum(1 for item in required_fields if item)
    if filled == len(required_fields):
        return {"label": "Configurada", "class": "text-bg-success"}
    if filled == 0:
        return {"label": "Requiere configuración", "class": "text-bg-danger"}
    return {"label": "Pendiente", "class": "text-bg-warning"}


def _format_document_type_label(raw_value):
    normalized = (raw_value or "").strip().lower()
    mapping = {key: label for key, label in BILLING_DOCUMENT_TYPES}
    if normalized in mapping:
        return mapping[normalized]
    if normalized.startswith("factura"):
        suffix = normalized.replace("factura", "").replace("_", " ").strip().upper()
        return f"Factura {suffix}" if suffix else "Factura"
    return normalized.replace("_", " ").title() or "Comprobante"


def _sale_business_status_badge(sale):
    if bool(getattr(sale, "comprobante_emitido", False)):
        return {"label": "Emitido", "class": "text-bg-success"}
    status = (getattr(sale, "status", "") or "").strip().lower()
    if status in {"anulada", "cancelada", "rechazada"}:
        return {"label": "Anulado", "class": "text-bg-danger"}
    if status in {"borrador", "pendiente"}:
        return {"label": "Pendiente", "class": "text-bg-warning"}
    return {"label": "En proceso", "class": "text-bg-primary"}


def company_member_required(func):
    @wraps(func)
    @login_required
    def decorated(*args, **kwargs):
        if getattr(current_user, "role", None) not in {"admin", "user"}:
            abort(403)
        if getattr(current_user, "company_id", None) is None:
            abort(403)
        return func(*args, **kwargs)

    return decorated


def _can_view_business_billing(user):
    role = (getattr(user, "role", None) or "").strip().lower()
    if role == "admin":
        return True
    if role != "user":
        return False
    user_permissions = set(_user_permissions(user))
    return "billing" in user_permissions


def business_billing_view_required(func):
    @wraps(func)
    @tenant_required
    def decorated(*args, **kwargs):
        if not _can_view_business_billing(current_user):
            abort(403)
        return func(*args, **kwargs)

    return decorated


def business_billing_admin_required(func):
    @wraps(func)
    @tenant_required
    def decorated(*args, **kwargs):
        if (getattr(current_user, "role", None) or "").strip().lower() != "admin":
            abort(403)
        return func(*args, **kwargs)

    return decorated


def business_billing_arca_pos_required(func):
    """Allow admins and explicitly authorized employees to issue/query A/B/C from POS.

    This does not grant access to fiscal setup, certificates, connection settings,
    point-of-sale administration, or subscription/payment management.
    """
    @wraps(func)
    @tenant_required
    def decorated(*args, **kwargs):
        role = (getattr(current_user, "role", None) or "").strip().lower()
        if role in {"admin", "superadmin"} or (role == "user" and "arca_pos" in _user_permissions(current_user)):
            return func(*args, **kwargs)
        abort(403)

    return decorated


def _scope_arca_pos_sale_query(query, sale_model):
    """Match POS employee sale visibility: own seller plus the selected branch."""
    if (getattr(current_user, "role", None) or "").strip().lower() == "user":
        query = query.filter(sale_model.seller_id == current_user.id)
        from stockarmobile.branch_context import get_active_branch_id

        active_branch_id = get_active_branch_id()
        if active_branch_id is not None:
            query = query.filter(sale_model.branch_id == active_branch_id)
    return query


def _parse_date(value):
    return parse_date_yyyy_mm_dd(value)


def _to_float(value, default=0.0):
    return safe_float(value, default)


def _pin_session_key(company_id):
    return f"company_pin_verified_{company_id}"


def _pin_reveal_session_key(company_id):
    return f"company_pin_reveal_{company_id}"


def _is_pin_verified(company_id):
    from flask import session

    value = session.get(_pin_session_key(company_id))
    if not value:
        return False

    # Legacy sessions stored a boolean. Force re-validation for safer behavior.
    if isinstance(value, bool):
        session.pop(_pin_session_key(company_id), None)
        return False

    ttl_minutes = int(current_app.config.get("COMPANY_PIN_SESSION_TTL_MINUTES", 30) or 30)
    expires_at = float(value) + (ttl_minutes * 60)
    if datetime.now(timezone.utc).timestamp() > expires_at:
        session.pop(_pin_session_key(company_id), None)
        return False
    return True


def _mark_pin_verified(company_id, verified=True):
    from flask import session

    key = _pin_session_key(company_id)
    if verified:
        session[key] = datetime.now(timezone.utc).timestamp()
    else:
        session.pop(key, None)


def _complete_pending_branch_user_assignment(company):
    """Apply a validated, one-time branch employee assignment after PIN verification."""
    from flask import session
    from app import db, record_audit
    from branches import (
        PENDING_BRANCH_USER_ASSIGNMENT_SESSION_KEY,
        PENDING_BRANCH_USER_ASSIGNMENT_TTL_SECONDS,
        _apply_branch_user_access,
    )

    pending = session.get(PENDING_BRANCH_USER_ASSIGNMENT_SESSION_KEY)
    if not isinstance(pending, dict):
        return False

    # A pending operation is tied to the administrator and tenant that submitted
    # it. Never replay it in another user's session.
    try:
        pending_company_id = int(pending.get("company_id") or 0)
        pending_owner_id = int(pending.get("owner_user_id") or 0)
    except (TypeError, ValueError):
        pending_company_id = 0
        pending_owner_id = 0
    if (
        pending_company_id != int(company.id)
        or pending_owner_id != int(getattr(current_user, "id", 0) or 0)
        or (getattr(current_user, "role", None) or "").lower() != "admin"
    ):
        session.pop(PENDING_BRANCH_USER_ASSIGNMENT_SESSION_KEY, None)
        session.modified = True
        return False

    try:
        created_at = float(pending.get("created_at") or 0)
        branch_id = int(pending.get("branch_id") or 0)
        raw_user_ids = pending.get("user_ids")
        if not isinstance(raw_user_ids, list):
            raise ValueError("La selección pendiente no tiene un formato válido.")
        user_ids = {int(value) for value in raw_user_ids}
        if any(value <= 0 for value in user_ids):
            raise ValueError("La selección pendiente contiene empleados inválidos.")
    except (TypeError, ValueError):
        session.pop(PENDING_BRANCH_USER_ASSIGNMENT_SESSION_KEY, None)
        session.modified = True
        flash("La asignación pendiente no era válida. Volvé a seleccionar el personal.", "warning")
        return False

    if created_at <= 0 or datetime.now(timezone.utc).timestamp() - created_at > PENDING_BRANCH_USER_ASSIGNMENT_TTL_SECONDS:
        session.pop(PENDING_BRANCH_USER_ASSIGNMENT_SESSION_KEY, None)
        session.modified = True
        flash("La selección de personal venció. Volvé a elegir los empleados y guardá los accesos.", "warning")
        return False

    from services.ai_agent.usage_service import can_use_commercial_feature
    feature_access = can_use_commercial_feature(company, "multi_branch")
    if not feature_access.allowed:
        session.pop(PENDING_BRANCH_USER_ASSIGNMENT_SESSION_KEY, None)
        session.modified = True
        flash(feature_access.reason or "La asignación de personal requiere el plan Premium.", "warning")
        return False

    try:
        branch, users = _apply_branch_user_access(company.id, branch_id, user_ids)
        record_audit(
            action="branch_user_access_update",
            entity="branch",
            entity_id=branch.id,
            company_id=company.id,
            detail=(
                f"Accesos de sucursal actualizados luego de validar PIN: "
                f"{len(users)} empleado(s) habilitado(s)."
            ),
        )
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        session.pop(PENDING_BRANCH_USER_ASSIGNMENT_SESSION_KEY, None)
        session.modified = True
        flash(str(exc), "warning")
        return False
    except Exception:
        db.session.rollback()
        session.pop(PENDING_BRANCH_USER_ASSIGNMENT_SESSION_KEY, None)
        session.modified = True
        current_app.logger.exception(
            "Pending branch employee assignment failed company_id=%s branch_id=%s",
            company.id,
            branch_id,
        )
        flash("No se pudieron guardar los accesos. Volvé a seleccionar el personal e intentá nuevamente.", "danger")
        return False

    session.pop(PENDING_BRANCH_USER_ASSIGNMENT_SESSION_KEY, None)
    session.modified = True
    flash(
        f"PIN correcto. Accesos de {branch.name} guardados: {len(users)} empleado(s) habilitado(s).",
        "success",
    )
    return True


def _load_company(company_id):
    from app import Company

    return Company.query.filter_by(id=company_id).first_or_404()


def _normalize_company_role(raw_role):
    role = (raw_role or "user").strip().lower()
    return role if role in {"admin", "user"} else "user"



def _load_company_membership_user(user_id, company_id):
    from app import CompanyMembership, User
    from stockarmobile.company_memberships import apply_membership_context, ensure_primary_membership, get_membership

    user = User.query.filter_by(id=user_id).first_or_404()
    membership = get_membership(user.id, company_id)
    if membership is None:
        membership = ensure_primary_membership(user, company_id)
    if membership is None or membership.status == "invited":
        abort(404)
    apply_membership_context(user, membership)
    return user, membership


def _temporary_password(length=10):
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _user_permissions(user):
    raw = (getattr(user, "permissions_json", None) or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        data = []
    permissions = [str(item).strip() for item in data if str(item).strip()]
    if getattr(user, "role", None) in {"admin", "superadmin"} and "economic_stats" not in permissions:
        permissions.append("economic_stats")
    return sorted(set(permissions))


def _set_user_permissions(user, permission_keys):
    valid_keys = {key for key, _label in EMPLOYEE_PERMISSIONS}
    cleaned = sorted({key for key in permission_keys if key in valid_keys})
    if getattr(user, "role", None) in {"admin", "superadmin"} and "economic_stats" not in cleaned:
        cleaned.append("economic_stats")
        cleaned.sort()
    user.permissions_json = json.dumps(cleaned)


def _json_company_dict(value):
    raw = (value or "").strip()
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _company_schedules_payload(company):
    payload = _json_company_dict(company.schedules_json)
    if not isinstance(payload.get("weekly"), dict):
        payload["weekly"] = {}
    assignments = payload.get("employee_assignments")
    if not isinstance(assignments, list):
        assignments = []
    cleaned = []
    for row in assignments:
        if not isinstance(row, dict):
            continue
        assignment_id = str(row.get("id") or "").strip()
        user_id = int(row.get("user_id") or 0)
        day = str(row.get("day") or "").strip().lower()
        start = str(row.get("start") or "").strip()[:5]
        end = str(row.get("end") or "").strip()[:5]
        if not assignment_id or user_id <= 0 or not day or not start or not end:
            continue
        cleaned.append({
            "id": assignment_id,
            "user_id": user_id,
            "day": day,
            "start": start,
            "end": end,
        })
    payload["employee_assignments"] = cleaned
    return payload


def _mercadopago_connection_summary(company):
    from services.mercadopago_oauth_service import MercadoPagoOAuthService

    return MercadoPagoOAuthService().summarize_connection(getattr(company, "mercadopago_connection", None))


def _pdf_from_lines(title, lines, filename):
    buffer = BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=letter)
    width, height = letter
    y = height - 52
    pdf.setTitle(title)
    pdf.setFont("Helvetica-Bold", 14)
    pdf.drawString(42, y, title)
    y -= 26
    pdf.setFont("Helvetica", 10)
    for line in lines:
        if y < 52:
            pdf.showPage()
            y = height - 52
            pdf.setFont("Helvetica", 10)
        pdf.drawString(42, y, str(line)[:180])
        y -= 14
    pdf.save()
    buffer.seek(0)
    return send_file(buffer, mimetype="application/pdf", as_attachment=True, download_name=filename)


def _plan_limit_context(company_id):
    usage_snapshot = PlanUsageService.usage_snapshot(company_id)
    users_metric = next(
        (item for item in usage_snapshot["metrics"] if item.key == PlanUsageService.RESOURCE_USERS),
        None,
    )
    return usage_snapshot, users_metric


def _format_size(size_bytes):
    value = float(size_bytes or 0)
    units = ["B", "KB", "MB", "GB"]
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} GB"


def _subscription_expiration(subscription, company):
    if subscription is None:
        return getattr(company, "trial_ends_at", None)
    return (
        subscription.next_billing_date
        or subscription.ends_at
        or subscription.trial_end
        or getattr(company, "trial_ends_at", None)
    )


def _pin_metadata(company):
    from app import AuditLog

    creation_log = (
        AuditLog.query.filter(
            AuditLog.company_id == company.id,
            AuditLog.action.in_(["company_pin_assigned", "company_pin_regenerated"]),
        )
        .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
        .first()
    )
    last_use_log = (
        AuditLog.query.filter_by(company_id=company.id, action="company_settings_pin_ok")
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .first()
    )
    created_at = getattr(creation_log, "created_at", None) or getattr(company, "business_pin_updated_at", None)
    last_used_at = getattr(last_use_log, "created_at", None)
    return created_at, last_used_at


def _user_access_map(company_id, user_ids):
    from app import AuditLog

    if not user_ids:
        return {}

    access_logs = (
        AuditLog.query.filter(
            AuditLog.company_id == company_id,
            AuditLog.action == "login_success",
            AuditLog.user_id.in_(user_ids),
        )
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .all()
    )
    result = {}
    for row in access_logs:
        if row.user_id not in result:
            result[row.user_id] = row.created_at
    return result


def _cash_summary(cash_rows):
    total_sold = sum(row["total_sold"] for row in cash_rows)
    total_sales = sum(row["sales_count"] for row in cash_rows)
    average_ticket = (total_sold / total_sales) if total_sales else 0.0
    return {
        "total_sold": total_sold,
        "total_sales": total_sales,
        "average_ticket": average_ticket,
    }


def _days_remaining(target_date):
    if target_date is None:
        return None
    delta = target_date - datetime.now(timezone.utc).replace(tzinfo=None)
    if delta.total_seconds() <= 0:
        return int(delta.days)
    return int((delta.total_seconds() + 86399) // 86400)


def _plan_features_label(plan):
    if plan is None:
        return []
    raw = (getattr(plan, "features_json", None) or "").strip().lower()
    if not raw:
        return []
    if raw == "all":
        return ["Inventario", "Ventas", "Clientes", "Compras", "Caja", "Reportes", "Excel", "Kardex", "QR", "Etiquetas", "Controlador global de precios", "Precios mayoristas"]
    mapping = {
        "inventario": "Inventario",
        "ventas": "Ventas",
        "clientes": "Clientes",
        "compras": "Compras",
        "caja": "Caja",
        "reportes": "Reportes",
        "reportes_basicos": "Reportes básicos",
        "excel": "Excel",
        "kardex": "Kardex",
        "qr": "QR",
        "etiquetas": "Etiquetas",
        "pricing_controller": "Controlador global de precios",
        "promotions": "Promociones comerciales",
        "wholesale_pricing": "Precios mayoristas",
    }
    return [mapping.get(item.strip(), item.strip().title()) for item in raw.split(",") if item.strip()]


def _subscription_state_badge(status, days_remaining):
    status = (status or "trial").lower()
    label_map = {
        "trial": "Prueba gratuita",
        "trial_expired": "Prueba vencida",
        "pending": "Pendiente",
        "authorized": "Pendiente",
        "in_process": "Pendiente",
        "active": "Activa",
        "approved": "Activa",
        "cancelled": "Cancelada",
        "expired": "Vencida",
        "suspended": "Suspendida",
        "rejected": "Rechazada",
    }
    if status in {"cancelled", "expired", "suspended", "rejected"}:
        return {"label": label_map.get(status, status.title()), "class": "text-bg-danger", "indicator": "danger", "text": "Vencida"}
    if status == "trial_expired":
        return {"label": "Prueba vencida", "class": "text-bg-danger", "indicator": "danger", "text": "Vencida"}
    if status == "trial":
        if days_remaining is not None and days_remaining <= 1:
            return {"label": "Prueba gratuita", "class": "text-bg-danger", "indicator": "danger", "text": "Vence hoy"}
        if days_remaining is not None and days_remaining <= 3:
            return {"label": "Prueba gratuita", "class": "text-bg-warning", "indicator": "warning", "text": "Quedan pocos días"}
        if days_remaining is not None and days_remaining <= 7:
            return {"label": "Prueba gratuita", "class": "text-bg-warning", "indicator": "warning", "text": "Próxima a vencer"}
        return {"label": "Prueba gratuita", "class": "text-bg-success", "indicator": "success", "text": "Activa"}
    if days_remaining is None:
        return {"label": label_map.get(status, status.title()), "class": "text-bg-info", "indicator": "success", "text": "Activa"}
    if days_remaining <= 0:
        return {"label": label_map.get(status, status.title()), "class": "text-bg-danger", "indicator": "danger", "text": "Vencida"}
    if days_remaining <= 3:
        return {"label": label_map.get(status, status.title()), "class": "text-bg-danger", "indicator": "warning", "text": "Quedan pocos días"}
    if days_remaining <= 15:
        return {"label": label_map.get(status, status.title()), "class": "text-bg-warning", "indicator": "warning", "text": "Próxima a vencer"}
    return {"label": label_map.get(status, status.title()), "class": "text-bg-success", "indicator": "success", "text": "Activa"}


def _persisted_checkout_preview(company, *, subscription_id=None, preference_id=None):
    """Resolve a tenant-owned checkout from durable billing history after refresh."""
    from app import Payment, PaymentHistory, Subscription

    query = PaymentHistory.query.filter_by(
        company_id=company.id,
        event="checkout_preference_created",
    )
    if subscription_id is not None:
        subscription = Subscription.query.filter_by(
            id=int(subscription_id),
            company_id=company.id,
        ).first()
        if subscription is None:
            return None
        query = query.filter(PaymentHistory.subscription_id == subscription.id)
    if preference_id:
        query = query.filter(PaymentHistory.event_id == str(preference_id))

    event = query.order_by(PaymentHistory.id.desc()).first()
    if event is None or event.subscription_id is None:
        return None
    subscription = Subscription.query.filter_by(
        id=event.subscription_id,
        company_id=company.id,
    ).first()
    if subscription is None or subscription.plan is None:
        return None
    if SubscriptionService._metadata_dict(subscription).get("checkout_cancelled"):
        return None
    try:
        preference = json.loads(event.payload_json or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(preference, dict):
        return None

    resolved_preference_id = str(event.event_id or preference.get("id") or "").strip()
    checkout_url = str(preference.get("init_point") or preference.get("sandbox_init_point") or "").strip()
    if not resolved_preference_id or not checkout_url:
        return None
    payment = Payment.query.filter_by(
        company_id=company.id,
        subscription_id=subscription.id,
        preference_id=resolved_preference_id,
    ).order_by(Payment.id.desc()).first()
    payment_status = str(getattr(payment, "status", "pending") or "pending").strip().lower()
    if payment_status == "approved":
        state = "paid"
    elif payment_status in {"rejected", "cancelled", "canceled", "expired", "refunded", "charged_back"}:
        state = "failed"
    else:
        state = "pending"

    preview = BillingService.checkout_preview_payload(
        preference=preference,
        plan=subscription.plan,
        company=company,
    )
    preview.update({
        "kind": "commercial_subscription",
        "status": state,
        "subscription_id": subscription.id,
        "preference_id": resolved_preference_id,
        "payment_id": payment.id if payment else None,
        "payment_status": payment_status,
        "created_at": event.created_at,
    })
    if state != "pending":
        preview["checkout_url"] = ""
        preview["qr_data_uri"] = ""
    return preview


def _session_standard_qr_preview(company, *, subscription_id=None, preference_id=None):
    """Recover the exact QR checkout for this tenant if its history lookup misses.

    This is a short-lived redirect fallback only; it never creates a payment and
    never replaces a successfully resolved, persisted checkout.
    """
    from app import Payment, Subscription

    remembered = session.get("standard_qr_checkout_preview")
    if not isinstance(remembered, dict):
        return None

    try:
        remembered_company_id = int(remembered.get("company_id") or 0)
        remembered_subscription_id = int(remembered.get("subscription_id") or 0)
    except (TypeError, ValueError):
        return None

    remembered_preference_id = str(remembered.get("preference_id") or "").strip()
    checkout_url = str(remembered.get("checkout_url") or "").strip()
    if (
        remembered_company_id != int(company.id)
        or not remembered_subscription_id
        or (subscription_id is not None and remembered_subscription_id != int(subscription_id))
        or (preference_id and remembered_preference_id != str(preference_id))
        or not remembered_preference_id
        or not checkout_url
    ):
        return None

    subscription = Subscription.query.filter_by(
        id=remembered_subscription_id,
        company_id=company.id,
    ).first()
    if subscription is None or subscription.plan is None:
        return None
    metadata = SubscriptionService._metadata_dict(subscription)
    checkout_method = str(metadata.get("checkout_method") or "").strip().lower()
    # This signed session entry is created only by a standard QR checkout route.
    # Older/partially persisted records may lack checkout_method; reject only an
    # explicit different method so that the valid QR isn't lost after redirect.
    if checkout_method and checkout_method != "qr":
        return None
    try:
        plan_amount = float(getattr(subscription.plan, "price", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        plan_amount = 0.0
    if str(getattr(subscription.plan, "code", "") or "").strip().lower() == "trial" or plan_amount <= 0:
        return None

    payment = Payment.query.filter_by(
        company_id=company.id,
        subscription_id=subscription.id,
        preference_id=remembered_preference_id,
    ).order_by(Payment.id.desc()).first()
    if payment is not None and str(payment.status or "").strip().lower() not in {"pending", "in_process", "authorized"}:
        return None

    preview = BillingService.checkout_preview_payload(
        preference={"id": remembered_preference_id, "init_point": checkout_url},
        plan=subscription.plan,
        company=company,
    )
    preview.update({
        "kind": "commercial_subscription",
        "status": "pending",
        "subscription_id": subscription.id,
        "preference_id": remembered_preference_id,
        "payment_id": payment.id if payment else None,
        "payment_status": str(payment.status or "pending").strip().lower() if payment else "pending",
    })
    return preview


def _remember_standard_qr_checkout(company, subscription, preference):
    """Keep enough tenant-scoped data to render the QR after the POST/redirect/GET."""
    checkout_url = str(
        preference.get("init_point") or preference.get("sandbox_init_point") or ""
    ).strip()
    preference_id = str(preference.get("id") or "").strip()
    if not checkout_url or not preference_id or subscription is None:
        return
    session["standard_qr_checkout_preview"] = {
        "company_id": int(company.id),
        "subscription_id": int(subscription.id),
        "preference_id": preference_id,
        "checkout_url": checkout_url,
    }


def _session_standard_auto_preview(company, *, subscription_id=None):
    """Recover a pending recurring checkout so it can be opened separately or cancelled."""
    from app import Subscription

    remembered = session.get("standard_auto_checkout_preview")
    if not isinstance(remembered, dict):
        return None
    try:
        remembered_company_id = int(remembered.get("company_id") or 0)
        remembered_subscription_id = int(remembered.get("subscription_id") or 0)
    except (TypeError, ValueError):
        return None
    remembered_preapproval_id = str(remembered.get("preapproval_id") or "").strip()
    checkout_url = str(remembered.get("checkout_url") or "").strip()
    if (
        remembered_company_id != int(company.id)
        or not remembered_subscription_id
        or (subscription_id is not None and remembered_subscription_id != int(subscription_id))
        or not remembered_preapproval_id
    ):
        return None

    subscription = Subscription.query.filter_by(
        id=remembered_subscription_id,
        company_id=company.id,
    ).first()
    if subscription is None or subscription.plan is None:
        return None
    metadata = SubscriptionService._metadata_dict(subscription)
    actual_preapproval_id = str(metadata.get("mercadopago_preapproval_id") or "").strip()
    checkout_method = str(metadata.get("checkout_method") or "").strip().lower()
    mp_status = str(metadata.get("mercadopago_status") or "").strip().lower()
    if (
        metadata.get("checkout_cancelled")
        or actual_preapproval_id != remembered_preapproval_id
        or checkout_method != "automatic"
    ):
        session.pop("standard_auto_checkout_preview", None)
        return None

    if mp_status == "authorized":
        state = "paid"
        checkout_url = ""
    elif mp_status in {"cancelled", "canceled", "expired", "rejected"}:
        session.pop("standard_auto_checkout_preview", None)
        return None
    elif mp_status in {"pending", "in_process", "paused", ""} and checkout_url:
        state = "pending"
    else:
        return None

    return {
        "kind": "standard_subscription",
        "company_id": company.id,
        "subscription_id": subscription.id,
        "preapproval_id": remembered_preapproval_id,
        "plan_name": subscription.plan.name or "Plan StockArMobile",
        "amount": float(subscription.plan.price or 0),
        "currency": str(subscription.plan.currency or "ARS"),
        "status": state,
        "checkout_url": checkout_url,
        "qr_data_uri": "",
    }



def _persisted_standard_auto_preview(company, *, subscription_id=None):
    """Recover a tenant's outstanding standard monthly checkout from persisted state.

    The browser session is a convenience, not the source of truth: the portal
    can recover the exact pending preapproval after a refresh, a lost session,
    or a return from Mercado Pago in a different browser tab.
    """
    from app import Subscription, db
    from services.mercadopago_service import MercadoPagoService
    from services.mercadopago_subscription_service import MercadoPagoSubscriptionService

    allowed_local_states = {
        str(SubscriptionService.STATE_PENDING_PAYMENT).strip().lower(),
        str(SubscriptionService.STATE_ACTIVE).strip().lower(),
        str(getattr(SubscriptionService, "STATE_SCHEDULED", "scheduled")).strip().lower(),
    }
    query = Subscription.query.filter_by(company_id=company.id)
    if subscription_id is not None:
        query = query.filter_by(id=int(subscription_id))
    rows = query.order_by(Subscription.id.desc()).all()

    for subscription in rows:
        if str(subscription.status or "").strip().lower() not in allowed_local_states:
            continue
        if subscription.plan is None:
            continue
        metadata = SubscriptionService._metadata_dict(subscription)
        preapproval_id = str(metadata.get("mercadopago_preapproval_id") or "").strip()
        method = str(metadata.get("checkout_method") or "").strip().lower()
        local_mp_status = str(metadata.get("mercadopago_status") or "").strip().lower()
        if (
            not preapproval_id
            or method != "automatic"
            or metadata.get("checkout_cancelled")
        ):
            continue

        # Avoid an unnecessary external request for a known operational contract
        # on ordinary portal loads. Explicit return URLs still reconcile it.
        explicitly_requested = subscription_id is not None
        if not explicitly_requested and local_mp_status not in {"pending", "in_process", ""}:
            continue

        try:
            remote = MercadoPagoService().get_preapproval(preapproval_id)
        except Exception:
            current_app.logger.exception(
                "No se pudo recuperar el checkout mensual estándar company_id=%s subscription_id=%s",
                company.id,
                subscription.id,
            )
            continue

        remote_id = str(remote.get("id") or "").strip()
        remote_status = str(remote.get("status") or "").strip().lower()
        external_reference = str(remote.get("external_reference") or "").strip()
        ref_parts = WebhookService._external_reference_parts(external_reference)
        if (
            remote_id != preapproval_id
            or ref_parts.get("flow") != MercadoPagoSubscriptionService.FLOW
            or str(ref_parts.get("company_id") or "") != str(company.id)
            or str(ref_parts.get("subscription_id") or "") != str(subscription.id)
        ):
            current_app.logger.warning(
                "Se omitió un checkout mensual estándar cuya autorización no pudo verificarse company_id=%s subscription_id=%s",
                company.id,
                subscription.id,
            )
            continue

        # Reconcile only after tenant, subscription and preapproval IDs all match.
        if remote_status in {"authorized", "pending", "in_process", "cancelled", "canceled", "expired", "rejected"}:
            try:
                MercadoPagoSubscriptionService.sync_preapproval(
                    db_session=db.session,
                    preapproval=remote,
                )
                db.session.commit()
            except Exception:
                db.session.rollback()
                current_app.logger.exception(
                    "No se pudo sincronizar el checkout mensual estándar company_id=%s subscription_id=%s",
                    company.id,
                    subscription.id,
                )
                continue

        if remote_status == "authorized":
            # Authorization has completed. The access state is reconciled, and no
            # cancellable checkout card is needed anymore.
            return {
                "kind": "standard_subscription",
                "company_id": company.id,
                "subscription_id": subscription.id,
                "preapproval_id": preapproval_id,
                "plan_name": subscription.plan.name or "Plan StockArMobile",
                "amount": float(subscription.plan.price or 0),
                "currency": str(subscription.plan.currency or "ARS"),
                "status": "paid",
                "checkout_url": "",
                "qr_data_uri": "",
            }

        if remote_status in {"cancelled", "canceled", "expired", "rejected"}:
            session_preview = session.get("standard_auto_checkout_preview")
            if isinstance(session_preview, dict) and int(session_preview.get("subscription_id") or 0) == int(subscription.id):
                session.pop("standard_auto_checkout_preview", None)
            continue

        if remote_status not in {"pending", "in_process", "paused"}:
            continue
        if remote_status == "paused" and str(subscription.status or "").strip().lower() != str(SubscriptionService.STATE_PENDING_PAYMENT).strip().lower():
            # A paused, already-active contract is an administrative subscription
            # state, not an unfinished checkout to put back in front of the payer.
            continue

        checkout_url = str(remote.get("init_point") or "").strip()
        if not checkout_url:
            from urllib.parse import urlencode
            checkout_url = (
                "https://www.mercadopago.com.ar/subscriptions/checkout?"
                + urlencode({"preapproval_id": preapproval_id})
            )
        from urllib.parse import urlparse
        parsed_checkout = urlparse(checkout_url)
        allowed_checkout_hosts = {
            "www.mercadopago.com", "mercadopago.com", "sandbox.mercadopago.com",
            "www.mercadopago.com.ar", "mercadopago.com.ar", "sandbox.mercadopago.com.ar",
            "www.mercadopago.com.br", "www.mercadopago.com.mx", "www.mercadopago.cl",
            "www.mercadopago.com.co", "www.mercadopago.com.uy", "www.mercadopago.com.pe",
        }
        if current_app.testing and parsed_checkout.hostname == "mp.test":
            allowed_checkout_hosts.add("mp.test")
        if parsed_checkout.scheme != "https" or parsed_checkout.hostname not in allowed_checkout_hosts:
            current_app.logger.warning(
                "Mercado Pago devolvió un enlace de checkout estándar no reconocido company_id=%s subscription_id=%s host=%s",
                company.id,
                subscription.id,
                parsed_checkout.hostname or "invalid-url",
            )
            continue

        return {
            "kind": "standard_subscription",
            "company_id": company.id,
            "subscription_id": subscription.id,
            "preapproval_id": preapproval_id,
            "plan_name": subscription.plan.name or "Plan StockArMobile",
            "amount": float(subscription.plan.price or 0),
            "currency": str(subscription.plan.currency or "ARS"),
            "status": "pending",
            "checkout_url": checkout_url,
            "qr_data_uri": "",
        }
    return None



def _ai_auto_checkout_preview(company, *, requested_preapproval_id=None):
    """Recover a pending AI monthly authorization with the same safety as standard billing."""
    from app import db
    from services.ai_agent.subscription_service import AISubscriptionError, AISubscriptionService
    from services.ai_agent.usage_service import AI_PLAN_BY_CODE
    from services.mercadopago_service import MercadoPagoService

    ai = AISubscriptionService._ai_prefs(company)
    preapproval_id = str(ai.get("mercadopago_preapproval_id") or "").strip()
    external_reference = str(ai.get("mercadopago_external_reference") or "").strip()
    plan_code = str(ai.get("plan_code") or "").strip().lower()
    local_status = str(ai.get("status") or "").strip().upper()
    origin = str(ai.get("origin") or "").strip().upper()
    checkout_method = str(ai.get("checkout_method") or "").strip().lower()
    if (
        local_status != "PENDIENTE"
        or origin != "MERCADO_PAGO"
        or checkout_method != "automatic"
        or not preapproval_id
        or (requested_preapproval_id and str(requested_preapproval_id) != preapproval_id)
    ):
        remembered = session.get("ai_auto_checkout_preview")
        if isinstance(remembered, dict) and int(remembered.get("company_id") or 0) == int(company.id):
            session.pop("ai_auto_checkout_preview", None)
        return None

    remembered = session.get("ai_auto_checkout_preview")
    remembered_matches = False
    remembered_url = ""
    remembered_reference = ""
    if isinstance(remembered, dict):
        try:
            remembered_matches = (
                int(remembered.get("company_id") or 0) == int(company.id)
                and str(remembered.get("preapproval_id") or "").strip() == preapproval_id
                and str(remembered.get("plan_code") or "").strip().lower() == plan_code
            )
        except (TypeError, ValueError):
            remembered_matches = False
        if remembered_matches:
            remembered_url = str(remembered.get("checkout_url") or "").strip()
            remembered_reference = str(remembered.get("external_reference") or "").strip()

    def build_pending_preview(checkout_url, amount=None):
        from urllib.parse import urlparse
        parsed = urlparse(checkout_url)
        allowed_hosts = {
            "www.mercadopago.com", "mercadopago.com", "sandbox.mercadopago.com",
            "www.mercadopago.com.ar", "mercadopago.com.ar", "sandbox.mercadopago.com.ar",
            "www.mercadopago.com.br", "www.mercadopago.com.mx", "www.mercadopago.com.cl",
            "www.mercadopago.com.co", "www.mercadopago.com.uy", "www.mercadopago.com.pe",
        }
        if current_app.testing and parsed.hostname == "mp.test":
            allowed_hosts.add("mp.test")
        if parsed.scheme != "https" or parsed.hostname not in allowed_hosts:
            return None
        try:
            if amount is None or float(amount) <= 0:
                return None
            amount = float(amount)
        except (TypeError, ValueError, OverflowError):
            return None
        return {
            "kind": "ai_subscription",
            "company_id": company.id,
            "preapproval_id": preapproval_id,
            "external_reference": external_reference,
            "plan_code": plan_code,
            "plan_name": AI_PLAN_BY_CODE[plan_code]["name"],
            "amount": amount,
            "currency": "ARS",
            "status": "pending",
            "checkout_url": checkout_url,
            "qr_data_uri": "",
        }

    try:
        remote = MercadoPagoService().get_preapproval(preapproval_id)
    except Exception:
        current_app.logger.warning(
            "No se pudo consultar Mercado Pago para recuperar el checkout IA company_id=%s preapproval_id=%s",
            company.id,
            preapproval_id,
            exc_info=True,
        )
        # The just-created, tenant-bound session entry is a safe temporary fallback
        # when Mercado Pago is unavailable. Cancellation still verifies with MP before
        # changing the subscription, so this never disables the safety checks.
        if remembered_matches and remembered_url and external_reference and remembered_reference == external_reference:
            preview = build_pending_preview(remembered_url, remembered.get("amount"))
            if preview:
                return preview
        return None

    remote_id = str(remote.get("id") or "").strip()
    remote_status = str(remote.get("status") or "").strip().lower()
    remote_reference = str(remote.get("external_reference") or "").strip()
    if not remote_reference and external_reference:
        # The local preapproval ID is already linked to this tenant and the
        # stored reference was written before the provider call. Reuse that
        # reference if Mercado Pago omits it on a read response.
        remote_reference = external_reference
    if not remote_reference and remembered_matches and remembered_reference:
        remote_reference = remembered_reference
    parts = dict(
        segment.split(":", 1)
        for segment in remote_reference.split("|")
        if ":" in segment
    )
    if (
        remote_id != preapproval_id
        or not remote_reference
        or (external_reference and remote_reference != external_reference)
        or parts.get("ai_subscription") != "true"
        or str(parts.get("company_id") or "") != str(company.id)
        or str(parts.get("plan_code") or "").strip().lower() != plan_code
    ):
        current_app.logger.warning(
            "Se omitió un checkout IA cuya pertenencia no pudo verificarse company_id=%s preapproval_id=%s",
            company.id,
            preapproval_id,
        )
        return None

    auto_recurring = remote.get("auto_recurring") if isinstance(remote.get("auto_recurring"), dict) else {}
    remote_amount = auto_recurring.get("transaction_amount")
    try:
        remote_amount = float(remote_amount) if remote_amount is not None else None
    except (TypeError, ValueError, OverflowError):
        remote_amount = None

    if remote_status == "authorized":
        try:
            remote["external_reference"] = remote_reference
            AISubscriptionService.sync_from_mercadopago(preapproval=remote)
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception(
                "No se pudo sincronizar el preapproval IA autorizado company_id=%s preapproval_id=%s",
                company.id,
                preapproval_id,
            )
            return None
        session.pop("ai_auto_checkout_preview", None)
        return {
            "kind": "ai_subscription",
            "company_id": company.id,
            "preapproval_id": preapproval_id,
            "plan_code": plan_code,
            "plan_name": AI_PLAN_BY_CODE[plan_code]["name"],
            "amount": remote_amount,
            "currency": "ARS",
            "status": "paid",
            "checkout_url": "",
            "qr_data_uri": "",
        }

    if remote_status in {"cancelled", "canceled", "expired", "rejected"}:
        # A customer or an MP operator may have closed the authorization in the
        # external tab. Restore the previous AI trial/access snapshot locally too.
        try:
            AISubscriptionService.cancel_pending_checkout(
                company,
                admin_user_id=None,
                reason="Mercado Pago informó que el checkout mensual IA terminó.",
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception(
                "No se pudo restaurar el estado IA tras terminar el checkout company_id=%s preapproval_id=%s",
                company.id,
                preapproval_id,
            )
        session.pop("ai_auto_checkout_preview", None)
        return None

    if remote_status not in {"pending", "in_process", "paused"}:
        return None

    if remote_amount is None:
        from services.ai_agent.usage_service import AI_PLAN_BY_CODE
        remote_amount = float(AI_PLAN_BY_CODE.get(plan_code, {}).get("price_ars") or 0)

    checkout_url = str(remote.get("init_point") or "").strip()
    if not checkout_url:
        from urllib.parse import urlencode
        checkout_url = (
            "https://www.mercadopago.com.ar/subscriptions/checkout?"
            + urlencode({"preapproval_id": preapproval_id})
        )
    preview = build_pending_preview(checkout_url, remote_amount)
    if preview is None:
        current_app.logger.warning(
            "Mercado Pago devolvió un enlace IA no permitido company_id=%s preapproval_id=%s",
            company.id,
            preapproval_id,
        )
        return None

    session["ai_auto_checkout_preview"] = {
        "company_id": int(company.id),
        "preapproval_id": preapproval_id,
        "external_reference": external_reference or remote_reference,
        "plan_code": plan_code,
        "checkout_url": checkout_url,
        "amount": preview["amount"],
    }
    return preview


def _ai_qr_plan_code(payment):
    external_reference = str(getattr(payment, "external_reference", "") or "")
    parts = {}
    for segment in external_reference.split("|"):
        if ":" in segment:
            key, value = segment.split(":", 1)
            parts[key.strip()] = value.strip()
    if parts.get("ai_subscription_qr") != "true" or parts.get("flow") != "ai_subscription_qr":
        return None
    return str(parts.get("plan_code") or "").strip().lower() or None


def _ai_qr_checkout_preview(company, payment):
    """Build a tenant-scoped preview for a one-time AI QR payment."""
    from services.ai_agent.usage_service import AI_PLAN_BY_CODE

    if (
        payment is None
        or int(getattr(payment, "company_id", 0) or 0) != int(company.id)
        or str(getattr(payment, "provider", "") or "").strip().lower() != "mercadopago_ai_qr"
    ):
        return None
    plan_code = _ai_qr_plan_code(payment)
    plan = AI_PLAN_BY_CODE.get(plan_code or "")
    if plan is None:
        return None
    try:
        preference = json.loads(getattr(payment, "payload_json", "") or "{}")
    except (TypeError, ValueError):
        preference = {}
    if not isinstance(preference, dict):
        preference = {}
    preference_id = str(getattr(payment, "preference_id", "") or preference.get("id") or "").strip()
    checkout_url = str(preference.get("init_point") or preference.get("sandbox_init_point") or "").strip()
    payment_status = str(getattr(payment, "status", "") or "pending").strip().lower()
    if payment_status == "approved":
        state = "paid"
        checkout_url = ""
    elif payment_status in {"pending", "in_process", "authorized"} and checkout_url:
        state = "pending"
    elif payment_status in {"pending", "in_process", "authorized"}:
        # A persisted local draft without a known URL remains cancelable and
        # recoverable. Never treat it as a new payment or unlock another mode.
        state = "pending_recovery"
        checkout_url = ""
    else:
        state = "failed"
        checkout_url = ""
    return {
        "kind": "ai_subscription_qr",
        "company_id": company.id,
        "payment_record_id": payment.id,
        "plan_code": plan_code,
        "plan_name": plan.get("name") or f"Plan IA {plan_code}",
        "amount": float(getattr(payment, "amount", 0) or 0),
        "currency": str(getattr(payment, "currency", "") or "ARS"),
        "status": state,
        "payment_status": payment_status,
        "preference_id": preference_id,
        "checkout_url": checkout_url,
        "qr_data_uri": BillingService._qr_data_uri(checkout_url) if checkout_url and state == "pending" else "",
    }


def _ensure_ai_qr_checkout_preference(company, payment, plan):
    """Create/recover the same one-time preference for a persisted tenant-scoped draft."""
    from urllib.parse import urlparse

    from app import PaymentHistory, db
    from services.ai_agent.subscription_service import AISubscriptionService
    from services.billing_notification_service import NotificationService
    from services.mercadopago_service import MercadoPagoService

    plan_code = _ai_qr_plan_code(payment)
    if not plan_code or plan_code != str(plan.get("code") or "").strip().lower():
        raise ValueError("El plan del checkout QR IA no coincide con el plan solicitado.")
    amount = float(payment.amount or 0)
    if not isfinite(amount) or amount <= 0:
        raise ValueError("El checkout QR IA no tiene un importe histórico válido.")

    response = MercadoPagoService().create_ai_subscription_qr_preference(
        title=f"StockArMobile IA - {plan.get('name') or plan_code}",
        amount=amount,
        external_reference=str(payment.external_reference or ""),
        company_id=company.id,
        plan_code=plan_code,
        payment_record_id=payment.id,
        user_id=int(payment.user_id or 0),
    )
    preference_id = str(response.get("id") or "").strip()
    checkout_url = str(response.get("init_point") or response.get("sandbox_init_point") or "").strip()
    if not preference_id or not checkout_url:
        raise RuntimeError("Mercado Pago no devolvió un checkout QR IA válido (id/init_point).")
    parsed_checkout = urlparse(checkout_url)
    allowed_checkout_hosts = {
        "www.mercadopago.com", "mercadopago.com", "sandbox.mercadopago.com",
        "www.mercadopago.com.ar", "mercadopago.com.ar", "sandbox.mercadopago.com.ar",
        "www.mercadopago.com.br", "www.mercadopago.com.mx", "www.mercadopago.cl",
        "www.mercadopago.com.co", "www.mercadopago.com.uy", "www.mercadopago.com.pe",
    }
    if current_app.testing and parsed_checkout.hostname == "mp.test":
        allowed_checkout_hosts.add("mp.test")
    if parsed_checkout.scheme != "https" or parsed_checkout.hostname not in allowed_checkout_hosts:
        raise RuntimeError("Mercado Pago devolvió un enlace QR no reconocido. No se redirigió por seguridad.")

    payment.preference_id = preference_id
    payment.payload_json = json.dumps(response, ensure_ascii=False)
    existing_event = PaymentHistory.query.filter_by(
        company_id=company.id,
        payment_id=payment.id,
        event="ai_qr_checkout_preference_created",
        event_id=preference_id,
    ).first()
    if existing_event is None:
        NotificationService.record_event(
            db.session,
            company_id=company.id,
            payment_id=payment.id,
            event="ai_qr_checkout_preference_created",
            detail=f"Checkout QR manual para plan IA {plan.get('name') or plan_code}; no renueva automáticamente.",
            source="mercadopago",
            status="pending",
            event_id=preference_id,
            payload=response,
            user_id=payment.user_id,
        )
    db.session.commit()
    preview = _ai_qr_checkout_preview(company, payment)
    if not preview or preview.get("status") != "pending":
        raise RuntimeError("No se pudo recuperar el QR IA creado.")
    return preview


def _pending_paid_plan_change(company_id):
    from app import Subscription

    rows = (
        Subscription.query.filter_by(
            company_id=int(company_id),
            status=SubscriptionService.STATE_PENDING_PAYMENT,
        )
        .order_by(Subscription.id.desc())
        .all()
    )
    return next(
        (
            row
            for row in rows
            if SubscriptionService._metadata_dict(row).get("pending_plan_change")
        ),
        None,
    )


def _standard_checkout_method(company, subscription):
    if subscription is None:
        return None

    metadata = SubscriptionService._metadata_dict(subscription)
    configured_method = str(metadata.get("checkout_method") or "").strip().lower()
    preapproval_status = str(metadata.get("mercadopago_status") or "").strip().lower()
    if configured_method == "automatic" and preapproval_status in {"pending", "in_process", "authorized"}:
        return "automatic"
    if configured_method == "qr":
        preview = _persisted_checkout_preview(company, subscription_id=subscription.id)
        if preview is not None and preview.get("status") == "pending":
            return "qr"

    if metadata.get("mercadopago_preapproval_id") and preapproval_status in {"pending", "in_process", "authorized"}:
        return "automatic"
    preview = _persisted_checkout_preview(company, subscription_id=subscription.id)
    if preview is not None and preview.get("status") == "pending":
        return "qr"
    return None


def _supersede_pending_paid_plan_change(
    db_session,
    *,
    company,
    pending_subscription,
    target_plan,
    user_id,
    origin,
):
    if pending_subscription is None or pending_subscription.plan_id == target_plan.id:
        return None

    from app import utcnow
    from services.billing_notification_service import NotificationService

    preview = _persisted_checkout_preview(company, subscription_id=pending_subscription.id)
    payment_id = preview.get("payment_id") if preview else None
    payment_status = str((preview or {}).get("payment_status") or "").strip().lower()
    if payment_id and payment_status in {"pending", "in_process", "authorized", "approved"}:
        raise ValueError(
            "El pago del checkout anterior ya está en curso. Esperá a que se confirme o cancele antes de cambiar de plan."
        )

    metadata = SubscriptionService._metadata_dict(pending_subscription)
    preapproval_id = str(metadata.get("mercadopago_preapproval_id") or "").strip()
    if preapproval_id:
        from services.mercadopago_service import MercadoPagoService

        mp_service = MercadoPagoService()
        remote = mp_service.get_preapproval(preapproval_id)
        remote_status = str(remote.get("status") or "").strip().lower()
        if remote_status == "authorized":
            raise ValueError(
                "La autorización mensual anterior ya fue aprobada. Esperá a que se actualice el estado antes de cambiar de plan."
            )
        if remote_status in {"pending", "in_process", "paused"}:
            canceled = mp_service.cancel_preapproval(preapproval_id)
            remote_status = str(canceled.get("status") or "").strip().lower()
            if remote_status not in {"canceled", "cancelled", "expired"}:
                raise ValueError("Mercado Pago no confirmó la cancelación del checkout mensual anterior.")
        elif remote_status not in {"canceled", "cancelled", "expired"}:
            raise ValueError("No se pudo verificar el estado del checkout mensual anterior.")

        SubscriptionService._set_metadata(
            pending_subscription,
            {"mercadopago_status": remote_status, "mercadopago_cancelled_for_plan_switch_at": utcnow().isoformat()},
        )

    now = utcnow()
    old_plan_name = pending_subscription.plan.name if pending_subscription.plan else "plan anterior"
    SubscriptionService._close_for_change(
        pending_subscription,
        now=now,
        actor_user_id=user_id,
        origin=f"{origin}_replaced",
    )
    SubscriptionService._set_metadata(
        pending_subscription,
        {
            "pending_plan_change": False,
            "checkout_superseded": True,
            "superseded_by_plan_id": target_plan.id,
            "checkout_superseded_at": now.isoformat(),
        },
    )
    preference_id = str((preview or {}).get("preference_id") or "").strip()
    NotificationService.record_event(
        db_session,
        company_id=company.id,
        subscription_id=pending_subscription.id,
        event="plan_change_checkout_superseded",
        detail=f"Checkout de {old_plan_name} reemplazado por {target_plan.name}; el plan vigente se conserva hasta el nuevo pago.",
        source="portal",
        status="superseded",
        event_id=f"plan-switch:{pending_subscription.id}:{target_plan.id}",
        payload={"preference_id": preference_id or None, "target_plan_id": target_plan.id},
        user_id=user_id,
    )
    db_session.flush()
    return pending_subscription.id


def _plan_change_summary(current_plan, target_plan):
    current_features = set(_plan_features_label(current_plan))
    target_features = set(_plan_features_label(target_plan))
    current_price = float(getattr(current_plan, "price", 0) or 0)
    target_price = float(getattr(target_plan, "price", 0) or 0)
    return {
        "current_plan_name": getattr(current_plan, "name", "Sin plan") if current_plan else "Sin plan",
        "target_plan_name": target_plan.name,
        "current_price": current_price,
        "target_price": target_price,
        "currency": getattr(target_plan, "currency", None) or "ARS",
        "price_difference": target_price - current_price,
        "features_kept": sorted(current_features & target_features),
        "features_lost": sorted(current_features - target_features),
        "features_added": sorted(target_features - current_features),
        "is_downgrade": target_price < current_price,
    }


def _payment_status_badge(status):
    normalized = (status or "pending").strip().lower()
    mapping = {
        "approved": {"label": "Pagado", "class": "text-bg-success"},
        "active": {"label": "Pagado", "class": "text-bg-success"},
        "paid": {"label": "Pagado", "class": "text-bg-success"},
        "pending": {"label": "Pendiente", "class": "text-bg-warning"},
        "authorized": {"label": "Pendiente", "class": "text-bg-warning"},
        "in_process": {"label": "En proceso", "class": "text-bg-primary"},
        "processing": {"label": "En proceso", "class": "text-bg-primary"},
        "rejected": {"label": "Rechazado", "class": "text-bg-danger"},
        "failed": {"label": "Fallido", "class": "text-bg-danger"},
        "cancelled": {"label": "Cancelado", "class": "text-bg-secondary"},
        "canceled": {"label": "Cancelado", "class": "text-bg-secondary"},
        "expired": {"label": "Vencido", "class": "text-bg-secondary"},
        "refunded": {"label": "Reembolsado", "class": "text-bg-info"},
        "refund_pending": {"label": "Reembolso en proceso", "class": "text-bg-warning"},
    }
    return mapping.get(normalized, {"label": normalized.replace("_", " ").title(), "class": "text-bg-secondary"})


def _subscription_frequency_label(subscription):
    duration_days = int(getattr(getattr(subscription, "plan", None), "duration_days", 30) or 30)
    return "Anual" if duration_days >= 365 else "Mensual"


def _human_payment_method(value):
    raw = (value or "").strip().lower()
    if not raw:
        return "Sin método registrado"
    aliases = {
        "credit_card": "Tarjeta de crédito",
        "debit_card": "Tarjeta de débito",
        "account_money": "Dinero en cuenta",
        "pix": "PIX",
        "ticket": "Pago en efectivo",
        "bank_transfer": "Transferencia bancaria",
    }
    return aliases.get(raw, raw.replace("_", " ").title())


def _timeline_event_label(event_name):
    normalized = (event_name or "").strip().lower()
    label_map = {
        "subscription_created": "Suscripción creada",
        "subscription_change": "Cambio de plan",
        "subscription_plan_changed": "Cambio de plan",
        "subscription_renewed": "Renovación automática",
        "subscription_reactivated": "Reactivación",
        "subscription_cancel": "Cancelación",
        "subscription_cancel_requested": "Cancelación",
        "payment_approved": "Pago aprobado",
        "payment_rejected": "Pago rechazado",
        "payment_pending": "Pago en proceso",
        "payment_in_process": "Pago en proceso",
        "payment_method_updated": "Método de pago actualizado",
    }
    if normalized in label_map:
        return label_map[normalized]
    if "approved" in normalized:
        return "Pago aprobado"
    if "rejected" in normalized:
        return "Pago rechazado"
    if "cancel" in normalized:
        return "Cancelación"
    if "reactivat" in normalized:
        return "Reactivación"
    if "renew" in normalized:
        return "Renovación automática"
    if "plan" in normalized:
        return "Cambio de plan"
    return "Actualización de suscripción"


def _timeline_event_icon(label):
    icon_map = {
        "Suscripción creada": "bi-rocket-takeoff",
        "Cambio de plan": "bi-arrow-repeat",
        "Renovación automática": "bi-arrow-clockwise",
        "Pago aprobado": "bi-check2-circle",
        "Pago rechazado": "bi-x-circle",
        "Pago en proceso": "bi-hourglass-split",
        "Método de pago actualizado": "bi-credit-card-2-front",
        "Cancelación": "bi-slash-circle",
        "Reactivación": "bi-play-circle",
        "Actualización de suscripción": "bi-dot",
    }
    return icon_map.get(label, "bi-dot")


def _pin_guard(company):
    if _is_pin_verified(company.id):
        return None
    flash("Debes validar PIN para gestionar Mi Empresa.", "warning")
    return redirect(url_for("company_billing.company_settings"))


def _require_company_admin_or_forbid():
    if (getattr(current_user, "role", None) or "").strip().lower() != "admin":
        abort(403)


def _build_user_and_cash_rows(company_id, date_from=None, date_to=None, search_text="", role_filter="", status_filter=""):
    from app import CashMovement, Sale, db
    from stockarmobile.company_memberships import get_company_users

    normalized_search = (search_text or "").strip().lower()
    normalized_role = (role_filter or "").strip().lower()
    normalized_status = (status_filter or "").strip().lower()
    users = get_company_users(company_id)
    filtered_users = []
    for user in users:
        membership_active = bool(getattr(user, "company_membership_active", user.active))
        membership_role = getattr(user, "company_membership_role", user.role or "user")
        if normalized_search:
            haystack = " ".join((user.username or "", user.email or "", user.first_name or "", user.last_name or "")).lower()
            if normalized_search not in haystack:
                continue
        if normalized_role in {"admin", "user"} and membership_role != normalized_role:
            continue
        if normalized_status == "active" and not membership_active:
            continue
        if normalized_status == "inactive" and membership_active:
            continue
        filtered_users.append(user)
    users = filtered_users

    sales_query = db.session.query(
        Sale.seller_id.label("user_id"),
        func.count(Sale.id).label("sales_count"),
        func.coalesce(func.sum(Sale.total_amount), 0).label("total_sold"),
    ).filter(Sale.company_id == company_id)
    movement_query = db.session.query(
        CashMovement.user_id.label("user_id"),
        func.coalesce(func.sum(case((CashMovement.movement_type == "ingreso", CashMovement.amount), else_=0)), 0).label("ingresos"),
        func.coalesce(func.sum(case((CashMovement.movement_type == "egreso", CashMovement.amount), else_=0)), 0).label("egresos"),
    ).filter(CashMovement.company_id == company_id)

    if date_from:
        sales_query = sales_query.filter(Sale.date >= date_from)
        movement_query = movement_query.filter(CashMovement.created_at >= date_from)
    if date_to:
        until = date_to + timedelta(days=1)
        sales_query = sales_query.filter(Sale.date < until)
        movement_query = movement_query.filter(CashMovement.created_at < until)

    sales_rows = {
        int(row.user_id): row
        for row in sales_query.group_by(Sale.seller_id).all()
        if row.user_id is not None
    }
    movement_rows = {
        int(row.user_id): row
        for row in movement_query.group_by(CashMovement.user_id).all()
        if row.user_id is not None
    }
    access_rows = _user_access_map(company_id, [user.id for user in users])

    result_rows = []
    for user in users:
        sales_data = sales_rows.get(user.id)
        movement_data = movement_rows.get(user.id)
        total_sold = float(getattr(sales_data, "total_sold", 0) or 0)
        sales_count = int(getattr(sales_data, "sales_count", 0) or 0)
        ingresos = float(getattr(movement_data, "ingresos", 0) or 0)
        egresos = float(getattr(movement_data, "egresos", 0) or 0)
        saldo = ingresos - egresos
        average_ticket = (total_sold / sales_count) if sales_count else 0.0
        result_rows.append({
            "user": user,
            "total_sold": total_sold,
            "sales_count": sales_count,
            "average_ticket": average_ticket,
            "ingresos": ingresos,
            "egresos": egresos,
            "saldo": saldo,
            "last_access": access_rows.get(user.id),
            "permissions": _user_permissions(user),
            "membership_active": bool(getattr(user, "company_membership_active", user.active)),
        })
    result_rows.sort(key=lambda item: (-item["total_sold"], item["user"].created_at or datetime.min, item["user"].id))
    for index, row in enumerate(result_rows, start=1):
        row["rank"] = index
    return users, result_rows


@bp.route("/portal")
@company_member_required
def subscription_portal():
    from flask import session

    from app import Company, Invoice, Payment, PaymentHistory, ReferralAttribution, Subscription, db
    from services.ai_agent.usage_service import AI_PLANS
    from services.ai_agent.subscription_service import AISubscriptionService
    from services.mercadopago_service import MercadoPagoService

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()

    # Mercado Pago can return the browser before its webhook has updated our
    # database. Reconcile only the product and local record named in the return
    # marker; standard billing and AI billing must never update one another.
    return_flow = str(request.args.get("mp_subscription_return") or "").strip().lower()
    if return_flow == "standard":
        from services.mercadopago_subscription_service import MercadoPagoSubscriptionService
        requested_subscription_id = request.args.get("mp_subscription_id", type=int)
        if requested_subscription_id:
            target_subscription = Subscription.query.filter_by(
                id=requested_subscription_id,
                company_id=company.id,
            ).first()
            target_metadata = SubscriptionService._metadata_dict(target_subscription) if target_subscription else {}
            target_preapproval_id = str(target_metadata.get("mercadopago_preapproval_id") or "").strip()
            if target_preapproval_id:
                try:
                    remote = MercadoPagoService().get_preapproval(target_preapproval_id)
                    ref_parts = WebhookService._external_reference_parts(str(remote.get("external_reference") or ""))
                    if (
                        str(remote.get("id") or "").strip() == target_preapproval_id
                        and ref_parts.get("flow") == MercadoPagoSubscriptionService.FLOW
                        and str(ref_parts.get("company_id") or "") == str(company.id)
                        and str(ref_parts.get("subscription_id") or "") == str(target_subscription.id)
                    ):
                        MercadoPagoSubscriptionService.sync_preapproval(db_session=db.session, preapproval=remote)
                        db.session.commit()
                except Exception:
                    db.session.rollback()
                    current_app.logger.exception(
                        "No se pudo reconciliar retorno de suscripción estándar company_id=%s subscription_id=%s",
                        company.id,
                        requested_subscription_id,
                    )
    elif return_flow == "ai":
        ai_status_before_return = AISubscriptionService.get_status(company)
        ai_preapproval_id = str(ai_status_before_return.get("mercadopago_preapproval_id") or "").strip()
        if ai_preapproval_id:
            try:
                remote = MercadoPagoService().get_preapproval(ai_preapproval_id)
                stored_reference = str(ai_status_before_return.get("mercadopago_external_reference") or "").strip()
                remote_reference = str(remote.get("external_reference") or "").strip() or stored_reference
                ref_parts = WebhookService._external_reference_parts(remote_reference)
                if (
                    str(remote.get("id") or "").strip() == ai_preapproval_id
                    and remote_reference
                    and (not str(remote.get("external_reference") or "").strip() or remote_reference == stored_reference)
                    and ref_parts.get("ai_subscription") == "true"
                    and str(ref_parts.get("company_id") or "") == str(company.id)
                    and str(ref_parts.get("plan_code") or "").strip().lower()
                    == str(ai_status_before_return.get("plan_code") or "").strip().lower()
                ):
                    remote["external_reference"] = remote_reference
                    remote_status = str(remote.get("status") or "").strip().lower()
                    is_pending_monthly_checkout = (
                        str(ai_status_before_return.get("status") or "").strip().upper() == "PENDIENTE"
                        and str(ai_status_before_return.get("checkout_method") or "").strip().lower() == "automatic"
                    )
                    if is_pending_monthly_checkout and remote_status in {"cancelled", "canceled", "expired", "rejected"}:
                        AISubscriptionService.cancel_pending_checkout(
                            company,
                            admin_user_id=None,
                            reason="Mercado Pago devolvió la autorización IA terminada al regresar al portal.",
                        )
                    else:
                        AISubscriptionService.sync_from_mercadopago(preapproval=remote)
                    db.session.commit()
            except Exception:
                db.session.rollback()
                current_app.logger.exception(
                    "No se pudo reconciliar retorno de suscripción IA company_id=%s",
                    company.id,
                )

    plans = PlanService.all_commercial_plans()
    subscription = SubscriptionService.active_subscription_for_company(company.id)
    pending_standard_subscription = _pending_paid_plan_change(company.id)
    standard_checkout_method = _standard_checkout_method(
        company,
        pending_standard_subscription or subscription,
    )
    effective_state = SubscriptionService.resolve_company_access_state(company, subscription=subscription)

    usage_snapshot = PlanUsageService.usage_snapshot(company.id)
    recent_payments = (
        Payment.query.filter(Payment.company_id == company.id, standard_subscription_payment_filter(Payment))
        .order_by(Payment.created_at.desc(), Payment.id.desc())
        .limit(20)
        .all()
    )
    recent_ai_payments = (
        Payment.query.filter(Payment.company_id == company.id, ai_subscription_payment_filter(Payment))
        .order_by(Payment.created_at.desc(), Payment.id.desc())
        .limit(10)
        .all()
    )
    recent_invoices = (
        Invoice.query.filter_by(company_id=company.id)
        .order_by(Invoice.issued_at.desc(), Invoice.id.desc())
        .limit(20)
        .all()
    )
    recent_events = (
        PaymentHistory.query.filter_by(company_id=company.id)
        .order_by(PaymentHistory.created_at.desc(), PaymentHistory.id.desc())
        .limit(40)
        .all()
    )
    referral_attribution = ReferralAttribution.query.filter_by(company_id=company.id).first()
    managed_by_seller = referral_attribution.seller.user.username if referral_attribution and referral_attribution.seller and referral_attribution.seller.user else None
    reference_date = (
        effective_state.get("reference_date")
        or effective_state.get("next_billing_date")
        or effective_state.get("trial_ends_at")
    )
    days_remaining = _days_remaining(reference_date)
    status_badge = _subscription_state_badge(effective_state.get("status"), days_remaining)
    plan_features = _plan_features_label(subscription.plan if subscription else None)
    next_amount = float(getattr(getattr(subscription, "plan", None), "price", 0) or 0)
    currency = getattr(getattr(subscription, "plan", None), "currency", None) or "ARS"
    frequency_label = _subscription_frequency_label(subscription)
    last_payment_with_method = next((item for item in recent_payments if (item.payment_method or "").strip()), None)
    payment_method_label = _human_payment_method(last_payment_with_method.payment_method if last_payment_with_method else None)
    payment_rows = []
    for payment in recent_payments:
        status = _payment_status_badge(payment.status)
        concept = f"Plan {payment.subscription.plan.name}" if payment.subscription and payment.subscription.plan else "Suscripción StockArMobile"
        payment_rows.append(
            {
                "date": payment.paid_at or payment.created_at,
                "concept": concept,
                "status": status,
                "amount": float(payment.amount or 0),
                "currency": payment.currency or currency,
                "method": _human_payment_method(payment.payment_method),
                "type": payment_flow_label(payment),
                "receipt": payment.payment_id or f"#{payment.id}",
                "payment_id": payment.id,
            }
        )
    ai_payment_rows = []
    for payment in recent_ai_payments:
        status = _payment_status_badge(payment.status)
        ai_payment_rows.append(
            {
                "date": payment.paid_at or payment.created_at,
                "concept": "Suscripción IA",
                "status": status,
                "amount": float(payment.amount or 0),
                "currency": payment.currency or "ARS",
                "method": _human_payment_method(payment.payment_method),
                "receipt": payment.payment_id or f"#{payment.id}",
            }
        )
    invoice_rows = []
    for invoice in recent_invoices:
        status = _payment_status_badge(invoice.status)
        invoice_rows.append(
            {
                "id": invoice.id,
                "number": invoice.invoice_number or f"#{invoice.id}",
                "issued_at": invoice.issued_at,
                "due_at": invoice.due_at,
                "amount": float(invoice.amount or 0),
                "currency": invoice.currency or currency,
                "status": status,
                "detail": (invoice.detail or "").strip(),
            }
        )

    timeline_items = []
    if subscription and subscription.created_at:
        timeline_items.append(
            {
                "created_at": subscription.created_at,
                "label": "Suscripción creada",
                "icon": _timeline_event_icon("Suscripción creada"),
                "detail": "Se inició la relación comercial con StockArMobile.",
            }
        )
    for event in recent_events:
        label = _timeline_event_label(event.event)
        timeline_items.append(
            {
                "created_at": event.created_at,
                "label": label,
                "icon": _timeline_event_icon(label),
                "detail": (event.detail or "").strip() or "Actualización registrada automáticamente.",
            }
        )
    timeline_items.sort(key=lambda item: item.get("created_at") or datetime.min, reverse=True)

    checkout_status = (request.args.get("checkout") or "").strip().lower()
    subscription_metadata = SubscriptionService._metadata_dict(subscription) if subscription else {}
    mp_auto_active = bool(subscription_metadata.get("mercadopago_preapproval_id") and str(subscription_metadata.get("mercadopago_status") or "").lower() == "authorized" and bool(getattr(subscription, "auto_renew", False)))
    selected_plan_id = request.args.get("selected_plan_id", type=int)
    selected_plan = next((p for p in plans if p.id == selected_plan_id), None)
    plan_change_summary = _plan_change_summary(usage_snapshot.get('plan'), selected_plan) if selected_plan else None
    checkout_preview = None
    checkout_subscription_id = request.args.get("checkout_subscription_id", type=int)
    checkout_preference_id = str(request.args.get("checkout_preference_id") or "").strip() or None
    should_restore_checkout = bool(
        checkout_subscription_id
        or checkout_preference_id
        or checkout_status in {"created", "success", "pending", "failure"}
    )
    if should_restore_checkout:
        checkout_preview = _persisted_checkout_preview(
            company,
            subscription_id=checkout_subscription_id,
            preference_id=checkout_preference_id,
        )
        if checkout_preview is None:
            checkout_preview = _session_standard_qr_preview(
                company,
                subscription_id=checkout_subscription_id,
                preference_id=checkout_preference_id,
            )
        elif (
            isinstance(session.get("standard_qr_checkout_preview"), dict)
            and str(session["standard_qr_checkout_preview"].get("preference_id") or "")
            == str(checkout_preview.get("preference_id") or "")
        ):
            session.pop("standard_qr_checkout_preview", None)
    standard_auto_subscription_id = checkout_subscription_id
    if standard_auto_subscription_id is None and return_flow == "standard":
        standard_auto_subscription_id = request.args.get("mp_subscription_id", type=int)
    if checkout_preview is None:
        checkout_preview = _session_standard_auto_preview(
            company,
            subscription_id=standard_auto_subscription_id,
        )
    if checkout_preview is None:
        checkout_preview = _persisted_standard_auto_preview(
            company,
            subscription_id=standard_auto_subscription_id,
        )

    ai_status = AISubscriptionService.get_status(company)
    requested_ai_preapproval = str(request.args.get("ai_preapproval_id") or "").strip()
    if checkout_preview is None:
        previous_ai_status = str(ai_status.get("status") or "").strip().upper()
        checkout_preview = _ai_auto_checkout_preview(
            company,
            requested_preapproval_id=requested_ai_preapproval or None,
        )
        # The recovery helper may reconcile authorization or restore the saved
        # state after an externally cancelled preapproval; re-read before
        # rendering the plan cards so the UI never shows stale entitlements.
        ai_status = AISubscriptionService.get_status(company)
        if checkout_preview and checkout_preview.get("status") == "paid":
            checkout_status = "success"
        elif previous_ai_status == "PENDIENTE" and ai_status.get("status") != "PENDIENTE":
            checkout_status = checkout_status or "failure"

    ai_preview = session.get("mp_checkout_preview")
    if (
        checkout_preview is None
        and isinstance(ai_preview, dict)
        and ai_preview.get("kind") == "ai_subscription"
        and int(ai_preview.get("company_id") or 0) == int(company.id)
        and str(ai_preview.get("preapproval_id") or "") == str(ai_status.get("mercadopago_preapproval_id") or "")
    ):
        checkout_preview = dict(ai_preview)
        if ai_status.get("status") == "ACTIVA" and str(ai_status.get("mercadopago_status") or "").lower() == "authorized":
            checkout_preview.update({"status": "paid", "checkout_url": "", "qr_data_uri": ""})
            checkout_status = "success"
        elif ai_status.get("status") == "PENDIENTE":
            checkout_preview["status"] = "pending"
        else:
            checkout_preview.update({"status": "failed", "checkout_url": "", "qr_data_uri": ""})
            checkout_status = "failure"

    requested_ai_qr_payment_id = request.args.get("ai_qr_payment_id", type=int)
    pending_ai_qr_payment = (
        Payment.query
        .filter(
            Payment.company_id == company.id,
            Payment.provider == "mercadopago_ai_qr",
            Payment.status.in_(("pending", "in_process", "authorized")),
        )
        .order_by(Payment.id.desc())
        .first()
    )
    ai_qr_payment = None
    if requested_ai_qr_payment_id:
        ai_qr_payment = Payment.query.filter_by(
            id=requested_ai_qr_payment_id,
            company_id=company.id,
            provider="mercadopago_ai_qr",
        ).first()
    elif pending_ai_qr_payment is not None:
        ai_qr_payment = pending_ai_qr_payment

    ai_qr_preview = _ai_qr_checkout_preview(company, ai_qr_payment)
    if ai_qr_preview is not None:
        explicitly_requested_ai_qr = bool(
            requested_ai_qr_payment_id
            and int(ai_qr_preview.get("payment_record_id") or 0) == requested_ai_qr_payment_id
        )
        if checkout_preview is None or explicitly_requested_ai_qr:
            checkout_preview = ai_qr_preview
            if ai_qr_preview.get("status") == "paid":
                checkout_status = "success"
            elif ai_qr_preview.get("status") == "failed":
                checkout_status = "failure"
        if ai_qr_preview.get("status") == "pending":
            session["mp_checkout_preview"] = ai_qr_preview
    pending_ai_qr_checkout = None
    if pending_ai_qr_payment is not None:
        pending_ai_qr_checkout = _ai_qr_checkout_preview(company, pending_ai_qr_payment)
        if pending_ai_qr_checkout and pending_ai_qr_checkout.get("status") not in {"pending", "pending_recovery"}:
            pending_ai_qr_checkout = None
    if checkout_preview:
        if checkout_preview.get("status") == "paid":
            checkout_status = "success"
        elif checkout_preview.get("status") == "failed":
            checkout_status = "failure"
    return render_template(
        "company_billing/portal.html",
        company=company,
        plans=plans,
        subscription=subscription,
        usage_snapshot=usage_snapshot,
        recent_payments=recent_payments,
        recent_invoices=recent_invoices,
        checkout_preview=checkout_preview,
        checkout_status=checkout_status,
        pending_ai_qr_checkout=pending_ai_qr_checkout,
        days_remaining=days_remaining,
        reference_date=reference_date,
        status_badge=status_badge,
        effective_state=effective_state,
        plan_features=plan_features,
        managed_by_seller=managed_by_seller,
        mp_config=load_billing_config(),
        next_amount=next_amount,
        currency=currency,
        frequency_label=frequency_label,
        payment_method_label=payment_method_label,
        payment_rows=payment_rows,
        ai_payment_rows=ai_payment_rows,
        invoice_rows=invoice_rows,
        timeline_items=timeline_items,
        selected_plan=selected_plan,
        plan_change_summary=plan_change_summary,
        mp_auto_active=mp_auto_active,
        standard_checkout_method=standard_checkout_method,
        ai_plans=AI_PLANS,
        ai_status=ai_status,
    )


@bp.route("/subscription/invoices/<int:invoice_id>")
@company_admin_required
def subscription_invoice_detail(invoice_id):
    from app import Company, Invoice

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    invoice = Invoice.query.filter_by(id=invoice_id, company_id=company.id).first_or_404()
    return render_template("company_billing/subscription_invoice_detail.html", company=company, invoice=invoice)


@bp.route("/subscription/invoices/<int:invoice_id>/pdf")
@company_admin_required
def subscription_invoice_pdf(invoice_id):
    from app import Company, Invoice

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    invoice = Invoice.query.filter_by(id=invoice_id, company_id=company.id).first_or_404()
    lines = [
        f"Empresa: {company.name}",
        f"Factura: {invoice.invoice_number or ('#' + str(invoice.id))}",
        f"Estado: {invoice.status or '-'}",
        f"Importe: {float(invoice.amount or 0):.2f} {invoice.currency or ''}",
        f"Vencimiento: {invoice.due_at.strftime('%Y-%m-%d') if invoice.due_at else '-'}",
        f"Emision: {invoice.issued_at.strftime('%Y-%m-%d %H:%M') if invoice.issued_at else '-'}",
        f"Detalle: {(invoice.detail or '-').strip()[:500]}",
    ]
    return _pdf_from_lines("Factura SaaS - StockArmobile", lines, f"factura_{invoice.id}.pdf")


@bp.route("/company-settings/billing/payment/<int:payment_id>/pdf")
@company_admin_required
def legacy_subscription_payment_pdf(payment_id):
    return subscription_payment_pdf(payment_id)


@bp.route("/subscription/payments/<int:payment_id>/pdf")
@company_admin_required
def subscription_payment_pdf(payment_id):
    from app import Company, Payment

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    payment = Payment.query.filter(Payment.id == payment_id, Payment.company_id == company.id, standard_subscription_payment_filter(Payment)).first_or_404()
    lines = [
        f"Empresa: {company.name}",
        f"Pago: {payment.payment_id or ('#' + str(payment.id))}",
        f"Estado: {payment.status or '-'}",
        f"Importe: {float(payment.amount or 0):.2f} {payment.currency or ''}",
        f"Metodo: {payment.payment_method or '-'}",
        f"Referencia: {payment.reference or '-'}",
        f"Fecha de registro: {payment.created_at.strftime('%Y-%m-%d %H:%M') if payment.created_at else '-'}",
    ]
    return _pdf_from_lines("Comprobante de Pago - StockArmobile", lines, f"pago_{payment.id}.pdf")


@bp.route("/checkout", methods=["POST"])
@company_admin_required
def create_checkout():
    from app import Company, db

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    plan_id = request.form.get("plan_id", type=int)
    plan = PlanService.get_plan(plan_id=plan_id) if plan_id else None
    if plan is None:
        subscription = SubscriptionService.active_subscription_for_company(company.id)
        plan = getattr(subscription, "plan", None) if subscription else None
    if plan is None:
        flash("Seleccioná un plan antes de pagar.", "warning")
        return redirect(url_for("company_billing.subscription_portal"))

    # The generic payment button must never attempt to charge a free trial or
    # a zero-priced plan. Keep this guard server-side even when the UI hides it.
    plan_code = str(getattr(plan, "code", "") or "").strip().lower()
    try:
        plan_amount = float(getattr(plan, "price", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        plan_amount = 0.0
    if plan_code == "trial" or plan_amount <= 0:
        flash(
            "El plan de prueba no admite pagos. Elegí un plan pago en la tabla de StockArMobile para generar el QR.",
            "warning",
        )
        return redirect(url_for("company_billing.subscription_portal", _anchor="planes-disponibles"))

    pending_plan = _pending_paid_plan_change(company.id)
    if pending_plan is not None:
        if pending_plan.plan_id != plan.id:
            flash(
                f"Tenés un checkout pendiente para {pending_plan.plan.name if pending_plan.plan else 'otro plan'}. Confirmá el nuevo plan para reemplazarlo.",
                "info",
            )
            return redirect(url_for(
                "company_billing.subscription_portal",
                selected_plan_id=plan.id,
                _anchor="plan-change-confirmation",
            ))
        pending_preview = _persisted_checkout_preview(company, subscription_id=pending_plan.id)
        flash(
            f"Ya hay un cambio pendiente al plan {pending_plan.plan.name if pending_plan.plan else 'seleccionado'}. "
            "El plan actual se mantiene hasta la aprobación del pago.",
            "info",
        )
        if pending_preview is not None and pending_preview.get("status") == "pending":
            return redirect(url_for(
                "company_billing.subscription_portal",
                checkout="created",
                checkout_subscription_id=pending_plan.id,
                checkout_preference_id=pending_preview.get("preference_id"),
                _anchor="payment-checkout",
            ))
        return redirect(url_for(
            "company_billing.subscription_portal",
            selected_plan_id=pending_plan.plan_id,
            _anchor="planes-disponibles",
        ))

    current_subscription = SubscriptionService.active_subscription_for_company(company.id)
    checkout_subscription = pending_plan or current_subscription
    locked_checkout_method = _standard_checkout_method(company, checkout_subscription)
    if locked_checkout_method and locked_checkout_method != "qr":
        flash("Ya elegiste la suscripción mensual para este plan. Continuá ese checkout antes de iniciar un pago QR.", "warning")
        return redirect(url_for(
            "company_billing.subscription_portal",
            checkout_subscription_id=checkout_subscription.id if pending_plan else None,
            _anchor="payment-checkout" if pending_plan else "planes-disponibles",
        ))

    try:
        if current_subscription is None or current_subscription.plan_id != plan.id:
            return redirect(url_for(
                "company_billing.subscription_portal",
                selected_plan_id=plan.id,
                _anchor="planes-disponibles",
            ))

        subscription = current_subscription

        if subscription is None:
            raise RuntimeError("No se pudo obtener la suscripción para generar el checkout.")

        payload = BillingService().create_checkout_for_plan(
            db_session=db.session,
            company=company,
            plan=plan,
            user=current_user,
            subscription=subscription,
        )
        preference = payload["preference"]
        checkout_url = preference.get("init_point") or preference.get("sandbox_init_point")
        if not checkout_url:
            raise RuntimeError("Mercado Pago no devolvió una URL de checkout válida.")
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Error creando checkout QR Mercado Pago: %s", exc)
        pending_plan_change = bool(
            locals().get("subscription")
            and SubscriptionService._metadata_dict(locals()["subscription"]).get("pending_plan_change")
        )
        if pending_plan_change:
            flash("No se pudo generar el QR. Tu plan actual sigue activo y el cambio quedó pendiente; podés reintentar sin perderlo.", "warning")
        else:
            flash("No se pudo generar el QR de Mercado Pago. Revisá la conexión y los datos configurados.", "danger")
        return redirect(url_for("company_billing.subscription_portal"))

    # La acción explícita de contratación desde la tabla de planes abre el
    # checkout de Mercado Pago directamente. Los flujos QR existentes siguen
    # mostrando su pantalla de resumen cuando no solicitan esta modalidad.
    if request.form.get("direct_checkout") == "1":
        return _checkout_redirect_response(checkout_url)

    _remember_standard_qr_checkout(company, subscription, preference)
    flash("Pago con QR listo. Escanealo o abrí Mercado Pago para pagar este ciclo.", "info")
    return redirect(url_for(
        "company_billing.subscription_portal",
        checkout="created",
        checkout_subscription_id=subscription.id,
        checkout_preference_id=preference.get("id"),
        _anchor="payment-checkout",
    ))


@bp.route("/subscription/ai-agent/checkout", methods=["POST"])
@company_admin_required
def create_ai_subscription_checkout():
    """Start a manual one-time QR checkout or a separate monthly Mercado Pago preapproval for an AI plan.
    The payment mode is decided server-side from the submitted button and prices always come from AI_PLANS."""
    from app import Company, db
    from services.ai_agent.subscription_service import AISubscriptionError, AISubscriptionService
    from services.ai_agent.usage_service import AI_PLAN_BY_CODE
    from services.mercadopago_service import MercadoPagoService

    company_id = getattr(current_user, "company_id", None)
    # Serialize checkout creation for this tenant. PostgreSQL holds this row
    # lock until the attempt reference is committed, preventing double-clicks
    # or concurrent requests from creating two independent preapprovals.
    company = Company.query.filter_by(id=company_id).with_for_update().first_or_404()
    plan_code = (request.form.get("plan_code") or "").strip().lower()
    plan = AI_PLAN_BY_CODE.get(plan_code)
    if plan is None:
        return _checkout_error_response("Plan IA inválido.", url_for("ai_agents.agent", agent="planes"))

    payment_method = (request.form.get("payment_method") or "automatic").strip().lower()
    if payment_method not in {"automatic", "qr"}:
        payment_method = "automatic"

    # Buscar primero un checkout QR pendiente: ninguna otra modalidad/plan puede
    # competir con un cobro manual todavía abierto.
    from app import Payment, PaymentHistory
    from services.billing_notification_service import NotificationService
    pending_qr = (
        Payment.query
        .filter(
            Payment.company_id == company.id,
            Payment.provider == "mercadopago_ai_qr",
            Payment.status.in_(("pending", "in_process", "authorized")),
        )
        .order_by(Payment.id.desc())
        .first()
    )
    if pending_qr is not None:
        pending_code = _ai_qr_plan_code(pending_qr)
        pending_preview = _ai_qr_checkout_preview(company, pending_qr)
        if payment_method == "qr" and pending_code == plan_code:
            if pending_preview and pending_preview.get("status") == "pending":
                session["mp_checkout_preview"] = pending_preview
                return redirect(url_for(
                    "company_billing.subscription_portal",
                    ai_qr_payment_id=pending_qr.id,
                    _anchor="payment-checkout",
                ))
            # Recover the same persisted draft with the same Mercado Pago
            # idempotency key if the previous network call timed out.
            try:
                pending_preview = _ensure_ai_qr_checkout_preference(company, pending_qr, plan)
                session["mp_checkout_preview"] = pending_preview
                return redirect(url_for(
                    "company_billing.subscription_portal",
                    ai_qr_payment_id=pending_qr.id,
                    _anchor="payment-checkout",
                ))
            except (RuntimeError, ValueError) as exc:
                db.session.rollback()
                current_app.logger.exception(
                    "No se pudo recuperar checkout QR IA company_id=%s payment_record_id=%s",
                    company.id,
                    pending_qr.id,
                )
                flash(f"No se pudo recuperar el QR pendiente: {exc}. Podés reintentar con el mismo botón.", "warning")
                return redirect(url_for("ai_agents.agent", agent="planes"))
        if pending_preview:
            session["mp_checkout_preview"] = pending_preview
        flash(
            "Tenés un pago IA con QR pendiente. Continuá ese pago o cancelalo antes de elegir otra modalidad o plan.",
            "warning",
        )
        return redirect(url_for(
            "company_billing.subscription_portal",
            ai_qr_payment_id=pending_qr.id,
            _anchor="payment-checkout",
        ))

    # Estado server-side de la suscripción IA de la empresa; nunca se confía en lo que envía el frontend.
    ai_status = AISubscriptionService.get_status(company)
    current_status = str(ai_status.get("status") or "").strip().upper()
    current_plan_code = str(ai_status.get("plan_code") or "").strip().lower()
    existing_preapproval_id = str(ai_status.get("mercadopago_preapproval_id") or "").strip()
    current_origin = str(ai_status.get("origin") or "").strip().upper()
    external_reference = str(ai_status.get("mercadopago_external_reference") or "").strip()

    if payment_method == "qr":
        # Recuperación de datos históricos: antes, la opción etiquetada QR creaba
        # por error un preapproval recurrente y lo marcaba checkout_method=qr.
        # Solo en ese caso heredado lo cancelamos antes de crear el pago único.
        if (
            current_status == "PENDIENTE"
            and existing_preapproval_id
            and current_origin == "MERCADO_PAGO"
            and str(ai_status.get("checkout_method") or "").strip().lower() == "qr"
        ):
            try:
                legacy_service = MercadoPagoService()
                legacy_remote = legacy_service.get_preapproval(existing_preapproval_id)
                legacy_status = str(legacy_remote.get("status") or "").strip().lower()
                if legacy_status in {"pending", "in_process"}:
                    cancelled_legacy = legacy_service.cancel_preapproval(existing_preapproval_id)
                    legacy_status = str(cancelled_legacy.get("status") or "").strip().lower()
                    if legacy_status not in {"cancelled", "canceled", "expired"}:
                        raise AISubscriptionError(
                            "Mercado Pago no confirmó la cancelación de la autorización heredada. No se creó otro cobro."
                        )
                elif legacy_status not in {"cancelled", "canceled", "expired"}:
                    raise AISubscriptionError(
                        "La autorización mensual anterior ya no está pendiente. Revisá o cancelá esa suscripción antes de pagar con QR."
                    )
                AISubscriptionService._apply(
                    company,
                    admin_user_id=None,
                    action="ai_subscription_legacy_qr_checkout_closed",
                    new_fields={
                        "status": "CANCELADA",
                        "mercadopago_status": legacy_status,
                        "checkout_method": None,
                    },
                    reason="Se reemplazó el checkout QR heredado que había creado una autorización recurrente.",
                )
                current_status = "CANCELADA"
                current_plan_code = str(ai_status.get("plan_code") or "").strip().lower()
            except (AISubscriptionError, RuntimeError, ValueError) as exc:
                db.session.rollback()
                flash(f"No se pudo reemplazar el checkout IA anterior: {exc}", "warning")
                return redirect(url_for(
                    "company_billing.subscription_portal",
                    ai_preapproval_id=existing_preapproval_id,
                    _anchor="payment-checkout",
                ))

        # QR siempre representa un pago único de 30 días. Nunca se debe crear un
        # preapproval para este camino.
        if current_status == "PENDIENTE" and existing_preapproval_id and current_origin == "MERCADO_PAGO":
            flash(
                "Tenés una autorización mensual de Mercado Pago pendiente. Cancelala antes de iniciar un pago QR.",
                "warning",
            )
            return redirect(url_for("company_billing.subscription_portal", _anchor="suscripcion-ia"))
        if current_status in {"ACTIVA", "TRIAL"} and current_origin == "MERCADO_PAGO":
            flash(
                "Tu plan IA está administrado por Mercado Pago. Para evitar dos cobros, cancelá la suscripción mensual antes de pagar por QR.",
                "warning",
            )
            return redirect(url_for("company_billing.subscription_portal", _anchor="suscripcion-ia"))
        if current_status in {"ACTIVA", "TRIAL"} and current_plan_code and current_plan_code != plan_code:
            flash(
                "Ya tenés otro plan IA activo. Finalizalo antes de contratar un plan diferente.",
                "warning",
            )
            return redirect(url_for("company_billing.subscription_portal", _anchor="suscripcion-ia"))

        try:
            amount = AISubscriptionService.plan_amount_ars(plan_code)
            payment = Payment(
                payment_id=None,
                preference_id=None,
                external_reference="",
                company_id=company.id,
                subscription_id=None,
                user_id=current_user.id,
                amount=amount,
                currency="ARS",
                status="pending",
                payment_method="mercadopago_ai_qr",
                provider="mercadopago_ai_qr",
                reference=f"ai-qr:{uuid.uuid4().hex[:12]}",
                payload_json=None,
            )
            db.session.add(payment)
            db.session.flush()
            external_reference = (
                f"ai_subscription_qr:true|flow:ai_subscription_qr|company_id:{company.id}|"
                f"plan_code:{plan_code}|payment_record_id:{payment.id}|user_id:{current_user.id}|nonce:{uuid.uuid4().hex}"
            )
            payment.external_reference = external_reference
            # Persist the draft before the remote request: if the response times
            # out after Mercado Pago created a preference, the next click can
            # recover it idempotently instead of creating a second checkout.
            db.session.commit()
            preview = _ensure_ai_qr_checkout_preference(company, payment, plan)
            session["mp_checkout_preview"] = preview
            flash("QR listo. Este pago cubre 30 días y no se renueva automáticamente.", "info")
            return redirect(url_for(
                "company_billing.subscription_portal",
                ai_qr_payment_id=payment.id,
                _anchor="payment-checkout",
            ))
        except (AISubscriptionError, RuntimeError, ValueError) as exc:
            db.session.rollback()
            current_app.logger.exception("Error creando pago QR IA company_id=%s plan_code=%s", company.id, plan_code)
            return _checkout_error_response(
                f"No se pudo generar el QR del plan IA: {exc}",
                url_for("ai_agents.agent", agent="planes"),
                status_code=409 if isinstance(exc, AISubscriptionError) else 500,
            )

    payer_email = (getattr(current_user, "email", None) or getattr(company, "contact_email", None) or "").strip()
    if not payer_email or "@" not in payer_email:
        return _checkout_error_response("Necesitás un email válido en tu cuenta para activar la suscripción IA mensual.", url_for("ai_agents.agent", agent="planes"))

    if current_status == "ACTIVA" and current_plan_code == plan_code:
        if _wants_json_response():
            return jsonify({"success": False, "error": "Tu suscripción IA ya está activa."}), 409
        flash("Tu suscripción IA ya está activa.", "info")
        return redirect(url_for("ai_agents.agent", agent="planes"))

    if current_status == "ACTIVA" and current_plan_code != plan_code:
        message = "Ya tenés un plan IA activo. Cancelalo explícitamente antes de contratar otro plan IA. Esta acción no afecta tu suscripción StockArMobile."
        if _wants_json_response():
            return jsonify({"success": False, "error": message}), 409
        flash(message, "warning")
        return redirect(url_for("ai_agents.agent", agent="planes"))

    if current_status == "PENDIENTE" and existing_preapproval_id and current_plan_code != plan_code:
        message = "Ya tenés un checkout IA pendiente de otro plan. Podés continuarlo o cancelar explícitamente la suscripción IA pendiente antes de elegir otro plan."
        if _wants_json_response():
            return jsonify({"success": False, "error": message}), 409
        flash(message, "warning")
        return redirect(url_for("ai_agents.agent", agent="planes"))

    mp_service = MercadoPagoService()

    try:
        # El precio SIEMPRE se resuelve server-side desde AI_PLANS; nunca se confia en un monto enviado por el navegador.
        amount = AISubscriptionService.plan_amount_ars(plan_code)

        preapproval_id = ""
        checkout_url = ""

        if current_status == "PENDIENTE" and existing_preapproval_id and current_plan_code == plan_code:
            AISubscriptionService.select_pending_checkout_method(
                company,
                payment_method=payment_method,
            )
            try:
                remote = mp_service.get_preapproval(existing_preapproval_id)
            except RuntimeError as exc:
                raise AISubscriptionError(
                    "No se pudo verificar el checkout IA pendiente. No se creó otro cobro; intentá nuevamente."
                ) from exc
            if str(remote.get("id") or "").strip() != existing_preapproval_id:
                raise AISubscriptionError(
                    "Mercado Pago devolvió una autorización IA diferente de la registrada. No se creó otro checkout."
                )
            remote_status = str(remote.get("status") or "").strip().lower()
            remote_init_point = str(remote.get("init_point") or "").strip()
            remote_reference = str(remote.get("external_reference") or "").strip()
            candidate_reference = remote_reference or external_reference
            remote_parts = dict(
                segment.split(":", 1)
                for segment in candidate_reference.split("|")
                if ":" in segment
            )
            if (
                not candidate_reference
                or (remote_reference and external_reference and external_reference != remote_reference)
                or remote_parts.get("ai_subscription") != "true"
                or str(remote_parts.get("company_id") or "") != str(company.id)
                or str(remote_parts.get("plan_code") or "").strip().lower() != plan_code
            ):
                raise AISubscriptionError(
                    "La autorización mensual IA no coincide con la empresa o el plan seleccionado. No se creó otro checkout."
                )
            external_reference = candidate_reference
            remote["external_reference"] = external_reference
            response = remote
            if remote_status == "authorized":
                AISubscriptionService.sync_from_mercadopago(preapproval=remote)
                flash("Mercado Pago ya autorizó tu suscripción IA. El estado se actualizó.", "success")
                return redirect(url_for("company_billing.subscription_portal", _anchor="suscripcion-ia"))
            if remote_status in {"pending", "in_process"}:
                preapproval_id = existing_preapproval_id
                if not remote_init_point:
                    from urllib.parse import urlencode
                    remote_init_point = (
                        "https://www.mercadopago.com.ar/subscriptions/checkout?"
                        + urlencode({"preapproval_id": existing_preapproval_id})
                    )
                checkout_url = remote_init_point
            elif remote_status not in {"cancelled", "canceled", "expired", "rejected"}:
                raise AISubscriptionError(
                    "El checkout IA no está disponible para cambiar de modalidad. Revisá su estado en Mercado Pago antes de crear otro."
                )

        if not preapproval_id:
            # Persist a per-plan attempt identifier before talking to Mercado Pago.
            # On network timeouts, retries reuse the same external_reference and
            # API idempotency key instead of creating a second recurring contract.
            attempt_reference = str(ai_status.get("mercadopago_create_attempt_reference") or "").strip()
            attempt_plan_code = str(ai_status.get("mercadopago_create_attempt_plan_code") or "").strip().lower()
            if attempt_reference and attempt_plan_code == plan_code:
                external_reference = attempt_reference
                current_ai_preferences = AISubscriptionService._ai_prefs(company)
                # A retry of the same timed-out preapproval must use the exact
                # amount persisted with its original external_reference.
                try:
                    attempt_amount = float(current_ai_preferences.get("mercadopago_create_attempt_amount_ars"))
                except (TypeError, ValueError, OverflowError):
                    attempt_amount = 0.0
                if attempt_amount > 0:
                    amount = attempt_amount
                if not isinstance(current_ai_preferences.get("checkout_previous_ai_subscription"), dict):
                    from services.ai_agent.subscription_service import AI_CHECKOUT_SNAPSHOT_KEYS
                    snapshot = {
                        key: current_ai_preferences.get(key)
                        for key in AI_CHECKOUT_SNAPSHOT_KEYS
                    }
                    AISubscriptionService._apply(
                        company,
                        admin_user_id=None,
                        action="ai_subscription_checkout_snapshot_recovered",
                        new_fields={"checkout_previous_ai_subscription": snapshot},
                        reason="Se recuperó el estado previo de IA para poder cancelar con seguridad el checkout.",
                    )
            else:
                external_reference = (
                    f"ai_subscription:true|company_id:{company.id}|plan_code:{plan_code}|nonce:{uuid.uuid4().hex}"
                )
                from services.ai_agent.subscription_service import AI_CHECKOUT_SNAPSHOT_KEYS
                current_ai_preferences = AISubscriptionService._ai_prefs(company)
                existing_snapshot = current_ai_preferences.get("checkout_previous_ai_subscription")
                snapshot = (
                    existing_snapshot
                    if isinstance(existing_snapshot, dict)
                    else {
                        key: current_ai_preferences.get(key)
                        for key in AI_CHECKOUT_SNAPSHOT_KEYS
                    }
                )
                AISubscriptionService._apply(
                    company,
                    admin_user_id=None,
                    action="ai_subscription_preapproval_attempt_started",
                    new_fields={
                        "mercadopago_create_attempt_reference": external_reference,
                        "mercadopago_create_attempt_plan_code": plan_code,
                        "mercadopago_create_attempt_amount_ars": amount,
                        "mercadopago_create_attempt_currency": "ARS",
                        "checkout_previous_ai_subscription": snapshot,
                    },
                    reason="Intento recurrente IA persistido antes de llamar a Mercado Pago, con estado previo para restauración si se cancela.",
                )
            config = load_billing_config()
            from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

            ai_back_parts = urlsplit(config.success_url)
            ai_back_query = dict(parse_qsl(ai_back_parts.query, keep_blank_values=True))
            ai_back_query["mp_subscription_return"] = "ai"
            ai_subscription_back_url = urlunsplit((
                ai_back_parts.scheme,
                ai_back_parts.netloc,
                ai_back_parts.path,
                urlencode(ai_back_query),
                "payment-checkout",
            ))
            response = mp_service.create_preapproval(
                reason=f"StockArMobile IA - Plan {plan['name']}",
                payer_email=payer_email,
                external_reference=external_reference,
                amount=amount,
                currency="ARS",
                frequency=1,
                frequency_type="months",
                notification_url=config.notification_url,
                back_url=ai_subscription_back_url,
            )
            preapproval_id = str(response.get("id") or "").strip()
            remote_status = str(response.get("status") or "pending").strip().lower()
            checkout_url = str(response.get("init_point") or "").strip()
            if not preapproval_id:
                raise RuntimeError(
                    "Mercado Pago no devolvió el identificador de la suscripción IA. "
                    "Se conservó el intento para reintentar con la misma clave de idempotencia."
                )

            # If MP returns an ID but no redirect, check the already-created
            # resource before deciding how to proceed. Never POST a second
            # preapproval because an init_point field is absent.
            if not checkout_url and remote_status not in {"authorized", "cancelled", "canceled", "expired", "rejected"}:
                remote = mp_service.get_preapproval(preapproval_id)
                if str(remote.get("id") or "").strip() != preapproval_id:
                    raise RuntimeError("Mercado Pago devolvió una suscripción IA distinta de la solicitada.")
                remote_status = str(remote.get("status") or remote_status).strip().lower()
                checkout_url = str(remote.get("init_point") or "").strip()
                response = remote

            if not external_reference:
                external_reference = str(response.get("external_reference") or "").strip()
            if not external_reference:
                raise AISubscriptionError(
                    "No se pudo verificar la referencia de Mercado Pago para esta suscripción IA."
                )
            returned_reference = str(response.get("external_reference") or "").strip()
            if returned_reference and returned_reference != external_reference:
                raise AISubscriptionError(
                    "Mercado Pago devolvió una referencia diferente para el checkout IA. No se modificó el plan."
                )
            response["external_reference"] = external_reference
            AISubscriptionService.link_mercadopago_pending(
                company,
                plan_code=plan_code,
                preapproval_id=preapproval_id,
                payer_email=payer_email,
                external_reference=external_reference,
                checkout_method=payment_method,
                contracted_amount_ars=amount,
                contracted_currency="ARS",
            )

            if remote_status == "authorized":
                AISubscriptionService.sync_from_mercadopago(preapproval=response)
                db.session.commit()
                flash("La suscripción mensual IA ya está autorizada en Mercado Pago y quedó sincronizada.", "success")
                return redirect(url_for("company_billing.subscription_portal", mp_subscription_return="ai", _anchor="suscripcion-ia"))

            if remote_status in {"cancelled", "canceled", "expired", "rejected"}:
                # If the external contract ended while the portal was closed,
                # restore the pre-checkout AI state rather than leaving a trial
                # stranded as a cancelled Mercado Pago plan.
                AISubscriptionService.cancel_pending_checkout(
                    company,
                    admin_user_id=current_user.id,
                    reason="Mercado Pago devolvió el checkout IA en estado terminal.",
                )
                db.session.commit()
                session.pop("ai_auto_checkout_preview", None)
                flash(
                    "La autorización mensual IA ya había terminado en Mercado Pago. Se restauró el estado IA anterior si existía; podés volver a intentar.",
                    "info",
                )
                return redirect(url_for("company_billing.subscription_portal", _anchor="planes-ia"))

            if not checkout_url:
                from urllib.parse import urlencode
                checkout_url = (
                    "https://www.mercadopago.com.ar/subscriptions/checkout?"
                    + urlencode({"preapproval_id": preapproval_id})
                )
            from urllib.parse import urlparse
            parsed_ai_checkout = urlparse(checkout_url)
            allowed_ai_checkout_hosts = {
                "www.mercadopago.com", "mercadopago.com", "sandbox.mercadopago.com",
                "www.mercadopago.com.ar", "mercadopago.com.ar", "sandbox.mercadopago.com.ar",
                "www.mercadopago.com.br", "www.mercadopago.com.mx", "www.mercadopago.com.cl",
                "www.mercadopago.com.co", "www.mercadopago.com.uy", "www.mercadopago.com.pe",
            }
            if current_app.testing and parsed_ai_checkout.hostname == "mp.test":
                allowed_ai_checkout_hosts.add("mp.test")
            if parsed_ai_checkout.scheme != "https" or parsed_ai_checkout.hostname not in allowed_ai_checkout_hosts:
                raise RuntimeError("Mercado Pago devolvió un enlace de autorización IA no reconocido.")
            current_app.logger.info(
                "Checkout recurrente IA listo para redirección: company_id=%s plan_code=%s preapproval_id=%s mp_status=%s checkout_host=%s",
                company.id,
                plan_code,
                preapproval_id,
                remote_status,
                parsed_ai_checkout.hostname,
            )
        external_reference = (
            external_reference
            or str(response.get("external_reference") or "").strip()
            or str(AISubscriptionService._ai_prefs(company).get("mercadopago_external_reference") or "").strip()
        )
        if not external_reference:
            raise AISubscriptionError(
                "No se pudo guardar una referencia verificable para la autorización IA. No se redirigió a Mercado Pago."
            )
        session["ai_auto_checkout_preview"] = {
            "company_id": int(company.id),
            "preapproval_id": preapproval_id,
            "external_reference": external_reference,
            "plan_code": plan_code,
            "checkout_url": checkout_url,
        }
        return_url = url_for(
            "company_billing.subscription_portal",
            checkout="ai_created",
            ai_preapproval_id=preapproval_id,
            _anchor="payment-checkout",
        )
        if _wants_json_response():
            return jsonify({
                "success": True,
                "redirect_url": checkout_url,
                "return_url": return_url,
            })
        flash(
            "Checkout mensual IA listo. Mercado Pago se abre aparte; podés volver acá y cancelar si el cliente cambia de opinión.",
            "info",
        )
        return redirect(return_url)
    except AISubscriptionError as exc:
        db.session.rollback()
        if _wants_json_response():
            return jsonify({"success": False, "error": str(exc)}), 409
        flash(str(exc), "warning")
        return redirect(url_for(
            "company_billing.subscription_portal",
            checkout="ai_created",
            ai_preapproval_id=existing_preapproval_id or None,
            _anchor="payment-checkout",
        ))
    except (RuntimeError, ValueError) as exc:
        db.session.rollback()
        current_app.logger.exception("Error creando suscripción IA Mercado Pago: %s", exc)
        return _checkout_error_response(f"No se pudo iniciar la suscripción IA: {exc}", url_for("ai_agents.agent", agent="planes"), status_code=500)


@bp.route("/subscription/ai-agent/qr/cancel", methods=["POST"])
@company_admin_required
def cancel_ai_qr_checkout():
    """Cancel a one-time AI QR checkout without touching any AI or standard subscription."""
    from app import Company, Payment, db
    from services.billing_notification_service import NotificationService

    company = Company.query.filter_by(id=getattr(current_user, "company_id", None)).first_or_404()
    payment_id = request.form.get("payment_record_id", type=int)
    payment = Payment.query.filter_by(
        id=payment_id,
        company_id=company.id,
        provider="mercadopago_ai_qr",
    ).first()
    if payment is None:
        flash("El checkout QR ya no está disponible.", "warning")
        return redirect(url_for("company_billing.subscription_portal", _anchor="planes-ia"))

    status = str(payment.status or "").strip().lower()
    if status == "approved":
        flash("El pago ya fue aprobado. No hace falta cancelar el checkout.", "info")
        return redirect(url_for("company_billing.subscription_portal", _anchor="historial-pagos"))
    if status not in {"pending", "in_process", "authorized"}:
        flash("Este checkout QR ya fue cancelado o finalizado.", "info")
        return redirect(url_for("company_billing.subscription_portal", _anchor="planes-ia"))

    try:
        payment.status = "cancelled"
        NotificationService.record_event(
            db.session,
            company_id=company.id,
            payment_id=payment.id,
            event="ai_qr_checkout_cancelled_by_user",
            detail="El usuario canceló el checkout QR manual IA; no se activó ni modificó ninguna suscripción.",
            source="portal",
            status="cancelled",
            event_id=f"ai-qr-cancel:{payment.id}",
            payload={"payment_record_id": payment.id, "plan_code": _ai_qr_plan_code(payment)},
            user_id=current_user.id,
        )
        preview = session.get("mp_checkout_preview")
        if isinstance(preview, dict) and int(preview.get("payment_record_id") or 0) == payment.id:
            session.pop("mp_checkout_preview", None)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "No se pudo cancelar checkout QR IA company_id=%s payment_record_id=%s",
            company.id,
            payment.id,
        )
        flash("No se pudo cancelar el checkout. Tu suscripción no fue modificada; intentá nuevamente.", "danger")
        return redirect(url_for(
            "company_billing.subscription_portal",
            ai_qr_payment_id=payment.id,
            _anchor="payment-checkout",
        ))

    flash("Checkout QR cancelado. No se activó ningún plan y ya podés elegir otra modalidad.", "success")
    return redirect(url_for("company_billing.subscription_portal", _anchor="planes-ia"))


@bp.route("/subscription/ai-agent/cancel", methods=["POST"])
@company_admin_required
def cancel_ai_subscription():
    from app import Company, db
    from services.ai_agent.subscription_service import AISubscriptionService

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    from_checkout = request.form.get("from_checkout") == "1"
    if request.form.get("confirm_ai_cancel") != "1":
        message = "Confirmá explícitamente la cancelación de la suscripción IA. Esta acción no afecta tu suscripción StockArMobile."
        if _wants_json_response():
            return jsonify({"success": False, "error": message}), 400
        flash(message, "warning")
        return redirect(url_for("company_billing.subscription_portal", _anchor="suscripcion-ia"))

    ai_status = AISubscriptionService.get_status(company)
    current_status = str(ai_status.get("status") or "").strip().upper()
    current_origin = str(ai_status.get("origin") or "").strip().upper()
    checkout_method = str(ai_status.get("checkout_method") or "").strip().lower()
    preapproval_id = str(ai_status.get("mercadopago_preapproval_id") or "").strip()
    if current_status not in {"ACTIVA", "PENDIENTE", "TRIAL", "SUSPENDIDA"}:
        message = "No hay una suscripción IA activa o pendiente para cancelar."
        if _wants_json_response():
            return jsonify({"success": False, "error": message}), 400
        flash(message, "warning")
        return redirect(url_for("company_billing.subscription_portal", _anchor="suscripcion-ia"))

    try:
        if (
            current_status == "PENDIENTE"
            and current_origin == "MERCADO_PAGO"
            and checkout_method == "automatic"
            and preapproval_id
        ):
            # A pending authorization is a checkout, not a live paid contract.
            # Verify/cancel it remotely, then restore any previous IA trial/access
            # snapshot. The standard StockArMobile subscription remains untouched.
            result = AISubscriptionService.cancel_pending_checkout(
                company,
                admin_user_id=current_user.id,
                reason="tenant_cancelled_pending_ai_monthly_checkout",
            )
            db.session.commit()
            current_ai = AISubscriptionService._ai_prefs(company)
            for session_key in ("ai_auto_checkout_preview", "mp_checkout_preview"):
                preview = session.get(session_key)
                if isinstance(preview, dict) and str(preview.get("preapproval_id") or "") == preapproval_id:
                    session.pop(session_key, None)

            if (
                str(result.get("status") or "").upper() == "ACTIVA"
                and str(result.get("origin") or "").upper() == "MERCADO_PAGO"
                and str(result.get("mercadopago_status") or "").lower() in {"cancelled", "canceled"}
                and str(current_ai.get("mercadopago_preapproval_id") or "") == preapproval_id
            ):
                message = (
                    "Mercado Pago ya había autorizado la suscripción IA. Se canceló la renovación y se conserva "
                    "el acceso hasta el vencimiento correspondiente. StockArMobile no fue modificado."
                )
            elif str(result.get("status") or "").upper() in {"ACTIVA", "TRIAL"}:
                message = (
                    "Checkout mensual IA cancelado. Se restauró tu plan IA anterior y podés elegir otra modalidad. "
                    "Tu suscripción StockArMobile no fue modificada."
                )
            else:
                message = (
                    "Checkout mensual IA cancelado. El nuevo plan no se activó y ya podés elegir otra modalidad. "
                    "Tu suscripción StockArMobile no fue modificada."
                )
        else:
            result = AISubscriptionService.cancel(
                company,
                admin_user_id=current_user.id,
                reason="tenant_explicit_cancel",
            )
            db.session.commit()
            for session_key in ("ai_auto_checkout_preview", "mp_checkout_preview"):
                preview = session.get(session_key)
                if isinstance(preview, dict) and preapproval_id and str(preview.get("preapproval_id") or "") == preapproval_id:
                    session.pop(session_key, None)
            message = "Suscripción IA cancelada. Tu suscripción StockArMobile no fue modificada."
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Error cancelando suscripción IA: %s", exc)
        message = f"No se pudo cancelar la suscripción IA: {exc}"
        if _wants_json_response():
            return jsonify({"success": False, "error": message}), 500
        flash(message, "danger")
        return redirect(url_for(
            "company_billing.subscription_portal",
            ai_preapproval_id=preapproval_id or None,
            _anchor="payment-checkout" if from_checkout else "suscripcion-ia",
        ))

    if _wants_json_response():
        return jsonify({"success": True, "message": message})
    flash(message, "success")
    return redirect(
        url_for(
            "company_billing.subscription_portal",
            _anchor="payment-checkout" if from_checkout else "suscripcion-ia",
        )
    )


@bp.route("/subscription/mercadopago/create", methods=["POST"])
@company_admin_required
def create_mercadopago_subscription():
    from flask import session
    from app import Company, Subscription, db
    from services.mercadopago_subscription_service import MercadoPagoSubscriptionService

    company_id = getattr(current_user, "company_id", None)
    # Serialize standard checkout attempts for this tenant as well; the AI plan
    # uses the same company row only as a lock, never as shared subscription state.
    company = Company.query.filter_by(id=company_id).with_for_update().first_or_404()
    plan_id = request.form.get("plan_id", type=int)
    plan = PlanService.get_plan(plan_id=plan_id) if plan_id else None
    if plan is None:
        subscription = SubscriptionService.active_subscription_for_company(company.id)
        plan = getattr(subscription, "plan", None) if subscription else None
    if plan is None:
        message = "Seleccioná un plan pago antes de activar la suscripción automática."
        current_app.logger.warning(
            "Checkout recurrente rechazado por falta de plan: company_id=%s submitted_plan_id=%s",
            company.id,
            plan_id,
        )
        return _checkout_error_response(
            message,
            url_for("company_billing.subscription_portal", _anchor="planes-disponibles"),
            status_code=400,
        )

    # The payment-method shortcut at the bottom of the portal used to fall back
    # to the active Trial plan (id=1, ARS 0) when no plan_id was submitted. That
    # reached the route but could never create a valid preapproval, so users
    # were silently bounced back to the portal. Only explicit paid commercial
    # plans are eligible for a recurring authorization.
    if float(plan.price or 0) <= 0:
        message = (
            "El período de prueba no admite cobros automáticos. Elegí un plan pago en la tabla de planes "
            "y tocá “Suscripción mensual automática”."
        )
        current_app.logger.warning(
            "Checkout recurrente bloqueado para plan no cobrable: company_id=%s plan_id=%s plan_code=%s price=%s",
            company.id,
            getattr(plan, "id", None),
            getattr(plan, "code", None),
            getattr(plan, "price", None),
        )
        return _checkout_error_response(
            message,
            url_for("company_billing.subscription_portal", _anchor="planes-disponibles"),
            status_code=400,
        )

    pending_standard_subscription = _pending_paid_plan_change(company.id)
    checkout_subscription = pending_standard_subscription or SubscriptionService.active_subscription_for_company(company.id)
    locked_checkout_method = _standard_checkout_method(company, checkout_subscription)
    if (
        locked_checkout_method
        and locked_checkout_method != "automatic"
        and (
            pending_standard_subscription is not None
            or (checkout_subscription is not None and checkout_subscription.plan_id == plan.id)
        )
    ):
        message = "Ya elegiste pagar este cambio de plan con QR. Completá o cancelá ese checkout antes de activar la suscripción mensual."
        if _wants_json_response():
            return jsonify({"success": False, "error": message}), 409
        flash(message, "warning")
        return redirect(url_for(
            "company_billing.subscription_portal",
            checkout_subscription_id=checkout_subscription.id if pending_standard_subscription else None,
            _anchor="payment-checkout" if pending_standard_subscription else "planes-disponibles",
        ))

    try:
        pending_plan = _pending_paid_plan_change(company.id)
        replaced_pending_id = _supersede_pending_paid_plan_change(
            db.session,
            company=company,
            pending_subscription=pending_plan,
            target_plan=plan,
            user_id=current_user.id,
            origin="mercadopago_subscription",
        )
        current_subscription = SubscriptionService.active_subscription_for_company(company.id)
        if pending_plan is not None and pending_plan.plan_id == plan.id:
            subscription = pending_plan
        elif current_subscription is None or current_subscription.plan_id != plan.id:
            # Do not reuse a deterministic key across separate checkout attempts.
            # Old completed command rows can outlive their target subscription (the FK
            # is nullable), causing run_command() to replay a result with subscription_id=None.
            # Each explicit attempt gets its own key; retries after a subscription exists reuse
            # the pending subscription above rather than creating a second one.
            command = SubscriptionService.ChangePlanCommand(
                company_id=company.id,
                plan_id=plan.id,
                actor_user_id=current_user.id,
                actor_role=getattr(current_user, "role", None),
                origin="mercadopago_subscription",
                ip_address=request.remote_addr,
                idempotency_key=(
                    f"mp-auto-plan:{company.id}:{getattr(current_subscription, 'id', 0)}:"
                    f"{replaced_pending_id or 0}:{plan.id}:{current_user.id}:{uuid.uuid4().hex}"
                ),
            )
            result = SubscriptionService.run_command(db.session, command)
            subscription = (
                db.session.get(Subscription, result.subscription_id)
                if result.subscription_id is not None
                else None
            )
            if subscription is None:
                # Defensive recovery for incomplete/legacy idempotency records:
                # do not strand the payer on a stale command result.
                current_app.logger.warning(
                    "Checkout recurrente recibió un resultado sin suscripción recuperable; se reintentará con una clave nueva. company_id=%s plan_id=%s",
                    company.id,
                    plan.id,
                )
                command.idempotency_key = (
                    f"mp-auto-plan-retry:{company.id}:{plan.id}:{current_user.id}:{uuid.uuid4().hex}"
                )
                result = SubscriptionService.run_command(db.session, command)
                subscription = (
                    db.session.get(Subscription, result.subscription_id)
                    if result.subscription_id is not None
                    else None
                )
        else:
            subscription = current_subscription

        if subscription is None:
            raise RuntimeError("No se pudo obtener la suscripción de StockArMobile.")

        pending_qr_payments = Payment.query.filter(
            Payment.company_id == company.id,
            Payment.provider == "mercadopago_branch_vendor_qr",
            Payment.status.in_(("pending", "in_process", "authorized")),
        ).all()
        for candidate in pending_qr_payments:
            parts = parse_external_reference(candidate.external_reference)
            if parts.get("license_id") == str(license_row.id):
                raise ValueError(
                    "Esta sucursal ya tiene un QR pendiente. Cancelalo o esperá su confirmación antes de iniciar el pago mensual."
                )

        payer_email = (getattr(current_user, "email", None) or getattr(company, "contact_email", None) or "").strip()
        config = load_billing_config()
        current_app.logger.info(
            "Iniciando checkout recurrente estándar: company_id=%s plan_id=%s mode=%s token_configured=%s",
            company.id, plan.id, config.mode, bool(config.access_token),
        )
        from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

        # Give the payer a return URL specific to the standard product and the
        # exact local subscription. The AI subscription uses a different marker
        # and is reconciled independently on return.
        back_parts = urlsplit(config.success_url)
        back_query = dict(parse_qsl(back_parts.query, keep_blank_values=True))
        back_query.update({
            "mp_subscription_return": "standard",
            "mp_subscription_id": str(subscription.id),
        })
        subscription_back_url = urlunsplit((
            back_parts.scheme,
            back_parts.netloc,
            back_parts.path,
            urlencode(back_query),
            back_parts.fragment,
        ))
        response = MercadoPagoSubscriptionService.create(
            db_session=db.session,
            company=company,
            subscription=subscription,
            plan=plan,
            payer_email=payer_email,
            notification_url=config.notification_url,
            back_url=subscription_back_url,
        )
        if str(response.get("status") or "").strip().lower() == "authorized":
            # Mercado Pago may omit init_point once an existing authorization
            # is complete. Reconcile local state rather than trying to redirect
            # back into checkout or creating a second preapproval.
            MercadoPagoSubscriptionService.sync_preapproval(db_session=db.session, preapproval=response)
            db.session.commit()
            flash("La suscripción mensual de StockArMobile ya está autorizada y quedó sincronizada.", "success")
            return redirect(url_for("company_billing.subscription_portal", mp_subscription_return="standard"))
        checkout_url = str(response.get("init_point") or "").strip()
        if not checkout_url:
            db.session.rollback()
            raise RuntimeError("Mercado Pago creó o devolvió una suscripción sin enlace de autorización (init_point).")
        from urllib.parse import urlparse
        parsed_checkout = urlparse(checkout_url)
        allowed_checkout_hosts = {
            "www.mercadopago.com", "mercadopago.com", "sandbox.mercadopago.com",
            "www.mercadopago.com.ar", "mercadopago.com.ar", "sandbox.mercadopago.com.ar",
            "www.mercadopago.com.br", "www.mercadopago.com.mx", "www.mercadopago.cl",
            "www.mercadopago.com.co", "www.mercadopago.com.uy", "www.mercadopago.com.pe",
        }
        if current_app.testing and parsed_checkout.hostname == "mp.test":
            allowed_checkout_hosts.add("mp.test")
        if parsed_checkout.scheme != "https" or parsed_checkout.hostname not in allowed_checkout_hosts:
            current_app.logger.error(
                "Mercado Pago devolvió dominio de checkout inesperado: %s",
                parsed_checkout.hostname or "invalid-url",
            )
            raise RuntimeError("Mercado Pago devolvió un enlace de autorización no reconocido. No se redirigió por seguridad.")
        db.session.commit()
        current_app.logger.info(
            "Checkout suscripción automática StockArMobile creado: company_id=%s subscription_id=%s plan_id=%s preapproval_id=%s",
            company.id,
            subscription.id,
            plan.id,
            response.get("id"),
        )
        preapproval_id = str(response.get("id") or "").strip()
        session["standard_auto_checkout_preview"] = {
            "company_id": int(company.id),
            "subscription_id": int(subscription.id),
            "preapproval_id": preapproval_id,
            "checkout_url": checkout_url,
        }
        return_url = url_for(
            "company_billing.subscription_portal",
            checkout="created",
            checkout_subscription_id=subscription.id,
            _anchor="payment-checkout",
        )
        if _wants_json_response():
            return jsonify({
                "success": True,
                "redirect_url": checkout_url,
                "return_url": return_url,
            })
        flash(
            "Checkout mensual listo. Mercado Pago se abre aparte; podés volver acá y cancelar si el cliente cambia de opinión.",
            "info",
        )
        return redirect(return_url)
    except ValueError as exc:
        db.session.rollback()
        pending_plan = locals().get("pending_plan")
        pending_preview = (
            _persisted_checkout_preview(company, subscription_id=pending_plan.id)
            if pending_plan is not None
            else None
        )
        target = url_for("company_billing.subscription_portal")
        if pending_preview is not None and pending_preview.get("status") == "pending":
            target = url_for(
                "company_billing.subscription_portal",
                checkout="created",
                checkout_subscription_id=pending_plan.id,
                checkout_preference_id=pending_preview.get("preference_id"),
                _anchor="payment-checkout",
            )
        if _wants_json_response():
            return jsonify({"success": False, "error": str(exc)}), 409
        flash(str(exc), "warning")
        return redirect(target)
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Error creando suscripción automática Mercado Pago: %s", exc)
        return _checkout_error_response(f"No se pudo iniciar la suscripción automática: {exc}", url_for("company_billing.subscription_portal"), status_code=500)


@bp.route("/subscription/change", methods=["POST"])
@company_admin_required
def subscription_change_confirm():
    from app import Company, Subscription, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    # Serialize QR plan changes at the tenant boundary so simultaneous submits
    # see the pending checkout created by the first request.
    company = Company.query.filter_by(id=company_id).with_for_update().first_or_404()

    plan_id = request.form.get("plan_id", type=int)
    plan = PlanService.get_plan(plan_id=plan_id)
    if plan is None:
        flash("Plan no encontrado.", "danger")
        return redirect(url_for("company_billing.subscription_portal"))

    pending_plan = _pending_paid_plan_change(company.id)
    checkout_subscription = pending_plan or SubscriptionService.active_subscription_for_company(company.id)
    locked_checkout_method = _standard_checkout_method(company, checkout_subscription)
    if pending_plan is not None and locked_checkout_method and locked_checkout_method != "qr":
        flash(
            "Ya elegiste la suscripción mensual para este cambio de plan. Continuá o cancelá ese checkout antes de elegir QR.",
            "warning",
        )
        return redirect(url_for(
            "company_billing.subscription_portal",
            selected_plan_id=plan.id,
            _anchor="plan-change-confirmation",
        ))
    replaced_pending_id = None
    if pending_plan is not None and pending_plan.plan_id != plan.id:
        try:
            replaced_pending_id = _supersede_pending_paid_plan_change(
                db.session,
                company=company,
                pending_subscription=pending_plan,
                target_plan=plan,
                user_id=current_user.id,
                origin="portal_confirm",
            )
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "warning")
            return redirect(url_for(
                "company_billing.subscription_portal",
                checkout="created",
                checkout_subscription_id=pending_plan.id,
                _anchor="payment-checkout",
            ))
        except RuntimeError:
            db.session.rollback()
            current_app.logger.exception(
                "No se pudo verificar el checkout pendiente antes de cambiar el plan company_id=%s subscription_id=%s",
                company.id,
                pending_plan.id,
            )
            flash("No se pudo verificar el checkout anterior. No se modificó tu plan; intentá nuevamente más tarde.", "danger")
            return redirect(url_for(
                "company_billing.subscription_portal",
                checkout="created",
                checkout_subscription_id=pending_plan.id,
                _anchor="payment-checkout",
            ))
        pending_plan = None

    current_subscription = SubscriptionService.active_subscription_for_company(company.id)

    command_result = None
    subscription = pending_plan if pending_plan is not None else None
    try:
        if subscription is None:
            # A legacy deterministic idempotency key can point to a completed command
            # whose subscription was later removed. Use a unique key for this new user
            # action, but honor an explicitly supplied request key on the first attempt.
            request_command_key = (request.form.get("idempotency_key") or "").strip()
            attempt_key = request_command_key or (
                f"portal-change:{company.id}:{getattr(current_subscription, 'id', 0)}:"
                f"{replaced_pending_id or 0}:{plan.id}:{current_user.id}:attempt:{uuid.uuid4().hex}"
            )
            change_command = SubscriptionService.ChangePlanCommand(
                company_id=company.id,
                plan_id=plan.id,
                actor_user_id=current_user.id,
                actor_role=getattr(current_user, "role", None),
                origin="portal_confirm",
                ip_address=request.remote_addr,
                idempotency_key=attempt_key,
            )
            command_result = SubscriptionService.run_command(db.session, change_command)
            subscription = (
                Subscription.query.filter_by(
                    id=command_result.subscription_id,
                    company_id=company.id,
                ).first()
                if command_result.subscription_id is not None
                else None
            )
            if subscription is None:
                # Recover from a legacy/stale completed command result without changing
                # the plan already in force or reusing the broken command key.
                current_app.logger.warning(
                    "Checkout QR recibió un resultado sin suscripción recuperable; se reintentará con una clave nueva. company_id=%s plan_id=%s",
                    company.id,
                    plan.id,
                )
                change_command.idempotency_key = (
                    f"portal-change-retry:{company.id}:{plan.id}:{current_user.id}:{uuid.uuid4().hex}"
                )
                command_result = SubscriptionService.run_command(db.session, change_command)
                subscription = (
                    Subscription.query.filter_by(
                        id=command_result.subscription_id,
                        company_id=company.id,
                    ).first()
                    if command_result.subscription_id is not None
                    else None
                )
        if subscription is None:
            raise RuntimeError("No se pudo recuperar la suscripción creada por el comando.")

        if float(plan.price or 0) > 0:
            # Keep the old subscription operational while the new paid plan is pending.
            db.session.commit()
            payload = BillingService().create_checkout_for_plan(
                db_session=db.session,
                company=company,
                plan=plan,
                user=current_user,
                subscription=subscription,
            )
            preference = payload["preference"]
            checkout_url = preference.get("init_point") or preference.get("sandbox_init_point")
            if not checkout_url:
                raise RuntimeError("Mercado Pago no devolvió URL de checkout.")
            db.session.commit()
            record_audit(
                action="subscription_change_checkout_created",
                entity="subscription",
                entity_id=subscription.id,
                detail=f"Checkout pendiente para plan {plan.code or plan.name}; se conserva el plan anterior hasta el pago aprobado.",
            )
            db.session.commit()
        else:
            ReferralService.create_commission_for_sale(
                db.session,
                company_id=company.id,
                subscription=subscription,
                payment=None,
                plan=plan,
            )
            record_audit(
                action="subscription_change_confirmed",
                entity="subscription",
                entity_id=subscription.id,
                detail=f"Cambio confirmado a plan {plan.code or plan.name}",
            )
            db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "warning")
        return redirect(url_for("company_billing.subscription_portal", selected_plan_id=plan.id, _anchor="planes-disponibles"))
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Error confirmando cambio de plan: %s", exc)
        if float(plan.price or 0) > 0 and subscription is not None:
            flash("No se pudo generar el checkout. Tu plan actual sigue activo y el nuevo quedó pendiente para reintentar.", "warning")
            return redirect(url_for("company_billing.subscription_portal", selected_plan_id=plan.id, _anchor="planes-disponibles"))
        flash("No se pudo confirmar el cambio de plan. No se aplicaron cambios.", "danger")
        return redirect(url_for("company_billing.subscription_portal"))

    if float(plan.price or 0) <= 0:
        flash("Plan actualizado correctamente.", "success")
        return redirect(url_for("company_billing.subscription_portal"))

    _remember_standard_qr_checkout(company, subscription, preference)
    if replaced_pending_id:
        flash(
            "Checkout anterior reemplazado. Usá solamente el nuevo QR; si el pago anterior llega a aprobarse, se solicitará su reembolso.",
            "warning",
        )
    else:
        flash("Checkout generado correctamente. Escaneá el QR o continuá con el botón de pago.", "info")
    return redirect(url_for(
        "company_billing.subscription_portal",
        checkout="created",
        checkout_subscription_id=subscription.id,
        checkout_preference_id=preference.get("id"),
        _anchor="payment-checkout",
    ))


@bp.route("/subscription/checkout/cancel", methods=["POST"])
@company_admin_required
def cancel_checkout():
    """Cancela solo el checkout pendiente sin cancelar una suscripción ya paga."""
    from app import Company, PaymentHistory, Subscription, db, record_audit
    from services.billing_notification_service import NotificationService
    from services.subscription_service import SubscriptionCommandError

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    subscription_id = request.form.get("subscription_id", type=int)
    subscription = (
        Subscription.query
        .filter_by(id=subscription_id, company_id=company.id)
        .first()
        if subscription_id
        else None
    )
    if subscription is None:
        flash("El checkout ya no está disponible.", "warning")
        return redirect(url_for("company_billing.subscription_portal"))

    metadata = SubscriptionService._metadata_dict(subscription)
    checkout_method = str(metadata.get("checkout_method") or "").strip().lower()
    preapproval_id = str(metadata.get("mercadopago_preapproval_id") or "").strip()
    is_pending_plan_change = (
        subscription.status == SubscriptionService.STATE_PENDING_PAYMENT
        and bool(metadata.get("pending_plan_change"))
    )
    is_qr_checkout = checkout_method == "qr"
    is_auto_checkout = checkout_method == "automatic" and bool(preapproval_id)

    if not (is_pending_plan_change or is_qr_checkout or is_auto_checkout):
        flash("No hay un checkout pendiente para cancelar en este momento.", "info")
        return redirect(url_for("company_billing.subscription_portal", _anchor="payment-checkout"))

    try:
        from app import utcnow

        remote_status = ""
        if is_auto_checkout:
            # Cancel the remote preapproval first. A local flag alone would still
            # leave a pending Mercado Pago authorization open in another tab.
            from services.mercadopago_service import MercadoPagoService
            from services.mercadopago_subscription_service import MercadoPagoSubscriptionService

            mp_service = MercadoPagoService()
            remote = mp_service.get_preapproval(preapproval_id)
            ref_parts = WebhookService._external_reference_parts(
                str(remote.get("external_reference") or "")
            )
            if (
                str(remote.get("id") or "").strip() != preapproval_id
                or ref_parts.get("flow") != MercadoPagoSubscriptionService.FLOW
                or str(ref_parts.get("company_id") or "") != str(company.id)
                or str(ref_parts.get("subscription_id") or "") != str(subscription.id)
            ):
                raise RuntimeError(
                    "No se pudo verificar que la autorización mensual pertenezca a este checkout. No se modificó la suscripción."
                )
            remote_status = str(remote.get("status") or "").strip().lower()
            if remote_status in {"pending", "in_process", "paused", "authorized"}:
                cancelled_remote = mp_service.cancel_preapproval(preapproval_id)
                if str(cancelled_remote.get("id") or preapproval_id).strip() != preapproval_id:
                    raise RuntimeError("Mercado Pago devolvió una autorización distinta al cancelar el checkout.")
                remote_status = str(cancelled_remote.get("status") or "cancelled").strip().lower()
            if remote_status not in {"cancelled", "canceled", "expired", "rejected"}:
                raise RuntimeError(
                    f"Mercado Pago no confirmó la cancelación de la autorización mensual (estado: {remote_status or 'desconocido'})."
                )

        if is_pending_plan_change:
            SubscriptionService.run_command(
                db.session,
                SubscriptionService.CancelSubscriptionCommand(
                    company_id=company.id,
                    subscription_id=subscription.id,
                    actor_user_id=current_user.id,
                    actor_role=getattr(current_user, "role", None),
                    origin="portal_checkout_cancel",
                    idempotency_key=f"checkout-cancel:{company.id}:{subscription.id}:{current_user.id}",
                    cancel_at_period_end=False,
                ),
            )

        # Cancel a pending plan-change row without touching the current subscription.
        # When the customer authorized automatic billing on the same active row,
        # restore its exact pre-checkout renewal flags instead of leaving the paid
        # plan silently changed by a cancelled attempt.
        previous_renewal_enabled = metadata.get("checkout_previous_renewal_enabled")
        previous_auto_renew = metadata.get("checkout_previous_auto_renew")
        previous_cancel_at_period_end = metadata.get("checkout_previous_cancel_at_period_end")
        if is_auto_checkout:
            if is_pending_plan_change:
                subscription.auto_renew = False
                subscription.renewal_enabled = False
                subscription.cancel_at_period_end = False
            else:
                if isinstance(previous_renewal_enabled, bool):
                    subscription.renewal_enabled = previous_renewal_enabled
                if isinstance(previous_auto_renew, bool):
                    subscription.auto_renew = previous_auto_renew
                if isinstance(previous_cancel_at_period_end, bool):
                    subscription.cancel_at_period_end = previous_cancel_at_period_end

        restored_auto_renew = (
            previous_auto_renew
            if is_auto_checkout and not is_pending_plan_change and isinstance(previous_auto_renew, bool)
            else (False if is_auto_checkout else metadata.get("auto_renew"))
        )
        SubscriptionService._set_metadata(
            subscription,
            {
                "checkout_method": None,
                "checkout_cancelled": True,
                "checkout_cancelled_at": utcnow().isoformat(),
                "checkout_cancelled_by_user_id": current_user.id,
                "pending_plan_change": False if is_pending_plan_change else metadata.get("pending_plan_change"),
                "mercadopago_status": remote_status if is_auto_checkout else metadata.get("mercadopago_status"),
                "auto_renew": restored_auto_renew,
                "checkout_previous_renewal_enabled": None if is_auto_checkout else metadata.get("checkout_previous_renewal_enabled"),
                "checkout_previous_auto_renew": None if is_auto_checkout else metadata.get("checkout_previous_auto_renew"),
                "checkout_previous_cancel_at_period_end": None if is_auto_checkout else metadata.get("checkout_previous_cancel_at_period_end"),
            },
        )
        if is_auto_checkout:
            preview = session.get("standard_auto_checkout_preview")
            if isinstance(preview, dict) and int(preview.get("subscription_id") or 0) == subscription.id:
                session.pop("standard_auto_checkout_preview", None)
        NotificationService.record_event(
            db.session,
            company_id=company.id,
            subscription_id=subscription.id,
            event="checkout_cancelled_by_user",
            detail="El usuario canceló el checkout pendiente; la suscripción vigente no fue modificada.",
            source="portal",
            status="cancelled",
            event_id=f"checkout-cancel:{company.id}:{subscription.id}:{current_user.id}",
            payload={"checkout_method": checkout_method, "pending_plan_change": is_pending_plan_change},
            user_id=current_user.id,
        )
        record_audit(
            action="subscription_checkout_cancel",
            entity="subscription",
            entity_id=subscription.id,
            detail=f"Checkout {checkout_method or 'pendiente'} cancelado por el usuario.",
        )
        db.session.commit()
        flash(
            "Checkout cancelado en Mercado Pago. Tu plan vigente se mantiene y ya podés elegir otra modalidad o cambiar de plan."
            if is_auto_checkout
            else "Checkout cancelado. Ya podés elegir otra modalidad o cambiar de plan.",
            "success",
        )
    except SubscriptionCommandError as exc:
        db.session.rollback()
        flash(str(exc), "warning")
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Error cancelando checkout company_id=%s subscription_id=%s: %s", company.id, subscription.id, exc)
        flash("No se pudo cancelar el checkout. No se aplicaron cambios.", "danger")

    return redirect(url_for("company_billing.subscription_portal", _anchor="payment-checkout"))


@bp.route("/subscription/cancel", methods=["POST"])
@company_admin_required
def cancel_subscription():
    from app import db, record_audit

    company_id = getattr(current_user, "company_id", None)
    subscription = SubscriptionService.active_subscription_for_company(company_id)
    if subscription is None:
        flash("No hay suscripción activa.", "warning")
        return redirect(url_for("company_billing.subscription_portal"))
    metadata = SubscriptionService._metadata_dict(subscription)
    preapproval_id = str(metadata.get("mercadopago_preapproval_id") or "").strip()
    try:
        # BillingService performs and verifies the remote cancellation before it
        # changes the local renewal flags. Avoid a second unverified MP request here.
        BillingService.cancel_subscription(db.session, subscription=subscription, user_id=current_user.id)
        record_audit(action="subscription_cancel", entity="subscription", entity_id=subscription.id, detail="Cancelacion de suscripcion solicitada" + (" en Mercado Pago" if preapproval_id else ""))
        db.session.commit()
        flash("La suscripción automática de Mercado Pago fue cancelada correctamente." if preapproval_id else "La suscripción se cancelará al finalizar el período actual.", "success")
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Error cancelando suscripción Mercado Pago: %s", exc)
        flash("No se pudo cancelar la suscripción automática en Mercado Pago. No se aplicaron cambios.", "danger")
    return redirect(url_for("company_billing.subscription_portal"))


@bp.route("/subscription/reactivate", methods=["POST"])
@company_admin_required
def reactivate_subscription():
    from app import db, record_audit

    company_id = getattr(current_user, "company_id", None)
    subscription = SubscriptionService.active_subscription_for_company(company_id)
    if subscription is None:
        flash("No hay suscripción para reactivar.", "warning")
        return redirect(url_for("company_billing.subscription_portal"))
    try:
        # All provider-state decisions are centralized in BillingService. A
        # pending/replacement preapproval must send the payer to MP instead of
        # falsely reporting that the subscription is active.
        BillingService.reactivate_subscription(db.session, subscription=subscription, user_id=current_user.id)
        metadata_after = SubscriptionService._metadata_dict(subscription)
        reactivation_url = str(metadata_after.get("mercadopago_reactivation_init_point") or "").strip()
        if reactivation_url:
            from urllib.parse import urlparse
            parsed = urlparse(reactivation_url)
            host = (parsed.hostname or "").lower()
            if parsed.scheme != "https" or not (
                host == "mercadopago.com"
                or host.endswith(".mercadopago.com")
                or host == "mercadopago.com.ar"
                or host.endswith(".mercadopago.com.ar")
            ):
                raise RuntimeError("Mercado Pago no devolvió un enlace de autorización confiable.")
            record_audit(
                action="subscription_reactivation_authorization_pending",
                entity="subscription",
                entity_id=subscription.id,
                detail="El cliente debe completar una autorización pendiente de Mercado Pago.",
            )
            db.session.commit()
            return redirect(reactivation_url)

        record_audit(action="subscription_reactivate", entity="subscription", entity_id=subscription.id, detail="Renovacion automatica reactivada" + (" en Mercado Pago" if metadata_after.get("mercadopago_preapproval_id") else ""))
        db.session.commit()
        flash("Renovación automática reactivada y confirmada.", "success")
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Error reactivando suscripción Mercado Pago: %s", exc)
        flash("No se pudo reactivar la suscripción automática en Mercado Pago.", "danger")
    return redirect(url_for("company_billing.subscription_portal"))


@bp.route("/payment-qr-settings", methods=["POST"])
@company_member_required
def payment_qr_settings():
    from app import db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)

    if getattr(current_user, "role", None) != "admin":
        flash("Solo el administrador puede modificar datos de la empresa.", "warning")
        return redirect(url_for("company_billing.company_settings", panel="company"))

    company.name = (request.form.get("name") or company.name or "").strip()[:160] or company.name
    company.legal_name = (request.form.get("legal_name") or "").strip()[:160] or None
    company.address = (request.form.get("address") or "").strip()[:255] or None
    company.province = (request.form.get("province") or "").strip()[:120] or None
    company.city = (request.form.get("city") or "").strip()[:120] or None
    company.postal_code = (request.form.get("postal_code") or "").strip()[:20] or None
    company.phone = (request.form.get("phone") or "").strip()[:40] or None
    company.whatsapp = (request.form.get("whatsapp") or "").strip()[:40] or None
    company.contact_email = (request.form.get("contact_email") or "").strip()[:160] or None
    company.website = (request.form.get("website") or "").strip()[:255] or None
    company.social_facebook = (request.form.get("social_facebook") or "").strip()[:255] or None
    company.social_instagram = (request.form.get("social_instagram") or "").strip()[:255] or None
    company.social_tiktok = (request.form.get("social_tiktok") or "").strip()[:255] or None
    company.social_youtube = (request.form.get("social_youtube") or "").strip()[:255] or None
    company.social_linkedin = (request.form.get("social_linkedin") or "").strip()[:255] or None
    company.logo = (request.form.get("logo") or "").strip()[:255] or None
    company.tax_id = (request.form.get("tax_id") or "").strip()[:50] or None
    company.payment_alias = (request.form.get("payment_alias") or "").strip() or None
    company.payment_cbu = (request.form.get("payment_cbu") or "").strip() or None
    company.payment_cvu = (request.form.get("payment_cvu") or "").strip() or None
    company.payment_qr_text = (request.form.get("payment_qr_text") or "").strip() or None
    company.payment_qr_url = (request.form.get("payment_qr_url") or "").strip() or None

    record_audit(action="company_settings_update", entity="company", entity_id=company.id, detail="Datos de Mi Empresa actualizados")

    if not any([company.payment_alias, company.payment_cbu, company.payment_cvu, company.payment_qr_text, company.payment_qr_url]):
        flash("Guardado. Agrega al menos un dato para generar el QR de cobro.", "warning")
    else:
        flash("Datos de cobro QR guardados correctamente.", "success")
    db.session.commit()
    return redirect(url_for("company_billing.company_settings"))


@bp.route("/company-logo/upload", methods=["POST"])
@company_admin_required
def company_logo_upload():
    from app import Company, db, record_audit

    # Este endpoint valida el límite específico del logo (3 MB). Elevamos
    # únicamente el límite de la request actual para que Flask/Werkzeug no
    # corte una carga ligeramente mayor antes de que podamos devolver el
    # mensaje controlado al usuario.
    try:
        current_limit = request.max_content_length
        required_limit = MAX_LOGO_SIZE_BYTES + (1 * 1024 * 1024)
        if current_limit is None or current_limit < required_limit:
            request.max_content_length = required_limit
    except (AttributeError, TypeError, ValueError):
        pass

    # El company_id se obtiene siempre del tenant autenticado, nunca del formulario/frontend.
    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)

    upload = request.files.get("logo_file")
    if upload is None or not (upload.filename or "").strip():
        flash("Selecciona un archivo de logo para subir.", "warning")
        return redirect(url_for("company_billing.company_settings", panel="company"))

    try:
        new_logo_path = _save_company_logo(upload, company.id)
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("company_billing.company_settings", panel="company"))

    try:
        new_logo_file = Path(current_app.static_folder or "") / new_logo_path[len("/static/"):]
        logo_bytes = new_logo_file.read_bytes()
    except (OSError, ValueError):
        flash("No se pudo guardar el logo de forma persistente.", "danger")
        _delete_company_logo_file(new_logo_path, company.id)
        return redirect(url_for("company_billing.company_settings", panel="company"))

    old_logo_path = company.logo
    token = secrets.token_urlsafe(24)
    while Company.query.filter_by(logo_public_token=token).first():
        token = secrets.token_urlsafe(24)

    company.logo_public_token = token
    company.logo_data = logo_bytes
    company.logo_mime_type = _logo_mime_type_from_path(new_logo_file)
    company.logo = f"/company-logo/{token}"
    record_audit(action="company_logo_upload", entity="company", entity_id=company.id, detail="Logo de la empresa actualizado y almacenado de forma persistente.")
    db.session.commit()
    _delete_company_logo_file(old_logo_path, company.id)

    flash("Logo actualizado correctamente.", "success")
    return redirect(url_for("company_billing.company_settings", panel="company"))


@bp.route("/company-logo/delete", methods=["POST"])
@company_admin_required
def company_logo_delete():
    from app import db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)

    old_logo_path = company.logo
    company.logo = None
    company.logo_data = None
    company.logo_mime_type = None
    company.logo_public_token = None
    record_audit(
        action="company_logo_delete",
        entity="company",
        entity_id=company.id,
        detail="Logo de la empresa eliminado de forma persistente (no afecta el logo de StockArmobile).",
    )
    db.session.commit()
    _delete_company_logo_file(old_logo_path, company.id)

    flash("Logo eliminado. Podés subir uno nuevo cuando quieras.", "success")
    return redirect(url_for("company_billing.company_settings", panel="company"))


@bp.route("/mercado-pago", methods=["POST"])
@company_admin_required
def mercado_pago_connect():
    from app import db, record_audit
    from services.mercadopago_oauth_service import MercadoPagoOAuthService

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    service = MercadoPagoOAuthService()
    oauth_ready, missing_vars = service.oauth_config_status()
    if not oauth_ready:
        detail = ", ".join(missing_vars) if missing_vars else "credenciales OAuth"
        flash(f"Faltan credenciales OAuth de Mercado Pago en el servidor: {detail}.", "danger")
        return redirect(url_for("company_billing.company_settings", panel="mercado-pago"))

    state = service.oauth_state()
    session_key = f"mp_oauth_state_{company.id}"
    session[session_key] = state
    session.modified = True
    redirect_uri = service.oauth_redirect_uri(service.default_oauth_redirect_uri())
    session[f"mp_oauth_redirect_uri_{company.id}"] = redirect_uri
    session.modified = True
    auth_url = service.build_authorization_url(state=state, redirect_uri=redirect_uri)
    current_app.logger.info(
        "Mercado Pago OAuth start: company_id=%s client_id=%s redirect_uri=%s state=%s auth_url=%s",
        company.id,
        service._client_id(),
        redirect_uri,
        state,
        auth_url,
    )
    record_audit(action="mercadopago_oauth_start", entity="company", entity_id=company.id, detail="Inicio de conexión OAuth con Mercado Pago")
    db.session.commit()
    return redirect(auth_url)


@bp.route("/mercado-pago/callback")
@company_admin_required
def mercado_pago_callback():
    from app import db, record_audit
    from services.mercadopago_oauth_service import MercadoPagoOAuthService

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    service = MercadoPagoOAuthService()

    error = request.args.get("error")
    if error:
        error_description = request.args.get("error_description") or ""
        current_app.logger.error(
            "Mercado Pago OAuth callback error: company_id=%s error=%s error_description=%s args=%s",
            company.id,
            error,
            error_description,
            dict(request.args),
        )
        flash(f"Mercado Pago rechazó la conexión: {error}", "danger")
        return redirect(url_for("company_billing.company_settings", panel="mercado-pago"))

    code = (request.args.get("code") or "").strip()
    state = (request.args.get("state") or "").strip()
    session_key = f"mp_oauth_state_{company.id}"
    expected_state = session.get(session_key)
    redirect_uri_session_key = f"mp_oauth_redirect_uri_{company.id}"
    redirect_uri = session.get(redirect_uri_session_key) or service.oauth_redirect_uri(service.default_oauth_redirect_uri())
    current_app.logger.info(
        "Mercado Pago OAuth callback received: company_id=%s code_present=%s state=%s expected_state=%s redirect_uri=%s args=%s",
        company.id,
        bool(code),
        state,
        expected_state,
        redirect_uri,
        dict(request.args),
    )
    if not code or not state or not expected_state or state != expected_state:
        current_app.logger.warning(
            "Mercado Pago OAuth state validation failed: company_id=%s code_present=%s received_state=%s expected_state=%s session_key=%s",
            company.id,
            bool(code),
            state,
            expected_state,
            session_key,
        )
        flash("La devolución OAuth no pudo validarse.", "danger")
        return redirect(url_for("company_billing.company_settings", panel="mercado-pago"))

    session.pop(session_key, None)
    session.pop(redirect_uri_session_key, None)
    try:
        token_payload = service.exchange_code(code=code, redirect_uri=redirect_uri)
        access_token = token_payload.get("access_token") or ""
        if not access_token:
            raise RuntimeError("Mercado Pago no devolvió access_token")
        profile = service.fetch_user_profile(access_token=access_token)
        connection = service.save_connection(company_id=company.id, token_payload=token_payload, profile=profile)
        current_app.logger.info(
            "Mercado Pago OAuth connected: company_id=%s mp_user_id=%s account_email=%s country=%s",
            company.id,
            connection.mp_user_id,
            connection.account_email,
            connection.country,
        )
        record_audit(action="mercadopago_oauth_connected", entity="company", entity_id=company.id, detail=f"Cuenta Mercado Pago conectada: {connection.account_email or connection.mp_user_id or 'sin email'}")
        db.session.commit()
        flash("Mercado Pago conectado correctamente.", "success")
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Error completando OAuth de Mercado Pago: %s", exc)
        flash("No se pudo completar la conexión con Mercado Pago.", "danger")
    return redirect(url_for("company_billing.company_settings", panel="mercado-pago"))


@bp.route("/mercado-pago/refresh", methods=["POST"])
@company_admin_required
def mercado_pago_refresh():
    from app import db, record_audit
    from services.mercadopago_oauth_service import MercadoPagoOAuthService

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    service = MercadoPagoOAuthService()
    try:
        connection = service.refresh_connection(company_id=company.id)
        record_audit(action="mercadopago_oauth_refresh", entity="company", entity_id=company.id, detail="Conexión Mercado Pago actualizada")
        db.session.commit()
        flash("Conexión de Mercado Pago actualizada correctamente.", "success")
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("No se pudo actualizar Mercado Pago: %s", exc)
        flash("No se pudo actualizar la conexión de Mercado Pago.", "danger")
    return redirect(url_for("company_billing.company_settings", panel="mercado-pago"))


@bp.route("/mercado-pago/test", methods=["POST"])
@company_admin_required
def mercado_pago_test():
    from app import db, record_audit
    from services.mercadopago_oauth_service import MercadoPagoOAuthService

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    service = MercadoPagoOAuthService()
    try:
        profile = service.test_connection(company_id=company.id)
        record_audit(action="mercadopago_oauth_test", entity="company", entity_id=company.id, detail=f"Prueba de conexión Mercado Pago OK: {profile.get('id')}")
        db.session.commit()
        flash("La conexión con Mercado Pago funciona correctamente.", "success")
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Error probando Mercado Pago: %s", exc)
        flash("La conexión con Mercado Pago falló.", "danger")
    return redirect(url_for("company_billing.company_settings", panel="mercado-pago"))


@bp.route("/mercado-pago/disconnect", methods=["POST"])
@company_admin_required
def mercado_pago_disconnect():
    from app import db, record_audit
    from services.mercadopago_oauth_service import MercadoPagoOAuthService

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    service = MercadoPagoOAuthService()
    try:
        service.disconnect(company_id=company.id)
        record_audit(action="mercadopago_oauth_disconnect", entity="company", entity_id=company.id, detail="Cuenta Mercado Pago desconectada")
        db.session.commit()
        flash("Cuenta de Mercado Pago desconectada.", "info")
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("No se pudo desconectar Mercado Pago: %s", exc)
        flash("No se pudo desconectar la cuenta de Mercado Pago.", "danger")
    return redirect(url_for("company_billing.company_settings", panel="mercado-pago"))


@bp.route("/mercado-pago/status")
@company_admin_required
def mercado_pago_status():
    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    summary = _mercadopago_connection_summary(company)
    for key in ["connected_at", "last_synced_at", "token_expires_at"]:
        value = summary.get(key)
        summary[key] = value.isoformat() if value else None
    return jsonify(summary)


@bp.route("/company-settings/cash/open", methods=["POST"])
@company_admin_required
def company_settings_cash_open():
    flash("La apertura y administración de cajas se realiza desde Caja y Tesorería.", "info")
    return redirect(url_for("cash.index"))


@bp.route("/company-settings/cash/close/<int:session_id>", methods=["POST"])
@company_admin_required
def company_settings_cash_close(session_id):
    flash("El cierre de caja se realiza desde la sesión correspondiente en Caja.", "info")
    return redirect(url_for("cash.index"))


@bp.route("/company-settings/cash/update/<int:session_id>", methods=["POST"])
@company_admin_required
def company_settings_cash_update(session_id):
    flash("Los importes de sesiones cerradas no se editan desde Mi Empresa. Utilizá los ajustes auditados de Caja.", "warning")
    return redirect(url_for("cash.index"))


@bp.route("/company-settings/pin/verify", methods=["POST"])
@company_member_required
def company_settings_pin_verify():
    from app import db, record_audit, utcnow
    from flask import session

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)

    if not company.business_pin_hash:
        flash("El PIN no esta configurado. Solicita al Super Administrador que lo asigne.", "warning")
        pending = session.get("stockarmobile_pending_branch_user_assignment")
        try:
            has_pending_assignment = (
                isinstance(pending, dict)
                and int(pending.get("company_id") or 0) == int(company.id)
                and int(pending.get("owner_user_id") or 0) == int(current_user.id)
            )
        except (TypeError, ValueError):
            has_pending_assignment = False
        return redirect(
            url_for("company_billing.company_settings", panel="branches")
            if has_pending_assignment
            else url_for("company_billing.company_settings")
        )

    remaining = CompanySecurityService.remaining_block_seconds(company, now=utcnow())
    if remaining > 0:
        flash(f"Acceso bloqueado temporalmente. Intenta en {remaining} segundos.", "danger")
        pending = session.get("stockarmobile_pending_branch_user_assignment")
        try:
            has_pending_assignment = (
                isinstance(pending, dict)
                and int(pending.get("company_id") or 0) == int(company.id)
                and int(pending.get("owner_user_id") or 0) == int(current_user.id)
            )
        except (TypeError, ValueError):
            has_pending_assignment = False
        return redirect(
            url_for("company_billing.company_settings", panel="branches")
            if has_pending_assignment
            else url_for("company_billing.company_settings")
        )

    pin = request.form.get("access_pin")
    if CompanySecurityService.verify_pin(company, pin):
        CompanySecurityService.reset_attempts(company)
        _mark_pin_verified(company.id, True)
        record_audit(action="company_settings_pin_ok", entity="company", entity_id=company.id, detail="PIN Mi Empresa validado")
        db.session.commit()
        pending_payload = session.get("stockarmobile_pending_branch_user_assignment")
        try:
            had_pending_assignment = (
                isinstance(pending_payload, dict)
                and int(pending_payload.get("company_id") or 0) == int(company.id)
                and int(pending_payload.get("owner_user_id") or 0) == int(current_user.id)
            )
        except (TypeError, ValueError):
            had_pending_assignment = False
        pending_assignment = _complete_pending_branch_user_assignment(company)
        if pending_assignment:
            return redirect(url_for("company_billing.company_settings", panel="branches"))
        if not had_pending_assignment:
            flash("PIN correcto. Acceso concedido a Mi Empresa.", "success")
        return redirect(
            url_for("company_billing.company_settings", panel="branches")
            if had_pending_assignment
            else url_for("company_billing.company_settings")
        )

    attempts, blocked = CompanySecurityService.register_failed_attempt(company)
    record_audit(action="company_settings_pin_failed", entity="company", entity_id=company.id, detail=f"Intento PIN fallido #{attempts}")
    db.session.commit()
    if blocked:
        flash("Demasiados intentos fallidos. Acceso bloqueado temporalmente.", "danger")
    else:
        flash("PIN incorrecto.", "danger")
    pending = session.get("stockarmobile_pending_branch_user_assignment")
    try:
        has_pending_assignment = (
            isinstance(pending, dict)
            and int(pending.get("company_id") or 0) == int(company.id)
            and int(pending.get("owner_user_id") or 0) == int(current_user.id)
        )
    except (TypeError, ValueError):
        has_pending_assignment = False
    return redirect(
        url_for("company_billing.company_settings", panel="branches")
        if has_pending_assignment
        else url_for("company_billing.company_settings")
    )


@bp.route("/company-settings/pin/change", methods=["POST"])
@company_admin_required
def company_settings_pin_change():
    flash("Solo el Super Administrador puede asignar o cambiar el PIN.", "warning")
    return redirect(url_for("company_billing.company_settings"))


@bp.route("/company-settings/pin/bootstrap", methods=["POST"])
@company_admin_required
def company_settings_pin_bootstrap():
    from app import db, record_audit
    from flask import session

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)

    if company.business_pin_hash:
        flash("El PIN ya esta configurado para esta empresa.", "warning")
        return redirect(url_for("company_billing.company_settings"))

    raw_pin = f"{secrets.randbelow(10000):04d}"
    CompanySecurityService.set_pin(company, raw_pin)
    _mark_pin_verified(company.id, True)
    session[_pin_reveal_session_key(company.id)] = raw_pin
    record_audit(
        action="company_pin_bootstrap",
        entity="company",
        entity_id=company.id,
        detail="PIN inicial de Mi Empresa generado por usuario de la empresa.",
    )
    db.session.commit()
    pending_assignment = _complete_pending_branch_user_assignment(company)
    if not pending_assignment:
        flash("PIN inicial generado. Guardalo ahora: se muestra una sola vez.", "success")
        pending_payload = session.get("stockarmobile_pending_branch_user_assignment")
        return redirect(
            url_for("company_billing.company_settings", panel="branches")
            if isinstance(pending_payload, dict)
            else url_for("company_billing.company_settings")
        )
    return redirect(url_for("company_billing.company_settings", panel="branches"))


@bp.route("/company-settings/pin/regenerate", methods=["POST"])
@company_admin_required
def company_settings_pin_regenerate():
    from app import db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    raw_pin = f"{secrets.randbelow(10000):04d}"
    CompanySecurityService.set_pin(company, raw_pin)
    record_audit(
        action="company_pin_regenerated",
        entity="company",
        entity_id=company.id,
        detail="PIN Mi Empresa regenerado por administrador de empresa.",
    )
    db.session.commit()
    flash(f"PIN regenerado correctamente. Nuevo PIN temporal: {raw_pin}", "success")
    return redirect(url_for("company_billing.company_settings"))


@bp.route("/company-settings/pin/logout", methods=["POST"])
@company_member_required
def company_settings_pin_logout():
    from app import db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    access_pin = (request.form.get("access_pin") or "").strip()
    if not CompanySecurityService.verify_pin(company, access_pin):
        flash("PIN inválido. No se pudo bloquear Mi Empresa.", "danger")
        return redirect(url_for("company_billing.company_settings", panel="security"))

    _mark_pin_verified(company_id, False)
    record_audit(action="company_settings_pin_logout", entity="company", entity_id=company.id, detail="Sesion de Mi Empresa bloqueada manualmente")
    db.session.commit()
    flash("Se cerro la sesion de seguridad de Mi Empresa.", "info")
    return redirect(url_for("dashboard.index"))


@bp.route("/company-settings/users/<int:user_id>/update", methods=["POST"])
@company_admin_required
def company_settings_user_update(user_id):
    from app import User, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    user, membership = _load_company_membership_user(user_id, company.id)
    full_name = (request.form.get("full_name") or "").strip()[:160]
    email = (request.form.get("email") or "").strip().lower()[:120]
    if full_name:
        parts = full_name.split(" ", 1)
        user.first_name = parts[0][:80]
        user.last_name = (parts[1] if len(parts) > 1 else "")[:80] or None
    if email and email != user.email:
        existing_email = User.query.filter(User.email == email, User.id != user.id).first()
        if existing_email is not None:
            flash("Ese email ya esta en uso por otra cuenta.", "danger")
            return redirect(url_for("company_billing.company_settings", panel="employees"))
        user.email = email
    record_audit(action="company_user_update", entity="user", entity_id=user.id, detail=f"Datos de identidad actualizados desde company_id={company.id}: {user.username}")
    db.session.commit()
    flash("Datos del empleado actualizados correctamente.", "success")
    return redirect(url_for("company_billing.company_settings", panel="employees"))


@bp.route("/company-settings/users/<int:user_id>/role", methods=["POST"])
@company_admin_required
def company_settings_user_role_update(user_id):
    from app import User, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    user, membership = _load_company_membership_user(user_id, company.id)
    role = _normalize_company_role(request.form.get("role"))
    if user.id == current_user.id and role != "admin":
        flash("No puedes quitarte el rol administrador desde tu propia sesión.", "warning")
        return redirect(url_for("company_billing.company_settings", panel="employees"))

    previous_role = membership.role or "user"
    membership.role = role
    try:
        membership_permissions = json.loads(membership.permissions_json or "[]")
    except (TypeError, ValueError):
        membership_permissions = []
    if not isinstance(membership_permissions, list):
        membership_permissions = []
    membership_permissions = sorted({
        str(item).strip() for item in membership_permissions if str(item).strip()
    })
    if role == "admin":
        membership_permissions = sorted(set(membership_permissions) | {"economic_stats"})
    else:
        membership_permissions = sorted(set(membership_permissions) - {"economic_stats"})
    membership.permissions_json = json.dumps(membership_permissions)
    primary_company_id = db.session.query(User.company_id).filter(User.id == user.id).scalar()
    if primary_company_id is not None and int(primary_company_id) == int(company.id):
        user.role = role
        user.permissions_json = membership.permissions_json
    record_audit(action="company_user_role_update", entity="user", entity_id=user.id, company_id=company.id, detail=f"Rol actualizado de {previous_role} a {role} en empresa {company.id}")
    db.session.commit()
    flash("Rol del empleado actualizado para esta empresa.", "success")
    return redirect(url_for("company_billing.company_settings", panel="employees"))


@bp.route("/company-settings/users/<int:user_id>/permissions", methods=["POST"])
@company_admin_required
def company_settings_user_permissions(user_id):
    company_id = getattr(current_user, "company_id", None)
    if not company_id or not _is_pin_verified(company_id):
        flash("Validá el PIN de Mi Empresa para administrar los permisos de empleados.", "warning")
        return redirect(url_for("company_billing.company_settings", panel="employees"))
    from app import User, db, record_audit

    company = _load_company(company_id)
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    user, membership = _load_company_membership_user(user_id, company.id)
    selected = request.form.getlist("permissions")
    valid_keys = {key for key, _label in EMPLOYEE_PERMISSIONS}
    cleaned = sorted({key for key in selected if key in valid_keys})
    if membership.role in {"admin", "superadmin"} and "economic_stats" not in cleaned:
        cleaned.append("economic_stats")
        cleaned.sort()
    membership.permissions_json = json.dumps(cleaned)
    primary_company_id = db.session.query(User.company_id).filter(User.id == user.id).scalar()
    if primary_company_id is not None and int(primary_company_id) == int(company.id):
        user.permissions_json = membership.permissions_json
    record_audit(action="company_user_permissions", entity="user", entity_id=user.id, company_id=company.id, detail=f"Permisos actualizados en empresa {company.id}")
    db.session.commit()
    flash("Permisos actualizados para esta empresa.", "success")
    return redirect(url_for("company_billing.company_settings", panel="employees"))


@bp.route("/company-settings/users/<int:user_id>/delete", methods=["POST"])
@company_admin_required
def company_settings_user_delete(user_id):
    from app import CashMovement, CompanyMembership, Expense, Sale, User, UserBranchAccess, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    user, membership = _load_company_membership_user(user_id, company.id)
    if user.id == current_user.id:
        flash("No puedes quitar tu propio acceso de administrador.", "warning")
        return redirect(url_for("company_billing.company_settings", panel="employees"))

    linked_sales = Sale.query.filter_by(company_id=company.id, seller_id=user.id).count()
    linked_cash = CashMovement.query.filter_by(company_id=company.id, user_id=user.id).count()
    linked_expenses = Expense.query.filter_by(company_id=company.id, user_id=user.id).count()
    has_history = (linked_sales + linked_cash + linked_expenses) > 0
    other_memberships = CompanyMembership.query.filter(
        CompanyMembership.user_id == user.id,
        CompanyMembership.company_id != company.id,
    ).count()

    UserBranchAccess.query.filter_by(company_id=company.id, user_id=user.id).delete(synchronize_session=False)
    if has_history:
        membership.active = False
        membership.status = "revoked"
        membership.invitation_token_hash = None
        record_audit(action="company_membership_revoked", entity="company_membership", entity_id=membership.id, company_id=company.id, detail=f"Acceso revocado por historial vinculado ({linked_sales} ventas, {linked_cash} movimientos, {linked_expenses} gastos)")
        db.session.commit()
        flash("El empleado tiene historial en esta empresa. Se revocó su acceso y se conservaron sus registros.", "warning")
        return redirect(url_for("company_billing.company_settings", panel="employees"))

    # Keep a revoked tombstone so the old primary-company compatibility path
    # cannot silently re-grant access and the same global account can be invited later.
    membership.active = False
    membership.status = "revoked"
    membership.invitation_token_hash = None
    membership.invitation_expires_at = None
    record_audit(action="company_membership_removed", entity="company_membership", entity_id=membership.id, company_id=company.id, detail=f"Vínculo revocado para usuario_id={user.id}; la cuenta global fue conservada.")
    db.session.commit()
    flash("Se quitó el acceso del usuario a esta empresa. La cuenta global y otros vínculos se conservaron.", "success")
    return redirect(url_for("company_billing.company_settings", panel="employees"))


@bp.route("/company-settings/users/create", methods=["POST"])
@company_admin_required
def company_settings_user_create():
    from app import Branch, CompanyMembership, User, UserBranchAccess, db, record_audit, utcnow

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    allowed, message = PlanUsageService.can_create(company.id, PlanUsageService.RESOURCE_USERS)
    if not allowed:
        flash(message, "danger")
        return redirect(url_for("company_billing.company_settings", panel="employees"))

    username = (request.form.get("username") or "").strip()[:80]
    email = (request.form.get("email") or "").strip().lower()[:120]
    full_name = (request.form.get("full_name") or "").strip()[:160]
    role = _normalize_company_role(request.form.get("role"))

    if not username or not email:
        flash("Debes completar usuario y email.", "danger")
        return redirect(url_for("company_billing.company_settings", panel="employees"))
    if User.query.filter_by(username=username).first() is not None:
        flash("Ese nombre de usuario ya existe.", "danger")
        return redirect(url_for("company_billing.company_settings", panel="employees"))
    if User.query.filter(func.lower(User.email) == email).first() is not None:
        flash("Ese correo ya pertenece a una cuenta. Usá la opción Invitar a empresa para vincularla.", "warning")
        return redirect(url_for("company_billing.company_settings", panel="employees"))

    temp_password = _temporary_password()
    user = User(username=username, email=email, company_id=company.id, role=role, active=True, auth_provider="local", permissions_json="[]")
    if full_name:
        parts = full_name.split(" ", 1)
        user.first_name = parts[0][:80]
        user.last_name = (parts[1] if len(parts) > 1 else "")[:80] or None
    user.set_password(temp_password)
    user.must_change_password = True
    db.session.add(user)
    db.session.flush()
    membership = CompanyMembership.query.filter_by(user_id=user.id, company_id=company.id).first()
    if membership is None:
        membership = CompanyMembership(
            user_id=user.id,
            company_id=company.id,
            role=role,
            permissions_json="[]",
            active=True,
            status="active",
            accepted_at=utcnow(),
        )
        db.session.add(membership)
    else:
        membership.role = role
        membership.permissions_json = "[]"
        membership.active = True
        membership.status = "active"
        membership.accepted_at = utcnow()
    default_branch = Branch.query.filter_by(company_id=company.id, is_default=True, active=True).first()
    if default_branch is not None:
        db.session.add(UserBranchAccess(company_id=company.id, user_id=user.id, branch_id=default_branch.id))
    record_audit(action="company_user_create", entity="user", entity_id=user.id, company_id=company.id, detail=f"Alta de usuario {user.username}")
    db.session.commit()
    flash(f"Empleado creado correctamente. Contraseña temporal: {temp_password}", "success")
    return redirect(url_for("company_billing.company_settings", panel="employees"))


@bp.route("/company-settings/users/invite", methods=["POST"])
@company_admin_required
def company_settings_user_invite():
    import hashlib
    from app import CompanyMembership, User, db, record_audit, utcnow

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    email = (request.form.get("email") or "").strip().lower()[:120]
    if not email:
        flash("Ingresá el correo de la cuenta que querés vincular.", "danger")
        return redirect(url_for("company_billing.company_settings", panel="employees"))
    user = User.query.filter(func.lower(User.email) == email).first()
    if user is None or not user.active:
        flash("La persona debe crear su cuenta de StockArMobile e iniciar sesión al menos una vez antes de poder vincularla.", "warning")
        return redirect(url_for("company_billing.company_settings", panel="employees"))
    if user.role == "superadmin":
        flash("No se puede vincular una cuenta SuperAdmin como empleado.", "warning")
        return redirect(url_for("company_billing.company_settings", panel="employees"))

    membership = CompanyMembership.query.filter_by(user_id=user.id, company_id=company.id).first()
    if membership is not None and membership.status == "active" and membership.active:
        flash("Ese usuario ya pertenece a esta empresa.", "info")
        return redirect(url_for("company_billing.company_settings", panel="employees"))

    pending_not_expired = bool(
        membership is not None
        and membership.status == "invited"
        and membership.invitation_expires_at is not None
        and membership.invitation_expires_at > utcnow()
    )
    if not pending_not_expired:
        allowed, message = PlanUsageService.can_create(company.id, PlanUsageService.RESOURCE_USERS)
        if not allowed:
            flash(message, "danger")
            return redirect(url_for("company_billing.company_settings", panel="employees"))

    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    if membership is None:
        membership = CompanyMembership(
            user_id=user.id,
            company_id=company.id,
            role="user",
            permissions_json="[]",
        )
        db.session.add(membership)
    membership.active = False
    membership.status = "invited"
    membership.role = _normalize_company_role(request.form.get("role") or "user")
    membership.permissions_json = "[]"
    membership.invited_by_user_id = current_user.id
    membership.invitation_token_hash = token_hash
    membership.invitation_expires_at = utcnow() + timedelta(days=7)
    membership.accepted_at = None
    record_audit(action="company_membership_invited", entity="company_membership", entity_id=membership.id, company_id=company.id, detail=f"Invitación emitida para user_id={user.id}, email={email}")
    db.session.commit()

    invitation_url = url_for("auth.accept_company_invitation", token=token, _external=True)
    flash(f"Invitación creada para {email}. Copiá y enviá este enlace; vence en 7 días: {invitation_url}", "success")
    return redirect(url_for("company_billing.company_settings", panel="employees"))


@bp.route("/company-settings/users/invitations/<int:membership_id>/cancel", methods=["POST"])
@company_admin_required
def company_settings_user_invitation_cancel(membership_id):
    from app import CompanyMembership, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked
    membership = CompanyMembership.query.filter_by(
        id=membership_id,
        company_id=company.id,
        status="invited",
        active=False,
    ).first_or_404()
    membership.status = "revoked"
    membership.invitation_token_hash = None
    membership.invitation_expires_at = None
    record_audit(action="company_membership_invitation_cancelled", entity="company_membership", entity_id=membership.id, company_id=company.id, detail="Invitación cancelada por administrador.")
    db.session.commit()
    flash("Invitación cancelada.", "info")
    return redirect(url_for("company_billing.company_settings", panel="employees"))


@bp.route("/company-settings/users/<int:user_id>/toggle", methods=["POST"])
@company_admin_required
def company_settings_user_toggle(user_id):
    from app import CompanyMembership, User, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    user, membership = _load_company_membership_user(user_id, company.id)
    if user.id == current_user.id and membership.active:
        flash("No puedes desactivar tu propio usuario administrador.", "warning")
        return redirect(url_for("company_billing.company_settings", panel="employees"))

    new_active = not bool(membership.active and membership.status == "active")
    if not new_active and membership.role == "admin":
        other_admins = CompanyMembership.query.filter(
            CompanyMembership.company_id == company.id,
            CompanyMembership.active.is_(True),
            CompanyMembership.status == "active",
            CompanyMembership.role == "admin",
            CompanyMembership.user_id != user.id,
        ).count()
        if other_admins == 0:
            flash("No se puede desactivar al único administrador activo de la empresa.", "warning")
            return redirect(url_for("company_billing.company_settings", panel="employees"))

    if new_active:
        if not user.active:
            flash("La cuenta global está desactivada. Un SuperAdmin debe reactivarla antes de devolverle acceso.", "warning")
            return redirect(url_for("company_billing.company_settings", panel="employees"))
        allowed, message = PlanUsageService.can_create(company.id, PlanUsageService.RESOURCE_USERS)
        if not allowed:
            flash(message, "danger")
            return redirect(url_for("company_billing.company_settings", panel="employees"))
        membership.active = True
        membership.status = "active"
    else:
        membership.active = False
        membership.status = "revoked"

    record_audit(action="company_membership_toggle", entity="company_membership", entity_id=membership.id, company_id=company.id, detail=f"Acceso de usuario_id={user.id} {'activado' if new_active else 'revocado'} en la empresa.")
    db.session.commit()
    flash(f"Acceso del empleado {'activado' if new_active else 'desactivado'} en esta empresa.", "success")
    return redirect(url_for("company_billing.company_settings", panel="employees"))


@bp.route("/company-settings/users/<int:user_id>/reset-password", methods=["POST"])
@company_admin_required
def company_settings_user_reset_password(user_id):
    from app import User, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    user, _membership = _load_company_membership_user(user_id, company.id)
    new_password = (request.form.get("new_password") or "").strip()
    confirm_password = (request.form.get("confirm_password") or "").strip()
    force_change = (request.form.get("force_change") or "").strip().lower() in {"1", "true", "yes", "on"}

    if new_password or confirm_password:
        if len(new_password) < 8:
            flash("La nueva contraseña debe tener al menos 8 caracteres.", "danger")
            return redirect(url_for("company_billing.company_settings", panel="employees"))
        if new_password != confirm_password:
            flash("Las contraseñas no coinciden.", "danger")
            return redirect(url_for("company_billing.company_settings", panel="employees"))
        user.set_password(new_password)
        user.must_change_password = force_change
        record_audit(action="company_user_set_password", entity="user", entity_id=user.id, company_id=company.id, detail=f"Contraseña configurada desde empresa {company.id}. force_change={force_change}")
        db.session.commit()
        flash(f"Contraseña actualizada correctamente para {user.username}.", "success")
        return redirect(url_for("company_billing.company_settings", panel="employees"))

    temp_password = _temporary_password()
    user.set_password(temp_password)
    user.must_change_password = True
    record_audit(action="company_user_reset_password", entity="user", entity_id=user.id, company_id=company.id, detail=f"Contraseña restablecida para {user.username}")
    db.session.commit()
    flash(f"Contraseña restablecida. Temporal para {user.username}: {temp_password}", "success")
    return redirect(url_for("company_billing.company_settings", panel="employees"))




@bp.route("/company-settings/password", methods=["POST"])
@company_member_required
def company_settings_change_password():
    from app import db, record_audit

    current_password = (request.form.get("current_password") or "").strip()
    new_password = (request.form.get("new_password") or "").strip()
    confirm_password = (request.form.get("confirm_password") or "").strip()

    if not current_user.check_password(current_password):
        flash("La contrasena actual es incorrecta.", "danger")
        return redirect(url_for("company_billing.company_settings"))
    if len(new_password) < 8:
        flash("La nueva contrasena debe tener al menos 8 caracteres.", "danger")
        return redirect(url_for("company_billing.company_settings"))
    if new_password != confirm_password:
        flash("Las contrasenas no coinciden.", "danger")
        return redirect(url_for("company_billing.company_settings"))

    current_user.set_password(new_password)
    current_user.must_change_password = False
    record_audit(action="company_admin_password_change", entity="user", entity_id=current_user.id, detail="Contrasena de administrador actualizada desde Mi Empresa")
    db.session.commit()
    flash("Contrasena actualizada correctamente.", "success")
    return redirect(url_for("company_billing.company_settings"))



@bp.route("/company-settings/general", methods=["POST"])
@company_admin_required
def company_settings_general_save():
    from app import db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    company.language = (request.form.get("language") or "es").strip()[:20] or "es"
    company.timezone = (request.form.get("timezone") or "America/Argentina/Buenos_Aires").strip()[:80] or "America/Argentina/Buenos_Aires"
    company.currency = (request.form.get("currency") or "ARS").strip()[:10] or "ARS"
    company.date_format = (request.form.get("date_format") or "%Y-%m-%d").strip()[:20] or "%Y-%m-%d"
    company.numbering_format = (request.form.get("numbering_format") or "es_AR").strip()[:20] or "es_AR"

    preferences = {
        "allow_negative_stock": bool(request.form.get("allow_negative_stock")),
        "show_costs": bool(request.form.get("show_costs")),
        "compact_print": bool(request.form.get("compact_print")),
        "quick_mode_default": bool(request.form.get("quick_mode_default")),
        "quotes_module_enabled": bool(request.form.get("quotes_module_enabled")),
    }
    try:
        printer_port = int(request.form.get("printer_port") or 9100)
    except (TypeError, ValueError):
        printer_port = 9100

    printer_settings = {
        "printer_name": (request.form.get("printer_name") or "").strip()[:160],
        "ticket_name": (request.form.get("ticket_name") or "").strip()[:120],
        "paper_size": (request.form.get("paper_size") or "A4").strip()[:20] or "A4",
        "printer_type": (request.form.get("printer_type") or "browser").strip()[:20] or "browser",
        "printer_host": (request.form.get("printer_host") or "").strip()[:120],
        "printer_port": printer_port,
        "cashdrawer_enabled": bool(request.form.get("cashdrawer_enabled")),
    }

    company.preferences_json = json.dumps(preferences)
    company.printer_settings_json = json.dumps(printer_settings)
    record_audit(action="company_general_settings", entity="company", entity_id=company.id, detail="Configuracion general actualizada")
    db.session.commit()
    flash("Configuración general guardada correctamente.", "success")
    return redirect(url_for("company_billing.company_settings", panel="general"))



@bp.route("/company-settings/billing", methods=["POST"])
@company_admin_required
def company_settings_billing_save():
    from app import db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    company.tax_id = (request.form.get("tax_id") or "").strip()[:50] or None
    company.legal_name = (request.form.get("legal_name") or "").strip()[:160] or None

    company_preferences = _json_company_dict(company.preferences_json)
    billing = _load_company_billing_config(company, company_preferences)

    fiscal = billing.get("fiscal") or {}
    fiscal["tax_id"] = (request.form.get("tax_id") or "").strip()[:50]
    fiscal["legal_name"] = (request.form.get("legal_name") or "").strip()[:160]
    fiscal["iva_condition"] = (request.form.get("iva_condition") or "Consumidor Final").strip()[:80]
    issuer_iva_condition = str(request.form.get("iva_condition_id") or "").strip()
    allowed_issuer_iva_conditions = {"1", "4", "6", "13", "16"}
    if issuer_iva_condition and issuer_iva_condition not in allowed_issuer_iva_conditions:
        flash("La condición fiscal del emisor no es válida.", "danger")
        return redirect(url_for("company_billing.company_settings", panel="billing"))
    fiscal["iva_condition_id"] = int(issuer_iva_condition) if issuer_iva_condition else None
    fiscal["activity_start"] = (request.form.get("activity_start") or "").strip()[:20]
    fiscal["tax_profile"] = (request.form.get("tax_profile") or "Monotributo").strip()[:60]
    fiscal["gross_income"] = (request.form.get("gross_income") or "").strip()[:80]
    fiscal["jurisdiction"] = (request.form.get("jurisdiction") or "").strip()[:120]
    billing["fiscal"] = fiscal

    documents_enabled = billing.get("documents_enabled") or {}
    for key, _ in BILLING_DOCUMENT_TYPES:
        documents_enabled[key] = bool(request.form.get(f"doc_{key}"))
    billing["documents_enabled"] = documents_enabled

    points = billing.get("points_of_sale") or []
    active_pos = _normalize_pos_number(request.form.get("active_pos") or billing.get("active_pos") or "00001")
    for row in points:
        row["active"] = row.get("number") == active_pos
    if not any(row.get("number") == active_pos for row in points):
        points.append({"number": active_pos, "description": f"Punto de venta {active_pos}", "active": True})
    billing["points_of_sale"] = points
    billing["active_pos"] = active_pos

    numbering = billing.get("numbering") or {}
    for key, _ in BILLING_DOCUMENT_TYPES:
        raw = (request.form.get(f"numbering_{key}") or "").strip()[:20]
        if raw:
            numbering[key] = raw
    billing["numbering"] = numbering

    print_template = billing.get("print_template") or {}
    print_template["logo"] = (request.form.get("tpl_logo") or company.logo or "").strip()[:255]
    print_template["footer"] = (request.form.get("tpl_footer") or "").strip()[:400]
    print_template["commercial_terms"] = (request.form.get("tpl_commercial_terms") or "").strip()[:600]
    print_template["observations"] = (request.form.get("tpl_observations") or "").strip()[:600]
    print_template["show_qr"] = bool(request.form.get("tpl_show_qr"))
    print_template["show_barcode"] = bool(request.form.get("tpl_show_barcode"))
    print_template["format_a4"] = bool(request.form.get("tpl_format_a4"))
    print_template["format_ticket_58"] = bool(request.form.get("tpl_format_ticket_58"))
    print_template["format_ticket_80"] = bool(request.form.get("tpl_format_ticket_80"))
    billing["print_template"] = print_template

    electronic = billing.get("electronic") or {}
    electronic["environment"] = (request.form.get("electronic_environment") or "homologacion").strip().lower()[:30]
    billing["electronic"] = electronic

    company_preferences["billing_business"] = billing
    company.preferences_json = json.dumps(company_preferences)

    record_audit(action="company_billing_business_update", entity="company", entity_id=company.id, detail="Configuración de facturación del negocio actualizada")
    db.session.commit()
    flash("Facturación del negocio guardada correctamente.", "success")
    return redirect(url_for("company_billing.company_settings", panel="billing"))



@bp.route("/company-settings/billing/pos/add", methods=["POST"])
@company_admin_required
def company_settings_billing_pos_add():
    from app import db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    company_preferences = _json_company_dict(company.preferences_json)
    billing = _load_company_billing_config(company, company_preferences)

    number = _normalize_pos_number(request.form.get("pos_number") or "")
    description = (request.form.get("pos_description") or "").strip()[:80] or f"Punto de venta {number}"

    points = billing.get("points_of_sale") or []
    if any(row.get("number") == number for row in points):
        flash("Ese punto de venta ya existe.", "warning")
        return redirect(url_for("company_billing.company_settings", panel="billing"))

    branch_name = (request.form.get("branch") or "Casa central").strip()[:80] or "Casa central"
    points.append({"number": number, "description": description, "branch": branch_name, "active": False})
    billing["points_of_sale"] = sorted(points, key=lambda item: item.get("number") or "00000")

    company_preferences["billing_business"] = billing
    company.preferences_json = json.dumps(company_preferences)
    record_audit(action="company_billing_pos_add", entity="company", entity_id=company.id, detail=f"Punto de venta agregado {number}")
    db.session.commit()
    flash("Punto de venta agregado correctamente.", "success")
    return redirect(url_for("company_billing.company_settings", panel="billing"))



@bp.route("/company-settings/billing/numbering/reset", methods=["POST"])
@company_admin_required
def company_settings_billing_numbering_reset():
    from app import db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    if getattr(current_user, "role", None) != "admin":
        flash("Solo el administrador puede reiniciar la numeración.", "warning")
        return redirect(url_for("company_billing.company_settings", panel="billing"))

    company_preferences = _json_company_dict(company.preferences_json)
    billing = _load_company_billing_config(company, company_preferences)
    active_pos = billing.get("active_pos") or "00001"
    numbering = billing.get("numbering") or {}
    for key, _ in BILLING_DOCUMENT_TYPES:
        numbering[key] = f"{active_pos}-00000001"
    billing["numbering"] = numbering
    company_preferences["billing_business"] = billing
    company.preferences_json = json.dumps(company_preferences)

    record_audit(action="company_billing_numbering_reset", entity="company", entity_id=company.id, detail="Numeración de comprobantes reiniciada")
    db.session.commit()
    flash("Numeración reiniciada correctamente.", "success")
    return redirect(url_for("company_billing.company_settings", panel="billing"))



@bp.route("/company-settings/schedules", methods=["POST"])
@company_admin_required
def company_settings_schedules_save():
    from app import db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    weekdays = ["lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo"]
    weekly = {}
    for day in weekdays:
        weekly[day] = {
            "open": (request.form.get(f"{day}_open") or "").strip()[:5],
            "close": (request.form.get(f"{day}_close") or "").strip()[:5],
        }

    schedules_payload = {
        "weekly": weekly,
        "special_shifts": (request.form.get("special_shifts") or "").strip()[:2000],
        "vacations": (request.form.get("vacations") or "").strip()[:2000],
        "licenses": (request.form.get("licenses") or "").strip()[:2000],
    }
    existing = _company_schedules_payload(company)
    schedules_payload["employee_assignments"] = existing.get("employee_assignments", [])
    company.schedules_json = json.dumps(schedules_payload)
    record_audit(action="company_schedules_update", entity="company", entity_id=company.id, detail="Horarios de atencion actualizados")
    db.session.commit()
    flash("Horarios de atención guardados correctamente.", "success")
    return redirect(url_for("company_billing.company_settings", panel="schedules"))



@bp.route("/company-settings/schedules/assign", methods=["POST"])
@company_admin_required
def company_settings_schedules_assign_add():
    from app import db, record_audit
    from stockarmobile.company_memberships import get_company_users

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    user_id = request.form.get("user_id", type=int)
    day = (request.form.get("day") or "").strip().lower()
    start = (request.form.get("start") or "").strip()[:5]
    end = (request.form.get("end") or "").strip()[:5]
    valid_days = {"lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo"}

    user = next((item for item in get_company_users(company.id, active_only=True) if item.id == user_id), None)
    if user is None:
        flash("Debes seleccionar un empleado activo válido.", "danger")
        return redirect(url_for("company_billing.company_settings", panel="schedules"))
    if day not in valid_days or not start or not end:
        flash("Completa día y rango horario para asignar actividad.", "danger")
        return redirect(url_for("company_billing.company_settings", panel="schedules"))
    if start >= end:
        flash("El horario de inicio debe ser menor al de cierre.", "danger")
        return redirect(url_for("company_billing.company_settings", panel="schedules"))

    schedules_payload = _company_schedules_payload(company)
    assignments = schedules_payload.get("employee_assignments", [])
    assignments.append({
        "id": secrets.token_hex(6),
        "user_id": user.id,
        "day": day,
        "start": start,
        "end": end,
    })
    schedules_payload["employee_assignments"] = assignments
    company.schedules_json = json.dumps(schedules_payload)
    record_audit(action="company_schedule_assignment_add", entity="company", entity_id=company.id, detail=f"Asignación de horario para {user.username} {day} {start}-{end}")
    db.session.commit()
    flash("Asignación de horario guardada correctamente.", "success")
    return redirect(url_for("company_billing.company_settings", panel="schedules"))



@bp.route("/company-settings/schedules/assign/<string:assignment_id>/delete", methods=["POST"])
@company_admin_required
def company_settings_schedules_assign_delete(assignment_id):
    from app import db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    schedules_payload = _company_schedules_payload(company)
    assignments = schedules_payload.get("employee_assignments", [])
    filtered = [row for row in assignments if row.get("id") != assignment_id]
    if len(filtered) == len(assignments):
        flash("No se encontró la asignación solicitada.", "warning")
        return redirect(url_for("company_billing.company_settings", panel="schedules"))

    schedules_payload["employee_assignments"] = filtered
    company.schedules_json = json.dumps(schedules_payload)
    record_audit(action="company_schedule_assignment_delete", entity="company", entity_id=company.id, detail=f"Asignación eliminada {assignment_id}")
    db.session.commit()
    flash("Asignación de horario eliminada correctamente.", "success")
    return redirect(url_for("company_billing.company_settings", panel="schedules"))



@bp.route("/company-settings/security/logout-current", methods=["POST"])
@company_member_required
def company_settings_security_logout_current():
    from app import db, record_audit
    from flask_login import logout_user

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    _mark_pin_verified(company.id, False)
    record_audit(action="company_security_logout_current", entity="company", entity_id=company.id, detail="Usuario cerro sesion actual desde Mi Empresa")
    db.session.commit()
    logout_user()
    flash("Sesión cerrada correctamente.", "info")
    return redirect(url_for("auth.login"))



@bp.route("/company-settings/billing/invoice/<int:invoice_id>/pdf")
@company_admin_required
def company_settings_billing_invoice_pdf(invoice_id):
    from app import Invoice

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    invoice = Invoice.query.filter_by(id=invoice_id, company_id=company.id).first_or_404()
    lines = [
        f"Empresa: {company.name}",
        f"Factura: {invoice.invoice_number or ('#' + str(invoice.id))}",
        f"Estado: {invoice.status or '-'}",
        f"Importe: {float(invoice.amount or 0):.2f} {invoice.currency or ''}",
        f"Vencimiento: {invoice.due_at.strftime('%Y-%m-%d') if invoice.due_at else '-'}",
        f"Emision: {invoice.issued_at.strftime('%Y-%m-%d %H:%M') if invoice.issued_at else '-'}",
        f"Detalle: {(invoice.detail or '-').strip()[:500]}",
    ]
    return _pdf_from_lines("Factura SaaS - StockArmobile", lines, f"factura_{invoice.id}.pdf")



@bp.route("/company-settings/billing/payment/<int:payment_id>/pdf")
@company_admin_required
def company_settings_billing_payment_pdf(payment_id):
    from app import Payment

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    payment = Payment.query.filter(Payment.id == payment_id, Payment.company_id == company.id, standard_subscription_payment_filter(Payment)).first_or_404()
    lines = [
        f"Empresa: {company.name}",
        f"Pago: {payment.payment_id or ('#' + str(payment.id))}",
        f"Estado: {payment.status or '-'}",
        f"Importe: {float(payment.amount or 0):.2f} {payment.currency or ''}",
        f"Metodo: {payment.payment_method or '-'}",
        f"Referencia: {payment.reference or '-'}",
        f"Fecha de registro: {payment.created_at.strftime('%Y-%m-%d %H:%M') if payment.created_at else '-'}",
    ]
    return _pdf_from_lines("Comprobante de Pago - StockArmobile", lines, f"pago_{payment.id}.pdf")



@bp.route("/company-settings/backups/create", methods=["POST"])
@company_member_required
def company_settings_backups_create():
    from app import db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    _require_company_admin_or_forbid()
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    backup, plan = BackupService.create_manual_backup(company_id, user_id=current_user.id, trigger_type="manual")
    record_audit(
        action="backup_create",
        entity="backup",
        entity_id=backup.id,
        company_id=company_id,
        detail=f"Backup manual creado por usuario empresa. plan={plan['code']}",
    )
    db.session.commit()
    flash("Backup creado correctamente.", "success")
    if BackupService.plan_limit_status(company_id)["count"] >= plan["limit"]:
        flash("Límite de Backups alcanzado. Se eliminó automáticamente el backup más antiguo.", "warning")
    return redirect(url_for("company_billing.company_settings", panel="backups"))



@bp.route("/company-settings/backups/import", methods=["POST"])
@company_member_required
def company_settings_backups_import():
    from app import db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    _require_company_admin_or_forbid()
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    backup_file = request.files.get("backup_file")
    if not backup_file or not getattr(backup_file, "filename", "").strip():
        flash("Seleccioná un archivo de backup válido.", "warning")
        return redirect(url_for("company_billing.company_settings", panel="backups"))

    try:
        backup, plan, payload = BackupService.import_backup_file(company_id=company.id, file_storage=backup_file, created_by_user_id=current_user.id)
        record_audit(
            action="backup_import",
            entity="backup",
            entity_id=backup.id,
            company_id=company.id,
            detail=f"Backup importado por usuario empresa. plan={plan['code']} version={payload.get('schema_version')}",
        )
        db.session.commit()
        flash("Backup importado correctamente. Revisá el resumen antes de restaurar.", "success")
        return redirect(url_for("company_billing.company_settings", panel="backups", preview_id=backup.id))
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("No se pudo importar el backup de empresa: %s", exc)
        flash("No se pudo importar el backup.", "danger")
        return redirect(url_for("company_billing.company_settings", panel="backups"))



@bp.route("/company-settings/backups/<int:backup_id>/download")
@company_member_required
def company_settings_backups_download(backup_id):
    from app import BackupLog

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    _require_company_admin_or_forbid()
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    backup = BackupLog.query.filter_by(id=backup_id, company_id=company_id).first_or_404()
    backup_path = BackupService.backup_download_path(backup)
    return send_file(
        backup_path,
        mimetype="application/gzip",
        as_attachment=True,
        download_name=backup.file_name or backup_path.name,
    )



@bp.route("/company-settings/backups/<int:backup_id>/restore", methods=["POST"])
@company_member_required
def company_settings_backups_restore(backup_id):
    from app import BackupLog, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    _require_company_admin_or_forbid()
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked

    backup = BackupLog.query.filter_by(id=backup_id, company_id=company_id).first_or_404()
    sections = request.form.getlist("sections")
    confirm_restore = (request.form.get("confirm_restore") or "").strip() == "1"
    if not confirm_restore:
        return redirect(url_for("company_billing.company_settings", panel="backups", preview_id=backup.id))

    try:
        BackupService.restore_backup(backup, expected_company_id=company_id, restored_by_user_id=current_user.id, sections=sections)
        record_audit(
            action="backup_restore",
            entity="backup",
            entity_id=backup.id,
            company_id=company_id,
            detail=f"Backup restaurado desde Mi Empresa. sections={','.join(sections or ['full'])}",
        )
        db.session.commit()
        flash("Backup restaurado correctamente.", "success")
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("No se pudo restaurar el backup de empresa: %s", exc)
        flash("No se pudo restaurar el backup.", "danger")
    return redirect(url_for("company_billing.company_settings", panel="backups"))



@bp.route("/company-settings/backups/<int:backup_id>/delete", methods=["POST"])
@company_member_required
def company_settings_backups_delete(backup_id):
    from app import BackupLog, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    _require_company_admin_or_forbid()
    blocked = _pin_guard(company)
    if blocked is not None:
        return blocked
    confirm_delete = (request.form.get("confirm_delete") or "").strip() == "1"
    if not confirm_delete:
        flash("Confirmá la eliminación del backup para continuar.", "warning")
        return redirect(url_for("company_billing.company_settings", panel="backups"))

    backup = BackupLog.query.filter_by(id=backup_id, company_id=company_id).first_or_404()
    try:
        BackupService.delete_backup(backup)
        record_audit(
            action="backup_delete",
            entity="backup",
            entity_id=backup_id,
            company_id=company_id,
            detail="Backup eliminado desde Mi Empresa.",
        )
        db.session.commit()
        flash("Backup eliminado correctamente.", "success")
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("No se pudo eliminar el backup de empresa id=%s: %s", backup_id, exc)
        flash("No se pudo eliminar el backup.", "danger")
    return redirect(url_for("company_billing.company_settings", panel="backups"))



@bp.route("/company-settings")
@company_member_required
def company_settings():
    from flask import session
    from sqlalchemy.orm import selectinload

    from app import AuditLog, Branch, CashSession, Product, Quote, Sale, SaleItem, UserBranchAccess
    from stockarmobile.company_memberships import get_company_users

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    settings_panel = (request.args.get("panel") or "").strip().lower()
    from services.ai_agent.usage_service import can_use_commercial_feature
    multi_branch_access = can_use_commercial_feature(company, "multi_branch").allowed
    arca_plan_access = _arca_plan_access(company)
    company_branches = Branch.query.filter_by(company_id=company.id).order_by(Branch.is_default.desc(), Branch.name.asc()).all()
    branch_receipt_settings = {
        branch.id: _json_company_dict(branch.receipt_settings_json)
        for branch in company_branches
    }
    branch_user_access = {
        branch.id: {row.user_id for row in UserBranchAccess.query.filter_by(company_id=company.id, branch_id=branch.id).all()}
        for branch in company_branches
    }
    pending_branch_user_assignment = None
    from branches import (
        PENDING_BRANCH_USER_ASSIGNMENT_SESSION_KEY,
        PENDING_BRANCH_USER_ASSIGNMENT_TTL_SECONDS,
    )
    pending_assignment_payload = session.get(PENDING_BRANCH_USER_ASSIGNMENT_SESSION_KEY)
    if isinstance(pending_assignment_payload, dict):
        try:
            pending_created_at = float(pending_assignment_payload.get("created_at") or 0)
            pending_branch_id = int(pending_assignment_payload.get("branch_id") or 0)
            pending_company_id = int(pending_assignment_payload.get("company_id") or 0)
            pending_owner_id = int(pending_assignment_payload.get("owner_user_id") or 0)
        except (TypeError, ValueError):
            pending_created_at = 0
            pending_branch_id = 0
            pending_company_id = 0
            pending_owner_id = 0
        pending_branch = next((item for item in company_branches if int(item.id) == pending_branch_id), None)
        if (
            pending_company_id == int(company.id)
            and pending_owner_id == int(current_user.id)
            and pending_branch is not None
            and datetime.now(timezone.utc).timestamp() - pending_created_at <= PENDING_BRANCH_USER_ASSIGNMENT_TTL_SECONDS
        ):
            pending_branch_user_assignment = {
                "branch_name": pending_branch.name,
                "employee_count": len(pending_assignment_payload.get("user_ids") or []),
            }
        elif (
            pending_company_id == int(company.id)
            and pending_owner_id == int(current_user.id)
        ):
            session.pop(PENDING_BRANCH_USER_ASSIGNMENT_SESSION_KEY, None)
            session.modified = True
    branch_limit = max(1, int(getattr(PlanUsageService._active_plan_for_company(company.id)[1], "max_branches", 1) or 1))
    active_branch_count = sum(1 for branch in company_branches if branch.active)

    pin_verified = _is_pin_verified(company.id)
    date_from_raw = request.args.get("from") or ""
    date_to_raw = request.args.get("to") or ""
    if not settings_panel and (date_from_raw or date_to_raw):
        settings_panel = "stats"
    date_from = _parse_date(date_from_raw)
    date_to = _parse_date(date_to_raw)
    employee_search = (request.args.get("q") or "").strip()
    employee_role = (request.args.get("role") or "").strip().lower()
    employee_status = (request.args.get("status") or "").strip().lower()

    users = []
    cash_rows = []
    recent_sales = []
    usage_snapshot, users_metric = _plan_limit_context(company.id)
    subscription = usage_snapshot["subscription"]
    plan = usage_snapshot["plan"]
    pin_created_at, pin_last_used_at = _pin_metadata(company)
    pin_bootstrap_reveal = session.pop(_pin_reveal_session_key(company.id), None)
    cash_summary = {"total_sold": 0.0, "total_sales": 0, "average_ticket": 0.0}
    cash_sessions_recent = []
    open_cash_session = None
    company_preferences = _json_company_dict(company.preferences_json)
    billing_config = _load_company_billing_config(company, company_preferences)
    printer_settings = _json_company_dict(company.printer_settings_json)
    schedules_settings = _company_schedules_payload(company)
    schedule_assignments = schedules_settings.get("employee_assignments", [])
    mercado_pago_connection_summary = _mercadopago_connection_summary(company)
    active_employees = []
    branch_transfer_history = []
    branch_transfer_actors = {}
    device_rows = []
    backups = []
    backup_plan = {}
    backup_storage_used = "0.00 B"
    backup_automation = BackupService.automation_scaffold()
    backup_summaries = {}
    selected_backup = None
    selected_backup_summary = None
    preview_backup_id = request.args.get("preview_id", type=int)
    company_dashboard = {}
    billing_status = _business_billing_status(billing_config)
    billing_document_labels = {key: label for key, label in BILLING_DOCUMENT_TYPES}
    billing_enabled_documents = [
        billing_document_labels[key]
        for key, _label in BILLING_DOCUMENT_TYPES
        if (billing_config.get("documents_enabled") or {}).get(key)
    ]
    billing_last_receipt = None
    billing_history_rows = []
    if pin_verified:
        users, cash_rows = _build_user_and_cash_rows(
            company.id,
            date_from=date_from,
            date_to=date_to,
            search_text=employee_search if settings_panel == "employees" else "",
            role_filter=employee_role if settings_panel == "employees" else "",
            status_filter=employee_status if settings_panel == "employees" else "",
        )
        cash_summary = _cash_summary(cash_rows)
        recent_sales = (
            Sale.query.options(selectinload(Sale.items).selectinload(SaleItem.product))
            .filter_by(company_id=company.id)
            .order_by(Sale.date.desc())
            .limit(12)
            .all()
        )
        active_employees = get_company_users(company.id, active_only=True)
        if settings_panel == "branches":
            from app import BranchStockTransfer
            branch_transfer_history = (
                BranchStockTransfer.query.options(
                    selectinload(BranchStockTransfer.product),
                    selectinload(BranchStockTransfer.source_branch),
                    selectinload(BranchStockTransfer.target_branch),
                )
                .filter_by(company_id=company.id)
                .order_by(BranchStockTransfer.created_at.desc(), BranchStockTransfer.id.desc())
                .limit(20)
                .all()
            )
            creator_ids = {int(row.created_by_user_id) for row in branch_transfer_history if row.created_by_user_id}
            if creator_ids:
                from app import User
                branch_transfer_actors = {
                    user.id: (user.name or user.username or "Usuario")
                    for user in User.query.filter(
                        User.company_id == company.id,
                        User.id.in_(creator_ids),
                    ).all()
                }
        device_rows = (
            AuditLog.query.filter_by(company_id=company.id, action="login_success")
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .limit(12)
            .all()
        )
        cash_sessions_recent = (
            CashSession.query.filter_by(company_id=company.id)
            .order_by(CashSession.opened_at.desc(), CashSession.id.desc())
            .limit(12)
            .all()
        )
        open_cash_session = next((item for item in cash_sessions_recent if (item.status or "").lower() == "abierta"), None)
        backups = BackupService.company_backups(company.id)
        backup_plan = BackupService.plan_limit_status(company.id)
        backup_storage_used = _format_size(sum(int(item.file_size_bytes or 0) for item in backups))
        for backup in backups:
            try:
                backup_summaries[backup.id] = BackupService.summarize_backup(backup)
            except Exception:
                backup_summaries[backup.id] = {"schema_version": "-", "system_version": "-", "company_id": backup.company_id, "generated_at": None, "products": 0, "inventory": 0, "categories": 0, "clients": 0, "sales": 0, "employees": 0, "schedules": 0}
        if preview_backup_id:
            selected_backup = next((item for item in backups if item.id == preview_backup_id), None)
            if selected_backup is not None:
                selected_backup_summary = backup_summaries.get(selected_backup.id)

        if not settings_panel:
            from services.dashboard_service import build_dashboard_context

            company_dashboard = build_dashboard_context()
        if settings_panel == "billing":
            recent_sales_docs = (
                Sale.query.filter_by(company_id=company.id)
                .filter((Sale.requiere_comprobante.is_(True)) | (Sale.comprobante_emitido.is_(True)))
                .order_by(Sale.date.desc(), Sale.id.desc())
                .limit(50)
                .all()
            )
            recent_quotes_docs = (
                Quote.query.options(selectinload(Quote.client))
                .filter_by(company_id=company.id)
                .order_by(Quote.date.desc(), Quote.id.desc())
                .limit(30)
                .all()
            )

            for sale in recent_sales_docs:
                doc_label = _format_document_type_label(sale.tipo_comprobante or "factura_b")
                number = f"{billing_config.get('active_pos', '00001')}-{sale.id:08d}"
                row = {
                    "origin": "sale",
                    "date": sale.date,
                    "number": number,
                    "client": sale.customer or "Consumidor final",
                    "doc_type": doc_label,
                    "amount": float(sale.total_amount or 0),
                    "status": _sale_business_status_badge(sale),
                    "sale_id": sale.id,
                    "quote_id": None,
                    "can_email": False,
                    "can_duplicate": False,
                    "can_annul": False,
                }
                billing_history_rows.append(row)

            for quote in recent_quotes_docs:
                quote_status = (quote.status or "BORRADOR").strip().upper()
                if quote_status in {"APROBADO", "CONVERTIDO"}:
                    badge = {"label": "Emitido", "class": "text-bg-success"}
                elif quote_status in {"ANULADO", "RECHAZADO", "VENCIDO"}:
                    badge = {"label": "Anulado", "class": "text-bg-danger"}
                elif quote_status in {"PENDIENTE", "ENVIADO"}:
                    badge = {"label": "Pendiente", "class": "text-bg-warning"}
                else:
                    badge = {"label": "En proceso", "class": "text-bg-primary"}
                billing_history_rows.append(
                    {
                        "origin": "quote",
                        "date": quote.date,
                        "number": quote.number or f"P-{quote.id:06d}",
                        "client": quote.client.name if quote.client else (quote.consumer_name or "Consumidor final"),
                        "doc_type": "Presupuesto",
                        "amount": float(quote.total_amount or 0),
                        "status": badge,
                        "sale_id": None,
                        "quote_id": quote.id,
                        "can_email": True,
                        "can_duplicate": True,
                        "can_annul": quote_status != "CONVERTIDO",
                    }
                )

            billing_history_rows.sort(key=lambda item: item.get("date") or datetime.min, reverse=True)
            billing_last_receipt = next((item for item in billing_history_rows if item.get("status", {}).get("label") == "Emitido"), None)
            if billing_last_receipt is None:
                billing_last_receipt = billing_history_rows[0] if billing_history_rows else None

    return render_template(
        "company_billing/settings.html",
        company=company,
        users=users,
        cash_rows=cash_rows,
        recent_sales=recent_sales,
        cash_summary=cash_summary,
        subscription=subscription,
        current_plan=plan,
        plan_expiration=_subscription_expiration(subscription, company),
        users_metric=users_metric,
        usage_snapshot=usage_snapshot,
        pin_verified=pin_verified,
        settings_panel=settings_panel,
        pin_created_at=pin_created_at,
        pin_last_used_at=pin_last_used_at,
        pin_bootstrap_reveal=pin_bootstrap_reveal,
        date_from=date_from_raw,
        date_to=date_to_raw,
        pin_block_seconds=CompanySecurityService.remaining_block_seconds(company),
        employee_search=employee_search,
        employee_role=employee_role,
        employee_status=employee_status,
        employee_permissions=EMPLOYEE_PERMISSIONS,
        company_preferences=company_preferences,
        printer_settings=printer_settings,
        schedules_settings=schedules_settings,
        schedule_assignments=schedule_assignments,
        mercado_pago_connection_summary=mercado_pago_connection_summary,
        active_employees=active_employees,
        device_rows=device_rows,
        cash_sessions_recent=cash_sessions_recent,
        open_cash_session=open_cash_session,
        backups=backups,
        backup_plan=backup_plan,
        backup_storage_used=backup_storage_used,
        backup_automation=backup_automation,
        backup_summaries=backup_summaries,
        selected_backup=selected_backup,
        selected_backup_summary=selected_backup_summary,
        backup_section_options=BackupService.restore_section_options(),
        preview_backup_id=preview_backup_id,
        format_size=_format_size,
        company_dashboard=company_dashboard,
        billing_config=billing_config,
        billing_status=billing_status,
        billing_document_types=BILLING_DOCUMENT_TYPES,
        billing_enabled_documents=billing_enabled_documents,
        billing_last_receipt=billing_last_receipt,
        billing_history_rows=billing_history_rows,
        multi_branch_access=multi_branch_access,
        arca_plan_access=arca_plan_access,
        company_branches=company_branches,
        branch_user_access=branch_user_access,
        branch_receipt_settings=branch_receipt_settings,
        branch_transfer_history=branch_transfer_history,
        branch_transfer_actors=branch_transfer_actors,
        pending_branch_user_assignment=pending_branch_user_assignment,
        branch_limit=branch_limit,
        active_branch_count=active_branch_count,
    )

@bp.route("/company-settings/day-activity")
@company_admin_required
def company_settings_day_activity():
    from app import CashMovement, CashSession, Company, Expense, PurchaseOrder, Quote, Sale
    from services.sales_calculation_service import is_confirmed_sale_status

    company_id = getattr(current_user, "company_id", None)
    company = _load_company(company_id)
    blocked = _pin_guard(company)
    if blocked is not None:
        return jsonify({"success": False, "error": "Debes validar PIN para consultar la actividad diaria."}), 403

    selected_date = parse_date_yyyy_mm_dd(request.args.get("date"))
    if selected_date is None:
        return jsonify({"success": False, "error": "Fecha inválida."}), 400

    selected_day = selected_date.date()
    day_start = datetime.combine(selected_day, datetime.min.time())
    day_end = day_start + timedelta(days=1)
    activities = []

    sales = (
        Sale.query.filter(Sale.company_id == company.id, Sale.date >= day_start, Sale.date < day_end)
        .order_by(Sale.date.asc(), Sale.id.asc())
        .all()
    )
    confirmed_sales = [sale for sale in sales if is_confirmed_sale_status(sale.status)]
    for sale in sales:
        activities.append(
            {
                "time": sale.date.strftime("%H:%M") if sale.date else "--:--",
                "kind": "sale",
                "title": f"Venta #{sale.id}",
                "detail": sale.customer or "Consumidor final",
                "amount": float(sale.total_amount or 0),
                "status": sale.status or "confirmada",
            }
        )

    purchases = (
        PurchaseOrder.query.filter(PurchaseOrder.company_id == company.id, PurchaseOrder.date >= day_start, PurchaseOrder.date < day_end)
        .order_by(PurchaseOrder.date.asc(), PurchaseOrder.id.asc())
        .all()
    )
    for purchase in purchases:
        activities.append(
            {
                "time": purchase.date.strftime("%H:%M") if purchase.date else "--:--",
                "kind": "purchase",
                "title": f"Compra #{purchase.id}",
                "detail": purchase.supplier.name if purchase.supplier else "Sin proveedor",
                "amount": float(purchase.total_amount or 0),
                "status": purchase.status or "recibida",
            }
        )

    expenses = (
        Expense.query.filter(Expense.company_id == company.id, Expense.date >= day_start, Expense.date < day_end)
        .order_by(Expense.date.asc(), Expense.id.asc())
        .all()
    )
    for expense in expenses:
        activities.append(
            {
                "time": expense.date.strftime("%H:%M") if expense.date else "--:--",
                "kind": "expense",
                "title": expense.category or "Gasto",
                "detail": expense.description or "Sin descripción",
                "amount": float(expense.amount or 0),
                "status": expense.payment_method or "registrado",
            }
        )

    movements = (
        CashMovement.query.filter(CashMovement.company_id == company.id, CashMovement.created_at >= day_start, CashMovement.created_at < day_end)
        .order_by(CashMovement.created_at.asc(), CashMovement.id.asc())
        .all()
    )
    for movement in movements:
        if movement.sale_id:
            continue
        activities.append(
            {
                "time": movement.created_at.strftime("%H:%M") if movement.created_at else "--:--",
                "kind": "cash",
                "title": f"Caja: {(movement.movement_type or 'movimiento').title()}",
                "detail": movement.description or movement.category or "Movimiento manual",
                "amount": float(movement.amount or 0),
                "status": movement.category or "caja",
            }
        )

    quotes = (
        Quote.query.filter(Quote.company_id == company.id, Quote.date >= day_start, Quote.date < day_end)
        .order_by(Quote.date.asc(), Quote.id.asc())
        .all()
    )
    for quote in quotes:
        activities.append(
            {
                "time": quote.date.strftime("%H:%M") if quote.date else "--:--",
                "kind": "quote",
                "title": f"Presupuesto {quote.number or ('P-' + str(quote.id))}",
                "detail": quote.consumer_name or (quote.client.name if quote.client else "Consumidor final"),
                "amount": float(quote.total_amount or 0),
                "status": quote.status or "BORRADOR",
            }
        )

    sessions = (
        CashSession.query.filter(
            CashSession.company_id == company.id,
            ((CashSession.opened_at >= day_start) & (CashSession.opened_at < day_end))
            | ((CashSession.closed_at >= day_start) & (CashSession.closed_at < day_end)),
        )
        .order_by(CashSession.opened_at.asc(), CashSession.id.asc())
        .all()
    )
    for cash_session in sessions:
        if cash_session.opened_at and day_start <= cash_session.opened_at < day_end:
            activities.append(
                {
                    "time": cash_session.opened_at.strftime("%H:%M"),
                    "kind": "cash-session",
                    "title": f"Caja #{cash_session.id} abierta",
                    "detail": cash_session.user.name if cash_session.user else "Usuario",
                    "amount": float(cash_session.opening_amount or 0),
                    "status": "abierta",
                }
            )
        if cash_session.closed_at and day_start <= cash_session.closed_at < day_end:
            activities.append(
                {
                    "time": cash_session.closed_at.strftime("%H:%M"),
                    "kind": "cash-session",
                    "title": f"Caja #{cash_session.id} cerrada",
                    "detail": cash_session.closing_note or "Arqueo de caja",
                    "amount": float(cash_session.closing_amount or 0),
                    "status": "cerrada",
                }
            )

    activities.sort(key=lambda item: item["time"])
    return jsonify(
        {
            "success": True,
            "date": selected_day.isoformat(),
            "summary": {
                "sales_count": len(confirmed_sales),
                "sales_total": float(sum((sale.total_amount or 0) for sale in confirmed_sales)),
                "purchases_total": float(sum((purchase.total_amount or 0) for purchase in purchases)),
                "expenses_total": float(sum((expense.amount or 0) for expense in expenses)),
                "cash_movements_total": float(sum((movement.amount or 0) for movement in movements if not movement.sale_id)),
                "quotes_count": len(quotes),
                "cash_sessions_count": len(sessions),
            },
            "activities": activities,
        }
    )


def _billing_business_config(company):
    return BusinessBillingService.load_config(company)


def _active_fiscal_demo_company_or_404():
    """Return the signed-in tenant's active company for isolated DEMO simulations.

    Fiscal identity, CUIT values and ARCA profiles are deliberately irrelevant:
    the simulator never reads or changes those settings.
    """
    from app import Company

    company_id = getattr(current_user, "company_id", None)
    if not company_id:
        abort(404)
    return Company.query.filter_by(id=company_id, active=True).first_or_404()

def _billing_collect_filters():
    return BusinessBillingService.parse_filter_values(request.args)


@bp.route("/facturacion")
@business_billing_view_required
def business_billing_hub():
    from app import Branch, Company, User
    from services.fiscal.setup_requirements import get_fiscal_setup_requirements

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    arca_plan_access = _arca_plan_access(company)
    # The fiscal POS wizard must offer exactly the same active branches
    # considered by get_point_of_sale_readiness(). Historical/inactive
    # branches can otherwise look selectable while readiness rejects them.
    fiscal_branches = (
        Branch.query.filter_by(company_id=company.id, active=True)
        .order_by(Branch.name.asc(), Branch.id.asc())
        .all()
    )
    config = _billing_business_config(company)
    fiscal_config = config.get("fiscal") or {}
    fiscal_requirements = get_fiscal_setup_requirements(
        config.get("documents_enabled") or {},
        fiscal_config.get("iva_condition_id"),
    )
    filters = _billing_collect_filters()
    rows = BusinessBillingService.list_documents(company.id, config, filters)
    dashboard = BusinessBillingService.build_dashboard(company.id, config)
    reports = BusinessBillingService.report_summary(rows)

    from stockarmobile.company_memberships import get_company_users
    users = get_company_users(company.id, active_only=True)
    selected_tab = (request.args.get("tab") or "dashboard").strip().lower()
    if selected_tab not in {
        "dashboard",
        "fiscal",
        "comprobantes",
        "numeracion",
        "puntos-venta",
        "plantillas",
        "emision",
        "electronica",
        "reportes",
    }:
        selected_tab = "dashboard"
    if selected_tab in _ARCA_PLAN_TABS and not arca_plan_access.allowed:
        selected_tab = "arca_upgrade"

    return render_template(
        "company_billing/business_billing.html",
        company=company,
        fiscal_branches=fiscal_branches,
        config=config,
        fiscal_requirements=fiscal_requirements,
        dashboard=dashboard,
        rows=rows,
        reports=reports,
        filters=filters,
        users=users,
        selected_tab=selected_tab,
        arca_plan_access=arca_plan_access,
        document_types=BusinessBillingService.DOCUMENT_TYPES,
        is_admin=((getattr(current_user, "role", None) or "").strip().lower() == "admin"),
        has_view_access=_can_view_business_billing(current_user),
        next_number_preview=BusinessBillingService.next_number_preview,
    )


@bp.route("/facturacion/fiscal", methods=["POST"])
@business_billing_admin_required
def business_billing_save_fiscal():
    from app import Company, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    config = _billing_business_config(company)

    fiscal = config.get("fiscal") or {}
    fiscal["tax_id"] = (request.form.get("tax_id") or "").strip()[:50]
    fiscal["legal_name"] = (request.form.get("legal_name") or "").strip()[:160]
    fiscal["iva_condition"] = (request.form.get("iva_condition") or "").strip()[:80]
    issuer_iva_condition = str(request.form.get("iva_condition_id") or "").strip()
    allowed_issuer_iva_conditions = {"1", "4", "6", "13", "16"}
    if issuer_iva_condition and issuer_iva_condition not in allowed_issuer_iva_conditions:
        flash("La condición fiscal del emisor no es válida.", "danger")
        return redirect(url_for("company_billing.business_billing_hub", tab="fiscal"))
    fiscal["iva_condition_id"] = int(issuer_iva_condition) if issuer_iva_condition else None
    fiscal["gross_income"] = (request.form.get("gross_income") or "").strip()[:80]
    fiscal["jurisdiction"] = (request.form.get("jurisdiction") or "").strip()[:120]
    fiscal["activity_start"] = (request.form.get("activity_start") or "").strip()[:20]
    fiscal["fiscal_address"] = (request.form.get("fiscal_address") or "").strip()[:255]
    fiscal["branch_name"] = (request.form.get("branch_name") or "").strip()[:80] or "Casa central"
    config["fiscal"] = fiscal

    company.tax_id = fiscal["tax_id"] or None
    company.legal_name = fiscal["legal_name"] or None
    if fiscal["fiscal_address"]:
        company.address = fiscal["fiscal_address"]

    BusinessBillingService.save_config(company, config)
    record_audit(
        action="business_billing_fiscal_update",
        entity="company",
        entity_id=company.id,
        detail="Configuracion fiscal del negocio actualizada.",
        ip_address=request.remote_addr,
    )
    db.session.commit()
    flash("Configuración fiscal actualizada.", "success")
    return redirect(url_for("company_billing.business_billing_hub", tab="fiscal"))


@bp.route("/facturacion/documentos", methods=["POST"])
@business_billing_admin_required
def business_billing_save_documents():
    from app import Company, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    config = _billing_business_config(company)

    docs = config.get("documents_enabled") or {}
    for key, _label in BusinessBillingService.DOCUMENT_TYPES:
        docs[key] = bool(request.form.get(f"doc_{key}"))
    config["documents_enabled"] = docs

    BusinessBillingService.save_config(company, config)
    record_audit(
        action="business_billing_documents_update",
        entity="company",
        entity_id=company.id,
        detail="Tipos de comprobantes actualizados.",
        ip_address=request.remote_addr,
    )
    db.session.commit()
    flash("Tipos de comprobantes guardados.", "success")
    return redirect(url_for("company_billing.business_billing_hub", tab="comprobantes"))


@bp.route("/facturacion/numeracion", methods=["POST"])
@business_billing_admin_required
def business_billing_save_numbering():
    from app import Company, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    config = _billing_business_config(company)

    active_pos = BusinessBillingService._normalize_pos_number(request.form.get("active_pos") or config.get("active_pos"))
    config["active_pos"] = active_pos
    points = config.get("points_of_sale") or []
    for point in points:
        point["active"] = point.get("number") == active_pos
    if not any(point.get("number") == active_pos for point in points):
        points.append({
            "number": active_pos,
            "description": f"Punto de venta {active_pos}",
            "branch": (config.get("fiscal") or {}).get("branch_name") or "Casa central",
            "active": True,
        })
    config["points_of_sale"] = points

    numbering = config.get("numbering") or {}
    for key, _label in BusinessBillingService.DOCUMENT_TYPES:
        current = (request.form.get(f"numbering_{key}") or "").strip()[:20]
        if current:
            numbering[key] = current
    config["numbering"] = numbering

    BusinessBillingService.save_config(company, config)
    record_audit(
        action="business_billing_numbering_update",
        entity="company",
        entity_id=company.id,
        detail="Numeracion de comprobantes actualizada.",
        ip_address=request.remote_addr,
    )
    db.session.commit()
    flash("Numeración actualizada.", "success")
    return redirect(url_for("company_billing.business_billing_hub", tab="numeracion"))


@bp.route("/facturacion/numeracion/reset", methods=["POST"])
@business_billing_admin_required
def business_billing_reset_numbering():
    from app import Company, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    config = _billing_business_config(company)
    active_pos = config.get("active_pos") or "00001"

    target_doc_type = (request.form.get("doc_type") or "").strip().lower()
    numbering = config.get("numbering") or {}
    all_types = {key for key, _label in BusinessBillingService.DOCUMENT_TYPES}
    if target_doc_type and target_doc_type in all_types:
        numbering[target_doc_type] = f"{active_pos}-00000001"
        detail = f"Numeracion reiniciada para {target_doc_type}."
    else:
        for key in all_types:
            numbering[key] = f"{active_pos}-00000001"
        detail = "Numeracion reiniciada para todos los comprobantes."
    config["numbering"] = numbering

    BusinessBillingService.save_config(company, config)
    record_audit(
        action="business_billing_numbering_reset",
        entity="company",
        entity_id=company.id,
        detail=detail,
        ip_address=request.remote_addr,
    )
    db.session.commit()
    flash("Numeración reiniciada correctamente.", "success")
    return redirect(url_for("company_billing.business_billing_hub", tab="numeracion"))


@bp.route("/facturacion/puntos-venta/add", methods=["POST"])
@business_billing_admin_required
def business_billing_pos_add():
    from app import Company, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    config = _billing_business_config(company)
    points = config.get("points_of_sale") or []

    number = BusinessBillingService._normalize_pos_number(request.form.get("number") or "")
    if any(item.get("number") == number for item in points):
        flash("Ese punto de venta ya existe.", "warning")
        return redirect(url_for("company_billing.business_billing_hub", tab="puntos-venta"))

    points.append(
        {
            "number": number,
            "description": (request.form.get("description") or "").strip()[:80] or f"Punto de venta {number}",
            "branch": (request.form.get("branch") or "").strip()[:80] or "Casa central",
            "active": False,
        }
    )
    points.sort(key=lambda item: item.get("number") or "00000")
    config["points_of_sale"] = points

    BusinessBillingService.save_config(company, config)
    record_audit(
        action="business_billing_pos_add",
        entity="company",
        entity_id=company.id,
        detail=f"Punto de venta agregado {number}.",
        ip_address=request.remote_addr,
    )
    db.session.commit()
    flash("Punto de venta agregado.", "success")
    return redirect(url_for("company_billing.business_billing_hub", tab="puntos-venta"))


@bp.route("/facturacion/puntos-venta/update", methods=["POST"])
@business_billing_admin_required
def business_billing_pos_update():
    from app import Company, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    config = _billing_business_config(company)
    points = config.get("points_of_sale") or []

    number = BusinessBillingService._normalize_pos_number(request.form.get("number") or "")
    target = next((item for item in points if item.get("number") == number), None)
    if target is None:
        flash("No se encontró el punto de venta.", "warning")
        return redirect(url_for("company_billing.business_billing_hub", tab="puntos-venta"))

    target["description"] = (request.form.get("description") or target.get("description") or "").strip()[:80]
    target["branch"] = (request.form.get("branch") or target.get("branch") or "Casa central").strip()[:80]
    target["active"] = bool(request.form.get("active"))
    if target["active"]:
        config["active_pos"] = number
        for item in points:
            item["active"] = item.get("number") == number

    config["points_of_sale"] = points
    BusinessBillingService.save_config(company, config)
    record_audit(
        action="business_billing_pos_update",
        entity="company",
        entity_id=company.id,
        detail=f"Punto de venta actualizado {number}.",
        ip_address=request.remote_addr,
    )
    db.session.commit()
    flash("Punto de venta actualizado.", "success")
    return redirect(url_for("company_billing.business_billing_hub", tab="puntos-venta"))


@bp.route("/facturacion/puntos-venta/toggle", methods=["POST"])
@business_billing_admin_required
def business_billing_pos_toggle():
    from app import Company, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    config = _billing_business_config(company)
    points = config.get("points_of_sale") or []

    number = BusinessBillingService._normalize_pos_number(request.form.get("number") or "")
    target = next((item for item in points if item.get("number") == number), None)
    if target is None:
        flash("No se encontró el punto de venta.", "warning")
        return redirect(url_for("company_billing.business_billing_hub", tab="puntos-venta"))

    target["active"] = not bool(target.get("active"))
    if target["active"]:
        config["active_pos"] = number
        for item in points:
            item["active"] = item.get("number") == number
    elif config.get("active_pos") == number:
        target["active"] = True
        flash("Debe quedar al menos un punto de venta activo.", "warning")
        return redirect(url_for("company_billing.business_billing_hub", tab="puntos-venta"))

    config["points_of_sale"] = points
    BusinessBillingService.save_config(company, config)
    record_audit(
        action="business_billing_pos_toggle",
        entity="company",
        entity_id=company.id,
        detail=f"Punto de venta {'activado' if target['active'] else 'desactivado'} {number}.",
        ip_address=request.remote_addr,
    )
    db.session.commit()
    flash("Estado del punto de venta actualizado.", "success")
    return redirect(url_for("company_billing.business_billing_hub", tab="puntos-venta"))


@bp.route("/facturacion/plantillas", methods=["POST"])
@business_billing_admin_required
def business_billing_save_templates():
    from app import Company, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    config = _billing_business_config(company)

    tpl = config.get("template") or {}
    tpl["logo"] = (request.form.get("logo") or "").strip()[:255]
    tpl["footer"] = (request.form.get("footer") or "").strip()[:500]
    tpl["commercial_terms"] = (request.form.get("commercial_terms") or "").strip()[:1000]
    tpl["observations"] = (request.form.get("observations") or "").strip()[:1000]
    tpl["show_qr"] = bool(request.form.get("show_qr"))
    tpl["show_barcode"] = bool(request.form.get("show_barcode"))
    tpl["format_a4"] = bool(request.form.get("format_a4"))
    tpl["format_ticket_58"] = bool(request.form.get("format_ticket_58"))
    tpl["format_ticket_80"] = bool(request.form.get("format_ticket_80"))
    config["template"] = tpl

    BusinessBillingService.save_config(company, config)
    record_audit(
        action="business_billing_template_update",
        entity="company",
        entity_id=company.id,
        detail="Plantillas de comprobante actualizadas.",
        ip_address=request.remote_addr,
    )
    db.session.commit()
    flash("Plantilla guardada correctamente.", "success")
    return redirect(url_for("company_billing.business_billing_hub", tab="plantillas"))


@bp.route("/facturacion/emision", methods=["POST"])
@business_billing_admin_required
def business_billing_save_emission():
    from app import Company, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    config = _billing_business_config(company)

    emission = config.get("emission") or {}
    emission["auto_numbering"] = bool(request.form.get("auto_numbering"))
    emission["auto_print"] = bool(request.form.get("auto_print"))
    emission["send_pdf_email"] = bool(request.form.get("send_pdf_email"))
    emission["send_whatsapp_prepared"] = bool(request.form.get("send_whatsapp_prepared"))
    emission["copies"] = max(1, int(request.form.get("copies", 1) or 1))
    emission["currency"] = (request.form.get("currency") or "ARS").strip()[:10]
    emission["decimals"] = max(0, min(4, int(request.form.get("decimals", 2) or 2)))
    emission["default_format"] = (request.form.get("default_format") or "a4").strip()[:20]
    emission["default_template"] = (request.form.get("default_template") or "estandar").strip()[:60]
    config["emission"] = emission

    BusinessBillingService.save_config(company, config)
    record_audit(
        action="business_billing_emission_update",
        entity="company",
        entity_id=company.id,
        detail="Configuracion de emision actualizada.",
        ip_address=request.remote_addr,
    )
    db.session.commit()
    flash("Configuración de emisión actualizada.", "success")
    return redirect(url_for("company_billing.business_billing_hub", tab="emision"))


@bp.route("/facturacion/electronica", methods=["POST"])
@business_billing_admin_required
def business_billing_save_electronic():
    # The former form stored free-text certificate/CAE placeholders in
    # Company.preferences_json. Keep the URL for old bookmarked forms, but
    # refuse writes; the new fiscal gateway uses encrypted, validated storage.
    flash(
        "La configuración anterior fue reemplazada. Usá la sección de Integración fiscal ARCA; "
        "las credenciales se validan y cifran antes de guardarse.",
        "info",
    )
    return redirect(url_for("company_billing.business_billing_hub", tab="electronica"))


@bp.route("/facturacion/reportes/export")
@business_billing_view_required
def business_billing_export_reports():
    from app import Company

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    config = _billing_business_config(company)
    filters = _billing_collect_filters()
    rows = BusinessBillingService.list_documents(company.id, config, filters)
    export_format = (request.args.get("format") or "csv").strip().lower()
    base_name = f"comprobantes_{company.id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"

    if export_format == "excel":
        buffer = BusinessBillingService.export_excel(rows)
        return send_file(
            buffer,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            as_attachment=True,
            download_name=f"{base_name}.xlsx",
        )
    if export_format == "pdf":
        buffer = BusinessBillingService.export_pdf(rows)
        return send_file(
            buffer,
            mimetype="application/pdf",
            as_attachment=True,
            download_name=f"{base_name}.pdf",
        )

    buffer = BusinessBillingService.export_csv(rows)
    return send_file(
        buffer,
        mimetype="text/csv",
        as_attachment=True,
        download_name=f"{base_name}.csv",
    )


@bp.route("/facturacion/comprobantes/venta/<int:sale_id>/anular", methods=["POST"])
@business_billing_admin_required
def business_billing_annul_sale(sale_id):
    from app import Company, Sale, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    sale = Sale.query.filter_by(id=sale_id, company_id=company_id).first_or_404()

    # The legacy internal-document action must never mark a sale as annulled
    # while an ARCA CAE is authorized or its result remains indeterminate.
    from services.sales.sale_service import SaleService
    try:
        SaleService._ensure_fiscal_sale_mutable(sale, operation="annul")
    except ValueError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("company_billing.business_billing_hub", tab="dashboard"))

    if (sale.status or "").strip().lower() in {"anulada", "cancelada", "rechazada"}:
        flash("La venta ya estaba anulada.", "warning")
        return redirect(url_for("company_billing.business_billing_hub", tab="dashboard"))

    sale.status = "anulada"
    BusinessBillingService.mark_sale_document_annulled(db.session, company_id=company.id, sale_id=sale.id)
    record_audit(
        action="business_billing_sale_annul",
        entity="sale",
        entity_id=sale.id,
        detail=f"Comprobante de venta anulado desde Facturacion. venta_id={sale.id}",
        ip_address=request.remote_addr,
    )
    db.session.commit()
    flash("Comprobante comercial interno anulado. Esta acción no anula una factura autorizada por ARCA.", "success")
    return redirect(url_for("company_billing.business_billing_hub", tab="dashboard"))


@bp.route("/facturacion/comprobantes/venta/<int:sale_id>/emitir", methods=["POST"])
@business_billing_admin_required
def business_billing_issue_sale_document(sale_id):
    from app import Company, Sale, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    sale = Sale.query.filter_by(id=sale_id, company_id=company.id).first_or_404()

    config = _billing_business_config(company)
    doc_type = ((getattr(sale, "tipo_comprobante", None) or "factura_b") or "factura_b").strip().lower()
    enabled = bool((config.get("documents_enabled") or {}).get(doc_type, False))
    if not enabled:
        flash("El tipo de comprobante no está habilitado en configuración.", "warning")
        return redirect(url_for("company_billing.business_billing_hub", tab="dashboard"))

    try:
        BusinessBillingService.issue_sale_document(
            db.session,
            company=company,
            sale=sale,
            config=config,
            emitted_by_user_id=current_user.id,
            metadata={"origin": "business_billing_issue_sale_document", "ip": request.remote_addr},
        )
        BusinessBillingService.save_config(company, config)
        record_audit(
            action="business_billing_sale_issue",
            entity="sale",
            entity_id=sale.id,
            detail=f"Comprobante emitido para venta {sale.id}.",
            ip_address=request.remote_addr,
        )
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "warning")
        return redirect(url_for("company_billing.business_billing_hub", tab="dashboard"))
    except IntegrityError:
        db.session.rollback()
        flash("No se pudo emitir el comprobante por conflicto de numeración. Reintenta.", "danger")
        return redirect(url_for("company_billing.business_billing_hub", tab="dashboard"))

    flash("Comprobante comercial interno creado. No es una factura electrónica autorizada por ARCA ni contiene CAE.", "success")
    return redirect(url_for("company_billing.business_billing_hub", tab="dashboard"))


@bp.route("/facturacion/comprobantes/venta/<int:sale_id>/email", methods=["POST"])
@business_billing_view_required
def business_billing_sale_email_ready(sale_id):
    from app import Sale, db, record_audit

    company_id = getattr(current_user, "company_id", None)
    sale = Sale.query.filter_by(id=sale_id, company_id=company_id).first_or_404()

    client_email = getattr(getattr(sale, "client", None), "email", None)
    if not client_email:
        flash("La venta no tiene cliente con email registrado.", "warning")
        return redirect(url_for("company_billing.business_billing_hub", tab="dashboard"))

    record_audit(
        action="business_billing_sale_email_ready",
        entity="sale",
        entity_id=sale.id,
        detail=f"Envio por email preparado para venta {sale.id}.",
        ip_address=request.remote_addr,
    )
    db.session.commit()
    flash("Estructura de envío por email preparada para este comprobante.", "info")
    return redirect(url_for("company_billing.business_billing_hub", tab="dashboard"))


@bp.route("/facturacion/comprobantes/venta/<int:sale_id>/whatsapp", methods=["POST"])
@business_billing_view_required
def business_billing_sale_whatsapp(sale_id):
    return redirect(url_for("sales.share_whatsapp", sale_id=sale_id))


@bp.route("/facturacion/comprobantes/presupuesto/<int:quote_id>/whatsapp", methods=["POST"])
@business_billing_view_required
def business_billing_quote_whatsapp(quote_id):
    return redirect(url_for("quotes.share_whatsapp", quote_id=quote_id))


@bp.route("/facturacion/comprobantes/presupuesto/<int:quote_id>/email", methods=["POST"])
@business_billing_view_required
def business_billing_quote_email(quote_id):
    return redirect(url_for("quotes.email_quote", quote_id=quote_id))


@bp.route("/webhooks/mercadopago", methods=["POST"])
@csrf.exempt
def webhook_mercadopago():
    from app import db, record_audit
    from app import WebhookEvent

    payload = request.get_json(silent=True) or {}
    if str(payload.get("type") or "").lower() == "order":
        # Additive dispatch for Point Orders. Existing payment/preapproval
        # notifications continue through WebhookService unchanged.
        from mercadopago_point import process_point_order_webhook
        return process_point_order_webhook()

    webhook_service = WebhookService()
    try:
        result = webhook_service.process(db_session=db.session, headers=dict(request.headers), payload=payload)
        record_audit(action="webhook_mercadopago", entity="webhook", detail=f"Webhook procesado: {result.get('status')}")
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            event_key = result.get("event_key")
            if event_key and WebhookEvent.query.filter_by(event_key=event_key).first():
                current_app.logger.info("Webhook Mercado Pago duplicado ignorado: %s", event_key)
                return jsonify({"ok": True, "result": {"status": "duplicate", "event_key": event_key}}), 200
            raise
        return jsonify({"ok": True, "result": result}), 200
    except IntegrityError as exc:
        current_app.logger.exception("Webhook Mercado Pago rechazado por integridad: %s", exc)
        db.session.rollback()
        try:
            webhook_service.persist_failed_authorized_payment(
                db_session=db.session,
                headers=dict(request.headers),
                payload=payload,
            )
        except Exception as persist_exc:
            db.session.rollback()
            current_app.logger.warning(
                "No se pudo persistir el webhook firmado para reconciliación; error_type=%s",
                type(persist_exc).__name__,
            )
        return jsonify({"ok": False, "error": "No se pudo procesar la notificación por una inconsistencia interna."}), 400
    except Exception as exc:
        current_app.logger.exception("Webhook Mercado Pago rechazado: %s", exc)
        db.session.rollback()
        try:
            webhook_service.persist_failed_authorized_payment(
                db_session=db.session,
                headers=dict(request.headers),
                payload=payload,
            )
        except Exception as persist_exc:
            db.session.rollback()
            current_app.logger.warning(
                "No se pudo persistir el webhook firmado para reconciliación; error_type=%s",
                type(persist_exc).__name__,
            )
        return jsonify({"ok": False, "error": "No se pudo procesar la notificación."}), 400


def _branch_vendor_qr_preview(company, payment):
    from services.ai_agent.branch_vendor_service import parse_external_reference
    if payment is None or int(payment.company_id or 0) != int(company.id) or payment.provider != "mercadopago_branch_vendor_qr":
        return None
    parts = parse_external_reference(payment.external_reference)
    if parts.get("flow") != "branch_vendor_qr" or parts.get("branch_vendor_agent") != "true":
        return None
    try:
        stored = json.loads(payment.payload_json or "{}")
    except (TypeError, ValueError):
        stored = {}
    url = str(stored.get("init_point") or stored.get("sandbox_init_point") or "").strip()
    status = str(payment.status or "pending").lower()
    state = "paid" if status == "approved" else "pending" if status in {"pending", "in_process", "authorized"} and url else "pending_recovery" if status in {"pending", "in_process", "authorized"} else "failed"
    from app import Branch
    branch = Branch.query.filter_by(id=int(parts.get("branch_id") or 0), company_id=company.id).first()
    return {
        "payment_record_id": payment.id,
        "branch_id": branch.id if branch else None,
        "branch_name": branch.name if branch else "Sucursal",
        "amount": float(payment.amount or 0),
        "status": state,
        "payment_status": status,
        "checkout_url": url if state == "pending" else "",
        "qr_data_uri": BillingService._qr_data_uri(url) if state == "pending" else "",
    }


def _ensure_branch_vendor_qr_preference(company, branch, license_row, payment):
    from urllib.parse import urlparse
    from app import PaymentHistory, db
    from services.ai_agent.branch_vendor_service import parse_external_reference
    from services.mercadopago_service import MercadoPagoService
    from services.billing_notification_service import NotificationService

    parts = parse_external_reference(payment.external_reference)
    expected = {
        "flow": "branch_vendor_qr",
        "branch_vendor_agent": "true",
        "company_id": str(company.id),
        "branch_id": str(branch.id),
        "license_id": str(license_row.id),
        "payment_record_id": str(payment.id),
    }
    if any(parts.get(key) != value for key, value in expected.items()):
        raise ValueError("El QR no coincide con la licencia y sucursal seleccionadas.")
    response = MercadoPagoService().create_branch_vendor_qr_preference(
        title=f"StockArMobile Vendedor IA - {branch.name}",
        amount=float(payment.amount or 0),
        external_reference=payment.external_reference,
        company_id=company.id,
        branch_id=branch.id,
        license_id=license_row.id,
        payment_record_id=payment.id,
        user_id=int(payment.user_id or 0),
    )
    preference_id = str(response.get("id") or "").strip()
    checkout_url = str(response.get("init_point") or response.get("sandbox_init_point") or "").strip()
    host = urlparse(checkout_url)
    allowed = {
        "mercadopago.com", "www.mercadopago.com", "sandbox.mercadopago.com",
        "mercadopago.com.ar", "www.mercadopago.com.ar", "sandbox.mercadopago.com.ar",
        "www.mercadopago.com.br", "www.mercadopago.com.mx", "www.mercadopago.cl",
        "www.mercadopago.com.co", "www.mercadopago.com.uy", "www.mercadopago.com.pe",
    }
    if current_app.testing and host.hostname == "mp.test":
        allowed.add("mp.test")
    if not preference_id or host.scheme != "https" or host.hostname not in allowed:
        raise RuntimeError("Mercado Pago no devolvió un checkout QR válido para la sucursal.")
    payment.preference_id = preference_id
    payment.payload_json = json.dumps(response, ensure_ascii=False)
    if not PaymentHistory.query.filter_by(company_id=company.id, payment_id=payment.id, event="branch_vendor_qr_checkout_preference_created", event_id=preference_id).first():
        NotificationService.record_event(
            db.session,
            company_id=company.id,
            payment_id=payment.id,
            event="branch_vendor_qr_checkout_preference_created",
            detail=f"QR manual de Vendedor IA para {branch.name}; 30 días sin renovación automática.",
            source="mercadopago",
            status="pending",
            event_id=preference_id,
            payload=response,
            user_id=payment.user_id,
        )
    db.session.commit()
    return _branch_vendor_qr_preview(company, payment)


@bp.post("/subscription/branch-vendor/checkout")
@company_admin_required
def create_branch_vendor_checkout():
    from decimal import Decimal
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit, urlparse
    from app import Branch, Company, Payment, db
    from services.ai_agent.branch_vendor_service import (
        branch_vendor_access,
        ensure_license,
        monthly_price_ars,
        parse_external_reference,
        sync_preapproval,
    )
    from services.ai_agent.usage_service import can_use_ai_feature
    from services.mercadopago_service import MercadoPagoService

    company = Company.query.filter_by(id=getattr(current_user, "company_id", None), active=True).first_or_404()
    branch = Branch.query.filter_by(id=request.form.get("branch_id", type=int), company_id=company.id, active=True).first()
    target = url_for("ai_agents.agent", agent="vendedor", _anchor="branch-vendors")
    if branch is None:
        return _checkout_error_response("La sucursal no existe o está inactiva.", target, status_code=404)
    if branch.is_default:
        return _checkout_error_response("La sucursal principal ya incluye el Vendedor IA en el plan.", target)
    base = can_use_ai_feature(company, "vendedor")
    if not base.allowed:
        return _checkout_error_response(base.reason or "La empresa necesita un plan IA con Vendedor IA.", url_for("ai_agents.agent", agent="planes"), status_code=403)
    method = str(request.form.get("payment_method") or "automatic").lower()
    if method not in {"qr", "automatic"}:
        return _checkout_error_response("Modalidad de pago inválida.", target)
    price = monthly_price_ars()
    if price <= Decimal("0.00"):
        return _checkout_error_response("El precio de la licencia adicional todavía no fue configurado por SuperAdmin.", target, status_code=409)

    try:
        license_row = ensure_license(company.id, branch.id, lock=True)

        if method == "qr":
            license_row.amount = price
            license_row.currency = "ARS"
            db.session.flush()
            monthly_reference_exists = bool(
                str(license_row.payment_mode or "").lower() == "automatic"
                and (license_row.preapproval_id or license_row.external_reference)
            )
            if monthly_reference_exists and (
                bool(license_row.auto_renew)
                or str(license_row.status or "").lower() == "pending"
                or branch_vendor_access(company, branch).get("allowed")
            ):
                raise ValueError(
                    "Esta sucursal tiene una autorización mensual activa o pendiente de conciliación. "
                    "Reintentá o cancelá la modalidad mensual antes de generar un QR."
                )
            for candidate in Payment.query.filter(
                Payment.company_id == company.id,
                Payment.provider == "mercadopago_branch_vendor_qr",
                Payment.status.in_(("pending", "in_process", "authorized")),
            ).order_by(Payment.id.desc()).all():
                preview = _branch_vendor_qr_preview(company, candidate)
                if preview and preview.get("branch_id") == branch.id:
                    if preview["status"] == "pending":
                        session["branch_vendor_qr_preview"] = preview
                        return redirect(url_for("ai_agents.agent", agent="vendedor", branch_id=branch.id, _anchor="branch-vendors"))
                    payment = candidate
                    break
            else:
                payment = None
            if payment is None:
                payment = Payment(
                    company_id=company.id,
                    subscription_id=None,
                    user_id=current_user.id,
                    amount=price,
                    currency="ARS",
                    status="pending",
                    payment_method="mercadopago_branch_vendor_qr",
                    provider="mercadopago_branch_vendor_qr",
                    reference=f"branch-vendor-qr:{license_row.id}:{uuid.uuid4().hex[:12]}",
                )
                db.session.add(payment)
                db.session.flush()
                payment.external_reference = (
                    f"branch_vendor_agent:true|flow:branch_vendor_qr|company_id:{company.id}|branch_id:{branch.id}|"
                    f"license_id:{license_row.id}|payment_record_id:{payment.id}|user_id:{current_user.id}|nonce:{uuid.uuid4().hex}"
                )
                db.session.commit()
            preview = _ensure_branch_vendor_qr_preference(company, branch, license_row, payment)
            session["branch_vendor_qr_preview"] = preview
            flash("QR generado. El pago habilita 30 días y no se renueva automáticamente.", "success")
            return redirect(url_for("ai_agents.agent", agent="vendedor", branch_id=branch.id, _anchor="branch-vendors"))

        payer_email = (getattr(current_user, "email", None) or getattr(company, "contact_email", None) or "").strip()
        if not payer_email or "@" not in payer_email:
            raise ValueError("Necesitás un email válido para autorizar el cobro mensual.")

        # A pending/in-process manual QR must be closed before starting a
        # monthly contract for the same branch. Otherwise the customer could
        # authorize two different billing modes concurrently.
        pending_qr_rows = Payment.query.filter(
            Payment.company_id == company.id,
            Payment.provider == "mercadopago_branch_vendor_qr",
            Payment.status.in_(("pending", "in_process", "authorized")),
        ).order_by(Payment.id.desc()).all()
        for pending_qr in pending_qr_rows:
            qr_reference = parse_external_reference(pending_qr.external_reference)
            if (
                qr_reference.get("flow") == "branch_vendor_qr"
                and qr_reference.get("company_id") == str(company.id)
                and qr_reference.get("branch_id") == str(branch.id)
                and qr_reference.get("license_id") == str(license_row.id)
            ):
                raise ValueError(
                    "Esta sucursal tiene un pago QR pendiente. Cancelá ese intento antes de autorizar el plan mensual."
                )
        if license_row.preapproval_id:
            remote = MercadoPagoService().get_preapproval(license_row.preapproval_id)
            if str(remote.get("id") or "") != str(license_row.preapproval_id):
                raise ValueError("La autorización de Mercado Pago no coincide con la licencia.")
            remote_status = str(remote.get("status") or "").lower()
            if remote_status in {"pending", "in_process", "authorized"}:
                sync_preapproval(remote)
                db.session.commit()
                checkout_url = str(remote.get("init_point") or "").strip()
                if not checkout_url:
                    checkout_url = "https://www.mercadopago.com.ar/subscriptions/checkout?" + urlencode({"preapproval_id": license_row.preapproval_id})
                return _checkout_redirect_response(
                    checkout_url,
                    return_url=url_for(
                        "ai_agents.agent",
                        agent="vendedor",
                        branch_id=branch.id,
                        _anchor="branch-vendors",
                    ),
                )
            license_row.preapproval_id = None
            license_row.external_reference = None
            license_row.auto_renew = False
            db.session.flush()

        # Keep one durable idempotency reference for this license attempt. It is
        # committed before the external request so a timeout/lost response can
        # safely retry with the exact same Mercado Pago X-Idempotency-Key.
        external_reference = str(license_row.external_reference or "").strip()
        reference_parts = parse_external_reference(external_reference)
        reusable_reference = bool(
            reference_parts.get("branch_vendor_agent") == "true"
            and reference_parts.get("flow") == "branch_vendor_agent"
            and reference_parts.get("company_id") == str(company.id)
            and reference_parts.get("branch_id") == str(branch.id)
            and reference_parts.get("license_id") == str(license_row.id)
            and reference_parts.get("nonce")
        )
        if reusable_reference:
            try:
                amount_to_charge = Decimal(str(license_row.amount or "0")).quantize(Decimal("0.01"))
            except (InvalidOperation, TypeError, ValueError):
                raise ValueError("El intento mensual guardado tiene un importe inválido. Contactá a soporte antes de reintentar.") from None
            if amount_to_charge <= Decimal("0.00") or str(license_row.currency or "").upper() != "ARS":
                raise ValueError("El intento mensual guardado tiene una moneda o un importe inválido. Contactá a soporte antes de reintentar.")
        else:
            amount_to_charge = price
            license_row.amount = amount_to_charge
            license_row.currency = "ARS"
            external_reference = (
                f"branch_vendor_agent:true|flow:branch_vendor_agent|company_id:{company.id}|branch_id:{branch.id}|"
                f"license_id:{license_row.id}|user_id:{current_user.id}|nonce:{uuid.uuid4().hex}"
            )
            license_row.external_reference = external_reference

        license_row.payment_mode = "automatic"
        license_row.auto_renew = True
        if not branch_vendor_access(company, branch).get("allowed"):
            license_row.status = "pending"
        db.session.commit()
        config = load_billing_config()
        back = urlsplit(config.success_url)
        query = dict(parse_qsl(back.query, keep_blank_values=True))
        query["mp_subscription_return"] = "branch_vendor"
        back_url = urlunsplit((back.scheme, back.netloc, back.path, urlencode(query), "branch-vendors"))
        mp_service = MercadoPagoService()
        response = None
        if reusable_reference:
            # Reconcile an uncertain prior attempt before POSTing another
            # preapproval. Search is a free-text API, so only exact external
            # reference matches are eligible for recovery.
            search_result = mp_service.search_preapprovals(external_reference)
            search_rows = search_result.get("results") if isinstance(search_result, dict) else None
            if not isinstance(search_rows, list):
                raise RuntimeError("Mercado Pago devolvió una respuesta de búsqueda de suscripciones inválida.")
            matches = [
                row for row in search_rows
                if isinstance(row, dict)
                and str(row.get("external_reference") or "").strip() == external_reference
            ]
            if len(matches) > 1:
                raise RuntimeError(
                    "Mercado Pago devolvió más de una autorización con la misma referencia. "
                    "Se bloqueó un nuevo cobro para evitar duplicados; requiere conciliación."
                )
            if matches:
                recovered_id = str(matches[0].get("id") or "").strip()
                if not recovered_id:
                    raise RuntimeError("Mercado Pago encontró una suscripción sin identificador recuperable.")
                recovered = mp_service.get_preapproval(recovered_id)
                if (
                    str(recovered.get("id") or "").strip() != recovered_id
                    or str(recovered.get("external_reference") or "").strip() != external_reference
                ):
                    raise RuntimeError("La suscripción recuperada no coincide con la referencia de esta licencia.")
                auto_recurring = recovered.get("auto_recurring") if isinstance(recovered.get("auto_recurring"), dict) else {}
                try:
                    recovered_amount = Decimal(str(auto_recurring.get("transaction_amount"))).quantize(Decimal("0.01"))
                except (InvalidOperation, TypeError, ValueError):
                    raise RuntimeError("La suscripción recuperada no tiene un importe mensual verificable.") from None
                recovered_currency = str(auto_recurring.get("currency_id") or "").strip().upper()
                if recovered_amount != amount_to_charge or recovered_currency != "ARS":
                    raise RuntimeError("La suscripción recuperada tiene un importe o moneda distintos de la licencia.")
                recovered_status = str(recovered.get("status") or "").strip().lower()
                if recovered_status in {"pending", "in_process", "authorized"}:
                    response = recovered
                elif recovered_status in {"cancelled", "canceled", "expired", "rejected", "paused"}:
                    # A terminal remote contract is not reusable. Start a new
                    # attempt only after verifying that the old one is terminal.
                    license_row.preapproval_id = None
                    license_row.external_reference = None
                    license_row.auto_renew = False
                    if not branch_vendor_access(company, branch).get("allowed"):
                        license_row.status = "not_contracted"
                    amount_to_charge = price
                    license_row.amount = amount_to_charge
                    license_row.currency = "ARS"
                    external_reference = (
                        f"branch_vendor_agent:true|flow:branch_vendor_agent|company_id:{company.id}|branch_id:{branch.id}|"
                        f"license_id:{license_row.id}|user_id:{current_user.id}|nonce:{uuid.uuid4().hex}"
                    )
                    license_row.external_reference = external_reference
                    license_row.payment_mode = "automatic"
                    license_row.auto_renew = True
                    if not branch_vendor_access(company, branch).get("allowed"):
                        license_row.status = "pending"
                    db.session.commit()
                else:
                    raise RuntimeError(
                        f"Mercado Pago devolvió un estado no reconocido ({recovered_status or 'vacío'}). "
                        "No se creó otra autorización."
                    )

        if response is None:
            response = mp_service.create_preapproval(
                reason=f"StockArMobile Vendedor IA - {branch.name}",
                payer_email=payer_email,
                external_reference=external_reference,
                amount=float(amount_to_charge),
                currency="ARS",
                frequency=1,
                frequency_type="months",
                notification_url=config.notification_url,
                back_url=back_url,
            )
        preapproval_id = str(response.get("id") or "").strip()
        remote_reference = str(response.get("external_reference") or "").strip()
        checkout_url = str(response.get("init_point") or "").strip()
        if preapproval_id and not checkout_url:
            # A successful create may omit init_point from its first response.
            # Recover the same preapproval instead of posting a second contract.
            recovered = MercadoPagoService().get_preapproval(preapproval_id)
            if str(recovered.get("id") or "").strip() != preapproval_id:
                raise RuntimeError("Mercado Pago devolvió una autorización mensual distinta al recuperar el checkout.")
            recovered_reference = str(recovered.get("external_reference") or "").strip()
            if recovered_reference and recovered_reference != external_reference:
                raise RuntimeError("La autorización recuperada pertenece a otra licencia de sucursal.")
            response = recovered
            remote_reference = recovered_reference or remote_reference
            checkout_url = str(recovered.get("init_point") or "").strip()
        if preapproval_id and not checkout_url:
            checkout_url = (
                "https://www.mercadopago.com.ar/subscriptions/checkout?"
                + urlencode({"preapproval_id": preapproval_id})
            )
        host = urlparse(checkout_url)
        allowed = {
            "mercadopago.com", "www.mercadopago.com", "sandbox.mercadopago.com",
            "mercadopago.com.ar", "www.mercadopago.com.ar", "sandbox.mercadopago.com.ar",
            "www.mercadopago.com.br", "www.mercadopago.com.mx", "www.mercadopago.cl",
            "www.mercadopago.com.co", "www.mercadopago.com.uy", "www.mercadopago.com.pe",
        }
        if current_app.testing and host.hostname == "mp.test":
            allowed.add("mp.test")
        if not preapproval_id or (remote_reference and remote_reference != external_reference) or host.scheme != "https" or host.hostname not in allowed:
            raise RuntimeError("Mercado Pago devolvió una autorización mensual no verificable.")
        license_row.preapproval_id = preapproval_id
        sync_preapproval({**response, "external_reference": external_reference})
        db.session.commit()
        flash("Autorización mensual creada. La sucursal se habilita cuando Mercado Pago confirme el primer cobro.", "info")
        return _checkout_redirect_response(
            checkout_url,
            return_url=url_for(
                "ai_agents.agent",
                agent="vendedor",
                branch_id=branch.id,
                _anchor="branch-vendors",
            ),
        )
    except (ValueError, RuntimeError) as exc:
        db.session.rollback()
        current_app.logger.exception("No se pudo crear licencia de Vendedor IA company_id=%s branch_id=%s", company.id, branch.id)
        return _checkout_error_response(str(exc), url_for("ai_agents.agent", agent="vendedor", branch_id=branch.id, _anchor="branch-vendors"), status_code=409)
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Error inesperado creando licencia Vendedor IA branch_id=%s", branch.id)
        return _checkout_error_response("No se pudo iniciar el cobro de la sucursal. Intentá nuevamente.", target, status_code=500)


@bp.post("/subscription/branch-vendor/cancel")
@company_admin_required
def cancel_branch_vendor_checkout():
    from app import Branch, BranchVendorLicense, Company, Payment, db
    from services.ai_agent.branch_vendor_service import cancel_recurring_license
    from services.billing_notification_service import NotificationService

    company = Company.query.filter_by(id=getattr(current_user, "company_id", None), active=True).first_or_404()
    branch = Branch.query.filter_by(id=request.form.get("branch_id", type=int), company_id=company.id).first_or_404()
    license_row = BranchVendorLicense.query.filter_by(company_id=company.id, branch_id=branch.id).with_for_update().first()
    if license_row is None:
        flash("La sucursal no tiene una licencia adicional registrada.", "info")
        return redirect(url_for("ai_agents.agent", agent="vendedor", _anchor="branch-vendors"))
    try:
        if str(request.form.get("action") or "") == "cancel_qr":
            payment = Payment.query.filter_by(
                id=request.form.get("payment_record_id", type=int),
                company_id=company.id,
                provider="mercadopago_branch_vendor_qr",
            ).first()
            if payment is None:
                raise ValueError("El checkout QR no está disponible.")
            if str(payment.status or "").lower() == "approved":
                raise ValueError("El QR ya fue pagado; la licencia se conserva hasta su vencimiento.")
            if str(payment.status or "").lower() not in {"pending", "in_process", "authorized"}:
                raise ValueError("El checkout QR ya fue finalizado.")
            payment.status = "cancelled"
            NotificationService.record_event(
                db.session,
                company_id=company.id,
                payment_id=payment.id,
                event="branch_vendor_qr_checkout_cancelled",
                detail=f"Checkout QR cancelado para sucursal {branch.name}; no se habilitó la licencia.",
                source="portal",
                status="cancelled",
                event_id=f"branch-vendor-qr-cancel:{payment.id}",
                payload={"branch_id": branch.id, "license_id": license_row.id},
                user_id=current_user.id,
            )
            db.session.commit()
            flash("Checkout QR cancelado. No se activó la licencia.", "success")
        else:
            result = cancel_recurring_license(company.id, branch.id, user_id=current_user.id)
            db.session.commit()
            flash(
                "Renovación mensual cancelada. El acceso sigue activo hasta el vencimiento pagado."
                if result.get("access_preserved")
                else "Suscripción mensual cancelada. La licencia adicional quedó desactivada.",
                "success",
            )
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "warning")
    except Exception:
        db.session.rollback()
        current_app.logger.exception("No se pudo cancelar Vendedor IA branch_id=%s", branch.id)
        flash("No se pudo cancelar la licencia. Intentá nuevamente.", "danger")
    return redirect(url_for("ai_agents.agent", agent="vendedor", branch_id=branch.id, _anchor="branch-vendors"))




@bp.post("/facturacion/arca/api/puntos-de-venta/sincronizar")
@business_billing_admin_required
def arca_fiscal_sync_points_of_sale():
    from app import FiscalConnection, FiscalPointOfSale, db
    from services.fiscal.connection_service import get_or_refresh_ticket, load_credentials, resolve_connection
    from services.fiscal.exceptions import FiscalError
    from services.fiscal.wsaa_client import WSAAClient
    from services.fiscal.wsfev1_client import WSFEv1Client

    company_id = getattr(current_user, "company_id", None)
    payload = request.get_json(silent=True) or {}
    raw_connection_id = payload.get("connection_id")
    connection = None
    try:
        connection_id = int(raw_connection_id) if raw_connection_id not in (None, "") else None
        _company, connection = resolve_connection(
            company_id=company_id, connection_id=connection_id, require_ready=True
        )
        credentials = load_credentials(company_id=company_id, connection_id=connection.id)
        ticket = get_or_refresh_ticket(
            db.session, company_id=company_id, connection=connection,
            credentials=credentials, wsaa_client=WSAAClient(),
        )
        auth = {"Token": ticket["token"], "Sign": ticket["sign"], "Cuit": connection.issuer_cuit}
        response = WSFEv1Client(environment=connection.environment).available_points(auth=auth)
        # Fail closed: points absent from the latest ARCA response are no longer usable.
        FiscalPointOfSale.query.filter_by(
            company_id=company_id, connection_id=connection.id
        ).update({"active": False}, synchronize_session=False)
        result = response.get("ResultGet") or {}
        remote_points = result.get("PtoVenta") or []
        if isinstance(remote_points, dict):
            remote_points = [remote_points]
        synced = []
        for remote in remote_points:
            try:
                number = int(remote.get("Nro"))
            except (TypeError, ValueError):
                continue
            blocked = str(remote.get("Bloqueado") or "").strip().upper() in {"S", "SI", "TRUE", "1"}
            baja = str(remote.get("FchBaja") or "").strip()
            is_active = not blocked and baja in {"", "0", "00000000"}
            row = FiscalPointOfSale.query.filter_by(
                company_id=company_id, connection_id=connection.id, pos_number=number
            ).first()
            if row is None:
                row = FiscalPointOfSale(
                    company_id=company_id, connection_id=connection.id,
                    pos_number=number, description=f"Punto de venta {number}",
                    active=is_active,
                )
                db.session.add(row)
            else:
                row.active = is_active
            row.description = row.description or f"Punto de venta {number}"
            synced.append({"number": number, "active": bool(row.active), "branch_id": row.branch_id})
        db.session.commit()
        return jsonify({"success": True, "connection_id": connection.id, "synced_count": len(synced), "points_of_sale": synced})
    except FiscalError as exc:
        if (
            connection is not None
            and connection.environment == "homologacion"
            and WSFEv1Client.is_empty_points_result_error(exc)
        ):
            # Homologation may return 602 for an empty test POS catalogue. Preserve
            # any existing local POS rows and report a warning instead of failure.
            db.session.commit()
            return jsonify({
                "success": True,
                "no_points_available": True,
                "synced_count": 0,
                "points_of_sale": [],
                "warning": (
                    "WSAA y WSFEv1 están disponibles, pero ARCA no devolvió puntos de venta "
                    "en homologación (código 602). No se modificaron los puntos locales. "
                    "La consulta de puntos no invalida la autenticación."
                ),
            }), 200
        db.session.rollback()
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception("No se pudieron sincronizar puntos de venta ARCA para company_id=%s", company_id)
        return jsonify({"success": False, "error": "No se pudieron sincronizar los puntos de venta de ARCA."}), 502


@bp.patch("/facturacion/arca/api/puntos-de-venta/<int:point_id>/sucursal")
@business_billing_admin_required
def arca_fiscal_map_point_of_sale(point_id):
    from app import Branch, FiscalPointOfSale, db

    company_id = getattr(current_user, "company_id", None)
    point = FiscalPointOfSale.query.filter_by(id=point_id, company_id=company_id).first_or_404()
    if not point.active:
        return jsonify({"success": False, "error": "No se puede asignar una sucursal a un punto de venta inactivo en ARCA."}), 409
    payload = request.get_json(silent=True) or {}
    raw_branch_id = payload.get("branch_id")
    branch = None
    if raw_branch_id not in (None, "", 0, "0"):
        try:
            branch_id = int(raw_branch_id)
        except (TypeError, ValueError):
            return jsonify({"success": False, "error": "La sucursal indicada no es válida."}), 400
        branch = Branch.query.filter_by(id=branch_id, company_id=company_id, active=True).first()
        if branch is None:
            return jsonify({"success": False, "error": "La sucursal no pertenece a esta empresa."}), 400
        duplicate = FiscalPointOfSale.query.filter(
            FiscalPointOfSale.company_id == company_id,
            FiscalPointOfSale.connection_id == point.connection_id,
            FiscalPointOfSale.branch_id == branch.id,
            FiscalPointOfSale.id != point.id,
        ).first()
        if duplicate:
            return jsonify({"success": False, "error": "La sucursal ya está asignada a otro punto de venta."}), 409
    point.branch_id = branch.id if branch else None
    db.session.commit()
    return jsonify({
        "success": True,
        "point_of_sale": point.pos_number,
        "branch_id": point.branch_id,
        "branch_name": branch.name if branch else None,
    })


@bp.get("/facturacion/arca/api/comprobantes/<int:fiscal_document_id>/pdf")
@business_billing_arca_pos_required
def arca_fiscal_document_pdf(fiscal_document_id):
    from app import Company, FiscalDocument, Sale
    from services.fiscal.exceptions import FiscalAuthorizationError
    from services.fiscal.pdf_service import build_fiscal_pdf

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    document = FiscalDocument.query.filter_by(
        id=fiscal_document_id, company_id=company.id, status="authorized"
    ).first_or_404()
    if document.source_type == "sale":
        sale_query = _scope_arca_pos_sale_query(
            Sale.query.filter_by(id=document.source_id, company_id=company.id),
            Sale,
        )
        sale = sale_query.first_or_404()
    elif document.source_type in {"credit_note", "debit_note"}:
        if (getattr(current_user, "role", None) or "").strip().lower() == "user":
            abort(404)
        # Fiscal adjustment PDFs are rendered only from the immutable note snapshot.
        sale = None
    else:
        abort(404)
    config = _billing_business_config(company)
    try:
        pdf = build_fiscal_pdf(
            company=company,
            document=document,
            sale=sale,
            billing_config=config,
        )
    except FiscalAuthorizationError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("company_billing.business_billing_hub", tab="dashboard"))
    filename = f"ARCA_{document.issuer_cuit}_{document.pos_number:05d}_{document.cbte_number:08d}.pdf"
    return send_file(
        pdf,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=filename,
        max_age=0,
    )


@bp.post("/facturacion/arca/api/ventas/<int:sale_id>/actualizar-datos-receptor")
@business_billing_admin_required
def arca_fiscal_refresh_sale_receiver_snapshot(sale_id):
    """Refresh only a not-yet-issued sale's receiver fiscal snapshot from its current client record."""
    from app import Client, FiscalDocument, Sale, db, utcnow

    company_id = getattr(current_user, "company_id", None)
    sale = (
        Sale.query.filter_by(id=sale_id, company_id=company_id)
        .with_for_update()
        .first_or_404()
    )
    destination = url_for("sales.view_sale", sale_id=sale.id)
    try:
        if not sale.requiere_comprobante:
            raise ValueError("Esta venta no fue marcada para emitir un comprobante fiscal.")
        if sale.comprobante_emitido:
            raise ValueError("La venta ya figura como comprobante emitido y no se puede actualizar.")
        prior_attempt = FiscalDocument.query.filter_by(
            company_id=company_id,
            source_type="sale",
            source_id=sale.id,
        ).first()
        if prior_attempt is not None:
            raise ValueError(
                "La venta ya tiene un intento fiscal registrado. Primero debe conciliarse su estado con ARCA; no se modificó la solicitud original."
            )
        selected_client_id = request.form.get("client_id")
        if selected_client_id:
            try:
                selected_client_id = int(selected_client_id)
            except (TypeError, ValueError):
                raise ValueError("Seleccioná un cliente válido.")
            client = Client.query.filter_by(
                id=selected_client_id,
                company_id=company_id,
                active=True,
            ).first()
        elif sale.client_id:
            client = Client.query.filter_by(
                id=sale.client_id,
                company_id=company_id,
                active=True,
            ).first()
        else:
            client = None
        if client is None:
            raise ValueError("Seleccioná una ficha de cliente activa de esta empresa para vincularla a la venta.")


        legal_name = str(client.fiscal_legal_name or client.name or "").strip()
        doc_type_raw = getattr(client, "fiscal_doc_type", None)
        doc_number = "".join(ch for ch in str(getattr(client, "fiscal_doc_number", "") or "") if ch.isdigit())
        iva_condition = getattr(client, "fiscal_iva_condition_id", None)
        try:
            doc_type = int(doc_type_raw)
            iva_condition = int(iva_condition)
        except (TypeError, ValueError):
            raise ValueError(
                "Completá en la ficha del cliente el tipo y número de documento y la condición frente al IVA antes de continuar."
            )
        if not legal_name:
            raise ValueError("Completá la razón social o nombre fiscal del cliente.")
        if iva_condition not in {1, 4, 5, 6, 7, 8, 9, 10, 13, 15, 16}:
            raise ValueError("La condición frente al IVA del cliente no es válida.")
        if doc_type in {80, 86, 87} and len(doc_number) != 11:
            raise ValueError("CUIT, CUIL y CDI deben tener 11 dígitos.")
        if doc_type == 96 and len(doc_number) not in {7, 8}:
            raise ValueError("El DNI debe tener 7 u 8 dígitos.")
        if doc_type == 99:
            if doc_number not in {"", "0"} or iva_condition != 5:
                raise ValueError("Consumidor Final sin identificación debe usar documento 0 y condición IVA 5.")
            doc_number = "0"
        elif doc_type not in {80, 86, 87, 96}:
            raise ValueError("El tipo de documento fiscal no está admitido para la factura electrónica.")

        # The sale keeps a denormalized display name from its creation date.
        # Update it only through this explicit admin action, together with the
        # current client relation and validated receiver snapshot.
        sale.customer = client.name
        sale.client_id = client.id
        sale.fiscal_receiver_snapshot_json = json.dumps({
            "legal_name": legal_name,
            "doc_type": doc_type,
            "doc_number": doc_number,
            "iva_condition_id": iva_condition,
            "address": client.address,
            "city": client.city,
            "province": client.province,
            "postal_code": client.postal_code,
        }, ensure_ascii=False)
        sale.fiscal_snapshot_captured_at = utcnow()
        db.session.commit()
        flash(
            "Cliente y datos fiscales del receptor actualizados desde la ficha seleccionada. No se modificaron productos, cantidades, importes, caja ni stock. Ya podés revisar nuevamente la emisión en homologación.",
            "success",
        )
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "No se pudieron actualizar los datos fiscales de la venta desde el cliente; company_id=%s sale_id=%s",
            company_id,
            sale.id,
        )
        flash("No se pudieron actualizar los datos fiscales de esta venta. No se modificaron importes ni stock.", "danger")
    return redirect(destination)


@bp.post("/facturacion/arca/api/ventas/<int:sale_id>/emitir")
@business_billing_arca_pos_required
def arca_fiscal_issue_sale(sale_id):
    import hashlib
    from decimal import Decimal
    from app import Company, FiscalConnection, FiscalDocument, FiscalPointOfSale, Sale, db
    from services.fiscal.authorization_service import FiscalAuthorizationService
    from services.fiscal.connection_service import resolve_connection
    from services.fiscal.exceptions import FiscalAuthorizationUnknown, FiscalError
    from services.fiscal.invoice_builder import FiscalInvoiceBuilder

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    # Lock the sale snapshot before building the fiscal payload. The fiscal
    # gateway persists its connection-level issuance lock before releasing
    # this row lock, so a concurrent edit cannot slip into the preflight gap.
    sale_query = _scope_arca_pos_sale_query(
        Sale.query.filter_by(id=sale_id, company_id=company.id),
        Sale,
    )
    sale = (
        sale_query.with_for_update()
        .populate_existing()
        .first_or_404()
    )

    try:
        _tenant, selected_profile = resolve_connection(company_id=company.id, require_ready=False)
        previous_authorized = FiscalDocument.query.filter_by(
            company_id=company.id,
            issuer_cuit=selected_profile.issuer_cuit,
            environment=selected_profile.environment,
            source_type="sale",
            source_id=sale.id,
            status="authorized",
        ).order_by(FiscalDocument.id.desc()).first()
        if previous_authorized is not None:
            return jsonify({
                "success": True,
                "already_authorized": True,
                "fiscal_document_id": previous_authorized.id,
                "environment": previous_authorized.environment,
                "issuer_cuit": previous_authorized.issuer_cuit,
                "cbte_tipo": previous_authorized.cbte_tipo,
                "pos_number": previous_authorized.pos_number,
                "cbte_number": previous_authorized.cbte_number,
                "cae": previous_authorized.cae,
                "cae_due_date": previous_authorized.cae_due_date.isoformat() if previous_authorized.cae_due_date else None,
                "message": "Esta venta ya tiene un comprobante autorizado en el mismo CUIT y ambiente; no se emitió otro.",
            })
        pending_document = (
            FiscalDocument.query.filter(
                FiscalDocument.company_id == company.id,
                FiscalDocument.issuer_cuit == selected_profile.issuer_cuit,
                FiscalDocument.environment == selected_profile.environment,
                FiscalDocument.source_type == "sale",
                FiscalDocument.source_id == sale.id,
                FiscalDocument.status.in_({"pending", "unknown"}),
            )
            .order_by(FiscalDocument.id.desc())
            .first()
        )
        if pending_document is not None:
            if pending_document.environment != selected_profile.environment or pending_document.issuer_cuit != selected_profile.issuer_cuit:
                raise FiscalError("El intento pendiente pertenece a otra CUIT o ambiente. No se puede reintentar desde esta configuración.")
            original_profile = FiscalConnection.query.filter_by(
                id=pending_document.connection_id, company_id=company.id
            ).first()
            if original_profile is None:
                raise FiscalError("No se encontró el perfil fiscal que inició el intento pendiente. Se requiere conciliación manual.")
            resolve_connection(
                company_id=company.id,
                connection_id=original_profile.id,
                require_ready=True,
            )
            original_payload = json.loads(pending_document.request_payload_json or "{}")
            if not isinstance(original_payload, dict) or not original_payload:
                raise FiscalError("El intento pendiente no tiene una solicitud fiscal recuperable. Se requiere conciliación manual antes de continuar.")
            document = FiscalAuthorizationService.authorize(
                db.session,
                company_id=company.id,
                connection_id=pending_document.connection_id,
                pos_number=pending_document.pos_number,
                cbte_tipo=pending_document.cbte_tipo,
                payload=original_payload,
                idempotency_key=pending_document.idempotency_key,
                source_type="sale",
                source_id=sale.id,
                branch_id=pending_document.branch_id,
                total_amount=pending_document.total_amount,
            )
            return jsonify({
                "success": document.status == "authorized",
                "fiscal_document_id": document.id,
                "status": document.status,
                "issuer_cuit": document.issuer_cuit,
                "environment": document.environment,
                "cbte_tipo": document.cbte_tipo,
                "pos_number": document.pos_number,
                "cbte_number": document.cbte_number,
                "cae": document.cae,
                "cae_due_date": document.cae_due_date.isoformat() if document.cae_due_date else None,
                "message": (
                    "Comprobante autorizado por ARCA."
                    if document.status == "authorized"
                    else "ARCA todavía no confirmó el resultado. El intento original se conserva sin reenviarlo."
                ),
            }), (200 if document.status == "authorized" else 202)

        _tenant, connection = resolve_connection(
            company_id=company.id,
            connection_id=selected_profile.id,
            require_ready=True,
        )
        point_candidates = FiscalPointOfSale.query.filter_by(
            company_id=company.id,
            connection_id=connection.id,
            branch_id=sale.branch_id,
            active=True,
        ).order_by(FiscalPointOfSale.pos_number.asc()).all()
        if not point_candidates:
            raise FiscalError(
                "No existe un punto de venta ARCA activo asignado a la sucursal de esta venta. Sincronizá los puntos y vinculá la sucursal antes de emitir."
            )
        if len(point_candidates) > 1:
            raise FiscalError(
                "Hay más de un punto de venta activo asignado a esta sucursal. Dejá uno solo como punto fiscal para evitar elegir un número incorrecto."
            )
        point = point_candidates[0]

        config = _billing_business_config(company)
        invoice_type = str(getattr(sale, "tipo_comprobante", "") or "").strip().lower()
        if invoice_type not in {"factura_a", "factura_b", "factura_c"}:
            raise FiscalError("Desde el POS solo se pueden emitir Facturas A, B o C mediante este flujo.")
        if not bool((config.get("documents_enabled") or {}).get(invoice_type)):
            raise FiscalError(
                f"La {invoice_type.replace('_', ' ').title()} no está habilitada en la configuración de facturación de esta empresa."
            )
        fiscal_payload = FiscalInvoiceBuilder.build(
            company=company,
            sale=sale,
            config=config,
            pos_number=point.pos_number,
        )
        canonical = json.dumps(
            fiscal_payload,
            sort_keys=True,
            separators=(",", ":"),
            default=lambda value: format(value, "f") if isinstance(value, Decimal) else str(value),
        ).encode("utf-8")
        fingerprint = hashlib.sha256(canonical).hexdigest()
        idempotency_key = f"sale:{connection.environment}:{sale.id}:{fingerprint[:64]}"
        document = FiscalAuthorizationService.authorize(
            db.session,
            company_id=company.id,
            pos_number=point.pos_number,
            cbte_tipo=int(fiscal_payload["FeCabReq"]["CbteTipo"]),
            payload=fiscal_payload,
            idempotency_key=idempotency_key,
            source_type="sale",
            source_id=sale.id,
            branch_id=sale.branch_id,
            total_amount=Decimal(str(sale.total_amount or 0)),
        )
        return jsonify({
            "success": document.status == "authorized",
            "fiscal_document_id": document.id,
            "status": document.status,
            "issuer_cuit": document.issuer_cuit,
            "environment": document.environment,
            "cbte_tipo": document.cbte_tipo,
            "pos_number": document.pos_number,
            "cbte_number": document.cbte_number,
            "cae": document.cae,
            "cae_due_date": document.cae_due_date.isoformat() if document.cae_due_date else None,
            "message": (
                "Comprobante autorizado por ARCA."
                if document.status == "authorized"
                else "ARCA rechazó el comprobante. Revisá las observaciones antes de corregir y volver a intentar."
            ),
        }), (200 if document.status == "authorized" else 422)
    except FiscalAuthorizationUnknown as exc:
        # This service commits the pending/unknown state before raising. Do not
        # roll back that durable record: it is required to reconcile with ARCA.
        current_app.logger.warning(
            "Estado de autorización ARCA indeterminado; company_id=%s sale_id=%s",
            company.id, sale.id,
        )
        return jsonify({"success": False, "status": "unknown", "error": str(exc)}), 202
    except FiscalError as exc:
        db.session.rollback()
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "No se pudo emitir comprobante fiscal; company_id=%s sale_id=%s",
            company.id, sale.id,
        )
        return jsonify({"success": False, "error": "No se pudo completar la emisión fiscal. Verificá el estado antes de reintentar."}), 500


@bp.post("/facturacion/arca/api/comprobantes/<int:original_document_id>/nota")
@business_billing_admin_required
def arca_fiscal_issue_adjustment_note(original_document_id):
    from app import AuditLog, db
    from services.fiscal.credit_debit_notes import FiscalCreditDebitNoteService
    from services.fiscal.exceptions import FiscalAuthorizationUnknown, FiscalError

    company_id = getattr(current_user, "company_id", None)
    payload = request.get_json(silent=True) or {}
    kind = str(payload.get("kind") or "").strip().lower()
    if kind not in {"credit", "debit"}:
        return jsonify({"success": False, "error": "kind debe ser credit o debit."}), 400
    reason_code = str(payload.get("reason_code") or "").strip()
    allowed_reason_codes = {"refund", "price_adjustment", "discount", "billing_error", "other"}
    if reason_code not in allowed_reason_codes:
        return jsonify({"success": False, "error": "Seleccioná un motivo administrativo válido."}), 400
    if kind == "credit" and payload.get("confirm_no_external_adjustments") is not True:
        return jsonify({
            "success": False,
            "error": "Verificá en ARCA los ajustes emitidos fuera de StockArMobile y confirmá esa revisión antes de emitir.",
        }), 400
    try:
        db.session.add(AuditLog(
            action="fiscal_adjustment_note_requested",
            entity="fiscal_document",
            company_id=company_id,
            user_id=current_user.id,
            detail=(
                f"tipo={kind}; comprobante_original_id={int(original_document_id)}; "
                f"revision_ajustes_externos_confirmada={payload.get('confirm_no_external_adjustments') is True}; "
                f"motivo_codigo={reason_code}"
            ),
            ip_address=request.remote_addr,
        ))
        db.session.commit()
        document = FiscalCreditDebitNoteService.issue(
            db.session,
            company_id=int(company_id),
            original_document_id=int(original_document_id),
            kind=kind,
            amounts=payload.get("amounts"),
            idempotency_token=payload.get("idempotency_key"),
            confirm_no_external_adjustments=payload.get("confirm_no_external_adjustments") is True,
        )
        # La nota es un documento fiscal independiente. Su estado se representa
        # en FiscalDocument; no se modifica la venta original ni su indicador
        # de factura emitida.
        return jsonify({
            "success": document.status == "authorized",
            "status": document.status,
            "fiscal_document_id": document.id,
            "original_fiscal_document_id": original_document_id,
            "environment": document.environment,
            "issuer_cuit": document.issuer_cuit,
            "cbte_tipo": document.cbte_tipo,
            "pos_number": document.pos_number,
            "cbte_number": document.cbte_number,
            "cae": document.cae,
            "cae_due_date": document.cae_due_date.isoformat() if document.cae_due_date else None,
            "pdf_url": (
                url_for("company_billing.arca_fiscal_document_pdf", fiscal_document_id=document.id)
                if document.status == "authorized" else None
            ),
        }), (
            200 if document.status == "authorized"
            else 202 if document.status in {"pending", "unknown"}
            else 422 if document.status == "rejected"
            else 500
        )
    except FiscalAuthorizationUnknown as exc:
        return jsonify({"success": False, "status": "unknown", "error": str(exc)}), 202
    except FiscalError as exc:
        db.session.rollback()
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "No se pudo emitir nota fiscal; company_id=%s original_document_id=%s",
            company_id, original_document_id,
        )
        return jsonify({
            "success": False,
            "error": "No se pudo completar la nota fiscal. Verificá el estado antes de repetir la solicitud con la misma clave.",
        }), 500


# ---------------------------------------------------------------------------
# ARCA fiscal gateway configuration. Credentials are accepted only over this
# authenticated tenant-admin endpoint and encrypted before database storage.
# ---------------------------------------------------------------------------
@bp.get("/facturacion/arca/api/estado")
@business_billing_admin_required
def arca_fiscal_connection_status():
    from datetime import datetime, timezone
    from app import (
        Company, FiscalAuthTicket, FiscalConnection, FiscalCredential,
        FiscalDocument, FiscalDocumentEvent, FiscalPointOfSale, FiscalExportPointOfSale,
    )
    from services.fiscal.setup_requirements import get_fiscal_setup_requirements
    from services.fiscal.connection_service import (
        get_point_of_sale_readiness, operator_credential_summary,
    )

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first()
    billing_config = _billing_business_config(company) if company is not None else {}
    fiscal_config = billing_config.get("fiscal") or {}
    fiscal_requirements = get_fiscal_setup_requirements(
        billing_config.get("documents_enabled") or {},
        fiscal_config.get("iva_condition_id"),
    )
    connections = (
        FiscalConnection.query.filter_by(company_id=company_id)
        .order_by(FiscalConnection.is_selected.desc(), FiscalConnection.environment.asc(), FiscalConnection.mode.asc())
        .all()
    )
    if not connections:
        return jsonify({
            "configured": False,
            "status": "not_configured",
            "wsaa_authenticated": False,
            "wsfev1_test_passed": False,
            "points_ready_for_active_branches": False,
            "wsfex_ticket_fingerprint_match": False,
            "export_point_of_sale_readiness": None,
            "fiscal_requirements": fiscal_requirements,
            "billing_documents_enabled": billing_config.get("documents_enabled") or {},
            "connections": [],
            "connection": None,
            "active_connection_id": None,
        })

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    profiles = []
    for profile in connections:
        credential = FiscalCredential.query.filter_by(
            company_id=company_id, connection_id=profile.id
        ).first()
        credential_summary = None
        if profile.mode == "delegated":
            credential_summary = operator_credential_summary(
                profile.operator_cuit, profile.environment
            )
        elif credential is not None:
            credential_summary = {
                "fingerprint": credential.certificate_fingerprint,
                "certificate_cuit": credential.certificate_cuit,
                "not_before": credential.certificate_not_before.isoformat() if credential.certificate_not_before else None,
                "not_after": credential.certificate_not_after.isoformat() if credential.certificate_not_after else None,
                "source": "company",
            }

        points = FiscalPointOfSale.query.filter_by(
            company_id=company_id, connection_id=profile.id
        ).order_by(FiscalPointOfSale.pos_number.asc()).all()
        export_points = FiscalExportPointOfSale.query.filter_by(
            company_id=company_id, connection_id=profile.id
        ).order_by(FiscalExportPointOfSale.pos_number.asc()).all()
        activity = FiscalDocumentEvent.query.filter_by(
            company_id=company_id, connection_id=profile.id
        ).order_by(
            FiscalDocumentEvent.created_at.desc(), FiscalDocumentEvent.id.desc()
        ).limit(12).all()
        active_ticket = FiscalAuthTicket.query.filter_by(
            company_id=company_id,
            connection_id=profile.id,
            environment=profile.environment,
            service_name=profile.service_name,
        ).filter(FiscalAuthTicket.expires_at > now).first()
        active_wsfex_ticket = FiscalAuthTicket.query.filter_by(
            company_id=company_id,
            connection_id=profile.id,
            environment=profile.environment,
            service_name="wsfex",
        ).filter(FiscalAuthTicket.expires_at > now).first()
        current_fingerprint = (
            credential_summary.get("fingerprint") if credential_summary else None
        )
        wsaa_ticket_fingerprint_match = bool(
            active_ticket is not None
            and current_fingerprint
            and active_ticket.certificate_fingerprint == current_fingerprint
        )
        wsfex_ticket_fingerprint_match = bool(
            active_wsfex_ticket is not None
            and current_fingerprint
            and active_wsfex_ticket.certificate_fingerprint == current_fingerprint
        )
        wsfev1_test_passed = bool(
            profile.last_successful_test_at is not None
            and current_fingerprint
            and profile.last_successful_test_fingerprint == current_fingerprint
        )
        point_readiness = get_point_of_sale_readiness(
            company_id=company_id, connection_id=profile.id
        )
        export_point_readiness = get_point_of_sale_readiness(
            company_id=company_id, connection_id=profile.id, export=True
        )
        unresolved = FiscalDocument.query.filter(
            FiscalDocument.company_id == company_id,
            FiscalDocument.connection_id == profile.id,
            FiscalDocument.status.in_({"pending", "unknown"}),
        ).order_by(FiscalDocument.id.desc()).first()

        profiles.append({
            "id": profile.id,
            "mode": profile.mode,
            "environment": profile.environment,
            "issuer_cuit": profile.issuer_cuit,
            "operator_cuit": profile.operator_cuit,
            "status": profile.status,
            "delegation_confirmed": bool(profile.delegation_confirmed_at),
            "service_name": profile.service_name,
            "is_selected": bool(profile.is_selected),
            "issuance_locked": bool(profile.issuance_lock_key),
            "has_unresolved_attempt": unresolved is not None,
            "unresolved_document_id": unresolved.id if unresolved else None,
            "credentials": credential_summary,
            "wsaa_authenticated": wsaa_ticket_fingerprint_match,
            "wsaa_ticket_fingerprint_match": wsaa_ticket_fingerprint_match,
            "wsaa_ticket_expires_at": active_ticket.expires_at.isoformat() if active_ticket else None,
            "wsfex_authenticated": wsfex_ticket_fingerprint_match,
            "wsfex_ticket_fingerprint_match": wsfex_ticket_fingerprint_match,
            "wsfex_ticket_expires_at": active_wsfex_ticket.expires_at.isoformat() if active_wsfex_ticket else None,
            "export_point_of_sale_readiness": export_point_readiness,
            "export_points_ready_for_active_branches": bool(export_point_readiness["ready"]),
            "wsfex_functional_test_passed": False,
            "wsfev1_test_passed": wsfev1_test_passed,
            "last_successful_test_at": profile.last_successful_test_at.isoformat() if profile.last_successful_test_at else None,
            "point_of_sale_readiness": point_readiness,
            "points_ready_for_active_branches": bool(point_readiness["ready"]),
            "points_of_sale": [{
                "id": point.id,
                "number": point.pos_number,
                "description": point.description,
                "branch_id": point.branch_id,
                "active": point.active,
            } for point in points],
            "export_points_of_sale": [{
                "id": point.id,
                "number": point.pos_number,
                "description": point.description,
                "branch_id": point.branch_id,
                "active": point.active,
            } for point in export_points],
            "recent_activity": [{
                "event_type": event.event_type,
                "summary": event.summary,
                "occurred_at": event.created_at.isoformat() if event.created_at else None,
            } for event in activity],
        })

    selected = next((profile for profile in profiles if profile["is_selected"]), None)
    return jsonify({
        "configured": bool(profiles),
        "active_connection_id": selected["id"] if selected else None,
        "connections": profiles,
        # Keep the original single-profile response shape for older front ends.
        "connection": {
            key: selected[key] for key in (
                "id", "mode", "environment", "issuer_cuit", "operator_cuit",
                "status", "delegation_confirmed", "service_name",
            )
        } if selected else None,
        "credentials": selected["credentials"] if selected else None,
        "wsaa_authenticated": selected["wsaa_authenticated"] if selected else False,
        "wsaa_ticket_fingerprint_match": selected["wsaa_ticket_fingerprint_match"] if selected else False,
        "wsaa_ticket_expires_at": selected["wsaa_ticket_expires_at"] if selected else None,
        "wsfex_authenticated": selected["wsfex_authenticated"] if selected else False,
        "wsfex_ticket_fingerprint_match": selected["wsfex_ticket_fingerprint_match"] if selected else False,
        "wsfex_ticket_expires_at": selected["wsfex_ticket_expires_at"] if selected else None,
        "export_point_of_sale_readiness": selected["export_point_of_sale_readiness"] if selected else None,
        "export_points_ready_for_active_branches": selected["export_points_ready_for_active_branches"] if selected else False,
        "wsfex_functional_test_passed": selected["wsfex_functional_test_passed"] if selected else False,
        "wsfev1_test_passed": selected["wsfev1_test_passed"] if selected else False,
        "last_successful_test_at": selected["last_successful_test_at"] if selected else None,
        "points_ready_for_active_branches": selected["points_ready_for_active_branches"] if selected else False,
        "point_of_sale_readiness": selected["point_of_sale_readiness"] if selected else None,
        "points_of_sale": selected["points_of_sale"] if selected else [],
        "export_points_of_sale": selected["export_points_of_sale"] if selected else [],
        "recent_activity": selected["recent_activity"] if selected else [],
        "fiscal_requirements": fiscal_requirements,
        "billing_documents_enabled": billing_config.get("documents_enabled") or {},
    })

@bp.post("/facturacion/arca/api/conexion")
@business_billing_admin_required
def arca_fiscal_configure_connection():
    from app import Company, db
    from services.fiscal.connection_service import configure_connection
    from services.fiscal.exceptions import FiscalError

    company_id = getattr(current_user, "company_id", None)
    payload = request.get_json(silent=True) or request.form
    company = Company.query.filter_by(id=company_id).first_or_404()
    try:
        connection = configure_connection(
            db.session,
            company=company,
            user_id=current_user.id,
            mode=payload.get("mode"),
            environment=payload.get("environment", "homologacion"),
        )
        db.session.commit()
    except FiscalError as exc:
        db.session.rollback()
        return jsonify({"success": False, "error": str(exc)}), 400
    return jsonify({
        "success": True,
        "connection_id": connection.id,
        "mode": connection.mode,
        "environment": connection.environment,
        "issuer_cuit": connection.issuer_cuit,
        "operator_cuit": connection.operator_cuit,
        "status": connection.status,
        "is_selected": bool(connection.is_selected),
        "message": (
            "Perfil guardado y seleccionado para emitir."
            if connection.is_selected
            else "Perfil guardado sin reemplazar el perfil que actualmente se utiliza para emitir."
        ),
    })


@bp.post("/facturacion/arca/api/conexion/seleccionar")
@business_billing_admin_required
def arca_fiscal_select_connection():
    from app import db
    from services.fiscal.connection_service import select_connection
    from services.fiscal.exceptions import FiscalError

    company_id = getattr(current_user, "company_id", None)
    payload = request.get_json(silent=True) or {}
    try:
        connection_id = int(payload.get("connection_id"))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Seleccioná un perfil ARCA válido."}), 400
    try:
        connection = select_connection(
            db.session,
            company_id=company_id,
            connection_id=connection_id,
        )
        db.session.commit()
    except FiscalError as exc:
        db.session.rollback()
        return jsonify({"success": False, "error": str(exc)}), 409
    return jsonify({
        "success": True,
        "connection_id": connection.id,
        "mode": connection.mode,
        "environment": connection.environment,
        "is_selected": True,
        "message": "El perfil quedó seleccionado para las próximas emisiones. Los demás perfiles y certificados se conservaron.",
    })

@bp.post("/facturacion/arca/api/credenciales")
@business_billing_admin_required
def arca_fiscal_store_credentials():
    from app import FiscalConnection, db
    from services.fiscal.connection_service import store_credentials
    from services.fiscal.exceptions import FiscalError

    company_id = getattr(current_user, "company_id", None)
    payload = request.get_json(silent=True) or {}
    certificate_pem = payload.get("certificate_pem")
    private_key_pem = payload.get("private_key_pem")
    raw_connection_id = payload.get("connection_id")
    query = FiscalConnection.query.filter_by(company_id=company_id)
    if raw_connection_id not in (None, ""):
        try:
            query = query.filter_by(id=int(raw_connection_id))
        except (TypeError, ValueError):
            return jsonify({"success": False, "error": "El perfil ARCA indicado no es válido."}), 400
    else:
        query = query.filter_by(is_selected=True)
    connection = query.first()
    if connection is None:
        return jsonify({"success": False, "error": "Guardá primero el perfil ARCA que recibirá estas credenciales."}), 400
    if not isinstance(certificate_pem, str) or not isinstance(private_key_pem, str):
        return jsonify({"success": False, "error": "Se requieren certificate_pem y private_key_pem."}), 400
    try:
        credential = store_credentials(
            db.session,
            company_id=company_id,
            connection_id=connection.id,
            certificate_pem=certificate_pem,
            private_key_pem=private_key_pem,
        )
        db.session.commit()
    except FiscalError as exc:
        db.session.rollback()
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception:
        db.session.rollback()
        # Never log request bodies, certificate material, or private keys.
        current_app.logger.exception("No se pudo guardar credencial ARCA para company_id=%s", company_id)
        return jsonify({"success": False, "error": "No se pudieron guardar las credenciales fiscales."}), 500
    return jsonify({
        "success": True,
        "connection_id": connection.id,
        "status": connection.status,
        "certificate_fingerprint": credential.certificate_fingerprint,
        "certificate_cuit": credential.certificate_cuit,
        "certificate_not_after": credential.certificate_not_after.isoformat(),
    })

@bp.post("/facturacion/arca/api/delegacion/confirmar")
@business_billing_admin_required
def arca_fiscal_confirm_delegation():
    from app import FiscalConnection, db
    from services.fiscal.connection_service import confirm_delegation
    from services.fiscal.exceptions import FiscalError

    company_id = getattr(current_user, "company_id", None)
    payload = request.get_json(silent=True) or {}
    if payload.get("confirm") is not True:
        return jsonify({"success": False, "error": "Se requiere confirm=true después de completar la delegación formal en ARCA."}), 400
    try:
        connection_id = int(payload.get("connection_id"))
    except (TypeError, ValueError):
        connection = FiscalConnection.query.filter_by(company_id=company_id, is_selected=True).first()
        if connection is None:
            return jsonify({"success": False, "error": "Indicá el perfil delegado que debe confirmarse."}), 400
        connection_id = connection.id
    try:
        result = confirm_delegation(db.session, company_id=company_id, connection_id=connection_id)
        db.session.commit()
    except FiscalError as exc:
        db.session.rollback()
        return jsonify({"success": False, "error": str(exc)}), 400
    return jsonify({
        "success": True,
        "connection_id": result.id,
        "status": result.status,
        "issuer_cuit": result.issuer_cuit,
        "operator_cuit": result.operator_cuit,
    })

@bp.post("/facturacion/arca/api/probar")
@business_billing_admin_required
def arca_fiscal_test_connection():
    """Run a read-only WSAA/WSFEv1 preflight; never requests a CAE or emits an invoice."""
    from datetime import datetime, timezone
    from app import db
    from services.fiscal.connection_service import get_or_refresh_ticket, load_credentials, resolve_connection
    from services.fiscal.exceptions import FiscalAuthorizationError, FiscalConfigurationError, FiscalError
    from services.fiscal.wsaa_client import WSAAClient
    from services.fiscal.wsfev1_client import WSFEv1Client

    company_id = getattr(current_user, "company_id", None)
    payload = request.get_json(silent=True) or {}
    raw_connection_id = payload.get("connection_id")
    try:
        connection_id = int(raw_connection_id) if raw_connection_id not in (None, "") else None
        company, connection = resolve_connection(
            company_id=company_id,
            connection_id=connection_id,
            require_ready=False,
        )
        preauthorization_probe = (
            connection.environment == "produccion"
            and not bool(getattr(company, "fiscal_production_enabled", False))
        )
        if connection.status != "ready":
            raise FiscalConfigurationError("El perfil ARCA todavía no está listo.")
        credentials = load_credentials(
            company_id=company_id,
            connection_id=connection.id,
            allow_pre_authorization_probe=preauthorization_probe,
        )
        ticket = get_or_refresh_ticket(
            db.session,
            company_id=company_id,
            connection=connection,
            credentials=credentials,
            wsaa_client=WSAAClient(),
            allow_pre_authorization_probe=preauthorization_probe,
        )
        auth = {"Token": ticket["token"], "Sign": ticket["sign"], "Cuit": connection.issuer_cuit}
        client = WSFEv1Client(environment=connection.environment)

        # FEParamGet calls are read-only: no FECAESolicitar, POS creation,
        # numbering reservation, PDF generation or invoice emission is invoked.
        client.available_invoice_types(auth=auth)

        points_warning = None
        try:
            response = client.available_points(auth=auth)
            result = response.get("ResultGet") or {}
            points = result.get("PtoVenta") or []
            if isinstance(points, dict):
                points = [points]
        except FiscalAuthorizationError as exc:
            if connection.environment != "homologacion" or not client.is_empty_points_result_error(exc):
                raise
            points = []
            points_warning = (
                "ARCA no devolvió puntos de venta en homologación (código 602). "
                "WSAA y la consulta autenticada de WSFEv1 funcionaron; el listado vacío "
                "no invalida la conexión. La etapa de puntos de venta seguirá pendiente."
            )

        connection.last_successful_test_at = datetime.now(timezone.utc).replace(tzinfo=None)
        connection.last_successful_test_fingerprint = credentials.get("fingerprint")
        db.session.commit()
        return jsonify({
            "success": True,
            "connection_id": connection.id,
            "mode": connection.mode,
            "environment": connection.environment,
            "issuer_cuit": connection.issuer_cuit,
            "operator_cuit": connection.operator_cuit,
            "available_points_count": len(points),
            "points_query_warning": points_warning,
            "wsfev1_test_passed": True,
            "certificate_fingerprint_bound": bool(credentials.get("fingerprint")),
            "read_only": True,
            "message": (
                "Prueba de solo lectura completada: WSAA autenticó y WSFEv1 respondió. "
                "No se emitió ningún comprobante ni se solicitó un CAE."
            ),
        })
    except FiscalError as exc:
        db.session.rollback()
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Falló prueba de conexión ARCA para company_id=%s", company_id)
        return jsonify({"success": False, "error": "No se pudo completar la prueba de conexión ARCA."}), 502


@bp.post("/facturacion/arca/api/puntos-de-venta/verificar-homologacion")
@business_billing_admin_required
def arca_fiscal_verify_homologation_point():
    """Read-only check whether a POS is recognized by the WSFEv1 homologation endpoint."""
    from app import db
    from services.fiscal.connection_service import get_or_refresh_ticket, load_credentials, resolve_connection
    from services.fiscal.exceptions import FiscalAuthorizationError, FiscalConfigurationError, FiscalError
    from services.fiscal.wsaa_client import WSAAClient
    from services.fiscal.wsfev1_client import WSFEv1Client

    company_id = getattr(current_user, "company_id", None)
    payload = request.get_json(silent=True) or {}
    try:
        connection_id = int(payload.get("connection_id")) if payload.get("connection_id") not in (None, "") else None
        pos_number = int(payload.get("pos_number"))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Ingresá un número de punto de venta válido."}), 400
    if not 1 <= pos_number <= 99998:
        return jsonify({"success": False, "error": "El punto de venta debe estar entre 1 y 99998."}), 400

    try:
        _company, connection = resolve_connection(
            company_id=company_id, connection_id=connection_id, require_ready=True
        )
        if connection.environment != "homologacion":
            return jsonify({
                "success": False,
                "error": "Esta comprobación es exclusivamente de homologación. No se ejecutó ninguna consulta en producción.",
            }), 409

        credentials = load_credentials(company_id=company_id, connection_id=connection.id)
        ticket = get_or_refresh_ticket(
            db.session, company_id=company_id, connection=connection,
            credentials=credentials, wsaa_client=WSAAClient(),
        )
        auth = {"Token": ticket["token"], "Sign": ticket["sign"], "Cuit": connection.issuer_cuit}
        client = WSFEv1Client(environment="homologacion")
        response = client.last_authorized(auth=auth, pos_number=pos_number, cbte_tipo=11)
        if not isinstance(response, dict):
            raise FiscalAuthorizationError("WSFEv1 devolvió una respuesta incompleta al consultar el punto de venta.")
        if response.get("Errors"):
            diagnostic = client._format_remote_errors(response.get("Errors"))
            suffix = f" Diagnóstico de ARCA: {diagnostic}." if diagnostic else ""
            raise FiscalAuthorizationError(
                "ARCA no reconoció el punto de venta para consultar Factura C (tipo 11)." + suffix
            )
        try:
            returned_pos = int(response.get("PtoVta"))
            returned_type = int(response.get("CbteTipo"))
            last_number = int(response.get("CbteNro"))
        except (TypeError, ValueError):
            raise FiscalAuthorizationError("WSFEv1 no devolvió el último número autorizado en un formato válido.")
        if returned_pos != pos_number or returned_type != 11 or last_number < 0:
            raise FiscalAuthorizationError("La respuesta de WSFEv1 no coincide con el punto de venta y Factura C consultados.")

        db.session.commit()
        return jsonify({
            "success": True,
            "connection_id": connection.id,
            "environment": "homologacion",
            "pos_number": pos_number,
            "cbte_tipo": 11,
            "last_authorized_number": last_number,
            "message": (
                f"ARCA reconoció el punto de venta {pos_number:05d} para Factura C en homologación. "
                f"Último número autorizado: {last_number}. Esta consulta no emitió comprobantes ni generó CAE."
            ),
        })
    except FiscalError as exc:
        db.session.rollback()
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "Falló la verificación de solo lectura del punto de venta en homologación para company_id=%s",
            company_id,
        )
        return jsonify({"success": False, "error": "No se pudo verificar el punto de venta en homologación."}), 502


@bp.post("/facturacion/arca/api/puntos-de-venta/registrar-verificado-homologacion")
@business_billing_admin_required
def arca_fiscal_register_verified_homologation_point():
    """Register locally a POS that was just verified against ARCA homologation."""
    from app import FiscalPointOfSale, db
    from services.fiscal.connection_service import get_or_refresh_ticket, load_credentials, resolve_connection
    from services.fiscal.exceptions import FiscalAuthorizationError, FiscalError
    from services.fiscal.wsaa_client import WSAAClient
    from services.fiscal.wsfev1_client import WSFEv1Client

    company_id = getattr(current_user, "company_id", None)
    payload = request.get_json(silent=True) or {}
    try:
        connection_id = int(payload.get("connection_id")) if payload.get("connection_id") not in (None, "") else None
        pos_number = int(payload.get("pos_number"))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Ingresá un número de punto de venta válido."}), 400
    if not 1 <= pos_number <= 99998:
        return jsonify({"success": False, "error": "El punto de venta debe estar entre 1 y 99998."}), 400

    try:
        _company, connection = resolve_connection(
            company_id=company_id, connection_id=connection_id, require_ready=True
        )
        if connection.environment != "homologacion":
            return jsonify({
                "success": False,
                "error": "El registro manual asistido está permitido exclusivamente en homologación.",
            }), 409

        # Do not trust a prior browser-side verification: verify again immediately
        # before writing the tenant-local assignment.
        credentials = load_credentials(company_id=company_id, connection_id=connection.id)
        ticket = get_or_refresh_ticket(
            db.session, company_id=company_id, connection=connection,
            credentials=credentials, wsaa_client=WSAAClient(),
        )
        auth = {"Token": ticket["token"], "Sign": ticket["sign"], "Cuit": connection.issuer_cuit}
        client = WSFEv1Client(environment="homologacion")
        response = client.last_authorized(auth=auth, pos_number=pos_number, cbte_tipo=11)
        if not isinstance(response, dict) or response.get("Errors"):
            diagnostic = client._format_remote_errors(response.get("Errors")) if isinstance(response, dict) else ""
            suffix = f" Diagnóstico de ARCA: {diagnostic}." if diagnostic else ""
            raise FiscalAuthorizationError(
                "ARCA no confirmó el punto de venta para Factura C en homologación." + suffix
            )
        try:
            returned_pos = int(response.get("PtoVta"))
            returned_type = int(response.get("CbteTipo"))
            last_number = int(response.get("CbteNro"))
        except (TypeError, ValueError):
            raise FiscalAuthorizationError("ARCA devolvió una respuesta incompleta al verificar el punto de venta.")
        if returned_pos != pos_number or returned_type != 11 or last_number < 0:
            raise FiscalAuthorizationError("La respuesta de ARCA no coincide con el punto y tipo de comprobante solicitados.")

        point = FiscalPointOfSale.query.filter_by(
            company_id=company_id,
            connection_id=connection.id,
            pos_number=pos_number,
        ).with_for_update().first()
        created = point is None
        if point is None:
            point = FiscalPointOfSale(
                company_id=company_id,
                connection_id=connection.id,
                pos_number=pos_number,
                description=f"Punto {pos_number:05d} verificado en homologación",
                active=True,
            )
            db.session.add(point)
        else:
            point.active = True
            if not point.description:
                point.description = f"Punto {pos_number:05d} verificado en homologación"

        db.session.commit()
        return jsonify({
            "success": True,
            "connection_id": connection.id,
            "created": created,
            "point_of_sale": {
                "id": point.id,
                "number": point.pos_number,
                "active": bool(point.active),
                "branch_id": point.branch_id,
            },
            "message": (
                f"El punto {pos_number:05d} fue registrado en StockArMobile y verificado nuevamente en homologación. "
                "Ahora asignalo a la sucursal correspondiente. Este registro es local: no modifica el padrón de ARCA "
                "ni emite comprobantes."
            ),
        })
    except FiscalError as exc:
        db.session.rollback()
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "No se pudo registrar punto ARCA verificado en homologación para company_id=%s",
            company_id,
        )
        return jsonify({"success": False, "error": "No se pudo registrar el punto verificado en StockArMobile."}), 502


@bp.post("/facturacion/arca/api/recuperar-bloqueo")
@business_billing_admin_required
def arca_fiscal_recover_interrupted_issuance():
    from app import AuditLog, db
    from services.fiscal.authorization_service import FiscalAuthorizationService
    from services.fiscal.exceptions import FiscalError

    company_id = getattr(current_user, "company_id", None)
    payload = request.get_json(silent=True) or {}
    reason = str(payload.get("reason") or "").strip()
    try:
        connection_id = int(payload.get("connection_id")) if payload.get("connection_id") not in (None, "") else None
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "El perfil ARCA indicado no es válido."}), 400
    if reason not in {"resultado_indeterminado", "proceso_interrumpido", "verificacion_manual"}:
        return jsonify({"success": False, "error": "Seleccioná un motivo válido para la conciliación."}), 400
    try:
        db.session.add(AuditLog(
            action="fiscal_recovery_requested", entity="fiscal_connection", company_id=company_id,
            user_id=current_user.id, detail=f"Motivo: {reason}", ip_address=request.remote_addr,
        ))
        db.session.commit()
        result = FiscalAuthorizationService.recover_interrupted_issuance(
            db.session,
            company_id=company_id,
            actor_user_id=int(current_user.id),
            connection_id=connection_id,
        )
    except FiscalError as exc:
        db.session.rollback()
        return jsonify({"success": False, "status": "blocked", "error": str(exc)}), 409
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "Falló la recuperación fiscal; company_id=%s operator_user_id=%s",
            company_id, current_user.id,
        )
        return jsonify({
            "success": False,
            "status": "error",
            "error": "No se pudo completar la recuperación. El bloqueo fiscal se conserva; verificá el estado antes de reintentar.",
        }), 500

    document = result.get("document")
    response = {
        "success": result["status"] in {"no_lock", "authorized", "rejected"},
        "status": result["status"],
        "process_active": result["status"] == "process_active",
        "fiscal_document_id": document.id if document else None,
    }
    if document is not None:
        response.update({
            "document_status": document.status,
            "environment": document.environment,
            "cbte_tipo": document.cbte_tipo,
            "pos_number": document.pos_number,
            "cbte_number": document.cbte_number,
            "cae": document.cae if document.status == "authorized" else None,
            "cae_due_date": (
                document.cae_due_date.isoformat()
                if document.status == "authorized" and document.cae_due_date
                else None
            ),
        })
    return jsonify(response), (200 if response["success"] else 202)


# ---------------------------------------------------------------------------
# ARCA WSFEXv1 — separate export POS, parameters and Factura E service export.
# These routes never route export documents through the domestic WSFEv1 client.
# ---------------------------------------------------------------------------
@bp.post("/facturacion/arca/api/exportacion/puntos-de-venta/sincronizar")
@business_billing_admin_required
def arca_fiscal_sync_export_points_of_sale():
    from app import Company, FiscalExportPointOfSale, db
    from services.fiscal.setup_requirements import get_fiscal_setup_requirements
    from services.fiscal.connection_service import get_or_refresh_ticket, load_credentials, resolve_connection
    from services.fiscal.exceptions import FiscalError
    from services.fiscal.wsaa_client import WSAAClient
    from services.fiscal.wsfexv1_client import WSFEXv1Client, extract_fex_block

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    billing_config = _billing_business_config(company)
    fiscal_config = billing_config.get("fiscal") or {}
    requirements = get_fiscal_setup_requirements(
        billing_config.get("documents_enabled") or {},
        fiscal_config.get("iva_condition_id"),
    )
    if not requirements["requires_wsfex"]:
        return jsonify({
            "success": False,
            "error": (
                "WSFEX no es un requisito para los tipos de comprobantes habilitados. "
                "Activá Factura E y verificá que el régimen del emisor corresponda a emisión por Web Services."
            ),
        }), 409

    payload = request.get_json(silent=True) or {}
    raw_connection_id = payload.get("connection_id")
    connection = None
    stage = "validar_perfil"
    try:
        connection_id = int(raw_connection_id) if raw_connection_id not in (None, "") else None
        _company, connection = resolve_connection(
            company_id=company_id, connection_id=connection_id, require_ready=True
        )
        stage = "cargar_credenciales"
        credentials = load_credentials(company_id=company_id, connection_id=connection.id)
        stage = "solicitar_ticket_wsaa_wsfex"
        ticket = get_or_refresh_ticket(
            db.session, company_id=company_id, connection=connection,
            credentials=credentials, wsaa_client=WSAAClient(), service_name="wsfex",
        )
        auth = {"Token": ticket["token"], "Sign": ticket["sign"], "Cuit": connection.issuer_cuit}
        stage = "consultar_catalogo_puntos_wsfex"
        response = WSFEXv1Client(environment=connection.environment).available_points(auth=auth)
        result = extract_fex_block(response, "FEXResultGet") or {}
        raw_points = None
        if isinstance(result, dict):
            for key, value in result.items():
                if str(key).casefold() == "clsfexresponse_ptoventa":
                    raw_points = value
                    break
        if isinstance(raw_points, dict):
            raw_points = [raw_points]
        if not isinstance(raw_points, list):
            raw_points = []
        normalized = []
        for remote in raw_points:
            if not isinstance(remote, dict):
                continue
            try:
                number = int(remote.get("Pve_Nro"))
            except (TypeError, ValueError):
                continue
            blocked = str(remote.get("Pve_Bloqueado") or "").strip().upper() in {"S", "SI", "TRUE", "1"}
            baja = str(remote.get("Pve_FchBaja") or "").strip()
            active = not blocked and baja in {"", "0", "00000000"}
            normalized.append((number, active))
        if not normalized:
            db.session.commit()
            return jsonify({
                "success": True,
                "connection_id": connection.id,
                "no_points_available": True,
                "synced_count": 0,
                "export_points_of_sale": [],
                "warning": (
                    "WSFEXv1 respondió correctamente pero no devolvió puntos FEEWS. "
                    "No se modificaron las asignaciones locales."
                ),
            }), 200

        seen_numbers = {number for number, _active in normalized}
        FiscalExportPointOfSale.query.filter_by(
            company_id=company_id, connection_id=connection.id
        ).filter(~FiscalExportPointOfSale.pos_number.in_(seen_numbers)).update(
            {"active": False}, synchronize_session=False
        )
        synced = []
        for number, active in normalized:
            row = FiscalExportPointOfSale.query.filter_by(
                company_id=company_id, connection_id=connection.id, pos_number=number
            ).first()
            if row is None:
                row = FiscalExportPointOfSale(
                    company_id=company_id, connection_id=connection.id,
                    pos_number=number, description=f"Punto de exportación {number}",
                    active=active,
                )
                db.session.add(row)
                db.session.flush()
            else:
                row.active = active
                row.description = row.description or f"Punto de exportación {number}"
            synced.append({
                "id": row.id,
                "number": number,
                "active": active,
                "branch_id": row.branch_id,
            })
        db.session.commit()
        return jsonify({
            "success": True,
            "connection_id": connection.id,
            "synced_count": len(synced),
            "export_points_of_sale": synced,
        })
    except FiscalError as exc:
        db.session.rollback()
        current_app.logger.warning(
            "Sincronización FEEWS rechazada: company_id=%s connection_id=%s "
            "environment=%s stage=%s error_type=%s",
            company_id,
            connection.id if connection is not None else connection_id,
            connection.environment if connection is not None else "unknown",
            stage,
            type(exc).__name__,
        )
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "No se pudieron sincronizar puntos WSFEXv1 para company_id=%s", company_id
        )
        return jsonify({
            "success": False,
            "error": "No se pudieron sincronizar los puntos de venta de exportación de ARCA.",
        }), 502

@bp.patch("/facturacion/arca/api/exportacion/puntos-de-venta/<int:point_id>/sucursal")
@business_billing_admin_required
def arca_fiscal_map_export_point_of_sale(point_id):
    from app import Branch, FiscalExportPointOfSale, db

    company_id = getattr(current_user, "company_id", None)
    point = FiscalExportPointOfSale.query.filter_by(
        id=point_id, company_id=company_id
    ).first_or_404()
    if not point.active:
        return jsonify({
            "success": False,
            "error": "No se puede asignar una sucursal a un punto de exportación inactivo en ARCA.",
        }), 409
    payload = request.get_json(silent=True) or {}
    raw_branch_id = payload.get("branch_id")
    branch = None
    if raw_branch_id not in (None, "", 0, "0"):
        try:
            branch_id = int(raw_branch_id)
        except (TypeError, ValueError):
            return jsonify({"success": False, "error": "La sucursal indicada no es válida."}), 400
        branch = Branch.query.filter_by(
            id=branch_id, company_id=company_id, active=True
        ).first()
        if branch is None:
            return jsonify({"success": False, "error": "La sucursal no pertenece a esta empresa."}), 400
        duplicate = FiscalExportPointOfSale.query.filter(
            FiscalExportPointOfSale.company_id == company_id,
            FiscalExportPointOfSale.connection_id == point.connection_id,
            FiscalExportPointOfSale.branch_id == branch.id,
            FiscalExportPointOfSale.id != point.id,
        ).first()
        if duplicate:
            return jsonify({
                "success": False,
                "error": "La sucursal ya está asignada a otro punto de venta de exportación.",
            }), 409
    point.branch_id = branch.id if branch else None
    db.session.commit()
    return jsonify({
        "success": True,
        "point_of_sale": point.pos_number,
        "branch_id": point.branch_id,
        "branch_name": branch.name if branch else None,
    })


@bp.get("/facturacion/arca/api/exportacion/parametros")
@business_billing_admin_required
def arca_fiscal_export_parameters():
    from app import Company, db
    from services.fiscal.setup_requirements import get_fiscal_setup_requirements
    from services.fiscal.connection_service import get_or_refresh_ticket, load_credentials, resolve_connection
    from services.fiscal.exceptions import FiscalError
    from services.fiscal.wsaa_client import WSAAClient
    from services.fiscal.wsfexv1_client import WSFEXv1Client, extract_fex_block

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    billing_config = _billing_business_config(company)
    fiscal_config = billing_config.get("fiscal") or {}
    requirements = get_fiscal_setup_requirements(
        billing_config.get("documents_enabled") or {},
        fiscal_config.get("iva_condition_id"),
    )
    if not requirements["requires_wsfex"]:
        return jsonify({
            "success": False,
            "error": "Los catálogos WSFEX solo se consultan cuando Factura E está habilitada y corresponde emisión por Web Services.",
        }), 409

    raw_connection_id = request.args.get("connection_id")
    try:
        connection_id = int(raw_connection_id) if raw_connection_id not in (None, "") else None
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "El perfil ARCA indicado no es válido."}), 400
    quote_date = str(request.args.get("quote_date") or "").strip()
    if len(quote_date) != 8 or not quote_date.isdigit():
        return jsonify({
            "success": False,
            "error": "Indicá quote_date con formato AAAAMMDD para consultar los catálogos oficiales de WSFEXv1.",
        }), 400
    try:
        _company, connection = resolve_connection(
            company_id=company_id, connection_id=connection_id, require_ready=True
        )
        credentials = load_credentials(company_id=company_id, connection_id=connection.id)
        ticket = get_or_refresh_ticket(
            db.session, company_id=company_id, connection=connection,
            credentials=credentials, wsaa_client=WSAAClient(), service_name="wsfex",
        )
        auth = {"Token": ticket["token"], "Sign": ticket["sign"], "Cuit": connection.issuer_cuit}
        client = WSFEXv1Client(environment=connection.environment)

        def catalog_rows(response, collection_key):
            result = extract_fex_block(response, "FEXResultGet") or {}
            raw = None
            if isinstance(result, dict):
                for key, value in result.items():
                    if str(key).casefold() == collection_key.casefold():
                        raw = value
                        break
            if isinstance(raw, dict):
                return [raw]
            return raw if isinstance(raw, list) else []

        countries = catalog_rows(client.available_countries(auth=auth), "ClsFEXResponse_DST_pais")
        currencies = catalog_rows(client.available_currencies(auth=auth), "ClsFEXResponse_Mon")
        units = catalog_rows(client.available_units(auth=auth), "ClsFEXResponse_UMed")
        languages = catalog_rows(client.available_languages(auth=auth), "ClsFEXResponse_Idi")
        quoted = catalog_rows(
            client.available_currencies_with_quote(auth=auth, quote_date=quote_date),
            "ClsFEXResponse_Mon_CON_Cotizacion",
        )

        def clean(rows, fields):
            result = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                result.append({field: row.get(field) for field in fields if field in row})
            return result

        return jsonify({
            "success": True,
            "quote_date": quote_date,
            "countries": clean(countries, ["DST_Codigo", "DST_Ds"]),
            "currencies": clean(currencies, ["Mon_Id", "Mon_Ds"]),
            "units": clean(units, ["Umed_Id", "Umed_Ds"]),
            "languages": clean(languages, ["Idi_Id", "Idi_Ds"]),
            "currency_quotes": clean(quoted, ["Mon_Id", "Mon_ctz", "Mon_fecha"]),
        })
    except FiscalError as exc:
        db.session.rollback()
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "No se pudieron consultar catálogos WSFEXv1 para company_id=%s", company_id
        )
        return jsonify({
            "success": False,
            "error": "No se pudieron consultar los catálogos fiscales de exportación.",
        }), 502


@bp.post("/facturacion/arca/api/ventas/<int:sale_id>/emitir-e")
@business_billing_admin_required
def arca_fiscal_issue_export_sale(sale_id):
    import hashlib
    import json
    from decimal import Decimal
    from app import Company, FiscalConnection, FiscalDocument, FiscalExportPointOfSale, Sale, db
    from services.fiscal.setup_requirements import get_fiscal_setup_requirements
    from services.fiscal.connection_service import resolve_connection
    from services.fiscal.exceptions import FiscalAuthorizationUnknown, FiscalError
    from services.fiscal.export_authorization_service import FiscalExportAuthorizationService
    from services.fiscal.export_invoice_builder import FiscalExportInvoiceBuilder

    company_id = getattr(current_user, "company_id", None)
    company = Company.query.filter_by(id=company_id).first_or_404()
    billing_config = _billing_business_config(company)
    fiscal_config = billing_config.get("fiscal") or {}
    requirements = get_fiscal_setup_requirements(
        billing_config.get("documents_enabled") or {},
        fiscal_config.get("iva_condition_id"),
    )
    sale = (
        Sale.query.filter_by(id=sale_id, company_id=company.id)
        .with_for_update()
        .populate_existing()
        .first_or_404()
    )
    payload_in = request.get_json(silent=True) or {}

    try:
        _tenant, selected_profile = resolve_connection(company_id=company.id, require_ready=False)
        authorized_document = FiscalDocument.query.filter_by(
            company_id=company.id,
            issuer_cuit=selected_profile.issuer_cuit,
            environment=selected_profile.environment,
            source_type="sale",
            source_id=sale.id,
            status="authorized",
        ).order_by(FiscalDocument.id.desc()).first()
        if authorized_document is not None:
            return jsonify({
                "success": False,
                "already_authorized": True,
                "fiscal_document_id": authorized_document.id,
                "cbte_tipo": authorized_document.cbte_tipo,
                "message": "Esta venta ya tiene un comprobante autorizado. No se emitió otro.",
            }), 409

        pending_document = (
            FiscalDocument.query.filter(
                FiscalDocument.company_id == company.id,
                FiscalDocument.issuer_cuit == selected_profile.issuer_cuit,
                FiscalDocument.environment == selected_profile.environment,
                FiscalDocument.source_type == "sale",
                FiscalDocument.source_id == sale.id,
                FiscalDocument.status.in_({"pending", "unknown"}),
            )
            .order_by(FiscalDocument.id.desc())
            .first()
        )
        if pending_document is not None:
            if pending_document.cbte_tipo != 19:
                raise FiscalError(
                    "La venta tiene un intento fiscal doméstico pendiente o indeterminado. "
                    "Primero conciliá ese intento con WSFEv1; no se inició una Factura E."
                )
            original_connection = FiscalConnection.query.filter_by(
                id=pending_document.connection_id, company_id=company.id
            ).first()
            if original_connection is None:
                raise FiscalError("No se encontró el perfil que originó la Factura E pendiente.")
            resolve_connection(
                company_id=company.id,
                connection_id=original_connection.id,
                require_ready=True,
            )
            stored_payload = json.loads(pending_document.request_payload_json or "{}")
            if not isinstance(stored_payload, dict) or not stored_payload:
                raise FiscalError("El intento pendiente no conserva la solicitud WSFEX original.")
            document = FiscalExportAuthorizationService.authorize(
                db.session,
                company_id=company.id,
                connection_id=pending_document.connection_id,
                pos_number=pending_document.pos_number,
                payload=stored_payload,
                idempotency_key=pending_document.idempotency_key,
                source_type="sale",
                source_id=sale.id,
                branch_id=pending_document.branch_id,
            )
        else:
            _tenant, connection = resolve_connection(
                company_id=company.id,
                connection_id=selected_profile.id,
                require_ready=True,
            )
            if sale.comprobante_emitido:
                raise FiscalError("La venta ya figura como comprobante emitido manualmente. No se generará una Factura E duplicada.")
            if not sale.requiere_comprobante:
                raise FiscalError("La venta no fue marcada para emitir un comprobante fiscal.")
            if str(sale.tipo_comprobante or "").strip().lower() != "factura_e":
                raise FiscalError("La venta debe estar configurada como Factura E antes de emitir por WSFEXv1.")
            if not requirements["factura_e_enabled"]:
                raise FiscalError("Factura E no está habilitada en Tipos de comprobantes para esta empresa.")
            if not requirements["requires_wsfex"]:
                raise FiscalError("Este emisor debe emitir Factura E desde ARCA Comprobantes en línea. WSFEX no corresponde a su condición fiscal.")
            if sale.branch_id is None:
                raise FiscalError("Asigná la venta a una sucursal antes de seleccionar el punto de exportación.")
            export_points = FiscalExportPointOfSale.query.filter_by(
                company_id=company.id,
                connection_id=connection.id,
                branch_id=sale.branch_id,
                active=True,
            ).order_by(FiscalExportPointOfSale.pos_number.asc()).all()
            if not export_points:
                raise FiscalError(
                    "No hay un punto FEEWS de exportación activo asignado a la sucursal. "
                    "Sincronizá WSFEX y vinculá un punto de exportación antes de emitir."
                )
            if len(export_points) > 1:
                raise FiscalError(
                    "Hay más de un punto FEEWS asignado a esta sucursal. Dejá uno solo activo para Factura E."
                )
            export_data = payload_in.get("export_data") if isinstance(payload_in, dict) else None
            if not isinstance(export_data, dict):
                raise FiscalError("Faltan los datos del comprador y de la operación de exportación.")
            fiscal_payload = FiscalExportInvoiceBuilder.build_service_invoice(
                company=company,
                sale=sale,
                config=_billing_business_config(company),
                pos_number=export_points[0].pos_number,
                export_data=export_data,
            )
            canonical = json.dumps(
                fiscal_payload,
                sort_keys=True,
                separators=(",", ":"),
                default=lambda value: format(value, "f") if isinstance(value, Decimal) else str(value),
            ).encode("utf-8")
            fingerprint = hashlib.sha256(canonical).hexdigest()
            idempotency_key = f"sale-export:{connection.environment}:{sale.id}:{fingerprint[:48]}"
            document = FiscalExportAuthorizationService.authorize(
                db.session,
                company_id=company.id,
                pos_number=export_points[0].pos_number,
                payload=fiscal_payload,
                idempotency_key=idempotency_key,
                source_type="sale",
                source_id=sale.id,
                branch_id=sale.branch_id,
            )
        return jsonify({
            "success": document.status == "authorized",
            "status": document.status,
            "fiscal_document_id": document.id,
            "issuer_cuit": document.issuer_cuit,
            "environment": document.environment,
            "cbte_tipo": document.cbte_tipo,
            "pos_number": document.pos_number,
            "cbte_number": document.cbte_number,
            "cae_due_date": document.cae_due_date.isoformat() if document.cae_due_date else None,
            "pdf_url": (
                url_for("company_billing.arca_fiscal_document_pdf", fiscal_document_id=document.id)
                if document.status == "authorized" else None
            ),
            "message": (
                "Factura E autorizada por ARCA."
                if document.status == "authorized"
                else "ARCA rechazó la Factura E. Revisá la observación antes de generar un nuevo intento."
            ),
        }), (
            200 if document.status == "authorized"
            else 202 if document.status in {"pending", "unknown"}
            else 422
        )
    except FiscalAuthorizationUnknown as exc:
        current_app.logger.warning(
            "WSFEXv1 no confirmó la Factura E; company_id=%s sale_id=%s",
            company.id, sale.id,
        )
        return jsonify({"success": False, "status": "unknown", "error": str(exc)}), 202
    except FiscalError as exc:
        db.session.rollback()
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "No se pudo emitir Factura E por WSFEXv1; company_id=%s sale_id=%s",
            company.id, sale.id,
        )
        return jsonify({
            "success": False,
            "error": "No se pudo completar la Factura E. Verificá el estado fiscal antes de repetir la solicitud.",
        }), 500


@bp.get("/facturacion/demo")
@business_billing_admin_required
def fiscal_demo_center():
    """Show isolated, tenant-scoped internal fiscal simulations."""
    from app import FiscalDemoDocument, db

    company = _active_fiscal_demo_company_or_404()
    documents = (
        FiscalDemoDocument.query.filter_by(company_id=company.id)
        .order_by(FiscalDemoDocument.created_at.desc(), FiscalDemoDocument.id.desc())
        .limit(50)
        .all()
    )
    return render_template(
        "company_billing/fiscal_demo.html",
        company=company,
        documents=documents,
        request_key=str(uuid.uuid4()),
        created_id=request.args.get("created", type=int),
    )


@bp.post("/facturacion/demo/crear")
@business_billing_admin_required
def fiscal_demo_create():
    """Persist a sample-only document in the dedicated DEMO table."""
    import json
    from app import FiscalDemoDocument, db
    from services.fiscal.demo_mode import calculate_demo_document, normalize_request_key

    company = _active_fiscal_demo_company_or_404()
    try:
        request_key = normalize_request_key(request.form.get("request_key"))
        existing = FiscalDemoDocument.query.filter_by(
            company_id=company.id, request_key=request_key
        ).first()
        if existing is not None:
            flash("Esta simulación ya se había guardado. No se creó un duplicado.", "info")
            return redirect(url_for("company_billing.fiscal_demo_center", created=existing.id))

        descriptions = request.form.getlist("item_description")
        quantities = request.form.getlist("item_quantity")
        unit_prices = request.form.getlist("item_unit_price")
        vat_rates = request.form.getlist("item_vat_rate")
        if not descriptions or not (
            len(descriptions) == len(quantities) == len(unit_prices) == len(vat_rates)
        ):
            raise ValueError("Revisá los renglones: cada uno debe tener descripción, cantidad, precio y alícuota.")

        raw_items = [
            {
                "description": descriptions[index],
                "quantity": quantities[index],
                "unit_price": unit_prices[index],
                "vat_rate": vat_rates[index],
            }
            for index in range(len(descriptions))
        ]
        calculation = calculate_demo_document(
            request.form.get("document_type"),
            raw_items,
        )
        concept = (request.form.get("concept") or "productos").strip().lower()
        if concept not in {"productos", "servicios"}:
            raise ValueError("El concepto de la simulación no es válido.")

        receiver_name = (request.form.get("receiver_name") or "").strip()[:160]
        if not receiver_name:
            receiver_name = "Consumidor de prueba"

        document = FiscalDemoDocument(
            company_id=company.id,
            created_by_user_id=current_user.id,
            request_key=request_key,
            issuer_name_snapshot="StockArMobile - EMISOR FICTICIO DEMO",
            document_type=calculation["document_type"],
            receiver_name=receiver_name,
            concept=concept,
            items_json=json.dumps(calculation["items"], ensure_ascii=False),
            currency_code="ARS",
            net_amount=calculation["net_amount"],
            vat_amount=calculation["vat_amount"],
            total_amount=calculation["total_amount"],
            status="simulated",
        )
        db.session.add(document)
        db.session.commit()
        flash("Simulación guardada. No se creó una venta real ni se envió información a ARCA.", "success")
        return redirect(url_for("company_billing.fiscal_demo_center", created=document.id))
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    except IntegrityError:
        db.session.rollback()
        existing = FiscalDemoDocument.query.filter_by(
            company_id=company.id, request_key=(request.form.get("request_key") or "")[:36]
        ).first()
        if existing is not None:
            flash("Esta simulación ya se había guardado. No se creó un duplicado.", "info")
            return redirect(url_for("company_billing.fiscal_demo_center", created=existing.id))
        flash("No se pudo guardar la simulación. Revisá los datos e intentá nuevamente.", "danger")
    except Exception:
        db.session.rollback()
        current_app.logger.exception("No se pudo guardar el documento fiscal DEMO company_id=%s", company.id)
        flash("No se pudo guardar la simulación. No se aplicaron cambios.", "danger")
    return redirect(url_for("company_billing.fiscal_demo_center"))


@bp.get("/facturacion/demo/<int:demo_document_id>/pdf")
@business_billing_admin_required
def fiscal_demo_document_pdf(demo_document_id):
    """Download a PDF with repeated demo warnings; never uses the ARCA PDF/QR service."""
    from app import FiscalDemoDocument
    from services.fiscal.demo_pdf_service import build_fiscal_demo_pdf

    company = _active_fiscal_demo_company_or_404()
    document = FiscalDemoDocument.query.filter_by(
        id=demo_document_id,
        company_id=company.id,
    ).first_or_404()
    pdf = build_fiscal_demo_pdf(company=company, document=document)
    return send_file(
        pdf,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"stockarmobile-demo-{document.id:08d}.pdf",
    )
