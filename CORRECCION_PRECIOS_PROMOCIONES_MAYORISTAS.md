# Corrección de precios, promociones y descuentos mayoristas

## Resumen

Se endureció la autorización de descuentos manuales en el backend y se alinearon los precios mayoristas vencidos en ventas y WhatsApp. El cambio conserva snapshots históricos confiables y evita que los datos de descuentos enviados por el navegador actúen como autoridad.

## Archivos de la corrección

- `company_billing.py`
- `quotes.py`
- `services/sales/audit_service.py`
- `services/sales/discount_service.py`
- `services/sales/inventory_service.py`
- `services/sales/pricing_service.py`
- `services/sales/sale_service.py`
- `services/sales_calculation_service.py`
- `services/wholesale_pricing_service.py`
- `sales.py`
- `stockarmobile/permissions.py`
- `whatsapp_agent.py`
- `tests/test_sales_services.py`
- `tests/test_smoke.py`
- `tests/test_vendor_order_service.py`
- `tests/test_wholesale_pricing.py`
- `CORRECCION_PRECIOS_PROMOCIONES_MAYORISTAS.md`

## Permisos y descuentos

- `sales_apply_discounts` está en el catálogo de permisos de empleados y se persiste con las membresías de empresa.
- Administradores y superadministradores mantienen autorización; tener solamente `sales` no otorga permiso para aplicar descuentos manuales.
- Los servicios backend filtran los descuentos manuales HTTP no autorizados, validan importes y descartan como autoridad los importes aplicados enviados por el cliente.
- Los límites negativos y descuentos superiores al importe disponible se rechazan.
- En descuentos manuales y promociones no se acumulan rebajas: se aplica la mayor.
- El QR POS calcula descuentos y promociones con los mismos servicios que el checkout normal; su snapshot persiste importes calculados por el servidor, no importes aplicados enviados por el navegador.
- Al cobrar un presupuesto, el QR usa sus artículos, precios y descuentos históricos guardados y verifica el total antes de crear el pago.
- La finalización valida empresa, usuario, referencia, sucursal, caja, importe y moneda contra el pago aprobado y el snapshot. No reconstruye ajustes desde el cuerpo de la solicitud.
- Los pagos aprobados que no pueden conciliarse quedan registrados en auditoría asociados al pago. La clave de venta derivada del pago preserva la idempotencia ante reintentos.
- La auditoría de venta registra el descuento aplicado.

## Precios mayoristas

- Una lista vencida no aporta su tarifa: se resuelve al precio minorista vigente y no bloquea la compra.
- Las consultas de precios y el carrito de WhatsApp informan el fallback y permiten continuar.
- Una lista vigente sin tarifa aplicable sigue siendo un error comercial en los flujos con validación estricta; las listas inactivas o futuras tampoco se aceptan como tarifas válidas.
- La selección de tarifas y tramos conserva la resolución existente por cantidad.

## Validación

- Python del proyecto: 3.14 (`.python-version` y CI).
- El entorno global con Pillow 13.0.0 reprodujo un `Floating-point exception` nativo en la prueba de `INT32_MIN / -1`; no se ocultó ni se desactivó la prueba.
- El virtualenv del proyecto usa Pillow `13.1.0.dev0`; `tests/test_pillow_security.py`: 2 aprobadas.
- Regresiones dirigidas de QR, descuentos, promociones, presupuestos y sucursales: **56 aprobadas**; se verifican importes y monedas discrepantes, idempotencia y descuentos históricos.
- Suite general: bloqueada durante la colección por el archivo local sin seguimiento `tests/test_pos_qr_idempotency.py`, que importa `PosQrCreationRequest` desde `app.py` aunque ese símbolo no existe. No se omitió ni desactivó esa prueba.
- CI remoto del PR para `38b714636b78eba3e536b242392dc91dc62f07f3`: **6 checks aprobados**, incluidos tests generales, WhatsApp y PostgreSQL backup/restore.

## Circuitos fuera de alcance

El cambio del checkout QR está limitado a `sales.py`; no modifica la implementación de Mercado Pago, webhooks, suscripciones, ARCA, backups, restauraciones ni secretos.

## Pendientes

- La colección local general sigue dependiendo de resolver el test no rastreado indicado arriba; CI remoto sí completó todos sus checks.
- Completar validación funcional con datos de homologación antes de usar los cambios en producción.
