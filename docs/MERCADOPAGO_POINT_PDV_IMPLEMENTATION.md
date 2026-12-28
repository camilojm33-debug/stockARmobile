# Auditoría inicial e implementación: Mercado Pago Point PDV

**Fecha:** 2026-12-27  
**Repositorio:** `camilojm33-debug/stockARmobile`  
**Base revisada:** `main` en `45b3a6d6ea7af0c18d5dd44dad05e3e3867ba689`  
**Rama de trabajo:** `feat/mercadopago-point-pdv-20261227`

## Decisión de arquitectura

Cada empresa conectará su propia cuenta Mercado Pago. Se reutiliza el OAuth multiempresa existente; no se crean credenciales compartidas ni una segunda implementación de OAuth. El vendedor inicia el cobro desde el PDV web/móvil y la orden se envía a una terminal Point configurada en modo PDV.

La nueva integración utiliza la Orders API de Point (`POST /v1/orders`, `GET /terminals/v1/list`, consulta y cancelación de órdenes), con token OAuth de la empresa y clave de idempotencia por orden. Checkout Pro, QR actual, suscripciones, activaciones, renovaciones, cancelaciones y webhooks actuales quedan fuera de alcance.

## Evidencia de repositorio

- `services/mercadopago_oauth_service.py`: primitivas OAuth, cifrado Fernet de access/refresh tokens, refresh y consulta de perfil.
- `app.py`: modelo `MercadoPagoConnection`, relación única por empresa y campos de cuenta/token.
- **Brecha encontrada:** el servicio y el modelo OAuth existían, pero no se encontró un flujo web de conexión/callback de Mercado Pago registrado en la aplicación. Esta PR incorpora las rutas de conexión, callback con state ligado a empresa/usuario, desconexión y pantalla inicial.
- `services/mercadopago_service.py`: cliente actual de Checkout Pro, preferencias QR POS, suscripciones y consultas de pagos. No se debe extender con lógica Point que pueda mezclar contratos.
- `sales.py`: flujo de QR POS existente, snapshot de venta, sucursal/caja y conciliación.
- `services/webhook_service.py`: webhooks de pagos/preapproval actuales y resolución de cuenta por empresa/collector.
- `render.yaml`: OAuth y secreto de webhook existentes declarados. No se leyeron valores secretos ni se modificó configuración de Render.
- `tests/test_mercadopago_tenant_isolation.py`, `tests/test_mercadopago_production_hardening.py`, `tests/test_pos_qr_multibranch.py`: cobertura existente relacionada.

## Hallazgos y riesgos

1. OAuth por empresa ya existe y se puede reutilizar mediante `MercadoPagoOAuthService.ensure_access_token(company_id=...)`.
2. No se encontró implementación de Point Orders API ni modelo persistente de órdenes Point.
3. El QR del PDV existente es Checkout Pro (`/checkout/preferences`), no cobro en terminal Point.
4. La conexión OAuth es única por empresa; el nuevo flujo debe validar terminal y orden bajo la misma empresa y seller account.
5. El webhook actual procesa pagos/preapproval; Point emite eventos `type=order` con estados de orden. La ruta existente ahora despacha solamente esos eventos al handler Point; el resto sigue exactamente por `WebhookService`.
6. El flujo de cobro necesita un ledger local durable antes del POST externo. Los timeouts ambiguos deben bloquear un segundo intento y reconciliar consultando la orden; no basta con el header de idempotencia remoto.
7. La base Alembic tiene antecedentes de migraciones protegidas y una cadena productiva sensible. No aplicar migraciones a producción hasta inspeccionar head, baseline y compatibilidad SQLite/PostgreSQL.
8. La documentación de seguridad existente señala un riesgo histórico de pérdida de ledger tras restauración de backup para QR. Point deberá tratarse con controles equivalentes o superiores, incluyendo revisión del alcance de backups/restores antes de declararlo listo.

## Primera etapa implementada

Se agrega un cliente aislado `services/mercadopago_point_service.py` con:
- listado paginado de terminales;
- creación de orden Point con importe decimal validado, referencia externa no PII, expiración y `X-Idempotency-Key`;
- consulta y cancelación de orden;
- token de acceso recibido explícitamente, sin leer ni modificar secretos globales;
- no reintenta automáticamente una solicitud con timeout: informa resultado incierto.

Pruebas unitarias de contrato del cliente agregadas en `tests/test_mercadopago_point_service.py`.

## Etapas siguientes antes de LIVE

1. Persistencia idempotente de órdenes Point (empresa, sucursal, caja, venta, terminal, amount, referencia, idempotency key, provider order ID, status, eventos).
2. Configuración/vinculación de terminales por empresa/sucursal/caja con validación contra terminales que devuelve Mercado Pago y modo PDV.
3. Endpoints tenant-scoped y UI de conexión/selección/cobro sin modificar el QR existente.
4. Webhook de órdenes Point independiente, firma verificada con el secreto de Webhooks ya configurado para la aplicación (la clave existente `MP_WEBHOOK_SECRET` / `WEBHOOK_SECRET`), deduplicación y conciliación consultando la orden con el token de la empresa.
5. Integración transaccional con venta/caja/inventario: confirmar solo ante `processed` y pago acreditado; manejar `action_required`, `failed`, `canceled`, `expired`, `refunded`.
6. Pruebas de aislamiento entre empresas/sucursales, idempotencia, reintentos, timeouts, eventos duplicados, fallos y regresiones del checkout/QR/suscripciones.
7. CI completa, revisión de migración en PostgreSQL y SQLite, revisión de seguridad y despliegue gradual.
8. Prueba manual con terminal Point Smart de prueba y cuenta de prueba. Producción requiere configuración de notificaciones de la aplicación principal y tokens OAuth de cada vendedor; no realizar cobros reales sin autorización operativa específica.

## Estado de este corte

**En desarrollo / NO LIVE.** Se creó la rama independiente y se inició el cliente HTTP Point y sus pruebas. No se modificó `main`, no se abrió PR, no se desplegó, no se ejecutaron migraciones, no se hicieron cobros reales y no se leyeron ni alteraron secretos/variables de Render.
