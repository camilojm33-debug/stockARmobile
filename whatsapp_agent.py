"""WhatsApp Cloud API channel adapter for the 24h vendor agent."""

from __future__ import annotations

import hashlib
import json
import hmac
import os
import re
import unicodedata
import uuid

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required
from sqlalchemy.exc import IntegrityError
from stockarmobile.extensions import csrf, db
from stockarmobile.helpers.dates import format_local_datetime, utcnow_naive
from stockarmobile.decorators import company_admin_required
from app import get_current_company_id
from stockarmobile.models.conversations import Conversation, ConversationMessage
from services.ai_agent.config_service import company_branch_for_whatsapp_phone_id, company_for_whatsapp_phone_id, get_whatsapp_connection, get_vendor_options, is_ai_enabled, choose_agent
from services.ai_agent.orchestrator_v2 import AgentRuntime, MAX_AGENT_MESSAGE_CHARS
from services.ai_agent.usage_service import can_use_ai
from services.ai_agent.vendor_followup_tools import install_vendor_followup_tools
from services.ai_agent.vendor_order_service import (
    VendorOrderService,
    _metadata,
    _set_metadata,
    _vendor_conversation_branch_id,
    _vendor_fulfillment_branch_id,
)
from services.ai_agent.human_attention import attention_for, conversation_metadata, persist_human_inbound, resume_ai, set_attention
from services.ai_agent.whatsapp_service import WhatsAppService
from services.saas_commercial_whatsapp import is_commercial_phone_number_id, process_commercial_message

install_vendor_followup_tools(AgentRuntime)

bp = Blueprint("whatsapp_agent", __name__)


def _verify_signature(raw_body: bytes) -> bool:
    # Embedded Signup accepts META_APP_SECRET as the canonical Meta app secret;
    # use the same fallback here so webhook verification matches onboarding.
    app_secret = (os.getenv("META_APP_SECRET") or os.getenv("WHATSAPP_APP_SECRET") or "").strip()
    if not app_secret:
        return not bool(current_app.config.get("IS_PRODUCTION_ENV"))
    header = request.headers.get("X-Hub-Signature-256", "")
    if not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(header.split("=", 1)[1], expected)


def _extract_messages(payload):
    """Normalize supported WhatsApp inbound message types without dropping attachments."""
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            metadata = value.get("metadata") or {}
            phone_number_id = str(metadata.get("phone_number_id") or "").strip()
            for message in value.get("messages") or []:
                message_type = str(message.get("type") or "unknown").strip().lower()
                context = message.get("context") if isinstance(message.get("context"), dict) else {}
                context_message_id = str(context.get("id") or "").strip()
                body = ""
                if message_type == "text":
                    body = str((message.get("text") or {}).get("body") or "").strip()
                elif message_type == "button":
                    button = message.get("button") or {}
                    body = str(button.get("text") or button.get("payload") or "").strip()
                elif message_type == "interactive":
                    interactive = message.get("interactive") or {}
                    reply = interactive.get("button_reply") or interactive.get("list_reply") or {}
                    body = str(reply.get("title") or reply.get("id") or "").strip()
                elif message_type in {"image", "document", "video"}:
                    attachment = message.get(message_type) or {}
                    body = str(attachment.get("caption") or f"El cliente envió un {message_type} por WhatsApp.").strip()
                elif message_type == "audio":
                    body = "El cliente envió un audio por WhatsApp. Solicitá que lo transcriba o derivá la conversación a un operador."
                elif message_type == "location":
                    location = message.get("location") or {}
                    body = "El cliente compartió una ubicación por WhatsApp: " + ", ".join(
                        str(location.get(key) or "") for key in ("latitude", "longitude")
                    )
                elif message_type == "contacts":
                    body = "El cliente compartió un contacto por WhatsApp."
                elif message_type == "sticker":
                    body = "El cliente envió un sticker por WhatsApp."
                sender = str(message.get("from") or "").strip()
                external_id = str(message.get("id") or "").strip()
                if phone_number_id and sender and body and external_id:
                    yield phone_number_id, sender, external_id, body, context_message_id, message_type


def _extract_statuses(payload):
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            metadata = value.get("metadata") or {}
            phone_number_id = str(metadata.get("phone_number_id") or "").strip()
            for status in value.get("statuses") or []:
                message_id = str(status.get("id") or "").strip()
                state = str(status.get("status") or "").strip().lower()
                recipient_id = str(status.get("recipient_id") or "").strip()
                if phone_number_id and message_id and state:
                    yield phone_number_id, message_id, state, recipient_id, status


def _record_commercial_campaign_status(status_rows):
    from app import SaaSCampaignEvent, SaaSCampaignRecipient

    updated = 0
    for phone_number_id, message_id, state, recipient_id, raw_status in status_rows:
        if not is_commercial_phone_number_id(phone_number_id):
            continue
        recipient = SaaSCampaignRecipient.query.filter_by(
            provider_message_id=message_id,
            channel="whatsapp",
        ).first()
        if recipient is None:
            continue

        now = utcnow_naive()
        previous_state = str(recipient.provider_status or "").strip().lower()
        recipient.provider_status = state
        if state == "sent":
            # Meta has accepted and sent the message to WhatsApp infrastructure;
            # this is not proof that the recipient's device received it.
            if previous_state != "sent":
                updated += 1
        elif state == "delivered":
            if recipient.delivered_at is None:
                recipient.delivered_at = now
                db.session.add(SaaSCampaignEvent(
                    campaign_id=recipient.campaign_id,
                    recipient_id=recipient.id,
                    event_type="delivered",
                    metadata_json='{"channel":"whatsapp"}',
                    created_at=now,
                ))
                updated += 1
        elif state == "read":
            recipient.delivered_at = recipient.delivered_at or now
            if recipient.opened_at is None:
                recipient.opened_at = now
                db.session.add(SaaSCampaignEvent(
                    campaign_id=recipient.campaign_id,
                    recipient_id=recipient.id,
                    event_type="read",
                    metadata_json='{"channel":"whatsapp"}',
                    created_at=now,
                ))
                updated += 1
        elif state == "failed":
            errors = raw_status.get("errors") or []
            first_error = errors[0] if errors and isinstance(errors[0], dict) else {}
            recipient.error_reason = str(
                first_error.get("title") or first_error.get("message") or "WhatsApp no pudo entregar el mensaje."
            )[:2000]
            if recipient.failed_at is None:
                recipient.failed_at = now
                if recipient.status == "sent":
                    recipient.status = "failed"
                    campaign = recipient.campaign
                    campaign.sent_count = SaaSCampaignRecipient.query.filter_by(
                        campaign_id=campaign.id, status="sent"
                    ).count()
                    campaign.failed_count = SaaSCampaignRecipient.query.filter_by(
                        campaign_id=campaign.id, status="failed"
                    ).count()
                    if campaign.status in {"ENVIADA", "ENVIADA_PARCIAL"}:
                        campaign.status = "ENVIADA_PARCIAL" if campaign.sent_count else "FALLIDA"
                db.session.add(SaaSCampaignEvent(
                    campaign_id=recipient.campaign_id,
                    recipient_id=recipient.id,
                    event_type="failed",
                    metadata_json=json.dumps(
                        {"channel": "whatsapp", "error": recipient.error_reason},
                        ensure_ascii=False,
                    ),
                    created_at=now,
                ))
                updated += 1
    return updated

def _record_tenant_campaign_status(status_rows):
    from app import Campaign
    from services.ai_agent.config_service import company_branch_for_whatsapp_phone_id
    from services.ai_agent.tenant_campaign_service import TenantCampaignRecipient, _campaign_branch_id
    from services.saas_commercial_whatsapp import get_commercial_company
    from services.ai_agent.config_service import get_whatsapp_connection

    updated = 0
    for phone_number_id, message_id, state, _recipient_id, raw_status in status_rows:
        recipient = TenantCampaignRecipient.query.filter_by(
            provider_message_id=message_id,
            channel="whatsapp",
        ).first()
        if recipient is None:
            continue

        # Keep status webhooks for any legacy shared-number sends attributable,
        # but new tenant campaign events must arrive through that tenant's own
        # registered Vendedor IA phone number.
        if is_commercial_phone_number_id(phone_number_id):
            platform_company = get_commercial_company()
            platform_connection = (
                get_whatsapp_connection(platform_company)
                if platform_company is not None else {}
            )
            if str(platform_connection.get("phone_number_id") or "").strip() != str(phone_number_id or "").strip():
                continue
        else:
            sender_company, sender_branch = company_branch_for_whatsapp_phone_id(phone_number_id)
            if (
                sender_company is None
                or int(sender_company.id) != int(recipient.company_id)
                or sender_branch is None
            ):
                continue
            saved_branch_id = _campaign_branch_id(recipient.campaign)
            if saved_branch_id is not None:
                if int(saved_branch_id) != int(sender_branch.id):
                    continue
            elif not sender_branch.is_default:
                # Legacy merchant campaigns without branch metadata can only
                # be attributed to the merchant's default branch.
                continue

        now = utcnow_naive()
        recipient.provider_status = state
        if state == "delivered":
            recipient.delivered_at = recipient.delivered_at or now
            updated += 1
        elif state == "read":
            recipient.read_at = recipient.read_at or now
            recipient.delivered_at = recipient.delivered_at or now
            updated += 1
        elif state == "failed":
            errors = raw_status.get("errors") or []
            recipient.error_reason = str(
                (errors[0].get("title") or errors[0].get("message"))
                if errors and isinstance(errors[0], dict)
                else "WhatsApp no pudo entregar el mensaje."
            )[:2000]
            if recipient.status == "sent":
                recipient.status = "failed"
                campaign = Campaign.query.filter_by(
                    id=recipient.campaign_id,
                    company_id=recipient.company_id,
                ).first()
                if campaign is not None:
                    campaign.sent_count = TenantCampaignRecipient.query.filter_by(
                        campaign_id=campaign.id, status="sent"
                    ).count()
                    campaign.failed_count = TenantCampaignRecipient.query.filter_by(
                        campaign_id=campaign.id, status="failed"
                    ).count()
                    if campaign.status in {"ENVIADA", "ENVIADA_PARCIAL"}:
                        campaign.status = "ENVIADA_PARCIAL" if campaign.sent_count else "FALLIDA"
                updated += 1
    return updated


def _is_whatsapp_opt_out(text: str) -> bool:
    normalized = unicodedata.normalize("NFKD", str(text or "").strip().lower())
    normalized = "".join(char for char in normalized if not unicodedata.combining(char))
    normalized = re.sub(r"[^a-z0-9 ]+", " ", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized in {
        "stop", "baja", "cancelar", "cancela", "unsubscribe", "quit", "parar",
        "no mas", "no recibir", "dejar de recibir",
    }


def _process_shared_saas_campaign_opt_out(*, phone_number_id: str, sender: str) -> bool:
    if not is_commercial_phone_number_id(phone_number_id):
        return False
    from app import SaaSCampaignRecipient, SaaSLead, SaaSLeadConsent
    from services.saas_commercial_service import normalize_phone, normalize_whatsapp_destination

    normalized_sender = normalize_whatsapp_destination(sender)
    if not normalized_sender:
        return False
    sender_variants = {normalized_sender}
    legacy_sender = normalize_phone(sender)
    if legacy_sender:
        sender_variants.add(legacy_sender)
    if normalized_sender.startswith("549"):
        sender_variants.add(normalized_sender[3:])
    sent_lead_ids = [
        row[0] for row in SaaSCampaignRecipient.query.filter(
            SaaSCampaignRecipient.channel == "whatsapp",
            SaaSCampaignRecipient.destination.in_(sorted(sender_variants)),
            SaaSCampaignRecipient.status.in_(("sent", "delivered", "read")),
        ).with_entities(SaaSCampaignRecipient.lead_id).distinct().all()
    ]
    if not sent_lead_ids:
        return False
    now = utcnow_naive()
    leads = SaaSLead.query.filter(SaaSLead.id.in_(sent_lead_ids)).all()
    for lead in leads:
        lead.whatsapp_consent_status = "opted_out"
        consent = SaaSLeadConsent.query.filter_by(lead_id=lead.id).first()
        if consent is None:
            consent = SaaSLeadConsent(
                lead_id=lead.id,
                email_status="unknown",
                whatsapp_status="opted_out",
                phone_status="unknown",
            )
            db.session.add(consent)
        consent.whatsapp_status = "opted_out"
        consent.whatsapp_source = "whatsapp_reply"
        consent.revoked_at = consent.revoked_at or now
        consent.updated_at = now
    db.session.commit()
    return bool(leads)


def _get_or_create_conversation(company_id: int, sender: str, branch_id: int | None = None):
    agent = choose_agent(company_id, channel="whatsapp")
    query = db.session.query(Conversation).filter(
        Conversation.company_id == company_id,
        Conversation.agent_id == agent.id,
        Conversation.channel == "whatsapp",
        Conversation.external_conversation_id == sender,
    )
    if branch_id is not None:
        query = query.filter(Conversation.branch_id == int(branch_id))
    conversation = query.order_by(Conversation.id.desc()).first()
    if conversation is None:
        conversation = Conversation(
            company_id=company_id,
            agent_id=agent.id,
            branch_id=int(branch_id) if branch_id is not None else _vendor_fulfillment_branch_id(company_id),
            channel="whatsapp",
            external_conversation_id=sender,
            metadata_json={"whatsapp_user": sender},
        )
        db.session.add(conversation)
        db.session.flush()
    _vendor_conversation_branch_id(company_id, conversation)
    return conversation


def _customer_order_response(company_id: int, conversation_id: int, order_number: str = "") -> str:
    result = VendorOrderService.get_customer_order_status(
        company_id=company_id,
        conversation_id=conversation_id,
        order_number=order_number,
    )
    if not result.get("found"):
        return "Todavía no encuentro un pedido generado por este WhatsApp. Si querés, revisamos tu carrito."
    messages = {
        "confirmado": "✅ tu pedido está confirmado y el pago fue aprobado.",
        "pagado": "💰 tu pago ya figura aprobado y el pedido está pendiente de confirmación de venta.",
        "pendiente_pago": "⏳ tu pedido está esperando el pago.",
        "pago_con_incidencia": "⚠️ el último pago tuvo una incidencia.",
    }
    body = messages.get(result["order_status"], f"tu pedido está en estado {result['order_status']}.")
    extra = f"\n\nPedido: *{result['quote_number']}*"
    if result.get("payment_url") and result["order_status"] == "pendiente_pago":
        extra += f"\nLink de pago: {result['payment_url']}"
    return f"El pedido *{result['quote_number']}* por *${result['total']:.2f} ARS* {body}{extra}"


def _handle_vendor_wholesale_inquiry(company_id: int, conversation_id: int, sender: str, text: str):
    """Answer wholesale questions from the saved quote or resolved cart, never from model guesswork."""
    import unicodedata
    from decimal import Decimal
    from app import Quote, QuoteItem
    from wholesale_pricing import PriceList, price_list_is_current
    from services.ai_agent.vendor_order_service import (
        PENDING_QUOTE_KEY,
        _format_vendor_currency,
        _money,
        format_vendor_wholesale_price_details,
    )

    normalized = unicodedata.normalize("NFKD", str(text or "").strip().lower())
    normalized = "".join(char for char in normalized if not unicodedata.combining(char))
    normalized = " ".join(normalized.split())
    if not any(term in normalized for term in ("mayorista", "por mayor", "al por mayor")):
        return None

    conversation = Conversation.query.filter_by(
        id=int(conversation_id),
        company_id=int(company_id),
        channel="whatsapp",
    ).first()
    if conversation is None:
        return None

    def quantity_text(value):
        quantity = Decimal(str(value or 0))
        return format(quantity.normalize(), "f").replace(".", ",")

    def quote_wholesale_reply(quote, quote_items):
        wholesale_items = [
            item for item in quote_items
            if str(getattr(item, "price_source", "") or "").strip().lower() == "mayorista"
        ]
        if not wholesale_items:
            return None
        currency = str(getattr(quote, "currency", None) or "ARS").strip().upper() or "ARS"
        list_ids = {int(item.price_list_id) for item in wholesale_items if getattr(item, "price_list_id", None)}
        list_names = []
        for list_id in sorted(list_ids):
            price_list = PriceList.query.filter_by(
                id=list_id,
                company_id=int(company_id),
            ).first()
            if price_list is not None and str(price_list.name or "").strip():
                list_names.append(str(price_list.name).strip())
        lines = [
            f"Sí. El presupuesto *{quote.number or f'P-{quote.id:06d}'}* tiene guardados los precios mayoristas aplicados.",
        ]
        if list_names:
            lines.append(f"Lista de precios: *{', '.join(list_names)}*.")
        for item in quote_items:
            quantity = Decimal(str(item.quantity or 0))
            name = " ".join(str(item.description or "Producto").split())[:180]
            unit_price = _money(item.unit_price)
            subtotal = _money(item.subtotal)
            if str(getattr(item, "price_source", "") or "").strip().lower() == "mayorista":
                lines.append(
                    f"• {quantity_text(quantity)} × {name}: precio mayorista "
                    f"{_format_vendor_currency(unit_price, currency)} c/u; "
                    f"subtotal {_format_vendor_currency(subtotal, currency)}"
                )
                lines.extend(format_vendor_wholesale_price_details(
                    quantity=quantity,
                    unit_price=unit_price,
                    reference_price=getattr(item, "wholesale_reference_price", None),
                    discount_percent=getattr(item, "wholesale_discount_percent", None),
                    currency=currency,
                ))
            else:
                lines.append(
                    f"• {quantity_text(quantity)} × {name}: "
                    f"{_format_vendor_currency(unit_price, currency)} c/u. "
                    "Esta línea no tiene una tarifa mayorista guardada en ese presupuesto."
                )
        lines.extend([
            "",
            f"*Total final guardado del presupuesto:* {_format_vendor_currency(quote.total_amount, currency)}",
            "El descuento indicado ya está reflejado en el precio unitario; no se resta una segunda vez.",
        ])
        return "\n".join(lines)

    state = _metadata(conversation)
    pending_quote_id = state.get(PENDING_QUOTE_KEY)
    if pending_quote_id:
        try:
            quote = Quote.query.filter_by(
                id=int(pending_quote_id),
                company_id=int(company_id),
            ).first()
        except (TypeError, ValueError):
            quote = None
        if quote is not None and quote.status not in {"ANULADO", "RECHAZADO", "VENCIDO", "CONVERTIDO"}:
            quote_items = QuoteItem.query.filter_by(quote_id=quote.id).order_by(
                QuoteItem.sort_order.asc(),
                QuoteItem.id.asc(),
            ).all()
            answer = quote_wholesale_reply(quote, quote_items)
            if answer:
                return answer

    cart = VendorOrderService.get_cart(
        company_id=int(company_id),
        conversation_id=int(conversation_id),
        customer_phone=sender,
    )
    if cart.get("customer_type") == "mayorista":
        expired_retail_fallback = any(
            str(item.get("price_resolution_reason") or "").strip().lower() == "lista_vencida"
            for item in cart.get("items") or []
        )
        price_list = None
        if cart.get("price_list_id"):
            price_list = PriceList.query.filter_by(
                id=int(cart["price_list_id"]),
                company_id=int(company_id),
            ).first()
        if not price_list or (
            not price_list_is_current(price_list) and not expired_retail_fallback
        ):
            list_name = str(getattr(price_list, "name", "") or "").strip()
            detail = f' "{list_name}"' if list_name else ""
            return (
                "Tu ficha figura como mayorista, pero no encuentro una lista de precios "
                f"mayorista{detail} activa y vigente para aplicar. No voy a inventar un descuento. "
                "El comercio debe asignarte o activar una lista vigente."
            )
        if cart.get("items"):
            if cart.get("pricing_valid") is False:
                return (
                    "Tu ficha sí figura como mayorista, pero no puedo confirmar un precio mayorista "
                    f"para todas las líneas del carrito: {cart.get('pricing_error') or 'hay productos sin una tarifa válida para esa cantidad.'}"
                )
            lines = [
                f"Sí. Tu ficha está como mayorista y tiene asignada la lista *{price_list.name}*.",
                "Estos son los precios resueltos para las cantidades actuales:",
            ]
            if expired_retail_fallback:
                lines.insert(
                    0,
                    "⚠️ La lista mayorista venció. El pedido puede continuar con el precio minorista vigente; no se aplica la tarifa vencida.",
                )
            for item in cart["items"]:
                name = str(item.get("name") or "Producto")
                quantity = Decimal(str(item.get("quantity") or 0))
                unit = _money(item.get("unit_price"))
                subtotal = _money(item.get("subtotal"))
                if str(item.get("price_source") or "").strip().lower() == "mayorista":
                    lines.append(
                        f"• {quantity_text(quantity)} × {name}: precio mayorista "
                        f"{_format_vendor_currency(unit)} c/u; subtotal {_format_vendor_currency(subtotal)}"
                    )
                    lines.extend(format_vendor_wholesale_price_details(
                        quantity=quantity,
                        unit_price=unit,
                        reference_price=item.get("wholesale_reference_price"),
                        discount_percent=item.get("wholesale_discount_percent"),
                    ))
                else:
                    if str(item.get("price_resolution_reason") or "").strip().lower() == "lista_vencida":
                        lines.append(
                            f"• {quantity_text(quantity)} × {name}: precio minorista vigente "
                            f"{_format_vendor_currency(unit)} c/u; subtotal {_format_vendor_currency(subtotal)}."
                        )
                    else:
                        lines.append(
                            f"• {quantity_text(quantity)} × {name}: falta una tarifa mayorista válida "
                            f"para esa cantidad. Motivo: {item.get('price_resolution_reason') or 'sin tarifa aplicable'}."
                        )
            lines.extend([
                "",
                f"*Total de productos:* {_format_vendor_currency(cart.get('total', 0))}",
                "Los descuentos indicados ya están incluidos en los precios unitarios.",
            ])
            return "\n".join(lines)
        return (
            f"Sí. Tu ficha figura como mayorista y tiene asignada la lista *{price_list.name}*. "
            "El descuento depende del producto y de la cantidad. Decime qué producto y cuántas unidades "
            "necesitás, y te confirmo el precio de lista, el porcentaje de descuento y el precio mayorista "
            "que devuelve el sistema."
        )

    return (
        "No quiero darte una respuesta incorrecta: con este número no encuentro una ficha de cliente "
        "configurada como mayorista con una lista vigente asignada. Eso no significa que el comercio "
        "no tenga precios mayoristas. Para calcularlos, el comercio debe marcar tu ficha como mayorista "
        "y asignarle una lista activa; después puedo mostrarte el descuento real por producto y cantidad."
    )


def _handle_vendor_command(company_id: int, conversation_id: int, sender: str, text: str):
    """Deterministic WhatsApp commands keep order and payment actions outside the LLM."""
    normalized = " ".join(text.lower().strip().split())

    if normalized in {"carrito", "ver carrito", "mi carrito", "retomar compra", "continuar compra", "seguir compra", "continuar pedido"}:
        cart = VendorOrderService.get_cart(
            company_id=company_id,
            conversation_id=conversation_id,
            customer_phone=sender,
        )
        if not cart["items"]:
            return "Tu carrito está vacío. Decime qué producto querés agregar."
        lines = [f"• {row['quantity']:g} x {row['name']} — ${row['subtotal']:.2f}" for row in cart["items"]]
        expired_retail_fallback = any(
            str(row.get("price_resolution_reason") or "").strip().lower() == "lista_vencida"
            for row in cart["items"]
        )
        warning = (
            "\n\n⚠️ La lista mayorista venció; se aplica el precio minorista vigente y podés continuar."
            if expired_retail_fallback else ""
        )
        return "🛒 *Tu carrito*\n" + "\n".join(lines) + f"\n\n*Total: ${cart['total']:.2f} ARS*" + warning + "\n\nCuando quieras pagar, escribí *pagar*."

    if normalized == "pedido" or "estado de mi pedido" in normalized or "seguimiento de mi pedido" in normalized or "donde esta mi pedido" in normalized or "dónde está mi pedido" in normalized or "ver mi pedido" in normalized:
        return _customer_order_response(company_id, conversation_id)

    if normalized.startswith("pedido ") or normalized.startswith("estado pedido ") or normalized.startswith("seguimiento "):
        prefix = "pedido " if normalized.startswith("pedido ") else ("estado pedido " if normalized.startswith("estado pedido ") else "seguimiento ")
        return _customer_order_response(company_id, conversation_id, order_number=text[len(prefix):].strip())

    if normalized in {"reintentar pago", "volver a pagar", "nuevo link de pago", "pasame otro link", "pasame el link de pago", "pagar de nuevo"} or ("nuevo link" in normalized and "pago" in normalized):
        result = VendorOrderService.retry_payment(company_id=company_id, conversation_id=conversation_id)
        if result.get("success"):
            return f"Claro. 🔗 Acá tenés el link para pagar nuevamente tu pedido *{result['quote_number']}*:\n{result['payment_url']}"
        messages = {
            "pedido_no_encontrado": "No encuentro un pedido pendiente para volver a pagar.",
            "pedido_ya_confirmado": "Ese pedido ya está confirmado; no necesitás volver a pagar.",
            "pago_ya_aprobado": "El pago de ese pedido ya figura aprobado.",
            "pedido_vencido": "Ese pedido venció y ya no puedo reactivarlo. Podemos preparar uno nuevo.",
            "stock_no_disponible": "El stock actual ya no alcanza para ese pedido. Podemos armar uno nuevo con disponibilidad real.",
            "pedido_no_disponible": "Ese pedido ya no está disponible para volver a pagar.",
        }
        return messages.get(result.get("error"), "No pude generar un nuevo link de pago para ese pedido.")

    if normalized in {"cancelar pedido", "quiero cancelar mi pedido", "anular pedido"} or ("cancelar" in normalized and "pedido" in normalized):
        result = VendorOrderService.cancel_order(company_id=company_id, conversation_id=conversation_id, confirm=False)
        if result.get("confirmation_required"):
            conversation = Conversation.query.filter_by(id=conversation_id, company_id=company_id).first()
            if conversation is not None:
                state = _metadata(conversation)
                state["pending_cancel_quote_number"] = result.get("quote_number") or ""
                state["pending_cancel_created_at"] = utcnow_naive().isoformat()
                _set_metadata(conversation, state)
                db.session.commit()
            return result["message"]
        return "No pude cancelar el pedido."

    if normalized in {"si", "sí", "confirmo", "confirmar", "dale", "ok", "okay", "cancelalo", "cancelálo"}:
        conversation = Conversation.query.filter_by(id=conversation_id, company_id=company_id).first()
        state = _metadata(conversation) if conversation is not None else {}
        pending_number = str(state.pop("pending_cancel_quote_number", "") or "").strip()
        pending_created_at = str(state.pop("pending_cancel_created_at", "") or "").strip()
        if pending_number and pending_created_at:
            try:
                from datetime import datetime, timedelta
                created_at = datetime.fromisoformat(pending_created_at)
                if utcnow_naive() - created_at > timedelta(minutes=10):
                    pending_number = ""
            except (TypeError, ValueError):
                pending_number = ""
        if not pending_number:
            if conversation is not None:
                _set_metadata(conversation, state)
                db.session.commit()
            return None
        if conversation is not None:
            _set_metadata(conversation, state)
        result = VendorOrderService.cancel_order(
            company_id=company_id,
            conversation_id=conversation_id,
            order_number=pending_number,
            confirm=True,
        )
        db.session.commit()
        return result.get("message") if result.get("success") else "No pude cancelar el pedido."

    if normalized in {"catalogo", "catálogo", "ver catalogo", "ver catálogo", "productos"}:
        result = VendorOrderService.list_catalog(company_id=company_id, limit=20, conversation_id=conversation_id)
        if not result.get("products"):
            return "Ahora mismo no encuentro productos activos en el catálogo."
        lines = [f"• {item['name']} — ${item['price']:.2f} ({item['stock']:g} disponibles)" for item in result["products"]]
        return "📦 *Catálogo*\n" + "\n".join(lines)

    if normalized in {"promociones", "ofertas", "promos", "que esta en oferta", "qué está en oferta"}:
        result = VendorOrderService.list_promotions(company_id=company_id, conversation_id=conversation_id)
        lines = [f"• {item['name']} — antes ${item['price']:.2f}, ahora ${item['final_price']:.2f}" for item in result.get("products", []) if item.get("stock", 0) > 0]
        return "🔥 *Promociones*\n" + ("\n".join(lines) if lines else "No hay promociones con stock disponible.")

    if normalized in {"vaciar carrito", "borrar carrito"}:
        VendorOrderService.update_cart(company_id=company_id, conversation_id=conversation_id, clear=True)
        return "Listo, vacié tu carrito."

    if normalized in {"pagar", "quiero pagar", "confirmar pedido", "confirmar compra"}:
        result = VendorOrderService.create_pending_order(company_id=company_id, conversation_id=conversation_id, customer_phone=sender)
        return f"Perfecto. Tu pedido *{result['quote_number']}* suma *${result['total']:.2f} ARS*.\n\nPagalo acá: {result['payment_url']}\n\nUna vez aprobado el pago, StockARmobile confirma la venta y descuenta el stock automáticamente."
    return None


def _assistant_for_inbound(conversation, incoming):
    if incoming is None:
        return None
    query = ConversationMessage.query.filter_by(
        company_id=conversation.company_id,
        conversation_id=conversation.id,
        role="assistant",
    )
    if incoming.trace_id:
        query = query.filter(ConversationMessage.trace_id == incoming.trace_id)
    else:
        query = query.filter(ConversationMessage.id > incoming.id)
    return query.order_by(ConversationMessage.id.desc()).first()


def _send_persisted_reply(company, *, sender: str, assistant, sender_connection=None) -> bool:
    if assistant is None:
        raise RuntimeError("La respuesta de WhatsApp no está persistida.")
    assistant = db.session.query(ConversationMessage).filter_by(
        id=assistant.id,
        company_id=company.id,
        role="assistant",
    ).with_for_update().first()
    if assistant is None:
        raise RuntimeError("La respuesta de WhatsApp ya no está disponible.")
    metadata = assistant.metadata_json if isinstance(assistant.metadata_json, dict) else {}
    delivery = metadata.get("whatsapp_delivery") if isinstance(metadata.get("whatsapp_delivery"), dict) else {}
    if delivery.get("status") in {"accepted", "blocked_human"}:
        return False

    # Serialize sends against operator handoff. A response generated before
    # takeover must not be sent after the conversation becomes human-owned.
    conversation = (
        db.session.query(Conversation)
        .filter_by(id=assistant.conversation_id, company_id=company.id, channel="whatsapp")
        .with_for_update()
        .first()
    )
    if conversation is None:
        raise RuntimeError("La conversación de WhatsApp ya no está disponible.")
    if attention_for(conversation)["status"] == "human":
        updated_metadata = dict(metadata)
        updated_metadata["whatsapp_delivery"] = {
            "status": "blocked_human",
            "blocked_at": utcnow_naive().isoformat(),
            "reason": "La conversación fue tomada por un operador humano.",
        }
        assistant.metadata_json = updated_metadata
        db.session.commit()
        return False

    if sender_connection is not None:
        result = WhatsAppService.send_text_with_connection(
            sender_connection,
            to=sender,
            body=str(assistant.content or ""),
        )
    else:
        result = WhatsAppService.send_text(
            company,
            to=sender,
            body=str(assistant.content or ""),
            branch_id=conversation.branch_id,
        )
    messages = result.get("messages") if isinstance(result, dict) else None
    provider_message_id = ""
    if isinstance(messages, list) and messages and isinstance(messages[0], dict):
        provider_message_id = str(messages[0].get("id") or "").strip()
    updated_metadata = dict(metadata)
    updated_metadata["whatsapp_delivery"] = {
        "status": "accepted",
        "accepted_at": utcnow_naive().isoformat(),
        "provider_message_id": provider_message_id,
    }
    assistant.metadata_json = updated_metadata
    db.session.commit()
    return True

def _process_shared_tenant_campaign_reply(
    *, phone_number_id: str, sender: str, external_id: str, text: str,
    context_message_id: str = "", message_type: str = "text",
) -> bool:
    """Route tenant campaign replies to their CRM, preserving legacy shared-number attribution."""
    from app import Branch, Company
    from stockarmobile.branch_context import get_default_branch_id
    from services.ai_agent.tenant_campaign_service import (
        TenantCampaignAttribution,
        _campaign_branch_id,
        resolve_shared_campaign_reply,
        resolve_tenant_campaign_reply,
    )
    from services.ai_agent.config_service import company_branch_for_whatsapp_phone_id, get_whatsapp_connection
    from services.saas_commercial_whatsapp import get_commercial_company

    is_platform_sender = is_commercial_phone_number_id(phone_number_id)
    if is_platform_sender:
        # SuperAdmin's number is reserved for its own CRM. This branch remains
        # only to attribute replies to legacy tenant campaigns sent from the
        # shared platform number before each merchant had its own campaign sender.
        # Resolve provider message IDs exactly; ambiguous contacts stay unattributed.
        recipient = resolve_shared_campaign_reply(
            phone_number_id=phone_number_id,
            sender=sender,
            context_message_id=context_message_id,
        )
        platform_company = get_commercial_company()
        sender_connection = get_whatsapp_connection(platform_company) if platform_company is not None else {}
        if str(sender_connection.get("phone_number_id") or "").strip() != str(phone_number_id or "").strip():
            return False
        company = Company.query.filter_by(id=int(recipient.company_id), active=True).first() if recipient else None
        campaign_branch_id = _campaign_branch_id(recipient.campaign) if recipient and recipient.campaign else None
        if company is None:
            branch = None
            branch_id = None
        elif campaign_branch_id is not None:
            # A campaign created from a specific branch must return to that
            # branch. Never fall back to another branch if it was removed.
            branch = Branch.query.filter_by(
                id=int(campaign_branch_id),
                company_id=int(company.id),
                active=True,
            ).first()
            branch_id = branch.id if branch is not None else None
        else:
            # Legacy campaigns without branch metadata belong to the default
            # branch, as in the original shared-number rollout.
            branch_id = get_default_branch_id(company.id)
            branch = Branch.query.filter_by(
                id=branch_id,
                company_id=company.id,
                active=True,
            ).first() if branch_id else None
    else:
        recipient = resolve_tenant_campaign_reply(
            phone_number_id=phone_number_id,
            sender=sender,
            context_message_id=context_message_id,
        )
        company, branch = company_branch_for_whatsapp_phone_id(phone_number_id)
        if recipient is None or company is None or int(recipient.company_id) != int(company.id):
            return False
        sender_connection = get_whatsapp_connection(company, branch_id=branch.id if branch else None)
        if str(sender_connection.get("phone_number_id") or "").strip() != str(phone_number_id or "").strip():
            return False
        branch_id = branch.id if branch is not None else None

    if recipient is None:
        return False
    if _is_whatsapp_opt_out(text):
        from services.whatsapp_consent_service import record_whatsapp_consent
        record_whatsapp_consent(
            recipient.client,
            "opted_out",
            source="whatsapp_reply",
            evidence=(
                f"El cliente solicitó la baja por WhatsApp; mensaje entrante ID {str(external_id or '')[:255]}."
            ),
        )
        db.session.commit()
        return True

    if company is None or not company.active or branch is None:
        current_app.logger.warning(
            "WhatsApp campaign reply has no active tenant branch; company_id=%s recipient_id=%s",
            getattr(company, "id", None), recipient.id,
        )
        return False

    sender_ready = bool(
        sender_connection.get("enabled")
        and sender_connection.get("phone_number_id")
        and sender_connection.get("access_token")
    )

    conversation = _get_or_create_conversation(company.id, sender, branch_id=branch.id)
    conversation_metadata = dict(conversation.metadata_json or {})
    conversation_metadata["campaign_origin"] = {
        "campaign_id": int(recipient.campaign_id),
        "recipient_id": int(recipient.id),
        "phone_number_id": str(phone_number_id),
        "sender_type": "stockarmobile_platform" if is_platform_sender else "merchant_vendedor_ia",
    }
    conversation.metadata_json = conversation_metadata

    recipient.replied_at = recipient.replied_at or utcnow_naive()
    existing_attribution = TenantCampaignAttribution.query.filter_by(
        campaign_id=recipient.campaign_id,
        conversation_id=conversation.id,
    ).first()
    if existing_attribution is None:
        db.session.add(TenantCampaignAttribution(
            campaign_id=recipient.campaign_id,
            company_id=recipient.company_id,
            client_id=recipient.client_id,
            recipient_id=recipient.id,
            conversation_id=conversation.id,
            revenue=0,
            attribution_type="conversation",
            created_at=utcnow_naive(),
        ))
    db.session.commit()

    duplicate = db.session.query(ConversationMessage).filter(
        ConversationMessage.company_id == company.id,
        ConversationMessage.conversation_id == conversation.id,
        ConversationMessage.external_message_id == external_id,
        ConversationMessage.role == "user",
    ).first()
    if duplicate is not None:
        assistant = _assistant_for_inbound(conversation, duplicate)
        if assistant is not None:
            _send_persisted_reply(
                company, sender=sender, assistant=assistant,
                sender_connection=sender_connection,
            )
        return True

    attention = attention_for(conversation)
    if attention["status"] == "human":
        persist_human_inbound(
            conversation,
            external_id=external_id,
            sender=sender,
            text=text,
        )
        db.session.commit()
        return True

    if len(text) > MAX_AGENT_MESSAGE_CHARS:
        text = text[:MAX_AGENT_MESSAGE_CHARS]

    # Replies are always recorded in the tenant's CRM. AI response is optional
    # and depends on that tenant's own Vendedor entitlement/settings.
    from services.ai_agent.config_service import is_ai_enabled
    from services.ai_agent.branch_vendor_service import branch_vendor_access
    from services.ai_agent.usage_service import can_use_ai

    access = can_use_ai(company, "vendedor")
    branch_access = branch_vendor_access(company, branch)
    if not sender_ready or not is_ai_enabled(company) or not access.allowed or not branch_access.get("allowed"):
        db.session.add(ConversationMessage(
            conversation_id=conversation.id,
            company_id=company.id,
            sender_type="user",
            role="user",
            content=text,
            content_type=message_type[:40] or "text",
            external_message_id=external_id,
            idempotency_key=f"whatsapp:{external_id}",
            metadata_json={
                "channel": "whatsapp",
                "platform_shared_sender": bool(is_platform_sender),
                "merchant_sender": not is_platform_sender,
                "campaign_id": int(recipient.campaign_id),
                "message_type": message_type,
                "context_message_id": context_message_id,
                "ai_unavailable": True,
                "delivery_blocked_reason": "campaign_sender_not_ready" if not sender_ready else "tenant_vendedor_unavailable",
            },
        ))
        db.session.commit()
        return True

    try:
        result = AgentRuntime.process(
            company_id=company.id,
            conversation_id=conversation.id,
            message=text,
            channel="whatsapp",
            external_message_id=external_id,
            idempotency_key=f"whatsapp:{external_id}",
            metadata={
                "phone_number_id": phone_number_id,
                "from": sender,
                "channel": "whatsapp",
                "platform_shared_sender": bool(is_platform_sender),
                "merchant_sender": not is_platform_sender,
                "campaign_id": int(recipient.campaign_id),
                "message_type": message_type,
                "context_message_id": context_message_id,
            },
        )
    except IntegrityError as exc:
        db.session.rollback()
        if "uq_convmsg_company_idempotency" in str(exc.orig) or "uq_convmsg_external_company_conv" in str(exc.orig):
            return True
        raise

    if result.get("status") == "disabled":
        return True
    assistant_id = result.get("assistant_message_id")
    assistant = db.session.query(ConversationMessage).filter_by(
        id=assistant_id,
        company_id=company.id,
        conversation_id=conversation.id,
        role="assistant",
    ).first() if assistant_id else None
    if assistant is None:
        inbound = ConversationMessage.query.filter_by(
            company_id=company.id,
            conversation_id=conversation.id,
            external_message_id=external_id,
            role="user",
        ).first()
        assistant = _assistant_for_inbound(conversation, inbound)
    if assistant is not None:
        _send_persisted_reply(
            company, sender=sender, assistant=assistant,
            sender_connection=sender_connection,
        )
    return True


def _persist_deterministic_turn(conversation, *, external_id: str, text: str, response: str):
    """Persist a retryable WhatsApp command turn without duplicating messages."""
    incoming = ConversationMessage.query.filter_by(
        company_id=conversation.company_id,
        conversation_id=conversation.id,
        external_message_id=external_id,
        role="user",
    ).first()
    if incoming is None:
        incoming = ConversationMessage(
            conversation_id=conversation.id,
            company_id=conversation.company_id,
            sender_type="user",
            role="user",
            content=text,
            content_type="text",
            external_message_id=external_id,
            idempotency_key=f"whatsapp:{external_id}",
            trace_id=uuid.uuid4().hex,
            metadata_json={"channel": "whatsapp", "deterministic_command": True},
        )
        db.session.add(incoming)
        db.session.flush()
    elif not incoming.trace_id:
        incoming.trace_id = uuid.uuid4().hex

    assistant = _assistant_for_inbound(conversation, incoming)
    if assistant is None:
        assistant = ConversationMessage(
            conversation_id=conversation.id,
            company_id=conversation.company_id,
            sender_type="agent",
            sender_id=conversation.agent_id,
            role="assistant",
            content=response,
            content_type="text",
            trace_id=incoming.trace_id,
            metadata_json={"channel": "whatsapp", "deterministic_command": True, "agent_key": "vendedor"},
        )
        db.session.add(assistant)
    db.session.commit()
    return assistant


WHATSAPP_MARKETING_OPT_IN_PROMPT = (
    "¿Autorizás a este comercio a enviarte promociones y novedades por WhatsApp? "
    "Es opcional. Respondé SÍ para aceptar o NO para rechazar."
)


def _marketing_consent_answer(text: str) -> str | None:
    normalized = unicodedata.normalize("NFKD", str(text or "").strip().lower())
    normalized = "".join(char for char in normalized if not unicodedata.combining(char))
    normalized = re.sub(r"[^a-z0-9 ]+", " ", normalized)
    normalized = " ".join(normalized.split())
    yes = {
        "si", "si acepto", "acepto", "si autorizo", "autorizo",
        "acepto recibir promociones", "autorizo recibir promociones",
        "quiero recibir promociones", "claro que si", "si por favor",
    }
    no = {
        "no", "no gracias", "no acepto", "no autorizo",
        "no quiero", "no quiero recibir promociones", "prefiero que no",
        "baja", "stop", "cancelar", "no me envies promociones", "no enviar promociones",
    }
    if normalized in yes or normalized.startswith(("si acepto ", "si autorizo ", "claro que si ")):
        return "opted_in"
    if normalized in no or normalized.startswith(("no gracias", "no acepto", "no autorizo", "no quiero")):
        return "opted_out"
    return None


def _append_pending_whatsapp_marketing_consent_prompt(conversation, assistant) -> bool:
    """Append one explicit opt-in question after a successful Vendedor IA order."""
    from app import Client

    state = _metadata(conversation)
    pending = state.get("whatsapp_marketing_opt_in_pending")
    if not isinstance(pending, dict) or pending.get("prompt_message_id"):
        return False
    try:
        client_id = int(pending.get("client_id") or 0)
    except (TypeError, ValueError):
        client_id = 0
    client = Client.query.filter_by(
        id=client_id,
        company_id=int(conversation.company_id),
        active=True,
    ).first() if client_id else None
    consent_status = str(client.whatsapp_marketing_consent or "unknown").strip().lower() if client is not None else "unknown"
    consent_is_documented = bool(
        client is not None
        and consent_status == "opted_in"
        and client.whatsapp_marketing_consent_recorded_at
        and str(client.whatsapp_marketing_consent_source or "").strip()
        and str(client.whatsapp_marketing_consent_evidence or "").strip()
    )
    if client is None or consent_status == "opted_out" or consent_is_documented:
        state.pop("whatsapp_marketing_opt_in_pending", None)
        _set_metadata(conversation, state)
        db.session.commit()
        return False

    existing_copy = str(assistant.content or "").strip()
    if WHATSAPP_MARKETING_OPT_IN_PROMPT not in existing_copy:
        assistant.content = f"{existing_copy}\n\n{WHATSAPP_MARKETING_OPT_IN_PROMPT}".strip()
    assistant_metadata = dict(assistant.metadata_json or {}) if isinstance(assistant.metadata_json, dict) else {}
    assistant_metadata["whatsapp_marketing_opt_in_prompt"] = True
    assistant.metadata_json = assistant_metadata
    pending["prompt_message_id"] = int(assistant.id)
    pending["prompted_at"] = utcnow_naive().isoformat()
    state["whatsapp_marketing_opt_in_pending"] = pending
    _set_metadata(conversation, state)
    db.session.commit()
    return True


def _handle_pending_whatsapp_marketing_opt_in(
    company,
    conversation,
    *,
    sender: str,
    external_id: str,
    text: str,
) -> bool:
    """Capture only an explicit yes/no answer to a previously sent WhatsApp opt-in prompt."""
    state = _metadata(conversation)
    pending = state.get("whatsapp_marketing_opt_in_pending")
    if not isinstance(pending, dict) or not pending.get("prompt_message_id"):
        return False
    answer = _marketing_consent_answer(text)
    if answer is None:
        return False

    from app import Client
    from services.whatsapp_consent_service import record_whatsapp_consent
    from services.whatsapp_share_service import normalize_whatsapp_number

    try:
        client_id = int(pending.get("client_id") or 0)
    except (TypeError, ValueError):
        client_id = 0
    client = Client.query.filter_by(
        id=client_id,
        company_id=int(company.id),
        active=True,
    ).first() if client_id else None
    normalized_sender = normalize_whatsapp_number(sender)
    if client is None or not normalized_sender or not 11 <= len(normalized_sender) <= 15:
        return False

    stored_whatsapp = normalize_whatsapp_number(client.whatsapp or client.phone or "")
    if stored_whatsapp != normalized_sender:
        # Never apply a conversation's answer to a different customer record.
        return False

    current_status = str(client.whatsapp_marketing_consent or "unknown").strip().lower()
    if current_status == "opted_out":
        # A previous recorded opt-out is never reversed by this workflow.
        answer = "opted_out"

    if answer == "opted_in":
        client.whatsapp = normalized_sender
        evidence = (
            "El cliente respondió SÍ de forma expresa a la pregunta de autorización de promociones "
            f"por WhatsApp. Mensaje entrante: {str(external_id or '')[:255]}; "
            f"pregunta enviada: {pending.get('prompt_message_id')}; respuesta: {str(text or '')[:500]}."
        )
        record_whatsapp_consent(
            client,
            "opted_in",
            source="vendedor_ia_whatsapp",
            evidence=evidence,
        )
        response = "¡Gracias! Registramos tu autorización para recibir promociones y novedades de este comercio por WhatsApp. Podés responder BAJA cuando quieras para dejar de recibirlas."
    else:
        evidence = (
            "El cliente respondió NO a la solicitud de autorización para recibir promociones "
            f"por WhatsApp. Mensaje entrante: {str(external_id or '')[:255]}; "
            f"pregunta enviada: {pending.get('prompt_message_id')}; respuesta: {str(text or '')[:500]}."
        )
        record_whatsapp_consent(
            client,
            "opted_out",
            source="vendedor_ia_whatsapp",
            evidence=evidence,
        )
        response = "Entendido. No te enviaremos promociones ni novedades por WhatsApp. Tu consulta y tus pedidos pueden continuar normalmente."

    state.pop("whatsapp_marketing_opt_in_pending", None)
    state["whatsapp_marketing_opt_in_last_result"] = {
        "client_id": int(client.id),
        "status": answer,
        "recorded_at": utcnow_naive().isoformat(),
    }
    _set_metadata(conversation, state)
    db.session.commit()
    assistant = _persist_deterministic_turn(
        conversation,
        external_id=external_id,
        text=text,
        response=response,
    )
    _send_persisted_reply(company, sender=sender, assistant=assistant)
    return True


AI_ORDER_MARKER = "Pedido generado por el Vendedor 24 hs de StockARmobile."


def _active_employee_branch_id():
    """Resolve the employee's currently selected, explicitly assigned branch."""
    if getattr(current_user, "role", None) != "user":
        return None
    from stockarmobile.branch_context import get_active_branch_id
    return get_active_branch_id()


def _scope_vendor_query_to_active_branch(query, model):
    """Admins remain company-wide; employees are limited to their active branch."""
    if getattr(current_user, "role", None) == "user":
        query = query.filter(model.branch_id == _active_employee_branch_id())
    return query


def _tenant_ai_order_query(company_id: int, quote_id: int | None = None):
    from app import Quote
    query = Quote.query.filter(
        Quote.company_id == int(company_id),
        Quote.observations == AI_ORDER_MARKER,
    )
    if quote_id is not None:
        query = query.filter(Quote.id == int(quote_id))
    return _scope_vendor_query_to_active_branch(query, Quote)


def _ai_order_payment(company_id: int, quote_id: int):
    from app import Payment
    prefix = f"flow:ai_order|company_id:{int(company_id)}|quote_id:{int(quote_id)}|"
    return (
        Payment.query.filter(
            Payment.company_id == int(company_id),
            Payment.provider == "mercadopago_ai_order",
            Payment.external_reference.like(prefix + "%"),
        )
        .order_by(Payment.id.desc())
        .first()
    )


def _ai_order_conversation_id(payment) -> int | None:
    """Extract the conversation ID from any position in an AI-order reference."""
    external_reference = str(getattr(payment, "external_reference", "") or "")
    match = re.search(r"(?:^|\|)conversation_id:(\d+)(?:\||$)", external_reference)
    return int(match.group(1)) if match else None


def _ai_order_conversation(company_id: int, quote_id: int, payment=None):
    """Resolve the tenant-scoped conversation that originated an AI order."""
    payment = payment or _ai_order_payment(company_id, quote_id)
    conversation_id = _ai_order_conversation_id(payment)
    if conversation_id is None:
        return None
    query = Conversation.query.filter_by(
        id=conversation_id,
        company_id=int(company_id),
    )
    return _scope_vendor_query_to_active_branch(query, Conversation).first()


def _ai_order_channel(company_id: int, quote_id: int, payment=None) -> str:
    """Resolve the real channel that created an AI order without mislabeling tenants."""
    payment = payment or _ai_order_payment(company_id, quote_id)
    conversation_id = _ai_order_conversation_id(payment)
    if conversation_id is None:
        # Older AI orders did not persist the conversation ID and were created
        # through the original public webchat flow.
        return "webchat"

    conversation_query = Conversation.query.filter_by(
        id=conversation_id,
        company_id=int(company_id),
    )
    conversation = _scope_vendor_query_to_active_branch(conversation_query, Conversation).first()
    if conversation is None:
        # An explicit but unresolved conversation must not be silently labeled
        # Webchat: it may be stale data or an attempt to reference another tenant.
        return "unknown"
    return str(conversation.channel or "unknown").strip().lower() or "unknown"


def _ai_order_channel_meta(channel: str) -> dict:
    """Return safe presentation metadata for an AI order channel."""
    channel = str(channel or "unknown").strip().lower()
    labels = {
        "webchat": ("Webchat", "bi-globe2"),
        "whatsapp": ("WhatsApp", "bi-whatsapp"),
        "telegram": ("Telegram", "bi-telegram"),
        "instagram": ("Instagram", "bi-instagram"),
        "sms": ("SMS", "bi-chat-dots"),
        "email": ("Email", "bi-envelope"),
    }
    label, icon = labels.get(channel, (channel.replace("_", " ").title() or "Canal", "bi-broadcast"))
    return {"key": channel, "label": label, "icon": icon}


def _ai_order_row(company_id: int, quote):
    payment = _ai_order_payment(company_id, quote.id)
    conversation = _ai_order_conversation(company_id, quote.id, payment=payment)
    payment_status = str(getattr(payment, "status", "pending") or "pending").lower()
    delivery_for_status = getattr(quote, "delivery", None)
    if getattr(quote, "converted_sale_id", None):
        order_key, order_label, order_badge = "confirmed", "Confirmado · venta manual", "text-bg-success"
    elif (
        delivery_for_status is not None
        and getattr(delivery_for_status, "method", "retiro") == "envio"
        and getattr(delivery_for_status, "shipping_status", "confirmed") == "pending"
    ):
        order_key, order_label, order_badge = "shipping_pending", "Esperando cotización de envío", "text-bg-warning"
    elif payment_status == "approved":
        order_key, order_label, order_badge = "paid", "Pagado · pendiente de venta", "text-bg-warning"
    elif payment_status in {"pending", "in_process", "authorized", ""}:
        order_key, order_label, order_badge = "pending", "Esperando pago", "text-bg-warning"
    else:
        order_key, order_label, order_badge = "problem", "Incidencia de pago", "text-bg-danger"
    payment_labels = {
        "approved": ("Pagado", "text-bg-success"),
        "pending": ("Pendiente", "text-bg-warning"),
        "in_process": ("En proceso", "text-bg-info"),
        "authorized": ("Autorizado", "text-bg-info"),
        "rejected": ("Rechazado", "text-bg-danger"),
        "cancelled": ("Cancelado", "text-bg-danger"),
        "canceled": ("Cancelado", "text-bg-danger"),
        "refunded": ("Reembolsado", "text-bg-secondary"),
        "charged_back": ("Contracargo", "text-bg-danger"),
    }
    if (
        getattr(quote, "converted_sale_id", None)
        and payment_status not in {"approved", "paid", "succeeded", "refunded", "charged_back"}
    ):
        # The online checkout is closed when the quote is converted directly from
        # the cart into a sale. Its cancelled payment record must not make the
        # successfully converted order look cancelled in Pedidos IA.
        payment_label, payment_badge = "Cerrado por venta manual", "text-bg-success"
    else:
        payment_label, payment_badge = payment_labels.get(payment_status, (payment_status.replace("_", " ").title(), "text-bg-secondary"))
    client = getattr(quote, "client", None)
    channel = _ai_order_channel(company_id, quote.id, payment)
    channel_meta = _ai_order_channel_meta(channel)
    attention = {}
    if conversation is not None:
        raw_attention = _metadata(conversation).get("ai_attention")
        attention = dict(raw_attention) if isinstance(raw_attention, dict) else {}
    from app import Company
    company = Company.query.filter_by(id=int(company_id)).first()
    vendor_options = (
        get_vendor_options(company, conversation.branch_id)
        if conversation is not None
        else get_vendor_options(company)
    )
    attention_status = str(attention.get("status") or "").strip().lower()
    if attention_status == "human":
        attention_key, attention_label, attention_badge = "human", "Atención humana", "text-bg-danger"
    elif attention_status == "resolved":
        attention_key, attention_label, attention_badge = "resolved", "Atención resuelta", "text-bg-success"
    elif vendor_options.get("can_follow_up") and channel == "whatsapp":
        attention_key, attention_label, attention_badge = "followup", "Seguimiento automático", "text-bg-info"
    else:
        attention_key, attention_label, attention_badge = "manual", "Seguimiento manual", "text-bg-secondary"
    return {
        "quote_id": quote.id,
        "conversation_id": conversation.id if conversation is not None else None,
        "number": quote.number or f"P-{quote.id:06d}",
        "customer_name": getattr(client, "name", None) or getattr(quote, "consumer_name", None) or "Consumidor final",
        "customer_phone": getattr(client, "whatsapp", None) or getattr(client, "phone", None) or "",
        "total": float(quote.total_amount or 0),
        "currency": quote.currency or "ARS",
        "line_count": len(getattr(quote, "items", []) or []),
        "payment_status": payment_status,
        "payment_label": payment_label,
        "payment_badge": payment_badge,
        "payment_id": getattr(payment, "payment_id", None) if payment else None,
        "paid_at": getattr(payment, "paid_at", None) if payment else None,
        "order_key": order_key,
        "order_label": order_label,
        "order_badge": order_badge,
        "sale_id": quote.converted_sale_id,
        "created_at": quote.date or quote.created_at,
        "client_id": getattr(quote, "client_id", None),
        "channel": channel_meta["key"],
        "channel_label": channel_meta["label"],
        "channel_icon": channel_meta["icon"],
        "conversation_id": conversation.id if conversation is not None else None,
        "attention": {
            "key": attention_key,
            "label": attention_label,
            "status": attention_status or "active",
            "reason": str(attention.get("reason") or "").strip(),
            "requested_at": attention.get("requested_at"),
            "resolved_at": attention.get("resolved_at"),
            "auto_followup_enabled": bool(vendor_options.get("can_follow_up")),
            "auto_followup_supported": channel == "whatsapp",
        },
        "delivery": {
            "method": getattr(delivery_for_status, "method", "retiro") if delivery_for_status else "retiro",
            "recipient_name": getattr(getattr(quote, "delivery", None), "recipient_name", "") if getattr(quote, "delivery", None) else "",
            "phone": getattr(getattr(quote, "delivery", None), "phone", "") if getattr(quote, "delivery", None) else "",
            "address": getattr(getattr(quote, "delivery", None), "address", "") if getattr(quote, "delivery", None) else "",
            "city": getattr(getattr(quote, "delivery", None), "city", "") if getattr(quote, "delivery", None) else "",
            "province": getattr(getattr(quote, "delivery", None), "province", "") if getattr(quote, "delivery", None) else "",
            "postal_code": getattr(getattr(quote, "delivery", None), "postal_code", "") if getattr(quote, "delivery", None) else "",
            "reference": getattr(getattr(quote, "delivery", None), "reference", "") if getattr(quote, "delivery", None) else "",
            "notes": getattr(getattr(quote, "delivery", None), "notes", "") if getattr(quote, "delivery", None) else "",
            "shipping_cost": float(getattr(getattr(quote, "delivery", None), "shipping_cost", 0) or 0) if getattr(quote, "delivery", None) else 0.0,
            "shipping_rate": float(getattr(getattr(quote, "delivery", None), "shipping_rate", 0) or 0) if getattr(quote, "delivery", None) else 0.0,
            "shipping_status": getattr(getattr(quote, "delivery", None), "shipping_status", "confirmed") if getattr(quote, "delivery", None) else "not_required",
            "shipping_source": getattr(getattr(quote, "delivery", None), "shipping_source", "manual") if getattr(quote, "delivery", None) else "none",
            "shipping_confirmed_by_user_id": getattr(getattr(quote, "delivery", None), "shipping_confirmed_by_user_id", None) if getattr(quote, "delivery", None) else None,
            "shipping_confirmed_at": getattr(getattr(quote, "delivery", None), "shipping_confirmed_at", None) if getattr(quote, "delivery", None) else None,
            "pickup_status": getattr(getattr(quote, "delivery", None), "pickup_status", None) if getattr(quote, "delivery", None) else None,
            "picked_up_at": getattr(getattr(quote, "delivery", None), "picked_up_at", None) if getattr(quote, "delivery", None) else None,
            "picked_up_at_local": format_local_datetime(getattr(delivery_for_status, "picked_up_at", None), getattr(company, "timezone", None), "%d/%m/%Y %H:%M") if delivery_for_status and getattr(delivery_for_status, "picked_up_at", None) else "",
            "picked_up_by": getattr(getattr(getattr(quote, "delivery", None), "picked_up_by", None), "name", None) if getattr(quote, "delivery", None) else None,
        },
    }


@bp.get("/pedidos-ia")
@login_required
def ai_orders():
    company_id = get_current_company_id()
    if not company_id or getattr(current_user, "role", None) not in {"admin", "user"}:
        abort(403)
    from app import Quote
    quotes = (
        _tenant_ai_order_query(company_id)
        .order_by(Quote.date.desc(), Quote.id.desc())
        .all()
    )
    all_rows = [_ai_order_row(company_id, quote) for quote in quotes]
    selected_status = (request.args.get("status") or "").strip().lower()
    allowed_filters = {"pending", "shipping_pending", "paid", "confirmed", "problem", "human", "pickup_pending", "picked_up"}
    rows = [
        row for row in all_rows
        if not selected_status
        or selected_status not in allowed_filters
        or (selected_status == "shipping_pending" and row.get("delivery", {}).get("shipping_status") == "pending")
        or (selected_status == "human" and row.get("attention", {}).get("key") == "human")
        or (selected_status == "pickup_pending" and row.get("delivery", {}).get("method") != "envio" and row.get("sale_id") and row.get("delivery", {}).get("pickup_status") in {"pending", "partial"})
        or (selected_status == "picked_up" and row.get("delivery", {}).get("pickup_status") == "picked_up")
        or (selected_status not in {"shipping_pending", "human", "pickup_pending", "picked_up"} and row["order_key"] == selected_status)
    ]
    channel_keys = []
    for row in all_rows:
        key = row.get("channel") or "unknown"
        if key not in channel_keys:
            channel_keys.append(key)
    channel_labels = [_ai_order_channel_meta(key)["label"] for key in channel_keys]
    summary = {
        "total": len(all_rows),
        "pending": sum(1 for row in all_rows if row["order_key"] == "pending"),
        "shipping_pending": sum(1 for row in all_rows if row.get("delivery", {}).get("shipping_status") == "pending"),
        "paid": sum(1 for row in all_rows if row["payment_status"] == "approved"),
        "confirmed": sum(1 for row in all_rows if row["order_key"] == "confirmed"),
        "pickup_pending": sum(1 for row in all_rows if row.get("delivery", {}).get("method") != "envio" and row.get("sale_id") and row.get("delivery", {}).get("pickup_status") in {"pending", "partial"}),
        "picked_up": sum(1 for row in all_rows if row.get("delivery", {}).get("pickup_status") == "picked_up"),
        "human_attention": sum(1 for row in all_rows if row.get("attention", {}).get("key") == "human"),
        "channel_keys": channel_keys,
        "channel_labels": channel_labels,
        "channel_label": channel_labels[0] if len(channel_labels) == 1 and channel_labels else ("Varios canales" if channel_labels else "Webchat"),
        "channel_icon": _ai_order_channel_meta(channel_keys[0])["icon"] if len(channel_keys) == 1 else "bi-broadcast",
    }
    page = max(1, request.args.get("page", 1, type=int) or 1)
    per_page = 25
    total_filtered = len(rows)
    total_pages = max(1, (total_filtered + per_page - 1) // per_page)
    page = min(page, total_pages)
    page_rows = rows[(page - 1) * per_page: page * per_page]
    pagination = {
        "page": page, "per_page": per_page, "total": total_filtered,
        "total_pages": total_pages, "has_prev": page > 1, "has_next": page < total_pages,
    }
    return render_template(
        "ai_agent/orders.html", orders=page_rows, summary=summary,
        selected_status=selected_status if selected_status in allowed_filters else "",
        pagination=pagination,
    )


def _tenant_vendor_whatsapp_conversation(company_id: int, conversation_id: int, *, lock: bool = False):
    """Resolve only this tenant's Vendedor IA WhatsApp conversation."""
    agent = choose_agent(int(company_id), channel="whatsapp")
    query = db.session.query(Conversation).filter_by(
        id=int(conversation_id),
        company_id=int(company_id),
        agent_id=int(agent.id),
        channel="whatsapp",
    )
    query = _scope_vendor_query_to_active_branch(query, Conversation)
    if lock:
        query = query.with_for_update()
    return query.first()


def _tenant_attention_actor():
    company_id = get_current_company_id()
    if not company_id or getattr(current_user, "role", None) not in {"admin", "user"}:
        abort(403)
    from app import Company
    company = Company.query.filter_by(id=int(company_id), active=True).first()
    if company is None:
        abort(404)
    if getattr(current_user, "role", None) == "user":
        _active_employee_branch_id()
    return int(company_id), company



@bp.post("/pedidos-ia/<int:quote_id>/retirar-item")
@login_required
def ai_order_mark_item_picked_up(quote_id: int):
    """Record one line quantity from an AI-originated quote."""
    company_id, _company = _tenant_attention_actor()
    quote = _tenant_ai_order_query(company_id, quote_id).first()
    if quote is None:
        abort(404)
    item_id = request.form.get("quote_item_id", type=int)
    quantity = request.form.get("quantity", type=str)
    note = request.form.get("note", type=str) or ""
    if not item_id:
        flash("Seleccioná un producto del pedido.", "warning")
        return redirect(url_for("whatsapp_agent.ai_order_detail", quote_id=quote.id))
    from app import AuditLog
    from services.quote_pickup_service import register_item_pickup
    from stockarmobile.audit import record_audit_entry
    try:
        event, status = register_item_pickup(
            company_id=int(company_id), quote_id=int(quote.id),
            quote_item_id=item_id, quantity=quantity, actor_user_id=int(current_user.id), note=note,
            commit=False,
        )
    except LookupError:
        db.session.rollback()
        abort(404)
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "warning")
        return redirect(url_for("whatsapp_agent.ai_order_detail", quote_id=quote.id))
    except Exception:
        db.session.rollback()
        raise
    success_flash = ("success", "Retiro parcial/por producto registrado. Venta, pago y stock no se alteraron.")
    flashed = False
    try:
        record_audit_entry(
            db.session, AuditLog, get_current_company_id,
            action="ai_quote_item_pickup", entity="quote", entity_id=quote.id,
            detail=f"Retiro de {event.quantity} unidades del renglón #{item_id}; estado {status}",
            ip_address=request.remote_addr,
        )
        response = redirect(url_for("whatsapp_agent.ai_order_detail", quote_id=quote.id))
        flash(success_flash[1], success_flash[0])
        flashed = True
        db.session.commit()
    except Exception:
        db.session.rollback()
        if flashed:
            flashes = session.get("_flashes", [])
            if flashes and flashes[-1] == success_flash:
                session["_flashes"] = flashes[:-1]
        raise
    return response


@bp.post("/pedidos-ia/<int:quote_id>/retirar")
@login_required
def ai_order_mark_picked_up(quote_id: int):
    """Quick action: record all remaining quote quantities as picked up."""
    company_id, _company = _tenant_attention_actor()
    quote = _tenant_ai_order_query(company_id, quote_id).with_for_update().first()
    if quote is None:
        abort(404)
    from app import AuditLog
    from services.quote_pickup_service import register_all_remaining_pickup
    from stockarmobile.audit import record_audit_entry
    try:
        changed, _status = register_all_remaining_pickup(
            company_id=int(company_id), quote_id=int(quote.id), actor_user_id=int(current_user.id),
            note="Retiro completo registrado desde la acción rápida de Pedidos IA.",
            commit=False,
        )
    except LookupError:
        db.session.rollback()
        abort(404)
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "warning")
        return redirect(url_for("whatsapp_agent.ai_order_detail", quote_id=quote.id))
    except Exception:
        db.session.rollback()
        raise
    success_flash = (
        ("success", "Se registraron todas las cantidades pendientes del retiro.")
        if changed else ("info", "No quedaban cantidades pendientes; no se duplicó ningún retiro.")
    )
    flashed = False
    try:
        if changed:
            record_audit_entry(
                db.session, AuditLog, get_current_company_id,
                action="ai_quote_pickup_all", entity="quote", entity_id=quote.id,
                detail=f"Retiro total rápido; renglones registrados: {changed}",
                ip_address=request.remote_addr,
            )
        response = redirect(url_for("whatsapp_agent.ai_order_detail", quote_id=quote.id))
        flash(success_flash[1], success_flash[0])
        flashed = True
        db.session.commit()
    except Exception:
        db.session.rollback()
        if flashed:
            flashes = session.get("_flashes", [])
            if flashes and flashes[-1] == success_flash:
                session["_flashes"] = flashes[:-1]
        raise
    return response


@bp.get("/pedidos-ia/atencion-whatsapp")
@login_required
def ai_whatsapp_attention():
    company_id, company = _tenant_attention_actor()
    agent = choose_agent(company_id, channel="whatsapp")
    query_text = str(request.args.get("q") or "").strip().lower()
    state = str(request.args.get("state") or "all").strip().lower()
    if state not in {"all", "pending", "human", "ai", "resolved"}:
        state = "pending"

    conversations = (
        _scope_vendor_query_to_active_branch(
            db.session.query(Conversation).filter_by(
                company_id=company_id, agent_id=int(agent.id), channel="whatsapp"
            ), Conversation,
        )
        .order_by(Conversation.updated_at.desc(), Conversation.id.desc()).all()
    )
    all_rows = []
    for conversation in conversations:
        attention = attention_for(conversation)
        latest = (
            ConversationMessage.query
            .filter_by(company_id=company_id, conversation_id=int(conversation.id))
            .order_by(ConversationMessage.id.desc())
            .first()
        )
        phone = str(conversation.external_conversation_id or "").strip()
        latest_text = str(getattr(latest, "content", "") or "")
        if query_text and query_text not in phone.lower() and query_text not in latest_text.lower():
            continue
        all_rows.append({
            "conversation_id": conversation.id,
            "phone": phone or "Sin número",
            "attention": attention,
            "latest_text": latest_text,
            "latest_sender_type": str(getattr(latest, "sender_type", "") or ""),
            "latest_at": getattr(latest, "created_at", None),
            "updated_at": getattr(conversation, "updated_at", None),
        })

    counts = {
        "all": len(all_rows),
        "pending": sum(1 for row in all_rows if row["attention"]["pending"]),
        "human": sum(1 for row in all_rows if row["attention"]["status"] == "human"),
        "ai": sum(1 for row in all_rows if row["attention"]["status"] == "ai"),
        "resolved": sum(1 for row in all_rows if row["attention"]["status"] == "resolved"),
    }
    if state == "pending":
        rows = [row for row in all_rows if row["attention"]["pending"]]
    elif state == "human":
        rows = [row for row in all_rows if row["attention"]["status"] == "human"]
    elif state in {"ai", "resolved"}:
        rows = [row for row in all_rows if row["attention"]["status"] == state]
    else:
        rows = all_rows

    page = max(1, request.args.get("page", 1, type=int) or 1)
    per_page = 30
    rows_total = len(rows)
    pages_total = max(1, (rows_total + per_page - 1) // per_page)
    page = min(page, pages_total)
    rows_for_page = rows[(page - 1) * per_page: page * per_page]
    pagination = {
        "page": page, "per_page": per_page, "total": rows_total,
        "total_pages": pages_total, "has_prev": page > 1, "has_next": page < pages_total,
    }

    selected = None
    selected_view = None
    selected_id = request.args.get("conversation_id", type=int)
    if selected_id:
        selected = _tenant_vendor_whatsapp_conversation(company_id, selected_id)
    if selected is None:
        preferred = next((row for row in rows_for_page if row["attention"]["pending"]), None) or (rows_for_page[0] if rows_for_page else None)
        if preferred:
            selected = _tenant_vendor_whatsapp_conversation(company_id, preferred["conversation_id"])
    if selected is not None:
        message_rows = (
            ConversationMessage.query
            .filter_by(company_id=company_id, conversation_id=int(selected.id))
            .order_by(ConversationMessage.id.desc())
            .limit(300)
            .all()
        )
        selected_view = {
            "conversation_id": selected.id,
            "phone": str(selected.external_conversation_id or "").strip(),
            "attention": attention_for(selected),
            "updated_at": selected.updated_at,
            "messages": list(reversed(message_rows)),
        }

    return render_template(
        "ai_agent/whatsapp_attention.html",
        company=company,
        rows=rows_for_page,
        selected=selected_view,
        q=query_text,
        state=state,
        counts=counts,
        message_limit=300,
        pagination=pagination,
    )


@bp.post("/pedidos-ia/atencion-whatsapp/<int:conversation_id>/action")
@login_required
def ai_whatsapp_attention_action(conversation_id: int):
    company_id, _company = _tenant_attention_actor()
    conversation = _tenant_vendor_whatsapp_conversation(company_id, conversation_id, lock=True)
    if conversation is None:
        abort(404)

    action = str(request.form.get("action") or "").strip().lower()
    attention = attention_for(conversation)
    taken_by = attention.get("taken_by_user_id")
    if attention["status"] == "human" and taken_by and int(taken_by) != int(current_user.id):
        flash("La conversación ya está asignada a otro operador.", "warning")
        return redirect(url_for("whatsapp_agent.ai_whatsapp_attention", conversation_id=conversation.id, state="human"))
    if (
        attention["status"] == "human"
        and action in {"resolve", "resume_ai"}
        and int(taken_by or 0) != int(current_user.id)
    ):
        flash("Tomá la conversación antes de cerrar la atención o devolver el control a la IA.", "warning")
        return redirect(url_for("whatsapp_agent.ai_whatsapp_attention", conversation_id=conversation.id, state="human"))

    from app import record_audit
    if action == "take":
        try:
            set_attention(
                conversation,
                status="human",
                user_id=int(current_user.id),
                reason=attention.get("reason") or "Tomada desde Atención WhatsApp de Pedidos IA.",
            )
        except PermissionError:
            db.session.rollback()
            flash("La conversación ya está asignada a otro operador.", "warning")
            return redirect(url_for("whatsapp_agent.ai_whatsapp_attention", conversation_id=conversation.id, state="human"))
        message = "Conversación tomada. El Vendedor IA queda pausado para este cliente."
        audit_action = "vendor_whatsapp_take_human"
    elif action == "resolve":
        if attention["status"] != "human":
            flash("La conversación no está bajo atención humana.", "warning")
            return redirect(url_for("whatsapp_agent.ai_whatsapp_attention", conversation_id=conversation.id))
        set_attention(conversation, status="resolved", user_id=int(current_user.id))
        message = "Atención humana marcada como resuelta."
        audit_action = "vendor_whatsapp_resolve_human"
    elif action == "resume_ai":
        resume_ai(conversation, user_id=int(current_user.id))
        message = "Vendedor IA reanudado para esta conversación."
        audit_action = "vendor_whatsapp_resume_ai"
    else:
        abort(400)

    record_audit(
        action=audit_action,
        entity="conversation",
        entity_id=conversation.id,
        company_id=company_id,
        detail=message,
        user_id=current_user.id,
        ip_address=request.remote_addr,
    )
    db.session.commit()
    return_state = "human" if action != "resume_ai" else "all"
    flash(message, "success")
    return redirect(url_for("whatsapp_agent.ai_whatsapp_attention", conversation_id=conversation.id, state=return_state))


@bp.post("/pedidos-ia/atencion-whatsapp/<int:conversation_id>/mensaje")
@login_required
def ai_whatsapp_attention_message(conversation_id: int):
    company_id, company = _tenant_attention_actor()
    conversation = _tenant_vendor_whatsapp_conversation(company_id, conversation_id, lock=True)
    if conversation is None:
        abort(404)

    attention = attention_for(conversation)
    if attention["status"] != "human":
        flash("Tomá la conversación antes de enviar un mensaje humano.", "warning")
        return redirect(url_for("whatsapp_agent.ai_whatsapp_attention", conversation_id=conversation.id))
    if int(attention.get("taken_by_user_id") or 0) != int(current_user.id):
        flash("Tomá la conversación antes de responder. Si ya está asignada, debe responder el operador responsable.", "warning")
        return redirect(url_for("whatsapp_agent.ai_whatsapp_attention", conversation_id=conversation.id, state="human"))

    body = str(request.form.get("body") or "").strip()
    recipient = str(conversation.external_conversation_id or "").strip()
    recipient_digits = "".join(character for character in recipient if character.isdigit())
    if not body:
        flash("Escribí un mensaje antes de enviarlo.", "warning")
        return redirect(url_for("whatsapp_agent.ai_whatsapp_attention", conversation_id=conversation.id))
    if len(body) > 4096:
        flash("El mensaje no puede superar los 4096 caracteres.", "warning")
        return redirect(url_for("whatsapp_agent.ai_whatsapp_attention", conversation_id=conversation.id))
    if not recipient_digits:
        flash("La conversación no tiene un número de WhatsApp válido.", "danger")
        return redirect(url_for("whatsapp_agent.ai_whatsapp_attention", conversation_id=conversation.id))

    connection = get_whatsapp_connection(company, branch_id=conversation.branch_id)
    if not connection.get("enabled") or not connection.get("phone_number_id") or not connection.get("access_token"):
        flash("WhatsApp no está conectado o habilitado para este comercio.", "danger")
        return redirect(url_for("whatsapp_agent.ai_whatsapp_attention", conversation_id=conversation.id))

    try:
        if conversation.branch_id is not None:
            result = WhatsAppService.send_text(
                company, to=recipient, body=body, branch_id=conversation.branch_id
            )
        else:
            result = WhatsAppService.send_text(company, to=recipient, body=body)
        messages = result.get("messages") if isinstance(result, dict) else None
        provider_message_id = ""
        if isinstance(messages, list) and messages and isinstance(messages[0], dict):
            provider_message_id = str(messages[0].get("id") or "").strip()

        now = utcnow_naive()
        outgoing = ConversationMessage(
            company_id=company_id,
            conversation_id=conversation.id,
            sender_type="human",
            sender_id=int(current_user.id),
            role="assistant",
            content=body,
            content_type="text",
            external_message_id=(f"human:{provider_message_id}" if provider_message_id else f"human:{uuid.uuid4().hex}")[:255],
            metadata_json={
                "channel": "whatsapp",
                "human_operator": True,
                "human_operator_user_id": int(current_user.id),
                "whatsapp_delivery": {
                    "status": "accepted",
                    "accepted_at": now.isoformat(),
                    "provider_message_id": provider_message_id,
                },
            },
        )
        db.session.add(outgoing)
        metadata = conversation_metadata(conversation)
        current_attention = metadata.get("ai_attention")
        current_attention = dict(current_attention) if isinstance(current_attention, dict) else {}
        current_attention.update({
            "status": "human",
            "taken_by_user_id": int(current_user.id),
            "taken_at": current_attention.get("taken_at") or now.isoformat(),
            "last_human_message_at": now.isoformat(),
        })
        metadata["ai_attention"] = current_attention
        conversation.metadata_json = metadata
        conversation.updated_at = now

        from app import record_audit
        record_audit(
            action="vendor_whatsapp_human_message",
            entity="conversation",
            entity_id=conversation.id,
            company_id=company_id,
            detail="Mensaje humano enviado por el panel de Atención WhatsApp.",
            user_id=current_user.id,
            ip_address=request.remote_addr,
        )
        db.session.commit()
        flash("Mensaje aceptado por WhatsApp y registrado en la conversación.", "success")
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "No se pudo enviar mensaje humano por WhatsApp company_id=%s conversation_id=%s user_id=%s",
            company_id,
            conversation_id,
            current_user.id,
        )
        flash("No se pudo enviar el mensaje. Revisá la conexión de WhatsApp y volvé a intentar.", "danger")
    return redirect(url_for("whatsapp_agent.ai_whatsapp_attention", conversation_id=conversation_id, state="human"))


@bp.post("/pedidos-ia/<int:quote_id>/shipping")
@company_admin_required
def ai_order_shipping(quote_id: int):
    company_id = get_current_company_id()
    if not company_id:
        abort(403)
    raw_cost = str(request.form.get("shipping_cost") or "").strip().replace(",", ".")
    try:
        from decimal import Decimal, InvalidOperation
        cost = Decimal(raw_cost)
    except (InvalidOperation, ValueError):
        flash("Ingresá un costo de envío válido.", "danger")
        return redirect(url_for("whatsapp_agent.ai_order_detail", quote_id=quote_id))
    quote = _tenant_ai_order_query(company_id, quote_id).first()
    if quote is None:
        abort(404)
    try:
        result = VendorOrderService.set_shipping_cost_and_generate_payment(
            company_id=int(company_id),
            quote_id=int(quote_id),
            shipping_cost=cost,
            user_id=int(current_user.id),
        )
        conversation_id = VendorOrderService._conversation_id_for_quote(
            company_id=int(company_id),
            quote_id=int(quote_id),
        )
        if conversation_id and result.get("payment_url"):
            conversation = Conversation.query.filter_by(
                id=int(conversation_id),
                company_id=int(company_id),
            ).first()
            if conversation is not None and str(conversation.channel or "").lower() == "whatsapp":
                total_text = "{:.2f}".format(float(result.get("total") or 0))
                body = (
                    "✅ Tu pedido "
                    + str(result.get("quote_number") or "IA")
                    + " ya tiene el envío confirmado. Total final: $"
                    + total_text
                    + " ARS. Pagalo acá: "
                    + str(result.get("payment_url") or "")
                )
                try:
                    WhatsAppService.send_text(
                        conversation.company,
                        to=str(conversation.external_conversation_id or "").strip(),
                        body=body,
                        branch_id=conversation.branch_id,
                    )
                except Exception:
                    current_app.logger.exception(
                        "No se pudo enviar automáticamente el link de pago por WhatsApp quote_id=%s",
                        quote_id,
                    )
        flash("Costo de envío confirmado. El enlace de cobro quedó generado.", "success")
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    except Exception:
        db.session.rollback()
        current_app.logger.exception("No se pudo confirmar el costo de envío quote_id=%s", quote_id)
        flash("No se pudo confirmar el costo de envío. Revisá el pedido y volvé a intentar.", "danger")
    return redirect(url_for("whatsapp_agent.ai_order_detail", quote_id=quote_id))


@bp.post("/pedidos-ia/<int:quote_id>/attention")
@company_admin_required
def ai_order_attention(quote_id: int):
    company_id = get_current_company_id()
    if not company_id:
        abort(403)
    from app import Quote, record_audit

    quote = _tenant_ai_order_query(company_id, quote_id).first()
    if quote is None:
        abort(404)

    conversation = _ai_order_conversation(int(company_id), int(quote.id))
    if conversation is None:
        flash("No encuentro la conversación asociada a este pedido.", "warning")
        return redirect(url_for("whatsapp_agent.ai_order_detail", quote_id=quote.id))

    action = str(request.form.get("action") or "").strip().lower()
    metadata = _metadata(conversation)
    current = metadata.get("ai_attention")
    current = dict(current) if isinstance(current, dict) else {}
    now = utcnow_naive().isoformat()

    if action == "request_human":
        reason = str(request.form.get("reason") or "").strip()[:500]
        metadata["ai_attention"] = {
            "status": "human",
            "reason": reason or "Atención solicitada desde Pedidos IA.",
            "requested_at": now,
            "requested_by_user_id": int(current_user.id),
        }
        for item in metadata.get("ai_outbox") or []:
            if isinstance(item, dict) and str(item.get("status") or "pending") == "pending":
                item["status"] = "blocked"
                item["blocked_at"] = now
                item["error"] = "Atención humana solicitada."
        flash("Pedido marcado para atención humana.", "success")
    elif action == "resolve":
        metadata["ai_attention"] = {
            **current,
            "status": "resolved",
            "resolved_at": now,
            "resolved_by_user_id": int(current_user.id),
        }
        for item in metadata.get("ai_outbox") or []:
            if isinstance(item, dict) and str(item.get("status") or "pending") == "pending":
                item["status"] = "blocked"
                item["blocked_at"] = now
                item["error"] = "Atención humana cerrada; reanudación IA pendiente de acción."
        flash("Atención humana marcada como resuelta.", "success")
    elif action == "resume_ai":
        metadata.pop("ai_attention", None)
        flash("Seguimiento IA restablecido para esta conversación.", "success")
    else:
        abort(400)

    _set_metadata(conversation, metadata)
    record_audit(
        action=f"ai_order_attention_{action}",
        entity="quote",
        entity_id=quote.id,
        detail=f"Atención de pedido IA: {action}",
        ip_address=request.remote_addr,
    )
    db.session.commit()
    return redirect(url_for("whatsapp_agent.ai_order_detail", quote_id=quote.id))


@bp.get("/pedidos-ia/<int:quote_id>")
@login_required
def ai_order_detail(quote_id: int):
    company_id = get_current_company_id()
    if not company_id or getattr(current_user, "role", None) not in {"admin", "user"}:
        abort(403)
    from app import Quote
    quote = _tenant_ai_order_query(company_id, quote_id).first()
    if quote is None:
        abort(404)
    from services.quote_pickup_service import pickup_rows_for_quote
    pickup_summary = pickup_rows_for_quote(quote)
    return render_template(
        "ai_agent/order_detail.html",
        order=_ai_order_row(company_id, quote),
        quote=quote,
        items=list(getattr(quote, "items", []) or []),
        payment=_ai_order_payment(company_id, quote.id),
        pickup_summary=pickup_summary,
        pickup_by_item={row["item_id"]: row for row in pickup_summary["rows"]},
    )


@bp.route("/api/whatsapp/webhook", methods=["GET", "POST"])
@csrf.exempt
def webhook():
    if request.method == "GET":
        mode = request.args.get("hub.mode")
        token = request.args.get("hub.verify_token")
        challenge = request.args.get("hub.challenge")
        expected = os.getenv("WHATSAPP_VERIFY_TOKEN", "")
        if mode == "subscribe" and expected and hmac.compare_digest(str(token or ""), expected):
            return challenge or "", 200
        return "Forbidden", 403

    raw = request.get_data(cache=True) or b""
    if not _verify_signature(raw):
        return jsonify({"success": False, "error": "invalid_signature"}), 401
    payload = request.get_json(silent=True) or {}
    processed, errors = 0, []
    retryable_errors = False
    try:
        statuses = list(_extract_statuses(payload))
        _record_commercial_campaign_status(statuses)
        _record_tenant_campaign_status(statuses)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Commercial WhatsApp campaign status processing failed")
        errors.append({"error": "commercial_campaign_status_internal_error"})
        retryable_errors = True

    for phone_number_id, sender, external_id, text, context_message_id, message_type in _extract_messages(payload):
        try:
            if _is_whatsapp_opt_out(text):
                if is_commercial_phone_number_id(phone_number_id):
                    saas_opted_out = _process_shared_saas_campaign_opt_out(
                        phone_number_id=phone_number_id,
                        sender=sender,
                    )
                    tenant_opted_out = _process_shared_tenant_campaign_reply(
                        phone_number_id=phone_number_id,
                        sender=sender,
                        external_id=external_id,
                        text=text,
                        context_message_id=context_message_id,
                        message_type=message_type,
                    )
                    if not saas_opted_out and not tenant_opted_out:
                        current_app.logger.info(
                            "WhatsApp opt-out received without a uniquely attributable campaign; message_id=%s",
                            external_id,
                        )
                    processed += 1
                    continue
                # Merchant-owned Vendedor IA numbers handle BAJA only when
                # the inbound sender can be tied to one of that tenant's sends.
                if _process_shared_tenant_campaign_reply(
                    phone_number_id=phone_number_id,
                    sender=sender,
                    external_id=external_id,
                    text=text,
                    context_message_id=context_message_id,
                    message_type=message_type,
                ):
                    processed += 1
                    continue
            if is_commercial_phone_number_id(phone_number_id):
                try:
                    if _process_shared_tenant_campaign_reply(
                        phone_number_id=phone_number_id,
                        sender=sender,
                        external_id=external_id,
                        text=text,
                        context_message_id=context_message_id,
                        message_type=message_type,
                    ):
                        processed += 1
                        continue
                    commercial_result = process_commercial_message(
                        phone_number_id=phone_number_id,
                        sender=sender,
                        external_id=external_id,
                        text=text,
                    )
                    if commercial_result.get("status") in {"completed", "duplicate"}:
                        processed += 1
                except Exception:
                    db.session.rollback()
                    current_app.logger.exception(
                        "Commercial WhatsApp agent error external_message_id=%s",
                        external_id,
                    )
                    errors.append({"external_message_id": external_id, "error": "commercial_internal_error"})
                    retryable_errors = True
                continue

            try:
                if _process_shared_tenant_campaign_reply(
                    phone_number_id=phone_number_id,
                    sender=sender,
                    external_id=external_id,
                    text=text,
                    context_message_id=context_message_id,
                    message_type=message_type,
                ):
                    processed += 1
                    continue
            except Exception:
                db.session.rollback()
                current_app.logger.exception(
                    "Tenant WhatsApp campaign reply routing failed external_message_id=%s",
                    external_id,
                )
                errors.append({"external_message_id": external_id, "error": "tenant_campaign_reply_internal_error"})
                retryable_errors = True
                continue

            company, whatsapp_branch = company_branch_for_whatsapp_phone_id(phone_number_id)
            if company is None or whatsapp_branch is None:
                errors.append({"external_message_id": external_id, "error": "company_or_branch_not_configured"})
                continue

            connection = get_whatsapp_connection(company, branch_id=whatsapp_branch.id)
            if not connection["enabled"]:
                continue

            # A WhatsApp phone number is permanently routed to its configured
            # branch. The same customer's number may have a separate chat/cart
            # with another branch's phone number.
            conversation = _get_or_create_conversation(company.id, sender, branch_id=whatsapp_branch.id)
            duplicate = db.session.query(ConversationMessage).filter(
                ConversationMessage.company_id == company.id,
                ConversationMessage.conversation_id == conversation.id,
                ConversationMessage.external_message_id == external_id,
                ConversationMessage.role == "user",
            ).first()
            attention = attention_for(conversation)

            # Human-owned conversations persist inbound messages but never invoke
            # deterministic vendor commands or the AI runtime.
            if attention["status"] == "human":
                persist_human_inbound(
                    conversation,
                    external_id=external_id,
                    sender=sender,
                    text=text,
                )
                db.session.commit()
                processed += 1
                continue

            # Do not turn a Meta webhook retry for a human-owned message into an
            # AI reply after the operator later resumes the conversation.
            duplicate_metadata = (
                duplicate.metadata_json
                if duplicate is not None and isinstance(duplicate.metadata_json, dict)
                else {}
            )
            if duplicate is not None and duplicate_metadata.get("human_attention"):
                continue

            # Resolution returns control to the AI on the next new customer
            # message; blocked reminders are deliberately not resurrected.
            if attention["status"] == "resolved":
                resume_ai(conversation)
                db.session.commit()

            if not is_ai_enabled(company):
                continue

            from services.ai_agent.branch_vendor_service import branch_vendor_access
            branch_access = branch_vendor_access(company, whatsapp_branch)
            if not branch_access.get("allowed"):
                # A webhook for an unlicensed branch is acknowledged without
                # creating deterministic orders, quotes or AI responses.
                current_app.logger.info(
                    "WhatsApp Vendedor blocked by branch license company_id=%s branch_id=%s",
                    company.id,
                    whatsapp_branch.id,
                )
                continue

            if duplicate is not None:
                assistant_duplicate = _assistant_for_inbound(conversation, duplicate)
                if assistant_duplicate is not None:
                    if not _send_persisted_reply(company, sender=sender, assistant=assistant_duplicate):
                        continue
                    processed += 1
                    continue

            if _handle_pending_whatsapp_marketing_opt_in(
                company,
                conversation,
                sender=sender,
                external_id=external_id,
                text=text,
            ):
                processed += 1
                continue

            access = can_use_ai(company, "vendedor")
            if not access.allowed:
                errors.append({"external_message_id": external_id, "error": "ai_plan_blocked", "reason": access.reason})
                continue
            if len(text) > MAX_AGENT_MESSAGE_CHARS:
                errors.append({"external_message_id": external_id, "error": "message_too_long"})
                continue

            command_response = _handle_vendor_command(company.id, conversation.id, sender, text)
            if command_response is None:
                command_response = _handle_vendor_wholesale_inquiry(
                    company.id,
                    conversation.id,
                    sender,
                    text,
                )
            if command_response is not None:
                assistant = _persist_deterministic_turn(
                    conversation,
                    external_id=external_id,
                    text=text,
                    response=command_response,
                )
                if _send_persisted_reply(company, sender=sender, assistant=assistant):
                    processed += 1
                continue

            idempotency_key = f"whatsapp:{external_id}"
            try:
                result = AgentRuntime.process(
                    company_id=company.id,
                    conversation_id=conversation.id,
                    message=text,
                    channel="whatsapp",
                    external_message_id=external_id,
                    idempotency_key=idempotency_key,
                    metadata={"phone_number_id": phone_number_id, "from": sender, "channel": "whatsapp", "message_type": message_type, "context_message_id": context_message_id},
                )
            except IntegrityError as exc:
                db.session.rollback()
                if "uq_convmsg_company_idempotency" in str(exc.orig) or "uq_convmsg_external_company_conv" in str(exc.orig):
                    continue
                raise

            if result.get("status") == "disabled":
                continue
            assistant_id = result.get("assistant_message_id")
            assistant = db.session.query(ConversationMessage).filter_by(
                id=assistant_id,
                company_id=company.id,
                conversation_id=conversation.id,
                role="assistant",
            ).first() if assistant_id else _assistant_for_inbound(
                conversation,
                db.session.query(ConversationMessage).filter_by(
                    company_id=company.id,
                    conversation_id=conversation.id,
                    external_message_id=external_id,
                    role="user",
                ).first(),
            )
            if assistant is not None:
                _append_pending_whatsapp_marketing_consent_prompt(conversation, assistant)
            if _send_persisted_reply(company, sender=sender, assistant=assistant):
                processed += 1
        except Exception:
            db.session.rollback()
            current_app.logger.exception("WhatsApp agent error external_message_id=%s", external_id)
            errors.append({"external_message_id": external_id, "error": "internal_error"})
            retryable_errors = True
    return jsonify({"success": not retryable_errors, "processed": processed, "errors": errors}), 503 if retryable_errors else 200
