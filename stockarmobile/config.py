"""Application configuration and runtime flags."""

import os
import sys

from werkzeug.middleware.proxy_fix import ProxyFix


def _bounded_int_env(name: str, default: int, *, minimum: int, maximum: int) -> int:
    """Read a bounded integer setting without silently accepting unsafe values."""
    raw_value = (os.environ.get(name) or "").strip()
    if not raw_value:
        return default
    try:
        value = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{name} debe ser un número entero.") from exc
    if not minimum <= value <= maximum:
        raise RuntimeError(f"{name} debe estar entre {minimum} y {maximum}.")
    return value


def _sqlite_engine_options(database_url: str):
    """Return bounded SQLAlchemy pool options for SQLite and PostgreSQL."""
    if not database_url.startswith("sqlite"):
        # Keep SQLAlchemy's existing QueuePool defaults (5 + 10 connections)
        # unless an operator deliberately tunes them for the database plan.
        return {
            "pool_pre_ping": True,
            "pool_recycle": 1800,
            "pool_size": _bounded_int_env("DB_POOL_SIZE", 5, minimum=1, maximum=25),
            "max_overflow": _bounded_int_env("DB_MAX_OVERFLOW", 10, minimum=0, maximum=25),
            "pool_timeout": _bounded_int_env(
                "DB_POOL_TIMEOUT_SECONDS", 30, minimum=1, maximum=120
            ),
        }

    options = {"connect_args": {"check_same_thread": False}}
    if database_url == "sqlite:///:memory:":
        from sqlalchemy.pool import StaticPool

        options["poolclass"] = StaticPool
    return options


def normalize_whatsapp_number(value: str | None) -> str:
    if not value:
        return ""
    digits = "".join(ch for ch in str(value) if ch.isdigit())
    if not digits:
        return ""
    if digits.startswith("54"):
        return digits
    return f"549{digits}"


def runtime_flags():
    is_production_env = os.environ.get("FLASK_ENV") == "production" or bool(os.environ.get("RENDER"))
    is_pytest_context = "pytest" in sys.modules or bool(os.environ.get("PYTEST_CURRENT_TEST"))
    return is_production_env, is_pytest_context


def configure_app(app):
    """Populate Flask config from environment while preserving legacy defaults."""
    is_production_env, is_pytest_context = runtime_flags()
    secret_key = os.environ.get("SECRET_KEY")
    if is_production_env and not is_pytest_context and not secret_key:
        raise RuntimeError("SECRET_KEY es obligatorio en produccion.")

    app.config["IS_PRODUCTION_ENV"] = is_production_env
    app.config["IS_PYTEST_CONTEXT"] = is_pytest_context

    critical_journal_url = (os.environ.get("CRITICAL_JOURNAL_DATABASE_URL") or "").strip()
    if is_production_env and not is_pytest_context and not critical_journal_url:
        raise RuntimeError(
            "CRITICAL_JOURNAL_DATABASE_URL es obligatorio en producción."
        )

    app.config["SECRET_KEY"] = secret_key or "stockarmobile-dev-secret"
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["REMEMBER_COOKIE_HTTPONLY"] = True
    app.config["WTF_CSRF_TIME_LIMIT"] = None
    # Flask/Werkzeug limita por defecto el tamaño de los datos multipart
    # procesados en memoria. Los endpoints de carga ya aplican sus propios
    # límites (por ejemplo, logos 3 MB y facturas 10 MB), por lo que el límite
    # global debe ser mayor para que puedan devolver sus errores controlados
    # en lugar de un 413 prematuro del parser.
    # Mantener un techo razonable para peticiones multipart/HTTP. Los
    # endpoints de carga aplican límites más estrictos por tipo de archivo.
    app.config["MAX_CONTENT_LENGTH"] = int(
        os.environ.get("MAX_CONTENT_LENGTH_BYTES", str(12 * 1024 * 1024))
    )
    app.config["MAX_FORM_MEMORY_SIZE"] = int(
        os.environ.get("MAX_FORM_MEMORY_SIZE_BYTES", str(12 * 1024 * 1024))
    )
    if is_production_env:
        app.config["SESSION_COOKIE_SECURE"] = True
        app.config["REMEMBER_COOKIE_SECURE"] = True
        app.config["PREFERRED_URL_SCHEME"] = "https"

    database_url = os.environ.get("DATABASE_URL", "sqlite:///stock_armobile.db")
    if database_url.startswith("postgres://"):
        database_url = database_url.replace("postgres://", "postgresql://", 1)
    app.config["SQLALCHEMY_DATABASE_URI"] = database_url
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = _sqlite_engine_options(database_url)

    app.config["SUPPORT_EMAIL"] = (os.environ.get("SUPPORT_EMAIL") or os.environ.get("LANDING_EMAIL") or "stockarmobile@gmail.com").strip()
    app.config["SUPPORT_WHATSAPP_DISPLAY"] = (os.environ.get("SUPPORT_WHATSAPP_DISPLAY") or os.environ.get("LANDING_WHATSAPP") or "3624-228396").strip()
    app.config["SUPPORT_WHATSAPP_NUMBER"] = (
        os.environ.get("SUPPORT_WHATSAPP_NUMBER")
        or normalize_whatsapp_number(app.config["SUPPORT_WHATSAPP_DISPLAY"])
        or "5493624228396"
    ).strip()
    app.config["SUPPORT_WHATSAPP_DISPLAY_2"] = (os.environ.get("SUPPORT_WHATSAPP_DISPLAY_2") or "+54 9 3644 819100").strip()
    app.config["SUPPORT_WHATSAPP_NUMBER_2"] = (
        os.environ.get("SUPPORT_WHATSAPP_NUMBER_2")
        or normalize_whatsapp_number(app.config["SUPPORT_WHATSAPP_DISPLAY_2"])
        or "5493644819100"
    ).strip()
    app.config["PASSWORD_RESET_TOKEN_TTL_MINUTES"] = int(os.environ.get("PASSWORD_RESET_TOKEN_TTL_MINUTES", "60"))
    app.config["SMTP_HOST"] = (os.environ.get("SMTP_HOST") or "").strip()
    app.config["SMTP_PORT"] = int(os.environ.get("SMTP_PORT") or "587")
    app.config["SMTP_USE_TLS"] = (os.environ.get("SMTP_USE_TLS") or "1").strip().lower() in {"1", "true", "yes", "on"}
    app.config["SMTP_USER"] = (os.environ.get("SMTP_USER") or "").strip()
    app.config["SMTP_PASSWORD"] = (os.environ.get("SMTP_PASSWORD") or "").strip()
    app.config["SMTP_FROM_EMAIL"] = (os.environ.get("SMTP_FROM_EMAIL") or app.config["SUPPORT_EMAIL"] or "no-reply@stockarmobile.com").strip()
    app.config["SAAS_MARKETING_SEND_ENABLED"] = (os.environ.get("SAAS_MARKETING_SEND_ENABLED") or "0").strip().lower() in {"1", "true", "yes", "on"}
    app.config["AI_MARKETING_SEND_ENABLED"] = (os.environ.get("AI_MARKETING_SEND_ENABLED") or "0").strip().lower() in {"1", "true", "yes", "on"}
    app.config["APP_URL"] = (os.environ.get("APP_URL") or "https://www.stockarmobile.com").strip().rstrip("/")
    app.config["PRODUCT_UPLOAD_DIR"] = (os.environ.get("PRODUCT_UPLOAD_DIR") or "").strip()
    app.config["INVOICE_UPLOAD_DIR"] = (os.environ.get("INVOICE_UPLOAD_DIR") or "").strip()
    app.config["BACKUP_UPLOAD_DIR"] = (os.environ.get("BACKUP_UPLOAD_DIR") or "").strip()
    # UI temporal: ocultar la configuración de WhatsApp del Vendedor IA hasta completar la verificación de Meta.
    app.config["WHATSAPP_VENDOR_UI_ENABLED"] = (os.environ.get("WHATSAPP_VENDOR_UI_ENABLED") or "0").strip().lower() in {"1", "true", "yes", "on"}
    app.config["COMPANY_PIN_SESSION_TTL_MINUTES"] = int(os.environ.get("COMPANY_PIN_SESSION_TTL_MINUTES", "30"))

    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
