"""QR, EAN13, etiquetas PDF y tickets PDF."""
from io import BytesIO

import barcode
import qrcode
from barcode.writer import ImageWriter
from flask import Blueprint, flash, redirect, render_template, request, send_file, url_for
from flask_login import login_required
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.pagesizes import A4, letter
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.platypus import Image as PdfImage
from reportlab.platypus import SimpleDocTemplate, Spacer
from reportlab.pdfgen import canvas
from sqlalchemy.orm import selectinload
from app import tenant_required, utcnow

bp = Blueprint("qr_labels", __name__)


def _font(size, bold=False):
    candidates = [
        "arialbd.ttf" if bold else "arial.ttf",
        "arial.ttf",
        "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf",
        "DejaVuSans.ttf",
    ]
    for font_name in candidates:
        try:
            return ImageFont.truetype(font_name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _ean_payload(value):
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if not digits:
        digits = "0"
    return digits[:12].zfill(12)


def generate_ean13_code(barcode_string):
    """Genera una imagen PIL con codigo EAN13."""
    ean = barcode.get("ean13", _ean_payload(barcode_string), writer=ImageWriter())
    buffer = BytesIO()
    ean.write(buffer, options={"write_text": True})
    buffer.seek(0)
    return Image.open(buffer).convert("RGB")


def generate_code128_code(barcode_string):
    code128 = barcode.get("code128", str(barcode_string or "SIN-CODIGO"), writer=ImageWriter())
    buffer = BytesIO()
    code128.write(buffer, options={"write_text": True})
    buffer.seek(0)
    return Image.open(buffer).convert("RGB")


def generate_qr_code(text, *, box_size=16, border=2, error_correction=qrcode.constants.ERROR_CORRECT_M):
    # Genera QR en alta resolucion para evitar pixelado al imprimir.
    qr = qrcode.QRCode(version=None, error_correction=error_correction, box_size=box_size, border=border)
    qr.add_data(str(text))
    qr.make(fit=True)
    return qr.make_image(fill_color="black", back_color="white").convert("RGB")


def _fit_wrapped_text(draw, text, max_width, *, max_lines=2, max_size=32, min_size=10, bold=False):
    clean = " ".join(str(text or "").split())
    if not clean:
        return _font(min_size, bold=bold), [""]

    for size in range(max_size, min_size - 1, -1):
        font = _font(size, bold=bold)
        lines = _wrap_text(draw, clean, font, max_width)
        if len(lines) <= max_lines:
            return font, lines

    font = _font(min_size, bold=bold)
    lines = _wrap_text(draw, clean, font, max_width)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        last = lines[-1]
        while last and draw.textbbox((0, 0), f"{last}...", font=font)[2] > max_width:
            last = last[:-1]
        lines[-1] = f"{last}..." if last else "..."
    return font, lines


def create_product_label(barcode_string, product_name, price, size=(1000, 500), *, include_name=True, include_price=True, include_code=True, include_qr=True):
    img = Image.new("RGB", size, color="white")
    draw = ImageDraw.Draw(img)
    width, height = size

    padding = max(6, int(min(width, height) * 0.05))
    usable_w = width - (padding * 2)
    usable_h = height - (padding * 2)

    name_text = str(product_name or "Producto")
    sku_text = str(barcode_string or "").strip() or "SIN-CODIGO"
    price_text = f"$ {float(price or 0):.2f}"

    # Estructura vertical: nombre arriba, QR centrado grande, precio y SKU debajo.
    row_gap = max(3, int(usable_h * 0.02))
    name_h = max(16, int(usable_h * 0.14)) if include_name else 0
    # Reserva mas altura para el precio, priorizando lectura en etiquetas de gondola.
    price_h = max(20, int(usable_h * 0.16)) if include_price else 0
    sku_h = max(12, int(usable_h * 0.10)) if include_code else 0

    reserved = name_h + price_h + sku_h
    reserved += row_gap * sum(1 for flag in [include_name, include_price, include_code] if flag)
    qr_side = max(48, int(min(usable_w * 0.70, usable_h - reserved))) if include_qr else 0

    # Si la etiqueta es baja (ej: 50x25), reduce texto para priorizar QR escaneable.
    if include_qr and qr_side < int(usable_h * 0.58):
        name_h = int(name_h * 0.75)
        price_h = int(price_h * 0.75)
        sku_h = int(sku_h * 0.75)
        reserved = name_h + price_h + sku_h
        reserved += row_gap * sum(1 for flag in [include_name, include_price, include_code] if flag)
        qr_side = max(42, int(min(usable_w * 0.70, usable_h - reserved)))

    y = padding
    center_x = width // 2

    if include_name:
        name_font, name_lines = _fit_wrapped_text(
            draw,
            name_text,
            usable_w,
            max_lines=2,
            max_size=max(10, int(name_h * 0.65)),
            min_size=7,
            bold=True,
        )
        line_h = max(8, int(getattr(name_font, "size", 8) * 1.0))
        for line in name_lines:
            draw.text((center_x, y), line, fill="black", anchor="ma", font=name_font)
            y += line_h
        y += row_gap

    if include_qr:
        qr_img = generate_qr_code(sku_text, box_size=20, border=1, error_correction=qrcode.constants.ERROR_CORRECT_H)
        qr_img = qr_img.resize((qr_side, qr_side), Image.Resampling.NEAREST)
        qr_x = (width - qr_side) // 2
        img.paste(qr_img, (qr_x, y))
        y += qr_side + row_gap

    if include_price:
        price_font = _fit_font_for_text(
            draw,
            price_text,
            max(10, usable_w - (padding * 2)),
            max_size=max(20, int(price_h * 1.55)),
            min_size=13,
            bold=True,
        )
        _, _, _, text_bottom = draw.textbbox((0, 0), price_text, font=price_font)
        text_h = max(1, text_bottom)
        band_h = max(int(price_h * 0.72), text_h + max(8, int(row_gap * 1.2)))
        band_top = max(padding, y)
        band_bottom = min(height - padding, band_top + band_h)
        draw.rectangle((padding, band_top, width - padding, band_bottom), fill="black", outline="black")
        draw.text((center_x, band_top + ((band_bottom - band_top) // 2)), price_text, fill="white", anchor="mm", font=price_font)
        y = band_bottom + row_gap

    if include_code:
        code_font = _fit_font_for_text(draw, sku_text, usable_w, max_size=max(8, int(sku_h * 0.60)), min_size=5)
        draw.text((center_x, min(height - padding, y)), sku_text, fill="black", anchor="ma", font=code_font)

    return img


def _label_dimensions_mm(size_key):
    return {
        "30x20": (30, 20),
        "40x30": (40, 30),
        "50x25": (50, 25),
        "50x50": (50, 50),
        "60x40": (60, 40),
        "80x50": (80, 50),
    }.get(size_key, (50, 25))


def _fit_font_for_text(draw, text, max_width, max_size=38, min_size=10, bold=False):
    for size in range(max_size, min_size - 1, -1):
        font = _font(size, bold=bold)
        left, _, right, _ = draw.textbbox((0, 0), text, font=font)
        if (right - left) <= max_width:
            return font
    return _font(min_size, bold=bold)


def _wrap_text(draw, text, font, max_width):
    words = str(text or "").split()
    if not words:
        return [""]
    lines = []
    current = words[0]
    for word in words[1:]:
        candidate = f"{current} {word}"
        left, _, right, _ = draw.textbbox((0, 0), candidate, font=font)
        if (right - left) <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def create_square_label_5x5(product):
    size_px = 500
    padding = 18
    img = Image.new("RGB", (size_px, size_px), color="white")
    draw = ImageDraw.Draw(img)

    name_text = str(product.name or "Producto")
    name_max_w = size_px - (padding * 2)
    name_font = _fit_font_for_text(draw, name_text, name_max_w, max_size=32, min_size=11)
    wrapped = _wrap_text(draw, name_text, name_font, name_max_w)
    # Mantiene todo visible, reduciendo fuente cuando el nombre ocupa demasiadas lineas.
    while len(wrapped) > 3 and getattr(name_font, "size", 11) > 11:
        name_font = _font(getattr(name_font, "size", 11) - 1)
        wrapped = _wrap_text(draw, name_text, name_font, name_max_w)

    y = 14
    line_h = max(14, int(getattr(name_font, "size", 12) * 1.15))
    for line in wrapped:
        draw.text((size_px / 2, y), line, fill="black", anchor="ma", font=name_font)
        y += line_h

    price_text = f"ARS {float(product.price or 0):.2f}"
    price_font = _fit_font_for_text(draw, price_text, size_px - (padding * 2), max_size=56, min_size=22)
    draw.text((size_px / 2, y + 4), price_text, fill="black", anchor="ma", font=price_font)

    qr_side = int(size_px * 0.5)
    qr_img = generate_qr_code(product.barcode or product.id)
    qr_img.thumbnail((qr_side, qr_side), Image.Resampling.LANCZOS)
    qr_x = (size_px - qr_img.width) // 2
    qr_y = int((size_px - qr_side) / 2)
    img.paste(qr_img, (qr_x, qr_y))

    barcode_value = str(product.barcode or "").strip()
    sku_value = str(getattr(product, "sku", "") or barcode_value).strip()

    bottom_y = size_px - 96
    if barcode_value:
        try:
            barcode_img = generate_ean13_code(barcode_value) if barcode_value.isdigit() else generate_code128_code(barcode_value)
            barcode_img.thumbnail((size_px - (padding * 2), 68), Image.Resampling.LANCZOS)
            img.paste(barcode_img, ((size_px - barcode_img.width) // 2, bottom_y))
        except Exception:
            pass

    if sku_value:
        sku_font = _fit_font_for_text(draw, sku_value, size_px - (padding * 2), max_size=20, min_size=10)
        draw.text((size_px / 2, size_px - 12), sku_value, fill="black", anchor="ms", font=sku_font)

    return img


def _compute_a4_grid(label_w_pt, label_h_pt, *, min_margin_mm=2.8, gap_mm=2.0):
    page_w, page_h = A4
    min_margin = min_margin_mm * mm
    gap = gap_mm * mm

    def _axis(page_size, label_size):
        available = max(0, page_size - (2 * min_margin))
        if available <= label_size:
            margin = max(min_margin, (page_size - label_size) / 2)
            return 1, gap, margin

        slots = int((available + gap) // (label_size + gap))
        slots = max(1, slots)
        used = (slots * label_size) + ((slots - 1) * gap)
        remaining = max(0, page_size - used)
        margin = max(min_margin, remaining / 2)
        return slots, gap, margin

    cols, gap_x, margin_x = _axis(page_w, label_w_pt)
    rows, gap_y, margin_y = _axis(page_h, label_h_pt)
    return {
        "page_w": page_w,
        "page_h": page_h,
        "cols": cols,
        "rows": rows,
        "gap_x": gap_x,
        "gap_y": gap_y,
        "margin_x": margin_x,
        "margin_y": margin_y,
    }


def _iter_products_with_copies(products, copies):
    for product in products:
        for _ in range(max(copies, 1)):
            yield product


def _iter_ordered_a4_positions(total, label_w, label_h, grid):
    """Yield (x, y) positions for ordered labels on A4.

    When a page is partially filled, rows are vertically distributed and
    incomplete rows are centered to better use the sheet area.
    """
    per_page = max(1, grid["cols"] * grid["rows"])
    emitted = 0

    while emitted < max(total, 0):
        page_items = min(per_page, total - emitted)
        rows_used = max(1, (page_items + grid["cols"] - 1) // grid["cols"])

        if not grid.get("distribute_rows", True):
            dynamic_gap_y = grid["gap_y"]
            row_y_top = grid["page_h"] - grid["margin_y"]
        elif rows_used == 1:
            dynamic_gap_y = grid["gap_y"]
            row_y_top = (grid["page_h"] + label_h) / 2
        else:
            available_h = max(0, grid["page_h"] - (2 * grid["margin_y"]))
            dynamic_gap_y = (available_h - (rows_used * label_h)) / (rows_used - 1)
            dynamic_gap_y = max(grid["gap_y"], dynamic_gap_y)
            row_y_top = grid["page_h"] - grid["margin_y"]

        for local_idx in range(page_items):
            row = local_idx // grid["cols"]
            col = local_idx % grid["cols"]
            items_in_row = min(grid["cols"], page_items - (row * grid["cols"]))

            if items_in_row < grid["cols"]:
                row_w = (items_in_row * label_w) + ((items_in_row - 1) * grid["gap_x"])
                row_x_start = max(grid["margin_x"], (grid["page_w"] - row_w) / 2)
            else:
                row_x_start = grid["margin_x"]

            x = row_x_start + (col * (label_w + grid["gap_x"]))
            y_top = row_y_top - (row * (label_h + dynamic_gap_y))
            y = y_top - label_h
            yield x, y, local_idx, page_items

        emitted += page_items
        if emitted < total:
            yield None, None, None, None


def _compute_adaptive_a4_layout(total, base_label_w, base_label_h, *, min_margin_mm=6.0, gap_mm=3.0):
    """Scale label cells to better use A4 for partial quantities."""
    page_w, page_h = A4
    gap = gap_mm * mm
    min_margin = min_margin_mm * mm
    items = max(int(total or 0), 1)

    best = None
    for cols in range(1, items + 1):
        rows = (items + cols - 1) // cols
        avail_w = page_w - (2 * min_margin) - ((cols - 1) * gap)
        avail_h = page_h - (2 * min_margin) - ((rows - 1) * gap)
        if avail_w <= 0 or avail_h <= 0:
            continue

        scale_w = avail_w / max(1e-6, cols * base_label_w)
        scale_h = avail_h / max(1e-6, rows * base_label_h)
        scale = min(scale_w, scale_h)
        if scale <= 0:
            continue

        if best is None or scale > best["scale"]:
            best = {"cols": cols, "rows": rows, "scale": scale}

    if best is None:
        return {
            "page_w": page_w,
            "page_h": page_h,
            "cols": 1,
            "rows": 1,
            "gap_x": gap,
            "gap_y": gap,
            "margin_x": min_margin,
            "margin_y": min_margin,
            "label_w": base_label_w,
            "label_h": base_label_h,
            "distribute_rows": False,
        }

    label_w = base_label_w * best["scale"]
    label_h = base_label_h * best["scale"]
    used_w = (best["cols"] * label_w) + ((best["cols"] - 1) * gap)
    used_h = (best["rows"] * label_h) + ((best["rows"] - 1) * gap)

    margin_x = max(min_margin, (page_w - used_w) / 2)
    margin_y = max(min_margin, (page_h - used_h) / 2)
    return {
        "page_w": page_w,
        "page_h": page_h,
        "cols": best["cols"],
        "rows": best["rows"],
        "gap_x": gap,
        "gap_y": gap,
        "margin_x": margin_x,
        "margin_y": margin_y,
        "label_w": label_w,
        "label_h": label_h,
        "distribute_rows": False,
    }


def _fit_canvas_text(pdf, text, max_w, max_size, min_size=6, font_name="Helvetica"):
    content = str(text or "")
    for size in range(max_size, min_size - 1, -1):
        if pdf.stringWidth(content, font_name, size) <= max_w:
            return content, size

    clipped = content
    while clipped and pdf.stringWidth(f"{clipped}...", font_name, min_size) > max_w:
        clipped = clipped[:-1]
    return (f"{clipped}..." if clipped else ""), min_size


def _wrap_canvas_text(pdf, text, max_w, font_name, font_size):
    words = str(text or "").split()
    if not words:
        return [""]
    lines = []
    current = words[0]
    for word in words[1:]:
        candidate = f"{current} {word}"
        if pdf.stringWidth(candidate, font_name, font_size) <= max_w:
            current = candidate
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def _fit_canvas_wrapped_text(pdf, text, max_w, *, max_lines=2, max_size=12, min_size=7, font_name="Helvetica-Bold"):
    content = " ".join(str(text or "").split())
    if not content:
        return [""], min_size

    for size in range(max_size, min_size - 1, -1):
        lines = _wrap_canvas_text(pdf, content, max_w, font_name, size)
        if len(lines) <= max_lines:
            return lines, size

    lines = _wrap_canvas_text(pdf, content, max_w, font_name, min_size)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        last = lines[-1]
        while last and pdf.stringWidth(f"{last}...", font_name, min_size) > max_w:
            last = last[:-1]
        lines[-1] = f"{last}..." if last else "..."
    return lines, min_size


def _draw_label_on_canvas(pdf, product, x, y, label_w_pt, label_h_pt, *, include_name=True, include_price=True, include_code=True, include_qr=True):
    # Encapsula cada etiqueta en su propia caja para evitar que el contenido
    # exceda el bloque y se superponga con etiquetas vecinas.
    pdf.saveState()
    clip_path = pdf.beginPath()
    clip_path.rect(x, y, label_w_pt, label_h_pt)
    pdf.clipPath(clip_path, stroke=0, fill=0)
    pdf.setFillColorRGB(1, 1, 1)
    pdf.rect(x, y, label_w_pt, label_h_pt, stroke=0, fill=1)

    padding = 0.9 * mm
    inner_x = x + padding
    inner_y = y + padding
    inner_w = max(1, label_w_pt - (2 * padding))
    inner_h = max(1, label_h_pt - (2 * padding))
    label_w_mm = label_w_pt / mm
    label_h_mm = label_h_pt / mm

    name_text = str(getattr(product, "name", "") or "Producto")
    sku_text = str(getattr(product, "barcode", "") or getattr(product, "id", "SIN-CODIGO"))
    price_text = f"$ {float(getattr(product, 'price', 0) or 0):.2f}"

    row_gap = max(0.35 * mm, inner_h * 0.018)
    name_h = max(3.2 * mm, inner_h * 0.18) if include_name else 0
    # Precio mas protagonista debajo del QR para impresion legible en producto.
    price_h = max(6.0 * mm, inner_h * 0.30) if include_price else 0
    sku_h = max(1.8 * mm, inner_h * 0.10) if include_code else 0
    active_blocks = sum(1 for flag in [include_name, include_price, include_code] if flag)
    reserved = name_h + price_h + sku_h + (row_gap * active_blocks)

    qr_side = 0
    if include_qr:
        qr_available = max(8 * mm, inner_h - reserved)
        qr_side = max(8 * mm, min(inner_w * 0.74, qr_available))

    # Reacomoda alturas para etiquetas bajas (ej: 50x25) sin perder legibilidad de QR.
    if include_qr and qr_side < (inner_h * 0.52):
        name_h = max(2.4 * mm, name_h * 0.76)
        price_h = max(3.2 * mm, price_h * 0.80)
        sku_h = max(1.5 * mm, sku_h * 0.75)
        reserved = name_h + price_h + sku_h + (row_gap * active_blocks)
        qr_side = max(8 * mm, min(inner_w * 0.72, max(8 * mm, inner_h - reserved)))

    cursor_top = y + label_h_pt - padding
    center_x = x + (label_w_pt / 2)

    if include_name:
        max_name_size = 12 if label_h_mm >= 45 else 10
        min_name_size = 7 if label_h_mm >= 30 else 6
        name_lines, name_size = _fit_canvas_wrapped_text(
            pdf,
            name_text,
            max_w=inner_w,
            max_lines=2,
            max_size=max_name_size,
            min_size=min_name_size,
            font_name="Helvetica-Bold",
        )
        line_h = name_size * 1.12
        block_h = line_h * len(name_lines)
        text_y = cursor_top - ((name_h - block_h) / 2) - name_size
        pdf.setFillColorRGB(0, 0, 0)
        pdf.setFont("Helvetica-Bold", name_size)
        for line in name_lines:
            pdf.drawCentredString(center_x, text_y, line)
            text_y -= line_h
        cursor_top -= name_h + row_gap

    if include_qr:
        qr_top = cursor_top
        qr_bottom = qr_top - qr_side
        qr_px = max(420, int((qr_side / mm) * 18))
        qr_img = generate_qr_code(sku_text, box_size=20, border=1, error_correction=qrcode.constants.ERROR_CORRECT_H)
        qr_img = qr_img.resize((qr_px, qr_px), Image.Resampling.NEAREST)
        qr_buffer = BytesIO()
        qr_img.save(qr_buffer, "PNG")
        qr_buffer.seek(0)
        qr_x = x + ((label_w_pt - qr_side) / 2)
        pdf.drawImage(ImageReader(qr_buffer), qr_x, qr_bottom, width=qr_side, height=qr_side, preserveAspectRatio=False, mask="auto")
        cursor_top = qr_bottom - row_gap

    if include_price:
        if label_w_mm >= 49 and label_h_mm >= 49:
            max_price_size = 38
            min_price_size = 27
        elif label_h_mm >= 38:
            max_price_size = 27
            min_price_size = 19
        else:
            max_price_size = 20
            min_price_size = 13

        price_value, price_size = _fit_canvas_text(
            pdf,
            price_text,
            max_w=inner_w,
            max_size=max_price_size,
            min_size=min_price_size,
            font_name="Helvetica-Bold",
        )
        # En etiquetas bajas (ej: 50x25) evita la banda negra completa,
        # que puede cruzarse visualmente con el codigo lineal opcional.
        if label_h_mm < 30:
            pdf.setFillColorRGB(0, 0, 0)
            pdf.setFont("Helvetica-Bold", max(8, min(price_size, 13)))
            text_y = cursor_top - max(2.0 * mm, price_h * 0.65)
            pdf.drawCentredString(center_x, text_y, price_value)
            cursor_top = text_y - row_gap
        else:
            band_h = max(price_h * 0.92, price_size * 1.45)
            band_y = cursor_top - band_h
            pdf.setFillColorRGB(0, 0, 0)
            pdf.rect(inner_x, band_y, inner_w, band_h, stroke=0, fill=1)
            pdf.setFillColorRGB(1, 1, 1)
            pdf.setFont("Helvetica-Bold", price_size)
            pdf.drawCentredString(center_x, band_y + ((band_h - price_size) / 2) + (price_size * 0.18), price_value)
            pdf.setFillColorRGB(0, 0, 0)
            cursor_top = band_y - row_gap

    if include_code:
        sku_y_center = max(inner_y + (sku_h / 2), cursor_top - (sku_h / 2))
        sku_value, sku_size = _fit_canvas_text(
            pdf,
            sku_text,
            max_w=inner_w,
            max_size=min(8, max(5, int(sku_h * 0.7))),
            min_size=5,
            font_name="Helvetica",
        )
        pdf.setFont("Helvetica", sku_size)
        pdf.drawCentredString(center_x, sku_y_center - (sku_size * 0.35), sku_value)

    # Borde fino para facilitar recorte y lectura visual del orden de grilla.
    pdf.setStrokeColorRGB(0.88, 0.88, 0.88)
    pdf.setLineWidth(0.25)
    pdf.rect(x, y, label_w_pt, label_h_pt, stroke=1, fill=0)
    pdf.restoreState()


def _build_square_5x5_a4_pdf(products, copies):
    label_w = 50 * mm
    label_h = 50 * mm
    grid = _compute_a4_grid(label_w, label_h)
    per_page = grid["cols"] * grid["rows"]

    buffer = BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    index = 0
    for product in _iter_products_with_copies(products, copies):
        slot = index % per_page
        if index > 0 and slot == 0:
            pdf.showPage()
        row = slot // grid["cols"]
        col = slot % grid["cols"]
        x = grid["margin_x"] + (col * (label_w + grid["gap_x"]))
        y_top = grid["page_h"] - grid["margin_y"] - (row * (label_h + grid["gap_y"]))
        y = y_top - label_h

        label_img = create_square_label_5x5(product)
        label_buffer = BytesIO()
        label_img.save(label_buffer, "PNG")
        label_buffer.seek(0)
        pdf.drawImage(ImageReader(label_buffer), x, y, width=label_w, height=label_h, preserveAspectRatio=False, mask="auto")
        index += 1

    if index == 0:
        pdf.showPage()
    pdf.save()
    buffer.seek(0)
    return buffer


def _bulk_dimensions_mm(size_key):
    return {
        "small": (40, 30),
        "standard": (50, 25),
        "large": (60, 40),
    }.get(size_key, (50, 25))


def _label_pixel_size(width_mm, height_mm, px_per_mm=20):
    return max(200, int(width_mm * px_per_mm)), max(120, int(height_mm * px_per_mm))


def _resolve_barcode_mode(code_value, include_ean, include_code128, *, width_mm, height_mm):
    """Resuelve el tipo de codigo mas legible segun flags y tamano fisico de etiqueta.

    - EAN13 requiere mas ancho y altura util para lectura confiable.
    - Si no hay espacio para EAN13, se usa Code128 como fallback escaneable.
    """
    if not (include_ean or include_code128):
        return None

    clean = str(code_value or "").strip()
    digits_only = clean.isdigit()
    # Umbrales practicos para lectura en impresoras termicas y lectores 1D comunes.
    ean13_supported_size = width_mm >= 38 and height_mm >= 20

    if include_ean and digits_only and ean13_supported_size:
        return "ean13"
    if include_code128:
        return "code128"
    if include_ean:
        return "code128"
    return None


def _barcode_box_mm(width_mm, height_mm, mode):
    # Mantiene tamanos fisicos que priorizan legibilidad de lector.
    if mode == "ean13":
        min_w_mm = 31.0
        min_h_mm = 13.0
        target_w_mm = max(min_w_mm, width_mm * 0.72)
        target_h_mm = max(min_h_mm, height_mm * 0.24)
    else:
        min_w_mm = 24.0
        min_h_mm = 11.0
        target_w_mm = max(min_w_mm, width_mm * 0.62)
        target_h_mm = max(min_h_mm, height_mm * 0.20)

    safe_w_mm = max(16.0, min(width_mm - 2.5, target_w_mm))
    safe_h_mm = max(9.0, min(height_mm - 2.0, target_h_mm))
    return safe_w_mm, safe_h_mm


def _build_current_a4_pdf(products, copies, size_key):
    width_mm, height_mm = _bulk_dimensions_mm(size_key)
    label_w = width_mm * mm
    label_h = height_mm * mm
    grid = _compute_a4_grid(label_w, label_h)
    buffer = BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    products_with_copies = list(_iter_products_with_copies(products, copies))

    index = 0
    for x, y, _, _ in _iter_ordered_a4_positions(len(products_with_copies), label_w, label_h, grid):
        if x is None:
            pdf.showPage()
            continue

        product = products_with_copies[index]

        _draw_label_on_canvas(
            pdf,
            product,
            x,
            y,
            label_w,
            label_h,
            include_name=True,
            include_price=True,
            include_code=True,
            include_qr=True,
        )
        index += 1

    if index == 0:
        pdf.showPage()
    pdf.save()
    buffer.seek(0)
    return buffer


def _build_sixup_a4_pdf(label_images):
    page_w, page_h = A4
    cols, rows = 2, 3
    margin_x = 7 * mm
    margin_y = 8 * mm
    gap_x = 4 * mm
    gap_y = 4 * mm
    cell_w = (page_w - (2 * margin_x) - ((cols - 1) * gap_x)) / cols
    cell_h = (page_h - (2 * margin_y) - ((rows - 1) * gap_y)) / rows
    per_page = cols * rows

    buffer = BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    count = 0

    for index, label_img in enumerate(label_images):
        slot = index % per_page
        if index > 0 and slot == 0:
            pdf.showPage()

        row = slot // cols
        col = slot % cols
        cell_x = margin_x + (col * (cell_w + gap_x))
        cell_top = page_h - margin_y - (row * (cell_h + gap_y))
        cell_y = cell_top - cell_h

        src_w, src_h = label_img.size
        scale = min(cell_w / max(1, src_w), cell_h / max(1, src_h))
        draw_w = src_w * scale
        draw_h = src_h * scale
        draw_x = cell_x + ((cell_w - draw_w) / 2)
        draw_y = cell_y + ((cell_h - draw_h) / 2)

        img_buffer = BytesIO()
        label_img.save(img_buffer, "PNG")
        img_buffer.seek(0)
        pdf.drawImage(ImageReader(img_buffer), draw_x, draw_y, width=draw_w, height=draw_h, preserveAspectRatio=False, mask="auto")
        count += 1

    if count == 0:
        pdf.showPage()
    pdf.save()
    buffer.seek(0)
    return buffer


def _create_compact_linear_label_image(product, width_mm, height_mm, *, include_name, include_price, include_code, include_date, include_ean, include_code128):
    """Render compacto para etiquetas bajas con codigo lineal (ej. 50x25).

    Prioriza legibilidad de barras y evita superposiciones internas.
    """
    img_size = _label_pixel_size(width_mm, height_mm, px_per_mm=26)
    label = Image.new("RGB", img_size, color="white")
    draw = ImageDraw.Draw(label)
    w, h = label.size

    pad_x = max(6, int(w * 0.03))
    top_h = max(24, int(h * 0.28))
    bottom_h = max(18, int(h * 0.18))
    barcode_zone_h = max(36, h - top_h - bottom_h - 6)

    code_value = str(product.barcode or product.id)
    barcode_mode = _resolve_barcode_mode(
        code_value,
        include_ean,
        include_code128,
        width_mm=width_mm,
        height_mm=height_mm,
    )

    if include_date:
        date_font = _font(max(9, int(h * 0.08)))
        draw.text((pad_x, max(3, int(h * 0.04))), utcnow().strftime("%Y-%m-%d"), fill="black", font=date_font)

    if include_name:
        name_text = f"{product.name} ({product.unit_measure or 'u'})"
        name_font = _fit_font_for_text(draw, name_text, max(30, w - (2 * pad_x)), max_size=max(16, int(h * 0.12)), min_size=9, bold=True)
        draw.text((w // 2, max(4, int(h * 0.05))), name_text, fill="black", anchor="ma", font=name_font)

    if include_price:
        price_text = f"$ {float(product.price or 0):.2f}"
        price_font = _fit_font_for_text(draw, price_text, max(26, int(w * 0.32)), max_size=max(13, int(h * 0.12)), min_size=9, bold=True)
        draw.text((w - pad_x, max(4, int(h * 0.05))), price_text, fill="black", anchor="ra", font=price_font)

    if barcode_mode:
        try:
            code_img = generate_ean13_code(code_value) if barcode_mode == "ean13" else generate_code128_code(code_value)
            target_w = max(int(w * 0.78), int(w * 0.68))
            target_h = max(28, int(barcode_zone_h * 0.88))
            code_img = code_img.resize((target_w, target_h), Image.Resampling.LANCZOS)
            bx = (w - target_w) // 2
            by = top_h + max(1, (barcode_zone_h - target_h) // 2)
            label.paste(code_img, (bx, by))
        except Exception:
            pass

    if include_code:
        code_font = _fit_font_for_text(draw, code_value, max(20, w - (2 * pad_x)), max_size=max(10, int(h * 0.10)), min_size=7)
        draw.text((w // 2, h - max(2, int(h * 0.05))), code_value, fill="black", anchor="ms", font=code_font)

    return label


def _create_sheet_label_image(
    product,
    width_mm,
    height_mm,
    *,
    include_name,
    include_price,
    include_code,
    include_qr,
    include_ean,
    include_code128,
    include_date,
):
    compact_linear = height_mm <= 30 and bool(include_ean or include_code128)
    if compact_linear:
        return _create_compact_linear_label_image(
            product,
            width_mm,
            height_mm,
            include_name=include_name,
            include_price=include_price,
            include_code=include_code,
            include_date=include_date,
            include_ean=include_ean,
            include_code128=include_code128,
        )

    img_size = _label_pixel_size(width_mm, height_mm, px_per_mm=24)
    label = create_product_label(
        product.barcode or product.id,
        f"{product.name} ({product.unit_measure or 'u'})",
        product.price,
        size=img_size,
        include_name=include_name,
        include_price=include_price,
        include_code=include_code,
        include_qr=include_qr,
    )

    if include_ean or include_code128:
        draw = ImageDraw.Draw(label)
        code_value = str(product.barcode or product.id)
        barcode_mode = _resolve_barcode_mode(
            code_value,
            include_ean,
            include_code128,
            width_mm=width_mm,
            height_mm=height_mm,
        )
        try:
            if barcode_mode == "ean13":
                code_img = generate_ean13_code(code_value)
            elif barcode_mode == "code128":
                code_img = generate_code128_code(code_value)
            else:
                code_img = None
            if code_img is None:
                raise ValueError("Modo de codigo no disponible")

            code_w_mm, code_h_mm = _barcode_box_mm(width_mm, height_mm, barcode_mode)
            code_w = max(80, int((code_w_mm / width_mm) * label.width))
            code_h = max(26, int((code_h_mm / height_mm) * label.height))
            code_img = code_img.resize((code_w, code_h), Image.Resampling.LANCZOS)
            x = max(2, int((1.2 / width_mm) * label.width))
            y = label.height - code_h - max(2, int((1.1 / height_mm) * label.height))
            label.paste(code_img, (x, y))
            draw.rectangle((x - 1, y - 1, x + code_w + 1, y + code_h + 1), outline="black", width=1)
        except Exception:
            pass

    if include_date:
        draw = ImageDraw.Draw(label)
        draw.text((max(2, int(label.width * 0.02)), max(2, int(label.height * 0.03))), utcnow().strftime("%Y-%m-%d"), fill="black", font=_font(max(8, int(label.height * 0.06))))
    return label


def _build_custom_sheet_a4_pdf(product, quantity, size_key, *, include_name, include_price, include_code, include_qr, include_ean, include_code128, include_date):
    width_mm, height_mm = _label_dimensions_mm(size_key)
    use_linear_barcode = bool(include_ean or include_code128)

    # En formatos compactos, prioriza legibilidad de 1D y evita sobrecargar.
    effective_include_qr = include_qr
    effective_include_code = include_code
    if height_mm <= 30 and use_linear_barcode:
        effective_include_qr = False
        effective_include_code = False

    base_label_w = width_mm * mm
    base_label_h = height_mm * mm
    total = max(quantity, 1)
    grid = _compute_adaptive_a4_layout(total, base_label_w, base_label_h)
    label_w = grid["label_w"]
    label_h = grid["label_h"]
    buffer = BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    for x, y, _, _ in _iter_ordered_a4_positions(total, label_w, label_h, grid):
        if x is None:
            pdf.showPage()
            continue

        _draw_label_on_canvas(
            pdf,
            product,
            x,
            y,
            label_w,
            label_h,
            include_name=include_name,
            include_price=include_price,
            include_code=effective_include_code,
            include_qr=effective_include_qr,
        )

        # Opcionales de codigos/date sobre la misma etiqueta A4 (sin miniaturizar QR).
        if include_date:
            pdf.setFont("Helvetica", 6)
            pdf.drawString(x + (1.2 * mm), y + label_h - (2.0 * mm), utcnow().strftime("%Y-%m-%d"))

        if include_ean or include_code128:
            code_value = str(product.barcode or product.id)
            barcode_mode = _resolve_barcode_mode(
                code_value,
                include_ean,
                include_code128,
                width_mm=width_mm,
                height_mm=height_mm,
            )
            try:
                if barcode_mode == "ean13":
                    code_img = generate_ean13_code(code_value)
                elif barcode_mode == "code128":
                    code_img = generate_code128_code(code_value)
                else:
                    code_img = None
                if code_img is None:
                    raise ValueError("Modo de codigo no disponible")

                code_w_mm, code_h_mm = _barcode_box_mm(width_mm, height_mm, barcode_mode)
                code_w = code_w_mm * mm
                code_h = code_h_mm * mm
                code_img = code_img.resize((max(80, int(code_w * 4)), max(26, int(code_h * 4))), Image.Resampling.LANCZOS)
                code_buffer = BytesIO()
                code_img.save(code_buffer, "PNG")
                code_buffer.seek(0)
                code_x = x + (1.1 * mm)
                code_y = y + (1.1 * mm)
                pdf.drawImage(ImageReader(code_buffer), code_x, code_y, width=code_w, height=code_h, preserveAspectRatio=False, mask="auto")
            except Exception:
                pass

    pdf.save()
    buffer.seek(0)
    return buffer


def _square_labels_per_page():
    grid = _compute_a4_grid(50 * mm, 50 * mm)
    return max(1, grid["cols"] * grid["rows"])


def _resolve_bulk_products(base_query, product_model, *, scope_key, selected_ids, single_id):
    products = base_query.order_by(product_model.name).all()
    if scope_key == "selected":
        if not selected_ids:
            return []
        selected_set = {int(pid) for pid in selected_ids if str(pid).isdigit()}
        return [p for p in products if p.id in selected_set]
    if scope_key == "single":
        if not single_id:
            return []
        return [p for p in products if p.id == single_id]
    return products


def _payment_qr_text():
    alias = request.form.get("payment_alias") or request.args.get("alias") or ""
    cbu = request.form.get("payment_cbu") or request.args.get("cbu") or ""
    cvu = request.form.get("payment_cvu") or request.args.get("cvu") or ""
    text = request.form.get("payment_text") or request.args.get("text") or ""
    url = request.form.get("payment_url") or request.args.get("url") or ""
    return "\n".join(part for part in [text, f"Alias: {alias}" if alias else "", f"CBU: {cbu}" if cbu else "", f"CVU: {cvu}" if cvu else "", url] if part)


@bp.route("/")
@tenant_required
def generate():
    from app import Product, scope_query_to_company

    search = request.args.get("search", "")
    query = scope_query_to_company(Product.query.filter_by(active=True), Product)
    if search:
        like = f"%{search}%"
        query = query.filter((Product.name.ilike(like)) | (Product.barcode.ilike(like)))
    products = query.order_by(Product.name).all()
    return render_template("qr_labels/generate.html", products=products)


@bp.route("/image/<int:id>")
@tenant_required
def qr_image(id):
    from app import Product, scope_query_to_company

    product = scope_query_to_company(Product.query, Product).filter(Product.id == id).first_or_404()
    img = generate_qr_code(product.barcode or product.id)
    buffer = BytesIO()
    img.save(buffer, "PNG")
    buffer.seek(0)
    return send_file(buffer, mimetype="image/png", download_name=f"qr_{product.id}.png")


@bp.route("/code128/<int:id>")
@tenant_required
def code128_image(id):
    from app import Product, scope_query_to_company

    product = scope_query_to_company(Product.query, Product).filter(Product.id == id).first_or_404()
    img = generate_code128_code(product.barcode or product.id)
    buffer = BytesIO()
    img.save(buffer, "PNG")
    buffer.seek(0)
    return send_file(buffer, mimetype="image/png", download_name=f"code128_{product.id}.png")


@bp.route("/payment-qr.png")
@tenant_required
def payment_qr():
    img = generate_qr_code(_payment_qr_text() or "StockArmobile")
    buffer = BytesIO()
    img.save(buffer, "PNG")
    buffer.seek(0)
    return send_file(buffer, mimetype="image/png", download_name="qr_cobro.png")


@bp.route("/label/<int:id>")
@tenant_required
def print_single(id):
    from app import Product, scope_query_to_company

    product = scope_query_to_company(Product.query, Product).filter(Product.id == id).first_or_404()
    label_name = f"{product.name} ({product.unit_measure or 'u'})"
    img = create_product_label(product.barcode, label_name, product.price)
    buffer = BytesIO()
    img.save(buffer, "PNG")
    buffer.seek(0)
    return send_file(buffer, mimetype="image/png", as_attachment=True, download_name=f"etiqueta_{product.id}.png")


@bp.route("/label-sheet/<int:id>", methods=["POST"])
@tenant_required
def print_product_sheet(id):
    from app import Product, scope_query_to_company

    product = scope_query_to_company(Product.query, Product).filter(Product.id == id).first_or_404()
    size_key = request.form.get("label_size") or "50x25"
    quantity = request.form.get("quantity", 1, type=int) or 1
    width_mm, height_mm = _label_dimensions_mm(size_key)
    include_name = bool(request.form.get("include_name"))
    include_price = bool(request.form.get("include_price"))
    include_code = bool(request.form.get("include_code"))
    include_qr = bool(request.form.get("include_qr"))
    include_ean = bool(request.form.get("include_ean"))
    include_code128 = bool(request.form.get("include_code128"))
    include_date = bool(request.form.get("include_date"))
    ordered_a4 = bool(request.form.get("ordered_a4"))

    if ordered_a4:
        buffer = _build_custom_sheet_a4_pdf(
            product,
            quantity,
            size_key,
            include_name=include_name,
            include_price=include_price,
            include_code=include_code,
            include_qr=include_qr,
            include_ean=include_ean,
            include_code128=include_code128,
            include_date=include_date,
        )
        return send_file(buffer, mimetype="application/pdf", as_attachment=True, download_name=f"etiquetas_a4_{product.id}_{size_key}.pdf")

    images = []
    for _ in range(max(quantity, 1)):
        images.append(
            _create_sheet_label_image(
                product,
                width_mm,
                height_mm,
                include_name=include_name,
                include_price=include_price,
                include_code=include_code,
                include_qr=include_qr,
                include_ean=include_ean,
                include_code128=include_code128,
                include_date=include_date,
            )
        )
    buffer = _build_sixup_a4_pdf(images)
    return send_file(buffer, mimetype="application/pdf", as_attachment=True, download_name=f"etiquetas_{product.id}_{size_key}.pdf")


@bp.route("/labels", methods=["GET"])
@tenant_required
def generate_labels():
    codigo = request.args.get("codigo")
    if codigo:
        from app import Product, scope_query_to_company

        product = scope_query_to_company(Product.query.filter_by(barcode=codigo), Product).first()
        if product:
            return redirect(url_for("qr_labels.print_single", id=product.id))
    return redirect(url_for("qr_labels.generate"))


@bp.route("/print-all", methods=["POST"])
@tenant_required
def print_all():
    from app import Product, scope_query_to_company

    base_query = scope_query_to_company(Product.query.filter_by(active=True), Product)
    scope_key = (request.form.get("print_scope") or "all").strip().lower()
    selected_ids = request.form.getlist("selected_product_ids")
    single_product_id = request.form.get("single_product_id", type=int)
    products = _resolve_bulk_products(
        base_query,
        Product,
        scope_key=scope_key,
        selected_ids=selected_ids,
        single_id=single_product_id,
    )
    if not products:
        flash("No hay productos para imprimir con la seleccion actual.", "warning")
        return redirect(url_for("qr_labels.generate"))

    format_key = request.form.get("label_format") or request.args.get("label_format") or "current"
    label_size = request.form.get("size") or request.args.get("size") or "standard"
    copies = request.form.get("copies", request.args.get("copies", 1), type=int) or 1
    fill_page = bool(request.form.get("fill_page"))
    ordered_a4 = bool(request.form.get("ordered_a4"))

    if scope_key == "single" and fill_page and format_key == "square_5x5":
        copies = _square_labels_per_page()

    if format_key == "square_5x5":
        buffer = _build_square_5x5_a4_pdf(products, copies)
        return send_file(buffer, mimetype="application/pdf", as_attachment=True, download_name="etiquetas_5x5_a4.pdf")

    if ordered_a4:
        buffer = _build_current_a4_pdf(products, copies, label_size)
        return send_file(buffer, mimetype="application/pdf", as_attachment=True, download_name="etiquetas_a4_ordenadas.pdf")

    images = []
    dimensions = {"small": (260, 320), "standard": (300, 400), "large": (380, 480)}.get(label_size, (300, 400))
    for product in products:
        for _ in range(max(copies, 1)):
            images.append(create_product_label(product.barcode, f"{product.name} ({product.unit_measure or 'u'})", product.price, size=dimensions))
    buffer = _build_sixup_a4_pdf(images)
    return send_file(buffer, mimetype="application/pdf", as_attachment=True, download_name="etiquetas_productos.pdf")


@bp.route("/ticket/<int:sale_id>.pdf")
@tenant_required
def generate_pdf_ticket(sale_id):
    from app import Company, FiscalDocument, Sale, SaleItem
    from flask import current_app
    from pathlib import Path
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Paragraph, Preformatted
    from services.sales.receipt_service import ReceiptService
    from sales import _sale_ticket_accessible_query

    sale_query = Sale.query.options(selectinload(Sale.items).selectinload(SaleItem.product))
    sale = _sale_ticket_accessible_query(sale_query, Sale).filter(Sale.id == sale_id).first_or_404()
    company = Company.query.filter_by(id=sale.company_id).first() if sale.company_id else None
    context = ReceiptService.ticket_context(company=company, sale=sale)
    authorized_fiscal_document = (
        FiscalDocument.query.filter_by(
            company_id=sale.company_id,
            source_type="sale",
            source_id=sale.id,
            status="authorized",
        )
        .order_by(FiscalDocument.id.desc())
        .first()
    )
    ticket_text = ReceiptService.ticket_text(
        sale,
        context["ticket_name"],
        fiscal_document=authorized_fiscal_document,
    )

    settings = context.get("printer_settings") or {}
    paper_size = str(settings.get("paper_size") or "Ticket80").strip().lower()
    is_a4 = paper_size == "a4"
    is_letter = paper_size in {"carta", "letter"}
    if is_a4:
        page_size, margin, font_size, leading, max_line = A4, 12 * mm, 8, 10, 95
    elif is_letter:
        page_size, margin, font_size, leading, max_line = letter, 12 * mm, 8, 10, 95
    else:
        # Thermal roll: estimate page length from the actual ticket line count.
        lines = ticket_text.splitlines()
        page_size = (80 * mm, max(110 * mm, (len(lines) * 4.6 + 16) * mm))
        margin, font_size, leading, max_line = 4 * mm, 6.5, 8, 38

    if authorized_fiscal_document:
        page_size = (page_size[0], page_size[1] + 42 * mm)

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=page_size,
        rightMargin=margin,
        leftMargin=margin,
        topMargin=margin,
        bottomMargin=margin,
    )
    style = ParagraphStyle(
        "StockArTicket",
        fontName="Courier",
        fontSize=font_size,
        leading=leading,
        spaceAfter=0,
    )
    story = []
    logo_payload = getattr(company, "logo_data", None) if company is not None else None
    logo_url = str(context.get("logo_url") or "").strip()
    if not logo_payload and logo_url.startswith("/static/"):
        logo_path = Path(current_app.static_folder or "") / logo_url.removeprefix("/static/")
        try:
            if logo_path.is_file():
                logo_payload = logo_path.read_bytes()
        except OSError:
            logo_payload = None
    if logo_payload:
        try:
            story.append(PdfImage(BytesIO(bytes(logo_payload)), width=42 * mm, height=22 * mm, kind="proportional"))
            story.append(Spacer(1, 3 * mm))
        except Exception:
            current_app.logger.warning("No se pudo incluir el logo en el PDF del ticket de venta %s.", sale.id)
    story.append(Preformatted(ticket_text, style, maxLineLength=max_line))
    if authorized_fiscal_document:
        try:
            from services.fiscal.qr_service import create_qr_png

            qr_buffer = create_qr_png(authorized_fiscal_document, box_size=4)
            fiscal_qr_image = PdfImage(
                BytesIO(qr_buffer.getvalue()),
                width=32 * mm,
                height=32 * mm,
            )
            fiscal_qr_image.hAlign = "CENTER"
            story.extend([
                Spacer(1, 2 * mm),
                fiscal_qr_image,
                Paragraph(
                    "QR oficial para consultar el comprobante autorizado en ARCA.",
                    ParagraphStyle(
                        "FiscalTicketQrHint",
                        parent=style,
                        alignment=1,
                        fontSize=6,
                        leading=7,
                    ),
                ),
            ])
        except Exception:
            current_app.logger.warning(
                "No se pudo agregar el QR ARCA al PDF del ticket de la venta %s.",
                sale.id,
                exc_info=True,
            )
    doc.build(story)
    buffer.seek(0)
    return send_file(buffer, mimetype="application/pdf", as_attachment=False, download_name=f"ticket_{sale.id}.pdf")


def _ticket_lines(sale):
    from app import Company
    from services.sales.receipt_service import ReceiptService

    company = Company.query.filter_by(id=sale.company_id).first() if getattr(sale, "company_id", None) else None
    context = ReceiptService.ticket_context(company=company, sale=sale)
    return ReceiptService.ticket_text(sale, context["ticket_name"]).splitlines()
