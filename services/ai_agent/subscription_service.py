"""Central service for Super Admin management of per-company AI agent subscriptions.

Persists state inside Company.preferences_json["ai_agent"] (reusing the existing
plan_code field from services.ai_agent.config_service) instead of a new table,
per the minimal-footprint design agreed for this feature.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Any

from services.ai_agent.config_service import get_ai_preferences, update_ai_preferences
from services.ai_agent.usage_service import AI_PLAN_BY_CODE, usage_snapshot
from stockarmobile.helpers.dates import utcnow_naive


class AISubscriptionError(ValueError):
    pass


VALID_STATUSES = {"TRIAL", "ACTIVA", "PENDIENTE", "VENCIDA", "SUSPENDIDA", "CANCELADA"}
VALID_ORIGINS = {"MANUAL", "MERCADO_PAGO"}
MP_TERMINAL_STATUSES = {"cancelled", "canceled", "expired"}

# Only billing/access fields are snapshotted when a new AI recurring checkout
# replaces an existing manual trial or a previously ended plan. QR and standard
# StockArMobile subscriptions remain independent.
AI_CHECKOUT_SNAPSHOT_KEYS = (
    "plan_code",
    "contracted_plan_amount_ars",
    "contracted_plan_currency",
    "status",
    "origin",
    "starts_at",
    "ends_at",
    "granted_by_user_id",
    "trial_reason",
    "manual_reason",
    "mercadopago_preapproval_id",
    "mercadopago_payer_email",
    "mercadopago_external_reference",
    "mercadopago_status",
    "mercadopago_creation_pending",
    "mercadopago_access_preserved_until",
    "mercadopago_access_preserved_reason",
    "mercadopago_previous_preapproval_id",
    "mercadopago_previous_status",
    "mercadopago_previous_external_reference",
    "mercadopago_next_payment_date",
    "last_payment_id",
    "last_payment_status",
    "last_payment_at",
    "last_payment_amount",
    "last_payment_currency",
    "checkout_method",
    "auto_renew",
)


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


class AISubscriptionService:
    """Central service for the lifecycle of a company's AI subscription."""

    @staticmethod
    def _ai_prefs(company) -> dict[str, Any]:
        return get_ai_preferences(company)["ai_agent"]

    @staticmethod
    def _mp_service():
        from services.mercadopago_service import MercadoPagoService
        return MercadoPagoService()

    @staticmethod
    def _origin(ai: dict[str, Any]) -> str:
        return str(ai.get("origin") or "").strip().upper()

    @staticmethod
    def _preapproval_id(ai: dict[str, Any]) -> str:
        return str(ai.get("mercadopago_preapproval_id") or "").strip()

    @classmethod
    def _require_manual(cls, company, operation: str) -> None:
        ai = cls._ai_prefs(company)
        if cls._origin(ai) == "MERCADO_PAGO":
            raise AISubscriptionError(
                f"La suscripción IA de Mercado Pago no admite {operation} manualmente. "
                "Debe gestionarse desde su preapproval de Mercado Pago."
            )

    @classmethod
    def _get_mp_preapproval(cls, company) -> dict[str, Any]:
        ai = cls._ai_prefs(company)
        preapproval_id = cls._preapproval_id(ai)
        if cls._origin(ai) != "MERCADO_PAGO" or not preapproval_id:
            raise AISubscriptionError("La suscripción IA no tiene un preapproval de Mercado Pago operativo.")
        try:
            remote = cls._mp_service().get_preapproval(preapproval_id)
        except Exception as exc:
            raise AISubscriptionError("No se pudo consultar el estado de la suscripción IA en Mercado Pago.") from exc
        if not isinstance(remote, dict) or not str(remote.get("id") or "").strip():
            raise AISubscriptionError("Mercado Pago devolvió una suscripción IA inválida.")
        if str(remote.get("id")).strip() != preapproval_id:
            raise AISubscriptionError("La suscripción IA de Mercado Pago no coincide con la registrada en la empresa.")
        return remote

    @classmethod
    def get_status(cls, company) -> dict[str, Any]:
        """Returns the current, freshly-expired-if-needed subscription snapshot for a company."""
        cls.expire_if_needed(company)
        ai = cls._ai_prefs(company)
        plan_code = str(ai.get("plan_code") or "").strip().lower()
        plan = AI_PLAN_BY_CODE.get(plan_code)
        snapshot = usage_snapshot(company.id)
        return {
            "plan_code": plan_code or None,
            "plan_name": plan["name"] if plan else None,
            "plan_limit": plan["limit"] if plan else None,
            "agents": list(plan["agents"]) if plan else [],
            "invoice_processing": bool(plan.get("invoice_processing")) if plan else False,
            "status": str(ai.get("status") or "").strip().upper() or None,
            "checkout_method": str(ai.get("checkout_method") or "").strip().lower() or None,
            "starts_at": ai.get("starts_at"),
            "ends_at": ai.get("ends_at"),
            "origin": str(ai.get("origin") or "").strip().upper() or None,
            "granted_by_user_id": ai.get("granted_by_user_id"),
            "trial_reason": ai.get("trial_reason"),
            "mercadopago_preapproval_id": ai.get("mercadopago_preapproval_id"),
            "mercadopago_status": ai.get("mercadopago_status"),
            "mercadopago_external_reference": ai.get("mercadopago_external_reference"),
            "mercadopago_create_attempt_reference": ai.get("mercadopago_create_attempt_reference"),
            "mercadopago_create_attempt_plan_code": ai.get("mercadopago_create_attempt_plan_code"),
            "last_payment_id": ai.get("last_payment_id"),
            "last_payment_status": ai.get("last_payment_status"),
            "last_payment_at": ai.get("last_payment_at"),
            "last_payment_amount": ai.get("last_payment_amount"),
            "last_payment_currency": ai.get("last_payment_currency"),
            "usage": snapshot,
        }

    @classmethod
    def expire_if_needed(cls, company) -> bool:
        """Lazily flips only locally-managed TRIAL/ACTIVA subscriptions to VENCIDA."""
        ai = cls._ai_prefs(company)
        status = str(ai.get("status") or "").strip().upper()
        ends_at = _parse_dt(ai.get("ends_at"))
        if cls._origin(ai) == "MERCADO_PAGO":
            return False
        if status in {"TRIAL", "ACTIVA"} and ends_at is not None and ends_at < utcnow_naive():
            cls._apply(
                company,
                admin_user_id=ai.get("granted_by_user_id"),
                action="ai_subscription_expire",
                new_fields={"status": "VENCIDA"},
                reason="Vencimiento automático.",
            )
            return True
        return False

    @classmethod
    def _apply(
        cls,
        company,
        *,
        admin_user_id,
        action: str,
        new_fields: dict[str, Any],
        reason: str | None = None,
    ) -> dict[str, Any]:
        from app import AuditLog, db

        before = dict(cls._ai_prefs(company))
        update_ai_preferences(company, ai_updates={**new_fields, "updated_at": utcnow_naive().isoformat()})
        after = dict(cls._ai_prefs(company))
        db.session.add(
            AuditLog(
                user_id=admin_user_id,
                company_id=company.id,
                action=action,
                entity="company_ai_subscription",
                entity_id=company.id,
                detail=(
                    f"plan: {before.get('plan_code')!r} -> {after.get('plan_code')!r}; "
                    f"status: {before.get('status')!r} -> {after.get('status')!r}; "
                    f"origin: {before.get('origin')!r} -> {after.get('origin')!r}"
                    + (f"; motivo: {reason}" if reason else "")
                ),
            )
        )
        db.session.commit()
        return cls.get_status(company)

    @classmethod
    def assign_plan(cls, company, *, plan_code: str, admin_user_id, origin: str = "MANUAL") -> dict[str, Any]:
        code = str(plan_code or "").strip().lower()
        if code not in AI_PLAN_BY_CODE:
            raise AISubscriptionError("Plan IA inválido.")
        origin_norm = str(origin or "MANUAL").strip().upper()
        if origin_norm not in VALID_ORIGINS:
            raise AISubscriptionError("Origen inválido.")

        ai = cls._ai_prefs(company)
        current_origin = cls._origin(ai)
        current_status = str(ai.get("status") or "").strip().upper()
        current_plan_code = str(ai.get("plan_code") or "").strip().lower()
        preapproval_id = cls._preapproval_id(ai)

        if current_origin == "MERCADO_PAGO":
            remote_status = str(ai.get("mercadopago_status") or "").strip().lower()
            if preapproval_id:
                remote = cls._get_mp_preapproval(company)
                remote_status = str(remote.get("status") or "").strip().lower()
            elif remote_status not in MP_TERMINAL_STATUSES or current_status not in {"CANCELADA", "VENCIDA"}:
                raise AISubscriptionError(
                    "La suscripción IA figura administrada por Mercado Pago pero no tiene un preapproval verificable."
                )

            if remote_status in MP_TERMINAL_STATUSES:
                # Only a remotely verified terminal contract may be converted to
                # manual management. This works even while paid-through access is
                # still locally marked ACTIVA, and never strands the UI on a dead MP link.
                now = utcnow_naive()
                manual_ends_at = now + timedelta(days=30)
                previous_ends_at = _parse_dt(ai.get("ends_at"))
                if previous_ends_at is not None and previous_ends_at > manual_ends_at:
                    manual_ends_at = previous_ends_at
                archive_fields = {
                    "mercadopago_previous_preapproval_id": preapproval_id or ai.get("mercadopago_previous_preapproval_id"),
                    "mercadopago_previous_status": remote_status,
                    "mercadopago_previous_external_reference": ai.get("mercadopago_external_reference"),
                    "mercadopago_preapproval_id": None,
                    "mercadopago_status": None,
                    "mercadopago_external_reference": None,
                    "mercadopago_payer_email": None,
                    "mercadopago_creation_pending": False,
                    "checkout_method": None,
                    "contracted_plan_amount_ars": None,
                    "contracted_plan_currency": None,
                    "auto_renew": False,
                    "mercadopago_access_preserved_until": None,
                    "mercadopago_access_preserved_reason": None,
                    "plan_code": code,
                    "status": "ACTIVA",
                    "origin": "MANUAL",
                    "starts_at": now.isoformat(),
                    "ends_at": manual_ends_at.isoformat(),
                    "granted_by_user_id": admin_user_id,
                    "trial_reason": None,
                    "manual_reason": "Activación manual por Super Admin luego de terminar la suscripción Mercado Pago.",
                }
                return cls._apply(
                    company,
                    admin_user_id=admin_user_id,
                    action="ai_subscription_manual_takeover",
                    new_fields=archive_fields,
                    reason="Conversión segura de una suscripción IA MP terminal a gestión manual.",
                )

            if current_status in {"CANCELADA", "VENCIDA"}:
                raise AISubscriptionError(
                    "El estado local está cancelado o vencido, pero Mercado Pago todavía informa una autorización operativa. "
                    "Cancelá primero la renovación remota antes de tomar el control manual."
                )

            if current_status in {"ACTIVA", "PENDIENTE", "SUSPENDIDA", "TRIAL"}:
                if current_plan_code == code:
                    return cls.get_status(company)
                amount = cls.plan_amount_ars(code)
                payload = {
                    "reason": f"StockArMobile IA - Plan {AI_PLAN_BY_CODE[code]['name']}",
                    "auto_recurring": {
                        "frequency": 1,
                        "frequency_type": "months",
                        "transaction_amount": amount,
                        "currency_id": "ARS",
                    },
                }
                try:
                    updated = cls._mp_service().update_preapproval(preapproval_id, payload)
                except Exception as exc:
                    raise AISubscriptionError("No se pudo actualizar el monto de la suscripción IA en Mercado Pago.") from exc

                updated_id = str(updated.get("id") or "").strip()
                if updated_id != preapproval_id:
                    raise AISubscriptionError("Mercado Pago devolvió un preapproval IA diferente al registrado.")
                new_remote_status = str(updated.get("status") or remote_status).strip().lower()
                if new_remote_status in MP_TERMINAL_STATUSES:
                    raise AISubscriptionError("Mercado Pago dejó de tener una suscripción IA operativa al cambiar el plan.")

                return cls._apply(
                    company,
                    admin_user_id=admin_user_id,
                    action="ai_subscription_plan_changed",
                    new_fields={
                        "plan_code": code,
                        "status": current_status if current_status in VALID_STATUSES else "ACTIVA",
                        "origin": "MERCADO_PAGO",
                        "mercadopago_status": new_remote_status or "authorized",
                        "contracted_plan_amount_ars": amount,
                        "contracted_plan_currency": "ARS",
                    },
                    reason=f"Cambio de plan IA a {code}; preapproval={preapproval_id}",
                )

        # Una operación manual nunca debe convertir una suscripción MP viva en manual.
        if current_origin == "MERCADO_PAGO":
            raise AISubscriptionError("No se puede convertir una suscripción IA de Mercado Pago en manual desde esta acción.")

        current_origin = "MANUAL"
        new_status = current_status if current_status in VALID_STATUSES else "ACTIVA"
        return cls._apply(
            company,
            admin_user_id=admin_user_id,
            action="ai_subscription_assign_plan",
            new_fields={"plan_code": code, "status": new_status, "origin": current_origin},
        )

    @classmethod
    def activate(cls, company, *, admin_user_id) -> dict[str, Any]:
        ai = cls._ai_prefs(company)
        status = str(ai.get("status") or "").strip().upper()
        if status == "ACTIVA":
            return cls.get_status(company)

        if cls._origin(ai) == "MERCADO_PAGO":
            remote = cls._get_mp_preapproval(company)
            remote_status = str(remote.get("status") or "").strip().lower()
            if remote_status == "authorized":
                return cls._apply(
                    company,
                    admin_user_id=admin_user_id,
                    action="ai_subscription_activate_sync",
                    new_fields={"status": "ACTIVA", "origin": "MERCADO_PAGO", "mercadopago_status": remote_status},
                    reason="Activación confirmada por Mercado Pago.",
                )
            if remote_status == "paused":
                try:
                    updated = cls._mp_service().update_preapproval(cls._preapproval_id(ai), {"status": "authorized"})
                except Exception as exc:
                    raise AISubscriptionError("No se pudo reactivar la suscripción IA en Mercado Pago.") from exc
                if str(updated.get("status") or "").strip().lower() != "authorized":
                    raise AISubscriptionError("Mercado Pago no confirmó la reactivación de la suscripción IA.")
                return cls._apply(
                    company,
                    admin_user_id=admin_user_id,
                    action="ai_subscription_reactivate_sync",
                    new_fields={"status": "ACTIVA", "origin": "MERCADO_PAGO", "mercadopago_status": "authorized"},
                    reason="Reactivación confirmada por Mercado Pago.",
                )
            if remote_status in MP_TERMINAL_STATUSES:
                raise AISubscriptionError("La suscripción IA de Mercado Pago está terminada. Debe iniciarse un nuevo checkout.")
            raise AISubscriptionError("Mercado Pago todavía no autorizó la suscripción IA. No se puede activar manualmente.")

        return cls._apply(company, admin_user_id=admin_user_id, action="ai_subscription_activate", new_fields={"status": "ACTIVA", "origin": "MANUAL"})

    @classmethod
    def suspend(cls, company, *, admin_user_id, reason: str | None = None) -> dict[str, Any]:
        ai = cls._ai_prefs(company)
        if cls._origin(ai) == "MERCADO_PAGO":
            remote = cls._get_mp_preapproval(company)
            remote_status = str(remote.get("status") or "").strip().lower()
            if remote_status in MP_TERMINAL_STATUSES:
                raise AISubscriptionError("No se puede suspender una suscripción IA de Mercado Pago que ya terminó.")
            if remote_status != "paused":
                try:
                    updated = cls._mp_service().update_preapproval(cls._preapproval_id(ai), {"status": "paused"})
                except Exception as exc:
                    raise AISubscriptionError("No se pudo pausar la suscripción IA en Mercado Pago.") from exc
                if str(updated.get("status") or "").strip().lower() != "paused":
                    raise AISubscriptionError("Mercado Pago no confirmó la suspensión de la suscripción IA.")
            return cls._apply(
                company,
                admin_user_id=admin_user_id,
                action="ai_subscription_suspend_sync",
                new_fields={"status": "SUSPENDIDA", "origin": "MERCADO_PAGO", "mercadopago_status": "paused"},
                reason=reason,
            )

        if str(ai.get("status") or "").strip().upper() == "SUSPENDIDA":
            return cls.get_status(company)
        return cls._apply(company, admin_user_id=admin_user_id, action="ai_subscription_suspend", new_fields={"status": "SUSPENDIDA", "origin": "MANUAL"}, reason=reason)

    @classmethod
    def reactivate(cls, company, *, admin_user_id) -> dict[str, Any]:
        ai = cls._ai_prefs(company)
        if cls._origin(ai) == "MERCADO_PAGO":
            remote = cls._get_mp_preapproval(company)
            remote_status = str(remote.get("status") or "").strip().lower()
            if remote_status == "authorized":
                return cls._apply(
                    company,
                    admin_user_id=admin_user_id,
                    action="ai_subscription_reactivate_sync",
                    new_fields={"status": "ACTIVA", "origin": "MERCADO_PAGO", "mercadopago_status": "authorized"},
                )
            if remote_status != "paused":
                raise AISubscriptionError("Solo se puede reactivar una suscripción IA de Mercado Pago que esté pausada.")
            try:
                updated = cls._mp_service().update_preapproval(cls._preapproval_id(ai), {"status": "authorized"})
            except Exception as exc:
                raise AISubscriptionError("No se pudo reactivar la suscripción IA en Mercado Pago.") from exc
            if str(updated.get("status") or "").strip().lower() != "authorized":
                raise AISubscriptionError("Mercado Pago no confirmó la reactivación de la suscripción IA.")
            return cls._apply(
                company,
                admin_user_id=admin_user_id,
                action="ai_subscription_reactivate_sync",
                new_fields={"status": "ACTIVA", "origin": "MERCADO_PAGO", "mercadopago_status": "authorized"},
            )

        if str(ai.get("status") or "").strip().upper() == "ACTIVA":
            return cls.get_status(company)
        return cls._apply(company, admin_user_id=admin_user_id, action="ai_subscription_reactivate", new_fields={"status": "ACTIVA", "origin": "MANUAL"})

    @classmethod
    def cancel(cls, company, *, admin_user_id, reason: str | None = None) -> dict[str, Any]:
        ai = cls._ai_prefs(company)
        status = str(ai.get("status") or "").strip().upper()
        if status == "CANCELADA":
            return cls.get_status(company)

        if cls._origin(ai) == "MERCADO_PAGO":
            remote = cls._get_mp_preapproval(company)
            remote_status = str(remote.get("status") or "").strip().lower()
            if remote_status not in MP_TERMINAL_STATUSES:
                try:
                    updated = cls._mp_service().cancel_preapproval(cls._preapproval_id(ai))
                except Exception as exc:
                    raise AISubscriptionError("No se pudo cancelar la suscripción IA en Mercado Pago.") from exc
                if str(updated.get("status") or "").strip().lower() not in MP_TERMINAL_STATUSES:
                    raise AISubscriptionError("Mercado Pago no confirmó la cancelación de la suscripción IA.")
            paid_until = _parse_dt(ai.get("ends_at"))
            preserve_paid_access = paid_until is not None and paid_until > utcnow_naive()
            fields = {
                "status": "ACTIVA" if preserve_paid_access else "CANCELADA",
                "origin": "MERCADO_PAGO",
                "mercadopago_status": "cancelled",
            }
            if preserve_paid_access:
                fields["mercadopago_access_preserved_until"] = paid_until.isoformat()
                fields["mercadopago_access_preserved_reason"] = "renewal_cancelled"
            return cls._apply(
                company,
                admin_user_id=admin_user_id,
                action="ai_subscription_cancel_sync",
                new_fields=fields,
                reason=reason,
            )

        return cls._apply(company, admin_user_id=admin_user_id, action="ai_subscription_cancel", new_fields={"status": "CANCELADA", "origin": "MANUAL"}, reason=reason)

    @classmethod
    def cancel_pending_checkout(cls, company, *, admin_user_id, reason: str | None = None) -> dict[str, Any]:
        """Cancel a pending IA monthly checkout and restore the exact prior IA access state."""
        ai = cls._ai_prefs(company)
        preapproval_id = cls._preapproval_id(ai)
        if (
            str(ai.get("status") or "").strip().upper() != "PENDIENTE"
            or cls._origin(ai) != "MERCADO_PAGO"
            or str(ai.get("checkout_method") or "").strip().lower() != "automatic"
            or not preapproval_id
        ):
            raise AISubscriptionError("No hay una autorización mensual IA pendiente para cancelar.")

        remote = cls._get_mp_preapproval(company)
        remote_id = str(remote.get("id") or "").strip()
        stored_reference = str(ai.get("mercadopago_external_reference") or "").strip()
        remote_reference = str(remote.get("external_reference") or "").strip() or stored_reference
        parts = dict(
            segment.split(":", 1)
            for segment in remote_reference.split("|")
            if ":" in segment
        )
        if (
            remote_id != preapproval_id
            or not remote_reference
            or (stored_reference and remote_reference != stored_reference)
            or parts.get("ai_subscription") != "true"
            or str(parts.get("company_id") or "") != str(company.id)
            or str(parts.get("plan_code") or "").strip().lower()
            != str(ai.get("plan_code") or "").strip().lower()
        ):
            raise AISubscriptionError(
                "No se pudo verificar que la autorización de Mercado Pago pertenezca a este checkout IA. "
                "No se modificó el plan ni el acceso."
            )

        remote_status = str(remote.get("status") or "").strip().lower()
        if remote_status == "authorized":
            # The customer may have authorized in the other tab moments before
            # pressing Cancel. Reconcile first, then use the regular cancellation
            # policy so any newly paid period remains available until its boundary.
            remote["external_reference"] = remote_reference
            cls.sync_from_mercadopago(preapproval=remote)
            return cls.cancel(
                company,
                admin_user_id=admin_user_id,
                reason=reason or "El checkout IA ya estaba autorizado al solicitar la cancelación.",
            )

        terminal_statuses = {"cancelled", "canceled", "expired", "rejected"}
        if remote_status in {"pending", "in_process", "paused"}:
            try:
                updated = cls._mp_service().cancel_preapproval(preapproval_id)
            except Exception as exc:
                raise AISubscriptionError(
                    "No se pudo cancelar la autorización IA en Mercado Pago. El plan anterior permanece sin cambios."
                ) from exc
            updated_id = str(updated.get("id") or "").strip()
            updated_status = str(updated.get("status") or "").strip().lower()
            if updated_id != preapproval_id or updated_status not in terminal_statuses:
                raise AISubscriptionError(
                    "Mercado Pago no confirmó la cancelación de esta autorización IA. "
                    "El plan anterior permanece sin cambios."
                )
            remote_status = updated_status
        elif remote_status not in terminal_statuses:
            raise AISubscriptionError(
                f"Mercado Pago devolvió un estado no compatible con la cancelación del checkout IA: "
                f"{remote_status or 'desconocido'}. No se modificó el acceso."
            )

        snapshot = ai.get("checkout_previous_ai_subscription")
        fields: dict[str, Any] = {
            "checkout_previous_ai_subscription": None,
            "mercadopago_create_attempt_reference": None,
            "mercadopago_create_attempt_plan_code": None,
            "mercadopago_cancelled_preapproval_id": preapproval_id,
            "mercadopago_cancelled_external_reference": remote_reference,
            "mercadopago_cancelled_status": remote_status,
            "mercadopago_cancelled_at": utcnow_naive().isoformat(),
            "mercadopago_cancelled_by_user_id": admin_user_id,
        }
        if isinstance(snapshot, dict):
            for key in AI_CHECKOUT_SNAPSHOT_KEYS:
                fields[key] = snapshot.get(key)
        else:
            # Legacy recovery for checkouts created before the state snapshot
            # existed. Preserve a still-live trial/paid-through period where the
            # remaining preference fields provide evidence; otherwise close it.
            previous_end = _parse_dt(ai.get("ends_at"))
            has_remaining_access = previous_end is not None and previous_end > utcnow_naive()
            has_trial_context = bool(ai.get("trial_reason") or ai.get("granted_by_user_id"))
            if has_remaining_access:
                fields.update({
                    "status": "TRIAL" if has_trial_context else "ACTIVA",
                    "origin": "MANUAL",
                    "mercadopago_preapproval_id": None,
                    "mercadopago_payer_email": None,
                    "mercadopago_external_reference": None,
                    "mercadopago_status": None,
                    "mercadopago_creation_pending": False,
                    "checkout_method": None,
                    "auto_renew": False,
                    "mercadopago_access_preserved_until": previous_end.isoformat(),
                    "mercadopago_access_preserved_reason": "previous_access_restored_after_checkout_cancel",
                })
            else:
                fields.update({
                    "status": "CANCELADA",
                    "origin": "MANUAL",
                    "mercadopago_preapproval_id": None,
                    "mercadopago_payer_email": None,
                    "mercadopago_external_reference": None,
                    "mercadopago_status": None,
                    "mercadopago_creation_pending": False,
                    "checkout_method": None,
                    "auto_renew": False,
                    "mercadopago_access_preserved_until": None,
                    "mercadopago_access_preserved_reason": None,
                })

        return cls._apply(
            company,
            admin_user_id=admin_user_id,
            action="ai_subscription_pending_checkout_cancelled",
            new_fields=fields,
            reason=reason or f"Checkout mensual IA cancelado; preapproval={preapproval_id}; estado remoto={remote_status}.",
        )

    @classmethod
    def end_access_now(cls, company, *, admin_user_id, reason: str | None = None) -> dict[str, Any]:
        """Immediately remove AI access, distinct from cancelling future renewals."""
        ai = cls._ai_prefs(company)
        origin = cls._origin(ai)
        preapproval_id = cls._preapproval_id(ai)
        fields: dict[str, Any] = {
            "status": "CANCELADA",
            "origin": "MANUAL",
            "ends_at": utcnow_naive().isoformat(),
            "manual_reason": (reason or "Acceso IA finalizado inmediatamente por Super Admin.").strip()[:300],
            "checkout_method": None,
            "auto_renew": False,
            "mercadopago_access_preserved_until": None,
            "mercadopago_access_preserved_reason": None,
        }

        if origin == "MERCADO_PAGO":
            if not preapproval_id:
                raise AISubscriptionError(
                    "La suscripción IA figura administrada por Mercado Pago, pero no tiene un preapproval verificable. "
                    "No se retiró el acceso ni se modificó el estado."
                )
            remote = cls._get_mp_preapproval(company)
            remote_status = str(remote.get("status") or "").strip().lower()
            if remote_status not in MP_TERMINAL_STATUSES:
                try:
                    updated = cls._mp_service().cancel_preapproval(preapproval_id)
                except Exception as exc:
                    raise AISubscriptionError(
                        "No se pudo cancelar la renovación en Mercado Pago. El acceso IA permanece sin cambios."
                    ) from exc
                updated_id = str(updated.get("id") or preapproval_id).strip()
                updated_status = str(updated.get("status") or "").strip().lower()
                if updated_id != preapproval_id or updated_status not in MP_TERMINAL_STATUSES:
                    raise AISubscriptionError(
                        "Mercado Pago no confirmó la cancelación de la autorización correcta. El acceso IA permanece sin cambios."
                    )
                remote_status = updated_status

            fields.update({
                "mercadopago_previous_preapproval_id": preapproval_id,
                "mercadopago_previous_status": remote_status,
                "mercadopago_previous_external_reference": ai.get("mercadopago_external_reference"),
                "mercadopago_preapproval_id": None,
                "mercadopago_status": None,
                "mercadopago_external_reference": None,
                "mercadopago_payer_email": None,
                "mercadopago_creation_pending": False,
            })

        return cls._apply(
            company,
            admin_user_id=admin_user_id,
            action="ai_subscription_access_ended",
            new_fields=fields,
            reason=reason,
        )

    @classmethod
    def grant_trial(cls, company, *, plan_code: str, days: int, admin_user_id, reason: str | None = None) -> dict[str, Any]:
        ai = cls._ai_prefs(company)
        takeover_fields: dict[str, Any] = {}
        if cls._origin(ai) == "MERCADO_PAGO":
            preapproval_id = cls._preapproval_id(ai)
            if not preapproval_id:
                raise AISubscriptionError(
                    "La suscripción IA sigue marcada como Mercado Pago pero no tiene un preapproval verificable. "
                    "No se puede convertir a trial manual con seguridad."
                )
            remote = cls._get_mp_preapproval(company)
            remote_status = str(remote.get("status") or "").strip().lower()
            if remote_status not in MP_TERMINAL_STATUSES:
                raise AISubscriptionError(
                    "La suscripción IA de Mercado Pago todavía está operativa. Cancelá primero la renovación "
                    "y volvé a otorgar el trial cuando Mercado Pago confirme la baja."
                )
            # A terminal Mercado Pago preapproval cannot charge again. Archive it
            # and detach it before granting a manual trial, otherwise the UI and
            # billing guards would continue treating the trial as Mercado Pago-owned.
            takeover_fields = {
                "mercadopago_previous_preapproval_id": preapproval_id,
                "mercadopago_previous_status": remote_status,
                "mercadopago_previous_external_reference": ai.get("mercadopago_external_reference"),
                "mercadopago_preapproval_id": None,
                "mercadopago_status": None,
                "mercadopago_external_reference": None,
                "mercadopago_payer_email": None,
                "mercadopago_creation_pending": False,
                "checkout_method": None,
                "auto_renew": False,
                "mercadopago_access_preserved_until": None,
                "mercadopago_access_preserved_reason": None,
            }

        code = str(plan_code or "").strip().lower()
        if code not in AI_PLAN_BY_CODE:
            raise AISubscriptionError("Plan IA inválido.")
        days_int = max(1, min(int(days or 0), 365))
        now = utcnow_naive()
        trial_ends_at = now + timedelta(days=days_int)
        previous_ends_at = _parse_dt(ai.get("ends_at"))
        # Giving a trial after cancelling an MP renewal must never shorten an
        # already-paid access period. The requested trial length is a minimum.
        if takeover_fields and previous_ends_at is not None and previous_ends_at > trial_ends_at:
            trial_ends_at = previous_ends_at
        return cls._apply(
            company,
            admin_user_id=admin_user_id,
            action="ai_subscription_grant_trial",
            new_fields={
                **takeover_fields,
                "plan_code": code,
                "status": "TRIAL",
                "origin": "MANUAL",
                "starts_at": now.isoformat(),
                "ends_at": trial_ends_at.isoformat(),
                "granted_by_user_id": admin_user_id,
                "trial_reason": (reason or "").strip()[:300] or None,
            },
            reason=reason,
        )

    @classmethod
    def renew(cls, company, *, admin_user_id, days: int = 30) -> dict[str, Any]:
        cls._require_manual(company, "renovar")
        days_int = max(1, min(int(days or 30), 365))
        now = utcnow_naive()
        current_ends_at = _parse_dt(cls._ai_prefs(company).get("ends_at"))
        base = current_ends_at if current_ends_at and current_ends_at > now else now
        return cls._apply(
            company,
            admin_user_id=admin_user_id,
            action="ai_subscription_renew",
            new_fields={"status": "ACTIVA", "origin": "MANUAL", "ends_at": (base + timedelta(days=days_int)).isoformat()},
        )

    @classmethod
    def set_expiry(cls, company, *, ends_at: str, admin_user_id) -> dict[str, Any]:
        cls._require_manual(company, "cambiar vencimiento")
        parsed = _parse_dt(ends_at)
        if parsed is None:
            raise AISubscriptionError("Fecha de vencimiento inválida.")
        return cls._apply(company, admin_user_id=admin_user_id, action="ai_subscription_set_expiry", new_fields={"ends_at": parsed.isoformat(), "origin": "MANUAL"})

    @staticmethod
    def plan_amount_ars(plan_code: str) -> float:
        """Return the numeric official AI price; never parse a presentation string or trust the browser."""
        from math import isfinite

        plan = AI_PLAN_BY_CODE.get(str(plan_code or "").strip().lower())
        if plan is None:
            raise AISubscriptionError("Plan IA inválido.")
        raw_amount = plan.get("price_ars")
        if raw_amount is None:
            # Compatibility fallback for older/custom test catalogs.
            digits = "".join(ch for ch in str(plan.get("price") or "").split("/")[0] if ch.isdigit())
            raw_amount = digits or None
        try:
            amount = float(raw_amount)
        except (TypeError, ValueError, OverflowError):
            raise AISubscriptionError("El plan IA no tiene un precio válido configurado.") from None
        if not isfinite(amount) or amount <= 0:
            raise AISubscriptionError("El plan IA no tiene un precio válido configurado.")
        return amount

    @classmethod
    def activate_paid_qr(
        cls,
        company,
        *,
        plan_code: str,
        payment_id: str,
        amount: float,
        currency: str,
        paid_at: datetime | None = None,
        expected_amount: float | None = None,
    ) -> dict[str, Any]:
        """Activates/extends one manually paid AI month after webhook validation.

        Manual QR payments never create or replace a live Mercado Pago preapproval.
        """
        from math import isfinite

        code = str(plan_code or "").strip().lower()
        if code not in AI_PLAN_BY_CODE:
            raise AISubscriptionError("Plan IA inválido para activar el pago QR.")
        expected_amount = cls.plan_amount_ars(code) if expected_amount is None else float(expected_amount)
        try:
            incoming_amount = float(amount)
        except (TypeError, ValueError):
            raise AISubscriptionError("El importe del pago QR IA no es válido.")
        if (
            not isfinite(expected_amount)
            or expected_amount <= 0
            or not isfinite(incoming_amount)
            or abs(incoming_amount - expected_amount) > 0.01
        ):
            raise AISubscriptionError("El importe del pago QR no coincide con el importe registrado para ese checkout IA.")
        normalized_currency = str(currency or "").strip().upper()
        if normalized_currency != "ARS":
            raise AISubscriptionError("El pago QR del plan IA debe estar expresado en ARS.")

        ai = cls._ai_prefs(company)
        current_status = str(ai.get("status") or "").strip().upper()
        current_origin = cls._origin(ai)
        current_code = str(ai.get("plan_code") or "").strip().lower()
        current_preapproval_id = cls._preapproval_id(ai)
        current_mp_status = str(ai.get("mercadopago_status") or "").strip().lower()

        if current_origin == "MERCADO_PAGO" and current_preapproval_id:
            if current_status not in {"CANCELADA", "VENCIDA"} and current_mp_status not in MP_TERMINAL_STATUSES:
                raise AISubscriptionError(
                    "La empresa ya tiene una suscripción IA administrada por Mercado Pago. "
                    "Cancelala allí antes de activar un plan por QR."
                )

        now = utcnow_naive()
        current_ends_at = _parse_dt(ai.get("ends_at"))
        if current_status in {"ACTIVA", "TRIAL"} and current_origin != "MERCADO_PAGO":
            if current_code != code:
                raise AISubscriptionError(
                    "Ya hay otro plan IA activo. Finalizá ese plan antes de contratar uno diferente."
                )
            base = current_ends_at if current_ends_at and current_ends_at > now else now
            starts_at = ai.get("starts_at") or now.isoformat()
        else:
            base = now
            starts_at = now.isoformat()

        archive_fields = {}
        if current_origin == "MERCADO_PAGO" and current_preapproval_id:
            archive_fields = {
                "mercadopago_previous_preapproval_id": current_preapproval_id,
                "mercadopago_previous_status": ai.get("mercadopago_status"),
                "mercadopago_previous_external_reference": ai.get("mercadopago_external_reference"),
            }

        payment_timestamp = paid_at.isoformat() if isinstance(paid_at, datetime) else now.isoformat()
        new_fields = {
            **archive_fields,
            "plan_code": code,
            "status": "ACTIVA",
            "origin": "MANUAL",
            "starts_at": starts_at,
            "ends_at": (base + timedelta(days=30)).isoformat(),
            "checkout_method": "qr",
            "mercadopago_preapproval_id": None,
            "mercadopago_status": None,
            "mercadopago_external_reference": None,
            "mercadopago_payer_email": None,
            "last_payment_id": str(payment_id or "").strip() or None,
            "last_payment_status": "approved",
            "last_payment_amount": incoming_amount,
            "last_payment_currency": normalized_currency,
            "last_payment_at": payment_timestamp,
            "granted_by_user_id": None,
            "trial_reason": None,
        }
        return cls._apply(
            company,
            admin_user_id=None,
            action="ai_subscription_qr_payment_activated",
            new_fields=new_fields,
            reason=f"Pago QR manual aprobado; payment_id={str(payment_id or '').strip()}",
        )

    @classmethod
    def select_pending_checkout_method(cls, company, *, payment_method: str) -> dict[str, Any]:
        method = str(payment_method or "").strip().lower()
        if method not in {"qr", "automatic"}:
            raise AISubscriptionError("Método de checkout IA inválido.")
        ai = cls._ai_prefs(company)
        if (
            str(ai.get("status") or "").strip().upper() != "PENDIENTE"
            or cls._origin(ai) != "MERCADO_PAGO"
            or not cls._preapproval_id(ai)
        ):
            raise AISubscriptionError("No hay un checkout IA pendiente para elegir modalidad.")
        current_method = str(ai.get("checkout_method") or "").strip().lower()
        if current_method and current_method != method:
            raise AISubscriptionError(
                "Ya elegiste otra modalidad para este checkout IA. Completá o cancelá el intento antes de cambiarla."
            )
        if current_method == method:
            return cls.get_status(company)
        return cls._apply(
            company,
            admin_user_id=None,
            action="ai_subscription_checkout_method_selected",
            new_fields={"checkout_method": method},
        )

    @classmethod
    def link_mercadopago_pending(
        cls,
        company,
        *,
        plan_code: str,
        preapproval_id: str,
        payer_email: str,
        external_reference: str | None = None,
        checkout_method: str = "automatic",
        contracted_amount_ars: float | None = None,
        contracted_currency: str = "ARS",
    ) -> dict[str, Any]:
        """Registra el preapproval recién creado ANTES de redirigir a Mercado Pago. Queda en PENDIENTE hasta que el webhook confirme."""
        code = str(plan_code or "").strip().lower()
        if code not in AI_PLAN_BY_CODE:
            raise AISubscriptionError("Plan IA inválido.")
        if not preapproval_id:
            raise AISubscriptionError("Mercado Pago no devolvió un identificador de suscripción válido.")
        method = str(checkout_method or "").strip().lower()
        if method not in {"qr", "automatic"}:
            raise AISubscriptionError("Método de checkout IA inválido.")
        try:
            contracted_amount = float(
                contracted_amount_ars if contracted_amount_ars is not None else cls.plan_amount_ars(code)
            )
        except (TypeError, ValueError, OverflowError):
            raise AISubscriptionError("El importe contratado del plan IA no es válido.") from None
        if not isfinite(contracted_amount) or contracted_amount <= 0:
            raise AISubscriptionError("El importe contratado del plan IA no es válido.")
        currency = str(contracted_currency or "ARS").strip().upper()
        if currency != "ARS":
            raise AISubscriptionError("La moneda contratada del plan IA no es válida.")
        return cls._apply(company, admin_user_id=None, action="ai_subscription_mercadopago_checkout_created", new_fields={
            "plan_code": code,
            "status": "PENDIENTE",
            "origin": "MERCADO_PAGO",
            "mercadopago_preapproval_id": str(preapproval_id).strip(),
            "mercadopago_payer_email": str(payer_email or "").strip().lower(),
            "mercadopago_external_reference": str(external_reference or "").strip() or None,
            "mercadopago_create_attempt_reference": None,
            "mercadopago_create_attempt_plan_code": None,
            "mercadopago_status": "pending",
            "checkout_method": method,
            "contracted_plan_amount_ars": contracted_amount,
            "contracted_plan_currency": currency,
        })

    @classmethod
    def company_for_mercadopago_reference(cls, *, preapproval_id: str, external_reference: str):
        from app import Company

        parts = dict(segment.split(":", 1) for segment in str(external_reference or "").split("|") if ":" in segment)
        if parts.get("ai_subscription") != "true":
            return None
        try:
            company_id = int(parts.get("company_id") or 0)
        except (TypeError, ValueError):
            return None
        if not company_id:
            return None
        company = Company.query.get(company_id)
        if company is None:
            return None
        stored_id = str(cls._ai_prefs(company).get("mercadopago_preapproval_id") or "").strip()
        return company if preapproval_id and stored_id == str(preapproval_id).strip() else None

    @classmethod
    def record_mercadopago_payment(cls, company, *, payment_id: str, payment_status: str, amount: float | None, currency: str | None, paid_at: datetime | None, preapproval_id: str, external_reference: str) -> dict[str, Any]:
        """Persist payment state and idempotently credit the paid AI access period.

        A committed payment must be sufficient to repair access after a timeout
        before the follow-up preapproval synchronization. Re-delivering the same
        payment must never add another 30 days.
        """
        current = cls._ai_prefs(company)
        normalized_id = str(payment_id or "").strip()
        normalized_status = str(payment_status or "").strip().lower()
        same_payment = bool(normalized_id and normalized_id == str(current.get("last_payment_id") or "").strip())
        parsed_paid_at = _parse_dt(paid_at.isoformat()) if isinstance(paid_at, datetime) else None
        if parsed_paid_at is None and same_payment:
            parsed_paid_at = _parse_dt(current.get("last_payment_at"))
        paid_timestamp = parsed_paid_at or utcnow_naive()
        previous_paid_at = _parse_dt(current.get("last_payment_at"))
        incoming_is_latest = (
            same_payment
            or previous_paid_at is None
            or paid_timestamp >= previous_paid_at
        )

        fields: dict[str, Any] = {
            "mercadopago_preapproval_id": str(preapproval_id or "").strip() or None,
            "mercadopago_external_reference": str(external_reference or "").strip() or None,
            "origin": "MERCADO_PAGO",
        }
        if incoming_is_latest:
            fields.update({
                "last_payment_id": normalized_id or None,
                "last_payment_status": normalized_status or None,
                "last_payment_amount": float(amount or 0) if amount is not None else None,
                "last_payment_currency": str(currency or "ARS").strip().upper() or "ARS",
                "last_payment_at": paid_timestamp.isoformat(),
            })

        if normalized_status == "approved" and normalized_id:
            try:
                credited_ids = current.get("mercadopago_paid_payment_ids") or []
                if not isinstance(credited_ids, list):
                    credited_ids = []
                credited_ids = [str(value) for value in credited_ids if str(value).strip()]
            except Exception:
                credited_ids = []
            if normalized_id not in credited_ids:
                provider_end = _parse_dt(current.get("mercadopago_next_payment_date"))
                current_end = provider_end or _parse_dt(current.get("ends_at"))
                paid_period_end = paid_timestamp + timedelta(days=30)
                # If the preapproval webhook already supplied the provider's
                # current billing boundary, use it exactly: adding a local
                # 30-day duration can shift a monthly subscription by a day.
                if provider_end is not None:
                    fields["ends_at"] = provider_end.isoformat()
                elif current_end is None or current_end < paid_period_end:
                    fields["ends_at"] = paid_period_end.isoformat()
                credited_ids = (credited_ids + [normalized_id])[-100:]
                fields["mercadopago_paid_payment_ids"] = credited_ids
            if incoming_is_latest:
                fields["status"] = "ACTIVA"
                fields["last_payment_access_applied_payment_id"] = normalized_id

        elif normalized_status in {"refunded", "charged_back"} and same_payment and incoming_is_latest:
            # A reversal of the latest payment must not keep granting paid AI
            # access. A later verified approved payment can reactivate it.
            fields["status"] = "SUSPENDIDA" if normalized_status == "charged_back" else "VENCIDA"
            fields["mercadopago_reversal_payment_id"] = normalized_id
            fields["mercadopago_reversal_status"] = normalized_status

        if not fields:
            return cls.get_status(company)
        return cls._apply(
            company,
            admin_user_id=None,
            action="ai_subscription_payment_recorded",
            new_fields=fields,
            reason=f"payment_status={normalized_status}; payment_id={normalized_id or 'n/a'}",
        )

    @classmethod
    def sync_from_mercadopago(cls, *, preapproval: dict, verified_payment_id: str | None = None):
        """Procesa un preapproval de Mercado Pago proveniente del webhook. Devuelve la Company afectada o None
        si el preapproval no corresponde a una suscripción IA (o no puede verificarse de forma segura)."""
        from app import Company

        external_reference = str((preapproval or {}).get("external_reference") or "")
        parts = dict(segment.split(":", 1) for segment in external_reference.split("|") if ":" in segment)
        if parts.get("ai_subscription") != "true":
            return None
        try:
            company_id = int(parts.get("company_id") or 0)
        except (TypeError, ValueError):
            return None
        if not company_id:
            return None
        company = Company.query.get(company_id)
        if company is None:
            return None

        preapproval_id = str((preapproval or {}).get("id") or "").strip()
        stored_id = str(cls._ai_prefs(company).get("mercadopago_preapproval_id") or "").strip()
        if not preapproval_id or not stored_id or stored_id != preapproval_id:
            return None

        mp_status = str((preapproval or {}).get("status") or "").strip().lower()
        status_map = {
            "authorized": "ACTIVA",
            "pending": "PENDIENTE",
            "paused": "SUSPENDIDA",
            "cancelled": "CANCELADA",
            "canceled": "CANCELADA",
            "expired": "VENCIDA",
            "rejected": "CANCELADA",
        }
        new_status = status_map.get(mp_status)
        if new_status is None:
            return company

        current_ai = cls._ai_prefs(company)
        current_local_status = str(current_ai.get("status") or "").strip().upper()
        current_checkout_method = str(current_ai.get("checkout_method") or "").strip().lower()
        pending_snapshot = current_ai.get("checkout_previous_ai_subscription")
        if (
            current_local_status == "PENDIENTE"
            and current_checkout_method == "automatic"
            and mp_status in {"cancelled", "canceled", "expired", "rejected"}
            and isinstance(pending_snapshot, dict)
        ):
            # A never-authorized monthly checkout must not inherit the previous
            # trial's ends_at and be mistaken for a cancelled paid subscription.
            # Restore the exact previous AI state after verifying this preapproval
            # ID and tenant reference above; the standard plan is not touched.
            restored_fields = {
                key: pending_snapshot.get(key)
                for key in AI_CHECKOUT_SNAPSHOT_KEYS
            }
            restored_fields.update({
                "checkout_previous_ai_subscription": None,
                "mercadopago_create_attempt_reference": None,
                "mercadopago_create_attempt_plan_code": None,
                "mercadopago_cancelled_preapproval_id": preapproval_id,
                "mercadopago_cancelled_external_reference": external_reference,
                "mercadopago_cancelled_status": mp_status,
                "mercadopago_cancelled_at": utcnow_naive().isoformat(),
                "mercadopago_cancelled_by_user_id": None,
            })
            cls._apply(
                company,
                admin_user_id=None,
                action="ai_subscription_pending_checkout_ended",
                new_fields=restored_fields,
                reason=f"Mercado Pago terminó la autorización IA antes de ser aprobada ({mp_status}).",
            )
            return company

        paid_until = _parse_dt(current_ai.get("ends_at"))
        now = utcnow_naive()
        has_paid_access = bool(
            mp_status in {"paused", "cancelled", "canceled", "expired"}
            and paid_until is not None
            and paid_until > now
        )
        # Stopping future AI renewals at Mercado Pago must not revoke a period
        # the customer already paid for. Keep local access ACTIVE until ends_at;
        # the AI access projection will naturally return VENCIDA once that date
        # passes. The remote contract status remains stored independently.
        if has_paid_access:
            new_status = "ACTIVA"

        new_fields: dict[str, Any] = {
            "status": new_status,
            "origin": "MERCADO_PAGO",
            "mercadopago_status": mp_status,
        }
        auto_recurring = (preapproval or {}).get("auto_recurring")
        if isinstance(auto_recurring, dict):
            try:
                provider_amount = float(auto_recurring.get("transaction_amount"))
            except (TypeError, ValueError, OverflowError):
                provider_amount = 0.0
            provider_currency = str(auto_recurring.get("currency_id") or "ARS").strip().upper()
            if isfinite(provider_amount) and provider_amount > 0 and provider_currency == "ARS":
                new_fields["contracted_plan_amount_ars"] = provider_amount
                new_fields["contracted_plan_currency"] = provider_currency
        if mp_status == "authorized":
            new_fields["checkout_previous_ai_subscription"] = None
        has_verified_paid_payment = bool(
            current_ai.get("last_payment_id")
            and str(current_ai.get("last_payment_status") or "").strip().lower() == "approved"
        )
        # A payment notification may be the only event that repairs a timeout.
        # Its matching verified payment lets this sync apply the provider's
        # authoritative next boundary. A separate/stale preapproval notification
        # must not overwrite a period already credited for the latest payment.
        verified_payment_matches = bool(
            verified_payment_id
            and str(verified_payment_id).strip()
            == str(current_ai.get("last_payment_id") or "").strip()
            and str(current_ai.get("last_payment_status") or "").strip().lower() == "approved"
        )
        if new_status == "ACTIVA" and mp_status == "authorized" and (
            not has_verified_paid_payment or verified_payment_matches
        ):
            next_payment = (preapproval or {}).get("next_payment_date")
            parsed_next_payment = _parse_dt(next_payment)
            if parsed_next_payment is not None:
                new_fields["ends_at"] = parsed_next_payment.isoformat()
                new_fields["mercadopago_next_payment_date"] = parsed_next_payment.isoformat()
        if (
            str(current_ai.get("last_payment_status") or "").strip().lower() in {"refunded", "charged_back"}
            and str(current_ai.get("last_payment_id") or "").strip()
            and mp_status == "authorized"
        ):
            # Contract authorization alone cannot reinstate access after the
            # most recent recorded payment was reversed.
            new_fields["status"] = "SUSPENDIDA" if str(current_ai.get("last_payment_status")).lower() == "charged_back" else "VENCIDA"
        if has_paid_access:
            new_fields["mercadopago_access_preserved_until"] = paid_until.isoformat()
            new_fields["mercadopago_access_preserved_reason"] = "recurring_contract_ended"
        cls._apply(company, admin_user_id=None, action="ai_subscription_mercadopago_sync", new_fields=new_fields, reason=f"mercadopago_status={mp_status}")
        return company
