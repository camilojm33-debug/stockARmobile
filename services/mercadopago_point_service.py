"""Cliente aislado para Mercado Pago Point Orders API (modo PDV).

No reutiliza ni modifica Checkout Pro, preferencias QR, suscripciones ni webhooks
existentes. El access token debe ser obtenido por MercadoPagoOAuthService para
la empresa propietaria de la operación.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

import requests


class MercadoPagoPointError(RuntimeError):
    """Error controlado de la API Point; nunca incluye credenciales."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str | None = None,
        uncertain: bool = False,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.uncertain = bool(uncertain)


class MercadoPagoPointService:
    API_BASE = "https://api.mercadopago.com"
    REQUEST_TIMEOUT_SECONDS = 20
    MIN_EXPIRATION_SECONDS = 30
    MAX_EXPIRATION_SECONDS = 3 * 60 * 60
    EXTERNAL_REFERENCE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
    # Mercado Pago devuelve IDs con doble separador para algunos modelos y un solo separador para otros (por ejemplo PAX_A910_SMARTPOS...).
    TERMINAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{2,191}$")
    ORDER_ID_RE = re.compile(r"^ORD[A-Za-z0-9]{26}$")
    def __init__(self, *, session: requests.Session | None = None):
        self.session = session or requests.Session()

    @staticmethod
    def _access_token(access_token: str) -> str:
        token = str(access_token or "").strip()
        if not token:
            raise ValueError("Se requiere una autorización Mercado Pago de la empresa.")
        return token

    @staticmethod
    def _amount(value: Decimal | str | int | float) -> str:
        try:
            amount = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError("El importe del cobro Point no es válido.") from None
        if not amount.is_finite() or amount <= 0:
            raise ValueError("El importe del cobro Point debe ser mayor que cero.")
        return format(amount, ".2f")

    @classmethod
    def _external_reference(cls, value: str) -> str:
        reference = str(value or "").strip()
        if not cls.EXTERNAL_REFERENCE_RE.fullmatch(reference):
            raise ValueError("La referencia Point debe tener hasta 64 caracteres alfanuméricos, guion o guion bajo.")
        return reference

    @classmethod
    def _expiration(cls, value: int) -> str:
        try:
            seconds = int(value)
        except (TypeError, ValueError):
            raise ValueError("La expiración de la orden Point no es válida.") from None
        if not cls.MIN_EXPIRATION_SECONDS <= seconds <= cls.MAX_EXPIRATION_SECONDS:
            raise ValueError("La orden Point debe vencer entre 30 segundos y 3 horas.")
        if seconds % 3600 == 0:
            return f"PT{seconds // 3600}H"
        if seconds % 60 == 0:
            return f"PT{seconds // 60}M"
        return f"PT{seconds}S"

    def _request(
        self,
        method: str,
        path: str,
        *,
        access_token: str,
        payload: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        token = self._access_token(access_token)
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if idempotency_key:
            key = str(idempotency_key).strip()
            if not key or len(key) > 128:
                raise ValueError("La clave de idempotencia Point debe tener entre 1 y 128 caracteres.")
            headers["X-Idempotency-Key"] = key
        try:
            response = self.session.request(
                method.upper(),
                f"{self.API_BASE}{path}",
                headers=headers,
                json=payload,
                params=params,
                timeout=self.REQUEST_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            raise MercadoPagoPointError(
                "Mercado Pago Point no respondió. El resultado de la operación puede ser incierto; "
                "consultá la orden antes de intentar crear otra.",
                uncertain=True,
            ) from exc
        try:
            body = response.json() if response.content else {}
        except ValueError:
            body = {}
        if response.status_code < 200 or response.status_code >= 300:
            cause = body.get("message") or body.get("error") or "respuesta no válida"
            raw_error_code = body.get("error")
            if isinstance(raw_error_code, dict):
                raw_error_code = raw_error_code.get("code") or raw_error_code.get("type")
            if not raw_error_code:
                raw_error_code = body.get("code")
            safe_error_code = re.sub(r"[^A-Za-z0-9_.-]", "", str(raw_error_code or ""))[:80] or None
            raise MercadoPagoPointError(
                f"Mercado Pago Point rechazó la operación (HTTP {response.status_code}): {str(cause)[:240]}",
                status_code=int(response.status_code),
                error_code=safe_error_code,
                uncertain=int(response.status_code) >= 500,
            )
        if not isinstance(body, dict):
            raise MercadoPagoPointError("Mercado Pago Point devolvió una respuesta inválida.")
        return body

    def list_terminals(
        self,
        *,
        access_token: str,
        limit: int = 50,
        offset: int = 0,
        store_id: str | None = None,
        pos_id: str | None = None,
    ) -> dict[str, Any]:
        limit = max(1, min(int(limit), 50))
        offset = max(0, int(offset))
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if store_id:
            params["store_id"] = str(store_id).strip()
        if pos_id:
            params["pos_id"] = str(pos_id).strip()
        return self._request("GET", "/terminals/v1/list", access_token=access_token, params=params)

    def list_all_terminals(
        self,
        *,
        access_token: str,
        store_id: str | None = None,
        pos_id: str | None = None,
        max_pages: int = 20,
    ) -> dict[str, Any]:
        terminals: list[dict[str, Any]] = []
        offset = 0
        total = None
        for _ in range(max(1, min(int(max_pages), 100))):
            page = self.list_terminals(
                access_token=access_token,
                limit=50,
                offset=offset,
                store_id=store_id,
                pos_id=pos_id,
            )
            data = page.get("data") if isinstance(page.get("data"), dict) else {}
            rows = data.get("terminals") if isinstance(data.get("terminals"), list) else []
            terminals.extend(row for row in rows if isinstance(row, dict))
            paging = page.get("paging") if isinstance(page.get("paging"), dict) else {}
            total = int(paging.get("total") or len(terminals))
            if not rows or len(terminals) >= total:
                break
            offset += len(rows)
        return {
            "data": {"terminals": terminals},
            "paging": {"total": total if total is not None else len(terminals), "offset": 0, "limit": 50},
        }

    def set_terminal_operating_mode(
        self,
        *,
        access_token: str,
        terminal_id: str,
        operating_mode: str = "PDV",
    ) -> dict[str, Any]:
        """Cambia el modo de una terminal Point previamente asociada a tienda y caja."""
        terminal = str(terminal_id or "").strip()
        if not self.TERMINAL_ID_RE.fullmatch(terminal):
            raise ValueError("La terminal Point debe tener un identificador válido.")
        mode = str(operating_mode or "").strip().upper()
        if mode not in {"PDV", "SELF_SERVICE"}:
            raise ValueError("El modo Point debe ser PDV o SELF_SERVICE.")
        return self._request(
            "PATCH",
            "/terminals/v1/setup",
            access_token=access_token,
            payload={"terminals": [{"id": terminal, "operating_mode": mode}]},
        )

    def create_order(
        self,
        *,
        access_token: str,
        terminal_id: str,
        amount: Decimal | str | int | float,
        external_reference: str,
        description: str,
        idempotency_key: str,
        expiration_seconds: int = 900,
        ticket_number: str | None = None,
        print_on_terminal: str = "no_ticket",
    ) -> dict[str, Any]:
        terminal = str(terminal_id or "").strip()
        if not self.TERMINAL_ID_RE.fullmatch(terminal):
            raise ValueError("La terminal Point debe tener un identificador válido.")
        reference = self._external_reference(external_reference)
        description = str(description or "").strip()[:150]
        if not description:
            raise ValueError("La descripción del cobro Point es obligatoria.")
        if print_on_terminal not in {"no_ticket", "seller_ticket"}:
            raise ValueError("La configuración de impresión Point no es válida.")
        point_config: dict[str, Any] = {
            "terminal_id": terminal,
            "print_on_terminal": print_on_terminal,
        }
        if ticket_number:
            point_config["ticket_number"] = str(ticket_number).strip()[:32]
        payload = {
            "type": "point",
            "external_reference": reference,
            "expiration_time": self._expiration(expiration_seconds),
            "transactions": {"payments": [{"amount": self._amount(amount)}]},
            "config": {"point": point_config},
            "description": description,
        }
        return self._request(
            "POST",
            "/v1/orders",
            access_token=access_token,
            payload=payload,
            idempotency_key=idempotency_key,
        )

    def get_order(self, *, access_token: str, order_id: str) -> dict[str, Any]:
        normalized = str(order_id or "").strip()
        if not self.ORDER_ID_RE.fullmatch(normalized):
            raise ValueError("El identificador de la orden Point no es válido.")
        return self._request("GET", f"/v1/orders/{normalized}", access_token=access_token)

    def cancel_order(
        self,
        *,
        access_token: str,
        order_id: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        normalized = str(order_id or "").strip()
        if not self.ORDER_ID_RE.fullmatch(normalized):
            raise ValueError("El identificador de la orden Point no es válido.")
        return self._request(
            "POST",
            f"/v1/orders/{normalized}/cancel",
            access_token=access_token,
            idempotency_key=idempotency_key,
        )


    @staticmethod
    def validate_webhook_signature(
        *,
        secret: str,
        request_id: str,
        x_signature: str,
        data_id: str,
        max_age_seconds: float = 300,
        now: float | None = None,
    ) -> bool:
        secret = str(secret or "").strip()
        request_id = str(request_id or "").strip()
        data_id = str(data_id or "").strip()
        signature = str(x_signature or "").strip()
        if not secret or not request_id or not data_id or not signature:
            return False
        parts = {}
        for part in signature.split(","):
            if "=" in part:
                key, value = part.split("=", 1)
                parts[key.strip()] = value.strip()
        timestamp = parts.get("ts")
        supplied_digest = parts.get("v1")
        if not timestamp or not supplied_digest:
            return False
        try:
            timestamp_seconds = float(timestamp)
            if timestamp_seconds > 10_000_000_000:
                timestamp_seconds /= 1000.0
            max_age = max(30.0, float(max_age_seconds))
        except (TypeError, ValueError):
            return False
        current_time = time.time() if now is None else float(now)
        if abs(current_time - timestamp_seconds) > max_age:
            return False
        manifest = f"id:{data_id};request-id:{request_id};ts:{timestamp};"
        expected = hmac.new(secret.encode("utf-8"), manifest.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, supplied_digest)

    def refund_order(
        self,
        *,
        access_token: str,
        order_id: str,
        idempotency_key: str,
        transaction_id: str | None = None,
        amount: Decimal | str | int | float | None = None,
    ) -> dict[str, Any]:
        normalized = str(order_id or "").strip()
        if not self.ORDER_ID_RE.fullmatch(normalized):
            raise ValueError("El identificador de la orden Point no es válido.")
        payload = None
        if amount is not None:
            payment_id = str(transaction_id or "").strip()
            if not payment_id:
                raise ValueError("El reembolso parcial requiere el ID de la transacción de pago.")
            payload = {
                "transactions": [
                    {
                        "id": payment_id,
                        "amount": self._amount(amount),
                    }
                ]
            }
        return self._request(
            "POST",
            f"/v1/orders/{normalized}/refund",
            access_token=access_token,
            payload=payload,
            idempotency_key=idempotency_key,
        )
