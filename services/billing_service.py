"""Orquestador de facturacion/suscripciones para checkout y renovaciones."""

from __future__ import annotations

import base64
import json
import math
from io import BytesIO

import qrcode

from services.billing_notification_service import NotificationService
from services.mercadopago_service import MercadoPagoService
from services.subscription_service import SubscriptionService


class BillingService:
    def __init__(self):
        self.mp_service = MercadoPagoService()

    def create_checkout_for_plan(self, *, db_session, company, plan, user, subscription=None):
        from app import Payment, PaymentHistory, Subscription

        plan_code = str(getattr(plan, "code", "") or "").strip().lower()
        try:
            amount = float(getattr(plan, "price", 0) or 0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("El plan seleccionado no tiene un importe válido para cobrar.") from exc
        if plan_code == "trial" or not math.isfinite(amount) or amount <= 0:
            raise ValueError("El plan de prueba o un plan sin precio no puede cobrarse por Mercado Pago. Elegí un plan pago.")

        target_subscription = subscription
        if target_subscription is None:
            result = SubscriptionService.change_plan_transaction(
                db_session,
                company=company,
                plan=plan,
                actor_user_id=user.id,
                origin="billing_checkout",
                managed_by="system",
            )
            target_subscription = result["subscription"]
        target_subscription = (
            db_session.query(Subscription)
            .filter_by(id=target_subscription.id, company_id=company.id)
            .with_for_update()
            .first()
        )
        if target_subscription is None or target_subscription.plan_id != plan.id:
            raise ValueError("La suscripción pendiente no corresponde al plan seleccionado.")

        checkout_events = db_session.query(PaymentHistory).filter_by(
            company_id=company.id,
            subscription_id=target_subscription.id,
            event="checkout_preference_created",
        )
        checkout_attempts = checkout_events.count()
        latest_event = checkout_events.order_by(PaymentHistory.id.desc()).first()
        if latest_event is not None:
            try:
                existing_preference = json.loads(latest_event.payload_json or "{}")
            except (TypeError, ValueError):
                existing_preference = {}
            if isinstance(existing_preference, dict):
                preference_id = str(latest_event.event_id or existing_preference.get("id") or "").strip()
                checkout_url = str(
                    existing_preference.get("init_point")
                    or existing_preference.get("sandbox_init_point")
                    or ""
                ).strip()
                if preference_id and checkout_url:
                    payment = db_session.query(Payment).filter_by(
                        company_id=company.id,
                        subscription_id=target_subscription.id,
                        preference_id=preference_id,
                    ).first()
                    payment_status = str(getattr(payment, "status", "") or "").strip().lower()
                    if payment is None or payment_status in {"pending", "in_process", "authorized"}:
                        try:
                            contracted_amount = float(
                                existing_preference.get("stockarmobile_contracted_amount_ars")
                            )
                        except (TypeError, ValueError, OverflowError):
                            contracted_amount = 0.0
                        contracted_currency = str(
                            existing_preference.get("stockarmobile_contracted_currency")
                            or ""
                        ).strip().upper()
                        if contracted_amount <= 0:
                            items = existing_preference.get("items") or []
                            try:
                                contracted_amount = sum(
                                    float(item.get("unit_price") or 0) * float(item.get("quantity") or 1)
                                    for item in items
                                    if isinstance(item, dict)
                                )
                                contracted_currency = next(
                                    (
                                        str(item.get("currency_id") or "").strip().upper()
                                        for item in items
                                        if isinstance(item, dict) and item.get("currency_id")
                                    ),
                                    contracted_currency,
                                )
                            except (TypeError, ValueError, OverflowError):
                                contracted_amount = 0.0
                        if contracted_amount > 0:
                            contracted_currency = contracted_currency or str(plan.currency or "ARS").strip().upper()
                            existing_preference["stockarmobile_contracted_amount_ars"] = contracted_amount
                            existing_preference["stockarmobile_contracted_currency"] = contracted_currency
                            SubscriptionService._set_metadata(
                                target_subscription,
                                {
                                    "checkout_method": "qr",
                                    "mercadopago_qr_contracted_amount": contracted_amount,
                                    "mercadopago_qr_contracted_currency": contracted_currency,
                                    "mercadopago_qr_preference_id": preference_id,
                                },
                            )
                        return {
                            "subscription": target_subscription,
                            "preference": existing_preference,
                            "checkout_status": "pending",
                            "reused": True,
                        }
                    if payment_status == "approved":
                        from app import utcnow

                        next_due = target_subscription.next_billing_date
                        if next_due is None or next_due > utcnow():
                            return {
                                "subscription": target_subscription,
                                "preference": existing_preference,
                                "checkout_status": "paid",
                                "reused": True,
                            }

        attempt = checkout_attempts + 1

        external_reference = (
            f"company_id:{company.id}|plan_id:{plan.id}|subscription_id:{target_subscription.id}|"
            f"user_id:{user.id}|checkout_attempt:{attempt}"
        )
        SubscriptionService.run_command(
            db_session,
            SubscriptionService.ChangePaymentMethodCommand(
                company_id=company.id,
                subscription_id=target_subscription.id,
                actor_user_id=user.id,
                actor_role=getattr(user, "role", None),
                origin="checkout",
                idempotency_key=f"payment-method:{company.id}:{target_subscription.id}:{external_reference}",
                payment_method="mercadopago",
                external_reference=external_reference,
            ),
        )

        preference = self.mp_service.create_checkout_preference(
            title=f"StockArmobile - {plan.name}",
            amount=float(plan.price or 0),
            currency=plan.currency or "ARS",
            external_reference=external_reference,
            company_id=company.id,
            plan_id=plan.id,
            subscription_id=target_subscription.id,
            user_id=user.id,
        )

        preference_payload = {
            **(preference or {}),
            "stockarmobile_contracted_amount_ars": amount,
            "stockarmobile_contracted_currency": str(plan.currency or "ARS").strip().upper(),
        }
        NotificationService.record_event(
            db_session,
            company_id=company.id,
            subscription_id=target_subscription.id,
            event="checkout_preference_created",
            detail=f"Preference {preference.get('id')} para plan {plan.name}",
            source="mercadopago",
            status="pending",
            event_id=str(preference.get("id") or ""),
            payload=preference_payload,
            user_id=user.id,
        )
        SubscriptionService._set_metadata(
            target_subscription,
            {
                "checkout_method": "qr",
                "checkout_cancelled": False,
                "mercadopago_qr_contracted_amount": amount,
                "mercadopago_qr_contracted_currency": str(plan.currency or "ARS").strip().upper(),
                "mercadopago_qr_preference_id": str(preference.get("id") or "").strip() or None,
            },
        )
        return {"subscription": target_subscription, "preference": preference}

    @staticmethod
    def checkout_preview_payload(*, preference: dict, plan, company) -> dict:
        checkout_url = preference.get("init_point") or preference.get("sandbox_init_point") or ""
        try:
            contracted_amount = float(preference.get("stockarmobile_contracted_amount_ars") or 0)
        except (TypeError, ValueError, OverflowError):
            contracted_amount = 0.0
        contracted_currency = str(preference.get("stockarmobile_contracted_currency") or "").strip().upper()
        if contracted_amount <= 0:
            items = preference.get("items") or []
            try:
                contracted_amount = sum(
                    float(item.get("unit_price") or 0) * float(item.get("quantity") or 1)
                    for item in items
                    if isinstance(item, dict)
                )
                contracted_currency = contracted_currency or next(
                    (
                        str(item.get("currency_id") or "").strip().upper()
                        for item in items
                        if isinstance(item, dict) and item.get("currency_id")
                    ),
                    "",
                )
            except (TypeError, ValueError, OverflowError):
                contracted_amount = 0.0
        if contracted_amount <= 0:
            contracted_amount = float(getattr(plan, "price", 0) or 0)
        contracted_currency = contracted_currency or str(getattr(plan, "currency", "ARS") or "ARS").strip().upper()
        return {
            "preference_id": preference.get("id"),
            "checkout_url": checkout_url,
            "plan_name": getattr(plan, "name", "Plan"),
            "amount": contracted_amount,
            "currency": contracted_currency,
            "company_name": getattr(company, "name", ""),
            "qr_data_uri": BillingService._qr_data_uri(checkout_url) if checkout_url else "",
        }

    @staticmethod
    def _qr_data_uri(content: str) -> str:
        qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=2)
        qr.add_data(content)
        qr.make(fit=True)
        image = qr.make_image(fill_color="black", back_color="white")
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
        return f"data:image/png;base64,{encoded}"

    @staticmethod
    def _stop_mercadopago_preapproval_for_manual_operation(
        mp, preapproval_id: str, remote: dict, *, operation: str
    ) -> str:
        """Stop future recurring charges using a transition supported by MP.

        An authorized preapproval can be paused and later reactivated.
        A pending preapproval has no payment method and cannot transition to
        paused; cancel it instead. Unknown/intermediate states are not mutated.
        """
        remote_id = str((remote or {}).get("id") or "").strip()
        if remote_id != preapproval_id:
            raise RuntimeError("Mercado Pago devolvió una autorización diferente a la registrada.")

        remote_status = str((remote or {}).get("status") or "").strip().lower()
        if remote_status == "authorized":
            updated = mp.update_preapproval(preapproval_id, {"status": "paused"})
            if str((updated or {}).get("id") or "").strip() != preapproval_id:
                raise RuntimeError(f"Mercado Pago devolvió una autorización diferente al pausar para {operation}.")
            updated_status = str((updated or {}).get("status") or "").strip().lower()
            if updated_status != "paused":
                failure_detail = (
                    "La renovación manual no fue aplicada."
                    if operation == "la renovación manual"
                    else "La suspensión administrativa no fue aplicada."
                )
                raise RuntimeError(
                    f"Mercado Pago no confirmó la pausa para {operation} "
                    f"(estado informado: {updated_status or 'desconocido'}). {failure_detail}"
                )
            return updated_status

        if remote_status == "pending":
            # MP does not allow pending -> paused. A pending preapproval has no
            # payment method and cannot be resumed by the seller; cancel it so
            # a late payer action cannot unexpectedly switch this account back
            # to recurring billing. The MP path will create a fresh contract.
            cancelled = mp.cancel_preapproval(preapproval_id)
            if str((cancelled or {}).get("id") or "").strip() != preapproval_id:
                raise RuntimeError(f"Mercado Pago devolvió una autorización diferente al cancelar para {operation}.")
            cancelled_status = str((cancelled or {}).get("status") or "").strip().lower()
            if cancelled_status not in {"cancelled", "canceled"}:
                raise RuntimeError(
                    f"Mercado Pago no confirmó la cancelación de la autorización pendiente para {operation} "
                    f"(estado informado: {cancelled_status or 'desconocido'})."
                )
            return cancelled_status

        if remote_status in {"paused", "cancelled", "canceled", "expired", "rejected"}:
            return remote_status

        raise RuntimeError(
            f"No se puede completar {operation}: Mercado Pago informó el estado "
            f"'{remote_status or 'desconocido'}'. No se modificó la suscripción local."
        )

    @staticmethod
    def renew_manually(
        db_session, *, subscription, user_id: int | None = None,
        origin: str = "superadmin", actor_role: str | None = None,
        payment_method: str = "other", payment_reference: str | None = None,
        note: str | None = None,
    ) -> bool:
        """Grant one local period and pause, rather than destroy, an MP contract.

        A recurring authorization is verified and paused before local access is
        extended. A failed pause or unresolved payment leaves the local period
        untouched. The previous preapproval remains linked for later reuse.
        """
        from app import Payment, utcnow

        metadata = SubscriptionService._metadata_dict(subscription)
        payment_method = str(payment_method or "").strip().lower()
        allowed_methods = {"cash", "bank_transfer", "other", "complimentary"}
        if payment_method not in allowed_methods:
            raise RuntimeError("Seleccioná un medio válido para registrar la renovación manual.")

        # Refuse to renew a historical row while another subscription is
        # operational for this tenant.
        current = SubscriptionService.active_subscription_for_company(subscription.company_id)
        if current is not None and current.id != subscription.id:
            current_effective_status = SubscriptionService.get_effective_subscription_status(
                current, company=getattr(current, "company", None)
            )
            current_is_operational = (
                SubscriptionService._normalize_state(current.status) in SubscriptionService.OPEN_STATUSES
                and current_effective_status not in {
                    SubscriptionService.STATE_EXPIRED,
                    SubscriptionService.STATE_TRIAL_EXPIRED,
                    SubscriptionService.STATE_CANCELLED,
                    SubscriptionService.STATE_SUSPENDED,
                }
            )
            if current_is_operational:
                raise RuntimeError(
                    f"La empresa ya tiene otra suscripción operativa vigente (ID {current.id}). "
                    "Renová esa suscripción para evitar duplicar períodos."
                )

        # Pending/authorized payments may already represent a charge in flight.
        # Do not grant another period until those provider events are reconciled.
        if hasattr(db_session, "query"):
            pending_count = (
                db_session.query(Payment)
                .filter(
                    Payment.company_id == subscription.company_id,
                    Payment.subscription_id == subscription.id,
                    Payment.status.in_(["pending", "in_process", "authorized"]),
                )
                .count()
            )
            if pending_count:
                raise RuntimeError(
                    "Hay un pago pendiente o en proceso asociado a esta suscripción. "
                    "Conciliá ese pago antes de renovarla manualmente para evitar duplicaciones."
                )

        preapproval_id = str(
            metadata.get("mercadopago_preapproval_id")
            or getattr(subscription, "mercadopago_subscription_id", "")
            or ""
        ).strip()
        if preapproval_id and not metadata.get("mercadopago_preapproval_id"):
            SubscriptionService._set_metadata(
                subscription,
                {"mercadopago_preapproval_id": preapproval_id},
            )
            metadata["mercadopago_preapproval_id"] = preapproval_id
        remote_status = "not_configured"

        if preapproval_id:
            mp = MercadoPagoService()
            remote = mp.get_preapproval(preapproval_id)
            remote_status = BillingService._stop_mercadopago_preapproval_for_manual_operation(
                mp,
                preapproval_id,
                remote,
                operation="la renovación manual",
            )

        SubscriptionService.run_command(
            db_session,
            SubscriptionService.RenewSubscriptionCommand(
                company_id=subscription.company_id,
                subscription_id=subscription.id,
                actor_user_id=user_id,
                actor_role=actor_role,
                origin=origin,
                ip_address=None,
                renewal_enabled=False,
                idempotency_key=BillingService._subscription_action_key(
                    "manual-renew", subscription, user_id
                ),
            ),
        )

        subscription.renewal_enabled = False
        subscription.auto_renew = False
        subscription.cancel_at_period_end = False
        renewed_at = utcnow()
        SubscriptionService._set_metadata(
            subscription,
            {
                "manual_renewal_mode": True,
                "manual_renewal_at": renewed_at.isoformat(),
                "manual_renewal_by_user_id": user_id,
                "manual_renewal_payment_method": payment_method,
                "manual_renewal_payment_reference": (payment_reference or "").strip()[:160] or None,
                "manual_renewal_note": (note or "").strip()[:255] or None,
                "manual_renewal_provider_preapproval_id": preapproval_id or None,
                "mercadopago_manual_pause_requested": bool(preapproval_id and remote_status == "paused"),
                "mercadopago_manual_pause_status": remote_status if preapproval_id and remote_status == "paused" else None,
                "mercadopago_manual_pending_cancelled": bool(preapproval_id and remote_status in {"cancelled", "canceled"}),
                "mercadopago_status": remote_status if preapproval_id else metadata.get("mercadopago_status"),
                "mercadopago_reactivation_init_point": None,
            },
        )
        NotificationService.record_event(
            db_session,
            company_id=subscription.company_id,
            subscription_id=subscription.id,
            event="subscription_manual_renewed",
            detail=(
                "Período renovado manualmente; el contrato recurrente de Mercado Pago quedó pausado."
                if preapproval_id and remote_status == "paused"
                else "Período renovado manualmente; la autorización pendiente de Mercado Pago fue cancelada porque aún no tenía un medio de pago."
                if preapproval_id and remote_status in {"cancelled", "canceled"}
                else "Período renovado manualmente por administración."
            ),
            source=origin,
            status=subscription.status,
            payload={
                "renewal_mode": "manual",
                "payment_method": payment_method,
                "payment_reference": (payment_reference or "").strip()[:160] or None,
                "mercadopago_preapproval_id": preapproval_id or None,
                "mercadopago_status": remote_status,
            },
            user_id=user_id,
        )
        return bool(preapproval_id and remote_status == "paused")

    @staticmethod
    def cancel_subscription(
        db_session, *, subscription, user_id: int | None = None,
        cancel_at_period_end: bool = True,
        origin: str = "portal",
        actor_role: str | None = None,
    ):
        """Cancel MP recurring billing and apply the caller's explicit access policy."""
        metadata = SubscriptionService._metadata_dict(subscription)
        preapproval_id = str(metadata.get("mercadopago_preapproval_id") or "").strip()
        remote_status = "not_configured"

        if preapproval_id:
            mp = MercadoPagoService()
            remote = mp.get_preapproval(preapproval_id)
            remote_status = str(remote.get("status") or "").strip().lower()
            if remote_status in {"authorized", "paused", "pending", "in_process"}:
                canceled = mp.cancel_preapproval(preapproval_id)
                remote_status = str(canceled.get("status") or "canceled").strip().lower()
                if remote_status not in {"canceled", "cancelled"}:
                    raise RuntimeError(
                        f"Mercado Pago no confirmó la cancelación de la suscripción automática (estado: {remote_status or 'desconocido'})."
                    )
            elif remote_status not in {"canceled", "cancelled", "expired", "rejected"}:
                raise RuntimeError(
                    f"No se puede cancelar la suscripción automática de Mercado Pago porque su estado actual es '{remote_status or 'desconocido'}'."
                )

        SubscriptionService.run_command(
            db_session,
            SubscriptionService.CancelSubscriptionCommand(
                company_id=subscription.company_id,
                subscription_id=subscription.id,
                actor_user_id=user_id,
                actor_role=actor_role,
                origin=origin,
                idempotency_key=BillingService._subscription_action_key("cancel", subscription, user_id),
                cancel_at_period_end=bool(cancel_at_period_end),
            ),
        )
        SubscriptionService._set_metadata(
            subscription,
            {
                "mercadopago_cancellation_requested": True,
                "mercadopago_cancellation_status": remote_status,
                "cancel_requested_by_user_id": user_id,
            },
        )
        NotificationService.record_event(
            db_session,
            company_id=subscription.company_id,
            subscription_id=subscription.id,
            event="subscription_cancel_requested",
            detail=(
                "Mercado Pago cancelado; el acceso pagado se conserva hasta el vencimiento."
                if cancel_at_period_end
                else "Contrato recurrente de Mercado Pago cancelado por administración; acceso local bloqueado según la acción administrativa."
            ),
            source=origin,
            status="cancelled",
            payload={"preapproval_id": preapproval_id, "remote_status": remote_status},
            user_id=user_id,
        )
        return subscription

    @staticmethod
    def suspend_subscription(db_session, *, subscription, user_id: int | None = None, reason: str = "superadmin_suspend"):
        """Pause MP recurring billing before applying an intentional local suspension."""
        metadata = SubscriptionService._metadata_dict(subscription)
        preapproval_id = str(metadata.get("mercadopago_preapproval_id") or "").strip()
        remote_status = "not_configured"
        if preapproval_id:
            mp = MercadoPagoService()
            remote = mp.get_preapproval(preapproval_id)
            remote_status = BillingService._stop_mercadopago_preapproval_for_manual_operation(
                mp,
                preapproval_id,
                remote,
                operation="la suspensión administrativa",
            )

        result = SubscriptionService.run_command(
            db_session,
            SubscriptionService.ExpireSubscriptionCommand(
                company_id=subscription.company_id,
                subscription_id=subscription.id,
                actor_user_id=user_id,
                actor_role="superadmin",
                origin="superadmin",
                idempotency_key=BillingService._subscription_action_key("suspend", subscription, user_id),
                reason=reason,
            ),
        )
        SubscriptionService._set_metadata(
            subscription,
            {"mercadopago_suspension_status": remote_status, "mercadopago_suspended_by_user_id": user_id},
        )
        NotificationService.record_event(
            db_session,
            company_id=subscription.company_id,
            subscription_id=subscription.id,
            event="subscription_suspended",
            detail="Suscripción suspendida por administración; estado recurrente verificado en Mercado Pago.",
            source="superadmin",
            status=remote_status,
            payload={"preapproval_id": preapproval_id or None, "remote_status": remote_status, "reason": reason},
            user_id=user_id,
        )
        return result

    @staticmethod
    def _subscription_action_key(action: str, subscription, user_id: int | None = None) -> str:
        """Stable across retries, but different after the subscription state changes."""
        import hashlib

        revision = "|".join([
            str(getattr(subscription, "status", "") or ""),
            str(getattr(subscription, "updated_at", "") or ""),
            str(getattr(subscription, "ends_at", "") or ""),
            str(bool(getattr(subscription, "renewal_enabled", False))),
            str(bool(getattr(subscription, "auto_renew", False))),
            str(bool(getattr(subscription, "cancel_at_period_end", False))),
        ])
        digest = hashlib.sha256(revision.encode("utf-8")).hexdigest()[:20]
        return f"{action}:{getattr(subscription, 'company_id', 0)}:{getattr(subscription, 'id', 0)}:{user_id or 0}:{digest}"

    @staticmethod
    def _create_mercadopago_reactivation(
        db_session, *, subscription, user_id: int | None = None,
        origin: str = "portal", actor_role: str | None = None,
    ):
        """Create or safely resume one provider authorization for this subscription."""
        from app import Company, Plan, User
        from config.billing_config import load_billing_config
        from services.mercadopago_subscription_service import MercadoPagoSubscriptionService

        company = db_session.get(Company, subscription.company_id)
        plan = getattr(subscription, "plan", None) or db_session.get(Plan, subscription.plan_id)
        if company is None or plan is None:
            raise RuntimeError("No se pudo determinar la empresa o el plan para renovar con Mercado Pago.")

        metadata = SubscriptionService._metadata_dict(subscription)
        payer_email = (
            str(metadata.get("mercadopago_payer_email") or "").strip()
            or str(getattr(company, "contact_email", None) or "").strip()
        )
        # When no company contact is stored, use an account email only if that
        # account belongs to the tenant. Never use the acting SuperAdmin's email.
        user = db_session.get(User, user_id) if user_id else None
        if (
            not payer_email
            and user is not None
            and getattr(user, "company_id", None) == subscription.company_id
        ):
            payer_email = str(getattr(user, "email", None) or "").strip()
        if not payer_email or "@" not in payer_email:
            raise RuntimeError(
                "La empresa necesita un email de facturación válido para autorizar la renovación en Mercado Pago."
            )

        config = load_billing_config()
        response = MercadoPagoSubscriptionService.create(
            db_session=db_session,
            company=company,
            subscription=subscription,
            plan=plan,
            payer_email=payer_email,
            notification_url=config.notification_url,
            back_url=config.success_url,
        )
        response_status = str(response.get("status") or "pending").strip().lower()
        if response_status == "authorized":
            # Re-read the exact preapproval from Mercado Pago before enabling
            # local automatic renewal. The recursive call now has its new ID.
            return BillingService.reactivate_subscription(
                db_session,
                subscription=subscription,
                user_id=user_id,
                origin=origin,
                actor_role=actor_role,
            )

        init_point = str(response.get("init_point") or "").strip()
        if not init_point:
            raise RuntimeError(
                "Mercado Pago no devolvió un enlace para completar la autorización. "
                "La renovación automática local permanece deshabilitada."
            )
        SubscriptionService._set_metadata(
            subscription,
            {
                "manual_renewal_mode": False,
                "mercadopago_status": response_status,
                "mercadopago_reactivation_init_point": init_point,
            },
        )
        NotificationService.record_event(
            db_session,
            company_id=subscription.company_id,
            subscription_id=subscription.id,
            event="subscription_reactivation_authorization_pending",
            detail="Se generó o recuperó una autorización de Mercado Pago; la activación local espera la confirmación del proveedor.",
            source=origin,
            status="pending",
            payload={
                "preapproval_id": response.get("id"),
                "init_point": init_point,
                "provider_status": response_status,
            },
            user_id=user_id,
        )
        db_session.flush()
        return subscription

    @staticmethod
    def reactivate_subscription(
        db_session, *, subscription, user_id: int | None = None,
        origin: str = "portal", actor_role: str | None = None,
    ):
        """Enable automatic renewal only after Mercado Pago verifies authorization.

        Paused contracts are resumed. Missing or terminal contracts get one
        new authorization attempt through the idempotent subscription service.
        Pending authorizations redirect the payer; no local auto-renew is enabled.
        """
        metadata = SubscriptionService._metadata_dict(subscription)
        preapproval_id = str(
            metadata.get("mercadopago_preapproval_id")
            or getattr(subscription, "mercadopago_subscription_id", "")
            or ""
        ).strip()
        if preapproval_id and not metadata.get("mercadopago_preapproval_id"):
            SubscriptionService._set_metadata(
                subscription,
                {"mercadopago_preapproval_id": preapproval_id},
            )

        if not preapproval_id:
            return BillingService._create_mercadopago_reactivation(
                db_session,
                subscription=subscription,
                user_id=user_id,
                origin=origin,
                actor_role=actor_role,
            )

        mp = MercadoPagoService()
        remote = mp.get_preapproval(preapproval_id)
        remote_id = str(remote.get("id") or "").strip()
        remote_status = str(remote.get("status") or "").strip().lower()
        if remote_id != preapproval_id:
            raise RuntimeError("Mercado Pago devolvió una autorización diferente a la registrada.")

        if remote_status == "paused":
            remote = mp.update_preapproval(preapproval_id, {"status": "authorized"})
            if str(remote.get("id") or "").strip() != preapproval_id:
                raise RuntimeError("Mercado Pago devolvió una autorización diferente al reactivar.")
            remote_status = str(remote.get("status") or "").strip().lower()
            if remote_status != "authorized":
                raise RuntimeError(
                    "Mercado Pago no confirmó la reactivación; el acceso y la renovación local no se modificaron."
                )

        if remote_status == "authorized":
            SubscriptionService.run_command(
                db_session,
                SubscriptionService.ReactivateSubscriptionCommand(
                    company_id=subscription.company_id,
                    subscription_id=subscription.id,
                    actor_user_id=user_id,
                    actor_role=actor_role,
                    origin=origin,
                    idempotency_key=BillingService._subscription_action_key("reactivate", subscription, user_id),
                ),
            )
            SubscriptionService._set_metadata(
                subscription,
                {
                    "manual_renewal_mode": False,
                    "mercadopago_status": "authorized",
                    "mercadopago_reactivation_init_point": None,
                    "manual_renewal_converted_to_mercadopago_at": __import__("datetime").datetime.now(
                        __import__("datetime").timezone.utc
                    ).isoformat(),
                },
            )
            NotificationService.record_event(
                db_session,
                company_id=subscription.company_id,
                subscription_id=subscription.id,
                event="subscription_reactivated",
                detail="Renovación automática habilitada después de verificar la autorización en Mercado Pago.",
                source=origin,
                status=SubscriptionService.active_subscription_for_company(subscription.company_id).status,
                user_id=user_id,
                payload={"preapproval_id": preapproval_id, "provider_status": remote_status},
            )
            return subscription

        if remote_status in {"pending", "in_process"}:
            from urllib.parse import urlencode

            init_point = str(remote.get("init_point") or "").strip()
            if not init_point:
                init_point = (
                    "https://www.mercadopago.com.ar/subscriptions/checkout?"
                    + urlencode({"preapproval_id": preapproval_id})
                )
            SubscriptionService._set_metadata(
                subscription,
                {
                    "manual_renewal_mode": False,
                    "mercadopago_status": remote_status,
                    "mercadopago_reactivation_init_point": init_point,
                },
            )
            NotificationService.record_event(
                db_session,
                company_id=subscription.company_id,
                subscription_id=subscription.id,
                event="subscription_reactivation_authorization_pending",
                detail="La autorización de Mercado Pago sigue pendiente; no se habilitó la renovación local.",
                source=origin,
                status="pending",
                payload={"preapproval_id": preapproval_id, "init_point": init_point},
                user_id=user_id,
            )
            db_session.flush()
            return subscription

        if remote_status in {"cancelled", "canceled", "expired", "rejected"}:
            return BillingService._create_mercadopago_reactivation(
                db_session,
                subscription=subscription,
                user_id=user_id,
                origin=origin,
                actor_role=actor_role,
            )

        raise RuntimeError(
            "No se puede renovar con Mercado Pago porque el proveedor informó el estado "
            f"'{remote_status or 'desconocido'}'."
        )

