# Auditoría e implementación: Mercado Pago Point PDV

**Fecha de corte:** 2026-12-27  
**Repositorio:** `camilojm33-debug/stockARmobile`  
**Base revisada:** `main` en `45b3a6d6ea7af0c18d5dd44dad05e3e3867ba689`  
**Rama:** `feat/mercadopago-point-pdv-20261227`  
**PR:** [#469 — Mercado Pago Point PDV](https://github.com/camilojm33-debug/stockARmobile/pull/469) (borrador)

## Decisión de arquitectura

Cada empresa conecta su propia cuenta de Mercado Pago por OAuth. El vendedor inicia el cobro desde el PDV web/móvil; StockArMobile envía una orden Point a la terminal vinculada a la sucursal y caja activa. El dinero se acredita directamente en la cuenta del comercio.

Se reutiliza `MercadoPagoOAuthService` y `MercadoPagoConnection`; no se crea una cuenta concentradora ni una segunda implementación de tokens. El cliente Point queda separado de Checkout Pro y del QR actual.

## Auditoría del repositorio

- `services/mercadopago_oauth_service.py`: ya tenía primitives OAuth, cifrado Fernet de access/refresh tokens, refresh y consulta de perfil.
- `app.py`: modelo `MercadoPagoConnection` con conexión única por empresa.
- **Brecha encontrada:** existían servicio/modelo OAuth pero no se encontró un flujo web registrado de conexión/callback. La rama agrega conexión, callback con state ligado a usuario/empresa, desconexión protegida y pantalla.
- `services/mercadopago_service.py`: Checkout Pro, preferencias QR POS, suscripciones y consultas de pagos. Se mantiene sin incorporar contratos Point.
- `sales.py`: cálculo de carrito, snapshots POS, sucursal/caja y finalización QR existentes. Point usa el cálculo de servidor y un alias dedicado hacia el pipeline de finalización; el QR mantiene su rama actual.
- `company_billing.py`: el endpoint existente `/admin/webhooks/mercadopago` procesa pagos/preapproval. Se agrega un despacho temprano exclusivo para `type=order`; los otros tipos siguen en `WebhookService`.
- `Payment`, `PaymentHistory` y `WebhookEvent`: permiten guardar el ledger Point y deduplicar eventos sin agregar tablas ni migraciones.
- `render.yaml`: no se modificó; no se leyeron ni cambiaron valores secretos o variables de Render.

## Diseño implementado en la rama

### 1. Cliente Point

`services/mercadopago_point_service.py`:
- listado paginado de terminales;
- creación de órdenes `POST /v1/orders`;
- consulta y cancelación;
- reembolsos totales/parciales;
- validación de importes, referencias externas, terminales, order IDs, expiración e idempotencia;
- firma HMAC de webhooks con la clave de la aplicación existente;
- distingue rechazos determinísticos del proveedor (4xx) de resultados inciertos (timeouts/5xx); los primeros se registran como rechazados y permiten un nuevo intento, los segundos bloquean un segundo cobro hasta conciliar.

### 2. OAuth y terminales

`mercadopago_point.py` y `templates/mercadopago_point/`:
- conectar y desconectar la cuenta de cada empresa;
- callback con state aleatorio y validación de empresa/usuario;
- preservar las asignaciones de terminal al reautorizar la misma cuenta;
- bloquear cambios/desconexiones mientras existan órdenes pendientes o pagos Point dentro de la ventana de reembolso;
- descubrir terminales y mostrar cuáles no están en modo PDV;
- vincular una terminal PDV a una sucursal y caja de StockArMobile;
- impedir reutilizar una terminal en más de una caja de StockArMobile.

Las asignaciones se guardan dentro de `MercadoPagoConnection.metadata_json`; no se agregó una migración.

### 3. Ledger e idempotencia

`services/mercadopago_point_ledger_service.py`:
- reutiliza `Payment` con `provider=mercadopago_point`;
- `payment_id` local estable derivado de empresa, usuario y clave idempotente;
- `external_reference` determinística, sin datos personales;
- snapshot inmutable de carrito, terminal, sucursal, caja e importe;
- persiste el intento antes de llamar a Mercado Pago;
- bloquea reintentos si el resultado es incierto;
- preserva un estado aprobado si el webhook llega antes que la respuesta de creación.

No se crea una segunda orden cuando hay un timeout que podría haber sido procesado por Mercado Pago.

### 4. PDV y venta

`sales.py` y `static/assets/js/cart-manager.js`:
- opción primaria “Mercado Pago Point”;
- no permite pago mixto con Point en este primer alcance;
- no permite cobrar presupuestos/quotes por Point todavía;
- recalcula el carrito en servidor y verifica cliente, empresa, sucursal, caja y terminal vinculada;
- envía la orden a la terminal;
- consulta el estado y recupera intentos tras recargar la página;
- solo habilita finalizar la venta cuando el webhook valida orden `processed` y pago `accredited`;
- utiliza el pipeline de venta existente para actualizar caja, inventario y datos de venta;
- conserva el ID real de orden Point en la referencia de la venta.

### 5. Webhooks

El evento `type=order` se despacha desde el endpoint ya configurado `MP_NOTIFICATION_URL` (`/admin/webhooks/mercadopago`) hacia el handler Point. Los pagos y preapproval continúan por el procesador actual sin cambiar su semántica.

Antes de actualizar una venta se valida:
- firma HMAC y antigüedad del timestamp;
- cuenta vendedora (`user_id`);
- tipo e ID de orden;
- referencia externa local;
- terminal de destino;
- importe y moneda;
- estado de orden y transacción acreditada.

Los eventos se deduplican con `WebhookEvent`; el pago se registra en `PaymentHistory`. Los estados aprobados no se degradan por notificaciones tardías.

**Configuración manual pendiente:** en la misma aplicación de Mercado Pago usada por StockArMobile, habilitar el tópico **Order** para la URL HTTPS existente. No crear una segunda URL que deje fuera pagos/preapproval ni restablecer la clave secreta innecesariamente. Si Mercado Pago exige una nueva clave, actualizar `MP_WEBHOOK_SECRET` coordinadamente para que sigan validándose todos los eventos.

### 6. Cancelaciones y reembolsos

- Cancelación solo para órdenes no pagadas; se consulta la orden y se valida cuenta, referencia y terminal antes de cancelar.
- Reembolsos totales/parciales solo después de pago procesado.
- Se valida saldo reembolsable, importe, moneda, cuenta, terminal y ventana de 90 días.
- Cada intento de reembolso tiene idempotencia local y remota; un resultado incierto bloquea nuevos reembolsos hasta conciliación.
- La venta no se marca como reembolsada solo por enviar una solicitud; se espera confirmación del proveedor.

### 7. Offline

Las rutas Point de creación, finalización y cancelación están en `CHECKOUT_ONLINE_ONLY_PREFIXES` del Service Worker. No se deben encolar ni reproducir sin conexión. Se versionó el cache del Service Worker a v29 y se invalidó el asset del PDV; la cola e identidad offline de IndexedDB no se modificaron. La actualización debe probarse en navegador con una cola offline preexistente antes de LIVE.

## Pruebas agregadas

- contrato HTTP Point: importe, referencia, idempotencia, paginación, cancelación y reembolsos;
- firma HMAC, timestamps y secretos faltantes;
- ledger durable, colisiones de clave, payload modificado, usuarios/empresas diferentes y timeout ambiguo;
- registro de rutas y preservación de rutas QR;
- despacho aditivo del webhook existente;
- webhook Point acreditado y entrega duplicada;
- regresión de Service Worker para que operaciones Point no se encolen offline.

## Limitaciones explícitas de este corte

- Solo carrito normal; quotes/presupuestos quedan fuera de este primer alcance.
- Point debe ser el único medio de pago de la venta; no se admite pago mixto.
- La terminal debe estar configurada previamente en modo PDV en Mercado Pago.
- El tópico Order debe habilitarse en el panel de la aplicación de Mercado Pago.
- No se ejecutaron cobros reales ni se probó físicamente la terminal.
- No se modificó `main` ni se desplegó a Render.

## Pendiente antes de LIVE

1. Obtener resultado de CI para el HEAD de la PR y corregir fallos.
2. Ejecutar regresiones completas y pruebas PostgreSQL/SQLite en el entorno del proyecto.
3. Revisar permisos de cada endpoint y validar UI en navegador/teléfono.
4. Configurar tópico Order en Mercado Pago conservando el endpoint y secreto existentes.
5. Prueba manual con el Point Smart real: conexión, terminal, aprobación, rechazo, cancelación, expiración, reembolso parcial y total.
6. Revisar logs y conciliación; confirmar que no se alteraron Checkout Pro, QR, suscripciones, activaciones, renovaciones, cancelaciones, ARCA ni backups.
7. Despliegue gradual en Render, smoke tests y confirmación LIVE.

## Estado de este corte

**En desarrollo / NO LIVE.** La rama y la PR #469 están abiertas en borrador. La implementación de cliente, OAuth, terminales, ledger, flujo POS y webhook está en la rama; CI está ejecutándose. No se modificó `main`, no se desplegó, no se ejecutaron migraciones, no se hicieron cobros reales y no se modificaron secretos/variables de Render.
