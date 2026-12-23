"""Servicios de backup/restauracion por empresa para StockArmobile."""

from __future__ import annotations

import gzip
import io
import json
import os
import tempfile
import uuid
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import sqlalchemy as sa
from flask import current_app


class BackupService:
    CURRENT_SCHEMA_VERSION = 5
    SUPPORTED_SCHEMA_VERSIONS = {1, 2, 3, 4, 5}
    DEFAULT_MAX_COMPRESSED_BYTES = 5 * 1024 * 1024
    DEFAULT_MAX_UNCOMPRESSED_BYTES = 20 * 1024 * 1024
    PLAN_LIMITS = {
        "entrepreneur": 1,
        "business": 2,
        "premium": 3,
        "trial": 1,
    }
    # El primer backup mensual se programa el día 5 en todos los planes.
    # Se conserva la cantidad mensual de copias de cada nivel.
    PLAN_MONTHLY_SLOTS = {
        "trial": (5,),
        "entrepreneur": (5,),
        "business": (5, 15),
        "premium": (5, 10, 20),
    }

    COMPANY_FIELDS = [
        "id",
        "name",
        "legal_name",
        "address",
        "province",
        "city",
        "postal_code",
        "phone",
        "whatsapp",
        "contact_email",
        "website",
        "tax_id",
        "social_facebook",
        "social_instagram",
        "social_tiktok",
        "social_youtube",
        "social_linkedin",
        "payment_alias",
        "payment_cbu",
        "payment_cvu",
        "payment_qr_text",
        "payment_qr_url",
        "logo",
        "language",
        "timezone",
        "currency",
        "date_format",
        "numbering_format",
        "printer_settings_json",
        "preferences_json",
        "schedules_json",
    ]

    COMPANY_CORE_FIELDS = [
        "name",
        "legal_name",
        "address",
        "province",
        "city",
        "postal_code",
        "phone",
        "whatsapp",
        "contact_email",
        "website",
        "tax_id",
        "social_facebook",
        "social_instagram",
        "social_tiktok",
        "social_youtube",
        "social_linkedin",
        "payment_alias",
        "payment_cbu",
        "payment_cvu",
        "payment_qr_text",
        "payment_qr_url",
        "logo",
    ]

    COMPANY_GENERAL_FIELDS = [
        "language",
        "timezone",
        "currency",
        "date_format",
        "numbering_format",
        "printer_settings_json",
        "preferences_json",
        "schedules_json",
    ]

    FULL_RESTORE_SECTIONS = [
        "company",
        "general",
        "products",
        "inventory",
        "categories",
        "clients",
        "sales",
        "employees",
        "schedules",
    ]

    SECTION_LABELS = {
        "company": "Empresa",
        "general": "Configuración general",
        "products": "Productos",
        "inventory": "Inventario",
        "categories": "Categorías",
        "clients": "Clientes",
        "sales": "Ventas",
        "employees": "Empleados",
        "schedules": "Horarios",
    }

    BACKUP_MODELS = [
        "Product",
        "Client",
        "Supplier",
        "PurchaseOrder",
        "PurchaseItem",
        "Sale",
        "SaleItem",
        "CashRegister",
        "CashSession",
        "CashSessionEvent",
        "CashTransfer",
        "FinancialAccount",
        "FinancialAccountMovement",
        "CashMovement",
        "Expense",
        "User",
    ]

    @staticmethod
    def _plan_context(company_id: int):
        from services.plan_service import PlanService
        from services.subscription_service import SubscriptionService

        subscription = SubscriptionService.active_subscription_for_company(company_id)
        plan = getattr(subscription, "plan", None)
        if plan is None:
            plan = PlanService.get_plan(code="trial")
        plan_code = (getattr(plan, "code", None) or "trial").strip().lower()
        plan_name = getattr(plan, "name", None) or plan_code.title()
        limit = BackupService.PLAN_LIMITS.get(plan_code, 1)
        return {
            "code": plan_code,
            "name": plan_name,
            "limit": int(limit),
        }

    @staticmethod
    def monthly_backup_slots(plan_code: str):
        """Devuelve los días del mes reservados para backups automáticos."""
        normalized = str(plan_code or "trial").strip().lower()
        return BackupService.PLAN_MONTHLY_SLOTS.get(normalized, (5,))

    @staticmethod
    def automated_backup_due(company_id: int, *, day_of_month: int | None = None):
        """Indica si el backup automático de la empresa corresponde hoy."""
        plan = BackupService._plan_context(company_id)
        if day_of_month is None:
            day_of_month = datetime.utcnow().day
        return int(day_of_month) in BackupService.monthly_backup_slots(plan["code"])

    @staticmethod
    def _backup_root() -> Path:
        configured = str(current_app.config.get("BACKUP_UPLOAD_DIR") or "").strip()
        if configured:
            root = Path(configured)
        elif os.environ.get("RENDER"):
            root = Path("/var/data/stockarmobile/backups")
        else:
            root = Path(current_app.instance_path) / "backups"
        root.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                root.chmod(0o700)
            except Exception:
                current_app.logger.debug("No se pudo ajustar permisos de %s", root)
        return root

    @staticmethod
    def _company_dir(company_id: int) -> Path:
        path = BackupService._backup_root() / f"company_{int(company_id)}"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @staticmethod
    def _serialize_value(value):
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, Decimal):
            return str(value)
        return value

    @staticmethod
    def _system_version() -> str:
        try:
            version = current_app.config.get("APP_VERSION")
        except RuntimeError:
            version = None
        return (version or "1.0").strip()

    @staticmethod
    def _normalize_backup_payload(payload):
        if not isinstance(payload, dict):
            raise ValueError("Formato de backup invalido.")
        version = int(payload.get("schema_version") or payload.get("format_version") or 1)
        if version not in BackupService.SUPPORTED_SCHEMA_VERSIONS:
            raise ValueError("Version de backup no compatible.")
        if int(payload.get("company_id") or 0) <= 0:
            raise ValueError("El backup no contiene company_id valido.")
        return payload

    @staticmethod
    def _load_payload_from_bytes(raw_bytes: bytes):
        if not raw_bytes:
            raise ValueError("Archivo de backup vacio.")
        max_compressed = int(current_app.config.get("BACKUP_MAX_COMPRESSED_BYTES", BackupService.DEFAULT_MAX_COMPRESSED_BYTES) or BackupService.DEFAULT_MAX_COMPRESSED_BYTES)
        max_uncompressed = int(current_app.config.get("BACKUP_MAX_UNCOMPRESSED_BYTES", BackupService.DEFAULT_MAX_UNCOMPRESSED_BYTES) or BackupService.DEFAULT_MAX_UNCOMPRESSED_BYTES)
        if len(raw_bytes) > max_compressed:
            raise ValueError("El archivo de backup excede el tamaño permitido.")
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes)) as gz_file:
                decoded_bytes = gz_file.read(max_uncompressed + 1)
            if len(decoded_bytes) > max_uncompressed:
                raise ValueError("El backup descomprimido excede el tamaño permitido.")
            decoded = decoded_bytes.decode("utf-8")
        except ValueError:
            raise
        except (OSError, EOFError):
            try:
                if len(raw_bytes) > max_uncompressed:
                    raise ValueError("El archivo de backup excede el tamaño permitido.")
                decoded = raw_bytes.decode("utf-8")
            except ValueError:
                raise
            except Exception as exc:
                raise ValueError("No se pudo leer el archivo de backup.") from exc
        except Exception as exc:
            raise ValueError("No se pudo leer el archivo de backup.") from exc
        try:
            return BackupService._normalize_backup_payload(json.loads(decoded))
        except Exception as exc:
            raise ValueError("No se pudo leer el archivo de backup.") from exc

    @staticmethod
    def _encode_backup_payload(payload: dict) -> bytes:
        """Serialize a backup within the same limits used by the importer."""
        max_compressed = int(
            current_app.config.get(
                "BACKUP_MAX_COMPRESSED_BYTES",
                BackupService.DEFAULT_MAX_COMPRESSED_BYTES,
            )
            or BackupService.DEFAULT_MAX_COMPRESSED_BYTES
        )
        max_uncompressed = int(
            current_app.config.get(
                "BACKUP_MAX_UNCOMPRESSED_BYTES",
                BackupService.DEFAULT_MAX_UNCOMPRESSED_BYTES,
            )
            or BackupService.DEFAULT_MAX_UNCOMPRESSED_BYTES
        )
        raw_bytes = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(raw_bytes) > max_uncompressed:
            raise ValueError(
                "El backup supera el tamaño máximo del contenido sin comprimir; "
                "no se guardó una copia que no pudiera restaurarse."
            )
        compressed = gzip.compress(raw_bytes, mtime=0)
        if len(compressed) > max_compressed:
            raise ValueError(
                "El backup comprimido supera el tamaño máximo permitido; "
                "no se guardó una copia que no pudiera restaurarse."
            )
        return compressed

    @staticmethod
    def _section_counts(payload):
        products = payload.get("products") or []
        categories = {str(row.get("category") or "").strip() for row in products if str(row.get("category") or "").strip()}
        return {
            "products": len(products),
            "inventory": len(products),
            "categories": len(categories),
            "clients": len(payload.get("clients") or []),
            "sales": len(payload.get("sales") or []),
            "employees": len(payload.get("users") or []),
            "schedules": 1 if (payload.get("company") or {}).get("schedules_json") else 0,
        }

    @staticmethod
    def backup_summary_from_payload(payload):
        normalized = BackupService._normalize_backup_payload(payload)
        counts = BackupService._section_counts(normalized)
        company_payload = normalized.get("company") or {}
        return {
            "schema_version": int(normalized.get("schema_version") or 1),
            "system_version": (normalized.get("system_version") or normalized.get("app_version") or BackupService._system_version()),
            "company_id": int(normalized.get("company_id") or 0),
            "generated_at": normalized.get("generated_at"),
            "company_name": company_payload.get("name"),
            "products": counts["products"],
            "inventory": counts["inventory"],
            "categories": counts["categories"],
            "clients": counts["clients"],
            "sales": counts["sales"],
            "employees": counts["employees"],
            "schedules": counts["schedules"],
        }

    @staticmethod
    def summarize_backup(backup_log):
        payload = BackupService._load_payload(backup_log)
        summary = BackupService.backup_summary_from_payload(payload)
        summary.update({
            "backup_id": backup_log.id,
            "status": backup_log.status,
            "trigger_type": backup_log.trigger_type,
            "plan_code": backup_log.plan_code,
            "file_name": backup_log.file_name,
            "file_size_bytes": int(backup_log.file_size_bytes or 0),
            "created_at": backup_log.created_at,
            "restored_at": backup_log.restored_at,
            "detail": backup_log.detail,
            "source_company_id": int(backup_log.company_id or 0),
        })
        return summary

    @staticmethod
    def restore_section_options():
        return [
            {"key": "full", "label": "Restauración completa"},
            {"key": "products", "label": "Productos"},
            {"key": "inventory", "label": "Inventario"},
            {"key": "clients", "label": "Clientes"},
            {"key": "sales", "label": "Ventas"},
            {"key": "categories", "label": "Categorías"},
            {"key": "company", "label": "Empresa"},
            {"key": "employees", "label": "Empleados"},
            {"key": "schedules", "label": "Horarios"},
            {"key": "general", "label": "Configuración general"},
        ]

    @staticmethod
    def _normalize_sections(sections):
        requested = [str(section or "").strip().lower() for section in (sections or []) if str(section or "").strip()]
        if not requested or "full" in requested or "completa" in requested:
            return list(BackupService.FULL_RESTORE_SECTIONS)
        normalized = []
        for section in requested:
            if section in BackupService.SECTION_LABELS and section not in normalized:
                normalized.append(section)
        return normalized or list(BackupService.FULL_RESTORE_SECTIONS)

    @staticmethod
    def _row_lookup(rows):
        by_id = {}
        by_barcode = {}
        for row in rows or []:
            row_id = row.get("id")
            if row_id is not None:
                by_id[int(row_id)] = row
            barcode = str(row.get("barcode") or "").strip()
            if barcode:
                by_barcode[barcode] = row
        return by_id, by_barcode

    @staticmethod
    def _backup_file_name(company_id: int) -> str:
        timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
        return f"backup_company_{int(company_id)}_{timestamp}.json.gz"

    @staticmethod
    def _write_manual_backup(backup_dir: Path, company_id: int, payload: bytes) -> Path:
        base_name = BackupService._backup_file_name(company_id).removesuffix(".json.gz")
        temp_path = None
        published_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", prefix=".backup-", suffix=".tmp", dir=backup_dir, delete=False,
            ) as temp:
                temp_path = Path(temp.name)
                temp.write(payload)
                temp.flush()
                os.fsync(temp.fileno())
            if temp_path.read_bytes() != payload:
                raise OSError("El archivo temporal de backup está incompleto.")
            for _ in range(10):
                candidate = backup_dir / f"{base_name}_{uuid.uuid4().hex}.json.gz"
                try:
                    os.link(temp_path, candidate)
                except FileExistsError:
                    continue
                published_path = candidate
                break
            if published_path is None:
                raise FileExistsError("No se pudo reservar un nombre único para el backup.")
            directory_fd = os.open(backup_dir, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            return published_path
        except Exception:
            if published_path is not None:
                published_path.unlink(missing_ok=True)
            raise
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    @staticmethod
    def _defer_retention_files(session, paths):
        if not paths:
            return
        key = "_backup_retention_files"
        if key not in session.info:
            session.info[key] = {}

            def after_commit(current_session):
                transaction = current_session.get_nested_transaction() or current_session.get_transaction()
                pending = current_session.info[key]
                committed = pending.pop(transaction, set())
                if transaction.parent is not None:
                    pending.setdefault(transaction.parent, set()).update(committed)
                    return
                for path in committed:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        current_app.logger.exception("No se pudo eliminar un backup fuera de retención.")

            def after_rollback(current_session):
                transaction = current_session.get_nested_transaction() or current_session.get_transaction()
                current_session.info[key].pop(transaction, None)

            sa.event.listen(session, "after_commit", after_commit)
            sa.event.listen(session, "after_rollback", after_rollback)

        transaction = session.get_nested_transaction() or session.get_transaction()
        if transaction is None:
            raise RuntimeError("No hay transacción activa para la retención de backups.")
        session.info[key].setdefault(transaction, set()).update(paths)

    @staticmethod
    def _sequence_reset_values(max_value):
        """Return valid PostgreSQL setval arguments, including for empty tables."""
        try:
            current_max = int(max_value or 0)
        except (TypeError, ValueError, OverflowError):
            current_max = 0
        return (current_max, True) if current_max > 0 else (1, False)

    @staticmethod
    def _sync_sequences(models):
        from app import db

        if db.engine.dialect.name != "postgresql":
            return
        for model in models:
            mapper = sa.inspect(model)
            if not mapper.primary_key:
                continue
            pk_column = mapper.primary_key[0]
            sequence_name = db.session.execute(
                sa.text("SELECT pg_get_serial_sequence(:table_name, :column_name)"),
                {"table_name": model.__tablename__, "column_name": pk_column.name},
            ).scalar()
            if not sequence_name:
                continue
            max_value = db.session.execute(
                sa.select(sa.func.coalesce(sa.func.max(pk_column), 0)).select_from(model.__table__)
            ).scalar() or 0
            reset_value, is_called = BackupService._sequence_reset_values(max_value)
            db.session.execute(
                sa.text("SELECT setval(:sequence_name, :max_value, :is_called)"),
                {
                    "sequence_name": sequence_name,
                    "max_value": reset_value,
                    "is_called": is_called,
                },
            )

    @staticmethod
    def _deserialize_for_column(column, value):
        if value is None:
            return None
        col_type = column.type
        if isinstance(col_type, sa.DateTime):
            if isinstance(value, str):
                return datetime.fromisoformat(value)
            return value
        if isinstance(col_type, sa.Date):
            if isinstance(value, str):
                return date.fromisoformat(value)
            return value
        if isinstance(col_type, (sa.Numeric, sa.DECIMAL)):
            return Decimal(str(value))
        if isinstance(col_type, sa.Integer):
            return int(value)
        if isinstance(col_type, sa.BigInteger):
            return int(value)
        if isinstance(col_type, sa.Float):
            return float(value)
        if isinstance(col_type, sa.Boolean):
            return bool(value)
        return value

    @staticmethod
    def _row_to_dict(row, allowed_fields=None):
        mapper = sa.inspect(row.__class__)
        payload = {}
        allowed = set(allowed_fields or []) if allowed_fields else None
        for column in mapper.columns:
            name = column.name
            if allowed is not None and name not in allowed:
                continue
            payload[name] = BackupService._serialize_value(getattr(row, name))
        return payload

    @staticmethod
    def _payload_for_company(company_id: int):
        from app import (
            BranchStock,
            BranchStockMovement,
            BranchStockTransfer,
            CashMovement,
            CashRegister,
            CashSession,
            CashSessionEvent,
            CashTransfer,
            FinancialAccount,
            FinancialAccountMovement,
            Client,
            Company,
            Expense,
            Product,
            PurchaseItem,
            PurchaseOrder,
            Sale,
            SaleItem,
            Supplier,
            User,
            CompanyMembership,
        )
        import app as stock_app
        from stockarmobile.supplier_purchase_payments import PurchasePaymentDetail

        company = Company.query.filter_by(id=company_id).first_or_404()

        from stockarmobile.company_memberships import get_company_users
        users = get_company_users(company_id)
        company_memberships = (
            CompanyMembership.query.filter(
                CompanyMembership.company_id == company_id,
                CompanyMembership.status.in_(["active", "revoked"]),
            )
            .order_by(CompanyMembership.user_id.asc())
            .all()
        )
        products = Product.query.filter_by(company_id=company_id).order_by(Product.id.asc()).all()
        branch_stock_rows = BranchStock.query.filter_by(company_id=company_id).order_by(
            BranchStock.branch_id.asc(), BranchStock.product_id.asc()
        ).all()
        branch_stock_movements = BranchStockMovement.query.filter_by(company_id=company_id).order_by(
            BranchStockMovement.id.asc()
        ).all()
        branch_stock_transfers = BranchStockTransfer.query.filter_by(company_id=company_id).order_by(
            BranchStockTransfer.id.asc()
        ).all()
        clients = Client.query.filter_by(company_id=company_id).order_by(Client.id.asc()).all()
        suppliers = Supplier.query.filter_by(company_id=company_id).order_by(Supplier.id.asc()).all()

        purchase_orders = PurchaseOrder.query.filter_by(company_id=company_id).order_by(PurchaseOrder.id.asc()).all()
        purchase_order_ids = [row.id for row in purchase_orders]
        purchase_items = []
        if purchase_order_ids:
            purchase_items = (
                PurchaseItem.query.filter(PurchaseItem.purchase_order_id.in_(purchase_order_ids))
                .order_by(PurchaseItem.id.asc())
                .all()
            )

        purchase_payment_details = []
        if purchase_order_ids:
            purchase_payment_details = (
                PurchasePaymentDetail.query.filter(
                    PurchasePaymentDetail.company_id == company_id,
                    PurchasePaymentDetail.purchase_order_id.in_(purchase_order_ids),
                )
                .order_by(PurchasePaymentDetail.id.asc())
                .all()
            )

        sales = Sale.query.filter_by(company_id=company_id).order_by(Sale.id.asc()).all()
        sale_ids = [row.id for row in sales]
        sale_items = []
        if sale_ids:
            sale_items = (
                SaleItem.query.filter(SaleItem.sale_id.in_(sale_ids))
                .order_by(SaleItem.id.asc())
                .all()
            )

        cash_registers = CashRegister.query.filter_by(company_id=company_id).order_by(CashRegister.id.asc()).all()
        cash_sessions = CashSession.query.filter_by(company_id=company_id).order_by(CashSession.id.asc()).all()
        cash_session_events = CashSessionEvent.query.filter_by(company_id=company_id).order_by(CashSessionEvent.id.asc()).all()
        cash_transfers = CashTransfer.query.filter_by(company_id=company_id).order_by(CashTransfer.id.asc()).all()
        financial_accounts = FinancialAccount.query.filter_by(company_id=company_id).order_by(FinancialAccount.id.asc()).all()
        financial_account_movements = FinancialAccountMovement.query.filter_by(company_id=company_id).order_by(FinancialAccountMovement.id.asc()).all()
        cash_movements = CashMovement.query.filter_by(company_id=company_id).order_by(CashMovement.id.asc()).all()
        expenses = Expense.query.filter_by(company_id=company_id).order_by(Expense.id.asc()).all()
        categories = sorted({(product.category or "").strip() for product in products if (product.category or "").strip()})
        critical_operations = stock_app.critical_journal_store.rows_for_company(company_id)
        base_payload = {
            "company": BackupService._row_to_dict(company, allowed_fields=BackupService.COMPANY_FIELDS),
            "users": [BackupService._row_to_dict(row, allowed_fields=(
                "id", "username", "email", "first_name", "last_name",
                "avatar_url", "company_id", "created_at",
            )) for row in users],
            "products": [BackupService._row_to_dict(row) for row in products],
            "clients": [BackupService._row_to_dict(row) for row in clients],
            "sales": [BackupService._row_to_dict(row) for row in sales],
        }

        return {
            "schema_version": BackupService.CURRENT_SCHEMA_VERSION,
            "system_version": BackupService._system_version(),
            "generated_at": datetime.utcnow().isoformat(),
            "company_id": company_id,
            "company": base_payload["company"],
            "users": base_payload["users"],
            "company_memberships": [
                BackupService._row_to_dict(row, allowed_fields=(
                    "user_id", "company_id", "role", "permissions_json",
                    "active", "status", "accepted_at", "created_at",
                ))
                for row in company_memberships
            ],
            "products": base_payload["products"],
            "branch_stock": [BackupService._row_to_dict(row) for row in branch_stock_rows],
            "branch_stock_movements": [BackupService._row_to_dict(row) for row in branch_stock_movements],
            "branch_stock_transfers": [BackupService._row_to_dict(row) for row in branch_stock_transfers],
            "categories": categories,
            "clients": [BackupService._row_to_dict(row) for row in clients],
            "suppliers": [BackupService._row_to_dict(row) for row in suppliers],
            "purchase_orders": [BackupService._row_to_dict(row) for row in purchase_orders],
            "purchase_items": [BackupService._row_to_dict(row) for row in purchase_items],
            "purchase_payment_details": [BackupService._row_to_dict(row) for row in purchase_payment_details],
            "sales": [BackupService._row_to_dict(row) for row in sales],
            "sale_items": [BackupService._row_to_dict(row) for row in sale_items],
            "cash_registers": [BackupService._row_to_dict(row) for row in cash_registers],
            "cash_sessions": [BackupService._row_to_dict(row) for row in cash_sessions],
            "cash_session_events": [BackupService._row_to_dict(row) for row in cash_session_events],
            "cash_transfers": [BackupService._row_to_dict(row) for row in cash_transfers],
            "financial_accounts": [BackupService._row_to_dict(row) for row in financial_accounts],
            "financial_account_movements": [BackupService._row_to_dict(row) for row in financial_account_movements],
            "cash_movements": [BackupService._row_to_dict(row) for row in cash_movements],
            "expenses": [BackupService._row_to_dict(row) for row in expenses],
            "critical_operation_journal": [
                {
                    key: BackupService._serialize_value(value)
                    for key, value in row.items()
                }
                for row in critical_operations
            ],
            "section_counts": BackupService._section_counts(base_payload | {"categories": categories}),
        }

    @staticmethod
    def _deserialize_rows(model, rows):
        mapper = sa.inspect(model)
        columns = {column.name: column for column in mapper.columns}
        result = []
        for row in rows:
            payload = {}
            for key, value in row.items():
                column = columns.get(key)
                if column is None:
                    continue
                payload[key] = BackupService._deserialize_for_column(column, value)
            result.append(payload)
        return result

    @staticmethod
    def _validate_backup_tenant_scope(payload, expected_company_id: int):
        """Rechaza filas de otros tenants y relaciones cruzadas antes de importar/restaurar."""
        if not isinstance(payload, dict):
            raise ValueError("Formato de backup invalido.")
        if isinstance(expected_company_id, bool):
            raise ValueError("Empresa de destino invalida.")
        try:
            expected_company_id = int(expected_company_id)
            payload_company_id = payload.get("company_id")
            if isinstance(payload_company_id, bool):
                raise ValueError
            payload_company_id = int(payload_company_id)
        except (TypeError, ValueError):
            raise ValueError("El backup no contiene company_id valido.") from None
        if expected_company_id <= 0 or payload_company_id != expected_company_id:
            raise ValueError("El backup no corresponde a la empresa seleccionada.")

        tenant_sections = (
            "users",
            "company_memberships",
            "products",
            "clients",
            "suppliers",
            "purchase_orders",
            "purchase_payment_details",
            "sales",
            "cash_registers",
            "cash_sessions",
            "cash_session_events",
            "cash_transfers",
            "financial_accounts",
            "financial_account_movements",
            "cash_movements",
            "expenses",
            "branch_stock",
            "branch_stock_movements",
            "branch_stock_transfers",
        )
        row_sections = tenant_sections + ("sale_items", "purchase_items")
        for section in row_sections:
            rows = payload.get(section)
            if rows is None:
                continue
            if not isinstance(rows, list):
                raise ValueError(f"La seccion {section} del backup tiene un formato invalido.")
            for row_number, row in enumerate(rows, start=1):
                if not isinstance(row, dict):
                    raise ValueError(f"La fila {row_number} de {section} no es valida.")
                if section in tenant_sections:
                    row_company_id = row.get("company_id")
                    if isinstance(row_company_id, bool) or row_company_id is None:
                        raise ValueError(
                            f"La fila {row_number} de {section} no identifica su empresa."
                        )
                    try:
                        row_company_id = int(row_company_id)
                    except (TypeError, ValueError):
                        raise ValueError(
                            f"La fila {row_number} de {section} tiene una empresa invalida."
                        ) from None
                    if row_company_id != expected_company_id:
                        raise ValueError(
                            f"El backup contiene registros de otra empresa en {section}."
                        )
                if section == "users" and str(row.get("role") or "").strip().lower() == "superadmin":
                    raise ValueError("El backup de una empresa no puede restaurar usuarios superadmin.")

        # Los registros hijos no tienen company_id propio: sus referencias deben
        # apuntar a registros incluidos en el mismo backup del tenant.
        relationships = (
            ("products", "supplier_id", "suppliers"),
            ("company_memberships", "user_id", "users"),
            ("sales", "client_id", "clients"),
            ("sales", "cash_session_id", "cash_sessions"),
            ("cash_sessions", "cash_register_id", "cash_registers"),
            ("cash_session_events", "cash_session_id", "cash_sessions"),
            ("cash_transfers", "source_register_id", "cash_registers"),
            ("cash_transfers", "target_register_id", "cash_registers"),
            ("cash_transfers", "source_session_id", "cash_sessions"),
            ("financial_account_movements", "account_id", "financial_accounts"),
            ("expenses", "cash_session_id", "cash_sessions"),
            ("cash_movements", "cash_transfer_id", "cash_transfers"),
            ("sale_items", "sale_id", "sales"),
            ("sale_items", "product_id", "products"),
            ("purchase_orders", "supplier_id", "suppliers"),
            ("purchase_items", "purchase_order_id", "purchase_orders"),
            ("purchase_items", "product_id", "products"),
            ("purchase_payment_details", "purchase_order_id", "purchase_orders"),
            ("cash_movements", "session_id", "cash_sessions"),
            ("cash_movements", "sale_id", "sales"),
        )
        for source_section, foreign_key, target_section in relationships:
            if source_section not in payload or target_section not in payload:
                continue
            source_rows = payload.get(source_section) or []
            target_rows = payload.get(target_section) or []
            target_ids = set()
            for target_row in target_rows:
                if isinstance(target_row, dict) and target_row.get("id") is not None:
                    target_id = target_row.get("id")
                    try:
                        if isinstance(target_id, bool):
                            raise ValueError
                        target_ids.add(int(target_id))
                    except (TypeError, ValueError):
                        raise ValueError(
                            f"El backup contiene un identificador invalido en {target_section}."
                        ) from None
            for row_number, row in enumerate(source_rows, start=1):
                foreign_id = row.get(foreign_key)
                if foreign_id is None:
                    continue
                try:
                    if isinstance(foreign_id, bool):
                        raise ValueError
                    foreign_id = int(foreign_id)
                except (TypeError, ValueError):
                    raise ValueError(
                        f"Referencia invalida {foreign_key} en {source_section}, fila {row_number}."
                    ) from None
                if foreign_id not in target_ids:
                    raise ValueError(
                        f"El backup contiene una referencia fuera de sus datos en "
                        f"{source_section}.{foreign_key}."
                    )

    @staticmethod
    def plan_limit_status(company_id: int):
        from app import BackupLog

        plan = BackupService._plan_context(company_id)
        active_count = BackupLog.query.filter(BackupLog.company_id == company_id, BackupLog.status.in_(["ready", "restored"])).count()
        return {
            "plan_code": plan["code"],
            "plan_name": plan["name"],
            "limit": plan["limit"],
            "count": active_count,
            "remaining": max(plan["limit"] - active_count, 0),
        }

    @staticmethod
    def create_manual_backup(company_id: int, *, user_id: int | None, trigger_type: str = "manual"):
        from app import BackupLog, Company, db

        company = db.session.query(Company).filter_by(id=company_id).with_for_update().first()
        if company is None:
            raise ValueError("No se encontró la empresa del backup.")

        plan = BackupService._plan_context(company_id)
        backup_dir = BackupService._company_dir(company_id)

        payload = BackupService._payload_for_company(company_id)
        compressed_payload = BackupService._encode_backup_payload(payload)
        backup_path = BackupService._write_manual_backup(backup_dir, company_id, compressed_payload)
        file_name = backup_path.name

        size_bytes = len(compressed_payload)
        backup = BackupLog(
            company_id=company_id,
            status="ready",
            trigger_type=trigger_type,
            plan_code=plan["code"],
            file_name=file_name,
            file_size_bytes=size_bytes,
            path=str(backup_path),
            created_by_user_id=user_id,
            is_automated=(trigger_type != "manual"),
            metadata_json=json.dumps({"company_id": company_id, "plan": plan["code"], "schema_version": payload["schema_version"], "system_version": payload["system_version"]}),
            detail="Backup creado correctamente.",
        )
        try:
            db.session.add(backup)
            db.session.flush()
        except Exception:
            try:
                backup_path.unlink(missing_ok=True)
            except OSError:
                current_app.logger.exception("No se pudo eliminar el archivo de backup tras fallar su registro.")
            raise

        # Limite por plan: elimina automaticamente el mas antiguo.
        backups = (
            BackupLog.query.filter_by(company_id=company_id)
            .order_by(BackupLog.created_at.desc(), BackupLog.id.desc())
            .all()
        )
        if len(backups) > plan["limit"]:
            retained_paths = {row.path for row in backups[:plan["limit"]] if row.path}
            stale_paths = set()
            for stale in backups[plan["limit"] :]:
                if stale.path and stale.path not in retained_paths:
                    stale_paths.add(Path(stale.path))
                db.session.delete(stale)
            BackupService._defer_retention_files(db.session(), stale_paths)

        return backup, plan

    @staticmethod
    def import_backup_file(*, company_id: int, file_storage, created_by_user_id: int | None, trigger_type: str = "imported"):
        from app import BackupLog, db

        raw_bytes = file_storage.read()
        max_compressed = int(current_app.config.get("BACKUP_MAX_COMPRESSED_BYTES", BackupService.DEFAULT_MAX_COMPRESSED_BYTES) or BackupService.DEFAULT_MAX_COMPRESSED_BYTES)
        if len(raw_bytes) > max_compressed:
            raise ValueError("El archivo de backup excede el tamaño permitido.")
        payload = BackupService._load_payload_from_bytes(raw_bytes)
        BackupService._validate_backup_tenant_scope(payload, company_id)

        plan = BackupService._plan_context(company_id)
        backup_dir = BackupService._company_dir(company_id)
        file_name = BackupService._backup_file_name(company_id)
        backup_path = backup_dir / file_name
        compressed_payload = BackupService._encode_backup_payload(payload)
        backup_path.write_bytes(compressed_payload)

        backup = BackupLog(
            company_id=company_id,
            status="ready",
            trigger_type=trigger_type,
            plan_code=plan["code"],
            file_name=file_name,
            file_size_bytes=backup_path.stat().st_size if backup_path.exists() else len(raw_bytes),
            path=str(backup_path),
            created_by_user_id=created_by_user_id,
            is_automated=False,
            metadata_json=json.dumps({
                "company_id": company_id,
                "plan": plan["code"],
                "schema_version": payload.get("schema_version", 1),
                "system_version": payload.get("system_version", BackupService._system_version()),
                "imported_from": getattr(file_storage, "filename", None),
            }),
            detail="Backup importado correctamente.",
        )
        db.session.add(backup)
        db.session.flush()

        backups = (
            BackupLog.query.filter_by(company_id=company_id)
            .order_by(BackupLog.created_at.desc(), BackupLog.id.desc())
            .all()
        )
        if len(backups) > plan["limit"]:
            for stale in backups[plan["limit"] :]:
                try:
                    stale_path = Path(stale.path or "")
                    if stale_path.exists():
                        stale_path.unlink()
                except Exception:
                    current_app.logger.warning("No se pudo eliminar archivo de backup antiguo id=%s", stale.id)
                db.session.delete(stale)

        return backup, plan, payload

    @staticmethod
    def _load_payload(backup_log):
        backup_path = BackupService.backup_download_path(backup_log)
        if not backup_path.exists():
            raise FileNotFoundError("No existe el archivo de backup.")
        with backup_path.open("rb") as file_handle:
            payload = BackupService._load_payload_from_bytes(file_handle.read())
        BackupService._validate_backup_tenant_scope(payload, int(backup_log.company_id or 0))
        return payload

    @staticmethod
    def _preserve_ai_entitlement_preferences(*, current_raw, restored_raw):
        """Restore operational preferences without granting paid AI access.

        An imported backup can be older or user-controlled. The current tenant's
        ai_agent subscription and channel configuration are not restored from it.
        If no current AI entitlement exists, remove the incoming subsection rather
        than treating historical backup data as authority to grant one.
        """
        def _as_dict(raw):
            if isinstance(raw, dict):
                return dict(raw)
            if not isinstance(raw, str) or not raw.strip():
                return {}
            try:
                value = json.loads(raw)
            except (TypeError, ValueError):
                return {}
            return value if isinstance(value, dict) else {}

        current = _as_dict(current_raw)
        restored = _as_dict(restored_raw)

        def _is_entitlement_key(key):
            normalized = str(key or "").strip().lower()
            reserved = {
                "ai_agent", "crm", "crm_enabled", "crm_access", "crm_allowed",
                "internal_channel", "features", "feature_flags", "modules",
                "entitlements", "permissions", "module_permissions", "plan",
                "plan_code", "subscription", "commercial_plan",
                "commercial_promotions", "pricing_controller", "ai_access",
            }
            return (
                normalized in reserved
                or "entitlement" in normalized
                or "permission" in normalized
                or "crm" in normalized
                or normalized.endswith("_module_enabled")
                or normalized.endswith("_feature_enabled")
                or normalized.endswith("_feature_allowed")
                or normalized.endswith("_plan_code")
            )

        # Preserve all entitlement/control keys that exist today, and discard
        # entitlement-looking keys introduced only by the untrusted backup. This
        # covers CRM/module toggles as well as the nested AI subscription block.
        reserved_keys = {
            key for key in set(current) | set(restored)
            if _is_entitlement_key(key)
        }
        for key in reserved_keys:
            if key in current:
                restored[key] = current[key]
            else:
                restored.pop(key, None)

        return json.dumps(restored, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def _restore_product_subset(current_products, backup_rows, fields):
        backup_by_id, backup_by_barcode = BackupService._row_lookup(backup_rows)
        for product in current_products:
            payload = backup_by_id.get(int(product.id)) or backup_by_barcode.get(str(product.barcode or "").strip())
            if not payload:
                continue
            mapper = sa.inspect(product.__class__)
            for field in fields:
                if field in payload and field in mapper.columns:
                    setattr(product, field, BackupService._deserialize_for_column(mapper.columns[field], payload.get(field)))

    @staticmethod
    def _restore_branch_inventory(*, company_id: int, payload, product_id_map=None):
        """Restore per-branch balances while preserving tenant-owned branch records.

        Backups created before multisucursal did not carry branch_stock. For those
        snapshots the legacy Product.stock is restored into Casa central, and
        other branches are set to zero rather than silently duplicating inventory.
        """
        from decimal import Decimal, InvalidOperation
        from app import Branch, BranchStock, BranchStockMovement, BranchStockTransfer, Product, User, db

        company_id = int(company_id)
        product_id_map = {int(key): int(value) for key, value in (product_id_map or {}).items()}
        products = {
            int(row.id): row
            for row in Product.query.filter_by(company_id=company_id).all()
        }
        branches = {
            int(row.id): row
            for row in Branch.query.filter_by(company_id=company_id).all()
        }
        default_branch = next((row for row in branches.values() if row.is_default and row.active), None)
        if default_branch is None:
            # Older tenants and pre-multibranch backups may be restored before a
            # branch row exists. Ensure one usable Casa central so a valid legacy
            # Product.stock snapshot can be restored without duplicating stock.
            default_branch = next(
                (row for row in branches.values() if str(row.code or "").upper() == "CASA-CENTRAL"),
                None,
            )
            if default_branch is None:
                default_branch = Branch(
                    company_id=company_id,
                    name="Casa central",
                    code="CASA-CENTRAL",
                    active=True,
                    is_default=True,
                )
                db.session.add(default_branch)
                db.session.flush()
                branches[int(default_branch.id)] = default_branch
            else:
                default_branch.active = True
                default_branch.is_default = True

        has_branch_snapshot = isinstance(payload, dict) and "branch_stock" in payload
        snapshot_rows = (payload.get("branch_stock") or []) if has_branch_snapshot else []
        if not isinstance(snapshot_rows, list):
            raise ValueError("El respaldo contiene saldos de sucursal inválidos.")

        current_rows = BranchStock.query.filter_by(company_id=company_id).all()
        rows_by_key = {
            (int(row.branch_id), int(row.product_id)): row
            for row in current_rows
        }
        for row in current_rows:
            row.stock = Decimal("0.000")
            row.reserved_stock = Decimal("0.000")

        if has_branch_snapshot:
            for raw in snapshot_rows:
                if not isinstance(raw, dict):
                    raise ValueError("El respaldo contiene un saldo de sucursal inválido.")
                try:
                    row_company_id = int(raw.get("company_id") or company_id)
                    branch_id = int(raw.get("branch_id"))
                    source_product_id = int(raw.get("product_id"))
                    product_id = product_id_map.get(source_product_id, source_product_id)
                    stock = Decimal(str(raw.get("stock") or 0))
                    minimum = Decimal(str(raw.get("min_stock") or 0))
                    reserved = Decimal(str(raw.get("reserved_stock") or 0))
                except (TypeError, ValueError, InvalidOperation):
                    raise ValueError("El respaldo contiene cantidades de stock inválidas.") from None
                if row_company_id != company_id:
                    raise ValueError("El saldo de sucursal pertenece a otra empresa.")
                if branch_id not in branches or product_id not in products:
                    raise ValueError("El respaldo contiene una sucursal o producto fuera de la empresa.")
                if not stock.is_finite() or not minimum.is_finite() or not reserved.is_finite():
                    raise ValueError("El respaldo contiene cantidades de stock no finitas.")
                if stock < 0 or minimum < 0 or reserved < 0 or reserved > stock:
                    raise ValueError("El respaldo contiene cantidades de stock inconsistentes.")
                key = (branch_id, product_id)
                row = rows_by_key.get(key)
                if row is None:
                    row = BranchStock(
                        company_id=company_id,
                        branch_id=branch_id,
                        product_id=product_id,
                        stock=Decimal("0.000"),
                        min_stock=Decimal("0.000"),
                        reserved_stock=Decimal("0.000"),
                    )
                    db.session.add(row)
                    rows_by_key[key] = row
                row.stock = stock
                row.min_stock = minimum
                row.reserved_stock = reserved
        else:
            # Compatibility path for backups produced before branch stock existed.
            for product in products.values():
                key = (int(default_branch.id), int(product.id))
                row = rows_by_key.get(key)
                if row is None:
                    row = BranchStock(
                        company_id=company_id,
                        branch_id=int(default_branch.id),
                        product_id=int(product.id),
                        stock=Decimal("0.000"),
                        min_stock=Decimal("0.000"),
                        reserved_stock=Decimal("0.000"),
                    )
                    db.session.add(row)
                    rows_by_key[key] = row
                legacy_stock = Decimal(str(product.stock or 0))
                legacy_minimum = Decimal(str(product.min_stock or 0))
                if not legacy_stock.is_finite() or legacy_stock < 0:
                    raise ValueError("El respaldo contiene stock histórico inválido.")
                row.stock = legacy_stock
                row.min_stock = legacy_minimum
                row.reserved_stock = Decimal("0.000")

        if has_branch_snapshot:
            # Product.stock remains the company-wide aggregate for compatibility.
            # Some legacy imports and older code paths update that aggregate without
            # writing BranchStock. On restore, preserve the balances of secondary
            # branches and reconcile only Casa central to the restored aggregate.
            for product in products.values():
                product_id = int(product.id)
                try:
                    aggregate_stock = Decimal(str(product.stock or 0))
                except (TypeError, ValueError, InvalidOperation):
                    raise ValueError("El respaldo contiene stock agregado inválido.") from None
                if not aggregate_stock.is_finite() or aggregate_stock < 0:
                    raise ValueError("El respaldo contiene stock agregado inválido.")

                secondary_stock = sum(
                    (row.stock or Decimal("0.000"))
                    for (branch_id, row_product_id), row in rows_by_key.items()
                    if row_product_id == product_id and branch_id != int(default_branch.id)
                )
                central_key = (int(default_branch.id), product_id)
                central_row = rows_by_key.get(central_key)
                if central_row is None:
                    central_row = BranchStock(
                        company_id=company_id,
                        branch_id=int(default_branch.id),
                        product_id=product_id,
                        stock=Decimal("0.000"),
                        min_stock=Decimal("0.000"),
                        reserved_stock=Decimal("0.000"),
                    )
                    db.session.add(central_row)
                    rows_by_key[central_key] = central_row

                central_target = max(Decimal("0.000"), aggregate_stock - secondary_stock)
                # Never restore a central balance below an already reserved amount.
                central_row.stock = max(central_target, central_row.reserved_stock or Decimal("0.000"))

        # Keep the legacy aggregate as the sum of all physical locations.
        totals = db.session.query(
            BranchStock.product_id,
            db.func.coalesce(db.func.sum(BranchStock.stock), 0),
        ).filter(BranchStock.company_id == company_id).group_by(BranchStock.product_id).all()
        total_by_product = {int(product_id): Decimal(str(total or 0)) for product_id, total in totals}
        for product in products.values():
            product.stock = float(total_by_product.get(int(product.id), Decimal("0.000")))

        # Replace the movement/transfer ledger along with the restored balances.
        # Backups created before multisucursal omit these collections and leave
        # the existing ledger untouched for backwards compatibility.
        has_history_snapshot = (
            isinstance(payload, dict)
            and "branch_stock_movements" in payload
            and "branch_stock_transfers" in payload
        )
        if not has_history_snapshot:
            # Older snapshots cannot describe the branch-aware movement ledger.
            # Clear post-snapshot history rather than leave entries that disagree
            # with the restored aggregate/central inventory.
            BranchStockMovement.query.filter_by(company_id=company_id).delete(synchronize_session=False)
            BranchStockTransfer.query.filter_by(company_id=company_id).delete(synchronize_session=False)
            db.session.flush()
        else:
            raw_movements = payload.get("branch_stock_movements") or []
            raw_transfers = payload.get("branch_stock_transfers") or []
            if not isinstance(raw_movements, list) or not isinstance(raw_transfers, list):
                raise ValueError("El respaldo contiene historiales de sucursal inválidos.")

            BranchStockMovement.query.filter_by(company_id=company_id).delete(synchronize_session=False)
            BranchStockTransfer.query.filter_by(company_id=company_id).delete(synchronize_session=False)
            db.session.flush()

            transfer_id_map = {}
            for raw in raw_transfers:
                if not isinstance(raw, dict):
                    raise ValueError("El respaldo contiene una transferencia inválida.")
                try:
                    row_company = int(raw.get("company_id") or company_id)
                    source_branch_id = int(raw.get("source_branch_id"))
                    target_branch_id = int(raw.get("target_branch_id"))
                    source_product_id = int(raw.get("product_id"))
                    product_id = product_id_map.get(source_product_id, source_product_id)
                    quantity = Decimal(str(raw.get("quantity") or 0))
                except (TypeError, ValueError, InvalidOperation):
                    raise ValueError("El respaldo contiene datos de transferencia inválidos.") from None
                if row_company != company_id or source_branch_id not in branches or target_branch_id not in branches:
                    raise ValueError("La transferencia pertenece a otra empresa o sucursal.")
                if source_branch_id == target_branch_id or product_id not in products or not quantity.is_finite() or quantity <= 0:
                    raise ValueError("El respaldo contiene una transferencia inconsistente.")
                candidate = BackupService._deserialize_rows(BranchStockTransfer, [raw])[0]
                incoming_id = candidate.get("id")
                if incoming_id is not None and db.session.get(BranchStockTransfer, int(incoming_id)) is not None:
                    candidate.pop("id", None)
                candidate["company_id"] = company_id
                candidate["source_branch_id"] = source_branch_id
                candidate["target_branch_id"] = target_branch_id
                candidate["product_id"] = product_id
                candidate["quantity"] = quantity
                created_by = candidate.get("created_by_user_id")
                if created_by is not None and User.query.filter_by(id=int(created_by), company_id=company_id).first() is None:
                    candidate["created_by_user_id"] = None
                transfer = BranchStockTransfer(**candidate)
                db.session.add(transfer)
                db.session.flush()
                if incoming_id is not None:
                    transfer_id_map[int(incoming_id)] = int(transfer.id)

            for raw in raw_movements:
                if not isinstance(raw, dict):
                    raise ValueError("El respaldo contiene un movimiento inválido.")
                try:
                    row_company = int(raw.get("company_id") or company_id)
                    branch_id = int(raw.get("branch_id"))
                    source_product_id = int(raw.get("product_id"))
                    product_id = product_id_map.get(source_product_id, source_product_id)
                    delta = Decimal(str(raw.get("quantity_delta") or 0))
                    stock_after = Decimal(str(raw.get("stock_after") or 0))
                except (TypeError, ValueError, InvalidOperation):
                    raise ValueError("El respaldo contiene un movimiento de inventario inválido.") from None
                if row_company != company_id or branch_id not in branches or product_id not in products:
                    raise ValueError("El movimiento pertenece a otra empresa, sucursal o producto.")
                if not delta.is_finite() or not stock_after.is_finite() or stock_after < 0:
                    raise ValueError("El respaldo contiene cantidades de movimiento inconsistentes.")
                candidate = BackupService._deserialize_rows(BranchStockMovement, [raw])[0]
                incoming_id = candidate.get("id")
                if incoming_id is not None and db.session.get(BranchStockMovement, int(incoming_id)) is not None:
                    candidate.pop("id", None)
                candidate["company_id"] = company_id
                candidate["branch_id"] = branch_id
                candidate["product_id"] = product_id
                candidate["quantity_delta"] = delta
                candidate["stock_after"] = stock_after
                if str(candidate.get("source_type") or "") == "branch_transfer" and candidate.get("source_id") is not None:
                    candidate["source_id"] = transfer_id_map.get(int(candidate["source_id"]))
                actor_id = candidate.get("user_id")
                if actor_id is not None:
                    from app import CompanyMembership
                    actor_membership = CompanyMembership.query.filter_by(
                        user_id=int(actor_id), company_id=company_id,
                    ).filter_by(active=True, status="active").first()
                    legacy_actor = User.query.filter_by(id=int(actor_id), company_id=company_id).first()
                    if actor_membership is None and legacy_actor is None:
                        candidate["user_id"] = None
                db.session.add(BranchStockMovement(**candidate))

    @staticmethod
    def _restore_employee_rows(db_session, *, company_id: int, rows, memberships=None):
        """Restore display profiles and this tenant's membership policy, never global credentials."""
        import secrets
        from werkzeug.security import generate_password_hash
        from app import CompanyMembership, User
        from stockarmobile.company_memberships import get_company_users

        existing_users = {
            int(row.id): row
            for row in get_company_users(company_id)
            if getattr(row, "role", None) != "superadmin"
        }
        identities_by_backup_id = {}

        for raw_row in rows or []:
            if not isinstance(raw_row, dict):
                raise ValueError("El backup contiene un registro de empleado inválido.")
            row = BackupService._deserialize_rows(User, [raw_row])[0]
            incoming_id = row.get("id")
            user = existing_users.get(int(incoming_id)) if incoming_id is not None else None
            username = str(row.get("username") or "").strip()
            email = str(row.get("email") or "").strip().lower()

            if user is None:
                by_username = User.query.filter_by(username=username).first() if username else None
                by_email = User.query.filter(sa.func.lower(User.email) == email).first() if email else None
                if by_username is not None and by_email is not None and by_username.id != by_email.id:
                    raise ValueError("El backup contiene usuario y email asociados a cuentas distintas.")
                user = by_username or by_email
                if user is not None:
                    if (user.username or "").strip() != username or (user.email or "").strip().lower() != email:
                        raise ValueError(
                            "El backup identifica una cuenta existente, pero su usuario/email no coincide. "
                            "No se vinculó una identidad diferente."
                        )
                    if (getattr(user, "role", None) or "").strip().lower() == "superadmin":
                        raise ValueError("El backup no puede vincular una cuenta SuperAdmin.")

            if user is not None:
                # The same global identity can be shared by tenants. Restore only
                # neutral profile fields; credentials, active account state and
                # other companies' roles/permissions are never imported here.
                for field in ("first_name", "last_name", "avatar_url"):
                    if field in row:
                        setattr(user, field, row.get(field))
            else:
                if not username or not email or "@" not in email:
                    raise ValueError("No se puede restaurar un empleado sin usuario y email válidos.")
                if User.query.filter_by(username=username).first() is not None or User.query.filter(
                    sa.func.lower(User.email) == email
                ).first() is not None:
                    raise ValueError(
                        "El backup contiene un empleado cuyo usuario/email ya pertenece a otra cuenta. "
                        "No se modificó la cuenta existente."
                    )
                user = User(
                    username=username,
                    email=email,
                    first_name=row.get("first_name"),
                    last_name=row.get("last_name"),
                    avatar_url=row.get("avatar_url"),
                    password_hash=generate_password_hash(secrets.token_urlsafe(32)),
                    role="user",
                    permissions_json="[]",
                    active=False,
                    must_change_password=True,
                    company_id=company_id,
                    auth_provider="local",
                )
                db_session.add(user)
                db_session.flush()

            if incoming_id is not None:
                identities_by_backup_id[int(incoming_id)] = int(user.id)

        membership_rows = memberships if isinstance(memberships, list) else []

        for raw_membership in membership_rows:
            if not isinstance(raw_membership, dict):
                raise ValueError("El backup contiene una membresía de empresa inválida.")
            try:
                row_company_id = int(raw_membership.get("company_id") or 0)
                backup_user_id = int(raw_membership.get("user_id") or 0)
            except (TypeError, ValueError):
                raise ValueError("La membresía del backup no identifica una empresa y usuario válidos.") from None
            if row_company_id != int(company_id):
                raise ValueError("El backup contiene una membresía de otra empresa.")
            actual_user_id = identities_by_backup_id.get(backup_user_id)
            if actual_user_id is None:
                # A membership row must refer to one of the identity rows in this snapshot.
                raise ValueError("El backup contiene una membresía sin usuario asociado.")
            role = str(raw_membership.get("role") or "user").strip().lower()
            if role not in {"admin", "user"}:
                raise ValueError("El backup contiene un rol de empresa inválido.")
            status = str(raw_membership.get("status") or "revoked").strip().lower()
            if status not in {"active", "revoked"}:
                raise ValueError("El backup contiene un estado de membresía no restaurable.")
            raw_permissions = raw_membership.get("permissions_json") or "[]"
            try:
                permission_values = json.loads(raw_permissions) if isinstance(raw_permissions, str) else raw_permissions
            except (TypeError, ValueError, json.JSONDecodeError):
                permission_values = []
            if not isinstance(permission_values, list):
                permission_values = []
            valid_permissions = {
                "inventory", "sales", "crm", "quotes_view", "quotes_create", "quotes_edit",
                "quotes_delete", "quotes_duplicate", "quotes_share_whatsapp", "quotes_email",
                "quotes_convert", "quotes_print", "quotes_download_pdf", "quotes_view_other_sellers",
                "quotes_modify_prices", "quotes_apply_discounts", "quotes_anulate", "clients",
                "reports", "cash", "economic_stats", "ai_access", "billing",
            }
            permissions_json = json.dumps(sorted({
                str(value).strip() for value in permission_values
                if str(value).strip() in valid_permissions
            }))
            if role == "admin":
                allowed = json.loads(permissions_json)
                if "economic_stats" not in allowed:
                    allowed.append("economic_stats")
                permissions_json = json.dumps(sorted(set(allowed)))
            membership = CompanyMembership.query.filter_by(
                user_id=actual_user_id,
                company_id=company_id,
            ).first()
            if membership is None:
                membership = CompanyMembership(
                    user_id=actual_user_id,
                    company_id=company_id,
                )
                db_session.add(membership)
            membership.role = role
            membership.permissions_json = permissions_json
            membership.active = bool(raw_membership.get("active")) and status == "active"
            membership.status = status

        db_session.flush()
        return identities_by_backup_id

    @staticmethod
    def _restore_full_company_dataset(db_session, model, rows):
        model.query.filter_by(company_id=rows[0].get("company_id") if rows else None).delete(synchronize_session=False)
        if rows:
            db_session.execute(model.__table__.insert(), BackupService._deserialize_rows(model, rows))

    @staticmethod
    def _preserve_critical_operation_journal(db_session, *, company_id, payload, restored_by_user_id):
        """Preserve the independent journal and never reactivate restored rows."""
        import app as stock_app
        from services.critical_operation_journal_store import (
            CriticalJournalUnavailable,
        )

        store = stock_app.critical_journal_store
        if (
            not store.is_independent
            and stock_app.app.config.get("IS_PRODUCTION_ENV")
            and not store.uses_fallback
        ):
            raise CriticalJournalUnavailable(
                "Journal independiente no disponible. Restauración bloqueada."
            )
        store.require_available()
        store.ensure_schema()
        store.merge_restore_rows(
            company_id=int(company_id),
            rows=payload.get("critical_operation_journal") or [],
            restored_by_user_id=restored_by_user_id,
        )

    @staticmethod
    def restore_backup(backup_log, *, expected_company_id: int, restored_by_user_id: int | None, sections=None, sync_sequences: bool = True):
        from app import (
            Branch,
            BranchStock,
            CashMovement,
            CashRegister,
            CashSession,
            CashSessionEvent,
            CashTransfer,
            Client,
            Company,
            Expense,
            FinancialAccount,
            FinancialAccountMovement,
            Product,
            PurchaseItem,
            PurchaseOrder,
            Sale,
            SaleItem,
            Supplier,
            User,
            db,
            utcnow,
        )
        from stockarmobile.supplier_purchase_payments import PurchasePaymentDetail

        if int(backup_log.company_id or 0) != int(expected_company_id):
            raise PermissionError("Backup fuera de alcance para la empresa solicitada.")

        payload = BackupService._load_payload(backup_log)
        if int(payload.get("company_id") or 0) != int(expected_company_id):
            raise ValueError("El backup no corresponde a la empresa seleccionada.")

        sections = BackupService._normalize_sections(sections)
        BackupService._preserve_critical_operation_journal(
            db.session,
            company_id=expected_company_id,
            payload=payload,
            restored_by_user_id=restored_by_user_id,
        )
        from stockarmobile.supplier_purchase_payments import PurchasePaymentDetail

        full_restore = set(sections) == set(BackupService.FULL_RESTORE_SECTIONS)
        if full_restore and "purchase_payment_details" not in payload:
            # Legacy backups did not contain supplier payment history. Refuse a
            # destructive restore when live payment records would otherwise be lost.
            existing_payment_details = PurchasePaymentDetail.query.filter_by(
                company_id=expected_company_id
            ).count()
            if existing_payment_details:
                raise ValueError(
                    "Este respaldo antiguo no incluye los detalles de pagos a proveedores. "
                    "No se restauró para evitar perder importes, vencimientos o referencias."
                )

        company = Company.query.filter_by(id=expected_company_id).first_or_404()
        company_payload = payload.get("company") or {}

        if "company" in sections:
            for field in BackupService.COMPANY_CORE_FIELDS:
                if field in company_payload:
                    setattr(company, field, company_payload.get(field))
        if "general" in sections or "schedules" in sections:
            for field in BackupService.COMPANY_GENERAL_FIELDS:
                if field in company_payload:
                    value = company_payload.get(field)
                    if field == "preferences_json":
                        # Imported backups may restore operational preferences, but
                        # must never grant paid AI entitlements or replace current
                        # provider/channel credentials. Keep the live ai_agent
                        # subsection (or omit it when no live entitlement exists).
                        value = BackupService._preserve_ai_entitlement_preferences(
                            current_raw=company.preferences_json,
                            restored_raw=value,
                        )
                    setattr(company, field, value)

        # Full restores reconcile parent rows in place instead of deleting them.
        # Clients, sales, cash sessions and products may be referenced by features
        # not represented in this backup payload (quotes, campaigns, price history,
        # CRM). Deleting those parents can cascade-delete legitimate history or
        # fail on NO ACTION constraints.
        client_id_map: dict[int, int] = {}
        sale_id_map: dict[int, int] = {}
        cash_session_id_map: dict[int, int] = {}
        cash_register_id_map: dict[int, int] = {
            int(row.id): int(row.id)
            for row in CashRegister.query.filter_by(company_id=expected_company_id).all()
        }
        cash_transfer_id_map: dict[int, int] = {}
        financial_account_id_map: dict[int, int] = {
            int(row.id): int(row.id)
            for row in FinancialAccount.query.filter_by(company_id=expected_company_id).all()
        }

        if full_restore:
            PurchasePaymentDetail.query.filter_by(company_id=expected_company_id).delete(synchronize_session=False)
            existing_purchase_ids = [
                row.id for row in PurchaseOrder.query.filter_by(company_id=expected_company_id).all()
            ]
            if existing_purchase_ids:
                PurchaseItem.query.filter(
                    PurchaseItem.purchase_order_id.in_(existing_purchase_ids)
                ).delete(synchronize_session=False)
            PurchaseOrder.query.filter_by(company_id=expected_company_id).delete(synchronize_session=False)

        supplier_id_map: dict[int, int] = {}
        product_id_map: dict[int, int] = {}
        current_products = Product.query.filter_by(company_id=expected_company_id).order_by(Product.id.asc()).all()
        if "products" in sections:
            product_rows = BackupService._deserialize_rows(Product, payload.get("products") or [])
            if full_restore:
                # Reconcile suppliers and products in place. Other live modules
                # (promotions, AI campaigns, price-controller history, quotes, etc.)
                # retain foreign keys to Product; deleting catalog rows here would
                # either fail or cascade away valuable history.
                supplier_rows = BackupService._deserialize_rows(Supplier, payload.get("suppliers") or [])
                existing_suppliers = Supplier.query.filter_by(company_id=expected_company_id).order_by(Supplier.id.asc()).all()
                suppliers_by_id = {int(row.id): row for row in existing_suppliers}
                suppliers_by_name = {}
                for row in existing_suppliers:
                    name_key = str(row.name or "").strip().casefold()
                    if name_key:
                        suppliers_by_name.setdefault(name_key, []).append(row)

                restored_supplier_ids = set()
                for source_row in supplier_rows:
                    incoming_id = int(source_row["id"]) if source_row.get("id") is not None else None
                    name_key = str(source_row.get("name") or "").strip().casefold()
                    supplier = suppliers_by_id.get(incoming_id) if incoming_id is not None else None
                    if supplier is None and name_key:
                        name_matches = suppliers_by_name.get(name_key, [])
                        if len(name_matches) == 1:
                            supplier = name_matches[0]

                    if supplier is None:
                        candidate = dict(source_row)
                        candidate["company_id"] = expected_company_id
                        if incoming_id is not None and db.session.get(Supplier, incoming_id) is not None:
                            candidate.pop("id", None)
                        supplier = Supplier(**candidate)
                        db.session.add(supplier)
                        db.session.flush()
                    else:
                        for key, value in source_row.items():
                            if key not in {"id", "company_id"} and hasattr(supplier, key):
                                setattr(supplier, key, value)

                    if incoming_id is not None:
                        supplier_id_map[incoming_id] = int(supplier.id)
                    restored_supplier_ids.add(int(supplier.id))
                    suppliers_by_id[int(supplier.id)] = supplier
                    updated_name_key = str(supplier.name or "").strip().casefold()
                    if updated_name_key:
                        matches = suppliers_by_name.setdefault(updated_name_key, [])
                        if supplier not in matches:
                            matches.append(supplier)

                # Keep suppliers referenced by old product/history rows, but make
                # suppliers absent from the snapshot unavailable for new purchases.
                for supplier in existing_suppliers:
                    if int(supplier.id) not in restored_supplier_ids:
                        supplier.active = False

                current_products = Product.query.filter_by(company_id=expected_company_id).order_by(Product.id.asc()).all()
                products_by_id = {int(row.id): row for row in current_products}
                products_by_barcode = {
                    str(row.barcode or "").strip(): row
                    for row in current_products
                    if str(row.barcode or "").strip()
                }
                restored_product_ids = set()

                for source_row in product_rows:
                    incoming_id = int(source_row["id"]) if source_row.get("id") is not None else None
                    barcode = str(source_row.get("barcode") or "").strip()
                    product = products_by_id.get(incoming_id) if incoming_id is not None else None
                    barcode_match = products_by_barcode.get(barcode) if barcode else None
                    if product is None:
                        product = barcode_match
                    elif barcode_match is not None and int(barcode_match.id) != int(product.id):
                        raise ValueError(
                            "No se puede restaurar el catálogo: el código de barras "
                            f"{barcode!r} está asignado a dos productos distintos."
                        )

                    source_supplier_id = source_row.get("supplier_id")
                    restored_supplier_id = None
                    if source_supplier_id is not None:
                        restored_supplier_id = supplier_id_map.get(int(source_supplier_id))
                        if restored_supplier_id is None:
                            existing_supplier = Supplier.query.filter_by(
                                id=int(source_supplier_id),
                                company_id=expected_company_id,
                            ).first()
                            if existing_supplier is not None:
                                restored_supplier_id = int(existing_supplier.id)

                    if product is None:
                        candidate = dict(source_row)
                        candidate["company_id"] = expected_company_id
                        candidate["supplier_id"] = restored_supplier_id
                        if incoming_id is not None and db.session.get(Product, incoming_id) is not None:
                            candidate.pop("id", None)
                        product = Product(**candidate)
                        db.session.add(product)
                        db.session.flush()
                    else:
                        for key, value in source_row.items():
                            if key not in {"id", "company_id", "supplier_id"} and hasattr(product, key):
                                setattr(product, key, value)
                        product.supplier_id = restored_supplier_id

                    if incoming_id is not None:
                        product_id_map[incoming_id] = int(product.id)
                    restored_product_ids.add(int(product.id))
                    products_by_id[int(product.id)] = product
                    if barcode:
                        products_by_barcode[barcode] = product

                # Products absent from the snapshot are preserved as inactive,
                # zero-stock records so foreign-key-backed history remains valid.
                for product in current_products:
                    if int(product.id) not in restored_product_ids:
                        product.active = False
                        product.stock = 0

                db.session.flush()
            else:
                # Partial product restores must not delete products referenced by
                # sales or purchase history. Merge by tenant-scoped ID/barcode.
                existing_by_id = {
                    int(row.id): row
                    for row in Product.query.filter_by(company_id=expected_company_id).all()
                }
                existing_by_barcode = {
                    str(row.barcode or "").strip(): row
                    for row in existing_by_id.values()
                    if str(row.barcode or "").strip()
                }
                for product_row in product_rows:
                    incoming_id = product_row.get("id")
                    barcode = str(product_row.get("barcode") or "").strip()
                    product = existing_by_id.get(int(incoming_id)) if incoming_id is not None else None
                    if product is None and barcode:
                        product = existing_by_barcode.get(barcode)
                    if product is not None:
                        for key, value in product_row.items():
                            if key in {"id", "company_id", "supplier_id"}:
                                continue
                            if hasattr(product, key):
                                setattr(product, key, value)
                        supplier_id = product_row.get("supplier_id")
                        if supplier_id is None or Supplier.query.filter_by(
                            id=supplier_id, company_id=expected_company_id
                        ).first() is not None:
                            product.supplier_id = supplier_id
                    else:
                        candidate = dict(product_row)
                        candidate["company_id"] = expected_company_id
                        supplier_id = candidate.get("supplier_id")
                        if supplier_id is not None and Supplier.query.filter_by(
                            id=supplier_id, company_id=expected_company_id
                        ).first() is None:
                            candidate["supplier_id"] = None
                        if incoming_id is not None:
                            id_owner = db.session.get(Product, int(incoming_id))
                            if id_owner is not None:
                                candidate.pop("id", None)
                        db.session.execute(Product.__table__.insert(), [candidate])
                        db.session.flush()
                        if barcode:
                            inserted = Product.query.filter_by(
                                company_id=expected_company_id, barcode=barcode
                            ).first()
                            if inserted is not None:
                                existing_by_id[int(inserted.id)] = inserted
                                existing_by_barcode[barcode] = inserted
            current_products = Product.query.filter_by(company_id=expected_company_id).order_by(Product.id.asc()).all()
        else:
            if "inventory" in sections:
                BackupService._restore_product_subset(current_products, payload.get("products") or [], ["stock", "min_stock"])
            if "categories" in sections:
                BackupService._restore_product_subset(current_products, payload.get("products") or [], ["category"])

        if "products" in sections or "inventory" in sections:
            BackupService._restore_branch_inventory(
                company_id=expected_company_id,
                payload=payload,
                product_id_map=product_id_map,
            )

        if "clients" in sections:
            client_rows = BackupService._deserialize_rows(Client, payload.get("clients") or [])
            existing_clients = {
                int(row.id): row
                for row in Client.query.filter_by(company_id=expected_company_id).all()
            }
            restored_client_ids = set()
            for source_row in client_rows:
                incoming_id = int(source_row["id"]) if source_row.get("id") is not None else None
                client = existing_clients.get(incoming_id) if incoming_id is not None else None
                if client is None:
                    candidate = dict(source_row)
                    candidate["company_id"] = expected_company_id
                    if incoming_id is not None and db.session.get(Client, incoming_id) is not None:
                        candidate.pop("id", None)
                    client = Client(**candidate)
                    db.session.add(client)
                    db.session.flush()
                else:
                    for key, value in source_row.items():
                        if key not in {"id", "company_id"} and hasattr(client, key):
                            setattr(client, key, value)
                if incoming_id is not None:
                    client_id_map[incoming_id] = int(client.id)
                restored_client_ids.add(int(client.id))
                existing_clients[int(client.id)] = client

            if full_restore:
                # Preserve clients absent from the snapshot: their quotes, CRM
                # activities and AI-campaign records may still refer to them.
                for client in existing_clients.values():
                    if int(client.id) not in restored_client_ids:
                        client.active = False

        if "employees" in sections:
            BackupService._restore_employee_rows(
                db.session,
                company_id=expected_company_id,
                rows=payload.get("users") or [],
                memberships=payload.get("company_memberships") or [],
            )

        # Restore physical cash registers first: open sessions and transfers refer to them.
        if full_restore:
            register_rows = BackupService._deserialize_rows(CashRegister, payload.get("cash_registers") or [])
            existing_registers = {
                int(row.id): row
                for row in CashRegister.query.filter_by(company_id=expected_company_id).all()
            }
            for source_row in register_rows:
                incoming_id = int(source_row["id"]) if source_row.get("id") is not None else None
                branch_id = source_row.get("branch_id")
                branch = Branch.query.filter_by(
                    id=int(branch_id), company_id=expected_company_id
                ).first() if branch_id not in (None, "") else None
                if branch is None:
                    raise ValueError("El backup contiene una caja física asociada a una sucursal inexistente.")
                candidate = dict(source_row)
                candidate["company_id"] = expected_company_id
                candidate["branch_id"] = int(branch.id)
                register = existing_registers.get(incoming_id) if incoming_id is not None else None
                if register is None and incoming_id is not None and db.session.get(CashRegister, incoming_id) is not None:
                    candidate.pop("id", None)
                if register is None:
                    register = CashRegister(**candidate)
                    db.session.add(register)
                    db.session.flush()
                else:
                    for key, value in candidate.items():
                        if key not in {"id", "company_id"} and hasattr(register, key):
                            setattr(register, key, value)
                if incoming_id is not None:
                    cash_register_id_map[incoming_id] = int(register.id)
                existing_registers[int(register.id)] = register

        # Restore cash sessions in place. Sales and cash movements reference
        # these rows, so deleting sessions can cascade-delete financial history.
        if full_restore:
            cash_session_rows = BackupService._deserialize_rows(CashSession, payload.get("cash_sessions") or [])
            existing_sessions = {
                int(row.id): row
                for row in CashSession.query.filter_by(company_id=expected_company_id).all()
            }
            for source_row in cash_session_rows:
                incoming_id = int(source_row["id"]) if source_row.get("id") is not None else None
                session = existing_sessions.get(incoming_id) if incoming_id is not None else None
                if session is None:
                    candidate = dict(source_row)
                    source_register_id = candidate.get("cash_register_id")
                    candidate["cash_register_id"] = (
                        cash_register_id_map.get(int(source_register_id))
                        if source_register_id not in (None, "")
                        else None
                    )
                    candidate["company_id"] = expected_company_id
                    if incoming_id is not None and db.session.get(CashSession, incoming_id) is not None:
                        candidate.pop("id", None)
                    session = CashSession(**candidate)
                    db.session.add(session)
                    db.session.flush()
                else:
                    for key, value in source_row.items():
                        if key not in {"id", "company_id"} and hasattr(session, key):
                            if key == "cash_register_id" and value not in (None, ""):
                                value = cash_register_id_map.get(int(value))
                            setattr(session, key, value)
                if incoming_id is not None:
                    cash_session_id_map[incoming_id] = int(session.id)
                existing_sessions[int(session.id)] = session

            # Restore financial accounts before their ledger movements.
            account_rows = BackupService._deserialize_rows(
                FinancialAccount, payload.get("financial_accounts") or []
            )
            existing_accounts = {
                int(row.id): row
                for row in FinancialAccount.query.filter_by(company_id=expected_company_id).all()
            }
            for source_row in account_rows:
                incoming_id = int(source_row["id"]) if source_row.get("id") is not None else None
                candidate = dict(source_row)
                candidate["company_id"] = expected_company_id
                branch_id = candidate.get("branch_id")
                if branch_id not in (None, ""):
                    branch = Branch.query.filter_by(
                        id=int(branch_id), company_id=expected_company_id
                    ).first()
                    candidate["branch_id"] = int(branch.id) if branch else None
                account = existing_accounts.get(incoming_id) if incoming_id is not None else None
                if account is None and incoming_id is not None and db.session.get(FinancialAccount, incoming_id) is not None:
                    candidate.pop("id", None)
                if account is None:
                    account = FinancialAccount(**candidate)
                    db.session.add(account)
                    db.session.flush()
                else:
                    for key, value in candidate.items():
                        if key not in {"id", "company_id"} and hasattr(account, key):
                            setattr(account, key, value)
                if incoming_id is not None:
                    financial_account_id_map[incoming_id] = int(account.id)
                existing_accounts[int(account.id)] = account

            # Restore transfers after both registers and source sessions exist.
            transfer_rows = BackupService._deserialize_rows(
                CashTransfer, payload.get("cash_transfers") or []
            )
            existing_transfers = {
                int(row.id): row
                for row in CashTransfer.query.filter_by(company_id=expected_company_id).all()
            }
            for source_row in transfer_rows:
                incoming_id = int(source_row["id"]) if source_row.get("id") is not None else None
                candidate = dict(source_row)
                candidate["company_id"] = expected_company_id
                for field in ("source_branch_id", "target_branch_id"):
                    branch_id = candidate.get(field)
                    branch = Branch.query.filter_by(
                        id=int(branch_id), company_id=expected_company_id
                    ).first() if branch_id not in (None, "") else None
                    if branch is None:
                        raise ValueError("El backup contiene una transferencia asociada a una sucursal inexistente.")
                    candidate[field] = int(branch.id)
                for field in ("source_register_id", "target_register_id"):
                    source_register_id = candidate.get(field)
                    mapped_register_id = cash_register_id_map.get(int(source_register_id)) if source_register_id not in (None, "") else None
                    if mapped_register_id is None:
                        raise ValueError("El backup contiene una transferencia sin una caja física restaurada.")
                    candidate[field] = mapped_register_id
                source_session_id = candidate.get("source_session_id")
                candidate["source_session_id"] = (
                    cash_session_id_map.get(int(source_session_id))
                    if source_session_id not in (None, "")
                    else None
                )
                transfer = existing_transfers.get(incoming_id) if incoming_id is not None else None
                if transfer is None and candidate.get("idempotency_key"):
                    transfer = CashTransfer.query.filter_by(
                        company_id=expected_company_id,
                        idempotency_key=candidate["idempotency_key"],
                    ).first()
                if transfer is None and incoming_id is not None and db.session.get(CashTransfer, incoming_id) is not None:
                    candidate.pop("id", None)
                if transfer is None:
                    transfer = CashTransfer(**candidate)
                    db.session.add(transfer)
                    db.session.flush()
                else:
                    for key, value in candidate.items():
                        if key not in {"id", "company_id"} and hasattr(transfer, key):
                            setattr(transfer, key, value)
                if incoming_id is not None:
                    cash_transfer_id_map[incoming_id] = int(transfer.id)
                existing_transfers[int(transfer.id)] = transfer

            # Restore append-only cash session event history.
            event_rows = BackupService._deserialize_rows(
                CashSessionEvent, payload.get("cash_session_events") or []
            )
            existing_events = {
                int(row.id): row
                for row in CashSessionEvent.query.filter_by(company_id=expected_company_id).all()
            }
            for source_row in event_rows:
                incoming_id = int(source_row["id"]) if source_row.get("id") is not None else None
                candidate = dict(source_row)
                candidate["company_id"] = expected_company_id
                source_session_id = candidate.get("cash_session_id")
                candidate["cash_session_id"] = (
                    cash_session_id_map.get(int(source_session_id))
                    if source_session_id not in (None, "")
                    else None
                )
                if candidate["cash_session_id"] is None:
                    continue
                branch_id = candidate.get("branch_id")
                if branch_id not in (None, ""):
                    branch = Branch.query.filter_by(
                        id=int(branch_id), company_id=expected_company_id
                    ).first()
                    candidate["branch_id"] = int(branch.id) if branch else None
                actor_id = candidate.get("actor_user_id")
                if actor_id is not None and User.query.filter_by(
                    id=int(actor_id), company_id=expected_company_id
                ).first() is None:
                    candidate["actor_user_id"] = None
                event = existing_events.get(incoming_id) if incoming_id is not None else None
                if event is None and incoming_id is not None and db.session.get(CashSessionEvent, incoming_id) is not None:
                    candidate.pop("id", None)
                if event is None:
                    event = CashSessionEvent(**candidate)
                    db.session.add(event)
                    db.session.flush()
                else:
                    for key, value in candidate.items():
                        if key not in {"id", "company_id"} and hasattr(event, key):
                            setattr(event, key, value)
                existing_events[int(event.id)] = event

            # Restore the non-cash account ledger after account IDs are mapped.
            financial_movement_rows = BackupService._deserialize_rows(
                FinancialAccountMovement, payload.get("financial_account_movements") or []
            )
            existing_financial_movements = {
                int(row.id): row
                for row in FinancialAccountMovement.query.filter_by(company_id=expected_company_id).all()
            }
            for source_row in financial_movement_rows:
                incoming_id = int(source_row["id"]) if source_row.get("id") is not None else None
                candidate = dict(source_row)
                candidate["company_id"] = expected_company_id
                source_account_id = candidate.get("account_id")
                candidate["account_id"] = (
                    financial_account_id_map.get(int(source_account_id))
                    if source_account_id not in (None, "")
                    else None
                )
                if candidate["account_id"] is None:
                    continue
                branch_id = candidate.get("branch_id")
                if branch_id not in (None, ""):
                    branch = Branch.query.filter_by(
                        id=int(branch_id), company_id=expected_company_id
                    ).first()
                    candidate["branch_id"] = int(branch.id) if branch else None
                actor_id = candidate.get("created_by_user_id")
                if actor_id is not None and User.query.filter_by(
                    id=int(actor_id), company_id=expected_company_id
                ).first() is None:
                    candidate["created_by_user_id"] = None
                movement = existing_financial_movements.get(incoming_id) if incoming_id is not None else None
                if movement is None and candidate.get("idempotency_key"):
                    movement = FinancialAccountMovement.query.filter_by(
                        company_id=expected_company_id,
                        idempotency_key=candidate["idempotency_key"],
                    ).first()
                if movement is None and incoming_id is not None and db.session.get(FinancialAccountMovement, incoming_id) is not None:
                    candidate.pop("id", None)
                if movement is None:
                    movement = FinancialAccountMovement(**candidate)
                    db.session.add(movement)
                    db.session.flush()
                else:
                    for key, value in candidate.items():
                        if key not in {"id", "company_id"} and hasattr(movement, key):
                            setattr(movement, key, value)
                existing_financial_movements[int(movement.id)] = movement

        if "sales" in sections:
            sale_rows = BackupService._deserialize_rows(Sale, payload.get("sales") or [])
            sale_item_rows = BackupService._deserialize_rows(SaleItem, payload.get("sale_items") or [])
            existing_sales = {
                int(row.id): row
                for row in Sale.query.filter_by(company_id=expected_company_id).all()
            }
            sales_by_transaction = {
                str(row.client_txn_id): row
                for row in existing_sales.values()
                if str(row.client_txn_id or "").strip()
            }
            restored_sale_ids = set()
            for source_row in sale_rows:
                incoming_id = int(source_row["id"]) if source_row.get("id") is not None else None
                transaction_id = str(source_row.get("client_txn_id") or "").strip()
                sale = existing_sales.get(incoming_id) if incoming_id is not None else None
                if sale is None and transaction_id:
                    sale = sales_by_transaction.get(transaction_id)

                candidate = dict(source_row)
                candidate["company_id"] = expected_company_id
                source_client_id = candidate.get("client_id")
                if source_client_id is not None:
                    candidate["client_id"] = client_id_map.get(
                        int(source_client_id), int(source_client_id)
                    )
                source_session_id = candidate.get("cash_session_id")
                if source_session_id is not None:
                    candidate["cash_session_id"] = cash_session_id_map.get(
                        int(source_session_id), int(source_session_id)
                    )

                if sale is None:
                    if incoming_id is not None and db.session.get(Sale, incoming_id) is not None:
                        candidate.pop("id", None)
                    sale = Sale(**candidate)
                    db.session.add(sale)
                    db.session.flush()
                else:
                    for key, value in candidate.items():
                        if key not in {"id", "company_id"} and hasattr(sale, key):
                            setattr(sale, key, value)

                if incoming_id is not None:
                    sale_id_map[incoming_id] = int(sale.id)
                restored_sale_ids.add(int(sale.id))
                existing_sales[int(sale.id)] = sale
                if transaction_id:
                    sales_by_transaction[transaction_id] = sale

            # Replace sale items only for sales present in the snapshot. Other
            # post-snapshot sales and their items remain intact.
            if restored_sale_ids:
                SaleItem.query.filter(SaleItem.sale_id.in_(restored_sale_ids)).delete(
                    synchronize_session=False
                )

            normalized_sale_items = []
            for source_row in sale_item_rows:
                candidate = dict(source_row)
                source_sale_id = candidate.get("sale_id")
                if source_sale_id is not None:
                    candidate["sale_id"] = sale_id_map.get(
                        int(source_sale_id), int(source_sale_id)
                    )
                source_product_id = candidate.get("product_id")
                if full_restore and source_product_id is not None:
                    candidate["product_id"] = product_id_map.get(
                        int(source_product_id), int(source_product_id)
                    )
                incoming_item_id = candidate.get("id")
                if incoming_item_id is not None:
                    existing_item = db.session.get(SaleItem, int(incoming_item_id))
                    if existing_item is not None and int(existing_item.sale_id) not in restored_sale_ids:
                        candidate.pop("id", None)
                normalized_sale_items.append(candidate)
            if normalized_sale_items:
                db.session.execute(SaleItem.__table__.insert(), normalized_sale_items)

        if sections == BackupService.FULL_RESTORE_SECTIONS or set(sections) == set(BackupService.FULL_RESTORE_SECTIONS):
            purchase_order_ids = [row.id for row in PurchaseOrder.query.filter_by(company_id=expected_company_id).all()]
            if purchase_order_ids:
                PurchaseItem.query.filter(PurchaseItem.purchase_order_id.in_(purchase_order_ids)).delete(synchronize_session=False)
            PurchaseOrder.query.filter_by(company_id=expected_company_id).delete(synchronize_session=False)
            purchase_order_rows = BackupService._deserialize_rows(PurchaseOrder, payload.get("purchase_orders") or [])
            purchase_item_rows = BackupService._deserialize_rows(PurchaseItem, payload.get("purchase_items") or [])
            for purchase_row in purchase_order_rows:
                source_supplier_id = purchase_row.get("supplier_id")
                if source_supplier_id is not None:
                    mapped_supplier_id = supplier_id_map.get(int(source_supplier_id))
                    if mapped_supplier_id is None:
                        existing_supplier = Supplier.query.filter_by(
                            id=int(source_supplier_id),
                            company_id=expected_company_id,
                        ).first()
                        mapped_supplier_id = int(existing_supplier.id) if existing_supplier is not None else None
                    purchase_row["supplier_id"] = mapped_supplier_id
            for item_row in purchase_item_rows:
                source_product_id = item_row.get("product_id")
                if source_product_id is not None:
                    item_row["product_id"] = product_id_map.get(int(source_product_id), int(source_product_id))
            if purchase_order_rows:
                db.session.execute(PurchaseOrder.__table__.insert(), purchase_order_rows)
            if purchase_item_rows:
                db.session.execute(PurchaseItem.__table__.insert(), purchase_item_rows)
            payment_detail_rows = BackupService._deserialize_rows(
                PurchasePaymentDetail, payload.get("purchase_payment_details") or []
            )
            if payment_detail_rows:
                db.session.execute(PurchasePaymentDetail.__table__.insert(), payment_detail_rows)

            cash_movement_rows = BackupService._deserialize_rows(CashMovement, payload.get("cash_movements") or [])
            expense_rows = BackupService._deserialize_rows(Expense, payload.get("expenses") or [])

            existing_movements = {
                int(row.id): row
                for row in CashMovement.query.filter_by(company_id=expected_company_id).all()
            }
            for source_row in cash_movement_rows:
                incoming_id = int(source_row["id"]) if source_row.get("id") is not None else None
                candidate = dict(source_row)
                source_sale_id = candidate.get("sale_id")
                if source_sale_id is not None:
                    candidate["sale_id"] = sale_id_map.get(
                        int(source_sale_id), int(source_sale_id)
                    )
                source_session_id = candidate.get("session_id")
                if source_session_id is not None:
                    candidate["session_id"] = cash_session_id_map.get(
                        int(source_session_id), int(source_session_id)
                    )
                source_transfer_id = candidate.get("cash_transfer_id")
                if source_transfer_id is not None:
                    candidate["cash_transfer_id"] = cash_transfer_id_map.get(
                        int(source_transfer_id)
                    )
                movement = existing_movements.get(incoming_id) if incoming_id is not None else None
                if movement is None:
                    candidate["company_id"] = expected_company_id
                    if incoming_id is not None and db.session.get(CashMovement, incoming_id) is not None:
                        candidate.pop("id", None)
                    movement = CashMovement(**candidate)
                    db.session.add(movement)
                    db.session.flush()
                else:
                    for key, value in candidate.items():
                        if key not in {"id", "company_id"} and hasattr(movement, key):
                            setattr(movement, key, value)
                existing_movements[int(movement.id)] = movement

            existing_expenses = {
                int(row.id): row
                for row in Expense.query.filter_by(company_id=expected_company_id).all()
            }
            for source_row in expense_rows:
                incoming_id = int(source_row["id"]) if source_row.get("id") is not None else None
                source_session_id = source_row.get("cash_session_id")
                if source_session_id is not None:
                    source_row["cash_session_id"] = cash_session_id_map.get(
                        int(source_session_id)
                    )
                expense = existing_expenses.get(incoming_id) if incoming_id is not None else None
                if expense is None:
                    candidate = dict(source_row)
                    candidate["company_id"] = expected_company_id
                    if incoming_id is not None and db.session.get(Expense, incoming_id) is not None:
                        candidate.pop("id", None)
                    expense = Expense(**candidate)
                    db.session.add(expense)
                    db.session.flush()
                else:
                    for key, value in source_row.items():
                        if key not in {"id", "company_id"} and hasattr(expense, key):
                            setattr(expense, key, value)
                existing_expenses[int(expense.id)] = expense

        if sync_sequences:
            BackupService._sync_sequences([Product, Client, Supplier, PurchaseOrder, PurchaseItem, PurchasePaymentDetail, Sale, SaleItem, CashRegister, CashSession, CashSessionEvent, CashTransfer, FinancialAccount, FinancialAccountMovement, CashMovement, Expense, User])

        backup_log.restored_at = utcnow()
        backup_log.restored_by_user_id = restored_by_user_id
        backup_log.status = "restored"
        backup_log.detail = "Backup restaurado correctamente."
        return backup_log

    @staticmethod
    def verify_restore_round_trip(backup_log, *, expected_company_id: int):
        """Execute a full restore inside a savepoint and roll it back after validation."""
        from app import (
            CashMovement,
            CashSession,
            Client,
            Expense,
            Product,
            PurchaseItem,
            PurchaseOrder,
            Sale,
            SaleItem,
            Supplier,
            User,
            db,
        )
        from stockarmobile.supplier_purchase_payments import PurchasePaymentDetail

        if int(backup_log.company_id or 0) != int(expected_company_id):
            raise PermissionError("Backup fuera de alcance para la empresa solicitada.")

        summary = BackupService.verify_backup(
            backup_log,
            expected_company_id=expected_company_id,
        )

        def counts():
            return {
                "products": Product.query.filter_by(company_id=expected_company_id).count(),
                "clients": Client.query.filter_by(company_id=expected_company_id).count(),
                "sales": Sale.query.filter_by(company_id=expected_company_id).count(),
                "employees": len(__import__(
                    "stockarmobile.company_memberships",
                    fromlist=["get_company_users"],
                ).get_company_users(expected_company_id)),
                "suppliers": Supplier.query.filter_by(company_id=expected_company_id).count(),
                "purchase_orders": PurchaseOrder.query.filter_by(company_id=expected_company_id).count(),
                "purchase_items": (
                    db.session.query(PurchaseItem.id)
                    .join(PurchaseOrder, PurchaseOrder.id == PurchaseItem.purchase_order_id)
                    .filter(PurchaseOrder.company_id == expected_company_id)
                    .count()
                ),
                "purchase_payment_details": PurchasePaymentDetail.query.filter_by(company_id=expected_company_id).count(),
                "sale_items": (
                    db.session.query(SaleItem.id)
                    .join(Sale, Sale.id == SaleItem.sale_id)
                    .filter(Sale.company_id == expected_company_id)
                    .count()
                ),
                "cash_sessions": CashSession.query.filter_by(company_id=expected_company_id).count(),
                "cash_movements": CashMovement.query.filter_by(company_id=expected_company_id).count(),
                "expenses": Expense.query.filter_by(company_id=expected_company_id).count(),
            }

        before = counts()
        savepoint = db.session.begin_nested()
        try:
            BackupService.restore_backup(
                backup_log,
                expected_company_id=expected_company_id,
                restored_by_user_id=None,
                sections=list(BackupService.FULL_RESTORE_SECTIONS),
                sync_sequences=False,
            )
            db.session.flush()
            after = counts()

            payload = BackupService._load_payload(backup_log)
            expected = {
                "products": len(payload.get("products") or []),
                "clients": len(payload.get("clients") or []),
                "sales": len(payload.get("sales") or []),
                "employees": len(payload.get("users") or []),
                "suppliers": len(payload.get("suppliers") or []),
                "purchase_orders": len(payload.get("purchase_orders") or []),
                "purchase_items": len(payload.get("purchase_items") or []),
                "purchase_payment_details": len(payload.get("purchase_payment_details") or []),
                "sale_items": len(payload.get("sale_items") or []),
                "cash_sessions": len(payload.get("cash_sessions") or []),
                "cash_movements": len(payload.get("cash_movements") or []),
                "expenses": len(payload.get("expenses") or []),
            }
            # Catalog rows that existed after the snapshot are intentionally
            # retained inactive to protect historical foreign keys. Validate that
            # every backed-up supplier/product is present instead of equating total
            # physical rows with the snapshot's row count.
            preserved_entities = {
                "products", "suppliers", "clients", "sales", "employees",
                "cash_sessions", "cash_movements", "expenses",
            }
            mismatches = {
                key: {"expected_at_least": value, "actual": after.get(key)}
                for key, value in expected.items()
                if (
                    (key in preserved_entities and int(after.get(key) or 0) < int(value or 0))
                    or (
                        key not in preserved_entities
                        and int(after.get(key) or 0) != int(value or 0)
                    )
                )
            }
            missing_products = []
            for row in payload.get("products") or []:
                match = None
                if row.get("id") is not None:
                    match = Product.query.filter_by(
                        id=int(row["id"]), company_id=expected_company_id
                    ).first()
                if match is None and str(row.get("barcode") or "").strip():
                    match = Product.query.filter_by(
                        company_id=expected_company_id,
                        barcode=str(row.get("barcode") or "").strip(),
                    ).first()
                if match is None or match.name != row.get("name") or match.barcode != row.get("barcode"):
                    missing_products.append(row.get("id") or row.get("barcode"))
            missing_suppliers = []
            for row in payload.get("suppliers") or []:
                match = None
                if row.get("id") is not None:
                    match = Supplier.query.filter_by(
                        id=int(row["id"]), company_id=expected_company_id
                    ).first()
                if match is None:
                    match = Supplier.query.filter_by(
                        company_id=expected_company_id,
                        name=str(row.get("name") or ""),
                    ).first()
                if match is None or match.name != row.get("name"):
                    missing_suppliers.append(row.get("id") or row.get("name"))
            if missing_products:
                mismatches["product_snapshot"] = {"missing_or_mismatched": missing_products}
            if missing_suppliers:
                mismatches["supplier_snapshot"] = {"missing_or_mismatched": missing_suppliers}
            if mismatches:
                raise ValueError(f"Round-trip restore mismatch: {mismatches}")

            savepoint.rollback()
        except Exception:
            if savepoint.is_active:
                savepoint.rollback()
            raise
        finally:
            db.session.expire_all()

        return {
            "valid": True,
            "company_id": expected_company_id,
            "backup_id": backup_log.id,
            "counts_before": before,
            "counts_after_restore": after,
            "rolled_back": True,
        }

    @staticmethod
    def verify_backup(backup_log, *, expected_company_id: int):
        """Valida integridad estructural y alcance de un backup sin restaurarlo."""
        if int(backup_log.company_id or 0) != int(expected_company_id):
            raise PermissionError("Backup fuera de alcance para la empresa solicitada.")

        payload = BackupService._load_payload(backup_log)
        if int(payload.get("company_id") or 0) != int(expected_company_id):
            raise ValueError("El backup no corresponde a la empresa seleccionada.")

        summary = BackupService.backup_summary_from_payload(payload)
        required_sections = {
            "company": payload.get("company"),
            "products": payload.get("products"),
            "clients": payload.get("clients"),
            "sales": payload.get("sales"),
        }
        missing_sections = [key for key, value in required_sections.items() if value is None]
        if missing_sections:
            raise ValueError("El backup no contiene secciones obligatorias: " + ", ".join(missing_sections))

        return {
            "valid": True,
            "backup_id": backup_log.id,
            "company_id": expected_company_id,
            "schema_version": summary["schema_version"],
            "system_version": summary["system_version"],
            "generated_at": summary["generated_at"],
            "file_size_bytes": int(backup_log.file_size_bytes or 0),
            "counts": {
                key: summary[key]
                for key in ("products", "inventory", "categories", "clients", "sales", "employees", "schedules")
            },
        }

    @staticmethod
    def backup_download_path(backup_log) -> Path:
        path = Path(backup_log.path or "")
        if not path.exists():
            raise FileNotFoundError("No existe el archivo de backup.")
        backup_root = BackupService._backup_root().resolve()
        candidate = path.resolve()
        if backup_root not in candidate.parents:
            raise PermissionError("Ruta de backup fuera de alcance.")
        return candidate

    @staticmethod
    def delete_backup(backup_log):
        from app import db

        raw_path = Path(backup_log.path or "")
        backup_root = BackupService._backup_root().resolve()
        backup_path = raw_path.resolve()
        if backup_root not in backup_path.parents:
            raise PermissionError("Ruta de backup fuera de alcance.")
        if backup_path.exists():
            backup_path.unlink()
        db.session.delete(backup_log)

    @staticmethod
    def company_backups(company_id: int):
        from app import BackupLog

        return (
            BackupLog.query.filter_by(company_id=company_id)
            .order_by(BackupLog.created_at.desc(), BackupLog.id.desc())
            .all()
        )

    @staticmethod
    def superadmin_backups(*, q="", company_id=None, status="all", plan_code="all"):
        from app import BackupLog, Company, User, db

        query = BackupLog.query.join(Company, Company.id == BackupLog.company_id).outerjoin(User, User.id == BackupLog.created_by_user_id)
        text_q = (q or "").strip()
        if text_q:
            like = f"%{text_q}%"
            query = query.filter(
                db.or_(
                    Company.name.ilike(like),
                    Company.contact_email.ilike(like),
                    User.username.ilike(like),
                    BackupLog.file_name.ilike(like),
                )
            )
        if company_id:
            query = query.filter(BackupLog.company_id == int(company_id))
        normalized_status = (status or "all").strip().lower()
        if normalized_status != "all":
            query = query.filter(BackupLog.status == normalized_status)
        normalized_plan = (plan_code or "all").strip().lower()
        if normalized_plan != "all":
            query = query.filter(BackupLog.plan_code == normalized_plan)

        return query.order_by(BackupLog.created_at.desc(), BackupLog.id.desc()).all()

    @staticmethod
    def automation_scaffold():
        # Punto unico de extension para jobs automaticos (diario/semanal/mensual).
        return {
            "enabled": False,
            "strategies": ["daily", "weekly", "monthly"],
            "note": "Estructura lista para scheduler externo sin cambiar arquitectura actual.",
        }
