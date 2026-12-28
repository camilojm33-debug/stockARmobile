"""
StockArmobile - aplicacion Flask de inventario, ventas, clientes y QR.
Compatible con SQLite local, PostgreSQL/Render y Flask-Login.
"""

import os
import json
import sys
import threading
import time
import mimetypes
import secrets

import click
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

from flask import abort, current_app, flash, g, jsonify, make_response, redirect, render_template, request, send_from_directory, session, url_for
from flask_login import UserMixin, current_user, login_required
from flask_wtf import FlaskForm
from flask_wtf.csrf import CSRFError
from sqlalchemy import CheckConstraint, ForeignKeyConstraint, Index, UniqueConstraint, event, inspect as sa_inspect, select, text
from sqlalchemy.exc import ProgrammingError
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash
from wtforms import BooleanField, DateField, DecimalField, PasswordField, SelectField, StringField, SubmitField, TextAreaField
from wtforms.validators import DataRequired, Email, Length, NumberRange, Optional
from config.logging_config import configure_logging
from services.notification_service import get_notification_payload, mark_notification_read, mark_notifications_seen
from services.search_service import global_search
from stockarmobile import create_app
from stockarmobile.audit import record_audit_entry
from stockarmobile.constants import (
    HEADER_CORRELATION_ID,
    HEADER_CSRF_TOKEN,
    HEADER_REQUEST_ID,
    SESSION_REFERRAL_CODE,
    SESSION_REFERRAL_COOKIE,
)
from stockarmobile.context import bind_current_tenant_context
from stockarmobile.decorators import company_admin_required, seller_required, superadmin_required, tenant_required, trial_required
from stockarmobile.extensions import csrf, db, login_manager, migrate
from services.referral_network_service import network_bp, install_commission_hook
from services.fiscal.superadmin_admin import bp as fiscal_superadmin_bp
from mercadopago_point import bp as mercadopago_point_bp
from maintenance import maintenance_bp
from stockarmobile.helpers.dates import utcnow_naive
from stockarmobile.helpers.validators import is_valid_email
from stockarmobile.responses import api_error
from stockarmobile.permissions import EMPLOYEE_ADMIN_ONLY, employee_endpoint_permission, user_role
from stockarmobile.tenant import (
    get_current_company_id as _shared_get_current_company_id,
    model_table_exists as _shared_model_table_exists,
    scope_query_to_company as _shared_scope_query_to_company,
)

try:
    from psycopg2.errors import UndefinedTable as PGUndefinedTable
except ImportError:  # pragma: no cover - unavailable outside postgres runtime
    PGUndefinedTable = None


class _NeverUndefinedTableError(Exception):
    pass


UndefinedTableError = PGUndefinedTable or _NeverUndefinedTableError


configure_logging()
app = create_app(__name__, template_folder="templates", static_folder="static")
sys.modules.setdefault("app", sys.modules[__name__])
is_production_env = bool(app.config.get("IS_PRODUCTION_ENV", False))

from services.critical_operation_journal_store import (
    CriticalOperationJournalStore,
)

critical_journal_store = CriticalOperationJournalStore(
    app.config.get("SQLALCHEMY_DATABASE_URI"),
    fallback_db=db,
)

if is_production_env:
    # Never silently fall back to the commercial database in production:
    # replacing/restoring it must not erase the critical-operation journal.
    # Initialize and verify the separate schema before serving any request. This
    # remains safe even if a Render Blueprint update has not yet changed the
    # service start command; the initializer never touches DATABASE_URL.
    critical_journal_store.require_available(require_independent=True)
    critical_journal_store.ensure_schema()
    critical_journal_store.verify_schema()

MONEY = db.Numeric(18, 2)
PERCENT = db.Numeric(10, 4)

SALE_UNIT_CHOICES = [
    ("unidad", "Unidad"),
    ("kilogramo", "Kilogramo"),
    ("gramos", "Gramo"),
    ("litros", "Litro"),
    ("mililitros", "Mililitro"),
    ("metros", "Metro"),
    ("centimetros", "Centímetro"),
    ("caja", "Caja"),
    ("pack", "Pack"),
    ("bolsa", "Bolsa"),
    ("botella", "Botella"),
    ("paquete", "Paquete"),
    ("docena", "Docena"),
    ("media_docena", "Media docena"),
]

SALE_UNIT_LABELS = {value: label for value, label in SALE_UNIT_CHOICES}

UNIT_MEASURE_CHOICES = [
    ("u", "Unidad"),
    ("kg", "Kilogramo"),
    ("g", "Gramo"),
    ("l", "Litro"),
    ("ml", "Mililitro"),
    ("m", "Metro"),
    ("cm", "Centímetro"),
    ("caja", "Caja"),
    ("pack", "Pack"),
    ("bolsa", "Bolsa"),
    ("botella", "Botella"),
    ("paquete", "Paquete"),
    ("docena", "Docena"),
    ("media_docena", "Media docena"),
]

PRODUCT_UNIT_CHOICES = UNIT_MEASURE_CHOICES

UNIT_MEASURE_DEFAULTS = {
    "unidad": "u",
    "kilogramo": "kg",
    "gramos": "g",
    "litros": "l",
    "mililitros": "ml",
    "metros": "m",
    "centimetros": "cm",
    "caja": "caja",
    "pack": "pack",
    "bolsa": "bolsa",
    "botella": "botella",
    "paquete": "paq",
    "docena": "doc",
    "media_docena": "1/2 doc",
}

login_manager.login_view = "auth.login"
login_manager.login_message = "Debes iniciar sesion para acceder a esta pagina."
login_manager.login_message_category = "info"

_PUBLIC_RATE_LIMIT_BUCKETS = {}
_PUBLIC_RATE_LIMIT_LOCK = threading.Lock()
_PUBLIC_RATE_LIMIT_RULES = [
    {"method": "POST", "path": "/auth/login", "limit": 10, "window": 60},
    {"method": "POST", "path": "/auth/register", "limit": 5, "window": 300},
    {"method": "POST", "path": "/auth/forgot-password", "limit": 5, "window": 300},
    {"method": "POST", "path_prefix": "/auth/reset-password/", "limit": 8, "window": 600},
    {"method": "POST", "path": "/landing/contact", "limit": 5, "window": 300},
]


def is_api_request() -> bool:
    path = request.path or ""
    return bool(path.startswith("/ventas/api/") or path.startswith("/api/") or path.startswith("/dashboard/ai-agent/") or request.is_json)


def _request_client_ip() -> str:
    """Resolve the client IP using an explicit trusted proxy hop count."""
    try:
        trusted_hops = max(0, int(os.environ.get("TRUST_PROXY_HOPS", "1")))
    except (TypeError, ValueError):
        trusted_hops = 1
    forwarded = [item.strip() for item in (request.headers.get("X-Forwarded-For") or "").split(",") if item.strip()]
    if trusted_hops and len(forwarded) >= trusted_hops:
        return forwarded[-trusted_hops]
    return (request.remote_addr or "unknown").strip()


def _find_rate_limit_rule(method: str, path: str):
    normalized_method = (method or "").upper()
    normalized_path = (path or "").strip()
    for rule in _PUBLIC_RATE_LIMIT_RULES:
        if normalized_method != rule["method"]:
            continue
        exact_path = rule.get("path")
        if exact_path and normalized_path == exact_path:
            return rule
        path_prefix = rule.get("path_prefix")
        if path_prefix and normalized_path.startswith(path_prefix):
            return rule
    return None


def _redis_rate_limit_client():
    redis_url = (os.environ.get("REDIS_URL") or "").strip()
    if not redis_url:
        return None
    try:
        import redis
        return redis.Redis.from_url(redis_url, socket_connect_timeout=1, socket_timeout=1, decode_responses=True)
    except Exception:
        return None


def _is_rate_limited(rule, scope_key: str) -> tuple[bool, int]:
    now_ts = time.time()
    redis_client = _redis_rate_limit_client()
    if redis_client is not None:
        try:
            window = int(rule["window"])
            limit = int(rule["limit"])
            bucket_name = rule.get("path") or rule.get("path_prefix")
            bucket_start = int(now_ts // window) * window
            key = f"stockarmobile:public-rate:{bucket_name}:{scope_key}:{bucket_start}"
            count = int(redis_client.incr(key))
            if count == 1:
                redis_client.expire(key, window + 5)
            if count > limit:
                retry_after = max(1, int(window - (now_ts - bucket_start)))
                return True, retry_after
            return False, 0
        except Exception:
            current_app.logger.exception("Shared Redis rate limiter unavailable; falling back to process memory.")
    window = int(rule["window"])
    limit = int(rule["limit"])
    bucket_key = f"{scope_key}:{rule.get('path') or rule.get('path_prefix')}"
    with _PUBLIC_RATE_LIMIT_LOCK:
        max_window = max(item["window"] for item in _PUBLIC_RATE_LIMIT_RULES)
        for key, timestamps in list(_PUBLIC_RATE_LIMIT_BUCKETS.items()):
            recent = [ts for ts in timestamps if now_ts - ts <= max_window]
            if recent:
                _PUBLIC_RATE_LIMIT_BUCKETS[key] = recent
            else:
                _PUBLIC_RATE_LIMIT_BUCKETS.pop(key, None)

        timestamps = [ts for ts in _PUBLIC_RATE_LIMIT_BUCKETS.get(bucket_key, []) if now_ts - ts <= window]
        if len(timestamps) >= limit:
            oldest_in_window = timestamps[0]
            retry_after = max(1, int(window - (now_ts - oldest_in_window)))
            _PUBLIC_RATE_LIMIT_BUCKETS[bucket_key] = timestamps
            return True, retry_after

        timestamps.append(now_ts)
        _PUBLIC_RATE_LIMIT_BUCKETS[bucket_key] = timestamps
    return False, 0


@app.errorhandler(413)
def handle_request_entity_too_large(error):
    # La validación del logo ya limita el archivo a 3 MB. Dependiendo de la
    # versión de Werkzeug, el parser multipart puede cortar antes de entrar
    # al endpoint; convertir ese 413 en una respuesta controlada evita que el
    # usuario vea un error genérico y mantiene el flujo de configuración.
    if request.path.rstrip("/") == "/admin/company-logo/upload":
        flash("El logo supera el tamaño máximo de 3 MB.", "danger")
        return redirect(url_for("company_billing.company_settings", panel="company"))
    return error


@app.before_request
def configure_company_logo_upload_limits():
    if request.path.rstrip("/") != "/admin/company-logo/upload":
        return None
    # Werkzeug permite ajustar por request el límite de lectura. Se hace antes
    # de acceder a request.files para que el endpoint pueda aplicar su propio
    # límite de 3 MB y devolver un mensaje controlado.
    try:
        minimum_limit = 4 * 1024 * 1024
        current_limit = request.max_content_length
        if current_limit is None or current_limit < minimum_limit:
            request.max_content_length = minimum_limit
        current_form_limit = request.max_form_memory_size
        if current_form_limit is None or current_form_limit < minimum_limit:
            request.max_form_memory_size = minimum_limit
    except (AttributeError, TypeError, ValueError):
        pass
    return None


@app.before_request
def enforce_public_rate_limits():
    if app.config.get("TESTING") and not app.config.get("ENABLE_RATE_LIMITS_IN_TESTS", False):
        return None
    rule = _find_rate_limit_rule(request.method, request.path)
    if rule is None:
        return None

    scope_key = _request_client_ip()
    limited, retry_after = _is_rate_limited(rule, scope_key)
    if not limited:
        return None

    message = "Demasiados intentos. Esperá unos segundos e intentá nuevamente."
    response = None
    if is_api_request():
        response = jsonify({"success": False, "error": message})
        response.status_code = 429
    else:
        flash(message, "warning")
        redirect_target = request.referrer or request.path or url_for("auth.login")
        response = redirect(redirect_target)
        response.status_code = 429
    response.headers["Retry-After"] = str(retry_after)
    return response


@login_manager.unauthorized_handler
def unauthorized_handler():
    if is_api_request():
        return jsonify({"success": False, "error": "Debes iniciar sesión para acceder a este recurso."}), 401
    return redirect(url_for("auth.login"))


def utcnow():
    return utcnow_naive()


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(self), microphone=()")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self' https: data: blob:; "
        "script-src 'self' 'unsafe-inline' https:; "
        "style-src 'self' 'unsafe-inline' https:; "
        "font-src 'self' data: https:; "
        "img-src 'self' data: blob: https:; "
        "connect-src 'self' https: wss:; "
        "worker-src 'self' blob:; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "frame-src 'self' https://*.mercadopago.com; "
        "frame-ancestors 'self';",
    )
    if is_production_env:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        csp_value = response.headers.get("Content-Security-Policy", "")
        if "upgrade-insecure-requests" not in csp_value:
            response.headers["Content-Security-Policy"] = (csp_value + " upgrade-insecure-requests;").strip()
    return response


@login_manager.user_loader
def load_user(user_id):
    """Load an active identity and bind its selected, authorized company membership."""
    try:
        user = db.session.get(User, int(user_id))
    except (TypeError, ValueError):
        return None
    if user is None or not bool(getattr(user, "active", True)):
        return None

    if (getattr(user, "role", None) or "").strip().lower() == "superadmin":
        return user

    from stockarmobile.company_memberships import (
        ACTIVE_COMPANY_SESSION_KEY,
        apply_membership_context,
        choose_membership_for_login,
        get_membership,
    )

    primary_company_id = getattr(user, "company_id", None)
    membership = choose_membership_for_login(
        user,
        session.get(ACTIVE_COMPANY_SESSION_KEY),
    )
    if membership is not None:
        apply_membership_context(user, membership)
        session[ACTIVE_COMPANY_SESSION_KEY] = int(membership.company_id)
        return user

    # An explicit revoked/suspended primary membership must never fall through
    # to the legacy primary-company compatibility path. Keep the identity
    # authenticated without tenant privileges so it can accept a new invitation.
    primary_membership = (
        get_membership(user.id, primary_company_id)
        if primary_company_id is not None else None
    )
    from app import CompanyMembership
    has_any_membership = CompanyMembership.query.filter_by(user_id=user.id).first() is not None
    if primary_membership is not None or has_any_membership:
        from sqlalchemy.orm.attributes import set_committed_value
        set_committed_value(user, "company_id", None)
        set_committed_value(user, "role", "user")
        set_committed_value(user, "permissions_json", "[]")
        user.company_membership_active = False
        user.company_membership_missing = True
        session.pop(ACTIVE_COMPANY_SESSION_KEY, None)
        return user

    # Compatibility for legacy tenant accounts that have not yet received a
    # membership row (e.g. an app bootstrapped without running Alembic).
    if primary_company_id is not None:
        session[ACTIVE_COMPANY_SESSION_KEY] = int(primary_company_id)
        user.company_membership_active = bool(user.active)
        user.company_membership_role = user.role or "user"
        return user

    # Referral sellers and other non-tenant identities remain global accounts.
    return user


def get_current_company_id():
    return _shared_get_current_company_id(current_user)


def scope_query_to_company(query, model):
    return _shared_scope_query_to_company(query, model, current_user_obj=current_user)


def model_table_exists(model):
    return _shared_model_table_exists(db.engine, model)


def get_company_access_state(company_id):
    from app import Company
    from services.subscription_service import SubscriptionService

    if company_id is None:
        return {"status": "missing", "can_access": False, "reason": "No hay empresa activa."}
    company = db.session.get(Company, company_id)
    if company is None:
        return {"status": "missing", "can_access": False, "reason": "Empresa no encontrada."}
    if not company.active:
        return {"status": "suspended", "can_access": False, "reason": "La empresa ha sido suspendida."}

    subscription = SubscriptionService.active_subscription_for_company(company.id)
    state = SubscriptionService.resolve_company_access_state(company, subscription=subscription)
    return {
        "status": state["status"],
        "can_access": bool(state["can_access"]),
        "reason": state["reason"],
    }


_COMPANY_LOGO_MIGRATION_LOCK = threading.Lock()


def _safe_company_logo_public_token(company):
    token = (getattr(company, "logo_public_token", None) or "").strip()
    if token:
        return token
    from app import Company
    while True:
        candidate = secrets.token_urlsafe(24)
        if not Company.query.filter_by(logo_public_token=candidate).first():
            company.logo_public_token = candidate
            return candidate


def _migrate_company_logos_to_database():
    """One-time per worker migration of legacy filesystem logos into Postgres."""
    if app.extensions.get("_company_logos_migrated"):
        return
    with _COMPANY_LOGO_MIGRATION_LOCK:
        if app.extensions.get("_company_logos_migrated"):
            return
        try:
            from app import Company
            companies = Company.query.filter(
                Company.logo_data.is_(None),
                Company.logo.isnot(None),
            ).all()
            changed = False
            for company in companies:
                raw_logo = (company.logo or "").strip()
                if not raw_logo.startswith("/static/uploads/companies/"):
                    continue
                prefix = f"/static/uploads/companies/{company.id}/"
                if not raw_logo.startswith(prefix):
                    continue
                relative = raw_logo[len("/static/"):]
                absolute = os.path.join(app.static_folder or "", relative)
                if not os.path.isfile(absolute):
                    continue
                try:
                    with open(absolute, "rb") as handle:
                        payload = handle.read()
                    if not payload or len(payload) > (3 * 1024 * 1024):
                        continue
                    mime = mimetypes.guess_type(absolute)[0] or "application/octet-stream"
                    if not mime.startswith("image/"):
                        continue
                    token = _safe_company_logo_public_token(company)
                    company.logo_data = payload
                    company.logo_mime_type = mime
                    company.logo = f"/company-logo/{token}"
                    changed = True
                except OSError:
                    continue
            if changed:
                db.session.commit()
            app.extensions["_company_logos_migrated"] = True
        except Exception:
            db.session.rollback()
            app.logger.exception("No se pudo migrar automáticamente los logos locales a PostgreSQL.")
            # Allow a later request to retry without making the whole application unavailable.
            return


@app.before_request
def migrate_legacy_company_logos_once():
    _migrate_company_logos_to_database()
    return None


@app.before_request
def bind_tenant_context():
    # Refresh the authenticated identity's selected membership before any
    # tenant-aware helpers or permission guards cache company/role in `g`.
    refresh_cached_company_membership_context()
    bind_current_tenant_context(current_user)


@app.before_request
def enforce_employee_endpoint_permissions():
    """Deny tenant modules to employees unless the matching permission was granted.

    This is a defense-in-depth layer: menu visibility is not security. Direct
    URL/API access must respect the same explicit permission matrix.
    """
    if not current_user.is_authenticated:
        return None

    if user_role(current_user) != "user":
        return None

    requirement = employee_endpoint_permission(request.endpoint, request.method)
    if requirement is None:
        return None

    if requirement == EMPLOYEE_ADMIN_ONLY:
        message = "Este módulo está reservado para el administrador de la empresa."
    elif _user_has_permission(current_user, requirement):
        return None
    else:
        message = "No tenés permiso para acceder a este módulo."

    if is_api_request() or request.is_json:
        return api_error(message, 403)
    return abort(403)


@app.before_request
def trace_mp_qr_requests():
    path = request.path or ""
    if not path.startswith("/ventas/api/mp-qr/"):
        return None
    g.mp_qr_trace_started = True
    g.mp_qr_endpoint_entered = False
    g.mp_qr_csrf_header_present = bool(request.headers.get(HEADER_CSRF_TOKEN))
    g.mp_qr_request_method = request.method
    g.mp_qr_request_path = path
    g.mp_qr_request_endpoint = request.endpoint or ""
    g.mp_qr_request_id = request.headers.get(HEADER_REQUEST_ID) or request.headers.get(HEADER_CORRELATION_ID) or ""
    g.mp_qr_user_id = None
    g.mp_qr_company_id = None
    try:
        if current_user.is_authenticated:
            g.mp_qr_user_id = getattr(current_user, "id", None)
            g.mp_qr_company_id = getattr(current_user, "company_id", None)
    except Exception as exc:
        app.logger.warning("MP QR trace incoming user-context capture failed: %s", exc)
    app.logger.info(
        "MP QR trace incoming: method=%s path=%s endpoint=%s csrf_header_present=%s company_id=%s user_id=%s request_id=%s",
        request.method,
        path,
        request.endpoint or "",
        g.mp_qr_csrf_header_present,
        getattr(g, "mp_qr_company_id", None),
        getattr(g, "mp_qr_user_id", None),
        g.mp_qr_request_id,
    )
    return None


@app.after_request
def trace_mp_qr_response(response):
    path = request.path or ""
    if path.startswith("/ventas/api/mp-qr/"):
        app.logger.info(
            "MP QR trace outgoing: method=%s path=%s endpoint=%s entered=%s status=%s content_type=%s csrf_header_present=%s company_id=%s user_id=%s request_id=%s",
            request.method,
            path,
            request.endpoint or "",
            bool(getattr(g, "mp_qr_endpoint_entered", False)),
            response.status_code,
            response.headers.get("Content-Type", ""),
            bool(getattr(g, "mp_qr_csrf_header_present", False)),
            getattr(g, "mp_qr_company_id", None),
            getattr(g, "mp_qr_user_id", None),
            getattr(g, "mp_qr_request_id", ""),
        )
    return response


def refresh_cached_company_membership_context():
    """Reload the identity and bind only its session-selected active membership.

    Flask-Login caches the authenticated user on the application context. A tenant
    switch must never reuse membership-specific ORM attributes from a previous
    request. Refresh the persisted identity, replace Flask-Login's cached object,
    then apply the authorized membership selected in the signed session.
    """
    from flask_login import logout_user
    from app import Company, CompanyMembership, User
    from stockarmobile.company_memberships import (
        ACTIVE_COMPANY_SESSION_KEY,
        apply_membership_context,
        choose_membership_for_login,
    )

    # The signed Flask-Login session is the source of truth for identity.
    # Do not derive the identity key from current_user here: that LocalProxy may
    # still resolve a cached ORM object from a previous tenant/request context.
    raw_user_id = session.get("_user_id")
    if raw_user_id is None:
        # Remember-cookie authentication may not have populated _user_id yet.
        if not current_user.is_authenticated:
            return None
        raw_user_id = current_user.get_id()

    try:
        user_id = int(raw_user_id)
    except (TypeError, ValueError):
        logout_user()
        session.clear()
        return None

    # Flask-Login may hold a User object in the request/app-scoped ORM identity
    # map. Read the persisted identity through an independent short-lived Session
    # so we can refresh that object without removing the main scoped session or
    # detaching other ORM objects used by the current request.
    from sqlalchemy.orm import Session
    cached_identity = current_user._get_current_object()
    identity_session = Session(bind=db.engine, autoflush=False, expire_on_commit=False)
    try:
        persisted_identity = identity_session.get(User, user_id)
        if persisted_identity is None:
            logout_user()
            session.clear()
            return None
        persisted_values = {
            attribute.key: getattr(persisted_identity, attribute.key)
            for attribute in sa_inspect(User).column_attrs
        }
    finally:
        identity_session.close()

    from sqlalchemy.orm.attributes import set_committed_value
    if not bool(persisted_values.get("active", True)):
        logout_user()
        session.clear()
        return None

    # Refresh every mapped column on the cached identity while preserving its
    # attachment to the request's main SQLAlchemy session.
    for attribute_name, value in persisted_values.items():
        set_committed_value(cached_identity, attribute_name, value)
    identity = cached_identity
    g._login_user = identity

    if (identity.role or "").strip().lower() == "superadmin":
        g._stockarmobile_tenant_refresh_debug = (
            f"user={identity.id};role={identity.role};company={identity.company_id};membership=superadmin"
        )
        g.current_company_id = None
        g.current_user_role = "superadmin"
        g._stockarmobile_membership_context_key = (user_id, "superadmin")
        return None

    selected_company_id = session.get(ACTIVE_COMPANY_SESSION_KEY)
    membership = None
    if selected_company_id is not None:
        try:
            selected_company_id = int(selected_company_id)
        except (TypeError, ValueError):
            selected_company_id = None
        if selected_company_id is not None:
            company = Company.query.populate_existing().filter_by(id=selected_company_id).first()
            if company is not None and company.active:
                membership = CompanyMembership.query.populate_existing().filter_by(
                    user_id=user_id,
                    company_id=selected_company_id,
                    active=True,
                    status="active",
                ).first()

    if membership is None:
        membership = choose_membership_for_login(identity, selected_company_id)

    if membership is not None:
        apply_membership_context(identity, membership)
        g._stockarmobile_tenant_refresh_debug = (
            f"user={identity.id};role={identity.role};company={identity.company_id};"
            f"membership_id={membership.id};membership_company={membership.company_id};membership_role={membership.role}"
        )
        identity._stockarmobile_tenant_refresh_debug = g._stockarmobile_tenant_refresh_debug
        selected_company_id = int(membership.company_id)
        session[ACTIVE_COMPANY_SESSION_KEY] = selected_company_id
        g.current_company_id = selected_company_id
        g.current_user_role = membership.role or "user"
        g._stockarmobile_membership_context_key = (user_id, str(selected_company_id))
        return None

    # No active membership remains. Keep the identity authenticated only for
    # invitation acceptance; do not fall back to a revoked primary tenant.
    memberships = CompanyMembership.query.populate_existing().filter_by(user_id=user_id).all()
    primary_company_id = identity.company_id
    primary_membership = next(
        (
            row for row in memberships
            if primary_company_id is not None and int(row.company_id) == int(primary_company_id)
        ),
        None,
    )

    if primary_membership is not None or memberships:
        from sqlalchemy.orm.attributes import set_committed_value

        set_committed_value(identity, "company_id", None)
        set_committed_value(identity, "role", "user")
        set_committed_value(identity, "permissions_json", "[]")
        identity.company_membership_active = False
        identity.company_membership_missing = True
        session.pop(ACTIVE_COMPANY_SESSION_KEY, None)
        g.current_company_id = None
        g.current_user_role = "user"
        g._stockarmobile_membership_context_key = (user_id, "")
        return None

    # Backward compatibility for a legacy account not yet backfilled.
    if primary_company_id is not None:
        identity.company_membership_active = bool(identity.active)
        identity.company_membership_role = identity.role or "user"
        identity.company_membership_missing = False
        session[ACTIVE_COMPANY_SESSION_KEY] = int(primary_company_id)
        g.current_company_id = int(primary_company_id)
        g.current_user_role = identity.role or "user"
        g._stockarmobile_membership_context_key = (user_id, str(int(primary_company_id)))
        return None

    identity.company_membership_missing = False
    g.current_company_id = None
    g.current_user_role = identity.role or "user"
    g._stockarmobile_membership_context_key = (user_id, "")
    return None


@app.before_request
def enforce_password_change_if_required():
    if not current_user.is_authenticated:
        return None
    if not getattr(current_user, "must_change_password", False):
        return None

    endpoint = request.endpoint or ""
    allowed = {
        "auth.force_password_change",
        "auth.logout",
        "static",
    }
    if endpoint in allowed:
        return None
    if is_api_request():
        return api_error("Debes actualizar tu contraseña para continuar.", 403)
    return redirect(url_for("auth.force_password_change"))


@app.before_request
def enforce_membership_required_for_tenant_users():
    """Keep identities without an active tenant signed in, but deny tenant pages."""
    if not current_user.is_authenticated or not getattr(current_user, "company_membership_missing", False):
        return None
    endpoint = request.endpoint or ""
    allowed = {
        "auth.accept_company_invitation",
        "auth.logout",
        "auth.force_password_change",
        "static",
    }
    if endpoint in allowed:
        return None
    abort(403, description="Tu cuenta no tiene una empresa activa. Aceptá una invitación vigente o contactá al administrador.")

@app.before_request
def enforce_billing_restrictions_for_blocked_tenants():
    if not current_user.is_authenticated:
        return None
    if getattr(current_user, "role", None) == "superadmin":
        return None

    endpoint = request.endpoint or ""
    allowed_endpoints = {
        "static",
        "access_status",
        "auth.login",
        "auth.logout",
        "auth.force_password_change",
        "company_billing.subscription_portal",
        "company_billing.create_checkout",
        "company_billing.cancel_subscription",
        "company_billing.reactivate_subscription",
        "company_billing.subscription_payment_pdf",
        "company_billing.subscription_invoice_pdf",
        "company_billing.webhook_mercadopago",
    }
    if endpoint in allowed_endpoints:
        return None

    company_id = get_current_company_id()
    if company_id is None:
        return None

    state = get_company_access_state(company_id)
    if state["can_access"]:
        return None

    if is_api_request():
        return api_error(state["reason"], 403, status=state["status"])
    return redirect(url_for("access_status"))


class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False, index=True)
    email = db.Column(db.String(120), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(256), nullable=False)
    first_name = db.Column(db.String(80))
    last_name = db.Column(db.String(80))
    avatar_url = db.Column(db.String(255))
    auth_provider = db.Column(db.String(30), default="local")
    google_sub = db.Column(db.String(120), unique=True, index=True)
    role = db.Column(db.String(20), default="user")
    permissions_json = db.Column(db.Text)
    active = db.Column(db.Boolean, default=True, nullable=False)
    must_change_password = db.Column(db.Boolean, default=False, nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"))
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    @property
    def name(self):
        full_name = " ".join(part for part in [self.first_name, self.last_name] if part)
        return full_name or self.username

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class CompanyMembership(db.Model):
    """A person's independent role and access policy in one tenant company."""
    __tablename__ = "company_memberships"
    __table_args__ = (
        UniqueConstraint("user_id", "company_id", name="uq_company_memberships_user_company"),
        Index("ix_company_memberships_user", "user_id"),
        Index("ix_company_memberships_company", "company_id"),
        Index("ix_company_memberships_status", "company_id", "status", "active"),
        Index("ix_company_memberships_invitation_hash", "invitation_token_hash", unique=True),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    role = db.Column(db.String(20), nullable=False, default="user")
    permissions_json = db.Column(db.Text, nullable=False, default="[]")
    active = db.Column(db.Boolean, nullable=False, default=True)
    status = db.Column(db.String(20), nullable=False, default="active")
    invitation_token_hash = db.Column(db.String(64), unique=True, index=True)
    invitation_expires_at = db.Column(db.DateTime)
    invited_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    accepted_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    user = db.relationship("User", foreign_keys=[user_id])
    company = db.relationship("Company")
    invited_by = db.relationship("User", foreign_keys=[invited_by_user_id])



@event.listens_for(User, "after_insert")
def _create_initial_company_membership(mapper, connection, target):
    """Give every newly-created tenant user their initial company membership."""
    company_id = getattr(target, "company_id", None)
    if company_id is None or (getattr(target, "role", None) or "").strip().lower() == "superadmin":
        return
    membership_table = CompanyMembership.__table__
    existing = connection.execute(
        select(membership_table.c.id).where(
            membership_table.c.user_id == target.id,
            membership_table.c.company_id == company_id,
        )
    ).first()
    if existing is None:
        connection.execute(membership_table.insert().values(
            user_id=target.id,
            company_id=company_id,
            role=target.role or "user",
            permissions_json=target.permissions_json or "[]",
            active=bool(target.active),
            status="active" if target.active else "revoked",
            created_at=target.created_at or utcnow(),
        ))


@event.listens_for(User, "after_update")
def _sync_primary_company_membership(mapper, connection, target):
    """Keep legacy primary-company role/permissions in sync with their membership."""
    state = sa_inspect(target)
    company_id = getattr(target, "company_id", None)
    if company_id is None or (getattr(target, "role", None) or "").strip().lower() == "superadmin":
        return

    company_changed = state.attrs.company_id.history.has_changes()
    role_changed = state.attrs.role.history.has_changes()
    permissions_changed = state.attrs.permissions_json.history.has_changes()
    if not (company_changed or role_changed or permissions_changed):
        return

    membership_table = CompanyMembership.__table__
    existing = connection.execute(
        select(membership_table.c.id).where(
            membership_table.c.user_id == target.id,
            membership_table.c.company_id == company_id,
        )
    ).first()
    if existing is None:
        connection.execute(membership_table.insert().values(
            user_id=target.id,
            company_id=company_id,
            role=target.role or "user",
            permissions_json=target.permissions_json or "[]",
            active=bool(target.active),
            status="active" if target.active else "revoked",
            created_at=target.created_at or utcnow(),
        ))
        return

    updates = {}
    if company_changed or role_changed:
        updates["role"] = target.role or "user"
    if company_changed or permissions_changed:
        updates["permissions_json"] = target.permissions_json or "[]"
    if updates:
        connection.execute(
            membership_table.update().where(
                membership_table.c.user_id == target.id,
                membership_table.c.company_id == company_id,
            ).values(**updates)
        )


class NotificationReadState(db.Model):
    __tablename__ = "notification_read_states"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, unique=True, index=True)
    last_seen_signature = db.Column(db.String(64), nullable=False)
    # JSON array of per-notification keys already read by this user. The legacy
    # signature fields remain for backwards compatibility with old installs.
    read_notification_keys = db.Column(db.Text, nullable=True)
    last_seen_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)


class Product(db.Model):
    __tablename__ = "products"
    __table_args__ = (
        Index("ix_products_company_barcode", "company_id", "barcode", unique=True),
    )

    id = db.Column(db.Integer, primary_key=True)
    barcode = db.Column(db.String(50), nullable=False, index=True)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text)
    category = db.Column(db.String(100))
    sale_type = db.Column(db.String(30), default="unidad")
    unit_measure = db.Column(db.String(20), default="u")
    photo = db.Column(db.String(255))
    brand = db.Column(db.String(120))
    supplier = db.Column(db.String(160))
    supplier_id = db.Column(db.Integer, db.ForeignKey("suppliers.id"))
    cost_price = db.Column(MONEY, default=Decimal("0.00"))
    price = db.Column(MONEY, default=Decimal("0.00"))
    margin = db.Column(MONEY, default=Decimal("0.00"))
    profit_percent = db.Column(PERCENT, default=Decimal("0.0000"))
    tax = db.Column(PERCENT, default=Decimal("0.0000"))
    fiscal_iva_treatment = db.Column(db.String(20))
    fiscal_iva_rate_id = db.Column(db.Integer)
    fiscal_price_includes_iva = db.Column(db.Boolean)
    stock = db.Column(db.Float, default=0.0)
    min_stock = db.Column(db.Float, default=5.0)
    discount = db.Column(MONEY, default=Decimal("0.00"))
    favorite = db.Column(db.Boolean, default=False, nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"))
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    @property
    def code(self):
        return self.barcode

    @property
    def codigo(self):
        return self.barcode

    @property
    def nombre(self):
        return self.name

    @property
    def categoria(self):
        return self.category

    @property
    def category_name(self):
        return self.category

    @property
    def sku(self):
        return self.barcode

    @property
    def precio_costo(self):
        return self.cost_price

    @property
    def precio_venta(self):
        return self.price

    @property
    def tipo_venta(self):
        return self.sale_type

    @property
    def unidad_medida(self):
        return self.unit_measure

    @property
    def profit_amount(self):
        return float(self.price or 0) - float(self.cost_price or 0)

    @property
    def iva(self):
        return self.tax

    def __repr__(self):
        return f"<Product {self.name}>"


class Client(db.Model):
    __tablename__ = "clients"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    email = db.Column(db.String(120))
    phone = db.Column(db.String(20), index=True)
    address = db.Column(db.Text)
    city = db.Column(db.String(100))
    province = db.Column(db.String(120))
    postal_code = db.Column(db.String(20))
    notes = db.Column(db.Text)
    whatsapp = db.Column(db.String(30))
    fiscal_legal_name = db.Column(db.String(200))
    fiscal_doc_type = db.Column(db.Integer)
    fiscal_doc_number = db.Column(db.String(20))
    fiscal_iva_condition_id = db.Column(db.Integer)
    email_marketing_consent = db.Column(db.String(20), nullable=False, default="unknown", index=True)
    email_marketing_consent_recorded_at = db.Column(db.DateTime)
    email_marketing_consent_source = db.Column(db.String(40))
    email_marketing_consent_evidence = db.Column(db.Text)
    whatsapp_marketing_consent = db.Column(db.String(20), nullable=False, default="unknown", index=True)
    whatsapp_marketing_consent_recorded_at = db.Column(db.DateTime)
    whatsapp_marketing_consent_source = db.Column(db.String(40))
    whatsapp_marketing_consent_evidence = db.Column(db.Text)
    phone_marketing_consent = db.Column(db.String(20), nullable=False, default="unknown", server_default="unknown", index=True)
    phone_marketing_consent_recorded_at = db.Column(db.DateTime)
    phone_marketing_consent_source = db.Column(db.String(40))
    phone_marketing_consent_evidence = db.Column(db.Text)
    marketing_consent_token = db.Column(db.String(96), unique=True, index=True)
    marketing_unsubscribe_token = db.Column(db.String(120), unique=True, index=True)
    birthday = db.Column(db.Date)
    balance = db.Column(MONEY, default=Decimal("0.00"))
    credit_limit = db.Column(MONEY, default=Decimal("0.00"))
    observations = db.Column(db.Text)
    account_current_enabled = db.Column(db.Boolean, default=False, nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False)
    customer_type = db.Column(db.String(20), nullable=False, default="minorista", server_default="minorista", index=True)
    # The physical FK is added by the wholesale-pricing migration. Keeping this
    # column free of an ORM FK lets the legacy baseline migration create clients
    # before the new price_lists table exists.
    price_list_id = db.Column(db.Integer, index=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"))
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    @property
    def price_list(self):
        list_id = getattr(self, "price_list_id", None)
        company_id = getattr(self, "company_id", None)
        if not list_id or not company_id:
            return ""
        try:
            from wholesale_pricing import PriceList
            row = db.session.get(PriceList, int(list_id))
            return row.name if row is not None and row.company_id == company_id else ""
        except Exception:
            return ""

    @property
    def nombre(self):
        return self.name

    @property
    def telefono(self):
        return self.phone


class OfflineClientCreation(db.Model):
    __tablename__ = "offline_client_creations"
    __table_args__ = (
        UniqueConstraint("company_id", "request_key", name="uq_offline_client_creation_company_key"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, nullable=False)
    user_id = db.Column(db.Integer, nullable=False)
    branch_id = db.Column(db.Integer, nullable=True)
    request_key = db.Column(db.String(128), nullable=False)
    payload_hash = db.Column(db.String(64), nullable=False)
    response_location = db.Column(db.String(512), nullable=False)


class PurchaseCreationRequest(db.Model):
    __tablename__ = "purchase_creation_requests"
    __table_args__ = (
        UniqueConstraint("request_key", name="uq_purchase_creation_request_key"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, nullable=False)
    user_id = db.Column(db.Integer, nullable=False)
    branch_id = db.Column(db.Integer, nullable=True)
    request_key = db.Column(db.String(128), nullable=False)
    payload_hash = db.Column(db.String(64), nullable=False)
    purchase_id = db.Column(db.Integer, nullable=True)
    purchase_date = db.Column(db.DateTime, nullable=True)
    response_location = db.Column(db.String(512), nullable=False)


class WhatsAppConsentEvent(db.Model):
    __tablename__ = "whatsapp_consent_events"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    client_id = db.Column(db.Integer, db.ForeignKey("clients.id", ondelete="CASCADE"), nullable=False, index=True)
    previous_status = db.Column(db.String(20), nullable=False)
    new_status = db.Column(db.String(20), nullable=False)
    source = db.Column(db.String(40), nullable=False)
    evidence = db.Column(db.Text, nullable=False)
    actor_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    occurred_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    client = db.relationship("Client")
    actor = db.relationship("User")


class Sale(db.Model):
    __tablename__ = "sales"
    __table_args__ = (
        Index("ix_sales_company_client_txn", "company_id", "client_txn_id", unique=True),
    )

    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.DateTime, default=utcnow, index=True)
    customer = db.Column(db.String(200))
    subtotal = db.Column(MONEY, default=Decimal("0.00"))
    discount = db.Column(MONEY, default=Decimal("0.00"))
    tax = db.Column(MONEY, default=Decimal("0.00"))
    total_amount = db.Column(MONEY, default=Decimal("0.00"))
    payment_method = db.Column(db.String(50))
    secondary_payment_method = db.Column(db.String(50))
    paid_amount = db.Column(MONEY, default=Decimal("0.00"))
    secondary_paid_amount = db.Column(MONEY, default=Decimal("0.00"))
    surcharge = db.Column(MONEY, default=Decimal("0.00"))
    discount_type = db.Column(db.String(20))
    discount_value = db.Column(MONEY)
    discount_reason = db.Column(db.Text)
    surcharge_type = db.Column(db.String(20))
    surcharge_value = db.Column(MONEY)
    surcharge_reason = db.Column(db.Text)
    # Immutable breakdown of commercial charges inherited from a quote.
    # Nullable keeps existing/manual sales fully backward compatible.
    charges_json = db.Column(db.Text)
    client_txn_id = db.Column(db.String(64), index=True)
    document_type = db.Column(db.String(30), default="venta")
    requiere_comprobante = db.Column(db.Boolean, default=False, nullable=False, index=True)
    tipo_comprobante = db.Column(db.String(30))
    observacion_comprobante = db.Column(db.String(255))
    comprobante_emitido = db.Column(db.Boolean, default=False, nullable=False, index=True)
    fiscal_receiver_snapshot_json = db.Column(db.Text)
    fiscal_snapshot_captured_at = db.Column(db.DateTime)
    status = db.Column(db.String(30), default="confirmada", index=True)
    qr_reference = db.Column(db.String(160))
    note = db.Column(db.Text)
    client_id = db.Column(db.Integer, db.ForeignKey("clients.id"))
    seller_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"))
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="SET NULL"), index=True)
    cash_session_id = db.Column(db.Integer, db.ForeignKey("cash_sessions.id"), index=True)
    client = db.relationship("Client", backref="sales")
    seller = db.relationship("User", backref="sales")
    cash_session = db.relationship("CashSession", backref="sales")
    items = db.relationship("SaleItem", backref="sale", lazy=True, cascade="all, delete-orphan")
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    @property
    def products(self):
        return self.items


class SaleItem(db.Model):
    __tablename__ = "sale_items"

    id = db.Column(db.Integer, primary_key=True)
    quantity = db.Column(db.Float, nullable=False)
    price = db.Column(MONEY, nullable=False)
    cost_price = db.Column(MONEY, default=Decimal("0.00"))
    discount = db.Column(MONEY, default=Decimal("0.00"))
    price_source = db.Column(db.String(20), nullable=False, default="minorista", server_default="minorista")
    # Immutable snapshot used to explain wholesale savings on receipts without
    # subtracting the already-net wholesale price from the sale a second time.
    wholesale_discount_percent = db.Column(db.Numeric(5, 2), nullable=True)
    wholesale_reference_price = db.Column(MONEY, nullable=True)
    fiscal_iva_treatment_snapshot = db.Column(db.String(20))
    fiscal_iva_rate_id_snapshot = db.Column(db.Integer)
    fiscal_price_includes_iva_snapshot = db.Column(db.Boolean)
    # Physical FK is added after price_lists exists in Alembic upgrade.
    price_list_id = db.Column(db.Integer, index=True)
    sale_id = db.Column(db.Integer, db.ForeignKey("sales.id"), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id"), nullable=False)
    product = db.relationship("Product", backref="sale_items")

    @property
    def total_amount(self):
        unit_price = self.price or Decimal("0.00")
        quantity = Decimal(str(self.quantity or 0))
        discount = self.discount or Decimal("0.00")
        gross = unit_price * quantity
        return max(gross - discount, Decimal("0.00"))


class Quote(db.Model):
    __tablename__ = "quotes"
    __table_args__ = (
        Index("ix_quotes_company_status_date", "company_id", "status", "date"),
        Index("ix_quotes_company_number", "company_id", "number", unique=True),
    )

    id = db.Column(db.Integer, primary_key=True)
    number = db.Column(db.String(40), index=True)
    date = db.Column(db.DateTime, default=utcnow, index=True)
    expires_at = db.Column(db.DateTime, index=True)
    subtotal = db.Column(MONEY, default=Decimal("0.00"))
    discount = db.Column(MONEY, default=Decimal("0.00"))
    surcharge = db.Column(MONEY, default=Decimal("0.00"))
    discount_type = db.Column(db.String(20))
    discount_value = db.Column(MONEY)
    discount_reason = db.Column(db.Text)
    surcharge_type = db.Column(db.String(20))
    surcharge_value = db.Column(MONEY)
    surcharge_reason = db.Column(db.Text)
    tax = db.Column(MONEY, default=Decimal("0.00"))
    total_amount = db.Column(MONEY, default=Decimal("0.00"))
    charges_json = db.Column(db.Text)
    observations = db.Column(db.Text)
    commercial_conditions = db.Column(db.Text)
    status = db.Column(db.String(30), default="BORRADOR", index=True)
    currency = db.Column(db.String(10), default="ARS")
    client_id = db.Column(db.Integer, db.ForeignKey("clients.id"))
    consumer_name = db.Column(db.String(160))
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    seller_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="SET NULL"), index=True)
    converted_sale_id = db.Column(db.Integer, db.ForeignKey("sales.id"), index=True)
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    client = db.relationship("Client", backref="quotes")
    created_by_user = db.relationship("User", foreign_keys=[created_by_user_id], backref="quotes_created")
    seller = db.relationship("User", foreign_keys=[seller_id], backref="quotes_sold")
    converted_sale = db.relationship("Sale", foreign_keys=[converted_sale_id], backref=db.backref("quote_origin", uselist=False))
    items = db.relationship("QuoteItem", backref="quote", lazy=True, cascade="all, delete-orphan")


class QuoteItem(db.Model):
    __tablename__ = "quote_items"

    id = db.Column(db.Integer, primary_key=True)
    quote_id = db.Column(db.Integer, db.ForeignKey("quotes.id"), nullable=False, index=True)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id"))
    description = db.Column(db.String(255), nullable=False)
    quantity = db.Column(db.Float, nullable=False)
    unit_price = db.Column(MONEY, nullable=False)
    discount = db.Column(MONEY, default=Decimal("0.00"))
    subtotal = db.Column(MONEY, default=Decimal("0.00"))
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    price_source = db.Column(db.String(20), nullable=False, default="minorista", server_default="minorista")
    # Immutable snapshot used to display percentage pricing in saved quotes.
    wholesale_discount_percent = db.Column(db.Numeric(5, 2), nullable=True)
    wholesale_reference_price = db.Column(MONEY, nullable=True)
    # Physical FK is added after price_lists exists in Alembic upgrade.
    price_list_id = db.Column(db.Integer, index=True)

    product = db.relationship("Product")

    @property
    def total_amount(self):
        return self.subtotal or Decimal("0.00")


class QuoteItemPickupEvent(db.Model):
    """Auditable physical pickup quantity recorded against one quote line."""
    __tablename__ = "quote_item_pickup_events"
    __table_args__ = (
        db.Index("ix_quote_item_pickup_company_quote", "company_id", "quote_id"),
        db.Index("ix_quote_item_pickup_line", "quote_item_id", "picked_up_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    quote_id = db.Column(db.Integer, db.ForeignKey("quotes.id", ondelete="CASCADE"), nullable=False, index=True)
    quote_item_id = db.Column(db.Integer, db.ForeignKey("quote_items.id", ondelete="CASCADE"), nullable=False, index=True)
    quantity = db.Column(db.Numeric(12, 3), nullable=False)
    picked_up_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    picked_up_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    note = db.Column(db.String(500), nullable=True)

    quote = db.relationship("Quote")
    quote_item = db.relationship("QuoteItem")
    company = db.relationship("Company")
    picked_up_by = db.relationship("User")

    @property
    def picked_up_at_local(self):
        from stockarmobile.helpers.dates import format_local_datetime
        return format_local_datetime(
            self.picked_up_at, getattr(self.company, "timezone", None), "%d/%m/%Y %H:%M"
        )


class QuoteDelivery(db.Model):
    __tablename__ = "quote_deliveries"
    __table_args__ = (
        db.Index("ix_quote_deliveries_quote", "quote_id", unique=True),
        db.Index("ix_quote_deliveries_company", "company_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    quote_id = db.Column(db.Integer, db.ForeignKey("quotes.id", ondelete="CASCADE"), nullable=False, unique=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False, index=True)
    method = db.Column(db.String(20), nullable=False, default="retiro")
    recipient_name = db.Column(db.String(160))
    phone = db.Column(db.String(40))
    address = db.Column(db.Text)
    city = db.Column(db.String(100))
    province = db.Column(db.String(120))
    postal_code = db.Column(db.String(20))
    reference = db.Column(db.String(255))
    notes = db.Column(db.Text)
    shipping_cost = db.Column(MONEY, nullable=False, default=Decimal("0.00"))
    shipping_rate = db.Column(PERCENT, nullable=False, default=Decimal("0.00"))
    shipping_reason = db.Column(db.String(255))
    shipping_status = db.Column(db.String(30), nullable=False, default="confirmed", index=True)
    shipping_source = db.Column(db.String(30), nullable=False, default="fixed")
    shipping_confirmed_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    shipping_confirmed_at = db.Column(db.DateTime, nullable=True)
    shipping_confirmed_by = db.relationship("User", foreign_keys=[shipping_confirmed_by_user_id])
    # Retiro físico: separado del estado comercial/pago para no alterar ventas ni stock.
    pickup_status = db.Column(db.String(24), nullable=False, default="pending", server_default="pending", index=True)
    picked_up_at = db.Column(db.DateTime, nullable=True)
    picked_up_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    picked_up_by = db.relationship("User", foreign_keys=[picked_up_by_user_id])
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    quote = db.relationship("Quote", backref=db.backref("delivery", uselist=False, cascade="all, delete-orphan"))
    company = db.relationship("Company")

    @property
    def picked_up_at_local(self):
        """Present stored UTC pickup time in the owning company's timezone."""
        from stockarmobile.helpers.dates import format_local_datetime

        if not self.picked_up_at:
            return ""
        return format_local_datetime(
            self.picked_up_at,
            getattr(self.company, "timezone", None),
            "%d/%m/%Y %H:%M",
        )


class BusinessDocumentSequence(db.Model):
    __tablename__ = "business_document_sequences"
    __table_args__ = (
        Index("ix_bd_sequences_company_doctype_pos", "company_id", "doc_type", "pos_number", unique=True),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False, index=True)
    doc_type = db.Column(db.String(40), nullable=False, index=True)
    pos_number = db.Column(db.String(5), nullable=False, index=True)
    current_number = db.Column(db.Integer, nullable=False, default=0)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)
    created_at = db.Column(db.DateTime, default=utcnow)


class BusinessDocument(db.Model):
    __tablename__ = "business_documents"
    __table_args__ = (
        Index("ix_bd_company_date", "company_id", "issued_at"),
        Index("ix_bd_company_status", "company_id", "status"),
        Index("ix_bd_company_source", "company_id", "source_type", "source_id"),
        Index("ix_bd_company_number", "company_id", "document_number", unique=True),
        Index("ix_bd_company_doctype_pos_seq", "company_id", "doc_type", "pos_number", "seq_number", unique=True),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="SET NULL"), index=True)
    source_type = db.Column(db.String(20), nullable=False, default="sale")
    source_id = db.Column(db.Integer, nullable=False, index=True)
    doc_type = db.Column(db.String(40), nullable=False, index=True)
    pos_number = db.Column(db.String(5), nullable=False)
    seq_number = db.Column(db.Integer, nullable=False)
    document_number = db.Column(db.String(20), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="emitido", index=True)
    client_name = db.Column(db.String(200))
    client_tax_id = db.Column(db.String(50))
    total_amount = db.Column(MONEY, default=Decimal("0.00"))
    currency = db.Column(db.String(10), default="ARS")
    branch_label = db.Column(db.String(120))
    emitted_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), index=True)
    metadata_json = db.Column(db.Text)
    issued_at = db.Column(db.DateTime, default=utcnow, index=True)
    annulled_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    company = db.relationship("Company", backref="business_documents")
    emitted_by_user = db.relationship("User")


class FiscalConnection(db.Model):
    """Tenant-scoped ARCA connection. The issuer is always the tenant CUIT."""
    __tablename__ = "fiscal_connections"
    __table_args__ = (
        UniqueConstraint("company_id", "mode", "environment", name="uq_fiscal_connection_company_mode_env"),
        UniqueConstraint("id", "company_id", name="uq_fiscal_connection_tenant"),
        Index("ix_fiscal_connections_status", "status"),
        Index(
            "uq_fiscal_connection_selected_company",
            "company_id",
            unique=True,
            sqlite_where=text("is_selected = 1"),
            postgresql_where=text("is_selected IS TRUE"),
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    mode = db.Column(db.String(16), nullable=False)  # own | delegated
    environment = db.Column(db.String(16), nullable=False, default="homologacion")
    issuer_cuit = db.Column(db.String(11), nullable=False)
    operator_cuit = db.Column(db.String(11))
    service_name = db.Column(db.String(40), nullable=False, default="wsfe")
    status = db.Column(db.String(24), nullable=False, default="pending_credentials")
    # A successful read-only WSAA/WSFEv1 preflight is bound to the tested certificate.
    last_successful_test_at = db.Column(db.DateTime)
    last_successful_test_fingerprint = db.Column(db.String(128))
    is_selected = db.Column(db.Boolean, nullable=False, default=False)
    delegation_confirmed_at = db.Column(db.DateTime)
    issuance_lock_key = db.Column(db.String(128))
    issuance_lock_acquired_at = db.Column(db.DateTime)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class FiscalCredential(db.Model):
    """Encrypted X.509 certificate and private key; plaintext is never persisted."""
    __tablename__ = "fiscal_credentials"
    __table_args__ = (
        UniqueConstraint("connection_id", name="uq_fiscal_credentials_connection"),
        ForeignKeyConstraint(["connection_id", "company_id"], ["fiscal_connections.id", "fiscal_connections.company_id"], name="fk_fiscal_credential_tenant", ondelete="CASCADE"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    connection_id = db.Column(db.Integer, db.ForeignKey("fiscal_connections.id", ondelete="CASCADE"), nullable=False, index=True)
    encrypted_certificate = db.Column(db.LargeBinary, nullable=False)
    encrypted_private_key = db.Column(db.LargeBinary, nullable=False)
    key_version = db.Column(db.String(40), nullable=False)
    certificate_fingerprint = db.Column(db.String(128), nullable=False)
    certificate_subject = db.Column(db.String(500), nullable=False)
    certificate_cuit = db.Column(db.String(11), nullable=False)
    certificate_serial = db.Column(db.String(100))
    certificate_not_before = db.Column(db.DateTime, nullable=False)
    certificate_not_after = db.Column(db.DateTime, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class FiscalAuthTicket(db.Model):
    """Encrypted short-lived WSAA ticket cache per tenant, environment and service."""
    __tablename__ = "fiscal_auth_tickets"
    __table_args__ = (
        UniqueConstraint("connection_id", "environment", "service_name", name="uq_fiscal_ticket_scope"),
        ForeignKeyConstraint(["connection_id", "company_id"], ["fiscal_connections.id", "fiscal_connections.company_id"], name="fk_fiscal_ticket_tenant", ondelete="CASCADE"),
        Index("ix_fiscal_auth_tickets_expiry", "expires_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    connection_id = db.Column(db.Integer, db.ForeignKey("fiscal_connections.id", ondelete="CASCADE"), nullable=False, index=True)
    environment = db.Column(db.String(16), nullable=False)
    service_name = db.Column(db.String(40), nullable=False)
    encrypted_token = db.Column(db.LargeBinary, nullable=False)
    encrypted_sign = db.Column(db.LargeBinary, nullable=False)
    key_version = db.Column(db.String(40), nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    # Prevent returning a WSAA ticket minted with a previous certificate.
    certificate_fingerprint = db.Column(db.String(128))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class FiscalPointOfSale(db.Model):
    """ARCA point-of-sale assignment, optionally mapped to one local branch."""
    __tablename__ = "fiscal_points_of_sale"
    __table_args__ = (
        UniqueConstraint("connection_id", "pos_number", name="uq_fiscal_pos_connection_number"),
        UniqueConstraint("connection_id", "branch_id", name="uq_fiscal_pos_connection_branch"),
        ForeignKeyConstraint(["connection_id", "company_id"], ["fiscal_connections.id", "fiscal_connections.company_id"], name="fk_fiscal_pos_tenant", ondelete="CASCADE"),
        ForeignKeyConstraint(["branch_id", "company_id"], ["branches.id", "branches.company_id"], name="fk_fiscal_pos_branch_tenant"),
        Index("ix_fiscal_pos_company_active", "company_id", "active"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    connection_id = db.Column(db.Integer, db.ForeignKey("fiscal_connections.id", ondelete="CASCADE"), nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="SET NULL"), index=True)
    pos_number = db.Column(db.Integer, nullable=False)
    description = db.Column(db.String(120))
    active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class FiscalExportPointOfSale(db.Model):
    """Dedicated ARCA WSFEXv1 export point; never reused as a domestic WSFEv1 POS."""
    __tablename__ = "fiscal_export_points_of_sale"
    __table_args__ = (
        UniqueConstraint("connection_id", "pos_number", name="uq_fiscal_export_pos_connection_number"),
        UniqueConstraint("connection_id", "branch_id", name="uq_fiscal_export_pos_connection_branch"),
        ForeignKeyConstraint(["connection_id", "company_id"], ["fiscal_connections.id", "fiscal_connections.company_id"], name="fk_fiscal_export_pos_tenant", ondelete="CASCADE"),
        ForeignKeyConstraint(["branch_id", "company_id"], ["branches.id", "branches.company_id"], name="fk_fiscal_export_pos_branch_tenant"),
        Index("ix_fiscal_export_pos_company_active", "company_id", "active"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    connection_id = db.Column(db.Integer, db.ForeignKey("fiscal_connections.id", ondelete="CASCADE"), nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="SET NULL"), index=True)
    pos_number = db.Column(db.Integer, nullable=False)
    description = db.Column(db.String(120))
    active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class FiscalDocument(db.Model):
    """ARCA-authorized or pending fiscal document, separate from internal documents."""
    __tablename__ = "fiscal_documents"
    __table_args__ = (
        UniqueConstraint("company_id", "idempotency_key", name="uq_fiscal_document_idempotency"),
        UniqueConstraint("id", "connection_id", "company_id", name="uq_fiscal_document_tenant"),
        ForeignKeyConstraint(["connection_id", "company_id"], ["fiscal_connections.id", "fiscal_connections.company_id"], name="fk_fiscal_document_tenant", ondelete="RESTRICT"),
        ForeignKeyConstraint(["branch_id", "company_id"], ["branches.id", "branches.company_id"], name="fk_fiscal_document_branch_tenant"),
        Index(
            "uq_fiscal_document_active_number", "issuer_cuit", "environment",
            "cbte_tipo", "pos_number", "cbte_number", unique=True,
            sqlite_where=text("status <> 'rejected'"),
            postgresql_where=text("status <> 'rejected'"),
        ),
        Index("ix_fiscal_documents_company_date", "company_id", "issued_at"),
        Index("ix_fiscal_documents_company_status", "company_id", "status"),
        Index("ix_fiscal_documents_source", "company_id", "source_type", "source_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    connection_id = db.Column(db.Integer, db.ForeignKey("fiscal_connections.id", ondelete="RESTRICT"), nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="SET NULL"), index=True)
    source_type = db.Column(db.String(24), nullable=False, default="sale")
    source_id = db.Column(db.Integer, nullable=False)
    idempotency_key = db.Column(db.String(128), nullable=False)
    issuer_cuit = db.Column(db.String(11), nullable=False)
    environment = db.Column(db.String(16), nullable=False)
    cbte_tipo = db.Column(db.Integer, nullable=False)
    pos_number = db.Column(db.Integer, nullable=False)
    cbte_number = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(16), nullable=False, default="pending")
    receiver_doc_type = db.Column(db.Integer)
    receiver_doc_number = db.Column(db.String(20))
    currency_code = db.Column(db.String(3), nullable=False, default="PES")
    exchange_rate = db.Column(db.Numeric(18, 6), nullable=False, default=1)
    total_amount = db.Column(db.Numeric(18, 2), nullable=False)
    cae = db.Column(db.String(20))
    cae_due_date = db.Column(db.Date)
    result_code = db.Column(db.String(8))
    observations_json = db.Column(db.Text)
    request_payload_json = db.Column(db.Text)
    request_fingerprint = db.Column(db.String(64), nullable=False)
    response_summary_json = db.Column(db.Text)
    issued_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    authorized_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class FiscalDocumentEvent(db.Model):
    """Append-only, tenant-scoped fiscal lifecycle event with secrets redacted."""
    __tablename__ = "fiscal_document_events"
    __table_args__ = (
        Index("ix_fiscal_document_events_tenant_date", "company_id", "created_at"),
        ForeignKeyConstraint(["connection_id", "company_id"], ["fiscal_connections.id", "fiscal_connections.company_id"], name="fk_fiscal_event_tenant", ondelete="CASCADE"),
        ForeignKeyConstraint(["fiscal_document_id", "connection_id", "company_id"], ["fiscal_documents.id", "fiscal_documents.connection_id", "fiscal_documents.company_id"], name="fk_fiscal_event_document_tenant", ondelete="CASCADE"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    connection_id = db.Column(db.Integer, db.ForeignKey("fiscal_connections.id", ondelete="CASCADE"), nullable=False, index=True)
    fiscal_document_id = db.Column(db.Integer, db.ForeignKey("fiscal_documents.id", ondelete="CASCADE"), index=True)
    event_type = db.Column(db.String(40), nullable=False)
    summary = db.Column(db.String(500), nullable=False)
    details_json = db.Column(db.Text)
    request_id = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class Company(db.Model):
    __tablename__ = "companies"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False, default="StockArmobile")
    legal_name = db.Column(db.String(160))
    address = db.Column(db.String(255))
    province = db.Column(db.String(120))
    city = db.Column(db.String(120))
    postal_code = db.Column(db.String(20))
    phone = db.Column(db.String(40))
    whatsapp = db.Column(db.String(40))
    contact_email = db.Column(db.String(160), index=True)
    website = db.Column(db.String(255))
    tax_id = db.Column(db.String(50))
    social_facebook = db.Column(db.String(255))
    social_instagram = db.Column(db.String(255))
    social_tiktok = db.Column(db.String(255))
    social_youtube = db.Column(db.String(255))
    social_linkedin = db.Column(db.String(255))
    payment_alias = db.Column(db.String(120))
    payment_cbu = db.Column(db.String(40))
    payment_cvu = db.Column(db.String(40))
    payment_qr_text = db.Column(db.String(255))
    payment_qr_url = db.Column(db.String(255))
    logo = db.Column(db.String(255))
    logo_data = db.Column(db.LargeBinary)
    logo_mime_type = db.Column(db.String(100))
    logo_public_token = db.Column(db.String(64), unique=True, index=True)
    language = db.Column(db.String(20), default="es", nullable=False)
    timezone = db.Column(db.String(80), default="America/Argentina/Buenos_Aires", nullable=False)
    currency = db.Column(db.String(10), default="ARS", nullable=False)
    date_format = db.Column(db.String(20), default="%Y-%m-%d", nullable=False)
    numbering_format = db.Column(db.String(20), default="es_AR", nullable=False)
    printer_settings_json = db.Column(db.Text)
    preferences_json = db.Column(db.Text)
    schedules_json = db.Column(db.Text)
    business_pin_hash = db.Column(db.String(255))
    business_pin_failed_attempts = db.Column(db.Integer, default=0, nullable=False)
    business_pin_blocked_until = db.Column(db.DateTime)
    business_pin_updated_at = db.Column(db.DateTime)
    active = db.Column(db.Boolean, default=True, nullable=False)
    fiscal_production_enabled = db.Column(db.Boolean, default=False, nullable=False)
    fiscal_production_enabled_at = db.Column(db.DateTime)
    fiscal_production_enabled_by_user_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "users.id",
            ondelete="SET NULL",
            name="fk_companies_fiscal_production_enabled_by_user",
            use_alter=True,
        ),
    )
    fiscal_production_reason = db.Column(db.Text)
    fiscal_production_updated_at = db.Column(db.DateTime)
    trial_ends_at = db.Column(db.DateTime)
    license_key = db.Column(db.String(120), index=True)
    created_at = db.Column(db.DateTime, default=utcnow)


class FiscalProductionAuthorization(db.Model):
    """Append-only history of SuperAdmin production-fiscal enablement changes."""
    __tablename__ = "fiscal_production_authorizations"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    enabled = db.Column(db.Boolean, nullable=False)
    previous_status = db.Column(db.Boolean, nullable=False)
    authorized_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    reason = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)


class FiscalDemoDocument(db.Model):
    """Internal illustrative document kept completely separate from ARCA fiscal records."""
    __tablename__ = "fiscal_demo_documents"
    __table_args__ = (
        UniqueConstraint("company_id", "request_key", name="uq_fiscal_demo_company_request"),
        CheckConstraint(
            "document_type IN ('factura_a', 'factura_b', 'factura_c', 'presupuesto')",
            name="ck_fiscal_demo_document_type",
        ),
        CheckConstraint(
            "status = 'simulated'",
            name="ck_fiscal_demo_document_status",
        ),
        CheckConstraint(
            "net_amount >= 0 AND vat_amount >= 0 AND total_amount >= 0",
            name="ck_fiscal_demo_document_nonnegative_amounts",
        ),
        Index("ix_fiscal_demo_documents_company_created", "company_id", "created_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(
        db.Integer,
        db.ForeignKey("companies.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    created_by_user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="SET NULL"),
        index=True,
    )
    request_key = db.Column(db.String(36), nullable=False)
    issuer_name_snapshot = db.Column(db.String(160), nullable=False)
    document_type = db.Column(db.String(24), nullable=False)
    receiver_name = db.Column(db.String(160), nullable=False)
    concept = db.Column(db.String(20), nullable=False, default="productos")
    items_json = db.Column(db.Text, nullable=False)
    currency_code = db.Column(db.String(3), nullable=False, default="ARS")
    net_amount = db.Column(MONEY, nullable=False)
    vat_amount = db.Column(MONEY, nullable=False)
    total_amount = db.Column(MONEY, nullable=False)
    status = db.Column(db.String(20), nullable=False, default="simulated")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    company = db.relationship("Company")
    created_by_user = db.relationship("User")


class Branch(db.Model):
    __tablename__ = "branches"
    __table_args__ = (UniqueConstraint("company_id", "code", name="uq_branches_company_code"), UniqueConstraint("id", "company_id", name="uq_branch_tenant"), Index("ix_branches_company_active", "company_id", "active"))
    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    code = db.Column(db.String(40), nullable=False)
    address = db.Column(db.String(255))
    city = db.Column(db.String(120))
    province = db.Column(db.String(120))
    phone = db.Column(db.String(40))
    whatsapp = db.Column(db.String(40))
    # Branch-owned Vendor IA settings/channel credentials are stored separately
    # from Company.preferences_json so each licensed branch can operate alone.
    vendor_ai_json = db.Column(db.Text)
    # Per-branch receipt identity and printer overrides. Empty values inherit company defaults.
    receipt_settings_json = db.Column(db.Text)
    active = db.Column(db.Boolean, default=True, nullable=False)
    is_default = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)
    company = db.relationship("Company", backref="branches")


class BranchVendorLicense(db.Model):
    """Independent Vendedor IA contract for one additional physical branch."""
    __tablename__ = "branch_vendor_licenses"
    __table_args__ = (
        UniqueConstraint("branch_id", name="uq_branch_vendor_licenses_branch"),
        Index("ix_branch_vendor_licenses_company_status", "company_id", "status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="CASCADE"), nullable=False, index=True)
    status = db.Column(db.String(20), nullable=False, default="not_contracted")
    payment_mode = db.Column(db.String(20))
    amount = db.Column(MONEY, nullable=False, default=Decimal("0.00"))
    currency = db.Column(db.String(10), nullable=False, default="ARS")
    starts_at = db.Column(db.DateTime)
    ends_at = db.Column(db.DateTime)
    preapproval_id = db.Column(db.String(120), unique=True, index=True)
    external_reference = db.Column(db.String(255), unique=True, index=True)
    auto_renew = db.Column(db.Boolean, nullable=False, default=False)
    cancel_at_period_end = db.Column(db.Boolean, nullable=False, default=False)
    last_payment_id = db.Column(db.String(120), index=True)
    last_payment_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    company = db.relationship("Company")
    branch = db.relationship("Branch")


class SaaSSetting(db.Model):
    """SuperAdmin-managed global commercial settings."""
    __tablename__ = "saas_settings"

    key = db.Column(db.String(120), primary_key=True)
    value = db.Column(db.Text, nullable=False, default="")
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)
    updated_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    updated_by = db.relationship("User")


class UserBranchAccess(db.Model):
    __tablename__ = "user_branch_access"
    __table_args__ = (UniqueConstraint("user_id", "branch_id", name="uq_user_branch_access"), Index("ix_user_branch_access_company_user", "company_id", "user_id"))
    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    user = db.relationship("User")
    branch = db.relationship("Branch")


class BranchStock(db.Model):
    __tablename__ = "branch_stock"
    __table_args__ = (UniqueConstraint("branch_id", "product_id", name="uq_branch_stock_branch_product"), Index("ix_branch_stock_company_branch", "company_id", "branch_id"))
    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    stock = db.Column(db.Numeric(18, 3), nullable=False, default=0)
    min_stock = db.Column(db.Numeric(18, 3), nullable=False, default=0)
    reserved_stock = db.Column(db.Numeric(18, 3), nullable=False, default=0)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)
    branch = db.relationship("Branch")
    product = db.relationship("Product")


class BranchStockMovement(db.Model):
    __tablename__ = "branch_stock_movements"
    __table_args__ = (Index("ix_branch_stock_movements_company_branch_date", "company_id", "branch_id", "created_at"),)
    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    movement_type = db.Column(db.String(30), nullable=False)
    quantity_delta = db.Column(db.Numeric(18, 3), nullable=False)
    stock_after = db.Column(db.Numeric(18, 3), nullable=False)
    source_type = db.Column(db.String(40))
    source_id = db.Column(db.Integer)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    note = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    branch = db.relationship("Branch")
    product = db.relationship("Product")


class BranchStockTransferBatch(db.Model):
    """Idempotency envelope for one atomic, multi-product branch transfer."""
    __tablename__ = "branch_stock_transfer_batches"
    __table_args__ = (
        UniqueConstraint("company_id", "idempotency_key", name="uq_branch_transfer_batch_company_key"),
        Index("ix_branch_transfer_batches_company_created", "company_id", "created_at"),
    )
    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    source_branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="RESTRICT"), nullable=False)
    target_branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="RESTRICT"), nullable=False)
    idempotency_key = db.Column(db.String(120), nullable=False)
    payload_hash = db.Column(db.String(64), nullable=False)
    note = db.Column(db.Text)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class BranchStockTransfer(db.Model):
    __tablename__ = "branch_stock_transfers"
    __table_args__ = (
        Index("ix_branch_stock_transfers_company_created", "company_id", "created_at"),
        Index("ix_branch_stock_transfers_batch", "batch_id"),
    )
    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    source_branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="RESTRICT"), nullable=False, index=True)
    target_branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="RESTRICT"), nullable=False, index=True)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id", ondelete="RESTRICT"), nullable=False, index=True)
    quantity = db.Column(db.Numeric(18, 3), nullable=False)
    note = db.Column(db.Text)
    batch_id = db.Column(db.Integer, db.ForeignKey("branch_stock_transfer_batches.id", ondelete="CASCADE"), nullable=True)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    batch = db.relationship("BranchStockTransferBatch", backref=db.backref("transfers", lazy="selectin"))
    source_branch = db.relationship("Branch", foreign_keys=[source_branch_id])
    target_branch = db.relationship("Branch", foreign_keys=[target_branch_id])
    product = db.relationship("Product")


class MercadoPagoConnection(db.Model):
    __tablename__ = "mercadopago_connections"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False, unique=True, index=True)
    mp_user_id = db.Column(db.String(80), index=True)
    account_name = db.Column(db.String(160))
    account_email = db.Column(db.String(160), index=True)
    country = db.Column(db.String(80))
    status = db.Column(db.String(20), nullable=False, default="disconnected", index=True)
    connected_at = db.Column(db.DateTime)
    last_synced_at = db.Column(db.DateTime)
    token_expires_at = db.Column(db.DateTime, index=True)
    access_token_encrypted = db.Column(db.Text)
    refresh_token_encrypted = db.Column(db.Text)
    scope = db.Column(db.String(255))
    metadata_json = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    company = db.relationship("Company", backref=db.backref("mercadopago_connection", uselist=False, cascade="all, delete-orphan"))


class Plan(db.Model):
    __tablename__ = "plans"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(40), unique=True, index=True)
    name = db.Column(db.String(100), nullable=False)
    price = db.Column(MONEY, default=Decimal("0.00"))
    currency = db.Column(db.String(10), default="ARS")
    duration_days = db.Column(db.Integer, default=30)
    max_users = db.Column(db.Integer, default=1)
    max_products = db.Column(db.Integer, default=1000)
    max_clients = db.Column(db.Integer, default=1000)
    max_branches = db.Column(db.Integer, default=1, nullable=False)
    features_json = db.Column(db.Text)
    state = db.Column(db.String(20), default="active", index=True)
    active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)


class Subscription(db.Model):
    __tablename__ = "subscriptions"
    __table_args__ = (
        Index("ix_subscriptions_company_status", "company_id", "status"),
        Index(
            "uq_subscriptions_single_active_company",
            "company_id",
            unique=True,
            sqlite_where=text("status = 'active'"),
            postgresql_where=text("status = 'active'"),
        ),
        CheckConstraint(
            "status IN ('draft','pending','pending_payment','pending_confirmation','trial','trial_expired','active','scheduled','expired','cancelled','suspended')",
            name="ck_subscriptions_status",
        ),
        CheckConstraint(
            "(ends_at IS NULL OR starts_at IS NULL OR ends_at >= starts_at)",
            name="ck_subscriptions_dates_order",
        ),
        CheckConstraint(
            "(next_billing_date IS NULL OR start_date IS NULL OR next_billing_date >= start_date)",
            name="ck_subscriptions_next_billing_order",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False)
    plan_id = db.Column(db.Integer, db.ForeignKey("plans.id"))
    status = db.Column(db.String(30), default="trial", index=True)
    starts_at = db.Column(db.DateTime, default=utcnow)
    ends_at = db.Column(db.DateTime)
    trial_end = db.Column(db.DateTime)
    start_date = db.Column(db.DateTime, default=utcnow)
    next_billing_date = db.Column(db.DateTime, index=True)
    last_payment_date = db.Column(db.DateTime)
    cancel_at_period_end = db.Column(db.Boolean, default=False, nullable=False)
    renewal_enabled = db.Column(db.Boolean, default=True, nullable=False)
    mercadopago_subscription_id = db.Column(db.String(120), index=True)
    auto_renew = db.Column(db.Boolean, default=True, nullable=False)
    external_reference = db.Column(db.String(120), index=True)
    metadata_json = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)
    company = db.relationship("Company", backref="subscriptions")
    plan = db.relationship("Plan")


class Invoice(db.Model):
    __tablename__ = "invoices"
    __table_args__ = (
        Index("ix_invoices_company_status", "company_id", "status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False)
    subscription_id = db.Column(db.Integer, db.ForeignKey("subscriptions.id"))
    status = db.Column(db.String(30), default="draft", index=True)
    amount = db.Column(MONEY, default=Decimal("0.00"))
    vat_amount = db.Column(MONEY, default=Decimal("0.00"))
    currency = db.Column(db.String(10), default="USD")
    due_at = db.Column(db.DateTime)
    issued_at = db.Column(db.DateTime, default=utcnow)
    paid_at = db.Column(db.DateTime)
    invoice_number = db.Column(db.String(80), unique=True, index=True)
    detail = db.Column(db.Text)
    line_items_json = db.Column(db.Text)
    provider = db.Column(db.String(40), default="manual")
    reference = db.Column(db.String(120))
    note = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)
    company = db.relationship("Company", backref="invoices")
    subscription = db.relationship("Subscription", backref="invoices")


class Payment(db.Model):
    __tablename__ = "payments"
    __table_args__ = (
        Index("ix_payments_company_status", "company_id", "status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    payment_id = db.Column(db.String(120), unique=True, index=True)
    preference_id = db.Column(db.String(120), index=True)
    external_reference = db.Column(db.String(255), index=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False)
    subscription_id = db.Column(db.Integer, db.ForeignKey("subscriptions.id"))
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    invoice_id = db.Column(db.Integer, db.ForeignKey("invoices.id"))
    amount = db.Column(MONEY, default=Decimal("0.00"))
    currency = db.Column(db.String(10), default="USD")
    status = db.Column(db.String(30), default="pending", index=True)
    payment_method = db.Column(db.String(80))
    provider = db.Column(db.String(40), default="manual")
    reference = db.Column(db.String(120))
    paid_at = db.Column(db.DateTime)
    payload_json = db.Column(db.Text)
    next_billing_date = db.Column(db.DateTime)
    last_payment_date = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)
    company = db.relationship("Company", backref="payments")
    subscription = db.relationship("Subscription", backref="payments")
    user = db.relationship("User")
    invoice = db.relationship("Invoice", backref="payments")


class PaymentHistory(db.Model):
    __tablename__ = "payment_history"
    __table_args__ = (
        Index("ix_payment_history_company_event", "company_id", "event"),
    )

    id = db.Column(db.Integer, primary_key=True)
    payment_id = db.Column(db.Integer, db.ForeignKey("payments.id"))
    subscription_id = db.Column(db.Integer, db.ForeignKey("subscriptions.id"))
    invoice_id = db.Column(db.Integer, db.ForeignKey("invoices.id"))
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False)
    event = db.Column(db.String(80), nullable=False)
    detail = db.Column(db.Text)
    source = db.Column(db.String(40), default="system")
    event_id = db.Column(db.String(120), index=True)
    payload_json = db.Column(db.Text)
    status = db.Column(db.String(30), index=True)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)
    payment = db.relationship("Payment", backref="history")
    subscription = db.relationship("Subscription")
    invoice = db.relationship("Invoice")
    company = db.relationship("Company", backref="payment_history")


class SubscriptionCommandExecution(db.Model):
    __tablename__ = "subscription_command_executions"
    __table_args__ = (
        Index("ix_subscription_command_company_created", "company_id", "created_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    command_name = db.Column(db.String(80), nullable=False, index=True)
    command_key = db.Column(db.String(180), nullable=False, unique=True, index=True)
    command_status = db.Column(db.String(30), nullable=False, default="completed", index=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False)
    subscription_id = db.Column(db.Integer, db.ForeignKey("subscriptions.id"))
    actor_user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    origin = db.Column(db.String(40), default="system", index=True)
    ip_address = db.Column(db.String(120))
    payload_json = db.Column(db.Text)
    result_json = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)

    company = db.relationship("Company")
    subscription = db.relationship("Subscription")
    actor_user = db.relationship("User")


class WebhookEvent(db.Model):
    __tablename__ = "webhook_events"

    id = db.Column(db.Integer, primary_key=True)
    provider = db.Column(db.String(40), nullable=False, default="mercadopago")
    event_key = db.Column(db.String(180), nullable=False, unique=True, index=True)
    event_type = db.Column(db.String(80), nullable=False)
    status = db.Column(db.String(30), default="processed", index=True)
    payload_json = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)


class Supplier(db.Model):
    __tablename__ = "suppliers"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False, index=True)
    email = db.Column(db.String(120))
    phone = db.Column(db.String(30))
    whatsapp = db.Column(db.String(30))
    address = db.Column(db.Text)
    notes = db.Column(db.Text)
    active = db.Column(db.Boolean, default=True, nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)


class PurchaseOrder(db.Model):
    __tablename__ = "purchase_orders"
    __table_args__ = (
        # Idempotencia real a nivel de BD: como maximo una compra aplicada por factura de IA por tenant.
        Index("ix_purchase_orders_company_document_hash", "company_id", "source_document_hash", unique=True),
    )

    id = db.Column(db.Integer, primary_key=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey("suppliers.id"))
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="SET NULL"), index=True)
    date = db.Column(db.DateTime, default=utcnow, index=True)
    status = db.Column(db.String(30), default="recibida", index=True)
    subtotal = db.Column(MONEY, default=Decimal("0.00"))
    total_amount = db.Column(MONEY, default=Decimal("0.00"))
    note = db.Column(db.Text)
    source_document_hash = db.Column(db.String(64), nullable=True)
    supplier = db.relationship("Supplier", backref="purchase_orders")
    items = db.relationship("PurchaseItem", backref="purchase_order", cascade="all, delete-orphan")


class PurchaseItem(db.Model):
    __tablename__ = "purchase_items"

    id = db.Column(db.Integer, primary_key=True)
    purchase_order_id = db.Column(db.Integer, db.ForeignKey("purchase_orders.id"), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id"), nullable=False)
    quantity = db.Column(db.Float, nullable=False)
    unit_cost = db.Column(MONEY, nullable=False)
    product = db.relationship("Product")

    @property
    def total_amount(self):
        return (self.quantity or 0) * (self.unit_cost or 0)


class CashSession(db.Model):
    __tablename__ = "cash_sessions"
    __table_args__ = (
        Index(
            "uq_cash_sessions_open_register",
            "cash_register_id",
            unique=True,
            postgresql_where=text("status = 'abierta' AND cash_register_id IS NOT NULL"),
            sqlite_where=text("status = 'abierta' AND cash_register_id IS NOT NULL"),
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"))
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="SET NULL"), index=True)
    cash_register_id = db.Column(db.Integer, db.ForeignKey("cash_registers.id", ondelete="SET NULL"), index=True)
    opened_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    opened_at = db.Column(db.DateTime, default=utcnow, index=True)
    closed_at = db.Column(db.DateTime)
    opening_amount = db.Column(MONEY, default=Decimal("0.00"))
    closing_amount = db.Column(MONEY)
    expected_amount = db.Column(MONEY, default=Decimal("0.00"))
    counted_amount = db.Column(MONEY)
    difference_amount = db.Column(MONEY)
    closing_note = db.Column(db.Text)
    status = db.Column(db.String(20), default="abierta", index=True)
    note = db.Column(db.Text)
    reopened_at = db.Column(db.DateTime)
    reopened_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    voided_at = db.Column(db.DateTime)
    voided_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    void_reason = db.Column(db.Text)
    user = db.relationship("User", foreign_keys=[user_id])
    movements = db.relationship("CashMovement", backref="session", cascade="all, delete-orphan")
    register = db.relationship("CashRegister", backref="sessions")
    events = db.relationship("CashSessionEvent", backref="cash_session", order_by="CashSessionEvent.created_at.asc()")
    company = db.relationship("Company", backref="cash_sessions")
    opened_by = db.relationship("User", foreign_keys=[opened_by_user_id], backref="opened_cash_sessions")
    reopened_by = db.relationship("User", foreign_keys=[reopened_by_user_id], backref="reopened_cash_sessions")
    voided_by = db.relationship("User", foreign_keys=[voided_by_user_id], backref="voided_cash_sessions")


class CashMovement(db.Model):
    __tablename__ = "cash_movements"
    __table_args__ = (UniqueConstraint("cash_transfer_id", "movement_type", name="uq_cash_movements_transfer_type"),)

    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(db.Integer, db.ForeignKey("cash_sessions.id"))
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"))
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="SET NULL"), index=True)
    sale_id = db.Column(db.Integer, db.ForeignKey("sales.id"), index=True)
    cash_transfer_id = db.Column(db.Integer, db.ForeignKey("cash_transfers.id", ondelete="SET NULL"), index=True)
    movement_type = db.Column(db.String(20), nullable=False)
    category = db.Column(db.String(80))
    amount = db.Column(MONEY, nullable=False)
    description = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)
    user = db.relationship("User")


# Semantic aliases for the cash module.
Caja = CashSession
CajaMovimiento = CashMovement


class Expense(db.Model):
    __tablename__ = "expenses"

    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.DateTime, default=utcnow, index=True)
    category = db.Column(db.String(80), nullable=False)
    description = db.Column(db.String(240), nullable=False)
    amount = db.Column(MONEY, nullable=False)
    payment_method = db.Column(db.String(50))
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"))
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="SET NULL"), index=True)
    cash_session_id = db.Column(db.Integer, db.ForeignKey("cash_sessions.id", ondelete="SET NULL"), index=True)
    user = db.relationship("User")
    cash_session = db.relationship("CashSession")


class CashRegister(db.Model):
    __tablename__ = "cash_registers"
    __table_args__ = (
        UniqueConstraint("company_id", "branch_id", "code", name="uq_cash_register_company_branch_code"),
        Index("ix_cash_registers_company_branch_active", "company_id", "branch_id", "active"),
        Index(
            "uq_cash_registers_default_branch",
            "branch_id",
            unique=True,
            postgresql_where=text("is_default = TRUE AND active = TRUE"),
            sqlite_where=text("is_default = 1 AND active = 1"),
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="RESTRICT"), nullable=False, index=True)
    name = db.Column(db.String(100), nullable=False)
    code = db.Column(db.String(40), nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False, index=True)
    is_default = db.Column(db.Boolean, default=False, nullable=False)
    assigned_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)
    company = db.relationship("Company")
    branch = db.relationship("Branch")
    assigned_user = db.relationship("User", foreign_keys=[assigned_user_id])
    created_by = db.relationship("User", foreign_keys=[created_by_user_id])


class CashSessionEvent(db.Model):
    __tablename__ = "cash_session_events"
    __table_args__ = (Index("ix_cash_session_events_session_created", "cash_session_id", "created_at"),)

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="SET NULL"), index=True)
    cash_session_id = db.Column(db.Integer, db.ForeignKey("cash_sessions.id", ondelete="CASCADE"), nullable=False, index=True)
    event_type = db.Column(db.String(30), nullable=False, index=True)
    actor_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    opening_amount = db.Column(MONEY)
    expected_amount = db.Column(MONEY)
    counted_amount = db.Column(MONEY)
    difference_amount = db.Column(MONEY)
    note = db.Column(db.Text)
    payload_json = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
    actor = db.relationship("User")


class CashTransfer(db.Model):
    __tablename__ = "cash_transfers"
    __table_args__ = (
        UniqueConstraint("company_id", "idempotency_key", name="uq_cash_transfers_company_idempotency"),
        Index("ix_cash_transfers_company_status_created", "company_id", "status", "created_at"),
        Index("ix_cash_transfers_source_branch", "source_branch_id", "status"),
        Index("ix_cash_transfers_target_branch", "target_branch_id", "status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    source_branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="RESTRICT"), nullable=False)
    target_branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="RESTRICT"), nullable=False)
    source_register_id = db.Column(db.Integer, db.ForeignKey("cash_registers.id", ondelete="RESTRICT"), nullable=False)
    target_register_id = db.Column(db.Integer, db.ForeignKey("cash_registers.id", ondelete="RESTRICT"), nullable=False)
    source_session_id = db.Column(db.Integer, db.ForeignKey("cash_sessions.id", ondelete="RESTRICT"), nullable=True)
    amount = db.Column(MONEY, nullable=False)
    currency = db.Column(db.String(10), nullable=False, default="ARS")
    status = db.Column(db.String(20), nullable=False, default="pendiente", index=True)
    idempotency_key = db.Column(db.String(100), nullable=False)
    description = db.Column(db.String(255))
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    dispatched_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    received_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    rejected_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
    dispatched_at = db.Column(db.DateTime)
    received_at = db.Column(db.DateTime)
    rejected_at = db.Column(db.DateTime)
    source_branch = db.relationship("Branch", foreign_keys=[source_branch_id])
    target_branch = db.relationship("Branch", foreign_keys=[target_branch_id])
    source_register = db.relationship("CashRegister", foreign_keys=[source_register_id])
    target_register = db.relationship("CashRegister", foreign_keys=[target_register_id])
    source_session = db.relationship("CashSession", foreign_keys=[source_session_id])
    created_by = db.relationship("User", foreign_keys=[created_by_user_id])
    dispatched_by = db.relationship("User", foreign_keys=[dispatched_by_user_id])
    received_by = db.relationship("User", foreign_keys=[received_by_user_id])
    rejected_by = db.relationship("User", foreign_keys=[rejected_by_user_id])


class FinancialAccount(db.Model):
    __tablename__ = "financial_accounts"
    __table_args__ = (
        UniqueConstraint("company_id", "branch_id", "code", name="uq_financial_accounts_company_branch_code"),
        Index("ix_financial_accounts_company_branch_active", "company_id", "branch_id", "active"),
        Index(
            "uq_financial_accounts_company_central_code",
            "company_id",
            "code",
            unique=True,
            postgresql_where=text("branch_id IS NULL"),
            sqlite_where=text("branch_id IS NULL"),
        ),
        Index(
            "uq_financial_accounts_payment_mapping_branch",
            "company_id",
            "branch_id",
            "payment_method_key",
            unique=True,
            postgresql_where=text("payment_method_key IS NOT NULL AND branch_id IS NOT NULL"),
            sqlite_where=text("payment_method_key IS NOT NULL AND branch_id IS NOT NULL"),
        ),
        Index(
            "uq_financial_accounts_payment_mapping_central",
            "company_id",
            "payment_method_key",
            unique=True,
            postgresql_where=text("payment_method_key IS NOT NULL AND branch_id IS NULL"),
            sqlite_where=text("payment_method_key IS NOT NULL AND branch_id IS NULL"),
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="SET NULL"), index=True)
    name = db.Column(db.String(120), nullable=False)
    code = db.Column(db.String(40), nullable=False)
    account_type = db.Column(db.String(30), nullable=False, default="banco")
    payment_method_key = db.Column(db.String(30), index=True)
    provider = db.Column(db.String(80))
    currency = db.Column(db.String(10), nullable=False, default="ARS")
    opening_balance = db.Column(MONEY, nullable=False, default=Decimal("0.00"))
    alias = db.Column(db.String(120))
    account_reference = db.Column(db.String(120))
    active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)
    company = db.relationship("Company")
    branch = db.relationship("Branch")
    created_by = db.relationship("User")
    movements = db.relationship("FinancialAccountMovement", backref="account", order_by="FinancialAccountMovement.created_at.asc()", cascade="all, delete-orphan")


class FinancialAccountMovement(db.Model):
    __tablename__ = "financial_account_movements"
    __table_args__ = (
        UniqueConstraint("company_id", "idempotency_key", name="uq_financial_account_movements_company_idempotency"),
        Index("ix_financial_account_movements_account_created", "account_id", "created_at"),
        Index("ix_financial_account_movements_company_branch_created", "company_id", "branch_id", "created_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id", ondelete="SET NULL"), index=True)
    account_id = db.Column(db.Integer, db.ForeignKey("financial_accounts.id", ondelete="CASCADE"), nullable=False, index=True)
    movement_type = db.Column(db.String(20), nullable=False)
    amount = db.Column(MONEY, nullable=False)
    description = db.Column(db.String(255))
    reference = db.Column(db.String(120))
    source_type = db.Column(db.String(40))
    source_id = db.Column(db.Integer)
    idempotency_key = db.Column(db.String(100))
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
    created_by = db.relationship("User")


class ProductPriceHistory(db.Model):
    __tablename__ = "product_price_history"

    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id"), nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"))
    old_price = db.Column(MONEY, default=Decimal("0.00"))
    new_price = db.Column(MONEY, default=Decimal("0.00"))
    old_cost = db.Column(MONEY, default=Decimal("0.00"))
    new_cost = db.Column(MONEY, default=Decimal("0.00"))
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_at = db.Column(db.DateTime, default=utcnow, index=True)
    product = db.relationship("Product", backref="price_history")


class ProductModification(db.Model):
    __tablename__ = "product_modifications"

    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id"), nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"))
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    action = db.Column(db.String(80), nullable=False)
    detail = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)
    product = db.relationship("Product", backref="modifications")


class SaleModificationHistory(db.Model):
    __tablename__ = "sale_modification_history"

    id = db.Column(db.Integer, primary_key=True)
    sale_id = db.Column(db.Integer, db.ForeignKey("sales.id"), nullable=False, index=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), index=True)
    reason = db.Column(db.Text, nullable=False)
    previous_data = db.Column(db.Text, nullable=False)
    new_data = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)
    sale = db.relationship("Sale", backref=db.backref("modification_history", lazy=True, cascade="all, delete-orphan"))
    user = db.relationship("User")


class AuditLog(db.Model):
    __tablename__ = "audit_logs"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"))
    action = db.Column(db.String(120), nullable=False)
    entity = db.Column(db.String(80))
    entity_id = db.Column(db.Integer)
    detail = db.Column(db.Text)
    ip_address = db.Column(db.String(45))
    created_at = db.Column(db.DateTime, default=utcnow, index=True)


class BackupLog(db.Model):
    __tablename__ = "backup_logs"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"))
    status = db.Column(db.String(30), default="pendiente")
    trigger_type = db.Column(db.String(30), default="manual", nullable=False)
    plan_code = db.Column(db.String(40), index=True)
    file_name = db.Column(db.String(255))
    file_size_bytes = db.Column(db.BigInteger, default=0)
    path = db.Column(db.String(255))
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    restored_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    restored_at = db.Column(db.DateTime)
    is_automated = db.Column(db.Boolean, default=False, nullable=False)
    next_run_at = db.Column(db.DateTime)
    metadata_json = db.Column(db.Text)
    detail = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)
    company = db.relationship("Company", backref="backup_logs")
    created_by_user = db.relationship("User", foreign_keys=[created_by_user_id], backref="created_backups")
    restored_by_user = db.relationship("User", foreign_keys=[restored_by_user_id], backref="restored_backups")


class PasswordRecoveryRequest(db.Model):
    __tablename__ = "password_recovery_requests"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    email = db.Column(db.String(160), nullable=False, index=True)
    status = db.Column(db.String(20), nullable=False, default="pendiente", index=True)
    requested_at = db.Column(db.DateTime, default=utcnow, index=True)
    processed_at = db.Column(db.DateTime)
    processed_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"))

    company = db.relationship("Company", foreign_keys=[company_id], backref="password_recovery_requests")
    user = db.relationship("User", foreign_keys=[user_id], backref="password_recovery_requests")
    processed_by = db.relationship("User", foreign_keys=[processed_by_user_id], backref="password_recovery_processed")


class PasswordResetToken(db.Model):
    __tablename__ = "password_reset_tokens"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    email = db.Column(db.String(160), nullable=False, index=True)
    token_hash = db.Column(db.String(128), nullable=False, unique=True, index=True)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    used_at = db.Column(db.DateTime, index=True)
    revoked_at = db.Column(db.DateTime, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)

    user = db.relationship("User", backref="password_reset_tokens")


class OneTimeSecret(db.Model):
    __tablename__ = "one_time_secrets"
    __table_args__ = (
        db.Index("ix_one_time_secrets_lookup", "access_token_hash", unique=True),
        db.Index("ix_one_time_secrets_owner", "user_id", "purpose", "subject_id"),
        db.Index("ix_one_time_secrets_expires", "expires_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    purpose = db.Column(db.String(80), nullable=False, index=True)
    subject_type = db.Column(db.String(40), nullable=False)
    subject_id = db.Column(db.Integer, nullable=True, index=True)
    access_token_hash = db.Column(db.String(128), nullable=False, unique=True, index=True)
    ciphertext = db.Column(db.Text, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    consumed_at = db.Column(db.DateTime, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)

    user = db.relationship("User", backref="one_time_secrets")


class ReferralSeller(db.Model):
    __tablename__ = "referral_sellers"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, unique=True, index=True)
    dni = db.Column(db.String(30), nullable=False)
    tax_id = db.Column(db.String(30))
    phone = db.Column(db.String(30))
    province = db.Column(db.String(120))
    city = db.Column(db.String(120))
    address = db.Column(db.String(255))
    alias = db.Column(db.String(120))
    cvu = db.Column(db.String(30))
    cbu = db.Column(db.String(22))
    bank = db.Column(db.String(120))
    account_holder = db.Column(db.String(160))
    referral_code = db.Column(db.String(20), nullable=False, unique=True, index=True)
    referral_url = db.Column(db.String(255), nullable=False)
    commission_percent = db.Column(PERCENT, default=Decimal("0.3000"), nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    user = db.relationship("User", backref="seller_profile")


class ReferralAttribution(db.Model):
    __tablename__ = "referral_attributions"

    id = db.Column(db.Integer, primary_key=True)
    seller_id = db.Column(db.Integer, db.ForeignKey("referral_sellers.id"), nullable=False, index=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False, unique=True, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), index=True)
    referral_code = db.Column(db.String(20), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)

    seller = db.relationship("ReferralSeller", backref="attributions")
    company = db.relationship("Company", backref="referral_attribution")
    user = db.relationship("User", backref="referral_attributions")


class ReferralCommission(db.Model):
    __tablename__ = "referral_commissions"

    id = db.Column(db.Integer, primary_key=True)
    seller_id = db.Column(db.Integer, db.ForeignKey("referral_sellers.id"), nullable=False, index=True)
    attribution_id = db.Column(db.Integer, db.ForeignKey("referral_attributions.id"), nullable=False, index=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False, index=True)
    subscription_id = db.Column(db.Integer, db.ForeignKey("subscriptions.id"), index=True)
    payment_id = db.Column(db.Integer, db.ForeignKey("payments.id"), index=True)
    plan_id = db.Column(db.Integer, db.ForeignKey("plans.id"), index=True)
    sold_amount = db.Column(MONEY, default=Decimal("0.00"), nullable=False)
    commission_percent = db.Column(PERCENT, default=Decimal("0.3000"), nullable=False)
    commission_amount = db.Column(MONEY, default=Decimal("0.00"), nullable=False)
    status = db.Column(db.String(20), default="pendiente", nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)
    available_at = db.Column(db.DateTime, index=True)
    paid_at = db.Column(db.DateTime)
    cancelled_at = db.Column(db.DateTime)
    note = db.Column(db.Text)

    seller = db.relationship("ReferralSeller", backref="commissions")
    attribution = db.relationship("ReferralAttribution", backref="commissions")
    company = db.relationship("Company", backref="referral_commissions")
    subscription = db.relationship("Subscription", backref="referral_commissions")
    payment = db.relationship("Payment", backref="referral_commissions")
    plan = db.relationship("Plan")


class ReferralPayout(db.Model):
    __tablename__ = "referral_payouts"

    id = db.Column(db.Integer, primary_key=True)
    seller_id = db.Column(db.Integer, db.ForeignKey("referral_sellers.id"), nullable=False, index=True)
    processed_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    amount = db.Column(MONEY, default=Decimal("0.00"), nullable=False)
    transfer_date = db.Column(db.DateTime, nullable=False)
    payment_method = db.Column(db.String(80))
    receipt = db.Column(db.String(255))
    transfer_number = db.Column(db.String(120))
    observations = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)

    seller = db.relationship("ReferralSeller", backref="payouts")
    processed_by = db.relationship("User")


class ReferralPayoutItem(db.Model):
    __tablename__ = "referral_payout_items"

    id = db.Column(db.Integer, primary_key=True)
    payout_id = db.Column(db.Integer, db.ForeignKey("referral_payouts.id"), nullable=False, index=True)
    commission_id = db.Column(db.Integer, db.ForeignKey("referral_commissions.id"), nullable=False, unique=True, index=True)

    payout = db.relationship("ReferralPayout", backref="items")
    commission = db.relationship("ReferralCommission", backref="payout_item")


class LandingTestimonial(db.Model):
    __tablename__ = "landing_testimonials"

    id = db.Column(db.Integer, primary_key=True)
    author_name = db.Column(db.String(120), nullable=False)
    company_name = db.Column(db.String(160))
    quote = db.Column(db.Text, nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)


class SupportTicket(db.Model):
    __tablename__ = "support_tickets"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    email = db.Column(db.String(160), nullable=False)
    reason = db.Column(db.String(80), nullable=False, index=True)
    description = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), nullable=False, default="pendiente", index=True)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)
    resolved_at = db.Column(db.DateTime)
    resolved_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    resolved_note = db.Column(db.Text)

    company = db.relationship("Company", foreign_keys=[company_id], backref="support_tickets")
    user = db.relationship("User", foreign_keys=[user_id], backref="support_tickets_created")
    resolved_by = db.relationship("User", foreign_keys=[resolved_by_user_id], backref="support_tickets_resolved")


class ResourceMessage(db.Model):
    __tablename__ = "resource_messages"

    id = db.Column(db.Integer, primary_key=True)
    category = db.Column(db.String(40), nullable=False, index=True)
    title = db.Column(db.String(160), nullable=False)
    content = db.Column(db.Text, nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)


class SaaSCommercialCheckout(db.Model):
    """Pending commercial purchase created by Comercial IA and finalized after MP authorization."""
    __tablename__ = "saas_commercial_checkouts"
    __table_args__ = (
        db.UniqueConstraint("preapproval_id", name="uq_saas_commercial_checkout_preapproval"),
        db.UniqueConstraint("activation_token_hash", name="uq_saas_commercial_checkout_activation"),
    )

    id = db.Column(db.Integer, primary_key=True)
    lead_id = db.Column(db.Integer, db.ForeignKey("saas_leads.id", ondelete="SET NULL"), index=True)
    plan_id = db.Column(db.Integer, db.ForeignKey("plans.id"), nullable=False, index=True)
    plan_code = db.Column(db.String(40), nullable=False, index=True)
    amount_ars = db.Column(MONEY, nullable=True)
    company_name = db.Column(db.String(160), nullable=False)
    payer_email = db.Column(db.String(160), nullable=False, index=True)
    phone = db.Column(db.String(40), nullable=False)
    preapproval_id = db.Column(db.String(120), index=True)
    external_reference = db.Column(db.String(255), nullable=False, unique=True, index=True)
    checkout_url = db.Column(db.Text)
    status = db.Column(db.String(30), nullable=False, default="pending", index=True)
    activation_token_hash = db.Column(db.String(64), index=True)
    activation_token_encrypted = db.Column(db.Text)
    activated_at = db.Column(db.DateTime)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    lead = db.relationship("SaaSLead", backref=db.backref("commercial_checkouts", lazy="dynamic"))
    plan = db.relationship("Plan")
    company = db.relationship("Company", foreign_keys=[company_id])
    user = db.relationship("User", foreign_keys=[user_id])


class SaaSLead(db.Model):
    __tablename__ = "saas_leads"

    id = db.Column(db.Integer, primary_key=True)
    company_name = db.Column(db.String(160), nullable=False, index=True)
    contact_name = db.Column(db.String(160), nullable=False, index=True)
    email = db.Column(db.String(160), index=True)
    phone = db.Column(db.String(40))
    whatsapp = db.Column(db.String(40), index=True)
    industry = db.Column(db.String(100), index=True)
    subindustry = db.Column(db.String(100), index=True)
    province = db.Column(db.String(100), index=True)
    locality = db.Column(db.String(120), index=True)
    address = db.Column(db.String(255))
    website = db.Column(db.String(255))
    instagram = db.Column(db.String(255))
    facebook = db.Column(db.String(255))
    source = db.Column(db.String(80), default="manual", nullable=False, index=True)
    status = db.Column(db.String(30), default="nuevo", nullable=False, index=True)
    priority = db.Column(db.String(20), default="media", nullable=False, index=True)
    source_url = db.Column(db.String(500))
    segment = db.Column(db.String(100), index=True)
    lead_score = db.Column(db.Integer, nullable=False, default=0, index=True)
    email_status = db.Column(db.String(20), nullable=False, default="unknown", index=True)
    phone_status = db.Column(db.String(20), nullable=False, default="unknown", index=True)
    email_consent_status = db.Column(db.String(20), nullable=False, default="unknown", index=True)
    whatsapp_consent_status = db.Column(db.String(20), nullable=False, default="unknown", index=True)
    phone_consent_status = db.Column(db.String(20), nullable=False, default="unknown", index=True)
    do_not_contact = db.Column(db.Boolean, nullable=False, default=False, index=True)
    do_not_contact_at = db.Column(db.DateTime)
    captured_at = db.Column(db.DateTime)
    validated_at = db.Column(db.DateTime)
    last_contacted_at = db.Column(db.DateTime, index=True)
    last_contact_channel = db.Column(db.String(20))
    contact_count = db.Column(db.Integer, nullable=False, default=0)
    next_follow_up_at = db.Column(db.DateTime, index=True)
    notes = db.Column(db.Text)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), index=True)
    assigned_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), index=True)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    converted_at = db.Column(db.DateTime, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    company = db.relationship("Company", backref="saas_leads")
    assigned_user = db.relationship("User", foreign_keys=[assigned_user_id], backref="saas_leads_assigned")
    created_by = db.relationship("User", foreign_keys=[created_by_user_id], backref="saas_leads_created")
    consent = db.relationship("SaaSLeadConsent", back_populates="lead", uselist=False, cascade="all, delete-orphan")
    import_records = db.relationship("SaaSLeadImportRecord", back_populates="lead")


class SaaSLeadSuppression(db.Model):
    __tablename__ = "saas_lead_suppressions"
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(160), index=True)
    phone = db.Column(db.String(40), index=True)
    company_name = db.Column(db.String(160), index=True)
    reason = db.Column(db.String(500), nullable=False, default="superadmin_delete")
    source = db.Column(db.String(40), nullable=False, default="superadmin_delete", index=True)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
    created_by = db.relationship("User", foreign_keys=[created_by_user_id])


class SaaSLeadConsent(db.Model):
    __tablename__ = "saas_lead_consents"
    id = db.Column(db.Integer, primary_key=True)
    lead_id = db.Column(db.Integer, db.ForeignKey("saas_leads.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    email_status = db.Column(db.String(20), nullable=False, default="unknown", index=True)
    whatsapp_status = db.Column(db.String(20), nullable=False, default="unknown", index=True)
    phone_status = db.Column(db.String(20), nullable=False, default="unknown", index=True)
    email_source = db.Column(db.String(80))
    whatsapp_source = db.Column(db.String(80))
    granted_at = db.Column(db.DateTime)
    revoked_at = db.Column(db.DateTime)
    unsubscribe_token = db.Column(db.String(96), unique=True, index=True)
    consent_token = db.Column(db.String(96), unique=True, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)
    lead = db.relationship("SaaSLead", back_populates="consent")


class SaaSLeadImport(db.Model):
    __tablename__ = "saas_lead_imports"
    id = db.Column(db.Integer, primary_key=True)
    file_name = db.Column(db.String(255), nullable=False)
    file_format = db.Column(db.String(20), nullable=False)
    source = db.Column(db.String(80), nullable=False, default="import")
    status = db.Column(db.String(30), nullable=False, default="completed", index=True)
    rows_read = db.Column(db.Integer, nullable=False, default=0)
    inserted_count = db.Column(db.Integer, nullable=False, default=0)
    updated_count = db.Column(db.Integer, nullable=False, default=0)
    duplicate_count = db.Column(db.Integer, nullable=False, default=0)
    invalid_count = db.Column(db.Integer, nullable=False, default=0)
    error_summary = db.Column(db.Text)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
    completed_at = db.Column(db.DateTime)
    created_by = db.relationship("User", foreign_keys=[created_by_user_id])


class SaaSLeadImportRecord(db.Model):
    __tablename__ = "saas_lead_import_records"
    __table_args__ = (
        db.UniqueConstraint("import_id", "row_number", name="uq_saas_lead_import_row"),
    )

    id = db.Column(db.Integer, primary_key=True)
    import_id = db.Column(
        db.Integer,
        db.ForeignKey("saas_lead_imports.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    lead_id = db.Column(
        db.Integer,
        db.ForeignKey("saas_leads.id", ondelete="SET NULL"),
        index=True,
    )
    row_number = db.Column(db.Integer, nullable=False)
    outcome = db.Column(db.String(20), nullable=False, index=True)
    company_name = db.Column(db.String(160))
    contact_name = db.Column(db.String(160))
    email = db.Column(db.String(160))
    phone = db.Column(db.String(40))
    whatsapp = db.Column(db.String(40))
    industry = db.Column(db.String(100))
    province = db.Column(db.String(100))
    locality = db.Column(db.String(120))
    details = db.Column(db.String(500))
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)

    import_batch = db.relationship("SaaSLeadImport", backref="records")
    lead = db.relationship("SaaSLead", back_populates="import_records")


class SaaSCampaign(db.Model):
    __tablename__ = "saas_campaigns"
    __table_args__ = (Index("ix_saas_campaigns_status_scheduled", "status", "scheduled_at"),)
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(180), nullable=False)
    subject = db.Column(db.String(255), nullable=False)
    channel = db.Column(db.String(20), nullable=False, default="email", index=True)
    status = db.Column(db.String(30), nullable=False, default="BORRADOR", index=True)
    body_html = db.Column(db.Text, nullable=False)
    body_text = db.Column(db.Text)
    whatsapp_template_name = db.Column(db.String(120))
    whatsapp_template_language = db.Column(db.String(20), nullable=False, default="es_AR")
    whatsapp_parameter_fields = db.Column(db.Text, nullable=False, default="contacto,producto,mensaje")
    segment_json = db.Column(db.Text, nullable=False, default="{}")
    scheduled_at = db.Column(db.DateTime, index=True)
    started_at = db.Column(db.DateTime)
    finished_at = db.Column(db.DateTime)
    target_count = db.Column(db.Integer, nullable=False, default=0)
    sent_count = db.Column(db.Integer, nullable=False, default=0)
    failed_count = db.Column(db.Integer, nullable=False, default=0)
    skipped_count = db.Column(db.Integer, nullable=False, default=0)
    replied_count = db.Column(db.Integer, nullable=False, default=0)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    approved_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), index=True)
    approved_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)
    recipients = db.relationship("SaaSCampaignRecipient", back_populates="campaign", cascade="all, delete-orphan")
    created_by = db.relationship("User", foreign_keys=[created_by_user_id])
    approved_by = db.relationship("User", foreign_keys=[approved_by_user_id])


class SaaSCampaignRecipient(db.Model):
    __tablename__ = "saas_campaign_recipients"
    __table_args__ = (db.UniqueConstraint("campaign_id","lead_id","channel",name="uq_saas_campaign_recipient"),)
    id = db.Column(db.Integer, primary_key=True)
    campaign_id = db.Column(db.Integer, db.ForeignKey("saas_campaigns.id", ondelete="CASCADE"), nullable=False, index=True)
    lead_id = db.Column(db.Integer, db.ForeignKey("saas_leads.id", ondelete="CASCADE"), nullable=False, index=True)
    channel = db.Column(db.String(20), nullable=False, default="email")
    destination = db.Column(db.String(255), nullable=False)
    status = db.Column(db.String(30), nullable=False, default="pending", index=True)
    provider_message_id = db.Column(db.String(255), index=True)
    provider_status = db.Column(db.String(40))
    tracking_token = db.Column(db.String(96), unique=True, index=True)
    error_reason = db.Column(db.Text)
    sent_at = db.Column(db.DateTime)
    delivered_at = db.Column(db.DateTime)
    opened_at = db.Column(db.DateTime)
    clicked_at = db.Column(db.DateTime)
    replied_at = db.Column(db.DateTime)
    failed_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)
    campaign = db.relationship("SaaSCampaign", back_populates="recipients")
    lead = db.relationship("SaaSLead", backref="campaign_recipients")


class SaaSCampaignEvent(db.Model):
    __tablename__ = "saas_campaign_events"
    id = db.Column(db.Integer, primary_key=True)
    campaign_id = db.Column(db.Integer, db.ForeignKey("saas_campaigns.id", ondelete="CASCADE"), nullable=False, index=True)
    recipient_id = db.Column(db.Integer, db.ForeignKey("saas_campaign_recipients.id", ondelete="SET NULL"), index=True)
    event_type = db.Column(db.String(40), nullable=False, index=True)
    metadata_json = db.Column(db.Text, nullable=False, default="{}")
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
    campaign = db.relationship("SaaSCampaign")
    recipient = db.relationship("SaaSCampaignRecipient")


class SaaSMessageTemplate(db.Model):
    __tablename__ = "saas_message_templates"
    __table_args__ = (db.UniqueConstraint("name","channel",name="uq_saas_message_template"),)
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    channel = db.Column(db.String(20), nullable=False, default="email")
    subject = db.Column(db.String(255))
    body_html = db.Column(db.Text, nullable=False)
    body_text = db.Column(db.Text)
    active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)
    created_by = db.relationship("User", foreign_keys=[created_by_user_id])


class SaaSLeadSequence(db.Model):
    __tablename__ = "saas_lead_sequences"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="active", index=True)
    steps_json = db.Column(db.Text, nullable=False, default="[]")
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)
    created_by = db.relationship("User", foreign_keys=[created_by_user_id])


class SaaSTask(db.Model):
    __tablename__ = "saas_tasks"

    id = db.Column(db.Integer, primary_key=True)
    lead_id = db.Column(db.Integer, db.ForeignKey("saas_leads.id"), index=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), index=True)
    title = db.Column(db.String(180), nullable=False, index=True)
    description = db.Column(db.Text)
    status = db.Column(db.String(30), default="pendiente", nullable=False, index=True)
    priority = db.Column(db.String(20), default="media", nullable=False, index=True)
    due_at = db.Column(db.DateTime, index=True)
    completed_at = db.Column(db.DateTime, index=True)
    assigned_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), index=True)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    lead = db.relationship("SaaSLead", backref="tasks")
    company = db.relationship("Company", backref="saas_tasks")
    assigned_user = db.relationship("User", foreign_keys=[assigned_user_id], backref="saas_tasks_assigned")
    created_by = db.relationship("User", foreign_keys=[created_by_user_id], backref="saas_tasks_created")


class SaaSAlert(db.Model):
    __tablename__ = "saas_alerts"

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), index=True)
    lead_id = db.Column(db.Integer, db.ForeignKey("saas_leads.id"), index=True)
    task_id = db.Column(db.Integer, db.ForeignKey("saas_tasks.id"), index=True)
    title = db.Column(db.String(180), nullable=False, index=True)
    message = db.Column(db.Text, nullable=False)
    category = db.Column(db.String(40), default="operativa", nullable=False, index=True)
    severity = db.Column(db.String(20), default="media", nullable=False, index=True)
    status = db.Column(db.String(20), default="abierta", nullable=False, index=True)
    assigned_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), index=True)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    acknowledged_at = db.Column(db.DateTime, index=True)
    resolved_at = db.Column(db.DateTime, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    company = db.relationship("Company", backref="saas_alerts")
    lead = db.relationship("SaaSLead", backref="alerts")
    task = db.relationship("SaaSTask", backref="alerts")
    assigned_user = db.relationship("User", foreign_keys=[assigned_user_id], backref="saas_alerts_assigned")
    created_by = db.relationship("User", foreign_keys=[created_by_user_id], backref="saas_alerts_created")


class Campaign(db.Model):
    __tablename__ = "ai_campaigns"
    __table_args__ = (
        Index("ix_ai_campaigns_company_status", "company_id", "status"),
        Index("ix_ai_campaigns_company_created", "company_id", "created_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("companies.id"), nullable=False, index=True)
    title = db.Column(db.String(180), nullable=False)
    objective = db.Column(db.String(120), nullable=False)
    campaign_type = db.Column(db.String(80), nullable=False)
    status = db.Column(db.String(30), nullable=False, default="BORRADOR", index=True)
    content = db.Column(db.Text, nullable=False)
    system_data_json = db.Column(db.Text, nullable=False, default="{}")
    audience_segment = db.Column(db.String(120))
    audience_count = db.Column(db.Integer, nullable=False, default=0)
    channel = db.Column(db.String(20), nullable=False, default="whatsapp")
    scheduled_at = db.Column(db.DateTime, nullable=True, index=True)
    target_count = db.Column(db.Integer, nullable=False, default=0)
    sent_count = db.Column(db.Integer, nullable=False, default=0)
    failed_count = db.Column(db.Integer, nullable=False, default=0)
    skipped_count = db.Column(db.Integer, nullable=False, default=0)
    started_at = db.Column(db.DateTime, nullable=True)
    finished_at = db.Column(db.DateTime, nullable=True)
    product_id = db.Column(db.Integer, db.ForeignKey("products.id"), nullable=True, index=True)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    approved_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    approved_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    company = db.relationship("Company", backref="ai_campaigns")
    product = db.relationship("Product")
    created_by = db.relationship("User", foreign_keys=[created_by_user_id])
    approved_by = db.relationship("User", foreign_keys=[approved_by_user_id])


def record_audit(*, action, entity=None, entity_id=None, detail=None, user_id=None, company_id=None, ip_address=None):
    try:
        record_audit_entry(
            db.session,
            AuditLog,
            get_current_company_id,
            action=action,
            entity=entity,
            entity_id=entity_id,
            detail=detail,
            user_id=user_id,
            company_id=company_id,
            ip_address=ip_address,
        )
    except Exception:
        app.logger.exception("No se pudo registrar auditoria: %s", action)


class RegisterForm(FlaskForm):
    username = StringField("Empresa / Negocio", validators=[DataRequired(), Length(min=3, max=50)])
    email = StringField("Email", validators=[DataRequired(), Email()])
    password = PasswordField("Contrasena", validators=[DataRequired(), Length(min=6)])
    submit = SubmitField("Registrarse")


class LoginForm(FlaskForm):
    username = StringField("Empresa / Negocio", validators=[DataRequired()])
    password = PasswordField("Contrasena", validators=[DataRequired()])
    remember = BooleanField("Recordarme")
    submit = SubmitField("Iniciar sesion")


class ProductForm(FlaskForm):
    barcode = StringField("Codigo", validators=[Optional(), Length(max=50)])
    name = StringField("Nombre", validators=[DataRequired(), Length(max=200)])
    description = TextAreaField("Descripcion", validators=[Optional()])
    category = StringField("Categoria", validators=[Optional(), Length(max=100)])
    sale_type = SelectField(
        "Tipo de venta",
        choices=[
            ("unidad", "Unidad"),
            ("kilogramo", "Kilogramo"),
            ("gramos", "Gramos"),
            ("litros", "Litros"),
            ("mililitros", "Mililitros"),
            ("metros", "Metros"),
        ],
        default="unidad",
    )
    unit_measure = SelectField("Unidad medida", choices=PRODUCT_UNIT_CHOICES, default="u")
    brand = StringField("Marca", validators=[Optional(), Length(max=120)])
    supplier = StringField("Proveedor", validators=[Optional(), Length(max=160)])
    cost_price = DecimalField("Precio costo", validators=[Optional(), NumberRange(min=0)], default=0)
    price = DecimalField("Precio venta", validators=[Optional(), NumberRange(min=0)], default=0)
    margin = DecimalField("Ganancia $", validators=[Optional(), NumberRange(min=0)], default=0)
    profit_percent = DecimalField("Margen %", validators=[Optional(), NumberRange(min=0)], default=0)
    tax = DecimalField("IVA %", validators=[Optional(), NumberRange(min=0)], default=0)
    fiscal_iva_treatment = SelectField(
        "Tratamiento fiscal IVA",
        choices=[
            ("", "Sin configurar"),
            ("gravado", "Gravado"),
            ("exento", "Exento"),
            ("no_gravado", "No gravado"),
        ],
        validators=[Optional()],
        default="",
    )
    fiscal_iva_rate_id = SelectField(
        "Alícuota IVA ARCA",
        choices=[
            ("", "Seleccionar alícuota"),
            ("3", "0%"),
            ("4", "10,5%"),
            ("5", "21%"),
            ("6", "27%"),
            ("8", "5%"),
            ("9", "2,5%"),
        ],
        validators=[Optional()],
        default="",
    )
    fiscal_price_includes_iva = SelectField(
        "Precio de venta",
        choices=[
            ("", "Sin definir"),
            ("true", "Ya incluye IVA"),
            ("false", "No incluye IVA (se discrimina aparte)"),
        ],
        validators=[Optional()],
        default="",
    )
    stock = DecimalField("Stock", validators=[Optional(), NumberRange(min=0)], default=0)
    min_stock = DecimalField("Stock minimo", validators=[Optional(), NumberRange(min=0)], default=5)
    discount = DecimalField("Descuento", validators=[Optional(), NumberRange(min=0)], default=0)
    favorite = BooleanField("Favorito")
    submit = SubmitField("Guardar")

    @property
    def codigo(self):
        return self.barcode

    @property
    def nombre(self):
        return self.name

    @property
    def categoria(self):
        return self.category

    @property
    def precio_costo(self):
        return self.cost_price

    @property
    def precio_venta(self):
        return self.price

    @property
    def iva(self):
        return self.tax


class ClientForm(FlaskForm):
    name = StringField("Nombre", validators=[DataRequired(), Length(max=200)])
    email = StringField("Email", validators=[Optional(), Email()])
    phone = StringField("Telefono", validators=[Optional(), Length(max=20)])
    whatsapp = StringField("WhatsApp", validators=[Optional(), Length(max=30)])
    birthday = DateField("Cumpleanos", validators=[Optional()])
    balance = DecimalField("Saldo", validators=[Optional()], default=0)
    credit_limit = DecimalField("Limite de credito", validators=[Optional(), NumberRange(min=0)], default=0)
    address = TextAreaField("Direccion", validators=[Optional()])
    city = StringField("Ciudad", validators=[Optional(), Length(max=100)])
    fiscal_legal_name = StringField("Razón social / nombre fiscal", validators=[Optional(), Length(max=200)])
    fiscal_doc_type = SelectField(
        "Tipo de documento fiscal",
        choices=[("", "Sin definir"), ("80", "CUIT"), ("86", "CUIL"), ("87", "CDI"), ("96", "DNI"), ("99", "Consumidor final")],
        validators=[Optional()],
        default="",
    )
    fiscal_doc_number = StringField("Número de documento fiscal", validators=[Optional(), Length(max=20)])
    fiscal_iva_condition_id = SelectField(
        "Condición frente al IVA (ARCA)",
        choices=[
            ("", "Sin definir"),
            ("1", "IVA Responsable Inscripto"),
            ("4", "IVA Sujeto Exento"),
            ("5", "Consumidor Final"),
            ("6", "Responsable Monotributo"),
            ("7", "Sujeto No Categorizado"),
            ("8", "Proveedor del Exterior"),
            ("9", "Cliente del Exterior"),
            ("10", "IVA Liberado - Ley 19.640"),
            ("13", "Monotributista Social"),
            ("15", "IVA No Alcanzado"),
            ("16", "Monotributo Trabajador Independiente Promovido"),
        ],
        validators=[Optional()],
        default="",
    )
    notes = TextAreaField("Notas", validators=[Optional()])
    observations = TextAreaField("Observaciones", validators=[Optional()])
    account_current_enabled = BooleanField("Cuenta corriente")
    submit = SubmitField("Guardar")


import auth  # noqa: E402
import cash  # noqa: E402
import clients  # noqa: E402
import crm  # noqa: E402
import dashboard  # noqa: E402
import expenses  # noqa: E402
import products  # noqa: E402
import purchases  # noqa: E402
import qr_labels  # noqa: E402
import reports  # noqa: E402
import saas  # noqa: E402
import company_billing  # noqa: E402
import referrals  # noqa: E402
import sales  # noqa: E402
import quotes  # noqa: E402
import support  # noqa: E402
import seo_pages  # noqa: E402
import ai_agents  # noqa: E402
import promotions  # noqa: E402
import wholesale_pricing  # noqa: E402
import branches as branches_module  # noqa: E402
from services.ai_agent.admin import bp as ai_admin_bp  # noqa: E402
from whatsapp_agent import bp as whatsapp_agent_bp  # noqa: E402

auth_bp = auth.bp
dashboard_bp = dashboard.bp
products_bp = products.bp
clients_bp = clients.bp
crm_bp = crm.bp
sales_bp = sales.bp
quotes_bp = quotes.bp
qr_labels_bp = qr_labels.bp
purchases_bp = purchases.bp
cash_bp = cash.bp
expenses_bp = expenses.bp
reports_bp = reports.bp
saas_bp = saas.bp
company_billing_bp = company_billing.bp
referrals_bp = referrals.bp
support_bp = support.bp
seo_pages_bp = seo_pages.bp
ai_agents_bp = ai_agents.bp
promotions_bp = promotions.bp

app.register_blueprint(auth_bp, url_prefix="/auth")
app.register_blueprint(dashboard_bp, url_prefix="/dashboard")
app.register_blueprint(products_bp, url_prefix="/productos")
app.register_blueprint(clients_bp, url_prefix="/clientes")
app.register_blueprint(crm_bp, url_prefix="/crm")
app.register_blueprint(sales_bp, url_prefix="/ventas")
app.register_blueprint(quotes_bp, url_prefix="/presupuestos")
app.register_blueprint(qr_labels_bp, url_prefix="/qr")
app.register_blueprint(purchases_bp, url_prefix="/compras")
app.register_blueprint(cash_bp, url_prefix="/caja")
from cash_treasury import bp as cash_treasury_bp
app.register_blueprint(cash_treasury_bp, url_prefix="/caja/tesoreria")
app.register_blueprint(expenses_bp, url_prefix="/gastos")
app.register_blueprint(reports_bp, url_prefix="/reportes")
app.register_blueprint(saas_bp, url_prefix="/superadmin")
app.register_blueprint(fiscal_superadmin_bp)
app.register_blueprint(company_billing_bp, url_prefix="/admin")
app.register_blueprint(mercadopago_point_bp, url_prefix="/admin/mercado-pago")
# Public company-logo endpoint: company logos are tenant-scoped by opaque token and must remain accessible without authentication.
app.add_url_rule("/company-logo/<token>", endpoint="company_logo_public_root", view_func=company_billing.company_logo_public)
app.register_blueprint(referrals_bp)
app.register_blueprint(network_bp)
install_commission_hook()
app.register_blueprint(support_bp, url_prefix="/soporte")
app.register_blueprint(seo_pages_bp)
app.register_blueprint(ai_agents_bp)
app.register_blueprint(promotions_bp)
app.register_blueprint(wholesale_pricing.bp)
app.register_blueprint(branches_module.bp)
app.register_blueprint(ai_admin_bp)
app.register_blueprint(whatsapp_agent_bp)
app.register_blueprint(maintenance_bp)


@app.context_processor
def inject_branch_switcher_context():
    try:
        from stockarmobile.branch_context import accessible_branches, get_active_branch_id, multibranch_enabled
        enabled = multibranch_enabled()
        choices = accessible_branches() if enabled else []
        # Keep the UI switcher hidden when the plan does not enable multiple
        # locations, but still expose the server-resolved default branch to the
        # offline identity protocol. Single-branch tenants also need an exact
        # branch identity when an offline client creation is replayed.
        offline_branch_id = get_active_branch_id()
        return {"branch_switcher_enabled": bool(enabled and len(choices) > 1),
                "branch_switcher_options": choices,
                "active_branch_id": offline_branch_id if enabled else None,
                "offline_branch_id": offline_branch_id}
    except Exception:
        app.logger.exception("Could not prepare branch switcher context")
        return {"branch_switcher_enabled": False, "branch_switcher_options": [], "active_branch_id": None, "offline_branch_id": None}


def _plan_feature_flags(plan):
    raw = (getattr(plan, "features_json", "") or "").strip().lower()
    tokens = {item.strip() for item in raw.replace(";", ",").split(",") if item.strip()}
    has_all = "all" in tokens

    def has(*names):
        return has_all or any(name in tokens for name in names)

    return {
        "usuarios": int(getattr(plan, "max_users", 0) or 0),
        "productos": int(getattr(plan, "max_products", 0) or 0),
        "clientes": int(getattr(plan, "max_clients", 0) or 0),
        "ventas": has("ventas"),
        "compras": has("compras"),
        "arca": has("arca"),
        "mayoristas": has("wholesale_pricing"),
        "caja": has("caja"),
        "reportes": has("reportes", "reportes_basicos"),
        "controlador_precios": has("pricing_controller"),
        "promociones": has("promotions"),
        "qr": has("qr"),
        "etiquetas": has("etiquetas", "excel", "kardex"),
        "whatsapp": has("whatsapp"),
        "multiusuario": int(getattr(plan, "max_users", 0) or 0) > 1,
        "soporte": True,
    }


@app.route("/healthz", methods=["GET"])
def healthz():
    """Public liveness probe: confirms the Flask process can serve requests."""
    return jsonify({"status": "ok"}), 200


@app.route("/readyz", methods=["GET"])
def readyz():
    """Public readiness probe: checks database connectivity without exposing internals."""
    try:
        db.session.execute(text("SELECT 1"))
        return jsonify({"status": "ready"}), 200
    except Exception:
        db.session.rollback()
        current_app.logger.warning("Readiness probe failed.")
        return jsonify({"status": "not_ready"}), 503


@app.route("/")
def index():
    from services.plan_service import PlanService
    from services.referral_service import ReferralService
    from services.subscription_service import SubscriptionService
    from services.ai_agent.usage_service import AI_PLANS
    from app import LandingTestimonial, ReferralAttribution, ReferralCommission, ReferralSeller

    PlanService.ensure_defaults(db.session)
    plans = PlanService.all_commercial_plans()

    current_plan_id = None
    if current_user.is_authenticated and getattr(current_user, "role", None) != "superadmin":
        company_id = getattr(current_user, "company_id", None)
        if company_id:
            subscription = SubscriptionService.active_subscription_for_company(company_id)
            current_plan_id = getattr(subscription, "plan_id", None)

    trial_plan = next((plan for plan in plans if (plan.code or "").lower() == "trial"), None)
    paid_plans = [plan for plan in plans if float(plan.price or 0) > 0]
    recommended_plan = None
    if current_plan_id:
        recommended_plan = next((plan for plan in plans if plan.id == current_plan_id), None)
    if recommended_plan is None:
        if paid_plans:
            recommended_plan = paid_plans[len(paid_plans) // 2]
        elif plans:
            recommended_plan = plans[0]

    plan_feature_rows = {plan.id: _plan_feature_flags(plan) for plan in plans}
    referral_percent = float(ReferralService.COMMISSION_PERCENT)

    ranking_rows = []

    def _is_undefined_table(error):
        if PGUndefinedTable is None:
            return False
        if isinstance(error, PGUndefinedTable):
            return True
        return isinstance(getattr(error, "orig", None), PGUndefinedTable)

    try:
        ranking_rows = (
            db.session.query(
                ReferralSeller,
                db.func.coalesce(db.func.sum(ReferralCommission.sold_amount), 0).label("sold_total"),
                db.func.coalesce(db.func.count(db.distinct(ReferralAttribution.company_id)), 0).label("clients_total"),
            )
            .outerjoin(ReferralCommission, ReferralCommission.seller_id == ReferralSeller.id)
            .outerjoin(ReferralAttribution, ReferralAttribution.seller_id == ReferralSeller.id)
            .group_by(ReferralSeller.id)
            .order_by(db.text("sold_total DESC"))
            .limit(3)
            .all()
        )
    except ProgrammingError as exc:
        if not _is_undefined_table(exc):
            raise
        db.session.rollback()
        app.logger.warning("Landing cargada sin ranking de referidos por tabla inexistente: %s", exc)
    except UndefinedTableError as exc:
        db.session.rollback()
        app.logger.warning("Landing cargada sin ranking de referidos por UndefinedTable: %s", exc)

    medal_targets = [1, 5, 10, 25, 50, 100]
    medal_progress = []
    for row in ranking_rows:
        clients_total = int(row.clients_total or 0)
        medal_progress.append(
            {
                "seller": row[0],
                "clients_total": clients_total,
                "medals": [target for target in medal_targets if clients_total >= target],
                "sold_total": float(row.sold_total or 0),
            }
        )

    app_base_url = (os.environ.get("APP_URL") or request.url_root.rstrip("/")).rstrip("/")
    seo = {
        "title": "StockArmobile | Sistema de gestión para comercios en Argentina",
        "description": "Gestión comercial para comercios: stock, ventas, caja, precios mayoristas, promociones y agentes IA. Facturación electrónica ARCA disponible desde el plan Negocio, sujeta a habilitación fiscal. Desde PC o celular, con prueba gratis.",
        "url": f"{app_base_url}/",
        # Branding centralizado: esta ruta quedara estable para futuros reemplazos de identidad visual.
        "image": f"{app_base_url}{url_for('static', filename='images/branding/logo.png')}",
        "site_name": "StockArmobile",
    }

    whatsapp_value = app.config.get("SUPPORT_WHATSAPP_DISPLAY", "3624-228396")
    whatsapp_digits = app.config.get("SUPPORT_WHATSAPP_NUMBER", "5493624228396")
    whatsapp_value_2 = app.config.get("SUPPORT_WHATSAPP_DISPLAY_2", "+54 9 3644 819100")
    whatsapp_digits_2 = app.config.get("SUPPORT_WHATSAPP_NUMBER_2", "5493644819100")
    contact = {
        "whatsapp": whatsapp_value,
        "whatsapp_link": f"https://wa.me/{whatsapp_digits}" if whatsapp_digits else "https://wa.me/",
        "whatsapp_contacts": [
            {"display": whatsapp_value, "link": f"https://wa.me/{whatsapp_digits}" if whatsapp_digits else "https://wa.me/"},
            {"display": whatsapp_value_2, "link": f"https://wa.me/{whatsapp_digits_2}" if whatsapp_digits_2 else "https://wa.me/"},
        ],
        "email": app.config.get("SUPPORT_EMAIL", "stockarmobile@gmail.com"),
    }
    raw_demo_video_url = (os.environ.get("LANDING_DEMO_VIDEO_URL") or "").strip()
    demo_video_url = raw_demo_video_url
    demo_video_open_url = raw_demo_video_url
    if raw_demo_video_url:
        try:
            parsed_demo_url = urlparse(raw_demo_video_url)
            host = (parsed_demo_url.netloc or "").lower()
            video_id = ""
            if "youtu.be" in host:
                video_id = (parsed_demo_url.path or "").strip("/").split("/")[0]
            elif "youtube.com" in host:
                if "/embed/" in (parsed_demo_url.path or ""):
                    video_id = (parsed_demo_url.path or "").split("/embed/", 1)[1].split("/")[0]
                else:
                    video_id = (parse_qs(parsed_demo_url.query).get("v") or [""])[0]

            if video_id:
                # Keep configured embed URL untouched; only compute a direct-open fallback link.
                demo_video_open_url = f"https://www.youtube.com/watch?v={video_id}"
        except Exception:
            demo_video_open_url = raw_demo_video_url

    local_demo_video_path = os.path.join(app.static_folder, "assets", "videos", "landing-demo.mp4")
    demo_video_file_url = url_for("static", filename="assets/videos/landing-demo.mp4") if os.path.exists(local_demo_video_path) else ""
    local_demo_poster_path = os.path.join(app.static_folder, "assets", "images", "landing-demo-poster.jpg")
    demo_video_poster_url = url_for("static", filename="assets/images/landing-demo-poster.jpg") if os.path.exists(local_demo_poster_path) else ""
    local_demo_audio_path = os.path.join(app.static_folder, "assets", "audio", "landing-theme.mp3")
    demo_audio_file_url = url_for("static", filename="assets/audio/landing-theme.mp3") if os.path.exists(local_demo_audio_path) else ""

    testimonials = []
    try:
        testimonials = (
            LandingTestimonial.query.filter(LandingTestimonial.active.is_(True))
            .order_by(LandingTestimonial.created_at.desc())
            .limit(6)
            .all()
        )
    except ProgrammingError as exc:
        if not _is_undefined_table(exc):
            raise
        db.session.rollback()
        app.logger.warning("Landing cargada sin testimonios por tabla inexistente: %s", exc)
    except UndefinedTableError as exc:
        db.session.rollback()
        app.logger.warning("Landing cargada sin testimonios por UndefinedTable: %s", exc)

    referral_code = (request.args.get("ref") or "").strip().upper()
    response = make_response(
        render_template(
            "landing/index.html",
            plans=plans,
            ai_plans=AI_PLANS,
            current_plan_id=current_plan_id,
            recommended_plan_id=getattr(recommended_plan, "id", None),
            trial_plan=trial_plan,
            plan_feature_rows=plan_feature_rows,
            referral_percent=referral_percent,
            ranking_rows=ranking_rows,
            medal_targets=medal_targets,
            medal_progress=medal_progress,
            testimonials=testimonials,
            seo=seo,
            contact=contact,
            demo_video_url=demo_video_url,
            demo_video_open_url=demo_video_open_url,
            demo_video_file_url=demo_video_file_url,
            demo_video_poster_url=demo_video_poster_url,
            demo_audio_file_url=demo_audio_file_url,
        )
    )
    if referral_code:
        seller = ReferralService.find_seller_by_code(referral_code)
        if seller is not None:
            record_audit(
                action="referral_link_click",
                entity="referral_seller",
                entity_id=seller.id,
                detail=f"Click registrado para codigo {referral_code}.",
                user_id=seller.user_id,
                company_id=getattr(getattr(seller, "user", None), "company_id", None),
            )
            db.session.commit()
        session[SESSION_REFERRAL_CODE] = referral_code
        response.set_cookie(SESSION_REFERRAL_COOKIE, referral_code, max_age=60 * 60 * 24 * 90, samesite="Lax")
    return response


@app.route("/landing/contact", methods=["POST"])
def landing_contact():
    from services.saas_ops_service import SaaSOpsService

    name = (request.form.get("name") or "").strip()
    email = (request.form.get("email") or "").strip().lower()
    message = (request.form.get("message") or "").strip()

    if not name or not email or not message:
        flash("Completa nombre, email y mensaje para enviarnos tu consulta.", "warning")
        return redirect(url_for("index", _anchor="contacto"))
    if len(name) > 120:
        flash("El nombre es demasiado largo.", "warning")
        return redirect(url_for("index", _anchor="contacto"))
    if len(message) < 10 or len(message) > 2000:
        flash("El mensaje debe tener entre 10 y 2000 caracteres.", "warning")
        return redirect(url_for("index", _anchor="contacto"))
    if not is_valid_email(email):
        flash("Ingresá un correo electrónico válido.", "warning")
        return redirect(url_for("index", _anchor="contacto"))

    support_email = app.config.get("SUPPORT_EMAIL", "stockarmobile@gmail.com")
    app.logger.info(
        "Lead landing contacto: to=%s name=%s email=%s message_len=%s",
        support_email,
        name,
        email,
        len(message),
    )
    SaaSOpsService.register_landing_contact(db.session, name=name, email=email, message=message)
    db.session.commit()
    flash(
        "Gracias por comunicarte con StockArmobile. Nuestro equipo respondera tu consulta a la brevedad.",
        "success",
    )
    return redirect(url_for("index", _anchor="contacto"))


@app.route("/access-status")
def access_status():
    if not current_user.is_authenticated:
        return redirect(url_for("auth.login"))
    company_id = get_current_company_id()
    if company_id is None:
        return redirect(url_for("auth.login"))
    state = get_company_access_state(company_id)
    return render_template("errors/access_status.html", state=state)


@app.errorhandler(404)
def not_found(error):
    if is_api_request():
        return jsonify({"success": False, "error": "Recurso no encontrado."}), 404
    return render_template("errors/404.html"), 404


@app.errorhandler(403)
def forbidden(error):
    if is_api_request():
        return jsonify({"success": False, "error": "No autorizado para este recurso."}), 403
    return render_template("errors/403.html"), 403


@app.errorhandler(CSRFError)
def handle_csrf_error(error):
    if (request.path or "") == "/ventas/api/mp-qr/create":
        payload = request.get_json(silent=True) or {}
        form_payload = request.form.to_dict(flat=False)
        app.logger.warning(
            "MP QR create blocked by CSRF: request_json=%s request_form=%s company_id=%s user_id=%s pos_id=%s qr_id=%s",
            payload,
            form_payload,
            getattr(current_user, "company_id", None) if getattr(current_user, "is_authenticated", False) else None,
            getattr(current_user, "id", None) if getattr(current_user, "is_authenticated", False) else None,
            payload.get("mp_pos_id") or payload.get("pos_id"),
            payload.get("qr_id") or payload.get("mp_qr_id"),
        )
    if (request.path or "").startswith("/ventas/api/mp-point/"):
        app.logger.warning(
            "MP Point CSRF rejected before endpoint: method=%s path=%s endpoint=%s csrf_header_present=%s company_id=%s user_id=%s request_id=%s error=%s",
            request.method,
            request.path,
            request.endpoint or "",
            bool(request.headers.get(HEADER_CSRF_TOKEN)),
            getattr(current_user, "company_id", None) if current_user.is_authenticated else None,
            getattr(current_user, "id", None) if current_user.is_authenticated else None,
            request.headers.get(HEADER_REQUEST_ID) or request.headers.get(HEADER_CORRELATION_ID) or "",
            error.description,
        )
    if (request.path or "").startswith("/ventas/api/mp-qr/"):
        app.logger.warning(
            "MP QR CSRF rejected before endpoint: method=%s path=%s endpoint=%s csrf_header_present=%s company_id=%s user_id=%s request_id=%s error=%s",
            request.method,
            request.path,
            request.endpoint or "",
            bool(request.headers.get(HEADER_CSRF_TOKEN)),
            getattr(current_user, "company_id", None) if current_user.is_authenticated else None,
            getattr(current_user, "id", None) if current_user.is_authenticated else None,
            request.headers.get(HEADER_REQUEST_ID) or request.headers.get(HEADER_CORRELATION_ID) or "",
            error.description,
        )
    if is_api_request():
        return jsonify({"success": False, "error": f"CSRF inválido: {error.description}"}), 400
    return render_template("errors/403.html"), 400


@app.errorhandler(HTTPException)
def handle_http_exception(error):
    app.logger.error(
        "GLOBAL HTTPException handler entered: method=%s path=%s endpoint=%s code=%s description=%s",
        request.method,
        request.path,
        request.endpoint or "",
        getattr(error, "code", None),
        getattr(error, "description", ""),
    )
    if is_api_request():
        message = getattr(error, "description", None) or "Error HTTP"
        return jsonify({"success": False, "error": str(message)}), error.code or 500
    return error


@app.errorhandler(500)
def internal_error(error):
    app.logger.error(
        "GLOBAL 500 handler entered: method=%s path=%s endpoint=%s error_type=%s",
        request.method,
        request.path,
        request.endpoint or "",
        error.__class__.__name__ if error is not None else "None",
    )
    app.logger.exception("Error interno no controlado: %s", error)
    if is_api_request():
        return jsonify({"success": False, "error": "Error interno no controlado."}), 500
    return render_template("errors/500.html"), 500


@app.context_processor
def inject_notifications():
    has_active_seller_profile = False
    switchable_company_users = []
    available_companies = []
    current_company_preferences = {}
    ai_feature_pricing_allowed = False
    ai_feature_vendor_allowed = False
    ai_feature_marketing_allowed = False
    ai_feature_crm_allowed = False
    ai_feature_crm_permission_allowed = False
    ai_feature_crm_reason = "CRM comercial requiere IA PRO."
    commercial_promotions_allowed = False
    commercial_wholesale_pricing_allowed = False
    ai_employee_access_allowed = False
    support_contact = {
        "email": app.config.get("SUPPORT_EMAIL", "stockarmobile@gmail.com"),
        "whatsapp_display": app.config.get("SUPPORT_WHATSAPP_DISPLAY", "3624228396"),
        "whatsapp_number": app.config.get("SUPPORT_WHATSAPP_NUMBER", "3624228396"),
        "whatsapp_link": f"https://wa.me/{app.config.get('SUPPORT_WHATSAPP_NUMBER', '3624228396')}",
        "email_link": f"mailto:{app.config.get('SUPPORT_EMAIL', 'stockarmobile@gmail.com')}",
    }
    if current_user.is_authenticated:
        notification_payload = get_notification_payload()
        company = Company.query.filter_by(id=getattr(current_user, "company_id", None)).first() if getattr(current_user, "company_id", None) else None
        if company is not None:
            try:
                current_company_preferences = json.loads(company.preferences_json or "{}") if company.preferences_json else {}
            except json.JSONDecodeError:
                current_company_preferences = {}
            try:
                from services.ai_agent.usage_service import can_use_ai_feature, can_use_commercial_feature
                ai_feature_pricing_allowed = (
                    getattr(current_user, "role", None) == "admin"
                    and can_use_commercial_feature(company, "pricing_controller").allowed
                )
                ai_feature_vendor_allowed = can_use_ai_feature(company, "vendedor").allowed
                ai_feature_marketing_allowed = can_use_ai_feature(company, "marketing").allowed
                crm_access = can_use_ai_feature(company, "crm")
                ai_feature_crm_allowed = crm_access.allowed
                ai_feature_crm_reason = crm_access.reason or ""
                ai_feature_crm_permission_allowed = (
                    getattr(current_user, "role", None) in {"admin", "superadmin"}
                    or _user_has_permission(current_user, "crm")
                )
                commercial_promotions_allowed = can_use_commercial_feature(company, "promotions").allowed
                commercial_wholesale_pricing_allowed = can_use_commercial_feature(company, "wholesale_pricing").allowed
                ai_employee_access_allowed = (
                    getattr(current_user, "role", None) in {"admin", "superadmin"}
                    or _user_has_permission(current_user, "ai_access")
                )
            except Exception:
                ai_feature_pricing_allowed = False
                ai_feature_vendor_allowed = False
                ai_feature_marketing_allowed = False
                ai_feature_crm_allowed = False
                ai_feature_crm_permission_allowed = False
                ai_feature_crm_reason = "No se pudo verificar el acceso a CRM; consultá al administrador."
                commercial_promotions_allowed = False
                commercial_wholesale_pricing_allowed = False
        if getattr(current_user, "role", None) != "superadmin":
            has_active_seller_profile = ReferralSeller.query.filter_by(user_id=current_user.id, active=True).first() is not None
        if getattr(current_user, "company_id", None) and getattr(current_user, "role", None) == "admin":
            from stockarmobile.company_memberships import get_company_users
            switchable_company_users = [
                user for user in get_company_users(current_user.company_id, active_only=True)
                if user.id != current_user.id and user.role in {"user", "admin"}
            ]

        if getattr(current_user, "role", None) != "superadmin":
            from stockarmobile.company_memberships import active_memberships_for_user
            for membership in active_memberships_for_user(current_user.id):
                linked_company = db.session.get(Company, membership.company_id)
                if linked_company is not None:
                    available_companies.append({
                        "id": int(linked_company.id),
                        "name": linked_company.name,
                        "role": membership.role or "user",
                        "current": int(linked_company.id) == int(getattr(current_user, "company_id", 0) or 0),
                    })
            if not available_companies and getattr(current_user, "company_id", None):
                available_companies = [{
                    "id": int(current_user.company_id),
                    "name": company.name if company is not None else "Empresa",
                    "role": getattr(current_user, "role", "user"),
                    "current": True,
                }]

        return {
            "notification_items": notification_payload["items"],
            "notification_count": notification_payload["count"],
            "has_active_seller_profile": has_active_seller_profile,
            "support_contact": support_contact,
            "switchable_company_users": switchable_company_users,
            "available_companies": available_companies,
            "company_preferences": current_company_preferences,
            "company_feature_enabled": lambda key, default=False: bool(current_company_preferences.get(key, default)),
            "current_user_has_permission": lambda key: _user_has_permission(current_user, key),
            "ai_feature_pricing_allowed": ai_feature_pricing_allowed,
            "ai_feature_vendor_allowed": ai_feature_vendor_allowed,
            "ai_feature_marketing_allowed": ai_feature_marketing_allowed,
            "ai_feature_crm_allowed": ai_feature_crm_allowed,
            "ai_feature_crm_permission_allowed": ai_feature_crm_permission_allowed,
            "ai_feature_crm_reason": ai_feature_crm_reason,
            "commercial_promotions_allowed": commercial_promotions_allowed,
            "commercial_wholesale_pricing_allowed": commercial_wholesale_pricing_allowed,
            "ai_employee_access_allowed": ai_employee_access_allowed,
        }
    return {
        "notification_items": [],
        "notification_count": 0,
        "has_active_seller_profile": False,
        "support_contact": support_contact,
        "switchable_company_users": [],
        "available_companies": [],
        "company_preferences": {},
        "company_feature_enabled": lambda key, default=False: bool(default),
        "current_user_has_permission": lambda key: _user_has_permission(current_user, key),
        "ai_feature_crm_allowed": False,
        "ai_feature_crm_permission_allowed": False,
        "ai_feature_crm_reason": "CRM comercial requiere IA PRO.",
        "commercial_wholesale_pricing_allowed": False,
    }


def _user_has_permission(user, permission_key):
    role = (getattr(user, "role", None) or "").strip().lower()
    if role in {"admin", "superadmin"}:
        return True
    raw_permissions = (getattr(user, "permissions_json", None) or "").strip()
    if not raw_permissions:
        return False
    try:
        payload = json.loads(raw_permissions)
    except json.JSONDecodeError:
        return False
    if not isinstance(payload, list):
        return False
    normalized = {str(item).strip().lower() for item in payload if str(item).strip()}
    return (permission_key or "").strip().lower() in normalized


def _search_identity_context():
    from stockarmobile.branch_context import get_active_branch_id

    company_id = get_current_company_id()
    company = db.session.get(Company, company_id) if company_id else None
    # The active/default branch is part of identity even for single-branch
    # plans; the UI selector can remain hidden without erasing branch identity.
    branch_id = get_active_branch_id() if company else None
    return {
        "userId": str(current_user.id),
        "companyId": str(company_id or ""),
        "branchId": str(branch_id or ""),
    }


@app.route("/api/search")
@tenant_required
def api_search():
    context = _search_identity_context()
    valid_context = (
        request.headers.get("X-Search-Version") == "20261221-sec001-2"
        and request.headers.get("X-Search-User") == context["userId"]
        and request.headers.get("X-Search-Company") == context["companyId"]
        and request.headers.get("X-Search-Branch") == context["branchId"]
    )
    if valid_context:
        response = jsonify({"results": global_search(request.args.get("q", ""))})
    else:
        response = jsonify({
            "code": "CLIENT_UPDATE_REQUIRED",
            "requiredVersion": "20261221-sec001-2",
            "error": "Esta versión ya no puede buscar. Guardá tu trabajo; cuando termine, actualizá la página.",
        })
        response.status_code = 409
        response.headers["X-Search-Update-Required"] = "20261221-sec001-2"
    nonce = request.headers.get("X-Search-Nonce", "")
    if (
        valid_context and len(nonce) == 32
        and all(character in "0123456789abcdef" for character in nonce)
        and nonce == request.args.get("_search_nonce")
    ):
        response.headers["X-Search-Nonce"] = nonce
        response.headers["X-Search-Version"] = "20261221-sec001-2"
        response.headers["X-Search-User"] = context["userId"]
        response.headers["X-Search-Company"] = context["companyId"]
        response.headers["X-Search-Branch"] = context["branchId"]
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/api/offline/identity")
@tenant_required
def api_offline_identity():
    response = jsonify(_search_identity_context())
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.after_request
def add_offline_snapshot_context(response):
    if (
        request.method == "GET"
        and request.path in {
            "/productos/api/products", "/clientes/api/clients", "/ventas/api/recent",
        }
        and current_user.is_authenticated
        and response.status_code == 200
        and response.is_json
    ):
        context = _search_identity_context()
        response.headers["X-Offline-User-Id"] = context["userId"]
        response.headers["X-Offline-Company-Id"] = context["companyId"]
        response.headers["X-Offline-Branch-Id"] = context["branchId"]
        response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/api/notifications")
@login_required
def api_notifications():
    payload = get_notification_payload()
    # Preserve the legacy keys while exposing the canonical payload shape.
    return jsonify({
        "items": payload["items"],
        "notifications": payload["items"],
        "count": payload["count"],
        "notification_count": payload["count"],
        "urgent_count": payload.get("urgent_count", 0),
    })


@app.route("/api/notifications/mark-seen", methods=["POST"])
@login_required
def api_notifications_mark_seen():
    payload = mark_notifications_seen()
    return jsonify(payload)


@app.route("/api/notifications/mark-read", methods=["POST"])
@login_required
def api_notifications_mark_read():
    payload = request.get_json(silent=True) or {}
    notification_key = str(payload.get("notification_key") or "").strip()
    result = mark_notification_read(notification_key)
    status_code = 200 if result.get("ok") else 400
    return jsonify(result), status_code


@app.route("/manifest.json")
def web_manifest():
    return send_from_directory(app.static_folder, "manifest.json", mimetype="application/manifest+json")


@app.route("/robots.txt")
def robots_txt():
    sitemap_url = f"{app.config['APP_URL']}/sitemap.xml"
    body = f"User-agent: *\nAllow: /\nSitemap: {sitemap_url}\n"
    response = make_response(body)
    response.mimetype = "text/plain"
    return response


@app.route("/sitemap.xml")
def sitemap_xml():
    base_url = app.config["APP_URL"].rstrip("/")
    # Fase 1 SEO: solo URLs GET publicas y realmente indexables (sin login/registro/demo/POST).
    # Fase 3 SEO: paginas comerciales por tipo de comercio, publicas y sin autenticacion.
    # Fase 4A SEO: paginas de funcionalidad (presupuestos, control de stock).
    urls = [
        {"loc": f"{base_url}/", "priority": "1.0"},
        {"loc": f"{base_url}/software-para-ferreterias", "priority": "0.8"},
        {"loc": f"{base_url}/software-para-corralones", "priority": "0.8"},
        {"loc": f"{base_url}/sistema-para-kioscos", "priority": "0.8"},
        {"loc": f"{base_url}/sistema-para-supermercados", "priority": "0.8"},
        {"loc": f"{base_url}/sistema-de-presupuestos", "priority": "0.8"},
        {"loc": f"{base_url}/control-de-stock", "priority": "0.8"},
    ]
    xml = [
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>",
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for entry in urls:
        xml.append(f"  <url><loc>{entry['loc']}</loc><changefreq>weekly</changefreq><priority>{entry['priority']}</priority></url>")
    xml.append("</urlset>")
    response = make_response("\n".join(xml))
    response.mimetype = "application/xml"
    return response


@app.route("/favicon.ico")
def favicon():
    # Branding centralizado para permitir reemplazo de identidad sin tocar codigo.
    return send_from_directory(app.static_folder, "images/branding/favicon.ico", mimetype="image/x-icon")


@app.route("/apple-touch-icon.png")
def apple_touch_icon():
    return send_from_directory(app.static_folder, "images/branding/apple-touch-icon.png", mimetype="image/png")


@app.route("/icon-192.png")
def icon_192():
    return send_from_directory(app.static_folder, "images/branding/icon-192.png", mimetype="image/png")


@app.route("/icon-256.png")
def icon_256():
    return send_from_directory(app.static_folder, "images/branding/icon-256.png", mimetype="image/png")


@app.route("/icon-384.png")
def icon_384():
    return send_from_directory(app.static_folder, "images/branding/icon-384.png", mimetype="image/png")


@app.route("/icon-512.png")
def icon_512():
    return send_from_directory(app.static_folder, "images/branding/icon-512.png", mimetype="image/png")


@app.route("/icon-maskable-512.png")
def icon_maskable_512():
    return send_from_directory(app.static_folder, "images/branding/icon-maskable-512.png", mimetype="image/png")


@app.route("/splash.png")
def splash_icon():
    return send_from_directory(app.static_folder, "images/branding/splash.png", mimetype="image/png")


@app.route("/service-worker.js")
def service_worker():
    response = send_from_directory(app.static_folder, "service-worker.js", mimetype="application/javascript")
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.route("/offline.html")
def offline_page():
    return send_from_directory(app.static_folder, "offline.html", mimetype="text/html")


def create_admin_user():
    from services.plan_service import PlanService
    from services.subscription_service import SubscriptionService

    admin_created = False
    company = Company.query.first()
    if company is None:
        company = Company(name=os.environ.get("COMPANY_NAME", "StockArmobile"))
        db.session.add(company)
        db.session.flush()
    if company.trial_ends_at is None:
        company.trial_ends_at = utcnow() + timedelta(days=10)
    PlanService.ensure_defaults(db.session)

    admin_username = (os.environ.get("ADMIN_USERNAME", "admin") or "admin").strip() or "admin"
    admin_email = (os.environ.get("ADMIN_EMAIL", "admin@stockarmobile.local") or "admin@stockarmobile.local").strip().lower()
    by_username = User.query.filter_by(username=admin_username).first()
    by_email = User.query.filter_by(email=admin_email).first()
    admin_password = os.environ.get("ADMIN_PASSWORD")

    if not admin_password or not admin_password.strip():
        app.logger.warning("ADMIN_PASSWORD no configurado; no se crea el usuario admin.")
    elif by_username is not None or by_email is not None:
        app.logger.warning("No se crea el usuario admin porque el nombre o correo ya está en uso.")
    else:
        user = User(
            username=admin_username,
            email=admin_email,
            company_id=company.id,
            active=True,
            role="admin",
        )
        user.set_password(admin_password)
        db.session.add(user)
        admin_created = True

    if Subscription.query.filter_by(company_id=company.id).first() is None:
        trial_plan = Plan.query.filter_by(code="trial").first() or Plan.query.order_by(Plan.id.asc()).first()
        SubscriptionService.ensure_company_trial(db.session, company=company, trial_plan=trial_plan)
    from auth import _ensure_company_default_branch
    owner_user = User.query.filter_by(company_id=company.id, role="admin", active=True).order_by(User.id.asc()).first()
    _ensure_company_default_branch(company, owner_user)
    db.session.commit()
    if admin_created:
        app.logger.info("Administrador de empresa creado")
    return admin_created


def bootstrap_database():
    """Bootstrap opcional de datos base usando migraciones."""
    if getattr(app, "_bootstrap_done", False):
        return
    if (os.environ.get("ENABLE_BOOTSTRAP") or "").strip().lower() != "true":
        app.logger.info("Bootstrap deshabilitado. Usa ENABLE_BOOTSTRAP=true para habilitarlo.")
        app._bootstrap_done = True
        return
    with app.app_context():
        from flask_migrate import upgrade

        app.logger.info("Aplicando migraciones por bootstrap...")
        upgrade()
        create_admin_user()
        app.logger.info("Bootstrap completado")
    app._bootstrap_done = True


def ensure_database_schema():
    """Compatibilidad retroactiva: deshabilitado para forzar migraciones Alembic."""
    app.logger.info("ensure_database_schema() deshabilitado. Usa migraciones Alembic.")


@app.cli.command("migrate-legacy-product-images")
def migrate_legacy_product_images_command():
    """Move legacy /static/uploads/products images to persistent storage."""
    from pathlib import Path
    from services.product_image_service import _validate_image, upload_dir

    legacy_root = Path(app.static_folder) / "uploads" / "products"
    target_root = upload_dir()
    migrated = 0
    missing = 0

    legacy_products = Product.query.filter(
        Product.photo.isnot(None),
        Product.photo.like("/static/uploads/products/%"),
    ).all()
    for product in legacy_products:
        filename = str(product.photo).rsplit("/", 1)[-1]
        source = legacy_root / filename
        if not source.is_file():
            missing += 1
            app.logger.warning(
                "Legacy product image missing: product_id=%s path=%s",
                product.id,
                source,
            )
            continue
        data = source.read_bytes()
        suffix, _mime = _validate_image(data)
        target_root.mkdir(parents=True, exist_ok=True)
        destination = target_root / filename
        if not destination.exists():
            destination.write_bytes(data)
        product.photo = f"/productos/imagen/{filename}"
        migrated += 1

    db.session.commit()
    click.echo(f"legacy_product_images migrated={migrated} missing={missing}")


@app.cli.command("backup-company")
@click.option("--company-id", type=int, required=True)
def backup_company_command(company_id):
    """Create and verify one tenant backup on persistent storage."""
    from services.backup_service import BackupService

    backup, plan = BackupService.create_manual_backup(
        company_id,
        user_id=None,
        trigger_type="cli",
    )
    result = BackupService.verify_backup(
        backup,
        expected_company_id=company_id,
    )
    db.session.commit()
    click.echo(
        f"backup_company id={backup.id} company={company_id} "
        f"status={backup.status} plan={plan['code']} counts={result['counts']}"
    )


@app.cli.command("init-db")
def init_db_command():
    from flask_migrate import upgrade

    upgrade()
    create_admin_user()
    app.logger.info("Base de datos inicializada correctamente.")


@app.cli.command("create-superadmin")
def create_superadmin_command():
    """Crea el primer superadministrador desde una consola local confiable."""
    username = click.prompt("Usuario del superadministrador").strip()
    email = click.prompt("Correo del superadministrador").strip().lower()
    password = click.prompt("Contraseña (mínimo 12 caracteres)", hide_input=True, confirmation_prompt=True)

    if len(username) < 3 or len(username) > 80:
        raise click.ClickException("El usuario debe tener entre 3 y 80 caracteres.")
    if len(email) > 120 or not is_valid_email(email):
        raise click.ClickException("El correo no es válido.")
    if len(password) < 12:
        raise click.ClickException("La contraseña debe tener al menos 12 caracteres.")
    if User.query.filter_by(role="superadmin").first() is not None:
        raise click.ClickException("Ya existe un superadministrador; no se modificó ninguna cuenta.")
    if User.query.filter(db.func.lower(User.username) == username.lower()).first() is not None:
        raise click.ClickException("El usuario ya está en uso; no se modificó ninguna cuenta.")
    if User.query.filter(db.func.lower(User.email) == email).first() is not None:
        raise click.ClickException("El correo ya está en uso; no se modificó ninguna cuenta.")

    user = User(username=username, email=email, active=True, role="superadmin")
    user.set_password(password)
    db.session.add(user)
    db.session.commit()
    app.logger.info("Superadministrador inicial creado desde la consola local.")
    click.echo("Superadministrador inicial creado.")


if __name__ == "__main__":
    debug_enabled = str(os.environ.get("FLASK_DEBUG", "")).strip().lower() in {"1", "true", "yes", "on"}
    host = (os.environ.get("FLASK_RUN_HOST") or "127.0.0.1").strip()
    app.run(debug=debug_enabled, host=host, port=int(os.environ.get("PORT", 5000)))
