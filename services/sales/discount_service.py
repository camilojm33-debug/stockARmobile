"""Discount helper facade for sales domain."""

from decimal import Decimal, InvalidOperation

from stockarmobile.permissions import can_apply_manual_discounts


class DiscountService:
    @staticmethod
    def line_discount_override(discount_overrides, product_id):
        if not discount_overrides:
            return None
        override_value = discount_overrides.get(str(product_id))
        if override_value is None:
            override_value = discount_overrides.get(int(product_id))
        return override_value

    @staticmethod
    def can_apply_manual_discounts(user):
        return can_apply_manual_discounts(user)

    @staticmethod
    def prefer_promotion_discount(current_discount, promotion_discount):
        current = Decimal(str(current_discount or 0))
        promoted = Decimal(str(promotion_discount or 0))
        return (promoted, True) if promoted > current else (current, False)

    @staticmethod
    def sanitize_line_discounts(discount_overrides, *, user, preserve=None):
        """Return only trusted manual line-discount input, if the user is authorized."""
        if preserve is not None:
            return preserve
        if not can_apply_manual_discounts(user):
            return {}
        if not isinstance(discount_overrides, dict):
            raise ValueError("El descuento por línea enviado no es válido.")

        sanitized = {}
        for product_id, raw_value in discount_overrides.items():
            try:
                normalized_id = int(product_id)
                value = Decimal(str(raw_value))
            except (InvalidOperation, TypeError, ValueError):
                raise ValueError("El descuento por línea enviado no es válido.")
            if normalized_id <= 0 or not value.is_finite() or value < Decimal("0"):
                raise ValueError("El descuento por línea no puede ser negativo ni inválido.")
            sanitized[str(normalized_id)] = value
        return sanitized

    @staticmethod
    def sanitize_manual_adjustments(data, *, user, preserve=False):
        """Ignore browser-supplied manual adjustments when the user lacks permission."""
        if preserve:
            return dict(data)
        if can_apply_manual_discounts(user):
            return dict(data)
        sanitized = dict(data)
        for key in (
            "discount",
            "general_discount",
            "descuento_general",
            "discount_type",
            "discount_value",
            "discount_reason",
            "discount_applied_amount",
            "line_discounts",
            "line_discount_overrides",
        ):
            sanitized.pop(key, None)
        return sanitized
