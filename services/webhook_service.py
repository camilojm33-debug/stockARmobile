"""Procesamiento idempotente de webhooks de Mercado Pago."""

from __future__ import annotations

from datetime import datetime, timezone
from math import isfinite
import json

from services.billing_notification_service import NotificationService
from services.invoice_service import InvoiceService
from services.mercadopago_service import MercadoPagoService
from services.referral_service import ReferralService
from services.subscription_service import SubscriptionService


class WebhookService:
    def __init__(self):
        self.mp_service = MercadoPagoService()

    @staticmethod
    def _preference_contract_amount(*, company_id: int, subscription_id: int, external_reference: str, preference_id: str | None, plan) -> dict | None:
        """Recover the original QR price from the persisted checkout preference history."""
        from app import PaymentHistory

        rows = (
            PaymentHistory.query
            .filter_by(
                company_id=company_id,
                subscription_id=subscription_id,
                event="checkout_preference_created",
            )
            .order_by(PaymentHistory.id.desc())
            .all()
        )
        wanted_reference = str(external_reference or "").strip()
        wanted_preference_id = str(preference_id or "").strip()
        for row in rows:
            if wanted_preference_id and not wanted_reference and str(row.event_id or "").strip() != wanted_preference_id:
                continue
            try:
                payload = json.loads(row.payload_json or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            saved_reference = str(payload.get("external_reference") or "").strip()
            if wanted_reference and saved_reference and saved_reference != wanted_reference:
                continue
            try:
                amount = float(payload.get("stockarmobile_contracted_amount_ars"))
            except (TypeError, ValueError, OverflowError):
                amount = 0.0
            currency = str(
                payload.get("stockarmobile_contracted_currency")
                or ""
            ).strip().upper()
            if amount <= 0:
                items = payload.get("items") or []
                total = 0.0
                item_currency = ""
                if isinstance(items, list):
                    try:
                        for item in items:
                            if not isinstance(item, dict):
                                continue
                            unit_price = float(item.get("unit_price") or 0)
                            quantity = float(item.get("quantity") or 1)
                            if unit_price <= 0 or quantity <= 0:
                                total = 0.0
                                break
                            total += unit_price * quantity
                            item_currency = str(item.get("currency_id") or item_currency or "").strip().upper()
                    except (TypeError, ValueError, OverflowError):
                        total = 0.0
                amount = total
                currency = item_currency
            if amount > 0 and isfinite(amount):
                return {
                    "amount": amount,
                    "currency": currency or str(getattr(plan, "currency", "ARS") or "ARS").strip().upper(),
                    "preference_id": str(row.event_id or "").strip() or None,
                }
        return None

    def _event_key(self, payload: dict) -> str:
        # Mercado Pago assigns a unique notification ID to each webhook delivery.
        # The resource ID must not be the generic dedupe key because the same
        # subscription/preapproval can emit multiple state-change notifications.
        event_type = payload.get("type") or payload.get("topic") or "unknown"
        notification_id = str(payload.get("id") or "").strip()
        if notification_id:
            return f"{event_type}:notification:{notification_id}"
        data = payload.get("data") or {}
        data_id = str(data.get("id") or "none")
        return f"{event_type}:{data_id}"

    @staticmethod
    def _event_can_be_retried(event) -> bool:
        """Only completed webhook records are deduplicated permanently."""
        status = str(getattr(event, "status", "") or "").strip().lower()
        return status in {"", "processing", "failed", "error", "retry", "pending"}

    def persist_failed_authorized_payment(
        self,
        *,
        db_session,
        headers: dict,
        payload: dict,
    ) -> bool:
        """Persist a retryable record after a signed authorized-payment webhook fails.

        The normal webhook route rolls back the business transaction when provider
        synchronization fails. Persisting the verified delivery in a separate
        transaction makes it visible to the reconciler. Terminal records are not
        downgraded, and bounded-retry diagnostics survive later provider redeliveries.
        """
        from app import WebhookEvent

        event_type = payload.get("type") or payload.get("topic") or "unknown"
        if event_type != "subscription_authorized_payment":
            return False
        data = payload.get("data") or {}
        data_id = str(data.get("id") or payload.get("id") or "").strip()
        normalized_headers = {
            str(key or "").strip().lower(): str(value or "").strip()
            for key, value in (headers or {}).items()
        }
        request_id = normalized_headers.get("x-request-id", "")
        signature = normalized_headers.get("x-signature", "")
        if not self.mp_service.validate_webhook_signature(
            request_id=request_id,
            x_signature=signature,
            data_id=data_id,
        ):
            return False

        event_key = self._event_key(payload)
        existing = (
            db_session.query(WebhookEvent)
            .filter_by(event_key=event_key)
            .with_for_update()
            .first()
        )
        if existing is not None:
            if not self._event_can_be_retried(existing):
                return False
            preserved_metadata = {}
            try:
                prior_payload = json.loads(existing.payload_json or "{}")
                if isinstance(prior_payload, dict):
                    for key in (
                        "_billing_reconciliation_attempts",
                        "_billing_reconciliation_last_error",
                    ):
                        if key in prior_payload:
                            preserved_metadata[key] = prior_payload[key]
            except (TypeError, ValueError):
                preserved_metadata = {}
            failed_payload = dict(payload)
            failed_payload.update(preserved_metadata)
            existing.status = "failed"
            existing.payload_json = json.dumps(failed_payload, ensure_ascii=False)
        else:
            db_session.add(
                WebhookEvent(
                    provider="mercadopago",
                    event_key=event_key,
                    event_type=event_type,
                    status="failed",
                    payload_json=json.dumps(payload, ensure_ascii=False),
                )
            )
        db_session.commit()
        return True

    @staticmethod
    def _parse_mp_datetime(value: str | None):
        if not value:
            return None
        raw = str(value).strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)

    @staticmethod
    def _event_updated_at(payment_data: dict):
        return WebhookService._parse_mp_datetime(payment_data.get("date_last_updated") or payment_data.get("date_approved"))

    @staticmethod
    def _payment_event_key(payment_data: dict, fallback_key: str) -> str:
        payment_id = str(payment_data.get("id") or "")
        if not payment_id:
            return fallback_key
        status = (payment_data.get("status") or "pending").lower()
        updated_at = payment_data.get("date_last_updated") or payment_data.get("date_approved") or "na"
        return f"payment:{payment_id}:{status}:{updated_at}"

    @staticmethod
    def _external_reference_parts(external_reference: str) -> dict:
        return {
            segment.split(":", 1)[0]: segment.split(":", 1)[1]
            for segment in str(external_reference or "").split("|")
            if ":" in segment
        }

    @staticmethod
    def _merge_pos_sale_draft_payload(payment, payment_data: dict, external_reference: str | None) -> str:
        """Keep the immutable POS sale snapshot when Mercado Pago updates a QR draft."""
        try:
            previous = json.loads(getattr(payment, "payload_json", None) or "{}")
        except (TypeError, ValueError):
            previous = {}
        if not isinstance(previous, dict) or previous.get("flow") != "pos_sale":
            return json.dumps(payment_data, ensure_ascii=False)

        snapshot = previous.get("snapshot")
        if not isinstance(snapshot, dict):
            return json.dumps(payment_data, ensure_ascii=False)

        snapshot = dict(snapshot)
        reference_parts = WebhookService._external_reference_parts(
            external_reference or getattr(payment, "external_reference", None)
        )
        metadata = payment_data.get("metadata") if isinstance(payment_data.get("metadata"), dict) else {}

        def _optional_positive_id(value, label):
            if value in (None, ""):
                return None
            try:
                parsed = int(value)
            except (TypeError, ValueError):
                raise RuntimeError(f"Webhook Mercado Pago POS con {label} inválido.") from None
            if parsed <= 0:
                raise RuntimeError(f"Webhook Mercado Pago POS con {label} inválido.")
            return parsed

        snapshot_branch_id = _optional_positive_id(snapshot.get("branch_id"), "sucursal guardada")
        reference_branch_id = _optional_positive_id(reference_parts.get("branch_id"), "sucursal en external_reference")
        metadata_branch_id = _optional_positive_id(metadata.get("branch_id"), "sucursal en metadata")
        supplied_branch_ids = {
            value for value in (reference_branch_id, metadata_branch_id) if value is not None
        }
        if len(supplied_branch_ids) > 1:
            raise RuntimeError("Webhook Mercado Pago POS con sucursales distintas en referencia y metadata.")
        supplied_branch_id = next(iter(supplied_branch_ids), None)
        if (
            snapshot_branch_id is not None
            and supplied_branch_id is not None
            and snapshot_branch_id != supplied_branch_id
        ):
            raise RuntimeError("Webhook Mercado Pago POS con sucursal distinta al borrador original.")
        if snapshot_branch_id is None and supplied_branch_id is not None:
            snapshot["branch_id"] = supplied_branch_id

        cash_session_id = _optional_positive_id(
            snapshot.get("cash_session_id"), "caja guardada"
        )
        reference_cash_session_id = _optional_positive_id(
            reference_parts.get("cash_session_id"), "caja en external_reference"
        )
        metadata_cash_session_id = _optional_positive_id(
            metadata.get("cash_session_id"), "caja en metadata"
        )
        supplied_cash_session_ids = {
            value
            for value in (reference_cash_session_id, metadata_cash_session_id)
            if value is not None
        }
        if len(supplied_cash_session_ids) > 1:
            raise RuntimeError("Webhook Mercado Pago POS con cajas distintas en referencia y metadata.")
        supplied_cash_session_id = next(iter(supplied_cash_session_ids), None)
        if (
            cash_session_id is not None
            and supplied_cash_session_id is not None
            and cash_session_id != supplied_cash_session_id
        ):
            raise RuntimeError("Webhook Mercado Pago POS con caja distinta al borrador original.")
        if cash_session_id is None and supplied_cash_session_id is not None:
            snapshot["cash_session_id"] = supplied_cash_session_id

        merged_payload = dict(payment_data)
        merged_payload["flow"] = "pos_sale"
        merged_payload["snapshot"] = snapshot
        if previous.get("sale_id") not in (None, ""):
            merged_payload["sale_id"] = previous["sale_id"]
        return json.dumps(merged_payload, ensure_ascii=False)

    @staticmethod
    def _merchant_connection_for_payment_event(*, data_id: str, payload: dict, Payment, MercadoPagoConnection):
        """Resolve the tenant before querying Mercado Pago with a seller token.

        Mercado Pago webhooks include user_id, which identifies the seller for whom
        the notification is sent. If we already persisted the payment, its company_id
        is the stronger local binding and wins over the webhook field.
        """
        payment = Payment.query.filter_by(payment_id=str(data_id or "")).first() if data_id else None
        if payment is not None and getattr(payment, "company_id", None):
            connection = MercadoPagoConnection.query.filter_by(company_id=payment.company_id).first()
            if connection is not None:
                return connection

        seller_id = str(payload.get("user_id") or "").strip()
        if not seller_id:
            return None
        return MercadoPagoConnection.query.filter_by(mp_user_id=seller_id).first()

    def process(self, *, db_session, headers: dict, payload: dict) -> dict:
        from app import Payment, Subscription, User, WebhookEvent

        generic_event_key = self._event_key(payload)
        event_key = generic_event_key
        event_type = payload.get("type") or payload.get("topic") or "unknown"
        data = payload.get("data") or {}
        data_id = str(data.get("id") or payload.get("id") or "")

        request_id = headers.get("x-request-id") or headers.get("X-Request-Id") or ""
        x_signature = headers.get("x-signature") or headers.get("X-Signature") or ""
        if not self.mp_service.validate_webhook_signature(request_id=request_id, x_signature=x_signature, data_id=data_id):
            raise RuntimeError("Firma de webhook invalida")

        retry_event = None
        existing = WebhookEvent.query.filter_by(event_key=event_key).with_for_update().first()
        if existing is not None:
            if not self._event_can_be_retried(existing):
                return {"status": "duplicate", "event_key": event_key}
            retry_event = existing

        payment_data = None
        merchant_connection = None
        if event_type in {"payment", "payment.updated", "merchant_order", "topic_payment"}:
            from app import MercadoPagoConnection

            merchant_connection = self._merchant_connection_for_payment_event(
                data_id=data_id,
                payload=payload,
                Payment=Payment,
                MercadoPagoConnection=MercadoPagoConnection,
            )
            merchant_access_token = None
            if merchant_connection is not None:
                from services.mercadopago_oauth_service import MercadoPagoOAuthService

                merchant_access_token = MercadoPagoOAuthService().ensure_access_token(
                    company_id=merchant_connection.company_id
                )
            if merchant_access_token:
                payment_data = self.mp_service.get_payment(data_id, access_token=merchant_access_token)
            else:
                payment_data = self.mp_service.get_payment(data_id)
            if merchant_connection is not None:
                collector_id = str(payment_data.get("collector_id") or "").strip()
                expected_collector_id = str(merchant_connection.mp_user_id or "").strip()
                if collector_id and expected_collector_id and collector_id != expected_collector_id:
                    raise RuntimeError(
                        "Webhook Mercado Pago rechazado: el collector del pago no coincide con la cuenta vinculada a la empresa."
                    )
            event_key = self._payment_event_key(payment_data, generic_event_key)
            existing_payment_event = WebhookEvent.query.filter_by(event_key=event_key).with_for_update().first()
            if existing_payment_event is not None:
                if not self._event_can_be_retried(existing_payment_event):
                    return {"status": "duplicate", "event_key": event_key}
                retry_event = existing_payment_event

        if retry_event is not None:
            event_row = retry_event
            event_row.status = "processing"
            event_row.payload_json = json.dumps(payload, ensure_ascii=False)
        else:
            event_row = WebhookEvent(
                provider="mercadopago",
                event_key=event_key,
                event_type=event_type,
                status="processing",
                payload_json=json.dumps(payload, ensure_ascii=False),
            )
            db_session.add(event_row)
        db_session.flush()

        payment_status = "pending"
        result = {"status": "ignored", "event_key": event_key}

        if event_type in {"subscription_preapproval", "subscription_preapproval_plan"}:
            from services.mercadopago_subscription_service import MercadoPagoSubscriptionService
            preapproval = self.mp_service.get_preapproval(data_id)
            ref_parts = self._external_reference_parts(str(preapproval.get("external_reference") or ""))
            if ref_parts.get("flow") == "commercial_checkout":
                # Mercado Pago may deliver commercial signups as
                # subscription_preapproval (not only preapproval). This branch is
                # evaluated first, so provision the tenant here before the generic
                # subscription synchronizer can discard the commercial reference.
                from app import SaaSCommercialCheckout
                from services.saas_commercial_whatsapp import (
                    activate_commercial_checkout,
                    get_commercial_company,
                )
                from services.ai_agent.whatsapp_service import WhatsAppService

                commercial = activate_commercial_checkout(preapproval=preapproval)
                if commercial is None:
                    # Do not acknowledge an unknown commercial contract as
                    # processed: Mercado Pago can retry after local consistency is
                    # restored, and no customer should be left with a paid,
                    # unprovisioned account.
                    raise RuntimeError(
                        "Preapproval comercial autorizado sin un checkout local verificable."
                    )
                if commercial.get("activation_url"):
                    checkout_id = commercial.get("checkout_id")
                    checkout = db_session.get(SaaSCommercialCheckout, checkout_id) if checkout_id else None
                    if checkout is not None:
                        message = (
                            "✅ Pago autorizado. Tu empresa de StockArMobile ya está creada. "
                            "Completá tu contraseña para ingresar: "
                            f"{commercial['activation_url']}"
                        )
                        try:
                            WhatsAppService.send_text(
                                get_commercial_company(),
                                to=checkout.phone,
                                body=message,
                            )
                        except Exception:
                            # The account must remain activated even if WhatsApp
                            # delivery is temporarily unavailable.
                            from flask import current_app
                            current_app.logger.exception(
                                "Checkout comercial activado pero no se pudo enviar el enlace por WhatsApp; checkout_id=%s",
                                checkout_id,
                            )
                result = {
                    "status": "processed_commercial_checkout",
                    "event_key": event_key,
                    "checkout_status": commercial.get("status"),
                    "company_id": commercial.get("company_id"),
                }
            elif ref_parts.get("ai_subscription") == "true":
                from services.ai_agent.subscription_service import AISubscriptionService
                ai_company = AISubscriptionService.sync_from_mercadopago(preapproval=preapproval)
                db_session.flush()
                result = {"status": "processed_ai_subscription" if ai_company is not None else "ignored", "company_id": getattr(ai_company, "id", None), "event_key": event_key}
            else:
                subscription = MercadoPagoSubscriptionService.sync_preapproval(db_session=db_session, preapproval=preapproval)
                result = {"status": "processed", "subscription_id": getattr(subscription, "id", None), "event_key": event_key} if subscription is not None else {"status": "ignored", "event_key": event_key}

        elif event_type == "subscription_authorized_payment":
            authorized = self.mp_service.get_authorized_payment(data_id)
            preapproval_id = str(authorized.get("preapproval_id") or "").strip()
            external_reference = str(authorized.get("external_reference") or "")
            ref_parts = self._external_reference_parts(external_reference)
            payment_info = authorized.get("payment") or {}
            payment_id = str(payment_info.get("id") or "").strip()
            payment_status = str(payment_info.get("status") or authorized.get("summarized") or "pending").lower()
            if ref_parts.get("branch_vendor_agent") == "true" and ref_parts.get("flow") == "branch_vendor_agent":
                from services.ai_agent.branch_vendor_service import record_authorized_payment
                from app import Branch, BranchVendorLicense, Company
                branch_result = record_authorized_payment(authorized)
                if branch_result is None:
                    raise RuntimeError("Cobro recurrente de sucursal sin licencia asociada.")
                license_row = branch_result["license"]
                payment_row = branch_result["payment"]
                NotificationService.record_event(
                    db_session,
                    company_id=license_row.company_id,
                    payment_id=payment_row.id,
                    event="branch_vendor_authorized_payment",
                    detail=f"Cobro mensual del Vendedor IA de sucursal {license_row.branch.name if license_row.branch else license_row.branch_id}: {branch_result['status']}.",
                    source="mercadopago",
                    status=branch_result["status"],
                    event_id=f"branch-vendor-authorized:{payment_id}:{branch_result['status']}",
                    payload={"branch_id": license_row.branch_id, "license_id": license_row.id, "preapproval_id": preapproval_id, "payment_id": payment_id},
                    user_id=None,
                )
                result = {
                    "status": "processed_branch_vendor_payment",
                    "company_id": license_row.company_id,
                    "branch_id": license_row.branch_id,
                    "payment_status": branch_result["status"],
                    "payment_id": payment_id or None,
                    "event_key": event_key,
                }
                event_row.status = result["status"]
                db_session.add(event_row)
                return result

            if ref_parts.get("ai_subscription") == "true":
                from services.ai_agent.subscription_service import AISubscriptionService

                ai_company = None
                should_sync_ai_preapproval = False
                if preapproval_id:
                    ai_company = AISubscriptionService.company_for_mercadopago_reference(preapproval_id=preapproval_id, external_reference=external_reference)
                if ai_company is not None and payment_id:
                    ai_prefs = AISubscriptionService._ai_prefs(ai_company)
                    previous_payment = Payment.query.filter_by(payment_id=payment_id).first()
                    previous_payment_status = str(previous_payment.status or "").strip().lower() if previous_payment else ""
                    try:
                        incoming_amount = float(
                            authorized.get("transaction_amount")
                            or payment_info.get("transaction_amount")
                            or (previous_payment.amount if previous_payment is not None else 0)
                        )
                    except (TypeError, ValueError, OverflowError) as exc:
                        if payment_status == "approved":
                            raise RuntimeError("Pago de suscripción IA aprobado sin importe verificable.") from exc
                        incoming_amount = 0.0
                    incoming_currency = str(
                        authorized.get("currency_id")
                        or payment_info.get("currency_id")
                        or (previous_payment.currency if previous_payment is not None else "")
                        or "ARS"
                    ).strip().upper()

                    preapproval_for_ai = None
                    if payment_status == "approved":
                        stored_reference = str(ai_prefs.get("mercadopago_external_reference") or "").strip()
                        if stored_reference and external_reference and stored_reference != external_reference:
                            raise RuntimeError("El pago recurrente IA no coincide con la referencia guardada de Mercado Pago.")

                        expected_amount = None
                        expected_currency = str(ai_prefs.get("contracted_plan_currency") or "ARS").strip().upper()
                        try:
                            stored_amount = float(ai_prefs.get("contracted_plan_amount_ars"))
                            if stored_amount > 0:
                                expected_amount = stored_amount
                        except (TypeError, ValueError, OverflowError):
                            expected_amount = None

                        if expected_amount is None:
                            preapproval_for_ai = self.mp_service.get_preapproval(preapproval_id)
                            if str(preapproval_for_ai.get("id") or "").strip() != preapproval_id:
                                raise RuntimeError("Mercado Pago devolvió una autorización IA distinta para validar el importe.")
                            remote_reference = str(preapproval_for_ai.get("external_reference") or "").strip()
                            if (
                                remote_reference
                                and external_reference
                                and remote_reference != external_reference
                            ):
                                raise RuntimeError("La autorización IA recuperada no coincide con la referencia del pago.")
                            auto_recurring = preapproval_for_ai.get("auto_recurring")
                            auto_recurring = auto_recurring if isinstance(auto_recurring, dict) else {}
                            try:
                                expected_amount = float(auto_recurring.get("transaction_amount"))
                            except (TypeError, ValueError, OverflowError):
                                expected_amount = 0.0
                            expected_currency = str(
                                auto_recurring.get("currency_id")
                                or preapproval_for_ai.get("currency_id")
                                or "ARS"
                            ).strip().upper()
                            if expected_amount <= 0:
                                raise RuntimeError(
                                    "No se pudo verificar el importe del contrato recurrente IA en Mercado Pago."
                                )
                            AISubscriptionService._apply(
                                ai_company,
                                admin_user_id=None,
                                action="ai_subscription_contract_amount_reconciled",
                                new_fields={
                                    "contracted_plan_amount_ars": expected_amount,
                                    "contracted_plan_currency": expected_currency,
                                },
                                reason="Importe histórico recuperado del preapproval de Mercado Pago para preservar la validación de renovaciones.",
                            )
                            ai_prefs = AISubscriptionService._ai_prefs(ai_company)

                        if incoming_amount <= 0 or abs(expected_amount - incoming_amount) > 0.01:
                            raise RuntimeError(
                                f"Pago recurrente IA rechazado por importe: esperado={expected_amount:.2f}, recibido={incoming_amount:.2f}."
                            )
                        if incoming_currency != expected_currency:
                            raise RuntimeError(
                                f"Pago recurrente IA rechazado por moneda: esperada={expected_currency}, recibida={incoming_currency or 'vacía'}."
                            )

                    persisted_status = payment_status
                    if previous_payment_status in {"refunded", "charged_back"}:
                        # A delayed approved/pending delivery cannot undo an already
                        # recorded refund or chargeback for this payment.
                        persisted_status = (
                            "charged_back"
                            if previous_payment_status == "charged_back" or payment_status == "charged_back"
                            else "refunded"
                        )
                    elif previous_payment_status == "approved" and payment_status not in {"refunded", "charged_back"}:
                        # A delayed pending/rejected delivery cannot overwrite a verified approval.
                        persisted_status = "approved"

                    payment = previous_payment
                    if payment is None:
                        payment = Payment(
                            payment_id=payment_id,
                            external_reference=external_reference,
                            company_id=ai_company.id,
                            subscription_id=None,
                            user_id=None,
                            amount=incoming_amount,
                            currency=incoming_currency,
                            status=persisted_status,
                            payment_method="mercadopago_ai_subscription",
                            reference=preapproval_id,
                            provider="mercadopago_ai_subscription",
                            payload_json=json.dumps(authorized, ensure_ascii=False),
                            paid_at=self._parse_mp_datetime(authorized.get("debit_date")) if persisted_status == "approved" else None,
                        )
                        db_session.add(payment)
                        db_session.flush()
                    else:
                        payment.external_reference = external_reference or payment.external_reference
                        payment.company_id = ai_company.id
                        payment.subscription_id = None
                        if incoming_amount > 0:
                            payment.amount = incoming_amount
                        payment.currency = incoming_currency or payment.currency or "ARS"
                        payment.status = persisted_status
                        payment.payment_method = payment.payment_method or "mercadopago_ai_subscription"
                        payment.reference = preapproval_id
                        payment.provider = "mercadopago_ai_subscription"
                        payment.payload_json = json.dumps(authorized, ensure_ascii=False)
                        payment.paid_at = self._parse_mp_datetime(authorized.get("debit_date")) or payment.paid_at

                    recorded_paid_ids = ai_prefs.get("mercadopago_paid_payment_ids") or []
                    if not isinstance(recorded_paid_ids, list):
                        recorded_paid_ids = []
                    payment_needs_access_credit = (
                        persisted_status == "approved"
                        and payment_id not in {str(value) for value in recorded_paid_ids}
                    )
                    if (
                        previous_payment_status != persisted_status
                        or payment_needs_access_credit
                    ):
                        AISubscriptionService.record_mercadopago_payment(
                            ai_company,
                            payment_id=payment_id,
                            payment_status=persisted_status,
                            amount=float(payment.amount or 0),
                            currency=payment.currency or "ARS",
                            paid_at=payment.paid_at,
                            preapproval_id=preapproval_id,
                            external_reference=external_reference,
                        )
                    should_sync_ai_preapproval = (
                        persisted_status == "approved"
                        and payment_needs_access_credit
                    )
                    if ai_company is not None and preapproval_id and should_sync_ai_preapproval:
                        preapproval = preapproval_for_ai or self.mp_service.get_preapproval(preapproval_id)
                        if str(preapproval.get("id") or "").strip() != preapproval_id:
                            raise RuntimeError("Mercado Pago devolvió una autorización IA distinta al sincronizar el pago.")
                        if not preapproval.get("external_reference"):
                            preapproval["external_reference"] = external_reference
                        ai_company = AISubscriptionService.sync_from_mercadopago(
                            preapproval=preapproval,
                            verified_payment_id=payment_id,
                        )
                        db_session.flush()
                result = {"status": "processed_ai_subscription_payment", "company_id": getattr(ai_company, "id", None), "payment_status": payment_status, "payment_id": payment_id or None, "event_key": event_key}
                event_row.status = result.get("status", "processed_ai_subscription_payment")
                db_session.add(event_row)
                return result
            subscription = None
            if preapproval_id:
                rows = Subscription.query.filter(Subscription.metadata_json.contains(preapproval_id)).all()
                subscription = next((row for row in rows if json.loads(row.metadata_json or "{}").get("mercadopago_preapproval_id") == preapproval_id), None)
            if subscription is not None and payment_id:
                subscription_metadata = SubscriptionService._metadata_dict(subscription)
                expected_reference = str(subscription_metadata.get("mercadopago_external_reference") or "").strip()
                if expected_reference and external_reference and expected_reference != external_reference:
                    raise RuntimeError("Pago recurrente de Mercado Pago con referencia externa distinta a la suscripción registrada.")
                if ref_parts.get("flow") and ref_parts.get("flow") != "subscription_auto":
                    raise RuntimeError("Pago autorizado vinculado a una suscripción con flujo incompatible.")
                if ref_parts.get("company_id") and str(ref_parts.get("company_id")) != str(subscription.company_id):
                    raise RuntimeError("Pago recurrente de Mercado Pago asociado a otra empresa.")
                if ref_parts.get("subscription_id") and str(ref_parts.get("subscription_id")) != str(subscription.id):
                    raise RuntimeError("Pago recurrente de Mercado Pago asociado a otra suscripción.")

                try:
                    amount_value = authorized.get("transaction_amount")
                    if amount_value is None:
                        amount_value = payment_info.get("transaction_amount")
                    incoming_amount = float(amount_value)
                except (TypeError, ValueError, OverflowError) as exc:
                    if payment_status == "approved":
                        raise RuntimeError("Pago recurrente aprobado sin un importe verificable.") from exc
                    incoming_amount = 0.0
                incoming_currency = str(authorized.get("currency_id") or payment_info.get("currency_id") or "").strip().upper()

                # Validate against the amount Mercado Pago actually contracted.
                # The catalog can change while an already-authorized subscription
                # keeps collecting the original agreed price.
                preapproval_for_standard = None
                if payment_status == "approved":
                    expected_amount = None
                    expected_currency = str(subscription_metadata.get("mercadopago_contracted_currency") or "ARS").strip().upper()
                    try:
                        stored_amount = float(subscription_metadata.get("mercadopago_contracted_amount"))
                        if stored_amount > 0:
                            expected_amount = stored_amount
                    except (TypeError, ValueError, OverflowError):
                        expected_amount = None

                    if expected_amount is None:
                        preapproval_for_standard = self.mp_service.get_preapproval(preapproval_id)
                        if str(preapproval_for_standard.get("id") or "").strip() != preapproval_id:
                            raise RuntimeError("Mercado Pago devolvió una autorización distinta al recuperar el importe contratado.")
                        remote_reference = str(preapproval_for_standard.get("external_reference") or "").strip()
                        if remote_reference and external_reference and remote_reference != external_reference:
                            raise RuntimeError("La autorización recuperada de Mercado Pago no coincide con la referencia del pago.")
                        auto_recurring = preapproval_for_standard.get("auto_recurring")
                        auto_recurring = auto_recurring if isinstance(auto_recurring, dict) else {}
                        try:
                            expected_amount = float(auto_recurring.get("transaction_amount"))
                        except (TypeError, ValueError, OverflowError):
                            expected_amount = 0.0
                        expected_currency = str(auto_recurring.get("currency_id") or "ARS").strip().upper()
                        if expected_amount <= 0 or not isfinite(expected_amount):
                            raise RuntimeError("No se pudo verificar el importe del contrato recurrente en Mercado Pago.")
                        SubscriptionService._set_metadata(
                            subscription,
                            {
                                "mercadopago_contracted_amount": expected_amount,
                                "mercadopago_contracted_currency": expected_currency,
                            },
                        )
                        subscription_metadata = SubscriptionService._metadata_dict(subscription)

                    if incoming_amount <= 0 or abs(expected_amount - incoming_amount) > 0.01:
                        raise RuntimeError(
                            f"Pago recurrente de Mercado Pago rechazado por importe: esperado={expected_amount:.2f}, recibido={incoming_amount:.2f}."
                        )
                    if not incoming_currency or incoming_currency != expected_currency:
                        raise RuntimeError(
                            f"Pago recurrente de Mercado Pago rechazado por moneda: esperada={expected_currency}, recibida={incoming_currency or 'vacía'}."
                        )

                payment = Payment.query.filter_by(payment_id=payment_id).first()
                if payment is not None:
                    if payment.company_id not in (None, subscription.company_id):
                        raise RuntimeError("El payment_id de Mercado Pago ya pertenece a otra empresa.")
                    if payment.subscription_id not in (None, subscription.id):
                        raise RuntimeError("El payment_id de Mercado Pago ya pertenece a otra suscripción.")

                previous_payment_status = str(getattr(payment, "status", "") or "").strip().lower()
                persisted_status = payment_status
                # Statuses must not move backward when providers deliver distinct
                # notifications out of order. Reversals can supersede approval,
                # but a delayed approval can never undo a refund/chargeback.
                if previous_payment_status in {"refunded", "charged_back"} and payment_status not in {"refunded", "charged_back"}:
                    persisted_status = previous_payment_status
                elif previous_payment_status == "refund_pending" and payment_status not in {"refunded", "charged_back"}:
                    persisted_status = "refund_pending"
                elif previous_payment_status == "approved" and payment_status not in {"refunded", "charged_back"}:
                    persisted_status = "approved"

                paid_at = (
                    self._parse_mp_datetime(authorized.get("debit_date"))
                    or self._parse_mp_datetime(authorized.get("date_approved"))
                    or (getattr(payment, "paid_at", None) if payment is not None else None)
                )
                if payment is None:
                    payment = Payment(
                        payment_id=payment_id,
                        external_reference=external_reference,
                        company_id=subscription.company_id,
                        subscription_id=subscription.id,
                        user_id=None,
                        amount=incoming_amount,
                        currency=incoming_currency or "ARS",
                        status=persisted_status,
                        payment_method="mercadopago_subscription",
                        reference=preapproval_id,
                        provider="mercadopago_subscription",
                        payload_json=json.dumps(authorized, ensure_ascii=False),
                        paid_at=paid_at if persisted_status == "approved" else None,
                    )
                    db_session.add(payment)
                else:
                    payment.external_reference = external_reference or payment.external_reference
                    payment.company_id = subscription.company_id
                    payment.subscription_id = subscription.id
                    payment.status = persisted_status
                    if incoming_amount > 0:
                        payment.amount = incoming_amount
                    payment.currency = incoming_currency or payment.currency or "ARS"
                    payment.payment_method = "mercadopago_subscription"
                    payment.reference = preapproval_id
                    payment.provider = "mercadopago_subscription"
                    payment.payload_json = json.dumps(authorized, ensure_ascii=False)
                    payment.paid_at = paid_at or payment.paid_at
                db_session.add(payment)
                db_session.flush()

                if payment.status == "approved":
                    from services.mercadopago_subscription_service import MercadoPagoSubscriptionService

                    # The payment and preapproval notifications can arrive in
                    # either order. Query MP's current contract state and persist
                    # its next billing boundary before renewing locally, so the
                    # same payment never adds an extra plan duration.
                    preapproval = preapproval_for_standard or self.mp_service.get_preapproval(preapproval_id)
                    if str(preapproval.get("id") or "").strip() != preapproval_id:
                        raise RuntimeError("Mercado Pago devolvió una autorización distinta para el pago recurrente.")
                    remote_reference = str(preapproval.get("external_reference") or "").strip()
                    expected_reference = str(
                        SubscriptionService._metadata_dict(subscription).get("mercadopago_external_reference") or ""
                    ).strip()
                    if expected_reference and remote_reference and expected_reference != remote_reference:
                        raise RuntimeError("La autorización de Mercado Pago no coincide con la referencia de la suscripción.")
                    MercadoPagoSubscriptionService.sync_preapproval(
                        db_session=db_session,
                        preapproval=preapproval,
                    )
                    remote_contract_status = str(preapproval.get("status") or "").strip().lower()
                    SubscriptionService.run_command(
                        db_session,
                        SubscriptionService.RenewSubscriptionCommand(
                            company_id=subscription.company_id,
                            subscription_id=subscription.id,
                            payment_status="approved",
                            paid_at=payment.paid_at,
                            renewal_enabled=(remote_contract_status == "authorized"),
                            actor_user_id=payment.user_id,
                            actor_role="system",
                            origin="subscription_authorized_payment",
                            idempotency_key=f"mercadopago-payment-approved:{payment_id}",
                        ),
                    )
                    company = getattr(subscription, "company", None)
                    if company is None:
                        from app import Company
                        company = db_session.get(Company, subscription.company_id)
                    if company is not None:
                        # A paid renewal restores subscription state only. It must
                        # never reverse a separate SuperAdmin company suspension.
                        if payment.invoice_id is None:
                            invoice = InvoiceService.create_invoice(
                                db_session,
                                company=company,
                                subscription=subscription,
                                amount=float(payment.amount or 0),
                                currency=payment.currency or "ARS",
                                detail=f"Cobro recurrente Mercado Pago {payment_id}",
                                payment_id=payment_id,
                            )
                            payment.invoice_id = invoice.id
                        ReferralService.create_commission_for_sale(
                            db_session,
                            company_id=company.id,
                            subscription=subscription,
                            payment=payment,
                            plan=subscription.plan,
                        )
                    NotificationService.record_event(
                        db_session,
                        company_id=subscription.company_id,
                        payment_id=payment.id,
                        subscription_id=subscription.id,
                        invoice_id=payment.invoice_id,
                        event="mercadopago_authorized_subscription_payment",
                        detail=f"Pago recurrente {payment_id} en estado aprobado.",
                        source="mercadopago",
                        status="approved",
                        event_id=f"mercadopago-authorized-payment:{payment_id}",
                        payload={"preapproval_id": preapproval_id, "payment_id": payment_id, "amount": payment.amount, "currency": payment.currency},
                        user_id=payment.user_id,
                    )
                elif payment.status in {"refunded", "charged_back"}:
                    NotificationService.record_event(
                        db_session,
                        company_id=subscription.company_id,
                        payment_id=payment.id,
                        subscription_id=subscription.id,
                        event="mercadopago_authorized_subscription_payment_reversed",
                        detail=f"El pago recurrente {payment_id} fue informado como {payment.status}; no se extiende la suscripción.",
                        source="mercadopago",
                        status=payment.status,
                        event_id=f"mercadopago-authorized-reversal:{payment_id}:{payment.status}",
                        payload={"preapproval_id": preapproval_id, "payment_id": payment_id, "status": payment.status},
                        user_id=payment.user_id,
                    )
                payment_status = payment.status
            result = {"status": "processed", "subscription_id": getattr(subscription, "id", None), "payment_id": payment_id or None, "payment_status": payment_status, "event_key": event_key}

        elif event_type in {"payment", "payment.updated", "merchant_order", "topic_payment"}:
            payment_status = (payment_data.get("status") or "pending").lower()
            external_reference = payment_data.get("external_reference") or ""
            incoming_updated_at = self._event_updated_at(payment_data)
            paid_at = self._parse_mp_datetime(payment_data.get("date_approved"))
            metadata = payment_data.get("metadata") or {}
            ref_parts = self._external_reference_parts(external_reference)
            flow = str(metadata.get("flow") or ref_parts.get("flow") or "").strip().lower()
            metadata_company_id = int(metadata.get("company_id") or 0)
            ref_company_id = int(ref_parts.get("company_id") or 0) if str(ref_parts.get("company_id") or "").isdigit() else 0

            if flow == "ai_order":
                from services.ai_agent.vendor_order_service import VendorOrderService, _metadata, _set_metadata

                company_id = int(metadata.get("company_id") or ref_parts.get("company_id") or 0)
                quote_id = int(metadata.get("quote_id") or ref_parts.get("quote_id") or 0)
                if not company_id or not quote_id:
                    raise RuntimeError("Webhook Mercado Pago de pedido IA sin empresa o presupuesto válido")
                if metadata_company_id and ref_company_id and metadata_company_id != ref_company_id:
                    raise RuntimeError("Webhook Mercado Pago de pedido IA con empresa inconsistente")
                if merchant_connection is not None and int(merchant_connection.company_id or 0) != company_id:
                    raise RuntimeError("Webhook Mercado Pago de pedido IA con cuenta vendedora de otra empresa")
                from app import Payment, Quote
                quote = Quote.query.filter_by(id=quote_id, company_id=company_id).first()
                if quote is None:
                    raise RuntimeError("Webhook Mercado Pago de pedido IA sin presupuesto válido")

                # A manual POS conversion wins the order lifecycle. A late MP
                # approval must not recreate the sale or double-apply stock.
                if quote.converted_sale_id:
                    payment = Payment.query.filter(
                        Payment.company_id == company_id,
                        Payment.provider == "mercadopago_ai_order",
                        Payment.external_reference == external_reference,
                    ).first()
                    if payment is not None and payment.status in {"pending", "in_process", "authorized"}:
                        payment.status = "cancelled"
                    result = {
                        "status": "ignored_manual_conversion",
                        "payment_status": payment_status,
                        "quote_id": quote_id,
                        "sale_id": quote.converted_sale_id,
                        "event_key": event_key,
                    }
                elif payment_status == "approved":
                    result = VendorOrderService.finalize_paid_order(
                        company_id=company_id,
                        quote_id=quote_id,
                        payment_data=payment_data,
                        commit=False,
                    )
                else:
                    payment = Payment.query.filter_by(company_id=company_id, external_reference=external_reference).first()
                    if payment is None:
                        raise RuntimeError("Webhook Mercado Pago de pedido IA sin pago pendiente")
                    payment.payment_id = str(payment_data.get("id") or payment.payment_id or "") or None
                    payment.status = payment_status
                    payment.payload_json = json.dumps(payment_data, ensure_ascii=False)
                    payment.paid_at = paid_at or payment.paid_at
                    result = {"status": "processed", "payment_status": payment_status, "event_key": event_key}

                conversation = None
                try:
                    from stockarmobile.models.conversations import Conversation
                    conversation_id_raw = ref_parts.get("conversation_id") or metadata.get("conversation_id")
                    if str(conversation_id_raw or "").isdigit():
                        conversation = Conversation.query.filter_by(id=int(conversation_id_raw), company_id=company_id).first()
                    if conversation is not None and payment_status == "approved":
                        state = _metadata(conversation)
                        state.pop("vendor_cart", None)
                        state.pop("pending_quote_id", None)
                        state.pop("pending_payment_url", None)
                        _set_metadata(conversation, state)
                        db_session.add(conversation)
                except Exception:
                    conversation = None

                event_row.status = result.get("status", "processed")
                db_session.add(event_row)
                # This branch commits its own isolated payment/order transaction so the
                # customer is only notified after the sale/payment is durable.
                db_session.commit()

                try:
                    if conversation is not None:
                        from services.ai_agent.whatsapp_service import WhatsAppService
                        recipient = str(conversation.external_conversation_id or "").strip()
                        if recipient and payment_status == "approved":
                            number = result.get("quote_number") or f"P-{quote_id:06d}"
                            total = float(result.get("total") or 0)
                            body = f"✅ Pago recibido. Tu pedido {number} fue confirmado correctamente. Total: ${total:.2f} ARS. Gracias por tu compra."
                            WhatsAppService.send_text(conversation.company, to=recipient, body=body, branch_id=conversation.branch_id)
                        elif recipient and payment_status in {"rejected", "cancelled", "canceled"}:
                            number = result.get("quote_number") or f"P-{quote_id:06d}"
                            body = f"⚠️ El pago de tu pedido {number} no fue aprobado. Escribime *reintentar pago* para volver a intentarlo."
                            WhatsAppService.send_text(conversation.company, to=recipient, body=body)
                except Exception:
                    pass
                return result

            if flow == "branch_vendor_qr" or ref_parts.get("flow") == "branch_vendor_qr":
                from app import BranchVendorLicense
                from services.ai_agent.branch_vendor_service import activate_qr_license

                mp_payment_id = str(payment_data.get("id") or "").strip()
                payment_record_id_raw = metadata.get("payment_record_id") or ref_parts.get("payment_record_id")
                company_id_raw = metadata.get("company_id") or ref_parts.get("company_id")
                branch_id_raw = metadata.get("branch_id") or ref_parts.get("branch_id")
                license_id_raw = metadata.get("license_id") or ref_parts.get("license_id")
                ids = (payment_record_id_raw, company_id_raw, branch_id_raw, license_id_raw)
                if not mp_payment_id or any(not str(value or "").isdigit() for value in ids):
                    raise RuntimeError("Webhook QR de Vendedor IA sin identificadores válidos.")
                payment_record_id, company_id, branch_id, license_id = (int(value) for value in ids)
                if merchant_connection is not None:
                    raise RuntimeError("El QR de licencia Vendedor IA no puede procesarse desde una cuenta vendedora conectada.")
                for key, expected in (("company_id", company_id), ("branch_id", branch_id), ("license_id", license_id), ("payment_record_id", payment_record_id)):
                    if str(ref_parts.get(key) or "") != str(expected):
                        raise RuntimeError(f"Webhook QR de Vendedor IA con {key} distinto de la referencia registrada.")
                    if metadata.get(key) not in (None, "") and str(metadata.get(key)) != str(expected):
                        raise RuntimeError(f"Webhook QR de Vendedor IA con {key} distinto en metadata.")

                company = Company.query.filter_by(id=company_id).first()
                branch = Branch.query.filter_by(id=branch_id, company_id=company_id, active=True).first()
                license_row = BranchVendorLicense.query.filter_by(
                    id=license_id, company_id=company_id, branch_id=branch_id
                ).with_for_update().first()
                draft = Payment.query.filter_by(
                    id=payment_record_id,
                    company_id=company_id,
                    provider="mercadopago_branch_vendor_qr",
                    payment_method="mercadopago_branch_vendor_qr",
                ).with_for_update().first()
                if company is None or branch is None or branch.is_default or license_row is None or draft is None:
                    raise RuntimeError("El checkout QR no corresponde a una licencia y sucursal activa.")
                if draft.external_reference != external_reference or not str(draft.reference or "").startswith("branch-vendor-qr:"):
                    raise RuntimeError("La referencia del checkout QR no coincide con el borrador local.")
                if str(ref_parts.get("user_id") or "") != str(draft.user_id or ""):
                    raise RuntimeError("El checkout QR pertenece a otro usuario.")
                existing_mp_payment = Payment.query.filter_by(payment_id=mp_payment_id).first()
                if existing_mp_payment is not None and existing_mp_payment.id != draft.id:
                    raise RuntimeError("El payment_id del QR ya pertenece a otro registro.")

                try:
                    draft_amount = float(draft.amount or 0)
                    incoming_amount = float(payment_data.get("transaction_amount"))
                except (TypeError, ValueError, OverflowError) as exc:
                    raise RuntimeError("Pago QR de sucursal con importe inválido.") from exc
                incoming_currency = str(payment_data.get("currency_id") or "").strip().upper()
                if draft_amount <= 0 or abs(incoming_amount - draft_amount) > 0.01 or incoming_currency != "ARS":
                    raise RuntimeError("Pago QR de sucursal rechazado por importe o moneda incorrectos.")

                previous_status = str(draft.status or "pending").strip().lower()
                draft.payment_id = mp_payment_id
                draft.amount = incoming_amount
                draft.currency = incoming_currency
                draft.payload_json = json.dumps(payment_data, ensure_ascii=False)
                draft.paid_at = paid_at or draft.paid_at

                terminal = {"cancelled", "canceled", "refunded", "refund_pending", "charged_back"}
                if previous_status in terminal and payment_status == "approved":
                    refund = self.mp_service.refund_payment(mp_payment_id)
                    refund_status = str(refund.get("status") or "").strip().lower()
                    if refund_status not in {"approved", "refunded", "pending", "in_process"}:
                        raise RuntimeError("Mercado Pago no confirmó el reembolso del QR cancelado.")
                    draft.status = "refunded" if refund_status in {"approved", "refunded"} else "refund_pending"
                    NotificationService.record_event(
                        db_session,
                        company_id=company_id,
                        payment_id=draft.id,
                        event="branch_vendor_qr_terminal_payment_refund",
                        detail="Se aprobó tarde un QR cancelado; se solicitó el reembolso y no se habilitó la sucursal.",
                        source="mercadopago",
                        status=refund_status,
                        event_id=f"branch-vendor-qr-terminal-refund:{mp_payment_id}",
                        payload={"branch_id": branch_id, "license_id": license_id, "payment_id": mp_payment_id, "refund_id": refund.get("id")},
                        user_id=draft.user_id,
                    )
                    result = {"status": "cancelled_branch_vendor_qr_refunded", "payment_status": payment_status, "refund_status": refund_status, "event_key": event_key}
                elif previous_status == "approved":
                    draft.status = "approved"
                    result = {"status": "processed_branch_vendor_qr_payment", "payment_status": "approved", "payment_id": mp_payment_id, "event_key": event_key}
                elif payment_status == "approved":
                    draft.status = "approved"
                    try:
                        activate_qr_license(
                            company_id=company_id,
                            branch_id=branch_id,
                            license_id=license_id,
                            payment_id=mp_payment_id,
                            amount=__import__("decimal").Decimal(str(incoming_amount)),
                            currency=incoming_currency,
                            paid_at=paid_at,
                        )
                        NotificationService.record_event(
                            db_session,
                            company_id=company_id,
                            payment_id=draft.id,
                            event="branch_vendor_qr_license_activated",
                            detail=f"Pago QR aprobado; Vendedor IA habilitado durante 30 días para sucursal {branch.name}.",
                            source="mercadopago",
                            status="approved",
                            event_id=f"branch-vendor-qr-activated:{mp_payment_id}",
                            payload={"branch_id": branch_id, "license_id": license_id, "payment_id": mp_payment_id, "amount": incoming_amount},
                            user_id=draft.user_id,
                        )
                        result = {"status": "processed_branch_vendor_qr_payment", "payment_status": "approved", "branch_id": branch_id, "license_id": license_id, "payment_id": mp_payment_id, "event_key": event_key}
                    except (ValueError, RuntimeError) as exc:
                        refund = self.mp_service.refund_payment(mp_payment_id)
                        refund_status = str(refund.get("status") or "").strip().lower()
                        if refund_status not in {"approved", "refunded", "pending", "in_process"}:
                            raise RuntimeError("La licencia QR no pudo activarse y el reembolso no fue confirmado.") from exc
                        draft.status = "refunded" if refund_status in {"approved", "refunded"} else "refund_pending"
                        NotificationService.record_event(
                            db_session,
                            company_id=company_id,
                            payment_id=draft.id,
                            event="branch_vendor_qr_payment_refunded_no_activation",
                            detail=f"Pago QR reembolsado sin activar la licencia: {exc}",
                            source="mercadopago",
                            status=refund_status,
                            event_id=f"branch-vendor-qr-no-activation:{mp_payment_id}",
                            payload={"branch_id": branch_id, "license_id": license_id, "payment_id": mp_payment_id, "refund_id": refund.get("id"), "reason": str(exc)},
                            user_id=draft.user_id,
                        )
                        result = {"status": "branch_vendor_qr_refunded_no_activation", "payment_status": "approved", "refund_status": refund_status, "event_key": event_key}
                else:
                    if previous_status not in terminal:
                        draft.status = payment_status
                    result = {"status": "processed_branch_vendor_qr_payment", "payment_status": payment_status, "payment_id": mp_payment_id, "event_key": event_key}

                event_row.status = result.get("status", "processed_branch_vendor_qr_payment")
                db_session.add(draft)
                db_session.add(event_row)
                db_session.commit()
                return result

            if flow == "ai_subscription_qr" or ref_parts.get("ai_subscription_qr") == "true":
                # QR del plan IA es un pago único independiente de Subscription.
                # La referencia firmada por nuestra preferencia liga el webhook a
                # un borrador tenant-scoped creado antes de enviar al usuario a MP.
                from app import Company, Payment, PaymentHistory
                from services.ai_agent.subscription_service import AISubscriptionError, AISubscriptionService

                mp_payment_id = str(payment_data.get("id") or "").strip()
                payment_record_id_raw = metadata.get("payment_record_id") or ref_parts.get("payment_record_id")
                company_id_raw = metadata.get("company_id") or ref_parts.get("company_id")
                plan_code = str(metadata.get("plan_code") or ref_parts.get("plan_code") or "").strip().lower()
                if not mp_payment_id or not str(payment_record_id_raw or "").isdigit() or not str(company_id_raw or "").isdigit():
                    raise RuntimeError("Webhook de pago QR IA sin payment_record_id/company_id válidos.")
                payment_record_id = int(payment_record_id_raw)
                company_id = int(company_id_raw)
                if metadata_company_id and metadata_company_id != company_id:
                    raise RuntimeError("Webhook de pago QR IA con company_id inconsistente en metadata.")
                if ref_company_id and ref_company_id != company_id:
                    raise RuntimeError("Webhook de pago QR IA con company_id inconsistente en la referencia.")
                if metadata.get("plan_code") and str(metadata.get("plan_code")).strip().lower() != plan_code:
                    raise RuntimeError("Webhook de pago QR IA con plan_code inconsistente en metadata.")
                if str(ref_parts.get("payment_record_id") or "") != str(payment_record_id):
                    raise RuntimeError("Webhook de pago QR IA sin referencia consistente al borrador.")
                if not plan_code or ref_parts.get("flow") != "ai_subscription_qr":
                    raise RuntimeError("Webhook de pago QR IA sin flujo o plan válidos.")
                if merchant_connection is not None:
                    raise RuntimeError("Webhook de pago QR IA rechazado: no corresponde a una cuenta vendedora conectada.")

                company = Company.query.filter_by(id=company_id).first()
                draft = Payment.query.filter_by(
                    id=payment_record_id,
                    company_id=company_id,
                    provider="mercadopago_ai_qr",
                    payment_method="mercadopago_ai_qr",
                ).first()
                if company is None or draft is None:
                    raise RuntimeError("Webhook de pago QR IA sin empresa o checkout pendiente válido.")
                if str(draft.external_reference or "") != external_reference:
                    raise RuntimeError("Webhook de pago QR IA con referencia distinta al checkout registrado.")
                if not str(draft.reference or "").strip().startswith("ai-qr:"):
                    raise RuntimeError("Webhook de pago QR IA con referencia local inconsistente.")
                existing_mp_payment = Payment.query.filter_by(payment_id=mp_payment_id).first()
                if existing_mp_payment is not None and existing_mp_payment.id != draft.id:
                    raise RuntimeError("Webhook de pago QR IA: ese payment_id ya pertenece a otro registro.")

                try:
                    draft_amount = float(draft.amount or 0)
                    incoming_amount = float(payment_data.get("transaction_amount"))
                except (TypeError, ValueError, OverflowError) as exc:
                    raise RuntimeError("Webhook de pago QR IA con importe inválido.") from exc
                incoming_currency = str(payment_data.get("currency_id") or "").strip().upper()
                if not isfinite(draft_amount) or draft_amount <= 0:
                    raise RuntimeError("El checkout QR IA no tiene un importe histórico válido.")
                if abs(incoming_amount - draft_amount) > 0.01 or incoming_currency != "ARS":
                    raise RuntimeError("Webhook de pago QR IA rechazado: el importe o la moneda no coincide con el checkout registrado.")

                previous_qr_status = str(draft.status or "pending").strip().lower()
                draft.payment_id = mp_payment_id
                draft.preference_id = str(
                    metadata.get("preference_id")
                    or ref_parts.get("preference_id")
                    or (payment_data.get("order") or {}).get("id")
                    or draft.preference_id
                    or ""
                ).strip() or draft.preference_id
                draft.amount = incoming_amount
                draft.currency = incoming_currency
                draft.payment_method = "mercadopago_ai_qr"
                draft.payload_json = json.dumps(payment_data, ensure_ascii=False)
                draft.paid_at = paid_at or draft.paid_at

                terminal_qr_statuses = {"cancelled", "refunded", "refund_pending"}
                if previous_qr_status in terminal_qr_statuses and payment_status != "approved":
                    # A late pending/rejected notification must not reopen a
                    # canceled or already-refunded one-time checkout.
                    draft.status = previous_qr_status
                    result = {
                        "status": "cancelled_ai_qr_payment_ignored",
                        "payment_status": payment_status,
                        "payment_id": mp_payment_id,
                        "event_key": event_key,
                    }
                elif previous_qr_status == "approved":
                    # Idempotency safeguard for late/duplicated status updates.
                    draft.status = "approved"
                    result = {
                        "status": "processed_ai_qr_subscription_payment",
                        "payment_status": payment_status,
                        "payment_id": mp_payment_id,
                        "event_key": event_key,
                    }
                elif previous_qr_status in terminal_qr_statuses and payment_status == "approved":
                    # Canceled/refunded drafts never activate, even when another
                    # approval webhook arrives later. Refund is idempotent at MP.
                    refund = self.mp_service.refund_payment(mp_payment_id)
                    refund_status = str(refund.get("status") or "").strip().lower()
                    if refund_status not in {"approved", "refunded", "pending", "in_process"}:
                        raise RuntimeError("Mercado Pago no confirmó el reembolso del checkout QR IA cancelado.")
                    draft.status = "refunded" if refund_status in {"approved", "refunded"} else "refund_pending"
                    NotificationService.record_event(
                        db_session,
                        company_id=company_id,
                        payment_id=draft.id,
                        event="ai_qr_terminal_payment_refund",
                        detail="Se aprobó un pago QR IA de un intento cancelado/reembolsado; se solicitó el reembolso sin activar la suscripción.",
                        source="mercadopago",
                        status=refund_status,
                        event_id=f"ai-qr-terminal-refund:{mp_payment_id}",
                        payload={"payment_id": mp_payment_id, "refund_id": refund.get("id"), "refund_status": refund_status},
                        user_id=draft.user_id,
                    )
                    result = {
                        "status": "cancelled_ai_qr_payment_refunded",
                        "payment_status": payment_status,
                        "refund_status": refund_status,
                        "payment_id": mp_payment_id,
                        "event_key": event_key,
                    }
                elif payment_status == "approved":
                    # Mark before applying the subscription so the operation can
                    # be retried without extending another 30 days.
                    draft.status = "approved"
                    try:
                        AISubscriptionService.activate_paid_qr(
                            company,
                            plan_code=plan_code,
                            payment_id=mp_payment_id,
                            amount=incoming_amount,
                            currency=incoming_currency,
                            paid_at=paid_at,
                            expected_amount=draft_amount,
                        )
                        NotificationService.record_event(
                            db_session,
                            company_id=company_id,
                            payment_id=draft.id,
                            event="ai_qr_subscription_activated",
                            detail=f"Pago QR IA aprobado; se activaron 30 días del plan {plan_code}.",
                            source="mercadopago",
                            status="approved",
                            event_id=f"ai-qr-activated:{mp_payment_id}",
                            payload={"payment_id": mp_payment_id, "plan_code": plan_code, "amount": incoming_amount},
                            user_id=draft.user_id,
                        )
                        result = {
                            "status": "processed_ai_qr_subscription_payment",
                            "payment_status": "approved",
                            "plan_code": plan_code,
                            "payment_id": mp_payment_id,
                            "event_key": event_key,
                        }
                    except AISubscriptionError as exc:
                        refund = self.mp_service.refund_payment(mp_payment_id)
                        refund_status = str(refund.get("status") or "").strip().lower()
                        if refund_status not in {"approved", "refunded", "pending", "in_process"}:
                            raise RuntimeError("El pago QR IA no pudo activarse y Mercado Pago no confirmó su reembolso.") from exc
                        draft.status = "refunded" if refund_status in {"approved", "refunded"} else "refund_pending"
                        NotificationService.record_event(
                            db_session,
                            company_id=company_id,
                            payment_id=draft.id,
                            event="ai_qr_checkout_refunded_no_activation",
                            detail=f"Pago QR IA reembolsado sin activar la suscripción: {exc}",
                            source="mercadopago",
                            status=refund_status,
                            event_id=f"ai-qr-no-activation-refund:{mp_payment_id}",
                            payload={"payment_id": mp_payment_id, "refund_id": refund.get("id"), "refund_status": refund_status, "reason": str(exc)},
                            user_id=draft.user_id,
                        )
                        result = {
                            "status": "ai_qr_payment_refunded_no_activation",
                            "payment_status": "approved",
                            "refund_status": refund_status,
                            "payment_id": mp_payment_id,
                            "event_key": event_key,
                        }
                else:
                    # Don't reopen cancelled rows if Mercado Pago sends a later
                    # pending/in_process event.
                    if previous_qr_status != "cancelled":
                        draft.status = payment_status
                    result = {
                        "status": "processed_ai_qr_subscription_payment",
                        "payment_status": payment_status,
                        "payment_id": mp_payment_id,
                        "event_key": event_key,
                    }

                event_row.status = result.get("status", "processed_ai_qr_subscription_payment")
                db_session.add(draft)
                db_session.add(event_row)
                db_session.commit()
                return result

            payment = Payment.query.filter_by(payment_id=str(payment_data.get("id"))).first()
            if merchant_connection is not None and payment is not None and int(payment.company_id or 0) != int(merchant_connection.company_id or 0):
                raise RuntimeError("Webhook Mercado Pago con pago perteneciente a otra empresa")
            previous_payment_status = (payment.status or "").lower() if payment is not None else ""
            if payment is None:
                company_id = int(metadata.get("company_id") or ref_parts.get("company_id") or 0)
                subscription_id = int(metadata.get("subscription_id") or 0) or None
                user_id = int(metadata.get("user_id") or 0) or None

                if not subscription_id and str(ref_parts.get("subscription_id") or "").isdigit():
                    subscription_id = int(ref_parts.get("subscription_id"))
                if not company_id and str(ref_parts.get("company_id") or "").isdigit():
                    company_id = int(ref_parts.get("company_id"))
                if not user_id and str(ref_parts.get("user_id") or "").isdigit():
                    user_id = int(ref_parts.get("user_id"))

                if not company_id and flow == "pos_sale" and str(ref_parts.get("draft_payment_id") or "").isdigit():
                    draft_payment = Payment.query.filter_by(id=int(ref_parts.get("draft_payment_id"))).first()
                    if draft_payment:
                        company_id = draft_payment.company_id
                        if not user_id:
                            user_id = draft_payment.user_id

                if not company_id:
                    raise RuntimeError("Webhook Mercado Pago sin company_id valido")

                if merchant_connection is not None and int(merchant_connection.company_id or 0) != company_id:
                    raise RuntimeError("Webhook Mercado Pago con cuenta vendedora de otra empresa")

                if flow != "pos_sale" and not subscription_id:
                    raise RuntimeError("Webhook Mercado Pago sin subscription_id valido")

                if flow == "pos_sale":
                    draft_payment = None
                    draft_payment_id = ref_parts.get("draft_payment_id")
                    if draft_payment_id and str(draft_payment_id).isdigit():
                        draft_payment = Payment.query.filter_by(id=int(draft_payment_id), company_id=company_id).first()
                    if draft_payment is None:
                        draft_payment = Payment.query.filter_by(external_reference=external_reference, company_id=company_id).first()

                    if draft_payment is not None:
                        payment = draft_payment
                        payment.payment_id = str(payment_data.get("id"))
                        payment.preference_id = str(payment_data.get("order", {}).get("id") or payment.preference_id or payment_data.get("metadata", {}).get("preference_id") or "")
                        payment.external_reference = external_reference or payment.external_reference
                        payment.company_id = company_id
                        payment.subscription_id = None
                        payment.user_id = user_id or payment.user_id
                        payment.amount = float(payment_data.get("transaction_amount") or payment.amount or 0)
                        payment.currency = payment_data.get("currency_id") or payment.currency or "ARS"
                        payment.status = payment_status
                        payment.payment_method = payment_data.get("payment_method_id") or payment.payment_method or "QR Mercado Pago"
                        payment.reference = external_reference or payment.reference
                        payment.provider = "mercadopago_pos"
                        payment.payload_json = self._merge_pos_sale_draft_payload(
                            payment, payment_data, external_reference
                        )
                        payment.paid_at = paid_at or payment.paid_at
                    else:
                        payment = Payment(payment_id=str(payment_data.get("id")), preference_id=str(payment_data.get("order", {}).get("id") or payment_data.get("metadata", {}).get("preference_id") or ""), external_reference=external_reference, company_id=company_id, subscription_id=None, user_id=user_id, amount=float(payment_data.get("transaction_amount") or 0), currency=payment_data.get("currency_id") or "ARS", status=payment_status, payment_method=payment_data.get("payment_method_id"), reference=external_reference, provider="mercadopago_pos", payload_json=json.dumps(payment_data, ensure_ascii=False), paid_at=paid_at)
                        db_session.add(payment)
                        db_session.flush()
                else:
                    payment = Payment(payment_id=str(payment_data.get("id")), preference_id=str(payment_data.get("order", {}).get("id") or payment_data.get("metadata", {}).get("preference_id") or ""), external_reference=external_reference, company_id=company_id, subscription_id=subscription_id, user_id=user_id, amount=float(payment_data.get("transaction_amount") or 0), currency=payment_data.get("currency_id") or "ARS", status=payment_status, payment_method=payment_data.get("payment_method_id"), reference=external_reference, provider="mercadopago", payload_json=json.dumps(payment_data, ensure_ascii=False), paid_at=paid_at)
                    db_session.add(payment)
                    db_session.flush()
            else:
                if flow == "pos_sale":
                    expected_company_id = int(payment.company_id or 0)
                    if merchant_connection is not None and int(merchant_connection.company_id or 0) != expected_company_id:
                        raise RuntimeError("Webhook Mercado Pago con cuenta vendedora de otra empresa")
                    if metadata_company_id and metadata_company_id != expected_company_id:
                        raise RuntimeError("Webhook Mercado Pago con company_id inconsistente en metadata para POS")
                    if ref_company_id and ref_company_id != expected_company_id:
                        raise RuntimeError("Webhook Mercado Pago con company_id inconsistente en external_reference para POS")

                previous_payload = json.loads(payment.payload_json) if payment.payload_json else {}
                previous_updated_at = self._event_updated_at(previous_payload)
                if previous_updated_at and incoming_updated_at and incoming_updated_at < previous_updated_at:
                    event_row.status = "stale_ignored"
                    db_session.add(event_row)
                    return {"status": "stale_ignored", "event_key": event_key}

                payment.preference_id = str(payment_data.get("order", {}).get("id") or payment.preference_id or "")

                # Preserve a verified payment outcome against delayed notifications.
                # Reversals are the only allowed transitions away from approval.
                # Conversely, retain a canceled draft's late approval so the
                # canceled-checkout branch below can request the required refund.
                incoming_status = str(payment_status or "pending").strip().lower()
                if previous_payment_status in {"refunded", "charged_back"} and incoming_status not in {"refunded", "charged_back"}:
                    payment_status = previous_payment_status
                elif previous_payment_status == "refund_pending" and incoming_status not in {"refunded", "charged_back"}:
                    payment_status = "refund_pending"
                elif previous_payment_status == "approved" and incoming_status not in {"refunded", "charged_back"}:
                    payment_status = "approved"
                payment.status = payment_status
                payment.amount = float(payment_data.get("transaction_amount") or payment.amount or 0)
                payment.currency = payment_data.get("currency_id") or payment.currency or "ARS"
                payment.payment_method = payment_data.get("payment_method_id") or payment.payment_method
                payment.reference = external_reference or payment.reference
                payment.payload_json = (
                    self._merge_pos_sale_draft_payload(payment, payment_data, external_reference)
                    if flow == "pos_sale"
                    else json.dumps(payment_data, ensure_ascii=False)
                )
                payment.paid_at = paid_at or payment.paid_at

            subscription = None
            if payment.subscription_id:
                subscription = Subscription.query.filter_by(id=payment.subscription_id).first()
            if subscription is None:
                sub_id = ref_parts.get("subscription_id")
                if sub_id:
                    subscription = Subscription.query.filter_by(id=int(sub_id)).first()
                    if subscription:
                        payment.subscription_id = subscription.id
                        payment.company_id = subscription.company_id
                        if not payment.user_id and str(ref_parts.get("user_id") or "").isdigit():
                            payment.user_id = int(ref_parts.get("user_id"))

            if subscription is not None and int(subscription.company_id or 0) != int(payment.company_id or 0):
                raise RuntimeError("Webhook Mercado Pago con suscripcion fuera de la empresa del pago")

            company = subscription.company if subscription and subscription.company else None
            if flow == "pos_sale":
                draft_payment_id = ref_parts.get("draft_payment_id")
                if draft_payment_id and str(draft_payment_id).isdigit():
                    draft_payment = Payment.query.filter_by(id=int(draft_payment_id), company_id=payment.company_id).first()
                    if draft_payment:
                        draft_payment.payment_id = payment.payment_id or draft_payment.payment_id
                        draft_payment.preference_id = payment.preference_id or draft_payment.preference_id
                        draft_payment.external_reference = external_reference or draft_payment.external_reference
                        draft_payment.status = payment_status
                        draft_payment.amount = float(payment.amount or draft_payment.amount or 0)
                        draft_payment.currency = payment.currency or draft_payment.currency or "ARS"
                        draft_payment.payment_method = payment.payment_method or draft_payment.payment_method or "QR Mercado Pago"
                        draft_payment.provider = "mercadopago_pos"
                        draft_payment.reference = external_reference or draft_payment.reference
                        draft_payment.payload_json = self._merge_pos_sale_draft_payload(
                            draft_payment, payment_data, external_reference
                        )
                        draft_payment.paid_at = paid_at or draft_payment.paid_at
                        payment = draft_payment
                result = {"status": "processed", "payment_status": payment_status, "event_key": event_key}
            elif subscription and company:
                metadata = payment_data.get("metadata") or {}
                validation_errors = []

                expected_company_id = company.id
                expected_plan_id = int(getattr(subscription, "plan_id", 0) or 0)
                expected_user_id = int(getattr(subscription, "user_id", 0) or getattr(payment, "user_id", 0) or 0)

                metadata_company_id = int(metadata.get("company_id") or 0)
                metadata_plan_id = int(metadata.get("plan_id") or 0)
                metadata_user_id = int(metadata.get("user_id") or 0)

                ref_company_id = int(ref_parts.get("company_id") or 0) if str(ref_parts.get("company_id") or "").isdigit() else 0
                ref_plan_id = int(ref_parts.get("plan_id") or 0) if str(ref_parts.get("plan_id") or "").isdigit() else 0
                ref_user_id = int(ref_parts.get("user_id") or 0) if str(ref_parts.get("user_id") or "").isdigit() else 0

                if metadata_company_id and metadata_company_id != expected_company_id:
                    validation_errors.append("company_mismatch_metadata")
                if ref_company_id and ref_company_id != expected_company_id:
                    validation_errors.append("company_mismatch_reference")
                if metadata_plan_id and expected_plan_id and metadata_plan_id != expected_plan_id:
                    validation_errors.append("plan_mismatch_metadata")
                if ref_plan_id and expected_plan_id and ref_plan_id != expected_plan_id:
                    validation_errors.append("plan_mismatch_reference")
                if metadata_user_id and expected_user_id and metadata_user_id != expected_user_id:
                    validation_errors.append("user_mismatch_metadata")
                if ref_user_id and expected_user_id and ref_user_id != expected_user_id:
                    validation_errors.append("user_mismatch_reference")

                if payment_status == "approved":
                    subscription_metadata = SubscriptionService._metadata_dict(subscription)
                    incoming_amount = float(payment.amount or 0)
                    incoming_currency = str(payment.currency or "").strip().upper()
                    is_recurring_contract = (
                        flow == "subscription_auto"
                        or str(getattr(payment, "provider", "") or "").strip().lower() == "mercadopago_subscription"
                        or str(subscription_metadata.get("checkout_method") or "").strip().lower() == "automatic"
                    )
                    expected_amount = None
                    if is_recurring_contract:
                        try:
                            contracted = float(subscription_metadata.get("mercadopago_contracted_amount"))
                            if contracted > 0:
                                expected_amount = contracted
                        except (TypeError, ValueError, OverflowError):
                            expected_amount = None
                        expected_currency = str(
                            subscription_metadata.get("mercadopago_contracted_currency")
                            or getattr(subscription.plan, "currency", "ARS")
                            or "ARS"
                        ).strip().upper()
                        if expected_amount is None:
                            recurring_preapproval_id = str(
                                subscription_metadata.get("mercadopago_preapproval_id") or ""
                            ).strip()
                            if recurring_preapproval_id:
                                remote_contract = self.mp_service.get_preapproval(recurring_preapproval_id)
                                if str(remote_contract.get("id") or "").strip() != recurring_preapproval_id:
                                    raise RuntimeError("Mercado Pago devolvió una autorización distinta al validar el pago recurrente.")
                                remote_reference = str(remote_contract.get("external_reference") or "").strip()
                                expected_reference = str(
                                    subscription_metadata.get("mercadopago_external_reference") or ""
                                ).strip()
                                if (
                                    (remote_reference and external_reference and remote_reference != external_reference)
                                    or (expected_reference and external_reference and expected_reference != external_reference)
                                ):
                                    raise RuntimeError("La autorización recurrente no coincide con la referencia del pago.")
                                auto_recurring = remote_contract.get("auto_recurring")
                                auto_recurring = auto_recurring if isinstance(auto_recurring, dict) else {}
                                try:
                                    contracted = float(auto_recurring.get("transaction_amount"))
                                except (TypeError, ValueError, OverflowError):
                                    contracted = 0.0
                                remote_currency = str(auto_recurring.get("currency_id") or "ARS").strip().upper()
                                if contracted > 0 and isfinite(contracted):
                                    expected_amount = contracted
                                    expected_currency = remote_currency
                                    SubscriptionService._set_metadata(
                                        subscription,
                                        {
                                            "mercadopago_contracted_amount": expected_amount,
                                            "mercadopago_contracted_currency": expected_currency,
                                        },
                                    )
                                    subscription_metadata = SubscriptionService._metadata_dict(subscription)
                    else:
                        try:
                            contracted = float(subscription_metadata.get("mercadopago_qr_contracted_amount"))
                            if contracted > 0:
                                expected_amount = contracted
                        except (TypeError, ValueError, OverflowError):
                            expected_amount = None
                        expected_currency = str(
                            subscription_metadata.get("mercadopago_qr_contracted_currency")
                            or getattr(subscription.plan, "currency", "ARS")
                            or "ARS"
                        ).strip().upper()

                        if expected_amount is None:
                            preference_id = (
                                (payment_data.get("metadata") or {}).get("preference_id")
                                or payment_data.get("preference_id")
                                or getattr(payment, "preference_id", None)
                            )
                            recovered = self._preference_contract_amount(
                                company_id=company.id,
                                subscription_id=subscription.id,
                                external_reference=external_reference,
                                preference_id=preference_id,
                                plan=subscription.plan,
                            )
                            if recovered:
                                expected_amount = recovered["amount"]
                                expected_currency = recovered["currency"]
                                SubscriptionService._set_metadata(
                                    subscription,
                                    {
                                        "mercadopago_qr_contracted_amount": expected_amount,
                                        "mercadopago_qr_contracted_currency": expected_currency,
                                        "mercadopago_qr_preference_id": recovered.get("preference_id"),
                                    },
                                )

                    # A legacy recurring contract without a verifiable MP amount
                    # must not silently inherit today's catalog price.
                    # Old QR checkouts can usually be recovered from their saved preference.
                    if expected_amount is None and is_recurring_contract:
                        validation_errors.append("contract_amount_unverified")
                    elif expected_amount is None:
                        expected_amount = float(getattr(subscription.plan, "price", 0) or 0)
                    if expected_amount is not None and abs(expected_amount - incoming_amount) > 0.01:
                        validation_errors.append("amount_mismatch")
                    if expected_currency != incoming_currency:
                        validation_errors.append("currency_mismatch")

                if validation_errors:
                    payment_status = "rejected"
                    payment.status = "rejected"
                    NotificationService.record_event(db_session, company_id=company.id, payment_id=payment.id, subscription_id=subscription.id, event="mercadopago_webhook_validation_error", detail="Validación de webhook fallida: " + ",".join(validation_errors), source="mercadopago", status="rejected", event_id=event_key, payload={"payment": payment_data, "errors": validation_errors}, user_id=payment.user_id)

                subscription_metadata = SubscriptionService._metadata_dict(subscription)
                is_paid_plan_change = bool(subscription_metadata.get("pending_plan_change"))
                previous_subscription_id = subscription_metadata.get("previous_subscription_id")
                if payment_status == "approved" and is_paid_plan_change and previous_subscription_id:
                    previous_subscription = Subscription.query.filter_by(
                        id=int(previous_subscription_id),
                        company_id=company.id,
                    ).first()
                    previous_metadata = SubscriptionService._metadata_dict(previous_subscription) if previous_subscription else {}
                    previous_preapproval_id = str(previous_metadata.get("mercadopago_preapproval_id") or "").strip()
                    if previous_preapproval_id:
                        remote_previous = self.mp_service.get_preapproval(previous_preapproval_id)
                        remote_status = str(remote_previous.get("status") or "").strip().lower()
                        if remote_status not in {"cancelled", "canceled", "expired"}:
                            canceled_previous = self.mp_service.cancel_preapproval(previous_preapproval_id)
                            remote_status = str(canceled_previous.get("status") or "").strip().lower()
                            if remote_status not in {"cancelled", "canceled", "expired"}:
                                raise RuntimeError("Mercado Pago no confirmó la cancelación del preapproval anterior; el cambio nuevo queda pendiente para reintentar.")
                        if previous_subscription is not None:
                            SubscriptionService._set_metadata(
                                previous_subscription,
                                {
                                    "mercadopago_status": remote_status,
                                    "mercadopago_cancelled_for_plan_change_at": datetime.utcnow().isoformat(),
                                },
                            )
                            previous_subscription.renewal_enabled = False
                            previous_subscription.auto_renew = False
                            previous_subscription.cancel_at_period_end = True
                        NotificationService.record_event(
                            db_session,
                            company_id=company.id,
                            subscription_id=previous_subscription.id if previous_subscription else int(previous_subscription_id),
                            event="preapproval_cancelled_for_plan_change",
                            detail=f"Preapproval anterior {previous_preapproval_id} cancelado tras aprobar el nuevo plan.",
                            source="mercadopago",
                            status=remote_status,
                            event_id=f"plan-change:{subscription.id}:{previous_preapproval_id}",
                            payload={"previous_subscription_id": int(previous_subscription_id), "new_subscription_id": subscription.id},
                            user_id=payment.user_id,
                        )

                should_apply_status_transition = previous_payment_status != payment_status
                subscription_metadata = SubscriptionService._metadata_dict(subscription)
                is_cancelled_checkout = bool(subscription_metadata.get("checkout_cancelled"))
                is_replaced_subscription = bool(
                    subscription_metadata.get("closed_reason") == "plan_change"
                )
                if is_cancelled_checkout:
                    stale_refund_status = None
                    if payment_status == "approved":
                        refund = self.mp_service.refund_payment(str(payment.payment_id or ""))
                        stale_refund_status = str(refund.get("status") or "").strip().lower()
                        if stale_refund_status not in {"approved", "refunded", "pending", "in_process"}:
                            raise RuntimeError("Mercado Pago no confirmó el reembolso del checkout cancelado.")
                        payment.status = (
                            "refunded"
                            if stale_refund_status in {"approved", "refunded"}
                            else "refund_pending"
                        )
                        NotificationService.record_event(
                            db_session,
                            company_id=company.id,
                            payment_id=payment.id,
                            subscription_id=subscription.id,
                            event="cancelled_checkout_refund",
                            detail="Se recibió el pago de un checkout cancelado y se solicitó su reembolso; la suscripción no fue modificada.",
                            source="mercadopago",
                            status=stale_refund_status,
                            event_id=f"cancelled-checkout-refund:{payment.payment_id}",
                            payload={"refund_id": refund.get("id"), "refund_status": stale_refund_status},
                            user_id=payment.user_id,
                        )
                    result = {
                        "status": "cancelled_checkout_refunded" if stale_refund_status else "cancelled_checkout_payment_ignored",
                        "payment_status": payment_status,
                        "refund_status": stale_refund_status,
                        "subscription_id": subscription.id,
                        "event_key": event_key,
                    }
                elif is_replaced_subscription:
                    stale_refund_status = None
                    if payment_status == "approved":
                        refund = self.mp_service.refund_payment(str(payment.payment_id or ""))
                        stale_refund_status = str(refund.get("status") or "").strip().lower()
                        if stale_refund_status not in {"approved", "refunded", "pending", "in_process"}:
                            raise RuntimeError("Mercado Pago no confirmó el reembolso del checkout reemplazado.")
                        payment.status = (
                            "refunded"
                            if stale_refund_status in {"approved", "refunded"}
                            else "refund_pending"
                        )
                        NotificationService.record_event(
                            db_session,
                            company_id=company.id,
                            payment_id=payment.id,
                            subscription_id=subscription.id,
                            event="superseded_plan_checkout_refund",
                            detail="Se recibió el pago de un checkout reemplazado y se solicitó su reembolso; el plan no fue activado.",
                            source="mercadopago",
                            status=stale_refund_status,
                            event_id=f"superseded-plan-refund:{payment.payment_id}",
                            payload={"refund_id": refund.get("id"), "refund_status": stale_refund_status},
                            user_id=payment.user_id,
                        )
                    result = {
                        "status": "stale_payment_refunded" if stale_refund_status else "stale_payment_for_replaced_subscription",
                        "payment_status": payment_status,
                        "refund_status": stale_refund_status,
                        "subscription_id": subscription.id,
                        "event_key": event_key,
                    }
                elif should_apply_status_transition:
                    normalized_status = (payment_status or "pending").lower()
                    if normalized_status == "approved":
                        # Both "payment" and "subscription_authorized_payment" can
                        # describe the same Mercado Pago charge. The MP payment ID,
                        # not the webhook delivery/event ID, is the idempotency key.
                        checkout_method = str(
                            subscription_metadata.get("checkout_method") or ""
                        ).strip().lower()
                        # New recurring checkouts carry an explicit flow marker.
                        # Legacy one-time QR references predate that marker, so use
                        # persisted checkout method to keep QR payments manual while
                        # preserving automatic renewal for older non-QR contracts.
                        automatic_contract = flow == "subscription_auto" or (
                            not flow and checkout_method != "qr"
                        )
                        renewal_enabled = automatic_contract
                        preapproval_id = str(
                            subscription_metadata.get("mercadopago_preapproval_id") or ""
                        ).strip()
                        if automatic_contract and preapproval_id:
                            from services.mercadopago_subscription_service import MercadoPagoSubscriptionService

                            preapproval = self.mp_service.get_preapproval(preapproval_id)
                            if str(preapproval.get("id") or "").strip() != preapproval_id:
                                raise RuntimeError("Mercado Pago devolvió una autorización distinta para el pago de suscripción.")
                            remote_reference = str(preapproval.get("external_reference") or "").strip()
                            expected_reference = str(
                                subscription_metadata.get("mercadopago_external_reference") or ""
                            ).strip()
                            if expected_reference and remote_reference and expected_reference != remote_reference:
                                raise RuntimeError("La autorización remota no coincide con la referencia de la suscripción.")
                            MercadoPagoSubscriptionService.sync_preapproval(
                                db_session=db_session,
                                preapproval=preapproval,
                            )
                            renewal_enabled = str(preapproval.get("status") or "").strip().lower() == "authorized"
                        SubscriptionService.run_command(
                            db_session,
                            SubscriptionService.RenewSubscriptionCommand(
                                company_id=company.id,
                                subscription_id=subscription.id,
                                payment_status="approved",
                                paid_at=paid_at,
                                renewal_enabled=renewal_enabled,
                                actor_user_id=payment.user_id,
                                actor_role="system",
                                origin="webhook",
                                idempotency_key=f"mercadopago-payment-approved:{payment.payment_id or data_id}",
                            ),
                        )
                    elif normalized_status == "refunded":
                        # A refund is not a successful renewal and must never add
                        # another billing period.
                        NotificationService.record_event(
                            db_session,
                            company_id=company.id,
                            payment_id=payment.id,
                            subscription_id=subscription.id,
                            event="mercadopago_payment_refunded",
                            detail=f"Pago {payment.payment_id} reembolsado; no se extiende el período de suscripción.",
                            source="mercadopago",
                            status="refunded",
                            event_id=f"mercadopago-refunded:{payment.payment_id}",
                            payload=payment_data,
                            user_id=payment.user_id,
                        )
                    elif normalized_status == "cancelled":
                        SubscriptionService.run_command(db_session, SubscriptionService.CancelSubscriptionCommand(company_id=company.id, subscription_id=subscription.id, actor_user_id=payment.user_id, actor_role="system", origin="webhook", idempotency_key=f"webhook-cancel:{event_key}:{subscription.id}", cancel_at_period_end=False))
                    elif normalized_status in {"expired", "rejected"}:
                        # A failed attempt to charge the next period must not
                        # revoke an already-paid active period.
                        paid_until = subscription.next_billing_date or subscription.ends_at
                        if paid_until is not None and getattr(paid_until, "tzinfo", None) is not None:
                            paid_until = paid_until.astimezone(timezone.utc).replace(tzinfo=None)
                        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
                        current_state = SubscriptionService._normalize_state(subscription.status)
                        has_paid_access = bool(
                            current_state in SubscriptionService.ACTIVE_STATUSES
                            and paid_until is not None
                            and paid_until > now_utc
                        )
                        if not has_paid_access:
                            SubscriptionService.run_command(
                                db_session,
                                SubscriptionService.ExpireSubscriptionCommand(
                                    company_id=company.id,
                                    subscription_id=subscription.id,
                                    actor_user_id=payment.user_id,
                                    actor_role="system",
                                    origin="webhook",
                                    idempotency_key=f"webhook-expire:{event_key}:{subscription.id}",
                                    reason=f"webhook_{normalized_status}",
                                ),
                            )
                        else:
                            NotificationService.record_event(
                                db_session,
                                company_id=company.id,
                                payment_id=payment.id,
                                subscription_id=subscription.id,
                                event="renewal_payment_failed_paid_period_preserved",
                                detail=(
                                    f"El intento de renovación quedó {normalized_status}; "
                                    f"se conserva el acceso pagado hasta {paid_until.isoformat()}."
                                ),
                                source="mercadopago",
                                status=normalized_status,
                                event_id=f"renewal-failed-paid-period:{payment.payment_id}:{normalized_status}",
                                payload={"payment_id": payment.payment_id, "paid_until": paid_until.isoformat()},
                                user_id=payment.user_id,
                            )
                    elif normalized_status == "charged_back":
                        SubscriptionService.run_command(db_session, SubscriptionService.ExpireSubscriptionCommand(company_id=company.id, subscription_id=subscription.id, actor_user_id=payment.user_id, actor_role="system", origin="webhook", idempotency_key=f"webhook-suspend:{event_key}:{subscription.id}", reason="webhook_suspend"))
                    else:
                        SubscriptionService.apply_payment_status(subscription, payment_status)
                # A payment/renewal webhook must never undo an explicit
                # SuperAdmin company suspension. Subscription status governs
                # billing entitlement; company.active is an independent control.
                if payment.status == "approved" and subscription.status in {"active", "approved"}:
                    if payment.invoice_id is None:
                        invoice = InvoiceService.create_invoice(db_session, company=company, subscription=subscription, amount=float(payment.amount or 0), currency=payment.currency or "ARS", detail=f"Cobro Mercado Pago {payment.payment_id}", payment_id=payment.payment_id)
                        payment.invoice_id = invoice.id
                    ReferralService.create_commission_for_sale(db_session, company_id=company.id, subscription=subscription, payment=payment, plan=subscription.plan)

                user = User.query.filter_by(id=payment.user_id).first() if payment.user_id else None
                NotificationService.record_event(db_session, company_id=company.id, payment_id=payment.id, subscription_id=subscription.id, invoice_id=payment.invoice_id, event="mercadopago_webhook_payment", detail=f"Pago {payment.payment_id} en estado {payment.status}", source="mercadopago", status=payment.status, event_id=event_key, payload=payment_data, user_id=user.id if user else None)
                if not is_replaced_subscription and not is_cancelled_checkout:
                    result = {"status": "processed", "payment_status": payment_status, "event_key": event_key}

        elif event_type in {"preapproval", "subscription_preapproval"}:
            preapproval_data = self.mp_service.get_preapproval(data_id)

            from app import SaaSCommercialCheckout
            from services.saas_commercial_whatsapp import activate_commercial_checkout, get_commercial_company
            from services.ai_agent.whatsapp_service import WhatsAppService

            commercial = activate_commercial_checkout(preapproval=preapproval_data)
            if commercial is not None:
                if commercial.get("activation_url"):
                    checkout_id = commercial.get("checkout_id")
                    checkout = db_session.get(SaaSCommercialCheckout, checkout_id) if checkout_id else None
                    if checkout is not None:
                        message = (
                            "✅ Pago autorizado. Tu empresa de StockArMobile ya está creada. "
                            "Completá tu contraseña para ingresar: "
                            f"{commercial['activation_url']}"
                        )
                        WhatsAppService.send_text(
                            get_commercial_company(),
                            to=checkout.phone,
                            body=message,
                        )
                result = {
                    "status": "processed_commercial_checkout",
                    "event_key": event_key,
                    "checkout_status": commercial.get("status"),
                    "company_id": commercial.get("company_id"),
                }
            else:
                from services.ai_agent.branch_vendor_service import sync_preapproval as sync_branch_vendor_preapproval
                branch_license = sync_branch_vendor_preapproval(preapproval_data)
                if branch_license is not None:
                    result = {
                        "status": "processed_branch_vendor_preapproval",
                        "company_id": branch_license.company_id,
                        "branch_id": branch_license.branch_id,
                        "license_status": branch_license.status,
                        "event_key": event_key,
                    }
                    event_row.status = result["status"]
                    db_session.add(event_row)
                    return result

                subscription_id = preapproval_data.get("external_reference")
                subscription = None
                if subscription_id and str(subscription_id).isdigit():
                    subscription = Subscription.query.filter_by(id=int(subscription_id)).first()
                if subscription:
                    status = (preapproval_data.get("status") or "pending").lower()
                    SubscriptionService.run_command(
                        db_session,
                        SubscriptionService.ChangePaymentMethodCommand(
                            company_id=subscription.company_id,
                            subscription_id=subscription.id,
                            actor_user_id=None,
                            actor_role="system",
                            origin="webhook",
                            idempotency_key=f"webhook-preapproval-meta:{event_key}:{subscription.id}",
                            payment_method="mercadopago_subscription",
                            metadata={"mercadopago_subscription_id": str(preapproval_data.get("id") or "")},
                        ),
                    )
                    if status in {"authorized", "pending", "in_process"}:
                        SubscriptionService.apply_payment_status(subscription, status)
                    elif status in {"approved"}:
                        SubscriptionService.run_command(
                            db_session,
                            SubscriptionService.ReactivateSubscriptionCommand(
                                company_id=subscription.company_id,
                                subscription_id=subscription.id,
                                actor_user_id=None,
                                actor_role="system",
                                origin="webhook",
                                idempotency_key=f"webhook-preapproval-reactivate:{event_key}:{subscription.id}",
                            ),
                        )
                    elif status in {"cancelled", "paused"}:
                        SubscriptionService.run_command(
                            db_session,
                            SubscriptionService.CancelSubscriptionCommand(
                                company_id=subscription.company_id,
                                subscription_id=subscription.id,
                                actor_user_id=None,
                                actor_role="system",
                                origin="webhook",
                                idempotency_key=f"webhook-preapproval-cancel:{event_key}:{subscription.id}",
                                cancel_at_period_end=False,
                            ),
                        )
                result = {"status": "processed_preapproval", "event_key": event_key}

        event_row.status = result.get("status")
        ReferralService.refresh_commission_states(db_session)
        db_session.add(event_row)
        return result
