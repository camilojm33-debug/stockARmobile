"""Printable representation of an ARCA-authorized WSFEv1 document."""
from __future__ import annotations

from decimal import Decimal
from io import BytesIO
import json
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    Image,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from .exceptions import FiscalAuthorizationError
from .qr_service import create_qr_png


DOC_LABELS = {
    1: "FACTURA A", 2: "NOTA DE DÉBITO A", 3: "NOTA DE CRÉDITO A",
    6: "FACTURA B", 7: "NOTA DE DÉBITO B", 8: "NOTA DE CRÉDITO B",
    11: "FACTURA C", 12: "NOTA DE DÉBITO C", 13: "NOTA DE CRÉDITO C",
    19: "FACTURA E",
}


def _money(value):
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


def _parse_json(value):
    try:
        data = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _build_fiscal_export_pdf(*, document, payload: dict) -> BytesIO:
    """Render the immutable WSFEX service-export snapshot without domestic IVA fields."""
    cmp = payload.get("Cmp") if isinstance(payload.get("Cmp"), dict) else {}
    issuer = payload.get("issuer") if isinstance(payload.get("issuer"), dict) else {}
    receiver = payload.get("receiver") if isinstance(payload.get("receiver"), dict) else {}
    presentation = payload.get("presentation") if isinstance(payload.get("presentation"), dict) else {}
    lines = presentation.get("lines")
    if int(document.cbte_tipo) != 19 or int(cmp.get("Cbte_Tipo") or 0) != 19 or int(cmp.get("Tipo_expo") or 0) != 2:
        raise FiscalAuthorizationError("La fotografía WSFEX no corresponde a una Factura E de servicios.")
    if int(cmp.get("Punto_vta") or 0) != int(document.pos_number) or int(cmp.get("Cbte_nro") or 0) != int(document.cbte_number):
        raise FiscalAuthorizationError("La numeración WSFEX no coincide con el comprobante persistido.")
    if not issuer.get("legal_name") or not issuer.get("address") or not receiver.get("legal_name") or not receiver.get("address"):
        raise FiscalAuthorizationError("La Factura E no conserva la razón social/domicilio del emisor y del comprador.")
    if not isinstance(lines, list) or not lines:
        raise FiscalAuthorizationError("La Factura E no conserva la fotografía inmutable de sus renglones.")
    currency = str(cmp.get("Moneda_Id") or "").strip().upper()
    if len(currency) != 3 or str(document.currency_code or "").upper() != currency:
        raise FiscalAuthorizationError("La moneda de la Factura E no coincide con la fotografía autorizada.")
    try:
        total = _money(cmp.get("Imp_total"))
        if total != _money(document.total_amount):
            raise ValueError("total")
        exchange_rate = Decimal(str(cmp.get("Moneda_ctz") or "1"))
        if not exchange_rate.is_finite() or exchange_rate <= 0:
            raise ValueError("rate")
        raw_date = str(cmp.get("Fecha_cbte") or "")
        if len(raw_date) != 8 or not raw_date.isdigit():
            raise ValueError("date")
        from datetime import datetime
        formatted_date = datetime.strptime(raw_date, "%Y%m%d").strftime("%d/%m/%Y")
        payment_date_raw = str(cmp.get("Fecha_pago") or "")
        payment_date = (
            datetime.strptime(payment_date_raw, "%Y%m%d").strftime("%d/%m/%Y")
            if len(payment_date_raw) == 8 and payment_date_raw.isdigit() else "No informada"
        )
    except (ArithmeticError, TypeError, ValueError) as exc:
        raise FiscalAuthorizationError("Los importes, la fecha o la cotización guardados de la Factura E no son válidos.") from exc

    environment = str(document.environment or "").strip().lower()
    if environment not in {"homologacion", "produccion"}:
        raise FiscalAuthorizationError("La Factura E no conserva un ambiente ARCA válido.")
    output = BytesIO()
    doc = SimpleDocTemplate(
        output, pagesize=A4, rightMargin=16 * mm, leftMargin=16 * mm,
        topMargin=14 * mm, bottomMargin=14 * mm,
        title=f"FACTURA E {document.pos_number:05d}-{document.cbte_number:08d}",
        author="StockArMobile",
    )
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="ExportSmall", parent=styles["Normal"], fontSize=8, leading=10))
    styles.add(ParagraphStyle(name="ExportMuted", parent=styles["Normal"], fontSize=8, leading=10, textColor=colors.HexColor("#555555")))
    styles.add(ParagraphStyle(name="ExportCenter", parent=styles["Normal"], alignment=TA_CENTER, fontSize=9))
    styles.add(ParagraphStyle(name="ExportTitle", parent=styles["Heading1"], alignment=TA_CENTER, fontSize=17, leading=20))
    story = []
    if environment == "homologacion":
        story.extend([
            Paragraph("<b>DOCUMENTO DE PRUEBA - HOMOLOGACIÓN</b>", styles["ExportCenter"]),
            Spacer(1, 3 * mm),
        ])
    number = f"{int(document.pos_number):05d}-{int(document.cbte_number):08d}"
    top = [[
        Paragraph(
            f"<b>{escape(str(issuer['legal_name']))}</b><br/>CUIT: {escape(str(document.issuer_cuit))}<br/>{escape(str(issuer['address']))}",
            styles["Normal"],
        ),
        Paragraph(
            f"<b>FACTURA E · EXPORTACIÓN DE SERVICIOS</b><br/>Punto de venta: {int(document.pos_number):05d}<br/>Comprobante N°: {number}<br/>Fecha: {formatted_date}",
            styles["Normal"],
        ),
    ]]
    top_table = Table(top, colWidths=[91 * mm, 91 * mm])
    top_table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BOX", (0, 0), (-1, -1), 0.8, colors.black),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    story.extend([top_table, Spacer(1, 5 * mm)])
    destination = receiver.get("country_name") or f"Código {receiver.get('country_code') or cmp.get('Dst_cmp')}"
    foreign_tax_id = receiver.get("foreign_tax_id") or cmp.get("Id_impositivo") or cmp.get("Cuit_pais_cliente") or "No informado"
    receiver_table = Table([
        [Paragraph(f"<b>Comprador del exterior:</b> {escape(str(receiver['legal_name']))}", styles["Normal"])],
        [Paragraph(f"<b>Domicilio:</b> {escape(str(receiver['address']))}", styles["ExportSmall"])],
        [Paragraph(f"<b>País de destino:</b> {escape(str(destination))} · <b>Identificación fiscal:</b> {escape(str(foreign_tax_id))}", styles["ExportSmall"])],
        [Paragraph(f"<b>Forma de pago:</b> {escape(str(cmp.get('Forma_pago') or '-'))} · <b>Fecha de pago:</b> {payment_date}", styles["ExportSmall"])],
    ], colWidths=[182 * mm], style=TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.6, colors.grey),
        ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.lightgrey),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.extend([receiver_table, Spacer(1, 5 * mm)])
    data = [[
        Paragraph("<b>Descripción</b>", styles["ExportSmall"]),
        Paragraph("<b>Cantidad</b>", styles["ExportSmall"]),
        Paragraph("<b>Precio unit.</b>", styles["ExportSmall"]),
        Paragraph("<b>Bonificación</b>", styles["ExportSmall"]),
        Paragraph("<b>Total</b>", styles["ExportSmall"]),
    ]]
    for item in lines:
        if not isinstance(item, dict):
            raise FiscalAuthorizationError("La fotografía de un renglón de Factura E está dañada.")
        try:
            quantity = Decimal(str(item.get("quantity")))
            unit_price = _money(item.get("unit_price"))
            discount = _money(item.get("discount"))
            line_total = _money(item.get("line_total"))
            if not quantity.is_finite() or quantity < 0:
                raise ValueError("quantity")
        except (ArithmeticError, TypeError, ValueError) as exc:
            raise FiscalAuthorizationError("La fotografía de los importes de Factura E no es válida.") from exc
        data.append([
            Paragraph(escape(str(item.get("description") or "Servicio")), styles["ExportSmall"]),
            f"{quantity.normalize():f}",
            f"{currency} {unit_price:,.2f}",
            f"{currency} {discount:,.2f}",
            f"{currency} {line_total:,.2f}",
        ])
    item_table = Table(data, repeatRows=1, colWidths=[75 * mm, 20 * mm, 28 * mm, 28 * mm, 31 * mm])
    item_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee")),
        ("LINEBELOW", (0, 0), (-1, 0), 0.8, colors.grey),
        ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.lightgrey),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.extend([item_table, Spacer(1, 5 * mm)])
    total_table = Table([
        ["Moneda", currency],
        ["Cotización ARCA", f"{exchange_rate:,.6f}"],
        ["TOTAL", f"{currency} {total:,.2f}"],
    ], colWidths=[55 * mm, 55 * mm], hAlign="RIGHT")
    total_table.setStyle(TableStyle([
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("LINEABOVE", (0, -1), (-1, -1), 1, colors.black),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.extend([total_table, Spacer(1, 5 * mm)])
    observation = str(cmp.get("Obs") or cmp.get("Obs_comerciales") or "").strip()
    if observation:
        story.append(Paragraph(f"<b>Observaciones:</b> {escape(observation)}", styles["ExportSmall"]))
        story.append(Spacer(1, 4 * mm))
    story.append(Paragraph(
        f"<b>CAE:</b> {escape(str(document.cae))} &nbsp;&nbsp; "
        f"<b>Vencimiento:</b> {document.cae_due_date.strftime('%d/%m/%Y') if document.cae_due_date else '-'}",
        styles["Normal"],
    ))
    story.append(Paragraph("Comprobante autorizado electrónicamente por ARCA.", styles["ExportMuted"]))
    story.append(Spacer(1, 3 * mm))
    story.append(Table([[
        Image(create_qr_png(document, box_size=4), width=32 * mm, height=32 * mm),
        Paragraph("Escaneá el código QR para consultar el comprobante en ARCA.", styles["ExportSmall"]),
    ]], colWidths=[38 * mm, 75 * mm], style=TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE")])))
    doc.build(story)
    output.seek(0)
    return output


def build_fiscal_pdf(*, company, document, sale, billing_config: dict) -> BytesIO:
    if getattr(document, "status", None) != "authorized" or not getattr(document, "cae", None):
        raise FiscalAuthorizationError("Solo se puede generar el PDF de un comprobante autorizado por ARCA.")
    payload = _parse_json(document.request_payload_json)
    if int(getattr(document, "cbte_tipo", 0) or 0) == 19:
        environment = str(getattr(document, "environment", "") or "").strip().lower()
        if environment not in {"homologacion", "produccion"}:
            raise FiscalAuthorizationError("El comprobante no conserva un ambiente fiscal válido.")
        return _build_fiscal_export_pdf(document=document, payload=payload)
    details = ((payload.get("FeDetReq") or {}).get("FECAEDetRequest") or [])
    if isinstance(details, dict):
        details = [details]
    if not details:
        raise FiscalAuthorizationError("El comprobante no tiene el detalle de importes original para generar el PDF.")
    detail = details[0]
    receiver = payload.get("receiver") if isinstance(payload.get("receiver"), dict) else {}
    issuer = payload.get("issuer") if isinstance(payload.get("issuer"), dict) else {}
    environment = str(getattr(document, "environment", "") or "").strip().lower()
    if environment not in {"homologacion", "produccion"}:
        raise FiscalAuthorizationError("El comprobante no conserva un ambiente fiscal válido.")
    presentation = payload.get("presentation") if isinstance(payload.get("presentation"), dict) else {}
    presentation_lines = presentation.get("lines")
    if not isinstance(presentation_lines, list) or not presentation_lines:
        raise FiscalAuthorizationError(
            "El comprobante no conserva la fotografía inmutable de sus renglones y datos fiscales. No se generará un PDF potencialmente distinto de lo autorizado."
        )
    if not issuer.get("legal_name") or not issuer.get("address") or not issuer.get("iva_condition_id"):
        raise FiscalAuthorizationError("El comprobante no conserva los datos fiscales obligatorios del emisor.")
    if not receiver.get("legal_name") or any(receiver.get(field) is None for field in ("doc_type", "doc_number", "iva_condition_id")):
        raise FiscalAuthorizationError("El comprobante no conserva los datos fiscales obligatorios del receptor.")
    output = BytesIO()

    doc = SimpleDocTemplate(
        output,
        pagesize=A4,
        rightMargin=16 * mm,
        leftMargin=16 * mm,
        topMargin=14 * mm,
        bottomMargin=14 * mm,
        title=f"{DOC_LABELS.get(document.cbte_tipo, 'COMPROBANTE')} {document.pos_number:05d}-{document.cbte_number:08d}",
        author="StockArMobile",
    )
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="FiscalSmall", parent=styles["Normal"], fontSize=8, leading=10))
    styles.add(ParagraphStyle(name="FiscalMuted", parent=styles["Normal"], fontSize=8, leading=10, textColor=colors.HexColor("#555555")))
    styles.add(ParagraphStyle(name="FiscalRight", parent=styles["Normal"], alignment=TA_RIGHT))
    styles.add(ParagraphStyle(name="FiscalCenter", parent=styles["Normal"], alignment=TA_CENTER, fontSize=9))
    styles.add(ParagraphStyle(name="FiscalTitle", parent=styles["Heading1"], alignment=TA_CENTER, fontSize=17, leading=20))

    story = []
    if environment == "homologacion":
        story.append(Paragraph("<b>DOCUMENTO DE PRUEBA - HOMOLOGACIÓN</b>", styles["FiscalCenter"]))
        story.append(Spacer(1, 3 * mm))
    issuer_name = escape(str(issuer["legal_name"]).strip())
    issuer_address = escape(str(issuer["address"]).strip())
    issuer_city = escape(" · ".join(
        str(item) for item in (
            issuer.get("city"),
            issuer.get("province"),
            issuer.get("postal_code"),
        ) if item
    ))
    doc_type = DOC_LABELS.get(document.cbte_tipo, f"COMPROBANTE {document.cbte_tipo}")
    number = f"{int(document.pos_number):05d}-{int(document.cbte_number):08d}"
    cbte_date = str(detail.get("CbteFch") or "")
    formatted_date = f"{cbte_date[6:8]}/{cbte_date[4:6]}/{cbte_date[0:4]}" if len(cbte_date) == 8 else ""
    top = [
        [Paragraph(f"<b>{issuer_name}</b><br/>CUIT: {escape(document.issuer_cuit)}<br/>{issuer_address}<br/>{issuer_city}", styles["Normal"]),
         Paragraph(f"<b>{escape(doc_type)}</b><br/>Punto de venta: {int(document.pos_number):05d}<br/>Comprobante N°: {number}<br/>Fecha: {formatted_date}", styles["Normal"])],
    ]
    top_table = Table(top, colWidths=[91 * mm, 91 * mm])
    top_table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BOX", (0, 0), (-1, -1), 0.8, colors.black),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    story.extend([top_table, Spacer(1, 5 * mm)])

    note_original_type = {2: 1, 3: 1, 7: 6, 8: 6}.get(int(document.cbte_tipo))
    if note_original_type is not None:
        association_group = detail.get("CbtesAsoc") or {}
        associations = association_group.get("CbteAsoc", []) if isinstance(association_group, dict) else []
        if isinstance(associations, dict):
            associations = [associations]
        if not isinstance(associations, list) or len(associations) != 1:
            raise FiscalAuthorizationError("La nota no conserva la asociación fiscal única de su factura original.")
        associated = associations[0]
        if not isinstance(associated, dict) or int(associated.get("Tipo") or 0) != note_original_type:
            raise FiscalAuthorizationError("La nota no conserva el tipo de comprobante original asociado.")
        if any(associated.get(field) in (None, "") for field in ("PtoVta", "Nro", "Cuit", "CbteFch")):
            raise FiscalAuthorizationError("La nota no conserva todos los datos de su factura original asociada.")
        associated_date = str(associated["CbteFch"])
        if len(associated_date) != 8 or not associated_date.isdigit():
            raise FiscalAuthorizationError("La nota conserva una fecha inválida del comprobante original asociado.")
        associated_label = DOC_LABELS.get(note_original_type, f"COMPROBANTE {note_original_type}")
        associated_number = f"{int(associated['PtoVta']):05d}-{int(associated['Nro']):08d}"
        associated_date_label = f"{associated_date[6:8]}/{associated_date[4:6]}/{associated_date[:4]}"
        story.append(Paragraph(
            f"<b>Comprobante asociado:</b> {escape(associated_label)} "
            f"{associated_number} · CUIT {escape(str(associated['Cuit']))} "
            f"· Fecha {associated_date_label}",
            styles["FiscalSmall"],
        ))
        story.append(Spacer(1, 4 * mm))

    receiver_name = escape(str(receiver["legal_name"]).strip())
    receiver_doc = f"{receiver['doc_type']} · {receiver['doc_number']}"
    receiver_condition = receiver["iva_condition_id"]
    receiver_address = escape((receiver.get("address") or "").strip())
    story.append(Table([
        [Paragraph(f"<b>Receptor:</b> {receiver_name}", styles["Normal"]),
         Paragraph(f"<b>Documento:</b> {escape(str(receiver_doc))}", styles["Normal"])],
        [Paragraph(f"<b>Condición IVA:</b> {escape(str(receiver_condition))}", styles["FiscalSmall"]),
         Paragraph(f"<b>Domicilio:</b> {receiver_address}", styles["FiscalSmall"])],
    ], colWidths=[91 * mm, 91 * mm], style=TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.6, colors.grey),
        ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.lightgrey),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ])))
    story.append(Spacer(1, 5 * mm))

    data = [[
        Paragraph("<b>Descripción</b>", styles["FiscalSmall"]),
        Paragraph("<b>Cant.</b>", styles["FiscalSmall"]),
        Paragraph("<b>Precio unit.</b>", styles["FiscalSmall"]),
        Paragraph("<b>Descuento</b>", styles["FiscalSmall"]),
        Paragraph("<b>Total</b>", styles["FiscalSmall"]),
    ]]
    for item in presentation_lines:
        if not isinstance(item, dict):
            raise FiscalAuthorizationError("La fotografía de un renglón del comprobante está dañada.")
        product_name = escape(str(item.get("description") or "Producto"))
        try:
            quantity = Decimal(str(item.get("quantity", 0)))
            unit_price = _money(item.get("unit_price", 0))
            discount = _money(item.get("discount", 0))
            total = _money(item.get("line_total", 0))
            if not quantity.is_finite() or quantity < 0:
                raise ValueError("quantity")
        except (ArithmeticError, TypeError, ValueError) as exc:
            raise FiscalAuthorizationError("La fotografía de importes de un renglón no es válida.") from exc
        data.append([
            Paragraph(product_name, styles["FiscalSmall"]),
            f"{quantity.normalize():f}",
            f"$ {_money(unit_price):,.2f}",
            f"$ {_money(discount):,.2f}",
            f"$ {_money(total):,.2f}",
        ])
    table = Table(data, repeatRows=1, colWidths=[77 * mm, 17 * mm, 29 * mm, 26 * mm, 33 * mm])
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee")),
        ("LINEBELOW", (0, 0), (-1, 0), 0.8, colors.grey),
        ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.lightgrey),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.extend([table, Spacer(1, 5 * mm)])

    totals = [
        ["No gravado", f"$ {_money(detail.get('ImpTotConc')):,.2f}"],
        ["Neto gravado / subtotal", f"$ {_money(detail.get('ImpNeto')):,.2f}"],
        ["Exento", f"$ {_money(detail.get('ImpOpEx')):,.2f}"],
        ["IVA", f"$ {_money(detail.get('ImpIVA')):,.2f}"],
        ["Tributos", f"$ {_money(detail.get('ImpTrib')):,.2f}"],
        ["TOTAL", f"$ {_money(detail.get('ImpTotal')):,.2f}"],
    ]
    total_table = Table(totals, colWidths=[55 * mm, 35 * mm], hAlign="RIGHT")
    total_table.setStyle(TableStyle([
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("LINEABOVE", (0, -1), (-1, -1), 1, colors.black),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.extend([total_table, Spacer(1, 5 * mm)])

    story.append(Paragraph(f"<b>CAE:</b> {escape(str(document.cae))} &nbsp;&nbsp; <b>Vencimiento:</b> {document.cae_due_date.strftime('%d/%m/%Y') if document.cae_due_date else '-'}", styles["Normal"]))
    story.append(Paragraph("Comprobante autorizado electrónicamente por ARCA.", styles["FiscalMuted"]))
    story.append(Spacer(1, 3 * mm))
    qr_buffer = create_qr_png(document, box_size=4)
    story.append(Table([[Image(qr_buffer, width=32 * mm, height=32 * mm), Paragraph("Escaneá el código QR para consultar el comprobante en ARCA.", styles["FiscalSmall"])]],
                       colWidths=[38 * mm, 75 * mm], style=TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE")])))
    doc.build(story)
    output.seek(0)
    return output
