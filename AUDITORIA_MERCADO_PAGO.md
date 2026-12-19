# Auditoría de Mercado Pago, suscripciones y activación

**Corte:** 2026-12-19
**Commit:** `56fe5e749038e3aa43c851039ea37db7f5f4cdd4`
**Estado:** código y regresiones revisados; **no se probó una transacción real/sandbox en esta sesión**.

## Garantía de preservación

El requisito de máxima criticidad se respetó: **no se modificó ningún archivo de lógica, ruta, configuración o modelo de Mercado Pago, cobro, suscripción, renovación, cancelación, webhook, cambio de plan o activación**. Este corte añade documentación solamente. El `diff` funcional de Mercado Pago es cero.

La auditoría y las pruebas observadas no sustituyen un ensayo de sandbox. No se declara que el cobro productivo ni la habilitación automática hayan sido verificados.

La aplicación web de Render está LIVE con SHA `56fe5e749038e3aa43c851039ea37db7f5f4cdd4` en el deploy `dep-dcita3vlot8c73dk9a70` (evidencia consultada 2026-12-19 01:41 UTC). Esto confirma la versión del servicio web, no la presencia/validez de secretos de Mercado Pago, la salud de workers ni el funcionamiento real de cobros y webhooks.

## Componentes revisados

- `services/mercadopago_service.py`: API client, checkout, idempotency headers, preapproval y validación de firma/timestamp de webhook.
- `services/mercadopago_subscription_service.py`: ciclo de preapproval, estados y fin/renovación.
- `services/billing_service.py` y `services/subscription_service.py`: checkout del plan, estado local y suscripción.
- `services/webhook_service.py`: validación y aplicación de notificaciones, conexión por comercio, collector y referencia externa.
- `company_billing.py`: checkout y endpoint público de webhook; la ruta webhook está exenta de CSRF y depende de la verificación de firma del servicio.
- `render.yaml`: variables declaradas para modo, tokens, OAuth, URLs, webhook y trabajos de reconciliación.

## Evidencia automatizada

La suite del commit incluye pruebas de contrato para:

- Preapproval mensual con estado inicial `pending`, importe/ARS, frecuencia e idempotency key.
- Checkout QR de suscripción IA como pago único, separado de un preapproval recurrente.
- Cancelación del contrato con el estado Mercado Pago esperado.
- Reembolso idempotente del checkout superseded.
- Reutilización de preapproval pendiente si la respuesta anterior fue ambigua; no duplicar contrato.
- Aislamiento OAuth por vendedor/empresa, token del merchant y collector del pago.
- Rechazo del webhook cuando el collector no corresponde al comercio.
- Separación del lifecycle de IA respecto de la suscripción estándar.
- Reconciliación de eventos/pagos y operaciones de cobro pendientes en otras suites.

GitHub reportó 1.565 aprobadas, 4 omitidas y 493 advertencias en el run de tests del SHA revisado. Estas pruebas usan mocks/fixtures para interacciones externas; no acreditan conectividad, estado de credenciales ni aceptación actual de Mercado Pago.

## Riesgos y validaciones pendientes

1. **P1:** ejecutar en sandbox todos los estados: aprobado, pendiente, rechazado, timeout, webhook duplicado, cancelación, renovación y cambio de plan.
2. **P1:** comprobar que un webhook firmado asocia comercio, collector y referencia externa correctos antes de activar acceso.
3. **P1:** probar un timeout ambiguo y confirmar que reconciliación reutiliza la operación, sin segundo cobro ni segunda suscripción.
4. **P1:** comprobar reactivación y vigencia de servicio hasta el fin del período pagado después de cancelar.
5. **P1:** probar onboarding pagado a través del checkout comercial, entrega/uso del enlace de activación y login del administrador.
6. **P1:** verificar configuración efectiva de `MP_MODE`, tokens, OAuth encryption key, webhook secret y URLs en Render sin copiar los valores a logs o a este informe.
7. **P2:** confirmar planes/precios desde la base efectiva y contrastarlos con la página comercial; los defaults de código no garantizan que la base productiva use esos valores.
8. No se hicieron cobros reales, no se cancelaron suscripciones de clientes y no se modificaron secretos/URLs.

## Procedimiento de validación sin alterar el circuito

1. Usar cuenta y credenciales sandbox autorizadas.
2. Crear checkout desde la ruta y UI existentes, sin cambiar payloads ni endpoint.
3. Registrar el identificador de prueba y resultado esperado, omitiendo token/email/datos personales.
4. Enviar notificaciones sólo mediante los mecanismos sandbox oficiales.
5. Confirmar firma, evento persistido, company/collector, estado de pago y estado de acceso.
6. Repetir notificación para verificar idempotencia.
7. Simular timeout sólo en pruebas controladas; verificar búsqueda/reconciliación antes de cualquier reintento.
8. Confirmar cancelación/renovación desde ambos lados (estado remoto y local).
9. Adjuntar logs saneados y capturas sin datos personales.
10. Revertir/limpiar únicamente entidades de sandbox conforme al proceso del proveedor.

## Fuentes

- Código y pruebas descritos arriba.
- [Suite CI del commit](https://github.com/camilojm33-debug/stockARmobile/actions/runs/50421135278)
- [Pipeline CI/PostgreSQL](https://github.com/camilojm33-debug/stockARmobile/actions/runs/50421135288)
- [Plan de puesta en producción](./PLAN_PUESTA_PRODUCCION.md)
