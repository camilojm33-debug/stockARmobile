"""Pricing service orchestrating totals and discounts."""

from flask import has_request_context
from flask_login import current_user

from stockarmobile.helpers.money import safe_decimal

from .discount_service import DiscountService
from .totals_service import TotalsService


class PricingService:
    @staticmethod
    def normalize_adjustments(data, *, user=None, preserve_manual_adjustments=False):
        if not preserve_manual_adjustments:
            actor = user
            if actor is None and has_request_context():
                actor = current_user
            if actor is not None:
                data = DiscountService.sanitize_manual_adjustments(data, user=actor)
        discount = data.get("discount") if isinstance(data.get("discount"), dict) else {}
        surcharge = data.get("surcharge_adjustment") if isinstance(data.get("surcharge_adjustment"), dict) else {}
        general_discount = safe_decimal(data.get("descuento_general") or data.get("general_discount"))
        if general_discount < 0:
            raise ValueError("El descuento general no puede ser negativo.")
        return {
            "general_discount": general_discount,
            "surcharge": safe_decimal(data.get("recargo") or data.get("surcharge")),
            "discount_type": data.get("discount_type") or discount.get("type"),
            "discount_value": data.get("discount_value") if data.get("discount_value") not in (None, "") else discount.get("value"),
            "discount_reason": data.get("discount_reason") or discount.get("reason"),
            # Browser-submitted applied amounts are ignored; trusted snapshots may
            # preserve the amount persisted by the server.
            "discount_applied_amount": (
                data.get("discount_applied_amount") if preserve_manual_adjustments else None
            ),
            "surcharge_type": data.get("surcharge_type") or surcharge.get("type"),
            "surcharge_value": data.get("surcharge_value") if data.get("surcharge_value") not in (None, "") else surcharge.get("value"),
            "surcharge_reason": data.get("surcharge_reason") or surcharge.get("reason"),
            "surcharge_applied_amount": (
                data.get("surcharge_applied_amount") if preserve_manual_adjustments else None
            ),
            "tax": safe_decimal(data.get("tax_amount") if data.get("tax_amount") not in (None, "") else data.get("tax")),
        }

    @classmethod
    def calculate(cls, lines, data, *, user=None, preserve_manual_adjustments=False):
        return TotalsService.calculate(
            lines,
            **cls.normalize_adjustments(
                data,
                user=user,
                preserve_manual_adjustments=preserve_manual_adjustments,
            ),
        )
