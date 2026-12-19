# Plan de puesta en producción de StockArMobile

**Objetivo:** cerrar las validaciones técnicas, fiscales, de pagos y soporte sin alterar el circuito de Mercado Pago ni probar contra datos/clientes reales.
**Commit de partida:** `56fe5e749038e3aa43c851039ea37db7f5f4cdd4`.

## Roles responsables

- **Responsable de Render/DevOps:** dashboard, variables, despliegues, base, logs, cron, backup y rollback.
- **Responsable fiscal del producto:** homologación, certificados, delegaciones, puntos de venta y revisión normativa/operativa ARCA.
- **Responsable de pagos:** sandbox Mercado Pago, webhooks, cancelación, renovación y conciliación.
- **QA:** pruebas UI/E2E, permisos, tenants, sucursales, impresión y captura de evidencia.
- **Producto/Comercial:** confirmar catálogo/precios actuales en producción, textos y promesas comerciales.
- **Desarrollo:** corregir defectos reproducibles y entregar cada cambio en rama/PR con regresión.

## Secuencia con dependencias

| Fase | Responsable | Dependencia | Trabajo y criterio de salida |
|---|---|---|---|
| 0. Congelar release candidato | DevOps + Desarrollo | Ninguna | Identificar SHA aprobado, rama, workflow, migraciones pendientes y ventana de cambio. El SHA del build debe coincidir con el aprobado antes de continuar. |
| 1. Verificación Render de sólo lectura | DevOps | Fase 0 | Confirmar servicio web LIVE, commit desplegado, región/plan, health check `/readyz`, comando build/start, workers, DB PostgreSQL, disco `/var/data`, variables presentes (sólo presencia/estado; nunca compartir valores), cron y logs. Adjuntar captura o export seguro sin secretos. |
| 2. Copia y recuperación | DevOps + QA | Acceso a PostgreSQL/backup | Crear copia en entorno aislado, restaurar, comprobar conteos/integridad y documentar RPO/RTO. No restaurar sobre producción. La CI ya valida casos en PostgreSQL efímero, no la recuperación de una copia productiva. |
| 3. Migraciones | DevOps + Desarrollo | Fases 0–2 | Comparar `flask db heads` con revisión de `alembic_version`; ensayar `upgrade` con copia/staging; medir locks y duración. Sólo luego aprobar la ventana productiva y rollback. |
| 4. Pagos Mercado Pago sandbox | Responsable de pagos + QA | Fases 0–3 | Probar checkout, pago aprobado/pendiente/rechazado, firma webhook, idempotencia, renovación, cancelación, cambio de plan y reconciliación con cuentas sandbox. No cambiar endpoints/estados/lógica del circuito durante la prueba. |
| 5. ARCA homologación — certificado propio | Responsable fiscal + QA | Fase 1 y datos fiscales de prueba | Cargar certificado de homologación, verificar CUIT, WSAA, WSFEv1, puntos y sucursales; emitir/consultar sólo en homologación, verificar estados, CAE/QR/PDF/ticket. |
| 6. ARCA homologación — operador delegado | Responsable fiscal + QA | Fase 5 y trámite de delegación | Confirmar relación/servicio en los sistemas oficiales, validar certificado de operador asociado al servicio y CUIT autorizada; comprobar aislamiento por empresa. No copiar claves privadas a la base del comercio. |
| 7. Recorrido de cliente | QA + Producto | Fases 2–6 | Ejecutar registro, plan, sandbox de pago, activación, alta de empresa/usuarios/productos, stock, venta, caja, facturación de homologación, ticket/PDF y reportes. Capturar consola, requests, resultado y persistencia. |
| 8. Go/No-Go y despliegue | Todos | Fases 0–7 | Revisar [CHECKLIST_GO_LIVE.md](./CHECKLIST_GO_LIVE.md); resolver todos los P0 y P1; aprobar un PR; programar despliegue; confirmar SHA, `/readyz`, logs y recorrido de humo. |
| 9. Observación/rollback | DevOps + Soporte | Fase 8 | Vigilar health, logs, tareas, cobros y métricas por una ventana aprobada. Si falla criterio, ejecutar rollback de app conforme a procedimiento y evaluar migración por separado; nunca restaurar datos sin plan y aprobación. |

## Puertas de aprobación

1. **Sin acceso Render autenticado no se certifica despliegue.** La respuesta pública HTTP 200 no basta.
2. **No habilitar `ARCA_PRODUCTION_ENABLED`** hasta aprobar homologación, certificados, autorización de empresa, perfil de producción, punto por sucursal y responsables fiscales.
3. **No hacer compras reales para QA.** Usar cuentas de sandbox y órdenes controladas; confirmar que no quedan cargos, preaprobaciones o clientes reales.
4. **No modificar Mercado Pago** para facilitar pruebas. Mantener el contrato actual, conciliación y estados.
5. **No ejecutar migraciones destructivas** ni restaurar backups sobre producción como parte de una prueba.
6. **No declarar estabilidad** por una compilación o health check solamente.

## Rollback

- Registrar SHA anterior, SHA candidato, hora, resultado de migración y URL del deploy.
- Para fallo de aplicación sin cambio de esquema incompatible: volver al último deploy sano desde Render y comprobar `/healthz`, `/readyz`, login y logs.
- Si una migración cambió el esquema, no asumir que volver sólo el código es seguro. Usar migración de reversa revisada o restaurar una copia según un procedimiento probado y aprobado.
- No borrar datos, conexiones fiscales, tickets CAE, estados de cobro ni eventos de webhook durante un rollback.
- Validar que workers/cron apunten a la misma versión compatible y que no repitan operaciones con efectos externos.

## Dependencias externas todavía requeridas

- Acceso de sólo lectura al dashboard/API de Render y al historial de deploys.
- Responsable con acceso a datos de entorno/DB; compartir únicamente checklist de presencia, no valores secretos.
- Cuentas sandbox de Mercado Pago y configuración verificable de webhooks.
- CUIT/certificados/relación ARCA de homologación para cada modalidad.
- Dispositivo/impresora y navegador de QA, con datos ficticios.
- Copia de backup productivo anonimizada o entorno restaurable aislado.

Hasta completar esas fases, la decisión permanece **NO GO para lanzamiento comercial integral**.
