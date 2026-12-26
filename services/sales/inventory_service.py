"""Inventory calculations and stock consistency for sales."""

from stockarmobile.helpers.money import safe_decimal
from stockarmobile.helpers.numbers import safe_float

from .discount_service import DiscountService


class InventoryService:
    @staticmethod
    def calculate_lines(*, items, current_user, fetch_products_func, discount_overrides=None, branch_id=None):
        discount_overrides = DiscountService.sanitize_line_discounts(
            discount_overrides or {},
            user=current_user,
        )
        lines = []
        product_ids = sorted(int(prod_id) for prod_id in items.keys())
        products = fetch_products_func(product_ids)

        for prod_id, qty in items.items():
            product = products.get(int(prod_id))
            if not product:
                raise ValueError("Producto no encontrado.")
            if int(getattr(product, "company_id", 0) or 0) != int(getattr(current_user, "company_id", 0) or -1):
                raise ValueError("Producto fuera del contexto de empresa.")
            qty = safe_float(qty)
            if qty <= 0:
                raise ValueError("La cantidad debe ser mayor a cero.")
            available = float(product.stock or 0)
            if branch_id is not None:
                from stockarmobile.branch_inventory import available_stock
                # The checkout already holds the Product row lock. Refresh
                # BranchStock too so a row loaded earlier in this request cannot
                # make the stock check operate on an obsolete balance.
                available = available_stock(product, branch_id, refresh=True)
            if available < qty:
                raise ValueError(f"Stock insuficiente para {product.name}. Disponible: {available:g} {product.unit_measure or ''}.")

            quantity_dec = safe_decimal(qty)
            if branch_id is not None:
                from stockarmobile.branch_inventory import validate_stock_quantity
                quantity_dec = validate_stock_quantity(quantity_dec, label="La cantidad de venta")
                qty = float(quantity_dec)
            unit_price = safe_decimal(product.price)
            unit_discount = safe_decimal(product.discount)
            override_value = DiscountService.line_discount_override(discount_overrides, prod_id)
            if override_value is not None:
                unit_discount = safe_decimal(override_value)
                if unit_discount < 0:
                    raise ValueError("El descuento por línea no puede ser negativo.")
                if unit_discount * quantity_dec > unit_price * quantity_dec:
                    raise ValueError("El descuento por línea supera el importe disponible.")

            line_subtotal = unit_price * quantity_dec
            line_discount = min(unit_discount * quantity_dec, line_subtotal)
            lines.append({"product": product, "quantity": qty, "price": unit_price, "discount": line_discount})
        return lines

    @staticmethod
    def reverse_stock(*, sale_items, resolve_product_func, branch_id=None, source_id=None, user_id=None):
        # Stable product ordering avoids deadlocks when concurrent sale edits or
        # annulations restore overlapping multi-product carts.
        ordered_items = sorted(
            list(sale_items or []),
            key=lambda item: int(getattr(item, "product_id", 0) or 0),
        )
        for item in ordered_items:
            product = resolve_product_func(item)
            if product is None:
                raise ValueError(
                    "No se pudo resolver un producto de la venta en la empresa activa; no se restauró el stock."
                )
            if branch_id is not None:
                from stockarmobile.branch_inventory import adjust_branch_stock
                adjust_branch_stock(
                    product, branch_id, item.quantity or 0,
                    movement_type="sale_reversal", source_type="sale",
                    source_id=source_id, user_id=user_id, allow_legacy_precision=True,
                    allow_inactive=True,
                )
            else:
                # Legacy single-balance tenants do not pass through
                # branch_inventory.adjust_branch_stock. Lock and refresh the
                # Product row here so a concurrent sale cannot be overwritten
                # by a stale ORM object's absolute stock value.
                from app import Product
                if isinstance(product, Product):
                    locked_product = (
                        Product.query.filter_by(
                            id=int(item.product_id),
                            company_id=int(product.company_id),
                        )
                        .with_for_update()
                        .populate_existing()
                        .first()
                    )
                    if locked_product is None:
                        raise ValueError(
                            "No se pudo restaurar el stock: el producto ya no pertenece a la empresa activa."
                        )
                    product = locked_product
                product.stock = float(product.stock or 0) + float(item.quantity or 0)

    @staticmethod
    def apply_stock(*, lines, branch_id=None, source_type="sale", source_id=None, user_id=None,
                    allow_inactive=False):
        for line in lines:
            product = line["product"]
            quantity = line["quantity"]
            if branch_id is not None:
                from stockarmobile.branch_inventory import adjust_branch_stock
                adjust_branch_stock(product, branch_id, -quantity, movement_type="sale",
                                    source_type=source_type, source_id=source_id, user_id=user_id,
                                    allow_inactive=allow_inactive)
            else:
                product.stock = float(product.stock or 0) - float(quantity)

    @staticmethod
    def build_edit_lines(
        *,
        product_ids,
        quantities,
        prices,
        discounts,
        row_deletes,
        products_by_id,
        to_decimal,
        is_truthy,
        branch_id=None,
        allow_inactive=False,
    ):
        new_lines = []
        row_count = max(len(product_ids), len(quantities), len(prices), len(discounts), len(row_deletes))
        for index in range(row_count):
            if index < len(row_deletes) and is_truthy(row_deletes[index]):
                continue

            raw_product_id = product_ids[index] if index < len(product_ids) else ""
            raw_quantity = quantities[index] if index < len(quantities) else ""
            raw_price = prices[index] if index < len(prices) else ""
            raw_discount = discounts[index] if index < len(discounts) else ""
            if not (raw_product_id or raw_quantity or raw_price or raw_discount):
                continue
            if not raw_product_id:
                raise ValueError("Cada linea debe tener un producto seleccionado.")

            product = products_by_id.get(int(raw_product_id))
            if product is None:
                raise ValueError("Producto inválido para esta empresa.")

            quantity = to_decimal(raw_quantity)
            if quantity <= 0:
                raise ValueError("La cantidad debe ser mayor a cero.")
            if branch_id is not None:
                from stockarmobile.branch_inventory import validate_stock_quantity
                quantity = validate_stock_quantity(quantity, label="La cantidad de venta")
            price = to_decimal(raw_price)
            if price < 0:
                raise ValueError("El precio no puede ser negativo.")
            line_discount = to_decimal(raw_discount)
            if line_discount < 0:
                raise ValueError("El descuento no puede ser negativo.")

            gross = price * quantity
            if line_discount > gross:
                raise ValueError("El descuento por línea supera el importe disponible.")
            available = float(product.stock or 0)
            if branch_id is not None:
                from stockarmobile.branch_inventory import available_stock
                # A prior reversal may have changed this balance in the same
                # transaction; refresh still sees that uncommitted write after
                # autoflush and avoids stale identity-map values.
                available = available_stock(product, branch_id, allow_inactive=allow_inactive, refresh=True)
            if available < float(quantity):
                raise ValueError(f"Stock insuficiente para {product.name}. Disponible: {available:g} {product.unit_measure or ''}.")

            new_lines.append({"product": product, "quantity": quantity, "price": price, "discount": line_discount})
        return new_lines
