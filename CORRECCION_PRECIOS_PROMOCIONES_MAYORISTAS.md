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
- `stockarmobile/permissions.py`
- `whatsapp_agent.py`
- `tests/test_sales_services.py`
- `tests/test_smoke.py`
- `tests/test_vendor_order_service.py`
- `tests/test_wholesale_pricing.py`

## Permisos y descuentos

- `sales_apply_discounts` está en el catálogo de permisos de empleados y se persiste con las membresías de empresa.
- Administradores y superadministradores mantienen autorización; tener solamente `sales` no otorga permiso para aplicar descuentos manuales.
- Los servicios backend filtran los descuentos manuales HTTP no autorizados, validan importes y descartan como autoridad los importes aplicados enviados por el cliente.
- Los límites negativos y descuentos superiores al importe disponible se rechazan.
- En descuentos manuales y promociones no se acumulan rebajas: se aplica la mayor.
- Las conversiones de presupuestos y los snapshots de pagos QR preservan únicamente los importes históricos confiables guardados por el servidor.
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
- Las regresiones dirigidas de descuentos, presupuestos y precios mayoristas pasaron; los cuatro fallos que aparecieron en la primera corrida general se corrigieron y se revalidaron.
- Suite general CI rastreada con Python 3.14.2/Pillow 13.1.0.dev0: **1647 aprobadas, 7 omitidas, 0 fallidas** (841 s).
- CI del PR: pendiente de publicación.

## Circuitos fuera de alcance

El diff de esta corrección no modifica Mercado Pago, checkout QR, webhooks, suscripciones, ARCA, backups, restauraciones ni secretos. Se conserva sin cambios `sales.py`; la autorización se aplica en servicios compartidos.

## Pendientes

- Revisar el resultado final de la suite general y los checks remotos del PR.
- Completar validación funcional con datos de homologación antes de usar los cambios en producción.
