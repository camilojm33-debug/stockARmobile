"""PDF rendering for internal fiscal DEMO documents (never official ARCA PDFs)."""

from __future__ import annotations

import json
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    HRFlowable,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)


def build_fiscal_demo_pdf(*, company, document) -> BytesIO:
    """Build a clearly watermarked sample PDF without CAE, QR, POS or fiscal numbering."""
    try:
        items = json.loads(document.items_json or "[]")
    except (TypeError, ValueError):
        items = []
    if not isinstance(items, list):
        items = []

    output = BytesIO()
    doc = SimpleDocTemplate(
        output,
        pagesize=A4,
        rightMargin=17 * mm,
        leftMargin=17 * mm,
        topMargin=22 * mm,
        bottomMargin=20 * mm,
        title="Documento de demostración sin validez fiscal",
        author="StockArMobile",
    )
    styles = getSampleStyleSheet()
    title = ParagraphStyle(
        "DemoTitle", parent=styles["Title"], fontName="Helvetica-Bold",
        fontSize=19, leading=23, textColor=colors.HexColor("#17365d"),
        alignment=TA_LEFT, spaceAfter=4 * mm,
    )
    warning = ParagraphStyle(
        "DemoWarning", parent=styles["Heading2"], fontName="Helvetica-Bold",
        fontSize=11, leading=14, textColor=colors.HexColor("#a61b1b"),
        alignment=TA_CENTER, borderColor=colors.HexColor("#a61b1b"),
        borderWidth=1, borderPadding=7, spaceBefore=2 * mm, spaceAfter=5 * mm,
    )
    small = ParagraphStyle(
        "DemoSmall", parent=styles["BodyText"], fontSize=8, leading=11,
        textColor=colors.HexColor("#536273"),
    )
    body = ParagraphStyle(
        "DemoBody", parent=styles["BodyText"], fontSize=9, leading=12,
    )
    right = ParagraphStyle("DemoRight", parent=body, alignment=TA_RIGHT)
    document_labels = {
        "factura_a": "Simulación de Factura A",
        "factura_b": "Simulación de Factura B",
        "factura_c": "Simulación de Factura C",
        "presupuesto": "Presupuesto de demostración",
    }
    document_label = document_labels.get(document.document_type, "Documento de demostración")
    story = [
        Paragraph("DOCUMENTO DE DEMOSTRACIÓN", warning),
        Paragraph("SIN VALIDEZ FISCAL · NO INFORMADO A ARCA · SIN CAE", warning),
        Paragraph(escape(document_label), title),
        Paragraph(
            "<b>Emisor de prueba:</b> "
            + escape(str(document.issuer_name_snapshot or company.name)),
            body,
        ),
        Paragraph(
            f"<b>Referencia interna DEMO:</b> DEMO-{int(document.id):08d}"
            f" &nbsp;&nbsp; <b>Fecha:</b> {document.created_at.strftime('%d/%m/%Y %H:%M') if document.created_at else '-'}",
            body,
        ),
        Spacer(1, 4 * mm),
        HRFlowable(width="100%", color=colors.HexColor("#cbd5e1")),
        Spacer(1, 3 * mm),
        Paragraph("<b>Receptor de prueba:</b> " + escape(str(document.receiver_name or "Consumidor de prueba")), body),
        Paragraph(
            "<b>Operación ilustrativa:</b> "
            + ("Servicios" if document.concept == "servicios" else "Productos")
            + " · Moneda ARS",
            body,
        ),
        Spacer(1, 5 * mm),
    ]

    table_rows = [[
        Paragraph("<b>Descripción</b>", small),
        Paragraph("<b>Cant.</b>", small),
        Paragraph("<b>Precio unit.</b>", small),
        Paragraph("<b>IVA</b>", small),
        Paragraph("<b>Subtotal</b>", small),
        Paragraph("<b>IVA $</b>", small),
        Paragraph("<b>Total</b>", small),
    ]]
    for item in items:
        table_rows.append([
            Paragraph(escape(str(item.get("description") or "")), small),
            Paragraph(str(item.get("quantity") or "0"), right),
            Paragraph("$ " + str(item.get("unit_price") or "0.00"), right),
            Paragraph(str(item.get("vat_rate") or "0") + "%", right),
            Paragraph("$ " + str(item.get("net_amount") or "0.00"), right),
            Paragraph("$ " + str(item.get("vat_amount") or "0.00"), right),
            Paragraph("$ " + str(item.get("total_amount") or "0.00"), right),
        ])

    table = Table(table_rows, colWidths=[53*mm, 13*mm, 22*mm, 13*mm, 22*mm, 18*mm, 22*mm], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eaf0f7")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#17365d")),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#cbd5e1")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.extend([table, Spacer(1, 5 * mm)])

    vat_note = (
        "IVA no discriminado en este ejemplo simplificado de Factura C."
        if document.document_type == "factura_c"
        else "IVA de referencia calculado solo para probar reglas e importes; no constituye una liquidación fiscal."
    )
    totals = [
        [Paragraph("Subtotal neto", body), Paragraph(f"$ {DecimalString(document.net_amount)}", right)],
        [Paragraph("IVA de demostración", body), Paragraph(f"$ {DecimalString(document.vat_amount)}", right)],
        [Paragraph("<b>TOTAL DE DEMOSTRACIÓN</b>", body), Paragraph(f"<b>$ {DecimalString(document.total_amount)}</b>", right)],
    ]
    totals_table = Table(totals, colWidths=[55*mm, 35*mm], hAlign="RIGHT")
    totals_table.setStyle(TableStyle([
        ("LINEABOVE", (0, 2), (-1, 2), 1, colors.HexColor("#17365d")),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.extend([
        totals_table,
        Spacer(1, 3 * mm),
        Paragraph(vat_note, small),
        Spacer(1, 9 * mm),
        HRFlowable(width="100%", color=colors.HexColor("#cbd5e1")),
        Spacer(1, 3 * mm),
        Paragraph(
            "<b>ADVERTENCIA:</b> Este archivo es una simulación interna de StockArMobile. "
            "No es una factura ni un comprobante fiscal válido. No contiene CAE, QR fiscal, "
            "punto de venta ni numeración oficial. No fue enviado, consultado ni autorizado por ARCA. "
            "No acredita una venta, pago, crédito fiscal ni obligación tributaria.",
            warning,
        ),
        Paragraph("Entorno DEMO aislado: no afecta ventas reales, inventario, caja ni historial fiscal oficial.", small),
    ])

    def _watermark(canvas, _document):
        canvas.saveState()
        canvas.setFillColor(colors.Color(0.72, 0.08, 0.08, alpha=0.10))
        canvas.setFont("Helvetica-Bold", 32)
        canvas.translate(A4[0] / 2, A4[1] / 2)
        canvas.rotate(32)
        canvas.drawCentredString(0, 0, "SIN VALIDEZ FISCAL")
        canvas.restoreState()

    doc.build(story, onFirstPage=_watermark, onLaterPages=_watermark)
    output.seek(0)
    return output


def DecimalString(value) -> str:
    """Format stored two-decimal numeric amounts consistently."""
    try:
        return f"{value:.2f}"
    except (TypeError, ValueError):
        return "0.00"
