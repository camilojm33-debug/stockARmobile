# Checklist Go-Live de StockArMobile

**Commit revisado:** `56fe5e749038e3aa43c851039ea37db7f5f4cdd4`
**Estados:** `APROBADO` = evidencia concreta; `PENDIENTE` = no probado; `BLOQUEADO` = falta acceso, credencial o trámite. No marcar por inferencia.

## Código y CI

- [x] Rama principal limpia al inicio del corte; release candidato identificado.
- [x] Suite `StockArMobile tests`: 1.565 aprobadas, 0 fallidas, 4 omitidas, 493 advertencias (CI del commit exacto); ejecución local: 1.565 aprobadas, 4 omitidas, 492 advertencias.
- [x] Motivo de las cuatro omisiones locales: tres tests de concurrencia transaccional y uno de capacidad requieren PostgreSQL; la job PostgreSQL de CI los ejecutó y aprobó.
- [x] CI de PostgreSQL efímero: migración/validación, backup/restore, concurrencia y casos fiscales aprobados.
- [x] Compilación Python, chequeos de seguridad configurados y single Alembic head aprobados en CI.
- [ ] Clasificar 493 advertencias y determinar cuáles requieren corrección previa.
- [ ] Completar revisión manual/E2E por todos los roles y módulos.
- [ ] Revisar todos los endpoints y recursos con matriz tenant/sucursal/rol.

## Render y base de datos

- [x] Sitio público devuelve HTTP 200.
- [x] `/readyz` devuelve HTTP 200 durante esta revisión.
- [x] Confirmar servicio web Render `stockARmobile` en estado `LIVE`: deploy `dep-dcita3vlot8c73dk9a70`, build/deploy correctos (evidencia consultada 2026-12-19 01:41 UTC).
- [x] Confirmar que el SHA del servicio web coincide con el aprobado: `56fe5e749038e3aa43c851039ea37db7f5f4cdd4`.
- [ ] Verificar SHA/estado/salud de cron, workers y demás procesos; no cubiertos por la evidencia del servicio web.
- [ ] Confirmar build/start command, worker/threads y health check en el servicio activo.
- [ ] Confirmar PostgreSQL asociado, migraciones aplicadas y locks/errores.
- [ ] Confirmar disco persistente y ubicación real de archivos.
- [ ] Revisar reinicios, logs de aplicación y cron/jobs de producción.
- [ ] Probar backup/restore de copia aislada con datos de producción anonimizados.
- [ ] Aprobar rollback de aplicación y procedimiento compatible con migraciones.

## ARCA

- [x] Código diferencia certificado propio y operador delegado por empresa/perfil.
- [x] Pruebas de certificados, asociación de credenciales, aislamiento, idempotencia y recuperación aprobadas en CI.
- [x] Tickets distinguen CAE autorizado de estados pendiente/rechazado; ticket fiscal requiere autorización persistida.
- [ ] Confirmar flag efectivo de producción y credenciales en Render.
- [ ] Configurar y probar certificado propio en homologación con WSAA/WSFEv1.
- [ ] Configurar y probar delegación formal y operador en homologación.
- [ ] Probar cada sucursal/punto de venta, receptor y Factura A/B/C en homologación.
- [ ] Verificar CAE, vencimiento, QR, PDF y ticket térmico desde el POS.
- [ ] Confirmar procedimiento de expiración/renovación de certificados.
- [ ] Obtener aprobación fiscal explícita antes de habilitar emisión productiva.
- [ ] Confirmar prueba WSFEX sólo si se comercializa Factura E desde StockArMobile.

## Mercado Pago y contratación

- [x] Código mantiene flujos de checkout, suscripción, webhook y conciliación existentes; este cambio no modifica pagos.
- [x] Tests de contrato, idempotencia y aislamiento multiempresa aprobados en CI.
- [ ] Ejecutar sandbox: aprobado, pendiente, rechazado, cancelado y callback/webhook duplicado.
- [ ] Verificar firma y reconciliación ante timeout ambiguo sin duplicar checkout/cobro.
- [ ] Confirmar renovación, cancelación, cambio de plan y vigencia de acceso después de cancelar.
- [ ] Verificar checkout → webhook aprobado → activación automática → login de administrador.
- [ ] Confirmar precios y límites reales desde catálogo efectivo, no sólo defaults del repositorio.
- [ ] Confirmar escenarios de reembolso y autorización manual de cobros.

## Seguridad y datos

- [x] CI ejecuta `pip-audit` y Bandit con umbrales configurados.
- [x] Controles de cifrado/tenant para credenciales ARCA y tokens Mercado Pago tienen pruebas.
- [ ] Revisión de secretos en configuración efectiva y Git history.
- [ ] Verificar CSRF, cookie/sesión, recuperación de cuenta, rate limit y logs en entorno productivo.
- [ ] Revisar endpoints superadmin con autenticación reforzada y auditoría.
- [ ] Confirmar aislamiento tenant/sucursal para CRUD de módulos y exportaciones.
- [ ] Asegurar que alertas/logs no incluyan tokens, firmas, certificados o claves.

## Operación de cliente

- [ ] Registro/onboarding y creación del primer superadmin verificados.
- [ ] Pago y habilitación sin intervención manual verificados en sandbox.
- [ ] Alta de empresa, empleados y permisos verificados.
- [ ] Alta/importación de productos, clientes, stock y precios verificada.
- [ ] Venta con caja, cobro, descuentos y persistencia verificada.
- [ ] Factura de homologación, ticket, QR y PDF verificados.
- [ ] Uso de agentes IA con cuota/plan y rechazo de operación sensible sin permiso verificado.
- [ ] Impresora/dispositivo móvil y recuperación ante desconexión probados.
- [ ] Soporte, backups y procedimiento de incidentes publicados y asignados.

## Go / No-Go

**Estado de este corte: NO GO.** El estado LIVE y el SHA del servicio web están verificados. Siguen bloqueando la salida el valor efectivo de `ARCA_PRODUCTION_ENABLED`, las validaciones fiscales, las pruebas sandbox de Mercado Pago, el recorrido E2E comercial y las verificaciones pendientes de cron/workers, migraciones y entorno.

Para autorizar el lanzamiento:

- [ ] Cero P0 abiertos y P1 operativos resueltos.
- [ ] Evidencia de todas las secciones anteriores adjunta al release.
- [ ] Responsable técnico, fiscal, pagos y comercial aprobaron el mismo SHA.
- [ ] Rollback y soporte están disponibles durante la ventana.
