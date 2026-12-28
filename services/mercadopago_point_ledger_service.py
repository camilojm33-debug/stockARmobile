"""Ledger local idempotente para órdenes Mercado Pago Point.

Reutiliza Payment como registro durable para evitar agregar una migración
innecesaria. Los pagos Point se distinguen por provider=mercadopago_point;
payment_id es un identificador local estable y reference guarda el order_id remoto.
"""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from typing import Any

from sqlalchemy.exc import IntegrityError


class MercadoPagoPointLedgerError(RuntimeError):
    pass


class MercadoPagoPointLedgerService:
    PROVIDER = "mercadopago_point"

    @staticmethod
    def _canonical_json(value: Any) -> str:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)

    @classmethod
    def _identity(cls, *, company_id: int, user_id: int, idempotency_key: str) -> tuple[str, str, str]:
        raw_key = str(idempotency_key or "").strip()
        if not raw_key or len(raw_key) > 128:
            raise ValueError("La clave de idempotencia del cobro Point no es válida.")
        digest = hashlib.sha256(f"{int(company_id)}:{int(user_id)}:{raw_key}".encode("utf-8")).hexdigest()
        return f"point_req_{digest}", f"point_{digest[:48]}", hashlib.sha256(raw_key.encode("utf-8")).hexdigest()

    @classmethod
    def lookup(cls, *, company_id: int, user_id: int, idempotency_key: str):
        from app import Payment

        local_payment_id, _external_reference, _key_hash = cls._identity(
            company_id=company_id,
            user_id=user_id,
            idempotency_key=idempotency_key,
        )
        return Payment.query.filter_by(
            payment_id=local_payment_id,
            company_id=int(company_id),
            user_id=int(user_id),
            provider=cls.PROVIDER,
        ).first()

    @classmethod
    def reserve(
        cls,
        *,
        company_id: int,
        user_id: int,
        amount: Decimal | str | int | float,
        terminal_id: str,
        idempotency_key: str,
        branch_id: int | None = None,
        cash_session_id: int | None = None,
        sale_snapshot: dict | None = None,
    ):
        from app import Payment, db

        local_payment_id, external_reference, key_hash = cls._identity(
            company_id=company_id,
            user_id=user_id,
            idempotency_key=idempotency_key,
        )
        normalized_amount = Decimal(str(amount)).quantize(Decimal("0.01"))
        if not normalized_amount.is_finite() or normalized_amount <= 0:
            raise ValueError("El importe del cobro Point debe ser mayor que cero.")
        terminal = str(terminal_id or "").strip()
        if not terminal or "__" not in terminal:
            raise ValueError("La terminal Point no es válida.")

        immutable = {
            "company_id": int(company_id),
            "user_id": int(user_id),
            "terminal_id": terminal,
            "amount": format(normalized_amount, ".2f"),
            "currency": "ARS",
            "branch_id": int(branch_id) if branch_id is not None else None,
            "cash_session_id": int(cash_session_id) if cash_session_id is not None else None,
            "sale_snapshot": sale_snapshot or {},
        }
        fingerprint = hashlib.sha256(cls._canonical_json(immutable).encode("utf-8")).hexdigest()
        payload = {
            "flow": "point_pdv",
            "state": "creating",
            "idempotency_key_hash": key_hash,
            "fingerprint": fingerprint,
            "immutable": immutable,
        }

        existing = Payment.query.filter_by(
            payment_id=local_payment_id,
            company_id=int(company_id),
            user_id=int(user_id),
            provider=cls.PROVIDER,
        ).with_for_update().first()
        if existing is not None:
            return cls._reuse_or_reject(existing, fingerprint)

        row = Payment(
            payment_id=local_payment_id,
            preference_id=None,
            external_reference=external_reference,
            company_id=int(company_id),
            user_id=int(user_id),
            amount=normalized_amount,
            currency="ARS",
            status="processing",
            payment_method="Mercado Pago Point",
            provider=cls.PROVIDER,
            reference=None,
            payload_json=cls._canonical_json(payload),
        )
        db.session.add(row)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            concurrent = Payment.query.filter_by(
                payment_id=local_payment_id,
                company_id=int(company_id),
                user_id=int(user_id),
                provider=cls.PROVIDER,
            ).first()
            if concurrent is None:
                raise
            return cls._reuse_or_reject(concurrent, fingerprint)
        return row, "reserved"

    @classmethod
    def _reuse_or_reject(cls, row, fingerprint: str):
        try:
            payload = json.loads(row.payload_json or "{}")
        except (TypeError, ValueError):
            payload = {}
        if payload.get("flow") != "point_pdv" or payload.get("fingerprint") != fingerprint:
            raise MercadoPagoPointLedgerError(
                "La clave de cobro Point ya fue utilizada con otros datos. No se creó otra orden."
            )
        if row.reference:
            return row, "existing_order"
        raise MercadoPagoPointLedgerError(
            "Ya existe un intento Point con resultado todavía no conciliado. "
            "No se enviará otra orden; primero hay que consultar Mercado Pago."
        )

    @classmethod
    def mark_order_created(cls, *, payment_id: str, company_id: int, order: dict):
        from app import Payment, db

        row = Payment.query.filter_by(
            payment_id=payment_id,
            company_id=int(company_id),
            provider=cls.PROVIDER,
        ).with_for_update().first()
        if row is None:
            raise MercadoPagoPointLedgerError("No existe el registro local del cobro Point.")
        order_id = str(order.get("id") or "").strip()
        if not order_id:
            raise MercadoPagoPointLedgerError("Mercado Pago no devolvió el identificador de la orden Point.")
        if row.reference and row.reference != order_id:
            raise MercadoPagoPointLedgerError("La orden remota no coincide con la orden ya asociada al cobro.")
        try:
            payload = json.loads(row.payload_json or "{}")
        except (TypeError, ValueError):
            payload = {}
        payload["state"] = "order_created"
        payload["provider_order"] = order
        row.reference = order_id
        if str(row.status or "").lower() not in {"approved", "refunded", "rejected", "cancelled", "expired", "action_required"}:
            row.status = "pending"
        row.payload_json = cls._canonical_json(payload)
        db.session.commit()
        return row

    @classmethod
    def mark_uncertain(cls, *, payment_id: str, company_id: int, reason: str):
        from app import Payment, db

        row = Payment.query.filter_by(
            payment_id=payment_id,
            company_id=int(company_id),
            provider=cls.PROVIDER,
        ).with_for_update().first()
        if row is None:
            return None
        try:
            payload = json.loads(row.payload_json or "{}")
        except (TypeError, ValueError):
            payload = {}
        current_status = str(row.status or "").lower()
        if current_status not in {"approved", "refunded", "rejected", "cancelled", "expired"}:
            row.status = "uncertain"
            payload["state"] = "uncertain"
        else:
            payload["state"] = current_status
        payload["last_error_type"] = str(reason or "provider_error")[:80]
        row.payload_json = cls._canonical_json(payload)
        db.session.commit()
        return row
