"""Commercial acquisition CRM services for SuperAdmin."""
from __future__ import annotations

import csv
import json
import os
import re
import secrets
import smtplib
import sys
import threading
import time
import socket
import unicodedata
from datetime import date, datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from email.message import EmailMessage
from html import escape
from io import BytesIO, StringIO
from urllib.parse import quote
from flask import current_app

from openpyxl import load_workbook

EMAIL_RE = re.compile(r"^[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}$", re.IGNORECASE)
MAX_IMPORT_ROWS = 10000
VALID_CHANNELS = {"email", "whatsapp", "both"}
CONSENT_VALUES = {"opted_in", "opted_out", "unknown"}


def _eligible_consent_values(channel: str) -> tuple[str, ...]:
    if channel == "email":
        return ("opted_in",)
    if channel == "whatsapp":
        return ("opted_in",)
    raise ValueError("Canal de campaña no soportado.")


def _consent_is_eligible(channel: str, consent_status: str | None) -> bool:
    return str(consent_status or "unknown").strip().lower() in _eligible_consent_values(channel)


def _apply_consent_eligibility(query, lead_model, channel: str):
    field_name = "email_consent_status" if channel == "email" else "whatsapp_consent_status"
    return query.filter(getattr(lead_model, field_name).in_(_eligible_consent_values(channel)))

HEADER_ALIASES = {
    "company_name": {"comercio", "empresa", "nombre comercio", "nombre empresa", "business", "company"},
    "contact_name": {"contacto", "contacto comercial", "nombre", "persona de contacto"},
    "email": {"email", "e-mail", "correo", "correo electronico", "mail"},
    "phone": {"telefono", "teléfono", "phone", "tel"},
    "whatsapp": {"whatsapp", "whatsapp comercial"},
    "industry": {"rubro", "industria", "categoria", "categoría", "sector"},
    "subindustry": {"subrubro", "subcategoria", "subcategoría"},
    "province": {"provincia", "state"},
    "locality": {"localidad", "ciudad", "municipio", "city"},
    "address": {"direccion", "dirección", "domicilio"},
    "website": {"web", "sitio web", "website", "url"},
    "instagram": {"instagram", "ig"},
    "facebook": {"facebook"},
    "source": {"fuente", "source", "origen"},
    "source_url": {"url fuente", "fuente url", "source url"},
    "segment": {"segmento", "segment"},
    "email_consent_status": {"email consent", "consentimiento email", "permiso email", "email permitido"},
    "whatsapp_consent_status": {"whatsapp consent", "consentimiento whatsapp", "permiso whatsapp", "whatsapp permitido"},
    "phone_consent_status": {"phone consent", "consentimiento llamada", "permiso llamada", "llamada permitida"},
    "do_not_contact": {"no contactar", "do not contact", "bloqueado"},
}

def _clean(value) -> str:
    return str(value or "").strip()

def _normalize_header(value) -> str:
    text = _clean(value).lower().replace("_", " ")
    text = "".join(
        ch for ch in unicodedata.normalize("NFKD", text)
        if not unicodedata.combining(ch)
    )
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()

def normalize_email(value: str | None) -> str | None:
    email = _clean(value).lower()
    if not email:
        return None
    return email if EMAIL_RE.match(email) else None

def _limit_import_text(value, limit: int) -> str | None:
    text = _clean(value)
    if not text:
        return None
    return text[:limit]


def _limit_import_phone(value) -> str | None:
    phone = normalize_phone(value)
    if not phone:
        return None
    return phone if len(phone) <= 40 else None


def _campaign_email_is_valid(lead, destination: str | None = None) -> bool:
    email = normalize_email(getattr(lead, "email", None))
    if email is None or getattr(lead, "email_status", "unknown") == "invalid":
        return False
    return destination is None or email == normalize_email(destination)

def normalize_phone(value: str | None) -> str | None:
    raw = _clean(value)
    if not raw:
        return None
    digits = re.sub(r"\D+", "", raw)
    return digits or None


def normalize_whatsapp_destination(value: str | None) -> str | None:
    """Return an international WhatsApp destination for Argentine mobile numbers.

    SaaS prospect imports commonly contain Argentine national numbers without
    the international country/mobile prefixes. WhatsApp Cloud API expects
    country code 54 plus mobile marker 9. Explicit international destinations
    are preserved, and the legacy local area + 15 + subscriber form is
    converted to its national significant number before adding 549.
    """
    raw = _clean(value)
    if not raw:
        return None

    digits = re.sub(r"\D+", "", raw)
    if not digits:
        return None
    if digits.startswith("00"):
        digits = digits[2:]

    # Already canonical Argentine WhatsApp mobile: +54 9 + 10 national digits.
    if digits.startswith("549") and len(digits) == 13:
        return digits

    # Argentine international format without the mobile marker.
    if digits.startswith("54"):
        national = digits[2:]
        if national.startswith("9") and len(national) == 11:
            return digits
        if len(national) == 10:
            return f"549{national}"
        return digits

    # Drop Argentina's domestic trunk prefix.
    if digits.startswith("0"):
        digits = digits[1:]

    # Old domestic mobile dialling form: area code + 15 + subscriber.
    if len(digits) == 12:
        for area_length in (2, 3, 4):
            if digits[area_length:area_length + 2] == "15":
                national = digits[:area_length] + digits[area_length + 2:]
                if len(national) == 10:
                    return f"549{national}"

    # Argentine national mobile number without trunk/mobile prefixes.
    if len(digits) == 10:
        return f"549{digits}"

    # Don't guess at incomplete or foreign numbers. Keep digits so existing
    # validation can reject malformed destinations rather than silently route.
    return digits

def parse_consent(value, *, default: str = "unknown") -> str:
    raw = _clean(value).lower()
    if not raw:
        return default if default in CONSENT_VALUES else "unknown"
    if raw in CONSENT_VALUES:
        return raw
    if raw in {"si", "sí", "yes", "true", "1", "permitido", "acepto", "aceptado"}:
        return "opted_in"
    if raw in {"no", "false", "0", "bloqueado", "rechazado", "baja"}:
        return "opted_out"
    return "unknown"

def parse_bool(value) -> bool:
    return _clean(value).lower() in {"1", "true", "yes", "si", "sí", "x", "bloqueado"}

def lead_score(row: dict) -> int:
    score = 0
    if row.get("industry"): score += 15
    if row.get("email"): score += 10
    if row.get("phone") or row.get("whatsapp"): score += 10
    if row.get("website"): score += 10
    if row.get("instagram") or row.get("facebook"): score += 5
    industry = _clean(row.get("industry")).lower()
    if any(term in industry for term in (
        "ferreter", "corral", "indument", "mayorista", "distrib", "pet shop",
        "mascota", "comput", "diet", "repuesto", "electro", "muebler", "bazar",
        "zapater", "perfumer", "supermerc", "comercio",
    )):
        score += 25
    if row.get("province"): score += 5
    if row.get("locality"): score += 5
    if row.get("website") and any(x in _clean(row.get("website")).lower() for x in ("shop", "tienda", "store", "ecommerce", "mercadoshops")):
        score += 15
    return min(score, 100)

def _header_map(headers):
    normalized = {_normalize_header(h): h for h in headers if _clean(h)}
    result = {}
    for field, aliases in HEADER_ALIASES.items():
        for alias in aliases:
            key = _normalize_header(alias)
            if key in normalized:
                result[field] = normalized[key]
                break

    # Heuristic fallback for contact columns with extra qualifiers.
    for normalized_header, original in normalized.items():
        if "email" in normalized_header and "consent" not in normalized_header and "permiso" not in normalized_header:
            result.setdefault("email", original)
        if "whatsapp" in normalized_header and "consent" not in normalized_header and "permiso" not in normalized_header:
            result.setdefault("whatsapp", original)
        if any(token in normalized_header for token in ("telefono", "tel", "celular", "movil", "mobile")) and "consent" not in normalized_header and "permiso" not in normalized_header:
            result.setdefault("phone", original)

    return result


def _build_row(raw: dict, header_map: dict) -> dict:
    def value(field):
        source = header_map.get(field)
        return _clean(raw.get(source)) if source else ""
    email_raw = value("email")
    email = normalize_email(email_raw)
    if email and len(email) > 160:
        email = None
    phone_raw = value("phone")
    whatsapp_raw = value("whatsapp")
    phone = _limit_import_phone(phone_raw)
    whatsapp = _limit_import_phone(whatsapp_raw)
    row = {
        "company_name": _limit_import_text(value("company_name"), 160) or "",
        "contact_name": _limit_import_text(value("contact_name"), 160) or "Contacto comercial",
        "email": email[:160] if email else None,
        "phone": phone,
        "whatsapp": whatsapp,
        "industry": _limit_import_text(value("industry"), 100),
        "subindustry": _limit_import_text(value("subindustry"), 100),
        "province": _limit_import_text(value("province"), 100),
        "locality": _limit_import_text(value("locality"), 120),
        "address": _limit_import_text(value("address"), 255),
        "website": _limit_import_text(value("website"), 255),
        "instagram": _limit_import_text(value("instagram"), 255),
        "facebook": _limit_import_text(value("facebook"), 255),
        "source": _limit_import_text(value("source"), 80) or "import_publico",
        "source_url": _limit_import_text(value("source_url"), 500),
        "segment": _limit_import_text(value("segment") or value("industry"), 100),
        "email_consent_status": parse_consent(value("email_consent_status")),
        "whatsapp_consent_status": parse_consent(value("whatsapp_consent_status")),
        "phone_consent_status": parse_consent(value("phone_consent_status")),
        "do_not_contact": parse_bool(value("do_not_contact")),
        "email_status": "valid" if email else ("invalid" if email_raw else "unknown"),
        "phone_status": "valid" if phone else ("invalid" if phone_raw else "unknown"),
    }
    row["lead_score"] = lead_score(row)
    row["valid"] = bool(row["company_name"] and (row["email"] or row["phone"] or row["whatsapp"] or row["website"]))
    return row

def parse_prospect_file(file_bytes: bytes, filename: str) -> dict:
    name = _clean(filename).lower()
    if name.endswith(".csv"):
        raw_text = file_bytes.decode("utf-8-sig", errors="replace")
        try:
            dialect = csv.Sniffer().sniff(raw_text[:4096], delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        reader = csv.DictReader(StringIO(raw_text), dialect=dialect)
        headers = reader.fieldnames or []
        header_map = _header_map(headers)
        rows, invalid = [], 0
        for source_row_number, raw in enumerate(reader, start=2):
            if len(rows) + invalid >= MAX_IMPORT_ROWS:
                break
            row = _build_row(raw, header_map)
            if row["valid"]:
                row["_source_row_number"] = source_row_number
                rows.append(row)
            else:
                invalid += 1
        return {
            "format": "csv",
            "rows": rows,
            "invalid_count": invalid,
            "headers": headers,
            "header_map": header_map,
        }
    if name.endswith((".xlsx", ".xlsm")):
        workbook = load_workbook(BytesIO(file_bytes), read_only=True, data_only=True)
        values = workbook.active.iter_rows(values_only=True)
        headers = [str(v or "") for v in next(values, [])]
        header_map = _header_map(headers)
        rows, invalid = [], 0
        for source_row_number, values_row in enumerate(values, start=2):
            if len(rows) + invalid >= MAX_IMPORT_ROWS:
                break
            row = _build_row(dict(zip(headers, values_row)), header_map)
            if row["valid"]:
                row["_source_row_number"] = source_row_number
                rows.append(row)
            else:
                invalid += 1
        return {
            "format": "xlsx",
            "rows": rows,
            "invalid_count": invalid,
            "headers": headers,
            "header_map": header_map,
        }
    raise ValueError("Formato no soportado. Usá CSV o XLSX.")

def _merge_if_empty(target, field: str, value) -> bool:
    if value and not str(getattr(target, field, "") or "").strip():
        setattr(target, field, value)
        return True
    return False

def import_prospect_rows(db_session, *, rows: list[dict], filename: str, user_id: int, source: str = "import_publico"):
    from app import SaaSLead, SaaSLeadConsent, SaaSLeadImport, SaaSLeadImportRecord, utcnow

    imp = SaaSLeadImport(
        file_name=_clean(filename)[:255] or "import.csv",
        file_format="xlsx" if filename.lower().endswith((".xlsx", ".xlsm")) else "csv",
        source=_clean(source).lower()[:80] or "import_publico",
        status="completed",
        rows_read=len(rows),
        created_by_user_id=user_id,
    )
    db_session.add(imp)
    db_session.flush()
    seen = {}
    for sequence_number, row in enumerate(rows, start=1):
        try:
            row_number = max(1, int(row.get("_source_row_number") or sequence_number))
        except (TypeError, ValueError):
            row_number = sequence_number
        email = row.get("email")
        phones = {p for p in (row.get("phone"), row.get("whatsapp")) if p}
        key = ("email", email) if email else (("phone", sorted(phones)[0]) if phones else None)
        snapshot = {
            "row_number": row_number,
            "company_name": (row.get("company_name") or "")[:160] or None,
            "contact_name": (row.get("contact_name") or "")[:160] or None,
            "email": (email or None),
            "phone": (row.get("phone") or None),
            "whatsapp": (row.get("whatsapp") or None),
            "industry": (row.get("industry") or "")[:100] or None,
            "province": (row.get("province") or "")[:100] or None,
            "locality": (row.get("locality") or "")[:120] or None,
        }
        if key and key in seen:
            imp.duplicate_count += 1
            db_session.add(
                SaaSLeadImportRecord(
                    import_id=imp.id,
                    lead_id=seen[key],
                    outcome="duplicate",
                    details="Registro repetido dentro del mismo archivo.",
                    **snapshot,
                )
            )
            continue
        if key:
            seen[key] = None

        lead = SaaSLead.query.filter(SaaSLead.email == email).first() if email else None
        if lead is None and phones:
            lead = SaaSLead.query.filter(
                (SaaSLead.phone.in_(list(phones))) | (SaaSLead.whatsapp.in_(list(phones)))
            ).first()
        now = utcnow()
        if lead is None:
            lead = SaaSLead(
                company_name=row["company_name"][:160],
                contact_name=row["contact_name"][:160],
                email=email,
                phone=row.get("phone") or None,
                whatsapp=row.get("whatsapp") or None,
                industry=row.get("industry")[:100] if row.get("industry") else None,
                subindustry=row.get("subindustry")[:100] if row.get("subindustry") else None,
                province=row.get("province")[:100] if row.get("province") else None,
                locality=row.get("locality")[:120] if row.get("locality") else None,
                address=row.get("address")[:255] if row.get("address") else None,
                website=row.get("website")[:255] if row.get("website") else None,
                instagram=row.get("instagram")[:255] if row.get("instagram") else None,
                facebook=row.get("facebook")[:255] if row.get("facebook") else None,
                source=(row.get("source") or source)[:80],
                source_url=row.get("source_url")[:500] if row.get("source_url") else None,
                segment=row.get("segment")[:100] if row.get("segment") else None,
                lead_score=row.get("lead_score", 0),
                email_status=row.get("email_status", "unknown"),
                phone_status=row.get("phone_status", "unknown"),
                email_consent_status=row.get("email_consent_status", "unknown"),
                whatsapp_consent_status=row.get("whatsapp_consent_status", "unknown"),
                phone_consent_status=row.get("phone_consent_status", "unknown"),
                do_not_contact=bool(row.get("do_not_contact")),
                captured_at=now,
                validated_at=now,
                created_by_user_id=user_id,
            )
            db_session.add(lead)
            db_session.flush()
            imp.inserted_count += 1
            outcome = "new"
        else:
            changed = False
            for field in (
                "contact_name", "email", "phone", "whatsapp", "industry", "subindustry",
                "province", "locality", "address", "website", "instagram", "facebook",
                "source", "source_url", "segment",
            ):
                changed |= _merge_if_empty(lead, field, row.get(field))
            if row.get("lead_score", 0) > (lead.lead_score or 0):
                lead.lead_score = row["lead_score"]
                changed = True
            for field in ("email_consent_status", "whatsapp_consent_status", "phone_consent_status"):
                incoming = row.get(field, "unknown")
                if incoming != "unknown" and getattr(lead, field, "unknown") == "unknown":
                    setattr(lead, field, incoming)
                    changed = True
            if row.get("do_not_contact"):
                if not lead.do_not_contact:
                    changed = True
                lead.do_not_contact = True
                lead.do_not_contact_at = lead.do_not_contact_at or now
            lead.validated_at = now
            if changed:
                lead.updated_at = now
                imp.updated_count += 1
                outcome = "updated"
            else:
                imp.duplicate_count += 1
                outcome = "duplicate"

        if key:
            seen[key] = lead.id
        db_session.add(
            SaaSLeadImportRecord(
                import_id=imp.id,
                lead_id=lead.id,
                outcome=outcome,
                details={
                    "new": "Prospecto incorporado por primera vez.",
                    "updated": "Se completaron o mejoraron datos de un prospecto existente.",
                    "duplicate": "El prospecto ya estaba registrado y no hubo cambios.",
                }[outcome],
                **snapshot,
            )
        )
        consent = lead.consent or SaaSLeadConsent(lead_id=lead.id)
        if not consent.unsubscribe_token:
            consent.unsubscribe_token = secrets.token_urlsafe(48)
        if lead.email_consent_status != "unknown":
            consent.email_status = lead.email_consent_status
        if lead.whatsapp_consent_status != "unknown":
            consent.whatsapp_status = lead.whatsapp_consent_status
        if lead.phone_consent_status != "unknown":
            consent.phone_status = lead.phone_consent_status
        db_session.add(consent)
    imp.completed_at = utcnow()
    db_session.flush()
    return imp
def segment_filters_from_request(request) -> dict:
    try:
        score = max(0, min(100, int(request.form.get("min_score") or request.args.get("min_score") or 0)))
    except (TypeError, ValueError):
        score = 0

    def clean_filter(value):
        cleaned = _clean(value)
        return "" if cleaned.lower() in {"todos", "todas", "all", "*"} else cleaned

    def clean_date(value):
        cleaned = clean_filter(value)
        if not cleaned:
            return ""
        try:
            return date.fromisoformat(cleaned[:10]).isoformat()
        except ValueError:
            return ""

    try:
        import_id = max(0, int(request.form.get("import_id") or request.args.get("import_id") or 0))
    except (TypeError, ValueError):
        import_id = 0

    truthy = {"1", "true", "yes", "on"}
    return {
        "industry": clean_filter(request.form.get("industry") or request.args.get("industry")),
        "province": clean_filter(request.form.get("province") or request.args.get("province")),
        "locality": clean_filter(request.form.get("locality") or request.args.get("locality")),
        "segment": clean_filter(request.form.get("segment") or request.args.get("segment")),
        "min_score": score,
        "created_from": clean_date(request.form.get("created_from") or request.args.get("created_from")),
        "created_to": clean_date(request.form.get("created_to") or request.args.get("created_to")),
        "import_id": import_id,
        "source": clean_filter(request.form.get("source") or request.args.get("source"))[:80],
        "never_campaign": str(request.form.get("never_campaign") or request.args.get("never_campaign") or "").lower() in truthy,
        "never_contacted": str(request.form.get("never_contacted") or request.args.get("never_contacted") or "").lower() in truthy,
    }


def apply_prospect_filters(query, filters: dict):
    """Apply CRM segment filters consistently to the prospect dashboard and campaigns."""
    from app import SaaSLead, SaaSLeadImportRecord

    for field in ("industry", "province", "locality", "segment"):
        value = str(filters.get(field) or "").strip()
        if value:
            query = query.filter(getattr(SaaSLead, field).ilike(f"%{value}%"))
    if int(filters.get("min_score") or 0):
        query = query.filter(SaaSLead.lead_score >= int(filters["min_score"]))

    admin_timezone = ZoneInfo("America/Argentina/Buenos_Aires")
    created_from = str(filters.get("created_from") or "").strip()
    if created_from:
        try:
            local_start = datetime.combine(
                date.fromisoformat(created_from),
                datetime.min.time(),
            ).replace(tzinfo=admin_timezone)
            start_at = local_start.astimezone(timezone.utc).replace(tzinfo=None)
            query = query.filter(SaaSLead.created_at >= start_at)
        except ValueError:
            pass

    created_to = str(filters.get("created_to") or "").strip()
    if created_to:
        try:
            local_end = datetime.combine(
                date.fromisoformat(created_to) + timedelta(days=1),
                datetime.min.time(),
            ).replace(tzinfo=admin_timezone)
            end_at = local_end.astimezone(timezone.utc).replace(tzinfo=None)
            query = query.filter(SaaSLead.created_at < end_at)
        except ValueError:
            pass

    try:
        import_id = int(filters.get("import_id") or 0)
    except (TypeError, ValueError):
        import_id = 0
    if import_id > 0:
        # A batch selector means prospects first created by that exact import.
        # Rows that merely updated or duplicated an existing lead are not "new".
        query = query.filter(
            SaaSLead.import_records.any(
                (SaaSLeadImportRecord.import_id == import_id)
                & (SaaSLeadImportRecord.outcome == "new")
            )
        )

    source = str(filters.get("source") or "").strip()
    if source == "import_publico":
        # Preserve useful filtering for legacy imports that predate row-level
        # provenance, while including every newly tracked import regardless of
        # the prospect's original source label from the spreadsheet.
        query = query.filter(
            (SaaSLead.source == source)
            | SaaSLead.import_records.any(SaaSLeadImportRecord.outcome == "new")
        )
    elif source:
        query = query.filter(SaaSLead.source == source)

    if filters.get("never_campaign"):
        query = query.filter(~SaaSLead.campaign_recipients.any())
    if filters.get("never_contacted"):
        query = query.filter(SaaSLead.last_contacted_at.is_(None))
    return query
def register_lead_suppression(db_session, *, lead, user_id: int, reason: str = "superadmin_delete") -> bool:
    """Persist identity suppression before deleting a CRM lead."""
    from app import SaaSLeadSuppression

    email = str(lead.email or "").strip().lower() or None
    phone_raw = lead.whatsapp or lead.phone or ""
    phone = "".join(ch for ch in str(phone_raw) if ch.isdigit()) or None
    company_name = " ".join(str(lead.company_name or "").strip().lower().split()) or None

    existing = None
    if email:
        existing = SaaSLeadSuppression.query.filter_by(email=email).first()
    if existing is None and phone:
        existing = SaaSLeadSuppression.query.filter_by(phone=phone).first()
    if existing is None and not email and not phone and company_name:
        existing = SaaSLeadSuppression.query.filter_by(company_name=company_name).first()

    if existing is None:
        existing = SaaSLeadSuppression(
            email=email,
            phone=phone,
            company_name=company_name,
            reason=(reason or "superadmin_delete").strip()[:500],
            source="superadmin_delete",
            created_by_user_id=user_id,
        )
        db_session.add(existing)
    else:
        existing.reason = (reason or existing.reason or "superadmin_delete").strip()[:500]
        existing.created_by_user_id = user_id
    db_session.flush()
    return True


def delete_saas_lead(db_session, lead_id: int, *, suppressing_user_id: int | None = None) -> dict:
    """Permanently remove one SuperAdmin CRM lead and its CRM-only children.

    Commercial checkout records are retained as billing history; their lead
    reference is detached so deleting a CRM prospect never breaks activation or
    Mercado Pago reconciliation.
    """
    from app import SaaSAlert, SaaSCampaignEvent, SaaSCampaignRecipient, SaaSCommercialCheckout, SaaSLead, SaaSLeadConsent, SaaSTask

    lead = db_session.get(SaaSLead, int(lead_id))
    if lead is None:
        raise ValueError("Prospecto no encontrado.")

    lead_id = int(lead.id)
    register_lead_suppression(
        db_session,
        lead=lead,
        user_id=int(suppressing_user_id or lead.created_by_user_id),
        reason="superadmin_delete",
    )
    checkout_query = SaaSCommercialCheckout.query.filter_by(lead_id=lead_id)
    checkout_count = checkout_query.count()

    task_ids = [
        row.id
        for row in db_session.query(SaaSTask.id).filter(SaaSTask.lead_id == lead_id).all()
    ]
    alert_ids = {
        row.id
        for row in SaaSAlert.query.filter(SaaSAlert.lead_id == lead_id).all()
    }
    if task_ids:
        alert_ids.update(
            row.id
            for row in SaaSAlert.query.filter(SaaSAlert.task_id.in_(task_ids)).all()
        )
    alert_count = len(alert_ids)

    recipient_ids = [
        row.id
        for row in db_session.query(SaaSCampaignRecipient.id)
        .filter(SaaSCampaignRecipient.lead_id == lead_id)
        .all()
    ]
    recipient_count = len(recipient_ids)
    campaign_event_count = (
        db_session.query(SaaSCampaignEvent).filter(
            SaaSCampaignEvent.recipient_id.in_(recipient_ids)
        ).count()
        if recipient_ids
        else 0
    )
    consent_count = SaaSLeadConsent.query.filter_by(lead_id=lead_id).count()

    # Campaign analytics tied to the deleted prospect are removed with the
    # recipient row instead of being retained as orphaned contact history.
    db_session.query(SaaSAlert).filter(SaaSAlert.lead_id == lead_id).delete(synchronize_session=False)
    if task_ids:
        db_session.query(SaaSAlert).filter(SaaSAlert.task_id.in_(task_ids)).delete(synchronize_session=False)
        db_session.query(SaaSTask).filter(SaaSTask.id.in_(task_ids)).delete(synchronize_session=False)
    if recipient_ids:
        db_session.query(SaaSCampaignEvent).filter(
            SaaSCampaignEvent.recipient_id.in_(recipient_ids)
        ).delete(synchronize_session=False)
        db_session.query(SaaSCampaignRecipient).filter(
            SaaSCampaignRecipient.id.in_(recipient_ids)
        ).delete(synchronize_session=False)
    if consent_count:
        db_session.query(SaaSLeadConsent).filter(
            SaaSLeadConsent.lead_id == lead_id
        ).delete(synchronize_session=False)

    if checkout_count:
        checkout_query.update(
            {SaaSCommercialCheckout.lead_id: None},
            synchronize_session=False,
        )

    db_session.delete(lead)
    db_session.flush()
    return {
        "lead_id": lead_id,
        "tasks_deleted": len(task_ids),
        "alerts_deleted": alert_count,
        "campaign_recipients_deleted": recipient_count,
        "campaign_events_deleted": campaign_event_count,
        "consents_deleted": consent_count,
        "checkouts_detached": checkout_count,
    }


def delete_commercial_conversation_message(db_session, *, message_id: int, company_id: int) -> dict:
    """Delete one message from the dedicated commercial CRM without touching the provider copy."""
    from stockarmobile.models.conversations import Conversation, ConversationMessage

    message = (
        db_session.query(ConversationMessage)
        .filter(
            ConversationMessage.id == int(message_id),
            ConversationMessage.company_id == int(company_id),
        )
        .first()
    )
    if message is None:
        raise ValueError("Mensaje comercial no encontrado.")

    conversation = (
        db_session.query(Conversation)
        .filter(
            Conversation.id == int(message.conversation_id),
            Conversation.company_id == int(company_id),
            Conversation.channel.in_({"email_commercial", "whatsapp_commercial"}),
        )
        .first()
    )
    if conversation is None:
        raise ValueError("El mensaje no pertenece a una conversación comercial.")

    message_metadata = message.metadata_json if isinstance(message.metadata_json, dict) else {}
    if message.role == "assistant" and message_metadata.get("ai_usage_recorded") is True:
        raise ValueError("Los mensajes de IA con consumo registrado no se pueden eliminar para preservar la contabilidad de uso.")

    original_external_id = str(message.external_message_id or "").strip()[:255] or None
    email_tombstone = False

    if conversation.channel == "email_commercial" and original_external_id:
        # Work on a copy: JSON columns are not SQLAlchemy-mutable here, so mutating
        # the loaded dict in place can avoid marking the column dirty.
        metadata = dict(conversation.metadata_json) if isinstance(conversation.metadata_json, dict) else {}
        deleted_ids = metadata.get("crm_deleted_external_message_ids")
        deleted_ids = list(deleted_ids) if isinstance(deleted_ids, list) else []
        if original_external_id not in deleted_ids:
            deleted_ids.append(original_external_id)
        metadata["crm_deleted_external_message_ids"] = deleted_ids[-200:]
        conversation.metadata_json = metadata
        email_tombstone = True

    db_session.delete(message)
    db_session.flush()

    latest = (
        db_session.query(ConversationMessage)
        .filter(
            ConversationMessage.company_id == int(company_id),
            ConversationMessage.conversation_id == int(conversation.id),
        )
        .order_by(ConversationMessage.id.desc())
        .first()
    )
    conversation.updated_at = latest.created_at if latest is not None else conversation.created_at
    db_session.flush()

    return {
        "message_id": int(message_id),
        "conversation_id": int(conversation.id),
        "channel": conversation.channel,
        "email_tombstone": email_tombstone,
    }


def parse_segment_json(raw: str | None) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    # Valores usados por la UI para significar "sin filtro" no deben
    # convertirse en filtros literales contra la base de prospectos.
    for field in ("industry", "province", "locality", "segment"):
        current = str(value.get(field) or "").strip()
        if current.lower() in {"todos", "todas", "all", "*"}:
            value[field] = ""
    return value


def _lead_whatsapp_destination(lead, *, allow_phone_fallback: bool = False) -> str | None:
    """Return a WhatsApp destination, using phone only when WhatsApp opt-in is explicit.

    This avoids requiring the same mobile number to be copied into both CRM fields.
    A regular phone number is never used for marketing WhatsApp unless the contact
    has a recorded WhatsApp opt-in. The explicit WhatsApp field takes priority.
    """
    raw_destination = getattr(lead, "whatsapp", None)
    normalized = normalize_whatsapp_destination(raw_destination)
    if not normalized and (
        allow_phone_fallback
        or _consent_is_eligible("whatsapp", getattr(lead, "whatsapp_consent_status", None))
    ):
        normalized = normalize_whatsapp_destination(getattr(lead, "phone", None))
    return normalized if normalized and 11 <= len(normalized) <= 15 else None


def _eligible_leads_query(channel: str, filters: dict):
    from app import SaaSLead

    query = apply_prospect_filters(
        SaaSLead.query.filter(SaaSLead.do_not_contact.is_(False)),
        filters,
    )
    if channel == "email":
        # Email: usar toda la base con email válido que no haya pedido baja.
        # Los bloqueos generales y bajas explícitas siguen excluidos.
        query = query.filter(
            SaaSLead.email.isnot(None),
            SaaSLead.email_status != "invalid",
        )
        return _apply_consent_eligibility(query, SaaSLead, channel)
    if channel == "whatsapp":
        from sqlalchemy import and_, func, or_

        has_whatsapp_number = and_(
            SaaSLead.whatsapp.isnot(None),
            func.length(func.trim(SaaSLead.whatsapp)) > 0,
        )
        # A phone-only contact is eligible only when WhatsApp marketing consent
        # is already recorded. The destination helper then validates/normalizes it.
        has_consented_phone_fallback = and_(
            SaaSLead.phone.isnot(None),
            func.length(func.trim(SaaSLead.phone)) > 0,
            SaaSLead.whatsapp_consent_status == "opted_in",
        )
        query = query.filter(or_(has_whatsapp_number, has_consented_phone_fallback))
        return _apply_consent_eligibility(query, SaaSLead, channel)
    raise ValueError("Canal de campaña no soportado.")


def campaign_audience_metrics(db_session, campaign) -> dict:
    """Return an auditable audience breakdown using the exact campaign filters."""
    from app import SaaSLead

    filters = parse_segment_json(campaign.segment_json)
    query = apply_prospect_filters(
        SaaSLead.query.filter(SaaSLead.do_not_contact.is_(False)),
        filters,
    )

    total = query.count()
    blocked_query = apply_prospect_filters(
        SaaSLead.query.filter(SaaSLead.do_not_contact.is_(True)),
        filters,
    )
    blocked = blocked_query.count()
    email_candidates = query.filter(
        SaaSLead.email.isnot(None),
        SaaSLead.email_status != "invalid",
    )
    email_available = sum(1 for lead in email_candidates.yield_per(1000) if _campaign_email_is_valid(lead))
    from sqlalchemy import and_, func, or_

    whatsapp_candidates = query.filter(
        or_(
            and_(
                SaaSLead.whatsapp.isnot(None),
                func.length(func.trim(SaaSLead.whatsapp)) > 0,
            ),
            and_(
                SaaSLead.phone.isnot(None),
                func.length(func.trim(SaaSLead.phone)) > 0,
            ),
        )
    )
    whatsapp_available = sum(
        1 for lead in whatsapp_candidates.yield_per(1000)
        if _lead_whatsapp_destination(lead, allow_phone_fallback=True)
    )
    email_optin_candidates = email_candidates.filter(SaaSLead.email_consent_status == "opted_in")
    email_optin = sum(1 for lead in email_optin_candidates.yield_per(1000) if _campaign_email_is_valid(lead))
    whatsapp_optin_candidates = whatsapp_candidates.filter(
        SaaSLead.whatsapp_consent_status == "opted_in",
    )
    whatsapp_optin = sum(
        1 for lead in whatsapp_optin_candidates.yield_per(1000)
        if _lead_whatsapp_destination(lead)
    )
    return {
        "total": total,
        "blocked": blocked,
        "email_available": email_available,
        "whatsapp_available": whatsapp_available,
        "email_optin": email_optin,
        "whatsapp_optin": whatsapp_optin,
        "eligible_email": (
            sum(
                1
                for lead in _eligible_leads_query("email", filters).yield_per(1000)
                if _campaign_email_is_valid(lead)
            )
            if campaign.channel in {"email", "both"} else 0
        ),
        "eligible_whatsapp": (
            sum(
                1 for lead in _eligible_leads_query("whatsapp", filters).yield_per(1000)
                if _lead_whatsapp_destination(lead)
            )
            if campaign.channel in {"whatsapp", "both"} else 0
        ),
    }



def campaign_selectable_leads(
    db_session,
    campaign,
    channel: str,
    *,
    search: str = "",
    limit: int | None = 500,
    lead_ids: set[int] | None = None,
) -> list[tuple[object, str]]:
    """Return only contacts eligible for a campaign channel.

    Reuses the exact filters, consent policy, suppression checks and destination
    validation used by dispatch, so manual selection cannot bypass eligibility.
    """
    from app import SaaSLead
    from sqlalchemy import or_

    channel = str(channel or "").strip().lower()
    if channel not in {"email", "whatsapp"}:
        raise ValueError("Canal de campaña no soportado.")

    query = _eligible_leads_query(channel, parse_segment_json(campaign.segment_json))
    if lead_ids is not None:
        if not lead_ids:
            return []
        query = query.filter(SaaSLead.id.in_(sorted(lead_ids)))

    search = _clean(search)
    if search:
        pattern = f"%{search}%"
        query = query.filter(or_(
            SaaSLead.company_name.ilike(pattern),
            SaaSLead.contact_name.ilike(pattern),
            SaaSLead.industry.ilike(pattern),
            SaaSLead.province.ilike(pattern),
            SaaSLead.locality.ilike(pattern),
            SaaSLead.email.ilike(pattern),
            SaaSLead.whatsapp.ilike(pattern),
            SaaSLead.phone.ilike(pattern),
        ))

    rows: list[tuple[object, str]] = []
    for lead in query.order_by(SaaSLead.lead_score.desc(), SaaSLead.id.asc()).yield_per(500):
        destination = normalize_email(lead.email) if channel == "email" else _lead_whatsapp_destination(lead)
        if channel == "email" and not _campaign_email_is_valid(lead, destination):
            continue
        if not destination:
            continue
        rows.append((lead, destination))
        if limit is not None and len(rows) >= max(1, int(limit)):
            break
    return rows


def campaign_previous_contact_history(
    db_session,
    campaign_id: int,
    channel: str,
    contacts: list[tuple[object, str]],
) -> dict[int, dict]:
    """Return each contact's latest successful campaign send for this channel.

    Matching by lead ID protects the same CRM record if its number/email changes;
    matching by normalized destination also catches duplicate lead records.
    Failed or skipped attempts are not considered a prior contact.
    """
    from app import SaaSCampaign, SaaSCampaignRecipient
    from sqlalchemy import func, or_

    channel = str(channel or "").strip().lower()
    if channel not in {"email", "whatsapp"}:
        raise ValueError("Canal de campaña no soportado.")

    contacts = list(contacts or [])
    if not contacts:
        return {}

    lead_ids = {int(lead.id) for lead, _destination in contacts if getattr(lead, "id", None)}
    normalize_destination = normalize_email if channel == "email" else normalize_whatsapp_destination
    destinations = {
        normalized
        for _lead, destination in contacts
        if (normalized := normalize_destination(destination))
    }
    match_conditions = []
    if lead_ids:
        match_conditions.append(SaaSCampaignRecipient.lead_id.in_(sorted(lead_ids)))
    if destinations:
        match_conditions.append(SaaSCampaignRecipient.destination.in_(sorted(destinations)))
    if not match_conditions:
        return {}

    sent_states = or_(
        SaaSCampaignRecipient.status.in_(("sent", "delivered", "read")),
        SaaSCampaignRecipient.delivered_at.isnot(None),
        SaaSCampaignRecipient.opened_at.isnot(None),
    )
    matches = (
        db_session.query(SaaSCampaignRecipient, SaaSCampaign.name)
        .join(SaaSCampaign, SaaSCampaign.id == SaaSCampaignRecipient.campaign_id)
        .filter(
            SaaSCampaignRecipient.campaign_id != int(campaign_id),
            SaaSCampaignRecipient.channel == channel,
            sent_states,
            or_(*match_conditions),
        )
        .order_by(
            func.coalesce(
                SaaSCampaignRecipient.sent_at,
                SaaSCampaignRecipient.created_at,
            ).desc(),
            SaaSCampaignRecipient.id.desc(),
        )
        .all()
    )

    by_lead_id: dict[int, dict] = {}
    by_destination: dict[str, dict] = {}
    for recipient, campaign_name in matches:
        item = {
            "sent_at": recipient.sent_at or recipient.created_at,
            "campaign_name": campaign_name,
            "channel": channel,
        }
        by_lead_id.setdefault(int(recipient.lead_id), item)
        normalized_destination = normalize_destination(recipient.destination)
        if normalized_destination:
            by_destination.setdefault(normalized_destination, item)

    result: dict[int, dict] = {}
    for lead, destination in contacts:
        lead_id = int(lead.id)
        history = by_lead_id.get(lead_id)
        if history is None:
            normalized_destination = normalize_destination(destination)
            history = by_destination.get(normalized_destination) if normalized_destination else None
        if history is not None:
            result[lead_id] = history
    return result


def add_selected_campaign_recipients(
    db_session,
    campaign_id: int,
    selections: list[tuple[str, int]] | None = None,
    *,
    search: str = "",
    select_all: bool = False,
    allow_recontact: bool = False,
) -> dict:
    """Add consented contacts, skipping prior successful sends unless follow-up is explicit."""
    from app import SaaSCampaign, SaaSCampaignEvent, SaaSCampaignRecipient, utcnow

    campaign = db_session.get(SaaSCampaign, int(campaign_id))
    if campaign is None:
        raise ValueError("Campaña no encontrada.")
    if campaign.status != "BORRADOR":
        raise ValueError("Solo se pueden seleccionar destinatarios para un borrador.")

    channels = ["email", "whatsapp"] if campaign.channel == "both" else [campaign.channel]
    if any(channel not in {"email", "whatsapp"} for channel in channels):
        raise ValueError("Canal de campaña no soportado.")

    selected_by_channel: dict[str, set[int]] = {channel: set() for channel in channels}
    for channel, lead_id in selections or []:
        normalized_channel = str(channel or "").strip().lower()
        if normalized_channel not in selected_by_channel:
            continue
        try:
            normalized_id = int(lead_id)
        except (TypeError, ValueError):
            continue
        if normalized_id > 0:
            selected_by_channel[normalized_channel].add(normalized_id)

    existing = {
        (int(row.lead_id), str(row.channel))
        for row in SaaSCampaignRecipient.query.filter_by(campaign_id=campaign.id).all()
    }
    added = 0
    skipped_contacted = 0
    now = utcnow()

    for channel in channels:
        ids = None if select_all else selected_by_channel[channel]
        candidates = campaign_selectable_leads(
            db_session,
            campaign,
            channel,
            search=search,
            limit=None,
            lead_ids=ids,
        )
        previous_contacts = (
            campaign_previous_contact_history(db_session, campaign.id, channel, candidates)
            if not allow_recontact else {}
        )
        for lead, destination in candidates:
            key = (int(lead.id), channel)
            if key in existing:
                continue
            if not allow_recontact and int(lead.id) in previous_contacts:
                skipped_contacted += 1
                continue
            recipient = SaaSCampaignRecipient(
                campaign_id=campaign.id,
                lead_id=lead.id,
                channel=channel,
                destination=destination,
                status="pending",
            )
            db_session.add(recipient)
            db_session.add(SaaSCampaignEvent(
                campaign_id=campaign.id,
                recipient=recipient,
                event_type="recipient_prepared",
                metadata_json=json.dumps(
                    {
                        "lead_score": lead.lead_score,
                        "channel": channel,
                        "selected_manually": not select_all,
                        "recontact_follow_up": bool(allow_recontact),
                    },
                    ensure_ascii=False,
                ),
                created_at=now,
            ))
            existing.add(key)
            added += 1

    campaign.target_count = len(existing)
    db_session.flush()
    return {
        "added": added,
        "target_count": campaign.target_count,
        "selected": sum(len(ids) for ids in selected_by_channel.values()),
        "skipped_contacted": skipped_contacted,
    }


def build_campaign_recipients(db_session, campaign_id: int) -> dict:
    from app import SaaSCampaign, SaaSCampaignEvent, SaaSCampaignRecipient, SaaSLead, utcnow

    campaign = db_session.get(SaaSCampaign, campaign_id)
    if campaign is None:
        raise ValueError("Campaña no encontrada.")
    if campaign.channel not in {"email", "whatsapp", "both"}:
        raise ValueError("Canal de campaña no soportado.")

    filters = parse_segment_json(campaign.segment_json)
    channels = ["email", "whatsapp"] if campaign.channel == "both" else [campaign.channel]
    existing = {
        (r.lead_id, r.channel)
        for r in SaaSCampaignRecipient.query.filter_by(campaign_id=campaign.id).all()
    }
    added = 0
    skipped_contacted = 0
    eligible = {}
    now = utcnow()

    for channel in channels:
        leads = _eligible_leads_query(channel, filters).order_by(
            SaaSLead.lead_score.desc(),
            SaaSLead.id.asc(),
        ).all()
        candidate_rows = []
        for lead in leads:
            destination = normalize_email(lead.email) if channel == "email" else _lead_whatsapp_destination(lead)
            if channel == "email" and not _campaign_email_is_valid(lead, destination):
                continue
            if destination:
                candidate_rows.append((lead, destination))
        eligible[channel] = len(candidate_rows)
        previous_contacts = campaign_previous_contact_history(
            db_session, campaign.id, channel, candidate_rows,
        )
        for lead, destination in candidate_rows:
            key = (lead.id, channel)
            if key in existing:
                continue
            if int(lead.id) in previous_contacts:
                skipped_contacted += 1
                continue
            recipient = SaaSCampaignRecipient(
                campaign_id=campaign.id,
                lead_id=lead.id,
                channel=channel,
                destination=destination,
                status="pending",
            )
            db_session.add(recipient)
            db_session.add(
                SaaSCampaignEvent(
                    campaign_id=campaign.id,
                    recipient=recipient,
                    event_type="recipient_prepared",
                    metadata_json=json.dumps(
                        {"lead_score": lead.lead_score, "channel": channel},
                        ensure_ascii=False,
                    ),
                    created_at=now,
                )
            )
            existing.add(key)
            added += 1

    campaign.target_count = len(existing)
    db_session.flush()
    return {
        "eligible": sum(eligible.values()),
        "eligible_email": eligible.get("email", 0),
        "eligible_whatsapp": eligible.get("whatsapp", 0),
        "added": added,
        "target_count": campaign.target_count,
        "skipped_contacted": skipped_contacted,
    }


def render_merge(text: str, lead) -> str:
    rendered = text or ""
    for source, value in {
        "{{empresa}}": _clean(lead.company_name),
        "{{comercio}}": _clean(lead.company_name),
        "{{contacto}}": _clean(lead.contact_name),
        "{{rubro}}": _clean(lead.industry),
        "{{localidad}}": _clean(lead.locality),
    }.items():
        rendered = rendered.replace(source, value)
    return rendered


def _unsubscribe_url(lead) -> str:
    """Human-readable unsubscribe URL; opening it only shows a confirmation page."""
    from flask import current_app

    token = getattr(getattr(lead, "consent", None), "unsubscribe_token", None)
    base = _clean(current_app.config.get("APP_URL")).rstrip("/")
    return f"{base}/superadmin/crm/unsubscribe/{quote(token)}" if base and token else ""


def _one_click_unsubscribe_url(lead) -> str:
    """RFC 8058 URL used only in List-Unsubscribe headers."""
    from flask import current_app

    token = getattr(getattr(lead, "consent", None), "unsubscribe_token", None)
    base = _clean(current_app.config.get("APP_URL")).rstrip("/")
    return f"{base}/superadmin/crm/unsubscribe-one-click/{quote(token)}" if base and token else ""


def _tracking_open_url(recipient) -> str:
    from flask import current_app

    base = _clean(current_app.config.get("APP_URL")).rstrip("/")
    return f"{base}/superadmin/crm/email/open/{quote(recipient.tracking_token)}" if base and recipient.tracking_token else ""


def _tracking_click_url(recipient, target_url: str) -> str:
    from flask import current_app

    base = _clean(current_app.config.get("APP_URL")).rstrip("/")
    if not base or not recipient.tracking_token:
        return target_url
    raw = str(target_url or "").strip()
    if raw.startswith("/"):
        target_url = f"{base}{raw}"
    return f"{base}/superadmin/crm/email/click/{quote(recipient.tracking_token)}?url={quote(target_url, safe='')}"


def _render_tracking_html(html: str, recipient) -> str:
    rendered = html or ""

    def replace_href(match):
        raw = match.group(1).strip()
        lowered = raw.lower()
        if not raw or lowered.startswith(("mailto:", "tel:", "javascript:", "#")):
            return match.group(0)
        tracked = _tracking_click_url(recipient, raw)
        return f'href="{escape(tracked, quote=True)}"'

    rendered = re.sub(r'href=["\']([^"\']+)["\']', replace_href, rendered, flags=re.IGNORECASE)
    beacon = _tracking_open_url(recipient)
    if beacon:
        rendered += (
            f'<img src="{escape(beacon, quote=True)}" width="1" height="1" '
            'alt="" style="display:block;border:0;width:1px;height:1px;">'
        )
    return rendered


def _smtp_ports(preferred_port: int) -> list[int]:
    """Return preferred SMTP port first, with the compatible fallback second."""
    ordered = [465, 587] if int(preferred_port or 587) == 465 else [587, 465]
    return ordered


class _SMTPIPv4(smtplib.SMTP):
    """SMTP client that avoids IPv6 routing issues in cloud environments."""

    def _get_socket(self, host, port, timeout):
        ipv4 = socket.gethostbyname(host)
        return socket.create_connection((ipv4, port), timeout)


class _SMTPSSLIPv4(smtplib.SMTP_SSL):
    """Implicit-TLS SMTP client with explicit IPv4 connection and SNI."""

    def _get_socket(self, host, port, timeout):
        ipv4 = socket.gethostbyname(host)
        raw = socket.create_connection((ipv4, port), timeout)
        return self.context.wrap_socket(raw, server_hostname=host)


def _smtp_helo_name() -> str:
    configured = _clean(current_app.config.get("SMTP_HELO_DOMAIN")) or _clean(os.getenv("SMTP_HELO_DOMAIN"))
    if configured:
        return configured.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0]
    return "stockarmobile.com"


def _smtp_server(host: str, port: int, timeout: int = 30, use_tls: bool = True, helo_name: str | None = None):
    helo = helo_name or _smtp_helo_name()
    if int(port) == 465:
        server = _SMTPSSLIPv4(host, port, timeout=timeout, local_hostname=helo)
        server.ehlo(helo)
        return server
    server = _SMTPIPv4(host, port, timeout=timeout, local_hostname=helo)
    server.ehlo(helo)
    if use_tls:
        server.starttls()
        server.ehlo(helo)
    return server


def _send_email(recipient, campaign) -> tuple[bool, str]:
    from flask import current_app

    enabled = str(current_app.config.get("SAAS_MARKETING_SEND_ENABLED", "0")).lower() in {"1", "true", "yes", "on"}
    if not enabled:
        return False, "Envío comercial deshabilitado."

    # Prefer the already-authorized SuperAdmin Gmail mailbox. This uses the
    # Gmail API over HTTPS rather than SMTP ports 465/587, which may be
    # unavailable or filtered by the hosting network.
    use_gmail_api = False
    gmail_mailbox = ""
    try:
        from services.gmail_commercial_service import (
            commercial_gmail_configuration_status,
            send_commercial_message,
        )
        gmail_status = commercial_gmail_configuration_status()
        use_gmail_api = bool(gmail_status.get("send_configured"))
        gmail_mailbox = str(gmail_status.get("mailbox") or "").strip()
    except Exception:
        send_commercial_message = None

    host = _clean(current_app.config.get("SMTP_HOST"))
    user = _clean(current_app.config.get("SMTP_USER"))
    password = current_app.config.get("SMTP_PASSWORD") or ""
    if not use_gmail_api and (not host or not user or not password):
        return False, "No hay un proveedor de email configurado. Conectá Gmail o configurá SMTP."

    if not recipient.tracking_token:
        recipient.tracking_token = secrets.token_urlsafe(32)

    msg = EmailMessage()
    msg["Subject"] = render_merge(campaign.subject, recipient.lead)[:255]
    msg["From"] = gmail_mailbox if use_gmail_api else (_clean(current_app.config.get("SMTP_FROM_EMAIL")) or user)
    msg["To"] = recipient.destination
    msg["Reply-To"] = msg["From"]
    unsub = _unsubscribe_url(recipient.lead)
    one_click_unsub = _one_click_unsubscribe_url(recipient.lead)
    if one_click_unsub:
        msg["List-Unsubscribe"] = f"<{one_click_unsub}>"
        msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    msg["X-StockArMobile-Campaign"] = str(campaign.id)
    msg["X-StockArMobile-Recipient"] = str(recipient.id)

    text_body = render_merge(campaign.body_text or campaign.body_html, recipient.lead).rstrip()
    html_body = _render_tracking_html(render_merge(campaign.body_html, recipient.lead), recipient)
    if unsub:
        text_body += (
            "\n\nPara dejar de recibir comunicaciones comerciales por email, visitá: "
            f"{unsub}"
        )
        # Keep the human link separate from the RFC 8058 endpoint and do not
        # route it through click tracking: opening it must not alter consent.
        html_body += (
            '<p class="unsubscribe-link">Para dejar de recibir comunicaciones comerciales por email, '
            f'<a href="{escape(unsub, quote=True)}">darse de baja</a>.</p>'
        )
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    if use_gmail_api:
        try:
            send_commercial_message(msg)
            return True, "sent"
        except Exception as exc:
            return False, str(exc)[:240]

    try:
        preferred_port = int(current_app.config.get("SMTP_PORT") or 587)
    except (TypeError, ValueError):
        preferred_port = 587
    use_tls = bool(current_app.config.get("SMTP_USE_TLS", True))
    helo_name = _smtp_helo_name()
    connection_failures = []

    for port in _smtp_ports(preferred_port):
        send_started = False
        try:
            with _smtp_server(host, port, timeout=30, use_tls=use_tls, helo_name=helo_name) as server:
                advertised_auth = server.esmtp_features.get("auth", "")
                if not advertised_auth:
                    connection_failures.append(f"{port}: servidor no anunció AUTH después de TLS")
                    continue
                server.login(user, password)
                send_started = True
                server.send_message(msg)
            return True, "sent"
        except smtplib.SMTPAuthenticationError:
            return False, f"SMTP rechazó la autenticación en {host}:{port}. Revisá usuario, contraseña o App Password."
        except smtplib.SMTPServerDisconnected as exc:
            message = str(exc).strip() or "conexión cerrada por el servidor"
            connection_failures.append(f"{port}: {message}")
            if send_started:
                return False, f"SMTP cerró la conexión durante el envío ({port})."
        except (OSError, TimeoutError) as exc:
            connection_failures.append(f"{port}: {str(exc)[:140]}")
            if send_started:
                return False, f"Error de conexión SMTP durante el envío ({port}): {str(exc)[:160]}"
        except smtplib.SMTPException as exc:
            return False, f"Error SMTP ({port}): {str(exc)[:180]}"
        except Exception as exc:
            return False, f"Error de envío ({port}): {str(exc)[:180]}"

    detail = "; ".join(connection_failures) or "sin detalle"
    return False, f"No se pudo conectar/autenticar al SMTP ({detail})."

COMMERCIAL_WHATSAPP_PARAMETER_FIELDS = {
    "empresa", "comercio", "contacto", "rubro", "localidad",
    "producto", "mensaje", "asunto", "trial_url",
}


def get_commercial_whatsapp_parameter_fields(campaign) -> list[str]:
    """Resolve the ordered fields used for positional BODY parameters.

    The default order is shared with the merchant Marketing IA dispatcher and
    the master Meta template, so CRM-created and AI-created campaigns send the
    same three values without a per-campaign mapping step.
    """
    fields = [
        part.strip().lower()
        for part in _clean(getattr(campaign, "whatsapp_parameter_fields", "")).split(",")
        if part.strip()
    ]
    if fields == ["none"]:
        # Older SuperAdmin campaign forms could persist "none" before the
        # hidden Meta template picker finished loading. The shared marketing
        # master template always requires the three positional BODY values.
        if _clean(getattr(campaign, "whatsapp_template_name", "")).lower() == "campana_marketing_es_ar":
            from services.ai_agent.whatsapp_master_template_service import MASTER_TEMPLATE_PARAMETER_FIELDS
            return list(MASTER_TEMPLATE_PARAMETER_FIELDS)
        return []
    if fields:
        return fields
    from services.ai_agent.whatsapp_master_template_service import MASTER_TEMPLATE_PARAMETER_FIELDS
    return list(MASTER_TEMPLATE_PARAMETER_FIELDS)


def _whatsapp_template_parameters(campaign, lead) -> list[str]:
    from flask import current_app

    campaign_message = render_merge(_clean(getattr(campaign, "body_text", None)) or _clean(campaign.subject), lead)
    values = {
        "empresa": _clean(lead.company_name),
        "comercio": _clean(lead.company_name),
        "contacto": _clean(lead.contact_name),
        "rubro": _clean(lead.industry),
        "localidad": _clean(lead.locality),
        "producto": "StockArMobile",
        "mensaje": campaign_message,
        "asunto": render_merge(_clean(campaign.subject), lead),
        "trial_url": (
            f"{_clean(current_app.config.get('APP_URL')).rstrip('/')}/auth/register?selected_plan=trial"
            if _clean(current_app.config.get("APP_URL"))
            else ""
        ),
    }
    fields = get_commercial_whatsapp_parameter_fields(campaign)
    unknown = [field for field in fields if field not in values]
    if unknown:
        raise ValueError(f"Campos de plantilla WhatsApp no soportados: {', '.join(unknown)}")
    return [values[field] for field in fields]


def _send_whatsapp(recipient, campaign) -> tuple[bool, str, str]:
    from services.ai_agent.whatsapp_service import WhatsAppService
    from services.ai_agent.config_service import get_whatsapp_connection
    from services.saas_commercial_whatsapp import get_commercial_company

    company = get_commercial_company()
    if company is None:
        return False, "Canal WhatsApp Comercial no inicializado.", ""
    connection = get_whatsapp_connection(company)
    if not connection.get("enabled") or not connection.get("phone_number_id") or not connection.get("access_token"):
        return False, "WhatsApp Comercial no está configurado para envío.", ""

    template_name = _clean(campaign.whatsapp_template_name) or _clean(connection.get("template_name"))
    template_language = _clean(campaign.whatsapp_template_language) or _clean(connection.get("template_language")) or "es_AR"
    if not template_name:
        return False, "No hay una plantilla WhatsApp aprobada configurada.", ""

    destination = normalize_whatsapp_destination(recipient.destination)
    if not destination or not 11 <= len(destination) <= 15:
        return False, "El número de WhatsApp no tiene un formato internacional válido.", ""
    # Older drafts may already contain a national-format destination. Normalize
    # again at dispatch time so retrying those recipients is safe as well.
    recipient.destination = destination

    parameters = _whatsapp_template_parameters(campaign, recipient.lead)
    result = WhatsAppService.send_template(
        company,
        to=destination,
        template_name=template_name,
        template_language=template_language,
        body_parameters=parameters,
    )
    messages = result.get("messages") if isinstance(result, dict) else None
    provider_id = ""
    if isinstance(messages, list) and messages and isinstance(messages[0], dict):
        provider_id = str(messages[0].get("id") or "").strip()
    if not provider_id:
        return False, "WhatsApp API no confirmó el ID del mensaje.", ""
    return True, "sent", provider_id


def _recover_stale_campaign_claims(db_session, campaign_id: int, now) -> int:
    """Return stale recipient claims to pending so a crashed worker can recover them."""
    from app import SaaSCampaignRecipient

    cutoff = now - timedelta(minutes=30)
    query = (
        db_session.query(SaaSCampaignRecipient)
        .filter(
            SaaSCampaignRecipient.campaign_id == campaign_id,
            SaaSCampaignRecipient.status == "sending",
            SaaSCampaignRecipient.updated_at < cutoff,
        )
    )
    recovered = 0
    for recipient in query.all():
        recipient.status = "pending"
        recipient.error_reason = None
        recipient.updated_at = now
        recovered += 1
    if recovered:
        db_session.flush()
    return recovered


def _claim_campaign_recipient(db_session, recipient_id: int, now) -> bool:
    """Atomically claim one pending recipient before any external provider call."""
    from app import SaaSCampaignRecipient

    updated = (
        db_session.query(SaaSCampaignRecipient)
        .filter(
            SaaSCampaignRecipient.id == recipient_id,
            SaaSCampaignRecipient.status == "pending",
        )
        .update(
            {
                SaaSCampaignRecipient.status: "sending",
                SaaSCampaignRecipient.error_reason: "Envío en curso.",
                SaaSCampaignRecipient.updated_at: now,
            },
            synchronize_session=False,
        )
    )
    if updated != 1:
        return False
    db_session.flush()
    return True


def _finalize_campaign_status(campaign, recipients) -> str | None:
    """Set a terminal status only after all recipients leave pending/sending."""
    from app import utcnow

    pending = sum(1 for recipient in recipients if recipient.status in {"pending", "sending"})
    if pending:
        return None

    sent = sum(1 for recipient in recipients if recipient.status == "sent")
    failed = sum(1 for recipient in recipients if recipient.status == "failed")
    skipped = sum(1 for recipient in recipients if recipient.status == "skipped")

    if sent > 0 and failed == 0:
        status = "ENVIADA"
    elif sent > 0 and (failed > 0 or skipped > 0):
        status = "ENVIADA_PARCIAL"
    elif failed > 0:
        status = "FALLIDA"
    elif skipped > 0:
        status = "SIN_ENVIO"
    else:
        # No recipients means there was nothing to send.
        status = "SIN_ENVIO"

    campaign.status = status
    campaign.finished_at = utcnow()
    return status


def dispatch_due_campaigns(db_session, *, limit: int = 20, per_campaign: int = 50, campaign_id: int | None = None) -> dict:
    from app import SaaSCampaign, SaaSCampaignEvent, SaaSCampaignRecipient, utcnow
    from flask import current_app

    now = utcnow()
    marketing_enabled = str(current_app.config.get("SAAS_MARKETING_SEND_ENABLED", "0")).lower() in {"1", "true", "yes", "on"}
    campaign_query = SaaSCampaign.query.filter(
        SaaSCampaign.status.in_({"APROBADA", "ENVIANDO"}),
        SaaSCampaign.scheduled_at.is_(None) | (SaaSCampaign.scheduled_at <= now),
    )
    if campaign_id is not None:
        campaign_query = campaign_query.filter(SaaSCampaign.id == int(campaign_id))
    campaigns = campaign_query.order_by(SaaSCampaign.id.asc()).limit(limit).all()
    summary = {
        "campaigns": 0,
        "sent": 0,
        "failed": 0,
        "skipped": 0,
        "disabled": 0,
        "blocked": 0,
        "claimed": 0,
    }

    for campaign in campaigns:
        if not marketing_enabled:
            summary["disabled"] += 1
            continue

        if campaign.channel in {"whatsapp", "both"}:
            try:
                from services.saas_commercial_whatsapp import validate_commercial_whatsapp_template
                template_check = validate_commercial_whatsapp_template(
                    campaign.whatsapp_template_name,
                    campaign.whatsapp_template_language or "es_AR",
                )
            except Exception as exc:
                template_check = {"ok": False, "detail": str(exc)[:240]}
            if template_check.get("ok"):
                parameter_fields = get_commercial_whatsapp_parameter_fields(campaign)
                expected_parameters = int(template_check.get("variable_count") or 0)
                mapping_valid = (
                    len(parameter_fields) == expected_parameters
                    and all(field in COMMERCIAL_WHATSAPP_PARAMETER_FIELDS for field in parameter_fields)
                )
                if not mapping_valid:
                    template_check = {
                        **template_check,
                        "ok": False,
                        "detail": (
                            f"La plantilla requiere {expected_parameters} parámetro(s), "
                            f"pero la campaña tiene {len(parameter_fields)}. "
                            "Volvé a editar la campaña y asigná un campo a cada variable."
                        ),
                    }
            if not template_check.get("ok"):
                summary["blocked"] += 1
                current_app.logger.warning(
                    "Commercial campaign id=%s blocked before WhatsApp dispatch: %s",
                    campaign.id,
                    str(template_check.get("detail") or "template or variable mapping is not ready")[:240],
                )
                continue

        campaign.status = "ENVIANDO"
        campaign.started_at = campaign.started_at or now
        db_session.flush()

        _recover_stale_campaign_claims(db_session, campaign.id, now)
        db_session.commit()

        candidate_ids = [
            row.id
            for row in (
                SaaSCampaignRecipient.query
                .filter_by(campaign_id=campaign.id, status="pending")
                .order_by(SaaSCampaignRecipient.id.asc())
                .limit(per_campaign)
                .all()
            )
        ]

        for recipient_id in candidate_ids:
            claim_now = utcnow()
            if not _claim_campaign_recipient(db_session, recipient_id, claim_now):
                # Another worker claimed this recipient first.
                continue

            summary["claimed"] += 1
            db_session.commit()
            recipient = db_session.get(SaaSCampaignRecipient, recipient_id)
            if recipient is None:
                continue

            lead = recipient.lead
            try:
                if lead.do_not_contact:
                    recipient.status = "skipped"
                    recipient.error_reason = "Lead bloqueado en el momento del envío."
                    recipient.updated_at = utcnow()
                    campaign.skipped_count += 1
                    summary["skipped"] += 1
                elif recipient.channel == "email" and not _campaign_email_is_valid(lead, recipient.destination):
                    recipient.status = "skipped"
                    recipient.error_reason = "Dirección de email inválida o modificada después de preparar la audiencia."
                    recipient.updated_at = utcnow()
                    campaign.skipped_count += 1
                    summary["skipped"] += 1
                elif recipient.channel == "whatsapp" and _lead_whatsapp_destination(lead) != normalize_whatsapp_destination(recipient.destination):
                    recipient.status = "skipped"
                    recipient.error_reason = "Número de WhatsApp modificado después de preparar la audiencia."
                    recipient.updated_at = utcnow()
                    campaign.skipped_count += 1
                    summary["skipped"] += 1
                elif not _consent_is_eligible(
                    recipient.channel,
                    lead.email_consent_status if recipient.channel == "email" else lead.whatsapp_consent_status,
                ):
                    recipient.status = "skipped"
                    recipient.error_reason = f"Consentimiento {recipient.channel} no vigente."
                    recipient.updated_at = utcnow()
                    campaign.skipped_count += 1
                    summary["skipped"] += 1
                else:
                    if recipient.channel == "email":
                        ok, detail = _send_email(recipient, campaign)
                        provider_id = ""
                    else:
                        ok, detail, provider_id = _send_whatsapp(recipient, campaign)

                    if not ok:
                        recipient.status = "failed"
                        recipient.error_reason = detail
                        recipient.failed_at = utcnow()
                        recipient.updated_at = recipient.failed_at
                        campaign.failed_count += 1
                        summary["failed"] += 1
                    else:
                        recipient.status = "sent"
                        recipient.error_reason = None
                        recipient.provider_message_id = provider_id or recipient.provider_message_id
                        recipient.provider_status = "accepted" if provider_id else "sent"
                        recipient.sent_at = utcnow()
                        recipient.updated_at = recipient.sent_at
                        recipient.lead.last_contacted_at = recipient.sent_at
                        recipient.lead.last_contact_channel = recipient.channel
                        recipient.lead.contact_count = (recipient.lead.contact_count or 0) + 1
                        if recipient.lead.status == "nuevo":
                            recipient.lead.status = "contactado"
                        campaign.sent_count += 1
                        summary["sent"] += 1
                        db_session.add(
                            SaaSCampaignEvent(
                                campaign_id=campaign.id,
                                recipient_id=recipient.id,
                                event_type="sent",
                                metadata_json=json.dumps(
                                    {"channel": recipient.channel, "provider_message_id": provider_id},
                                    ensure_ascii=False,
                                ),
                                created_at=utcnow(),
                            )
                        )
            except Exception as exc:
                recipient.status = "failed"
                recipient.error_reason = str(exc)[:2000]
                recipient.failed_at = utcnow()
                recipient.updated_at = recipient.failed_at
                campaign.failed_count += 1
                summary["failed"] += 1
            db_session.commit()

        recipients = SaaSCampaignRecipient.query.filter_by(campaign_id=campaign.id).all()
        terminal_status = _finalize_campaign_status(campaign, recipients)
        campaign.target_count = len(recipients)
        db_session.commit()
        summary["campaigns"] += 1
        if terminal_status:
            summary.setdefault("final_statuses", {})[terminal_status] = summary.setdefault("final_statuses", {}).get(terminal_status, 0) + 1

    return summary


# The SuperAdmin acquisition CRM has its own campaign engine, separate from
# tenant Marketing IA. Run it in the web process so it does not depend on the
# legacy Render cron. Delivery remains fail-closed behind SAAS_MARKETING_SEND_ENABLED.
_CRM_CAMPAIGN_WORKER_LOCK = threading.Lock()
_CRM_CAMPAIGN_WORKER_STARTED = False


def crm_campaign_dispatch_worker_started() -> bool:
    """Report whether this process has initialized the in-process CRM dispatcher."""
    return bool(_CRM_CAMPAIGN_WORKER_STARTED)


def start_crm_campaign_dispatch_worker(flask_app, *, poll_interval: int = 15) -> bool:
    """Start the SuperAdmin CRM campaign dispatcher without an external cron."""
    if flask_app.testing or "pytest" in sys.modules:
        return False

    global _CRM_CAMPAIGN_WORKER_STARTED
    with _CRM_CAMPAIGN_WORKER_LOCK:
        if _CRM_CAMPAIGN_WORKER_STARTED:
            return False
        _CRM_CAMPAIGN_WORKER_STARTED = True

    def _run():
        while True:
            try:
                if not flask_app.config.get("SAAS_MARKETING_SEND_ENABLED", False):
                    time.sleep(poll_interval)
                    continue

                with flask_app.app_context():
                    from app import db
                    result = dispatch_due_campaigns(db.session, limit=20, per_campaign=50)
                    if any(result.get(key) for key in ("sent", "failed", "skipped", "claimed")):
                        flask_app.logger.info(
                            "CRM auto-dispatch campaigns=%s sent=%s failed=%s skipped=%s claimed=%s",
                            result.get("campaigns", 0),
                            result.get("sent", 0),
                            result.get("failed", 0),
                            result.get("skipped", 0),
                            result.get("claimed", 0),
                        )
                    db.session.remove()
            except Exception:
                flask_app.logger.exception("CRM in-process campaign dispatch worker cycle failed")
                try:
                    with flask_app.app_context():
                        from app import db
                        db.session.rollback()
                        db.session.remove()
                except Exception:
                    flask_app.logger.exception("CRM campaign worker could not clean up its database session")
            time.sleep(poll_interval)

    thread = threading.Thread(
        target=_run,
        name="stockarmobile-crm-campaign-dispatch",
        daemon=True,
    )
    thread.start()
    flask_app.logger.info("CRM in-process campaign dispatch worker started (poll=%ss)", poll_interval)
    return True


def campaign_metrics(db_session, campaign_id: int) -> dict:
    from app import SaaSCampaignRecipient

    base = SaaSCampaignRecipient.query.filter_by(campaign_id=campaign_id)
    return {
        "total": base.count(),
        "pending": base.filter_by(status="pending").count(),
        "sent": base.filter_by(status="sent").count(),
        "failed": base.filter_by(status="failed").count(),
        "skipped": base.filter_by(status="skipped").count(),
        "opened": base.filter(SaaSCampaignRecipient.opened_at.isnot(None)).count(),
        "clicked": base.filter(SaaSCampaignRecipient.clicked_at.isnot(None)).count(),
        "delivered": base.filter(SaaSCampaignRecipient.delivered_at.isnot(None)).count(),
        "replied": base.filter(SaaSCampaignRecipient.replied_at.isnot(None)).count(),
    }



def capture_inbound_email(*, sender_email: str, subject: str = "", text: str = "", html: str = "", external_message_id: str = "", recipient_email: str = "", thread_id: str = "", rfc_message_id: str = "", references: str = "") -> dict:
    """Register an inbound commercial email against the SaaS CRM and conversation."""
    from stockarmobile.models.conversations import Conversation, ConversationMessage, ConversationParticipant
    from app import SaaSLead, SaaSLeadConsent, db
    from services.saas_commercial_whatsapp import ensure_commercial_agent, get_commercial_company, _superadmin_actor_id

    email = str(sender_email or "").strip().lower()
    if not email or not EMAIL_RE.match(email):
        raise ValueError("El remitente del email no es válido.")
    company = get_commercial_company()
    if company is None:
        raise RuntimeError("El canal Comercial no está inicializado.")
    agent = ensure_commercial_agent(company.id)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    message_id = str(external_message_id or "").strip()[:255] or None

    lead = (SaaSLead.query.filter(db.func.lower(SaaSLead.email) == email).order_by(SaaSLead.id.desc()).first())
    if lead is None:
        actor_id = _superadmin_actor_id()
        if actor_id is None:
            raise RuntimeError("No existe un usuario SuperAdmin activo para registrar el lead.")
        lead = SaaSLead(company_name="Prospecto Email", contact_name=email.split("@", 1)[0][:160], email=email[:160], source="email_comercial", status="nuevo", priority="media", notes="", whatsapp_consent_status="unknown", email_consent_status="unknown", phone_consent_status="unknown", do_not_contact=False, created_by_user_id=actor_id, company_id=None, captured_at=now, validated_at=now)
        db.session.add(lead)
        db.session.flush()
        db.session.add(SaaSLeadConsent(lead_id=lead.id, whatsapp_status="unknown", email_status="unknown", phone_status="unknown", unsubscribe_token=secrets.token_urlsafe(36), created_at=now, updated_at=now))

    external_conversation_id = f"email:{email}"
    conversation = (Conversation.query.filter_by(company_id=company.id, channel="email_commercial", external_conversation_id=external_conversation_id).order_by(Conversation.id.desc()).first())
    if conversation is None:
        conversation = Conversation(company_id=company.id, agent_id=agent.id, channel="email_commercial", external_conversation_id=external_conversation_id, status="open", metadata_json={}, created_at=now, updated_at=now)
        db.session.add(conversation)
        db.session.flush()
        db.session.add(ConversationParticipant(conversation_id=conversation.id, company_id=company.id, participant_type="prospect", participant_id=lead.id, display_name=lead.contact_name or email, created_at=now))

    conversation_metadata = dict(conversation.metadata_json or {})
    conversation_metadata.update({
        "lead_id": lead.id,
        "sender_email": email,
        "recipient_email": str(recipient_email or "")[:160],
        "subject": str(subject or "")[:500],
        "gmail_thread_id": str(thread_id or "").strip()[:255],
        "rfc_message_id": str(rfc_message_id or "").strip()[:998],
        "references": str(references or "").strip()[:2000],
    })
    conversation.metadata_json = conversation_metadata

    if message_id:
        metadata = conversation.metadata_json if isinstance(conversation.metadata_json, dict) else {}
        deleted_ids = metadata.get("crm_deleted_external_message_ids")
        if isinstance(deleted_ids, list) and message_id in deleted_ids:
            return {"status": "ignored_deleted", "lead_id": lead.id, "conversation_id": conversation.id}

        duplicate = ConversationMessage.query.filter_by(company_id=company.id, conversation_id=conversation.id, external_message_id=message_id).first()
        if duplicate is not None:
            duplicate_metadata = dict(duplicate.metadata_json or {})
            duplicate_metadata.update({
                "channel": "email_commercial",
                "sender_email": email,
                "recipient_email": str(recipient_email or "")[:160],
                "subject": str(subject or "")[:500],
                "gmail_thread_id": str(thread_id or "").strip()[:255],
                "rfc_message_id": str(rfc_message_id or "").strip()[:998],
                "references": str(references or "").strip()[:2000],
            })
            duplicate.metadata_json = duplicate_metadata
            db.session.commit()
            return {"status": "duplicate", "lead_id": lead.id, "conversation_id": conversation.id, "message_id": duplicate.id}

    body = (str(text or "").strip() or str(html or "").strip())[:20000] or "(Email sin contenido de texto)"
    content = f"Asunto: {str(subject or '').strip()[:500]}\n\n{body}".strip()
    message = ConversationMessage(company_id=company.id, conversation_id=conversation.id, sender_type="user", sender_id=None, role="user", content=content, content_type="email", external_message_id=message_id, idempotency_key=f"email-inbound:{message_id}" if message_id else None, metadata_json={
        "channel": "email_commercial",
        "sender_email": email,
        "recipient_email": str(recipient_email or "")[:160],
        "subject": str(subject or "")[:500],
        "gmail_thread_id": str(thread_id or "").strip()[:255],
        "rfc_message_id": str(rfc_message_id or "").strip()[:998],
        "references": str(references or "").strip()[:2000],
    }, created_at=now)
    db.session.add(message)
    lead.last_contacted_at = now
    lead.last_contact_channel = "email"
    lead.contact_count = int(lead.contact_count or 0) + 1
    if lead.status == "nuevo":
        lead.status = "contactado"
    lead.updated_at = now
    conversation.updated_at = now
    db.session.commit()
    return {"status": "received", "lead_id": lead.id, "conversation_id": conversation.id, "message_id": message.id}
