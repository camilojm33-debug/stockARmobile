"""Import/export seguro de clientes mediante archivos XLSX.

La importación trabaja únicamente sobre clientes de la empresa actual y no permite
modificar campos internos, credenciales, tokens ni compañía.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter


MAX_IMPORT_ROWS = 10000
EXCEL_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# Campos que el usuario puede importar/exportar. company_id, token y timestamps
# quedan fuera deliberadamente por seguridad/integridad.
IMPORT_FIELDS = (
    "id",
    "name",
    "email",
    "phone",
    "whatsapp",
    "address",
    "city",
    "province",
    "postal_code",
    "fiscal_legal_name",
    "fiscal_doc_type",
    "fiscal_doc_number",
    "fiscal_iva_condition_id",
    "birthday",
    "balance",
    "credit_limit",
    "notes",
    "observations",
    "email_marketing_consent",
    "whatsapp_marketing_consent",
    "whatsapp_marketing_consent_evidence",
    "account_current_enabled",
    "active",
)

DISPLAY_HEADERS = {
    "id": "id",
    "name": "nombre",
    "email": "email",
    "phone": "telefono",
    "whatsapp": "whatsapp",
    "address": "direccion",
    "city": "ciudad",
    "province": "provincia",
    "postal_code": "codigo_postal",
    "fiscal_legal_name": "razon_social_fiscal",
    "fiscal_doc_type": "tipo_documento_fiscal",
    "fiscal_doc_number": "numero_documento_fiscal",
    "fiscal_iva_condition_id": "condicion_iva_receptor_id",
    "birthday": "fecha_nacimiento",
    "balance": "saldo",
    "credit_limit": "limite_credito",
    "notes": "notas",
    "observations": "observaciones",
    "email_marketing_consent": "consentimiento_email",
    "whatsapp_marketing_consent": "consentimiento_whatsapp",
    "whatsapp_marketing_consent_evidence": "evidencia_consentimiento_whatsapp",
    "account_current_enabled": "cuenta_corriente_habilitada",
    "active": "activo",
}

ALIASES = {
    "id": {"id", "cliente id", "id cliente", "codigo cliente", "codigo"},
    "name": {"name", "nombre", "cliente", "razon social", "razon_social", "nombre cliente", "nombre completo"},
    "email": {"email", "correo", "correo electronico", "correo electrónico", "mail"},
    "phone": {"phone", "telefono", "tel", "telefono fijo", "celular", "movil", "móvil"},
    "whatsapp": {"whatsapp", "whatsapp telefono", "whatsapp tel", "wa"},
    "address": {"address", "direccion", "dirección", "domicilio", "calle"},
    "city": {"city", "ciudad", "localidad"},
    "province": {"province", "provincia", "estado"},
    "postal_code": {"postal code", "postal_code", "codigo postal", "código postal", "cp"},
    "fiscal_legal_name": {"fiscal legal name", "fiscal_legal_name", "razon social fiscal", "razón social fiscal", "nombre fiscal", "denominacion fiscal"},
    "fiscal_doc_type": {"fiscal doc type", "fiscal_doc_type", "tipo documento fiscal", "tipo de documento fiscal", "tipo documento arca"},
    "fiscal_doc_number": {"fiscal doc number", "fiscal_doc_number", "numero documento fiscal", "número documento fiscal", "documento fiscal", "numero documento arca"},
    "fiscal_iva_condition_id": {"fiscal iva condition id", "fiscal_iva_condition_id", "condicion iva receptor id", "condición iva receptor id", "condicion frente al iva id"},
    "birthday": {"birthday", "cumpleanos", "cumpleaños", "fecha nacimiento", "fecha de nacimiento", "nacimiento"},
    "balance": {"balance", "saldo", "cuenta corriente", "deuda", "saldo actual"},
    "credit_limit": {"credit limit", "credit_limit", "limite credito", "límite crédito", "limite de credito", "límite de crédito", "credito maximo"},
    "notes": {"notes", "notas", "nota"},
    "observations": {"observations", "observaciones", "observacion", "observación"},
    "email_marketing_consent": {"email marketing consent", "email_marketing_consent", "consentimiento email", "consentimiento de email", "marketing email"},
    "whatsapp_marketing_consent": {"whatsapp marketing consent", "whatsapp_marketing_consent", "consentimiento whatsapp", "consentimiento de whatsapp", "marketing whatsapp"},
    "whatsapp_marketing_consent_evidence": {"whatsapp consent evidence", "whatsapp_marketing_consent_evidence", "evidencia consentimiento whatsapp", "evidencia permiso whatsapp"},
    "account_current_enabled": {"account current enabled", "account_current_enabled", "cuenta corriente habilitada", "cuenta corriente activa", "cc habilitada"},
    "active": {"active", "activo", "estado", "habilitado", "habilitada"},
}

CONSENT_VALUES = {
    "unknown": "unknown",
    "desconocido": "unknown",
    "sin definir": "unknown",
    "no definido": "unknown",
    "pendiente": "unknown",
    "opted_in": "opted_in",
    "opt in": "opted_in",
    "si": "opted_in",
    "sí": "opted_in",
    "acepta": "opted_in",
    "aceptado": "opted_in",
    "true": "opted_in",
    "1": "opted_in",
    "yes": "opted_in",
    "opted_out": "opted_out",
    "opt out": "opted_out",
    "no": "opted_out",
    "rechaza": "opted_out",
    "rechazado": "opted_out",
    "false": "opted_out",
    "0": "opted_out",
}

TRUE_VALUES = {"1", "true", "verdadero", "si", "sí", "yes", "y", "activo", "activa", "habilitado", "habilitada", "on"}
FALSE_VALUES = {"0", "false", "falso", "no", "n", "inactivo", "inactiva", "deshabilitado", "deshabilitada", "off"}


class ClientImportError(ValueError):
    pass


def normalize_header(value: Any) -> str:
    text = str(value or "").strip().lower()
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def normalize_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", normalize_header(value))


def normalize_text(value: Any) -> str:
    return str(value or "").strip()


def parse_numeric(value: Any, field_label: str, *, default: Decimal | None = None) -> Decimal | None:
    if value in (None, ""):
        return default
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    normalized = normalize_text(value)
    normalized = re.sub(r"(?i)(ars|usd|eur|mxn|brl|\$|€|£)", "", normalized)
    normalized = re.sub(r"[^0-9,.-]", "", normalized.replace(" ", ""))
    if not normalized:
        return default
    if "," in normalized and "." in normalized:
        if normalized.rfind(",") > normalized.rfind("."):
            normalized = normalized.replace(".", "").replace(",", ".")
        else:
            normalized = normalized.replace(",", "")
    elif "," in normalized:
        normalized = normalized.replace(",", ".")
    try:
        return Decimal(normalized)
    except (InvalidOperation, ValueError) as exc:
        raise ClientImportError(f"Valor numérico inválido en {field_label}: {value!r}") from exc


def parse_bool(value: Any, field_label: str, *, default: bool = False) -> bool:
    if value in (None, ""):
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    normalized = normalize_header(value)
    if normalized in TRUE_VALUES:
        return True
    if normalized in FALSE_VALUES:
        return False
    raise ClientImportError(f"Valor booleano inválido en {field_label}: {value!r}. Usá Sí/No.")


def parse_consent(value: Any, field_label: str, *, default: str = "unknown") -> str:
    if value in (None, ""):
        return default
    normalized = normalize_header(value)
    consent_values = {normalize_header(key): val for key, val in CONSENT_VALUES.items()}
    if normalized in consent_values:
        return consent_values[normalized]
    raise ClientImportError(
        f"Consentimiento inválido en {field_label}: {value!r}. Usá unknown, opted_in u opted_out."
    )


def parse_optional_positive_int(
    value: Any, field_label: str, *, allowed_values: set[int] | None = None
) -> int | None:
    if value in (None, ""):
        return None
    try:
        if isinstance(value, float) and value.is_integer():
            parsed = int(value)
        else:
            parsed = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ClientImportError(f"Valor inválido en {field_label}: {value!r}. Usá un número entero positivo.") from exc
    if parsed <= 0:
        raise ClientImportError(f"Valor inválido en {field_label}: debe ser un número entero positivo.")
    if allowed_values is not None and parsed not in allowed_values:
        allowed = ", ".join(str(item) for item in sorted(allowed_values))
        raise ClientImportError(f"Valor no admitido en {field_label}: {parsed}. Valores permitidos: {allowed}.")
    return parsed


def validate_fiscal_receiver_fields(record: dict[str, Any]) -> None:
    doc_type = record.get("fiscal_doc_type")
    doc_number = record.get("fiscal_doc_number")
    iva_condition = record.get("fiscal_iva_condition_id")

    if doc_number and not doc_type:
        raise ClientImportError("Hay un número de documento fiscal sin tipo de documento. Completá ambas columnas.")
    if doc_type and doc_number:
        if doc_type in {80, 86, 87}:
            if len(doc_number) != 11:
                raise ClientImportError("CUIT, CUIL y CDI deben tener exactamente 11 dígitos.")
            from services.fiscal.certificates import normalize_cuit
            try:
                normalize_cuit(doc_number)
            except Exception as exc:
                raise ClientImportError("El CUIT/CUIL/CDI del cliente no supera la validación de dígito verificador.") from exc
        elif doc_type == 96 and not 7 <= len(doc_number) <= 8:
            raise ClientImportError("El DNI del cliente debe tener 7 u 8 dígitos.")
        elif doc_type == 99 and doc_number != "0":
            raise ClientImportError("Consumidor final debe usar número de documento 0.")

    if doc_type == 99 and iva_condition not in (None, 5):
        raise ClientImportError("Consumidor final debe tener condición IVA 5.")
    if iva_condition == 5 and doc_type not in (None, 99):
        raise ClientImportError("La condición IVA 5 debe usarse con documento Consumidor Final.")


def parse_fiscal_document_number(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    raw = normalize_text(value)
    digits = re.sub(r"\D", "", raw)
    if not digits or len(digits) > 20:
        raise ClientImportError("Número de documento fiscal inválido. Revisá la columna numero_documento_fiscal.")
    return digits


def parse_date(value: Any, field_label: str) -> date | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)):
        # openpyxl deja seriales numéricos si el Excel perdió formato de fecha.
        from openpyxl.utils.datetime import from_excel
        try:
            return from_excel(value).date() if isinstance(from_excel(value), datetime) else from_excel(value)
        except Exception as exc:
            raise ClientImportError(f"Fecha inválida en {field_label}: {value!r}") from exc
    text_value = normalize_text(value)
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(text_value, fmt).date()
        except ValueError:
            continue
    raise ClientImportError(
        f"Fecha inválida en {field_label}: {value!r}. Usá DD/MM/AAAA o AAAA-MM-DD."
    )


def classify_headers(raw_headers: tuple[Any, ...]) -> dict[str, int]:
    normalized_aliases = {
        field: {normalize_key(alias) for alias in aliases}
        for field, aliases in ALIASES.items()
    }
    positions: dict[str, int] = {}
    for idx, raw in enumerate(raw_headers):
        compact = normalize_key(raw)
        if not compact:
            continue
        for field, accepted in normalized_aliases.items():
            if compact in accepted and field not in positions:
                positions[field] = idx
                break
    return positions


def find_header_row(workbook) -> tuple[Any, int, dict[str, int]]:
    for sheet in workbook.worksheets:
        for row_number, raw_row in enumerate(
            sheet.iter_rows(min_row=1, max_row=20, values_only=True), start=1
        ):
            positions = classify_headers(raw_row)
            if "name" in positions:
                return sheet, row_number, positions
    raise ClientImportError(
        "No se encontró una fila de encabezados válida. Debe existir al menos la columna Nombre."
    )


def _cell(row: tuple[Any, ...], positions: dict[str, int], field: str, default: Any = None) -> Any:
    index = positions.get(field)
    if index is None or index >= len(row):
        return default
    value = row[index]
    return default if value is None else value


def build_records(upload) -> list[dict[str, Any]]:
    if not upload or not upload.filename:
        raise ClientImportError("Seleccioná un archivo Excel .xlsx.")
    if not upload.filename.lower().endswith(".xlsx"):
        raise ClientImportError("El archivo debe ser .xlsx.")

    workbook = load_workbook(upload, read_only=True, data_only=True)
    try:
        sheet, header_row, positions = find_header_row(workbook)
        records: list[dict[str, Any]] = []
        identity_keys: dict[str, int] = {}

        for row_number, raw_row in enumerate(
            sheet.iter_rows(min_row=header_row + 1, values_only=True),
            start=header_row + 1,
        ):
            if row_number > MAX_IMPORT_ROWS + header_row:
                raise ClientImportError(f"El archivo supera el límite de {MAX_IMPORT_ROWS} filas.")

            raw_values = list(raw_row)
            if not any(value not in (None, "") for value in raw_values):
                continue

            name = normalize_text(_cell(raw_row, positions, "name"))
            if not name:
                raise ClientImportError(f"Fila {row_number}: el nombre es obligatorio.")

            raw_id = _cell(raw_row, positions, "id")
            client_id = None
            if raw_id not in (None, ""):
                try:
                    client_id = int(float(raw_id))
                except (TypeError, ValueError) as exc:
                    raise ClientImportError(f"Fila {row_number}: ID de cliente inválido: {raw_id!r}") from exc
                if client_id <= 0:
                    raise ClientImportError(f"Fila {row_number}: ID de cliente inválido: {raw_id!r}")

            email = normalize_text(_cell(raw_row, positions, "email")) or None
            phone = normalize_text(_cell(raw_row, positions, "phone")) or None
            whatsapp = normalize_text(_cell(raw_row, positions, "whatsapp")) or None

            # Una fila duplicada dentro del mismo archivo se rechaza en vez de
            # sobrescribir silenciosamente una fila anterior.
            identity = None
            if client_id:
                identity = f"id:{client_id}"
            elif email:
                identity = f"email:{normalize_key(email)}"
            elif whatsapp:
                identity = f"whatsapp:{normalize_key(whatsapp)}"
            elif phone:
                identity = f"phone:{normalize_key(phone)}"
            if identity:
                if identity in identity_keys:
                    raise ClientImportError(
                        f"Fila {row_number}: cliente duplicado dentro del archivo; "
                        f"ya aparece en la fila {identity_keys[identity]}."
                    )
                identity_keys[identity] = row_number

            whatsapp_consent = parse_consent(
                _cell(raw_row, positions, "whatsapp_marketing_consent"),
                "consentimiento_whatsapp",
            )
            whatsapp_consent_evidence = normalize_text(
                _cell(raw_row, positions, "whatsapp_marketing_consent_evidence")
            )
            if whatsapp_consent == "opted_in" and not whatsapp_consent_evidence:
                raise ClientImportError(
                    f"Fila {row_number}: registrá evidencia del consentimiento de WhatsApp antes de habilitar campañas."
                )
            record = {
                    "row_number": row_number,
                    "id": client_id,
                    "name": name,
                    "email": email,
                    "phone": phone,
                    "whatsapp": whatsapp,
                    "address": normalize_text(_cell(raw_row, positions, "address")) or None,
                    "city": normalize_text(_cell(raw_row, positions, "city")) or None,
                    "province": normalize_text(_cell(raw_row, positions, "province")) or None,
                    "postal_code": normalize_text(_cell(raw_row, positions, "postal_code")) or None,
                    "fiscal_legal_name": normalize_text(_cell(raw_row, positions, "fiscal_legal_name")) or None,
                    "fiscal_doc_type": parse_optional_positive_int(
                        _cell(raw_row, positions, "fiscal_doc_type"),
                        "tipo_documento_fiscal",
                        allowed_values={80, 86, 87, 96, 99},
                    ),
                    "fiscal_doc_number": parse_fiscal_document_number(_cell(raw_row, positions, "fiscal_doc_number")),
                    "fiscal_iva_condition_id": parse_optional_positive_int(
                        _cell(raw_row, positions, "fiscal_iva_condition_id"),
                        "condicion_iva_receptor_id",
                        allowed_values={1, 4, 5, 6, 7, 8, 9, 10, 13, 15, 16},
                    ),
                    "birthday": parse_date(_cell(raw_row, positions, "birthday"), "fecha_nacimiento"),
                    "balance": parse_numeric(_cell(raw_row, positions, "balance"), "saldo", default=Decimal("0.00")),
                    "credit_limit": parse_numeric(_cell(raw_row, positions, "credit_limit"), "limite_credito", default=Decimal("0.00")),
                    "notes": normalize_text(_cell(raw_row, positions, "notes")) or None,
                    "observations": normalize_text(_cell(raw_row, positions, "observations")) or None,
                    "email_marketing_consent": parse_consent(_cell(raw_row, positions, "email_marketing_consent"), "consentimiento_email"),
                    "whatsapp_marketing_consent": whatsapp_consent,
                    "whatsapp_marketing_consent_evidence": whatsapp_consent_evidence,
                    "account_current_enabled": parse_bool(_cell(raw_row, positions, "account_current_enabled"), "cuenta_corriente_habilitada", default=False),
                    "active": parse_bool(_cell(raw_row, positions, "active"), "activo", default=True),
                }
            validate_fiscal_receiver_fields(record)
            records.append(record)
        if not records:
            raise ClientImportError("No se encontraron clientes para importar.")
        return records
    finally:
        workbook.close()


def _build_identity_lookup(Client, scope_query, records):
    ids = {r["id"] for r in records if r["id"]}
    emails = {r["email"] for r in records if r["email"]}
    phones = {r["phone"] for r in records if r["phone"]}
    whatsapps = {r["whatsapp"] for r in records if r["whatsapp"]}

    clients = scope_query(Client.query, Client).filter(Client.id.in_(ids)).all() if ids else []
    clients += scope_query(Client.query, Client).filter(Client.email.in_(emails)).all() if emails else []
    clients += scope_query(Client.query, Client).filter(Client.phone.in_(phones)).all() if phones else []
    clients += scope_query(Client.query, Client).filter(Client.whatsapp.in_(whatsapps)).all() if whatsapps else []

    def unique_map(attribute):
        mapping = {}
        conflicts = set()
        for client in clients:
            value = getattr(client, attribute, None)
            if not value:
                continue
            key = normalize_key(value)
            if not key:
                continue
            if key in mapping and mapping[key].id != client.id:
                conflicts.add(key)
            else:
                mapping[key] = client
        for key in conflicts:
            mapping[key] = None
        return mapping

    by_id = {c.id: c for c in clients}
    by_email = unique_map("email")
    by_phone = unique_map("phone")
    by_whatsapp = unique_map("whatsapp")
    return by_id, by_email, by_phone, by_whatsapp


def resolve_existing(record, lookups):
    by_id, by_email, by_phone, by_whatsapp = lookups
    if record["id"] and record["id"] in by_id:
        return by_id[record["id"]]
    for field, mapping, label in (
        ("email", by_email, "email"),
        ("whatsapp", by_whatsapp, "WhatsApp"),
        ("phone", by_phone, "teléfono"),
    ):
        value = record.get(field)
        if not value:
            continue
        match = mapping.get(normalize_key(value), "__missing__")
        if match is None:
            raise ClientImportError(
                f"Fila {record['row_number']}: el {label} coincide con más de un cliente existente. "
                "Usá el ID exportado para actualizarlo con precisión."
            )
        if match != "__missing__":
            return match
    return None


def apply_record(client, record, *, actor_user_id=None):
    fiscal_fields = {
        "fiscal_legal_name", "fiscal_doc_type",
        "fiscal_doc_number", "fiscal_iva_condition_id",
    }
    for field in IMPORT_FIELDS:
        if field in {"id", "whatsapp_marketing_consent", "whatsapp_marketing_consent_evidence"}:
            continue
        # Older spreadsheets and blank fiscal cells must not erase a
        # previously verified fiscal identity on an existing customer.
        if field in fiscal_fields and record.get(field) is None:
            continue
        setattr(client, field, record[field])
    from services.whatsapp_consent_service import record_whatsapp_consent
    status = record["whatsapp_marketing_consent"]
    record_whatsapp_consent(
        client,
        status,
        source="client_import",
        evidence=record.get("whatsapp_marketing_consent_evidence") or (
            "Baja registrada mediante importación de clientes."
            if status == "opted_out" else ""
        ),
        actor_user_id=actor_user_id,
    )


def create_workbook(*, clients, client_stats, include_guide: bool = True) -> BytesIO:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Clientes"

    headers = [
        DISPLAY_HEADERS[field]
        for field in IMPORT_FIELDS
    ] + [
        "compras",
        "total_comprado",
        "presupuestos",
        "total_presupuestado",
    ]
    sheet.append(headers)

    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="2563EB")
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for client in clients:
        stats = client_stats.get(client.id, {})
        row = [
            client.id,
            client.name,
            client.email or "",
            client.phone or "",
            client.whatsapp or "",
            client.address or "",
            client.city or "",
            client.province or "",
            client.postal_code or "",
            getattr(client, "fiscal_legal_name", None) or "",
            getattr(client, "fiscal_doc_type", None) or "",
            getattr(client, "fiscal_doc_number", None) or "",
            getattr(client, "fiscal_iva_condition_id", None) or "",
            client.birthday.isoformat() if client.birthday else "",
            float(client.balance or 0),
            float(client.credit_limit or 0),
            client.notes or "",
            client.observations or "",
            client.email_marketing_consent or "unknown",
            client.whatsapp_marketing_consent or "unknown",
            getattr(client, "whatsapp_marketing_consent_evidence", None) or "",
            "Sí" if client.account_current_enabled else "No",
            "Sí" if client.active else "No",
            stats.get("purchase_count", 0),
            float(stats.get("total_spent", 0)),
            stats.get("quote_count", 0),
            float(stats.get("total_quoted", 0)),
        ]
        sheet.append(row)
        for cell, value in zip(sheet[sheet.max_row], row):
            if isinstance(value, str):
                cell.data_type = "s"

    widths = {
        1: 10, 2: 28, 3: 30, 4: 20, 5: 20, 6: 34, 7: 20, 8: 20, 9: 14,
        10: 28, 11: 18, 12: 24, 13: 24, 14: 16, 15: 14, 16: 16, 17: 34,
        18: 34, 19: 24, 20: 26, 21: 24, 22: 34, 23: 18, 24: 12, 25: 12,
        26: 18, 27: 14, 28: 20,
    }
    for col_idx, width in widths.items():
        sheet.column_dimensions[get_column_letter(col_idx)].width = width
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions

    if include_guide:
        guide = workbook.create_sheet("Guía")
        guide_rows = [
            ("Importación de clientes", "Usá la hoja Clientes para cargar nuevos clientes o actualizar existentes."),
            ("Identificación", "Para actualizar con precisión, conservá el id exportado. Sin id se intenta coincidir por email, WhatsApp o teléfono."),
            ("Campos obligatorios", "nombre es obligatorio."),
            ("Datos fiscales ARCA", "razon_social_fiscal, tipo_documento_fiscal, numero_documento_fiscal y condicion_iva_receptor_id son importables/exportables. Los IDs deben ser enteros positivos; el número de documento se normaliza a dígitos."),
            ("Fechas", "fecha_nacimiento: DD/MM/AAAA o AAAA-MM-DD."),
            ("Valores Sí/No", "cuenta_corriente_habilitada y activo aceptan Sí/No, 1/0, true/false."),
            ("Consentimientos", "consentimiento_email y consentimiento_whatsapp aceptan unknown, opted_in u opted_out. Para importar opted_in en WhatsApp, completá evidencia_consentimiento_whatsapp."),
            ("Columnas informativas", "compras, total_comprado, presupuestos y total_presupuestado son informativas: el sistema las calcula y no las importa."),
            ("Seguridad", "No se exportan/importan company_id, token de baja de marketing, created_at ni updated_at."),
            ("Límite", f"Máximo {MAX_IMPORT_ROWS} filas por importación."),
        ]
        for row in guide_rows:
            guide.append(row)
        guide.column_dimensions["A"].width = 28
        guide.column_dimensions["B"].width = 105
        for cell in guide[1]:
            cell.font = Font(bold=True)
        guide["A1"] = "Tema"
        guide["B1"] = "Detalle"
        guide.freeze_panes = "A2"

    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    return buffer
