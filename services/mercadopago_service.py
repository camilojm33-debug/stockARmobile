"""Cliente de integracion Mercado Pago (Checkout + consultas)."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import socket
import time
import uuid
from urllib import request as urlrequest
from urllib.parse import quote, urlencode
from urllib.error import HTTPError, URLError
from typing import Any

from flask import current_app, has_app_context

from config.billing_config import load_billing_config


class MercadoPagoService:
    API_BASE = "https://api.mercadopago.com"
    REQUEST_TIMEOUT_SECONDS = 10

    def __init__(self):
        self.config = load_billing_config()

    def _logger(self):
        if has_app_context(): return current_app.logger
        return logging.getLogger(__name__)

    def _headers(self, *, include_idempotency: bool = False, idempotency_key: str | None = None, access_token: str | None = None) -> dict[str, str]:
        token = (access_token or self.config.access_token or "").strip()
        if not token: raise RuntimeError("MP_ACCESS_TOKEN no configurado")
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "StockArMobile/1.0",
        }
        if include_idempotency:
            headers["X-Idempotency-Key"] = (idempotency_key or str(uuid.uuid4())).strip()
        return headers

    def _request(self, method: str, path: str, *, payload: dict[str, Any] | None = None, access_token: str | None = None, idempotency_key: str | None = None) -> dict[str, Any]:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urlrequest.Request(
            url=f"{self.API_BASE}{path}",
            data=body,
            headers=self._headers(include_idempotency=method in {"POST", "PUT", "PATCH"}, idempotency_key=idempotency_key, access_token=access_token),
            method=method,
        )
        try:
            self._logger().info("Mercado Pago request: method=%s path=%s timeout=%ss", method, path, self.REQUEST_TIMEOUT_SECONDS)
            with urlrequest.urlopen(req, timeout=self.REQUEST_TIMEOUT_SECONDS) as response:  # nosec B310 - URL is built from the fixed HTTPS Mercado Pago API base.
                raw = response.read().decode("utf-8")
                status_code = response.getcode()
        except HTTPError as exc:
            raw_error = exc.read().decode("utf-8", errors="ignore") if hasattr(exc, "read") else str(exc)
            self._logger().error("Mercado Pago HTTP error: method=%s path=%s status=%s body=%s", method, path, exc.code, raw_error[:1500])
            raise RuntimeError(f"Mercado Pago rechazó la operación (HTTP {exc.code}). {raw_error[:700]}") from exc
        except (URLError, TimeoutError, socket.timeout) as exc:
            reason = getattr(exc, "reason", None) or str(exc)
            self._logger().exception("Mercado Pago connection error: method=%s path=%s reason=%s", method, path, reason)
            raise RuntimeError(
                f"Mercado Pago no respondió dentro de {self.REQUEST_TIMEOUT_SECONDS} segundos. Verificá MP_ACCESS_TOKEN, MP_MODE y la conectividad de Render."
            ) from exc
        except json.JSONDecodeError as exc:
            raise RuntimeError("Mercado Pago devolvió una respuesta inválida.") from exc
        self._logger().info(
            "Mercado Pago response: method=%s path=%s http_status=%s",
            method,
            path,
            status_code,
        )
        if status_code >= 400:
            raise RuntimeError(f"Mercado Pago respondió HTTP {status_code}: {raw[:700]}")
        return json.loads(raw) if raw else {}

    def create_checkout_preference(self, *, title: str, amount: float, currency: str, external_reference: str, company_id: int, plan_id: int, subscription_id: int | None, user_id: int) -> dict[str, Any]:
        payload = {"items": [{"id": str(plan_id), "title": title, "description": f"Suscripcion plan {title}", "quantity": 1, "currency_id": currency, "unit_price": float(amount)}], "external_reference": external_reference, "metadata": {"company_id": company_id, "plan_id": plan_id, "subscription_id": subscription_id, "user_id": user_id}, "back_urls": {"success": self.config.success_url, "pending": self.config.pending_url, "failure": self.config.failure_url}, "notification_url": self.config.notification_url, "statement_descriptor": self.config.statement_descriptor, "auto_return": "approved"}
        return self._request("POST", "/checkout/preferences", payload=payload, idempotency_key=f"checkout-preference:{external_reference}")

    def create_ai_subscription_qr_preference(
        self,
        *,
        title: str,
        amount: float,
        external_reference: str,
        company_id: int,
        plan_code: str,
        payment_record_id: int,
        user_id: int,
    ) -> dict[str, Any]:
        """Create a one-time checkout for an AI plan paid manually each month.

        This intentionally uses /checkout/preferences, not /preapproval: a QR
        checkout must never authorize automatic recurring charges.
        """
        if float(amount) <= 0:
            raise ValueError("El plan IA debe tener un precio mayor a cero.")
        code = str(plan_code or "").strip().lower()
        if not code or not str(external_reference or "").strip():
            raise ValueError("Faltan datos para generar el checkout QR del plan IA.")
        payload = {
            "items": [{
                "id": code,
                "title": str(title or f"StockArMobile IA - {code}")[:256],
                "description": "Plan IA StockArMobile por 30 días. Pago manual con QR; no renueva automáticamente.",
                "quantity": 1,
                "currency_id": "ARS",
                "unit_price": float(amount),
            }],
            "external_reference": external_reference,
            "metadata": {
                "flow": "ai_subscription_qr",
                "company_id": int(company_id),
                "plan_code": code,
                "payment_record_id": int(payment_record_id),
                "user_id": int(user_id),
                "recurring": False,
            },
            "back_urls": {
                "success": self.config.success_url,
                "pending": self.config.pending_url,
                "failure": self.config.failure_url,
            },
            "notification_url": self.config.notification_url,
            "statement_descriptor": self.config.statement_descriptor,
            "auto_return": "approved",
        }
        return self._request(
            "POST",
            "/checkout/preferences",
            payload=payload,
            idempotency_key=f"ai-qr-preference:{int(payment_record_id)}",
        )

    def create_branch_vendor_qr_preference(
        self,
        *,
        title: str,
        amount: float,
        external_reference: str,
        company_id: int,
        branch_id: int,
        license_id: int,
        payment_record_id: int,
        user_id: int,
    ) -> dict[str, Any]:
        """Create a one-time branch Vendedor IA checkout (30 days, no renewal)."""
        if float(amount) <= 0:
            raise ValueError("La licencia adicional debe tener un precio mayor a cero.")
        if not all((external_reference, company_id, branch_id, license_id, payment_record_id, user_id)):
            raise ValueError("Faltan datos para generar el checkout QR de la sucursal.")
        payload = {
            "items": [{
                "id": f"branch-vendor-{int(branch_id)}",
                "title": str(title or "StockArMobile Vendedor IA")[:256],
                "description": "Licencia Vendedor IA por sucursal durante 30 días. Pago manual con QR; no renueva automáticamente.",
                "quantity": 1,
                "currency_id": "ARS",
                "unit_price": float(amount),
            }],
            "external_reference": str(external_reference),
            "metadata": {
                "flow": "branch_vendor_qr",
                "branch_vendor_agent": "true",
                "company_id": int(company_id),
                "branch_id": int(branch_id),
                "license_id": int(license_id),
                "payment_record_id": int(payment_record_id),
                "user_id": int(user_id),
                "recurring": False,
            },
            "back_urls": {
                "success": self.config.success_url,
                "pending": self.config.pending_url,
                "failure": self.config.failure_url,
            },
            "notification_url": self.config.notification_url,
            "statement_descriptor": self.config.statement_descriptor,
            "auto_return": "approved",
        }
        return self._request(
            "POST",
            "/checkout/preferences",
            payload=payload,
            idempotency_key=f"branch-vendor-qr-preference:{int(payment_record_id)}",
        )

    def create_pos_checkout_preference(self, *, title: str, amount: float, currency: str, external_reference: str, company_id: int, user_id: int, metadata: dict[str, Any] | None = None, access_token: str | None = None) -> dict[str, Any]:
        payload = {"items": [{"id": external_reference, "title": title, "description": "Cobro QR Mercado Pago desde POS", "quantity": 1, "currency_id": currency, "unit_price": float(amount)}], "external_reference": external_reference, "metadata": {"flow": "pos_sale", "company_id": company_id, "user_id": user_id, **(metadata or {})}, "back_urls": {"success": self.config.success_url, "pending": self.config.pending_url, "failure": self.config.failure_url}, "notification_url": self.config.notification_url, "statement_descriptor": self.config.statement_descriptor, "auto_return": "approved"}
        return self._request("POST", "/checkout/preferences", payload=payload, access_token=access_token, idempotency_key=f"pos-checkout-preference:{external_reference}")

    def search_pos_checkout_preferences(self, *, external_reference: str, access_token: str) -> dict[str, Any]:
        params = urlencode({"external_reference": external_reference, "limit": 2, "offset": 0})
        return self._request("GET", f"/checkout/preferences/search?{params}", access_token=access_token)

    def get_pos_checkout_preference(self, *, preference_id: str, access_token: str) -> dict[str, Any]:
        return self._request("GET", f"/checkout/preferences/{quote(preference_id, safe='')}", access_token=access_token)

    def create_ai_order_checkout_preference(self, *, title: str, items: list[dict[str, Any]], amount: float, currency: str, external_reference: str, company_id: int, user_id: int, quote_id: int, conversation_id: int, return_url: str, access_token: str | None = None) -> dict[str, Any]:
        if amount <= 0 or not items:
            raise ValueError("El pedido debe contener productos y un importe mayor a cero.")
        safe_items = []
        computed_total = 0.0
        for item in items:
            quantity = float(item.get("quantity") or 0)
            unit_price = float(item.get("unit_price") or 0)
            if quantity <= 0 or unit_price < 0:
                raise ValueError("Línea de pedido inválida.")
            computed_total += quantity * unit_price
            safe_items.append({"id": str(item.get("id") or ""), "title": str(item.get("title") or "Producto")[:256], "description": str(item.get("description") or item.get("title") or "Producto")[:256], "quantity": int(quantity) if quantity.is_integer() else quantity, "currency_id": str(item.get("currency_id") or currency).upper(), "unit_price": unit_price})
        if abs(computed_total - float(amount)) > 0.01:
            raise ValueError(
                f"El total de las líneas ({computed_total:.2f}) no coincide con el importe del pedido ({float(amount):.2f})."
            )
        payload = {"items": safe_items, "external_reference": external_reference, "metadata": {"flow": "ai_order", "company_id": int(company_id), "user_id": int(user_id), "quote_id": int(quote_id), "conversation_id": int(conversation_id)}, "back_urls": {"success": return_url, "pending": return_url, "failure": return_url}, "notification_url": self.config.notification_url, "statement_descriptor": self.config.statement_descriptor, "auto_return": "approved"}
        return self._request("POST", "/checkout/preferences", payload=payload, access_token=access_token, idempotency_key=f"ai-order-preference:{external_reference}")

    @staticmethod
    def _extract_pos_results(payload: Any) -> list[dict[str, Any]]:
        if isinstance(payload, dict):
            results = payload.get("results"); return results if isinstance(results, list) else []
        return payload if isinstance(payload, list) else []

    def list_pos_points(self, *, access_token: str | None = None, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        payload = self._request("GET", f"/pos?limit={int(limit)}&offset={int(offset)}", access_token=access_token)
        points = []
        for row in self._extract_pos_results(payload):
            if not isinstance(row, dict): continue
            store = row.get("store") if isinstance(row.get("store"), dict) else {}
            points.append({"id": str(row.get("id") or "").strip(), "name": str(row.get("name") or row.get("title") or "POS").strip(), "external_id": str(row.get("external_id") or "").strip(), "store_id": str(row.get("store_id") or store.get("id") or "").strip(), "store_name": str(row.get("store_name") or store.get("name") or "").strip(), "status": str(row.get("status") or "").strip().lower()})
        return points

    def debug_fetch_pos_catalog(self, *, access_token: str | None = None) -> dict[str, Any]:
        path = "/pos?limit=50&offset=0"; req = urlrequest.Request(url=f"{self.API_BASE}{path}", headers=self._headers(access_token=access_token), method="GET"); status_code=None; raw=""
        try:
            with urlrequest.urlopen(req, timeout=self.REQUEST_TIMEOUT_SECONDS) as response:  # nosec B310 - req.url uses the fixed HTTPS Mercado Pago API base.
                status_code = response.getcode()
                raw = response.read().decode("utf-8")
        except HTTPError as exc:
            status_code = exc.code
            raw = exc.read().decode("utf-8", errors="ignore") if hasattr(exc, "read") else str(exc)
        try: payload=json.loads(raw) if raw else {}
        except json.JSONDecodeError: payload={"raw":raw[:1200]}
        return {"path":path,"status_code":status_code,"pos_count":len(self._extract_pos_results(payload)),"response":payload}

    def get_payment(self, payment_id: str, *, access_token: str | None = None) -> dict[str, Any]:
        return self._request("GET", f"/v1/payments/{payment_id}", access_token=access_token)
    def refund_payment(self, payment_id: str) -> dict[str, Any]:
        payment_id = str(payment_id or "").strip()
        if not payment_id.isdigit():
            raise ValueError("Mercado Pago requiere un payment_id numérico para solicitar el reembolso.")
        return self._request(
            "POST",
            f"/v1/payments/{payment_id}/refunds",
            payload=None,
            idempotency_key=f"superseded-plan-checkout-refund:{payment_id}",
        )
    def search_preapprovals(self, query: str) -> dict[str, Any]:
        """Search Mercado Pago subscriptions for an exact external-reference recovery."""
        params = urlencode({"q": str(query or "").strip()})
        return self._request("GET", f"/preapproval/search?{params}")

    def get_preapproval(self, preapproval_id: str) -> dict[str, Any]: return self._request("GET", f"/preapproval/{preapproval_id}")
    def get_authorized_payment(self, authorized_payment_id: str) -> dict[str, Any]: return self._request("GET", f"/authorized_payments/{authorized_payment_id}")

    def create_preapproval(self, *, reason: str, payer_email: str, external_reference: str, amount: float, currency: str, frequency: int, frequency_type: str, notification_url: str, back_url: str) -> dict[str, Any]:
        payload = {
            "reason": reason,
            "external_reference": external_reference,
            "payer_email": payer_email,
            "auto_recurring": {
                "frequency": int(frequency),
                "frequency_type": frequency_type,
                "transaction_amount": float(amount),
                "currency_id": currency,
            },
            "back_url": back_url,
            "notification_url": notification_url,
            # Mercado Pago documents this explicitly for the pending-payment
            # subscription flow. Do not rely on an API default that may change.
            "status": "pending",
        }
        self._logger().info("Mercado Pago preapproval: company flow, amount=%s currency=%s payer=%s status=pending", amount, currency, payer_email)
        return self._request("POST", "/preapproval", payload=payload, idempotency_key=f"preapproval:{external_reference}")

    def update_preapproval(self, preapproval_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Update a preapproval only when the requested state is valid for the current resource."""
        requested_status = str((payload or {}).get("status") or "").strip().lower()
        current = self.get_preapproval(preapproval_id)
        current_status = str(current.get("status") or "").strip().lower()
        if requested_status == "authorized" and current_status in {"cancelled", "canceled", "expired"}:
            self._logger().warning("Mercado Pago preapproval %s is %s; refusing invalid authorized transition", preapproval_id, current_status)
            return current
        if requested_status == "authorized" and current_status == "authorized":
            return current
        if requested_status == "authorized" and current_status not in {"paused", "pending", "in_process"}:
            self._logger().warning("Mercado Pago preapproval %s is %s; refusing unauthorized transition", preapproval_id, current_status)
            return current
        return self._request("PUT", f"/preapproval/{preapproval_id}", payload=payload, idempotency_key=f"preapproval-update:{preapproval_id}:{requested_status or 'update'}")

    def cancel_preapproval(self, preapproval_id: str) -> dict[str, Any]:
        return self._request("PUT", f"/preapproval/{preapproval_id}", payload={"status": "cancelled"}, idempotency_key=f"preapproval-update:{preapproval_id}:cancelled")

    @staticmethod
    def _webhook_timestamp_seconds(value: str | None) -> float | None:
        try:
            timestamp = float(str(value or "").strip())
        except (TypeError, ValueError):
            return None
        # Mercado Pago sends ts as Unix seconds. Accept milliseconds defensively
        # so the validator remains robust to transport/fixture differences.
        if timestamp > 10_000_000_000:
            timestamp /= 1000.0
        return timestamp

    def validate_webhook_signature(self, *, request_id: str, x_signature: str, data_id: str) -> bool:
        secret=(self.config.webhook_secret or "").strip()
        if not secret: return self.config.mode != "production"
        if not x_signature: return False
        parts=dict(part.split("=",1) for part in x_signature.split(",") if "=" in part); ts=parts.get("ts"); v1=parts.get("v1")
        if not ts or not v1 or not request_id: return False
        if self.config.mode == "production":
            timestamp = self._webhook_timestamp_seconds(ts)
            try:
                max_age = max(30.0, float(os.environ.get("MP_WEBHOOK_MAX_AGE_SECONDS") or 300))
            except ValueError:
                max_age = 300.0
            if timestamp is None or abs(time.time() - timestamp) > max_age:
                self._logger().warning("Mercado Pago webhook rejected due to stale/future timestamp")
                return False
        manifest=f"id:{data_id};request-id:{request_id};ts:{ts};"; digest=hmac.new(secret.encode(), manifest.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(digest,v1)

    @staticmethod
    def parse_webhook_payload(raw_body: bytes) -> dict[str, Any]: return json.loads(raw_body.decode("utf-8")) if raw_body else {}
