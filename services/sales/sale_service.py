"""Sale workflow orchestrator."""

from decimal import Decimal
import json

from flask import current_app, flash, jsonify, redirect, session, url_for
from flask_login import current_user
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from stockarmobile.constants import SALE_STATUS_CONFIRMED

from .audit_service import AuditService
from .discount_service import DiscountService
from .inventory_service import InventoryService
from .payment_service import PaymentService
from .pricing_service import PricingService
from .totals_service import TotalsService
from .validation_service import ValidationService
from services.promotion_service import PromotionEngine


def _fiscal_receiver_snapshot(client):
    """Capture the receiver identity at sale time; never infer missing tax data."""
    if client is None:
        return {
            "legal_name": "Consumidor Final",
            "doc_type": 99,
            "doc_number": "0",
            "iva_condition_id": 5,
            "address": None,
            "city": None,
            "province": None,
            "postal_code": None,
        }
    return {
        "legal_name": (getattr(client, "fiscal_legal_name", None) or getattr(client, "name", None) or "").strip() or None,
        "doc_type": getattr(client, "fiscal_doc_type", None),
        "doc_number": getattr(client, "fiscal_doc_number", None),
        "iva_condition_id": getattr(client, "fiscal_iva_condition_id", None),
        "address": getattr(client, "address", None),
        "city": getattr(client, "city", None),
        "province": getattr(client, "province", None),
        "postal_code": getattr(client, "postal_code", None),
    }


def _fiscal_product_snapshot(product):
    """Copy the product's explicit ARCA tax profile onto a sale line."""
    return {
        "fiscal_iva_treatment_snapshot": getattr(product, "fiscal_iva_treatment", None),
        "fiscal_iva_rate_id_snapshot": getattr(product, "fiscal_iva_rate_id", None),
        "fiscal_price_includes_iva_snapshot": getattr(product, "fiscal_price_includes_iva", None),
    }


class SaleService:
    def __init__(
        self,
        *,
        require_open_cash_session,
        calculate_lines,
        mark_quote_as_converted,
        cart_key,
        to_decimal,
    ):
        self._require_open_cash_session = require_open_cash_session
        self._calculate_lines = calculate_lines
        self._mark_quote_as_converted = mark_quote_as_converted
        self._cart_key = cart_key
        self._to_decimal = to_decimal

    @staticmethod
    def _ensure_fiscal_sale_mutable(sale, *, operation: str) -> None:
        """Protect a sale linked to an ARCA document from silent mutation.

        An authorized CAE must be corrected with a credit note, not by
        rewriting the originating sale. Pending/unknown attempts must first
        be reconciled with ARCA. Even rejected documents keep their source
        link for audit and therefore prevent physical deletion.
        """
        from datetime import datetime, timedelta, timezone
        from app import FiscalConnection, FiscalDocument

        company_id = getattr(sale, "company_id", None)
        sale_id = getattr(sale, "id", None)
        # Persisted sales always have both identifiers. Lightweight service
        # tests/unsaved objects cannot have FiscalDocument rows and must not
        # trigger an application-context database query.
        if company_id is None or sale_id is None:
            return

        connections = FiscalConnection.query.filter_by(company_id=company_id).all()
        for connection in connections:
            if not connection.issuance_lock_key:
                continue
            acquired_at = connection.issuance_lock_acquired_at
            lock_age = datetime.now(timezone.utc).replace(tzinfo=None) - acquired_at if acquired_at else timedelta.max
            lock_document = FiscalDocument.query.filter_by(
                company_id=company_id, connection_id=connection.id,
                idempotency_key=connection.issuance_lock_key,
            ).first()
            if lock_age < timedelta(minutes=10) or lock_document is None:
                raise ValueError(
                    "La empresa está preparando una emisión fiscal ARCA. "
                    "Esperá a que termine o conciliá el intento antes de modificar otra venta."
                )

        documents = (
            FiscalDocument.query.filter_by(
                company_id=company_id,
                source_type="sale",
                source_id=sale_id,
            )
            .order_by(FiscalDocument.id.desc())
            .all()
        )
        if operation == "delete" and documents:
            raise ValueError(
                "No se puede eliminar físicamente una venta vinculada a un intento fiscal ARCA. "
                "Conservá el historial del comprobante y su auditoría."
            )

        blocking = next(
            (
                document for document in reversed(documents)
                if (getattr(document, "status", "") or "").strip().lower()
                in {"authorized", "pending", "unknown"}
            ),
            None,
        )
        if blocking is None:
            return

        status = (getattr(blocking, "status", "") or "").strip().lower()
        if status == "authorized":
            raise ValueError(
                "La venta tiene un comprobante autorizado por ARCA (CAE). "
                "No se puede editar ni anular la venta original: la corrección fiscal requiere una nota de crédito "
                "y un nuevo comprobante. Esa función todavía no está habilitada."
            )
        raise ValueError(
            "La venta tiene un intento ARCA pendiente o indeterminado. "
            "Primero consultá y conciliá su resultado con ARCA; no edites ni anules la operación mientras tanto."
        )

    def create_sale_from_items(self, *, items, data, json_response=False, trusted_line_snapshots=None):
        from app import CashMovement, Client, Payment, Sale, SaleItem, db, record_audit, scope_query_to_company, utcnow

        sale = None
        final_total = Decimal("0.00")
        try:
            current_app.logger.info(
                "[sales] checkout procesado: company_id=%s user_id=%s item_count=%s json_response=%s",
                getattr(current_user, "company_id", None),
                getattr(current_user, "id", None),
                len(items or {}),
                json_response,
            )
            checkout_token = ValidationService.sanitize_checkout_token(data.get("checkout_token") or data.get("checkoutToken"))
            company_id = getattr(current_user, "company_id", None)
            quote_snapshot = None

            # A quote conversion is identified server-side by quote_id, not only by
            # a browser-generated token. This makes the conversion authoritative even
            # when the POS JS token is regenerated or stale.
            requested_quote_id = data.get("quote_id") or data.get("quoteId")
            if requested_quote_id not in (None, ""):
                try:
                    requested_quote_id = int(requested_quote_id)
                except (TypeError, ValueError):
                    raise ValueError("Presupuesto de origen inválido.")
                if requested_quote_id <= 0:
                    raise ValueError("Presupuesto de origen inválido.")

            token_quote_id = None
            if checkout_token and checkout_token.startswith("quote-cart-"):
                raw_quote_id = checkout_token[len("quote-cart-"):]
                if not raw_quote_id.isdigit():
                    raise ValueError("Token de presupuesto inválido.")
                token_quote_id = int(raw_quote_id)

            if requested_quote_id is not None and token_quote_id not in (None, requested_quote_id):
                raise ValueError("El presupuesto y el token de conversión no coinciden.")

            quote_id = requested_quote_id or token_quote_id
            if checkout_token:
                existing_sale = scope_query_to_company(Sale.query, Sale).filter(Sale.client_txn_id == checkout_token).first()
                if existing_sale is not None:
                    if json_response:
                        return jsonify({"sale_id": existing_sale.id, "redirect_url": url_for("sales.success", sale_id=existing_sale.id)})
                    return redirect(url_for("sales.success", sale_id=existing_sale.id))

            if quote_id is not None:
                from app import Quote
                early_quote = (
                    scope_query_to_company(Quote.query, Quote)
                    .filter(Quote.id == int(quote_id))
                    .first()
                )
                if early_quote is None:
                    raise ValueError("No se encontró el presupuesto de origen.")
                # Preserve the seller-level authorization that the locked
                # conversion path enforces below. An idempotent retry must not
                # become a shortcut to another seller's converted sale.
                if (
                    getattr(current_user, "role", None) not in {"admin", "superadmin"}
                    and int(early_quote.seller_id or 0) != int(getattr(current_user, "id", 0) or 0)
                ):
                    raise ValueError("No tenés permiso para convertir este presupuesto.")
                if early_quote.converted_sale_id:
                    existing_sale = (
                        scope_query_to_company(Sale.query, Sale)
                        .filter(Sale.id == early_quote.converted_sale_id)
                        .first()
                    )
                    if existing_sale is not None:
                        if json_response:
                            return jsonify({"sale_id": existing_sale.id, "redirect_url": url_for("sales.success", sale_id=existing_sale.id)})
                        return redirect(url_for("sales.success", sale_id=existing_sale.id))
                    raise ValueError("El presupuesto ya figura convertido pero no se encontró su venta.")

            # Resolve completed idempotent requests before requiring mutable cash
            # session state. Keep this before the locked quote read to preserve the
            # established CashSession -> Quote lock order for new conversions.
            cash_session = self._require_open_cash_session(json_response=json_response)
            if cash_session is None:
                return redirect(url_for("cash.index"))
            if isinstance(cash_session, tuple):
                return cash_session

            if quote_id is not None:
                from app import Quote, QuoteItem
                quote_snapshot = (
                    scope_query_to_company(
                        Quote.query.options(selectinload(Quote.items)),
                        Quote,
                    )
                    .filter(Quote.id == int(quote_id))
                    .with_for_update()
                    .first()
                )
                if quote_snapshot is None:
                    raise ValueError("No se encontró el presupuesto de origen.")
                if getattr(current_user, "role", None) not in {"admin", "superadmin"} and int(quote_snapshot.seller_id or 0) != int(current_user.id or 0):
                    raise ValueError("No tenés permiso para convertir este presupuesto.")

                quote_status = str(getattr(quote_snapshot, "status", "") or "").strip().upper()
                ai_origin = str(getattr(quote_snapshot, "observations", "") or "").strip() == "Pedido generado por el Vendedor 24 hs de StockARmobile."
                allowed_quote_statuses = {"APROBADO", "ENVIADO"} if ai_origin else {"APROBADO"}
                if quote_status not in allowed_quote_statuses:
                    raise ValueError("Solo se puede convertir un presupuesto aprobado.")

                if quote_snapshot.expires_at is not None and quote_snapshot.expires_at < utcnow():
                    raise ValueError("El presupuesto está vencido. Revisá el presupuesto antes de convertirlo.")

                # AI-paid quotes are normally finalized by their payment flow; a manual
                # POS conversion is only allowed while the payment is not approved.
                ai_payment = (
                    scope_query_to_company(Payment.query, Payment)
                    .filter(
                        Payment.provider == "mercadopago_ai_order",
                        Payment.external_reference.like(f"flow:ai_order|company_id:{int(company_id)}|quote_id:{int(quote_snapshot.id)}|%"),
                    )
                    .order_by(Payment.id.desc())
                    .first()
                )
                if ai_payment is not None and str(ai_payment.status or "").lower() == "approved":
                    raise ValueError("El pago del pedido IA ya fue aprobado; la venta debe confirmarse desde el flujo de pago.")

                # The quote token is canonical and idempotent for this conversion.
                checkout_token = f"quote-cart-{int(quote_snapshot.id)}"
                if quote_snapshot.converted_sale_id:
                    existing_sale = scope_query_to_company(Sale.query, Sale).filter(Sale.id == quote_snapshot.converted_sale_id).first()
                    if existing_sale is not None:
                        if json_response:
                            return jsonify({"sale_id": existing_sale.id, "redirect_url": url_for("sales.success", sale_id=existing_sale.id)})
                        return redirect(url_for("sales.success", sale_id=existing_sale.id))
                    raise ValueError("El presupuesto ya figura convertido pero no se encontró su venta.")

            client_id = data.get("client_id") or data.get("cliente_id") or None
            if quote_snapshot is not None:
                # For quote conversion, the quote's saved customer is authoritative.
                client_id = quote_snapshot.client_id
            parsed_client_id = None
            if client_id not in (None, ""):
                try:
                    parsed_client_id = int(client_id)
                except (TypeError, ValueError):
                    raise ValueError("Cliente inválido para esta empresa.")
            client_query = (
                scope_query_to_company(Client.query, Client).filter(Client.id == parsed_client_id)
                if parsed_client_id
                else None
            )
            if client_query is not None and quote_snapshot is None and trusted_line_snapshots is None:
                client_query = client_query.filter(Client.active.is_(True))
            client = client_query.first() if client_query is not None else None
            if parsed_client_id and client is None:
                raise ValueError("El cliente seleccionado no pertenece a tu empresa.")

            preserve_server_discounts = quote_snapshot is not None or trusted_line_snapshots is not None
            line_overrides = DiscountService.sanitize_line_discounts(
                data.get("line_discounts") or data.get("line_discount_overrides") or {},
                user=current_user,
                preserve=(data.get("line_discounts") or data.get("line_discount_overrides") or {})
                if preserve_server_discounts else None,
            )
            data = DiscountService.sanitize_manual_adjustments(
                data,
                user=current_user,
                preserve=preserve_server_discounts,
            )
            if preserve_server_discounts:
                data["line_discounts"] = line_overrides
            elif line_overrides:
                data["line_discounts"] = line_overrides
            else:
                data.pop("line_discounts", None)
                data.pop("line_discount_overrides", None)

            from stockarmobile.branch_context import get_active_branch_id, get_default_branch_id
            active_branch_id = get_active_branch_id()
            quote_branch_id = int(quote_snapshot.branch_id) if quote_snapshot is not None and quote_snapshot.branch_id else None
            if quote_branch_id is not None and active_branch_id is not None and quote_branch_id != int(active_branch_id):
                raise ValueError("El presupuesto pertenece a otra sucursal. Cambiá la sucursal activa para convertirlo.")
            operation_branch_id = quote_branch_id or active_branch_id or get_default_branch_id(company_id)
            lines = self._calculate_lines(
                items, lock_for_update=True,
                discount_overrides=line_overrides,
                branch_id=operation_branch_id,
            )
            if trusted_line_snapshots is not None:
                from services.wholesale_pricing_service import apply_price_snapshot
                lines = apply_price_snapshot(lines, trusted_line_snapshots)
            elif quote_snapshot is None:
                from services.wholesale_pricing_service import apply_wholesale_prices
                # POS accepts the server-resolved retail fallback when no valid
                # wholesale tier applies. The cart UI warns before the operator
                # confirms the sale; quotes and AI orders keep strict validation.
                lines = apply_wholesale_prices(lines, company_id=company_id, client=client)
            if quote_snapshot is not None:
                expected = {
                    int(item.product_id): {
                        "quantity": self._to_decimal(item.quantity),
                        "price": self._to_decimal(item.unit_price),
                        "discount": self._to_decimal(item.discount),
                        "price_source": getattr(item, "price_source", None) or "minorista",
                        "price_list_id": getattr(item, "price_list_id", None),
                        "wholesale_discount_percent": getattr(item, "wholesale_discount_percent", None),
                        "wholesale_reference_price": getattr(item, "wholesale_reference_price", None),
                    }
                    for item in quote_snapshot.items
                    if item.product_id
                }
                received = {int(line["product"].id): line for line in lines}
                if set(received) != set(expected):
                    raise ValueError("El carrito ya no coincide con el presupuesto. Volvé a cargar el presupuesto para conservar sus cargos.")
                for line in lines:
                    expected_line = expected[int(line["product"].id)]
                    if self._to_decimal(line["quantity"]) != expected_line["quantity"]:
                        raise ValueError("La cantidad del carrito fue modificada respecto del presupuesto.")
                    line["price"] = expected_line["price"]
                    # InventoryService already stores line discount as a total
                    # amount, not a per-unit amount.
                    line["discount"] = expected_line["discount"]
                    line["price_source"] = expected_line["price_source"]
                    line["price_list_id"] = expected_line["price_list_id"]
                    line["wholesale_discount_percent"] = expected_line["wholesale_discount_percent"]
                    line["wholesale_reference_price"] = expected_line["wholesale_reference_price"]
                promotion_results = []
            elif trusted_line_snapshots is not None:
                # The paid QR amount was calculated from this persisted snapshot.
                # Do not re-evaluate promotions or today's list prices at finalization.
                promotion_results = []
            elif trusted_line_snapshots is not None:
                promotion_results = []
            else:
                retail_lines = [line for line in lines if line.get("price_source") != "mayorista"]
                if retail_lines:
                    enriched_retail_lines, _ = PromotionEngine.apply_to_lines(
                        company_id=company_id,
                        lines=retail_lines,
                    )
                    promotion_results = []
                    for original, enriched in zip(retail_lines, enriched_retail_lines):
                        selected_discount, promotion_wins = DiscountService.prefer_promotion_discount(
                            original["discount"],
                            enriched["discount"],
                        )
                        original["discount"] = selected_discount
                        if promotion_wins:
                            original["promotion"] = enriched.get("promotion")
                            promotion = enriched.get("promotion")
                            if promotion is not None and promotion.promotion_name:
                                promotion_results.append(promotion)
                else:
                    promotion_results = []
            promotion_names = []
            for result in promotion_results:
                if result.promotion_name and result.promotion_name not in promotion_names:
                    promotion_names.append(result.promotion_name)
            if quote_snapshot is not None:
                line_discount_total = sum((self._to_decimal(item.discount or 0) for item in quote_snapshot.items), Decimal("0.00"))
                general_discount_snapshot = max(
                    self._to_decimal(quote_snapshot.discount or 0) - line_discount_total,
                    Decimal("0.00"),
                )
                pricing_data = {
                    "general_discount": general_discount_snapshot,
                    "discount_type": quote_snapshot.discount_type,
                    "discount_value": quote_snapshot.discount_value,
                    "discount_reason": quote_snapshot.discount_reason,
                    "discount_applied_amount": general_discount_snapshot,
                    "surcharge": quote_snapshot.surcharge,
                    "surcharge_type": quote_snapshot.surcharge_type,
                    "surcharge_value": quote_snapshot.surcharge_value,
                    "surcharge_reason": quote_snapshot.surcharge_reason,
                    "surcharge_applied_amount": quote_snapshot.surcharge,
                    "tax_amount": quote_snapshot.tax,
                }
                sale_totals = PricingService.calculate(
                    lines=[{"price": line["price"], "quantity": line["quantity"], "line_discount": line["discount"]} for line in lines],
                    data=pricing_data,
                    preserve_manual_adjustments=True,
                )
                expected_totals = {
                    "subtotal": self._to_decimal(quote_snapshot.subtotal),
                    "discount": self._to_decimal(quote_snapshot.discount),
                    "surcharge": self._to_decimal(quote_snapshot.surcharge),
                    "tax": self._to_decimal(quote_snapshot.tax),
                    "total": self._to_decimal(quote_snapshot.total_amount),
                }
                actual_totals = {
                    "subtotal": sale_totals["subtotal"],
                    "discount": sale_totals["line_discount_total"] + sale_totals["general_discount"],
                    "surcharge": sale_totals["surcharge"],
                    "tax": sale_totals["tax"],
                    "total": sale_totals["total"],
                }
                for key, expected_value in expected_totals.items():
                    if abs(actual_totals[key] - expected_value) > Decimal("0.01"):
                        raise ValueError(f"El total del presupuesto no coincide en {key}. Volvé a cargar el presupuesto.")
            else:
                sale_totals = PricingService.calculate(
                    lines=[{"price": line["price"], "quantity": line["quantity"], "line_discount": line["discount"]} for line in lines],
                    data=data,
                    preserve_manual_adjustments=trusted_line_snapshots is not None,
                )
            general_discount = sale_totals["general_discount"]
            surcharge = sale_totals["surcharge"]
            subtotal = sale_totals["subtotal"]
            discount = sale_totals["line_discount_total"]
            tax_total = sale_totals["tax"]
            final_total = sale_totals["total"]
            if trusted_line_snapshots is not None:
                try:
                    expected_qr_total = self._to_decimal(data.get("pos_expected_total"))
                except (TypeError, ValueError):
                    raise ValueError("Falta el importe validado del QR.")
                if abs(final_total - expected_qr_total) > Decimal("0.01"):
                    raise ValueError("El total calculado no coincide con el importe cobrado por el QR; no se creó la venta.")

            payment_split = PaymentService.normalize_split(total_amount=final_total, data=data)

            requiere_comprobante, tipo_comprobante, observacion_comprobante = ValidationService.resolve_comprobante_payload(data)
            if ValidationService.requires_identified_client(data, requiere_comprobante, tipo_comprobante) and client is None:
                raise ValueError("Para ese comprobante debés seleccionar un cliente.")

            sale = Sale(
                customer=client.name if client else "Consumidor final",
                subtotal=subtotal,
                discount=discount + general_discount,
                tax=tax_total,
                total_amount=final_total,
                payment_method=payment_split["primary_method"],
                secondary_payment_method=payment_split["secondary_method"],
                paid_amount=payment_split["primary_amount"],
                secondary_paid_amount=payment_split["secondary_amount"],
                surcharge=surcharge,
                discount_type=sale_totals["discount_adjustment"]["type"],
                discount_value=sale_totals["discount_adjustment"]["value"],
                discount_reason=(sale_totals["discount_adjustment"]["reason"] or ("Promoción: " + ", ".join(promotion_names) if promotion_names else None)),
                surcharge_type=sale_totals["surcharge_adjustment"]["type"],
                surcharge_value=sale_totals["surcharge_adjustment"]["value"],
                surcharge_reason=sale_totals["surcharge_adjustment"]["reason"],
                charges_json=(quote_snapshot.charges_json if quote_snapshot is not None else data.get("charges_json")),
                client_txn_id=checkout_token,
                document_type=data.get("document_type") or data.get("tipo_comprobante") or "venta",
                requiere_comprobante=requiere_comprobante,
                tipo_comprobante=tipo_comprobante,
                observacion_comprobante=observacion_comprobante or None,
                comprobante_emitido=False,
                status=SALE_STATUS_CONFIRMED,
                qr_reference=data.get("qr_reference"),
                note=data.get("note"),
                client_id=client.id if client else None,
                fiscal_receiver_snapshot_json=json.dumps(_fiscal_receiver_snapshot(client), ensure_ascii=False),
                fiscal_snapshot_captured_at=utcnow(),
                seller_id=current_user.id,
                company_id=company_id,
                branch_id=(getattr(cash_session, "branch_id", None) or operation_branch_id),
                cash_session_id=cash_session.id,
                date=utcnow(),
            )
            payment_breakdown = PaymentService.cash_breakdown(total_amount=final_total, payment_split=payment_split)
            db.session.add(sale)
            db.session.flush()

            from cash_treasury import record_sale_financial_movements
            record_sale_financial_movements(sale, payment_breakdown)

            cash_amount = self._to_decimal(payment_breakdown.get("efectivo", 0))
            if cash_amount > 0:
                db.session.add(
                    CashMovement(
                        session_id=cash_session.id,
                        user_id=getattr(current_user, "id", None),
                        company_id=company_id,
                        branch_id=sale.branch_id,
                        sale_id=sale.id,
                        movement_type="ingreso",
                        category="venta",
                        amount=cash_amount,
                        description=f"Venta #{sale.id}",
                    )
                )

            InventoryService.apply_stock(lines=lines, branch_id=sale.branch_id, source_type="sale", source_id=sale.id, user_id=getattr(current_user, "id", None))
            for idx, line in enumerate(lines):
                product = line["product"]
                calculated_line = sale_totals["lines"][idx]
                db.session.add(
                    SaleItem(
                        sale_id=sale.id,
                        product_id=product.id,
                        quantity=line["quantity"],
                        price=line["price"],
                        cost_price=self._to_decimal(product.cost_price),
                        discount=calculated_line["final_discount"],
                        price_source=line.get("price_source", "minorista"),
                        price_list_id=line.get("price_list_id"),
                        wholesale_discount_percent=line.get("wholesale_discount_percent"),
                        wholesale_reference_price=line.get("wholesale_reference_price"),
                        **_fiscal_product_snapshot(product),
                    )
                )

            # Keep the cash-session activity timeline complete for every sale,
            # including mixed/digital payments where no CashMovement row is created.
            db.session.flush()
            if cash_session is not None:
                from cash import _session_summary
                from cash_treasury import _record_session_event
                db.session.expire(cash_session, ["sales", "movements"])
                _record_session_event(
                    cash_session,
                    "venta",
                    note=f"Venta #{sale.id} por $ {final_total}",
                    summary=_session_summary(cash_session),
                    payload='{"sale_id":%d}' % int(sale.id),
                )

            self._mark_quote_as_converted(checkout_token, sale.id)

            db.session.commit()
            try:
                AuditService.record_success(
                    record_audit,
                    sale_id=sale.id,
                    final_total=final_total,
                    discount_amount=sale.discount,
                    discount_reason=sale.discount_reason,
                )
                db.session.commit()
            except Exception:
                db.session.rollback()
                current_app.logger.exception("[sales] no se pudo persistir auditoria post-venta: sale_id=%s", sale.id)
            session.pop(self._cart_key(), None)
        except IntegrityError:
            db.session.rollback()
            token = ValidationService.sanitize_checkout_token(data.get("checkout_token") or data.get("checkoutToken"))
            if token:
                existing_sale = scope_query_to_company(Sale.query, Sale).filter(Sale.client_txn_id == token).first()
                if existing_sale is not None:
                    if json_response:
                        return jsonify({"sale_id": existing_sale.id, "redirect_url": url_for("sales.success", sale_id=existing_sale.id)})
                    return redirect(url_for("sales.success", sale_id=existing_sale.id))
            if json_response:
                return jsonify({"error": "No se pudo completar la venta. Revisa los datos e intenta nuevamente."}), 400
            flash("No se pudo completar la venta por un conflicto de concurrencia.", "danger")
            return redirect(url_for("sales.new_sale"))
        except Exception as exc:
            db.session.rollback()
            try:
                AuditService.record_error(record_audit, error=exc)
                db.session.commit()
            except Exception:
                db.session.rollback()
                current_app.logger.exception("[sales] no se pudo persistir auditoria de error")
            if json_response:
                message = str(exc)
                if isinstance(exc, ValueError):
                    current_app.logger.warning("[sales] checkout rechazado: %s", message)
                safe_message = message if isinstance(exc, ValueError) else "No se pudo completar la venta. Revisa los datos e intenta nuevamente."
                return jsonify({"error": safe_message}), 400
            flash(f"No se pudo completar la venta: {exc}", "danger")
            return redirect(url_for("sales.new_sale"))

        if json_response:
            return jsonify({"sale_id": sale.id, "redirect_url": url_for("sales.success", sale_id=sale.id)})
        flash(f"Venta #{sale.id} realizada con exito. Total: ${final_total:.2f}", "success")
        return redirect(url_for("sales.success", sale_id=sale.id))

    def _lock_sale_for_update(self, sale):
        """Serialize lifecycle changes and reload the sale/items after acquiring the row lock."""
        from app import Sale, SaleItem, db, scope_query_to_company

        query = scope_query_to_company(
            Sale.query.options(selectinload(Sale.items).selectinload(SaleItem.product)),
            Sale,
        )
        locked_sale = (
            query.filter(Sale.id == int(sale.id))
            .with_for_update()
            .populate_existing()
            .first()
        )
        if locked_sale is None:
            raise ValueError("La venta ya no existe o no pertenece a la empresa activa.")

        # The collection may have been loaded by the route before the lock was
        # acquired. Force its next access to read the rows committed by the
        # previous lifecycle operation.
        db.session.expire(locked_sale, ["items"])
        return locked_sale

    def _lock_products_for_sale_update(self, product_ids):
        """Lock all products touched by an edit in stable order before changing stock."""
        from app import Product, db, scope_query_to_company

        normalized_ids = sorted({int(product_id) for product_id in (product_ids or []) if int(product_id) > 0})
        if not normalized_ids:
            return {}
        rows = (
            scope_query_to_company(db.session.query(Product), Product)
            .filter(Product.id.in_(normalized_ids))
            .order_by(Product.id.asc())
            .with_for_update()
            .populate_existing()
            .all()
        )
        return {int(product.id): product for product in rows}

    def update_sale(
        self,
        *,
        sale,
        form,
        reason,
        current_open_cash_session,
        sale_snapshot,
        json_dumps,
    ):
        from app import CashMovement, Client, Product, SaleItem, SaleModificationHistory, db, record_audit, scope_query_to_company, utcnow

        # Validate cheap input before acquiring locks, then refresh and lock the
        # authoritative sale row before reading its items or touching stock/cash.
        ValidationService.validate_edit_reason(reason)
        sale = self._lock_sale_for_update(sale)
        self._ensure_fiscal_sale_mutable(sale, operation="edit")

        # A cancelled sale is immutable: editing it would reverse/reapply stock and
        # rewrite cash movements while leaving its cancelled status intact.
        sale_status = str(getattr(sale, "status", "") or "").strip().lower()
        if sale_status in {"anulada", "anulado", "cancelada", "cancelado", "cancelled", "canceled", "void", "voided"}:
            raise ValueError("No se puede editar una venta anulada.")

        existing_line_discount_total = sum(self._to_decimal(item.discount or 0) for item in sale.items)
        sale_order_discount_default = max(self._to_decimal(sale.discount or 0) - existing_line_discount_total, Decimal("0.00"))
        previous_snapshot = sale_snapshot(sale)

        product_ids = form.getlist("product_id")
        quantities = form.getlist("quantity")
        prices = form.getlist("price")
        discounts = form.getlist("discount")
        row_deletes = form.getlist("remove_item")
        if not DiscountService.can_apply_manual_discounts(current_user):
            existing_line_discounts = {
                int(item.product_id): self._to_decimal(item.discount or 0)
                for item in sale.items
            }
            for index, raw_product_id in enumerate(product_ids):
                if index < len(row_deletes) and ValidationService.is_truthy(row_deletes[index]):
                    continue
                if not raw_product_id:
                    continue
                try:
                    product_id = int(raw_product_id)
                    submitted_discount = self._to_decimal(discounts[index] if index < len(discounts) else 0)
                except (TypeError, ValueError):
                    raise ValueError("El descuento por línea no es válido.")
                if submitted_discount < Decimal("0"):
                    raise ValueError("El descuento por línea no puede ser negativo.")
                if submitted_discount != existing_line_discounts.get(product_id, Decimal("0")):
                    raise ValueError("No tenés permiso para modificar descuentos manuales.")

            submitted_general = self._to_decimal(
                form.get("order_discount")
                if form.get("order_discount") not in (None, "")
                else sale_order_discount_default
            )
            submitted_type = form.get("discount_type") or sale.discount_type
            submitted_value = form.get("discount_value") or (submitted_general if submitted_type else None)
            if (
                submitted_general != sale_order_discount_default
                or submitted_type != sale.discount_type
                or self._to_decimal(submitted_value or 0) != self._to_decimal(sale.discount_value or 0)
            ):
                raise ValueError("No tenés permiso para modificar descuentos generales.")
        product_id_values = []
        for raw_value in product_ids:
            raw_value = (raw_value or "").strip()
            if raw_value:
                product_id_values.append(int(raw_value))

        # Pre-lock the union of old and new products in one deterministic order.
        # Otherwise editing a sale to add a lower-ID product after restoring a
        # higher-ID old product can invert locks and deadlock another checkout.
        product_ids_to_lock = set(product_id_values)
        product_ids_to_lock.update(
            int(item.product_id) for item in sale.items if getattr(item, "product_id", None)
        )
        products_by_id = self._lock_products_for_sale_update(product_ids_to_lock)

        existing_product_ids = {
            int(item.product_id) for item in sale.items if getattr(item, "product_id", None)
        }
        missing_existing_products = sorted(existing_product_ids - set(products_by_id))
        if missing_existing_products:
            raise ValueError(
                "No se puede editar la venta: uno o más productos no pertenecen a la empresa activa."
            )

        def _resolve_product_for_sale_item(item):
            product_id = int(getattr(item, "product_id", 0) or 0)
            return products_by_id.get(product_id)

        InventoryService.reverse_stock(
            sale_items=sale.items,
            resolve_product_func=_resolve_product_for_sale_item,
            branch_id=getattr(sale, "branch_id", None),
            source_id=sale.id,
            user_id=getattr(current_user, "id", None),
        )
        order_discount = self._to_decimal(form.get("order_discount") or sale_order_discount_default or 0)
        discount_type = form.get("discount_type") or sale.discount_type
        discount_value = form.get("discount_value") or (order_discount if discount_type else None)
        discount_reason = (form.get("discount_reason") or sale.discount_reason or "").strip() or None
        surcharge_type = form.get("surcharge_type") or sale.surcharge_type
        surcharge_value = form.get("surcharge_value") or (sale.surcharge if surcharge_type else None)
        surcharge_reason = (form.get("surcharge_reason") or sale.surcharge_reason or "").strip() or None
        note = (form.get("note") or sale.note or "").strip() or None
        client_id = form.get("client_id") or None
        client = scope_query_to_company(Client.query.filter_by(id=int(client_id), active=True), Client).first() if client_id else None

        new_lines = InventoryService.build_edit_lines(
            product_ids=product_ids,
            quantities=quantities,
            prices=prices,
            discounts=discounts,
            row_deletes=row_deletes,
            products_by_id=products_by_id,
            to_decimal=self._to_decimal,
            is_truthy=ValidationService.is_truthy,
            branch_id=getattr(sale, "branch_id", None),
            allow_inactive=True,
        )
        ValidationService.validate_edit_lines(new_lines)

        InventoryService.apply_stock(
            lines=new_lines,
            branch_id=getattr(sale, "branch_id", None),
            source_type="sale_edit",
            source_id=sale.id,
            user_id=getattr(current_user, "id", None),
            allow_inactive=True,
        )

        sale_totals = TotalsService.calculate(
            [{"price": line["price"], "quantity": line["quantity"], "line_discount": line["discount"]} for line in new_lines],
            general_discount=order_discount,
            surcharge=sale.surcharge or 0,
            discount_type=discount_type,
            discount_value=discount_value,
            discount_reason=discount_reason,
            surcharge_type=surcharge_type,
            surcharge_value=surcharge_value,
            surcharge_reason=surcharge_reason,
        )

        payment_method = form.get("payment_method") or sale.payment_method or "EFECTIVO"
        sale.payment_method = payment_method
        sale.secondary_payment_method = None
        payment_breakdown = PaymentService.cash_breakdown(
            total_amount=sale_totals["total"],
            payment_split={
                "primary_method": payment_method,
                "secondary_method": None,
                "primary_amount": sale_totals["total"],
                "secondary_amount": Decimal("0.00"),
            },
        )

        sale.customer = client.name if client else (sale.customer or "Consumidor final")
        sale.client_id = client.id if client else None
        sale.fiscal_receiver_snapshot_json = json.dumps(_fiscal_receiver_snapshot(client), ensure_ascii=False)
        sale.fiscal_snapshot_captured_at = utcnow()
        sale.note = note
        sale.subtotal = sale_totals["subtotal"]
        sale.discount = sale_totals["line_discount_total"] + sale_totals["general_discount"]
        sale.surcharge = sale_totals["surcharge"]
        sale.discount_type = sale_totals["discount_adjustment"]["type"]
        sale.discount_value = sale_totals["discount_adjustment"]["value"]
        sale.discount_reason = sale_totals["discount_adjustment"]["reason"]
        sale.surcharge_type = sale_totals["surcharge_adjustment"]["type"]
        sale.surcharge_value = sale_totals["surcharge_adjustment"]["value"]
        sale.surcharge_reason = sale_totals["surcharge_adjustment"]["reason"]
        # A manual edit invalidates the original quote charge snapshot; the
        # ticket will fall back to the persisted sale-level adjustments.
        sale.charges_json = None
        sale.tax = sale_totals["tax"]
        sale.total_amount = sale_totals["total"]
        sale.paid_amount = payment_breakdown.get("efectivo", sale_totals["total"])
        sale.secondary_paid_amount = Decimal("0.00")
        sale.status = sale.status or SALE_STATUS_CONFIRMED

        for item in list(sale.items):
            db.session.delete(item)

        for line in new_lines:
            db.session.add(
                SaleItem(
                    sale_id=sale.id,
                    product_id=line["product"].id,
                    quantity=float(line["quantity"]),
                    price=line["price"],
                    cost_price=self._to_decimal(line["product"].cost_price),
                    discount=line["discount"],
                    **_fiscal_product_snapshot(line["product"]),
                )
            )

        cash_movement = CashMovement.query.filter_by(sale_id=sale.id).first()
        cash_amount = self._to_decimal(payment_breakdown.get("efectivo", 0))
        open_cash_session = current_open_cash_session()
        if cash_movement is not None:
            if cash_amount > 0:
                cash_movement.amount = cash_amount
                cash_movement.session_id = sale.cash_session_id or cash_movement.session_id
                cash_movement.user_id = current_user.id
                cash_movement.company_id = sale.company_id
                cash_movement.branch_id = sale.branch_id
                cash_movement.description = f"Venta #{sale.id} editada"
            else:
                db.session.delete(cash_movement)
        elif cash_amount > 0:
            if open_cash_session is None and not sale.cash_session_id:
                raise ValueError("Debes tener una caja abierta para registrar un cobro en efectivo.")
            db.session.add(
                CashMovement(
                    session_id=sale.cash_session_id or (open_cash_session.id if open_cash_session else None),
                    user_id=getattr(current_user, "id", None),
                    company_id=sale.company_id,
                    branch_id=sale.branch_id,
                    sale_id=sale.id,
                    movement_type="ingreso",
                    category="venta",
                    amount=cash_amount,
                    description=f"Venta #{sale.id} editada",
                )
            )

        new_snapshot = {
            "sale": {
                "id": sale.id,
                "customer": sale.customer,
                "subtotal": float(sale_totals["subtotal"] or 0),
                "discount": float((sale_totals["line_discount_total"] + sale_totals["general_discount"]) or 0),
                "tax": float(sale_totals["tax"] or 0),
                "total_amount": float(sale_totals["total"] or 0),
                "payment_method": payment_method,
                "secondary_payment_method": None,
                "paid_amount": float(payment_breakdown.get("efectivo", sale_totals["total"]) or 0),
                "secondary_paid_amount": 0.0,
                "note": sale.note,
                "status": sale.status,
            },
            "items": [
                {
                    "product_id": line["product"].id,
                    "product_name": line["product"].name,
                    "unit_measure": line["product"].unit_measure,
                    "quantity": float(line["quantity"]),
                    "price": float(line["price"]),
                    "discount": float(line["discount"]),
                    "total_amount": float((line["price"] * line["quantity"]) - line["discount"]),
                }
                for line in new_lines
            ],
        }
        modification = SaleModificationHistory(
            sale_id=sale.id,
            company_id=sale.company_id,
            user_id=getattr(current_user, "id", None),
            reason=reason,
            previous_data=json_dumps(previous_snapshot),
            new_data=json_dumps(new_snapshot),
        )
        db.session.add(modification)
        db.session.flush()
        from cash_treasury import reconcile_sale_financial_movements
        reconcile_sale_financial_movements(
            sale,
            payment_breakdown,
            revision_id=modification.id,
        )
        db.session.flush()
        self._record_cash_session_sale_event(
            sale,
            "venta_editada",
            f"Venta #{sale.id} editada: {reason}",
        )

        AuditService.record_update(record_audit, sale_id=sale.id, reason=reason)
        db.session.commit()
        return sale

    def _record_cash_session_sale_event(self, sale, event_type, note):
        """Append a sale lifecycle event without rewriting a closed cash snapshot."""
        from app import CashSession, db
        if not getattr(sale, "cash_session_id", None):
            return None
        cash_session = CashSession.query.filter_by(
            id=int(sale.cash_session_id),
            company_id=int(sale.company_id),
        ).first()
        if cash_session is None:
            return None
        from cash_treasury import _record_session_event
        summary = None
        if str(getattr(cash_session, "status", "") or "").lower() == "abierta":
            from cash import _session_summary
            db.session.expire(cash_session, ["sales", "movements"])
            summary = _session_summary(cash_session)
        payload = '{"sale_id":%d}' % int(sale.id)
        return _record_session_event(
            cash_session,
            event_type,
            note=note,
            summary=summary,
            payload=payload,
        )

    def _sync_crm_opportunity_after_sale_annulment(self, sale):
        from app import utcnow
        from crm_models import CRMOpportunity

        now = utcnow()
        opportunities = CRMOpportunity.query.filter_by(
            company_id=sale.company_id,
            sale_id=sale.id,
        ).all()
        for opportunity in opportunities:
            opportunity.stage = "perdido"
            opportunity.status = "closed"
            opportunity.probability = 0
            previous_notes = (opportunity.notes or "").strip()
            audit_note = f"Venta #{sale.id} anulada el {now:%d/%m/%Y %H:%M}."
            opportunity.loss_reason = audit_note
            if audit_note not in previous_notes:
                opportunity.notes = f"{previous_notes}\n{audit_note}".strip()
            opportunity.updated_at = now

    def cancel_sale(self, *, sale, detail):
        from app import db, record_audit

        sale = self._lock_sale_for_update(sale)
        self._ensure_fiscal_sale_mutable(sale, operation="cancel")
        ValidationService.validate_cancel_status(getattr(sale, "status", None))
        from cash_treasury import reverse_sale_financial_movements
        reverse_sale_financial_movements(sale, reason="cancelación")
        sale.status = "anulada"
        self._record_cash_session_sale_event(
            sale,
            "venta_anulada",
            detail or f"Venta #{sale.id} anulada.",
        )
        self._sync_crm_opportunity_after_sale_annulment(sale)
        AuditService.record_cancel(record_audit, sale_id=sale.id, detail=detail)
        db.session.commit()
        return sale

    def annul_sale(self, *, sale, resolve_product_for_item, detail):
        from app import CashMovement, db, record_audit

        ValidationService.validate_delete_role(getattr(current_user, "role", None))
        sale = self._lock_sale_for_update(sale)
        self._ensure_fiscal_sale_mutable(sale, operation="annul")
        ValidationService.validate_annul_status(
            getattr(sale, "status", None),
            comprobante_emitido=bool(getattr(sale, "comprobante_emitido", False)),
        )
        from cash_treasury import reverse_sale_financial_movements
        reverse_sale_financial_movements(sale, reason="anulación")
        CashMovement.query.filter_by(sale_id=sale.id).delete(synchronize_session=False)
        InventoryService.reverse_stock(
            sale_items=sale.items,
            resolve_product_func=resolve_product_for_item,
            branch_id=getattr(sale, "branch_id", None),
            source_id=sale.id,
            user_id=getattr(current_user, "id", None),
        )
        sale.status = "anulada"
        self._record_cash_session_sale_event(
            sale,
            "venta_anulada",
            detail or f"Venta #{sale.id} anulada por administrador.",
        )
        self._sync_crm_opportunity_after_sale_annulment(sale)
        AuditService.record_cancel(
            record_audit,
            sale_id=sale.id,
            detail=detail or f"Venta #{sale.id} anulada por administrador.",
        )
        db.session.commit()
        return sale

    def delete_sale(self, *, sale, resolve_product_for_item):
        from app import CashMovement, db, record_audit

        ValidationService.validate_delete_role(getattr(current_user, "role", None))
        sale = self._lock_sale_for_update(sale)
        self._ensure_fiscal_sale_mutable(sale, operation="delete")
        if not ValidationService.can_hard_delete(getattr(sale, "status", None)):
            raise ValueError(
                "Las ventas confirmadas no se eliminan físicamente. Deben anularse para conservar el historial."
            )
        CashMovement.query.filter_by(sale_id=sale.id).delete(synchronize_session=False)
        InventoryService.reverse_stock(
            sale_items=sale.items,
            resolve_product_func=resolve_product_for_item,
            branch_id=getattr(sale, "branch_id", None),
            source_id=sale.id,
            user_id=getattr(current_user, "id", None),
        )
        AuditService.record_delete(record_audit, sale_id=sale.id, total_amount=sale.total_amount)
        db.session.delete(sale)
        db.session.commit()
        return sale
