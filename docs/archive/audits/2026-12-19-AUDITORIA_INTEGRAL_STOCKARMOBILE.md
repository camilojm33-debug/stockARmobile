# Auditoría integral de StockArMobile

**Corte:** 2026-12-19
**Commit inspeccionado:** `56fe5e749038e3aa43c851039ea37db7f5f4cdd4`
**Rama de trabajo:** `audit/production-readiness-20261219`
**Conclusión del corte:** **NO APTO PARA PRODUCCIÓN Y COMERCIALIZACIÓN** hasta cerrar los bloqueos descritos abajo.

> Este informe registra una auditoría basada en código, pruebas del commit, comprobaciones públicas y evidencia de Render. No afirma que todos los módulos hayan pasado una prueba manual/E2E, ni que Mercado Pago o ARCA hayan sido verificados con credenciales productivas. Los estados de implementación, test, despliegue y validación real se mantienen separados.

## Resumen ejecutivo

- La rama `main` estaba limpia y en el commit indicado al iniciar la revisión. El trabajo de documentación se realiza en una rama separada.
- La suite de GitHub Actions `StockArMobile tests`, ejecutada sobre el commit indicado, terminó con **1.565 aprobadas, 0 fallidas, 4 omitidas y 493 advertencias**. La ejecución local con Python 3.14.2 terminó con **1.565 aprobadas, 0 fallidas, 4 omitidas y 492 advertencias en 773,24 s**. La diferencia de una advertencia entre runners queda pendiente de clasificación.
- Las 4 omisiones locales se identificaron: 3 casos de `tests/test_postgres_transaction_concurrency.py` y 1 caso de `tests/test_tenant_load_capacity.py`, omitidos en SQLite porque requieren PostgreSQL real. El job PostgreSQL efímero del workflow `CI` ejecutó las suites de concurrencia y capacidad y aprobó. La suite automatizada también aprobó migración/validación, backup/restore y concurrencia/recuperación fiscal. Esto no es una prueba de la base productiva.
- El paso CI de compilación, análisis de dependencias/código y verificación de una sola cabeza Alembic terminó correctamente. Esto es un control automatizado acotado, no una certificación de ausencia de vulnerabilidades.
- **Render web verificado el 2026-12-19 01:41 UTC:** servicio `stockARmobile` LIVE, deploy `dep-dcita3vlot8c73dk9a70`, build/deploy correctos y SHA `56fe5e749038e3aa43c851039ea37db7f5f4cdd4`, coincidente con el commit inspeccionado. Los logs consultados registraron `/readyz` HTTP 200. Esto resuelve la incertidumbre sobre el deploy del servicio web, no sobre cron, workers u otros procesos.
- La integración de Render confirmó que `ARCA_PRODUCTION_ENABLED` existe, pero no permitió verificar su valor efectivo. El manifiesto [render.yaml](./render.yaml) declara `ARCA_PRODUCTION_ENABLED=0` y sólo declara secretos centrales de operador para homologación. **No se afirma que ARCA productivo esté habilitado**; la habilitación y las validaciones fiscales siguen como bloqueo P0.
- `https://www.stockarmobile.com/` también respondió HTTP 200. `/readyz` sólo confirma que la aplicación pudo ejecutar `SELECT 1`; no demuestra migraciones completas, servicios externos ni operación comercial.
- No se ejecutaron cobros, cambios de suscripción, mensajes, operaciones contra ARCA ni escrituras en datos de producción.
- No se encontró una falla funcional confirmada que justificara cambiar código durante este corte. **No se modificó código de facturación, Mercado Pago, suscripciones ni activación.**

### Porcentaje y método de verificación

- **Pruebas automatizadas ejecutadas en GitHub:** 1.565/1.565 aprobadas = **100% de los casos ejecutados**; 4 casos se omitieron y no cuentan como aprobados. Fuente: [ejecución 50421135278](https://github.com/camilojm33-debug/stockARmobile/actions/runs/50421135278).
- **Recorrido comercial completo verificado en producción:** 0/1 cadenas completas = **0%**. No se ejecutó en producción el recorrido registro → pago → activación → configuración → venta → CAE → impresión.
- **Cobertura funcional por módulo:** **no cuantificada**. El número de tests no equivale al número de operaciones, permisos o pantallas verificadas; faltan matrices E2E por módulo y rol.

## Inventario funcional y estado de evidencia

Los blueprints se registran en [app.py](./app.py); la aplicación también contiene rutas heredadas en ese archivo. La presencia de código o una prueba relacionada no equivale a certificar todos los flujos del módulo.

| Área | Código/pantallas principales | Evidencia automatizada localizada | Estado en este corte |
|---|---|---|---|
| Inicio, dashboard, SEO y disponibilidad | `dashboard.py`, `app.py`, `seo_pages.py` | smoke, readiness, métricas | Parcial; sólo web pública y `/readyz` comprobados externamente |
| Empresas, login, recuperación y empleados | `auth.py`, `company_billing.py`, `saas.py` | smoke, hardening, permisos | Parcial; sin recorrido de alta/recuperación con correo real |
| Roles, permisos, sucursales | `stockarmobile/permissions.py`, `branches.py` | `test_audit_regressions.py`, multi-sucursal y PostgreSQL | Parcial; no se completó matriz de todos los endpoints y roles |
| Productos, categorías, marcas, códigos, stock | `products.py`, `qr_labels.py` | productos, Excel, inventario, etiquetas | Parcial; no se recorrieron todos los CRUD ni archivos en navegador |
| Clientes y CRM | `clients.py`, `crm.py`, `crm_models.py` | Excel, CRM, consentimiento y tenant | Parcial |
| Ventas, POS, tickets, descuentos | `sales.py`, `services/sales/`, `templates/ventas/` | servicios de ventas, recibos y smoke | Parcial; sin caja física/impresora real |
| Compras, proveedores y pagos | `purchases.py`, `stockarmobile/supplier_purchase_payments.py` | compras, Excel, concurrencia PostgreSQL | Parcial |
| Caja, tesorería y gastos | `cash.py`, `cash_treasury.py`, `expenses.py` | smoke y regresiones relacionadas | Parcial; sin conciliación real de caja |
| Presupuestos, promociones y mayoristas | `quotes.py`, `promotions.py`, `wholesale_pricing.py` | suites específicas y regresiones | Parcial; sin prueba visual completa |
| Reportes e importación/exportación | `reports.py`, servicios Excel | regresiones de Excel y smoke | Parcial; faltan formatos grandes/malformados y E2E |
| Facturación ARCA | `company_billing.py`, `services/fiscal/` | conexión, A/B/C POS, tickets, concurrencia y recuperación | Código y pruebas de CI; sin emisión real ni producción confirmada |
| SaaS, planes, pagos, suscripciones | `saas.py`, `company_billing.py`, `services/billing_service.py` | contratos MP, aislamiento, lifecycle y reconciliación | Código y pruebas simuladas; proveedor real no verificado |
| Agentes IA y canales | `ai_agents.py`, `services/ai_agent/`, `whatsapp_agent.py` | aislamiento, permisos, cuotas, herramientas y mocks | Código y pruebas; no se validó proveedor IA/Meta en vivo ni consumo/costos reales |
| Superadmin, soporte y referidos | `saas.py`, `support.py`, `referrals.py` | suites parciales | Parcial; falta revisión manual de cada acción administrativa |
| Backups y tareas programadas | `maintenance.py`, `scripts/`, `render.yaml` | restauración y verificación en PostgreSQL efímero | CI aprobada; no se probó restauración de backup productivo |
| Agente local de impresión/móvil | `desktop_agent/`, service worker y UI adaptable | pruebas limitadas de agente y sintaxis JS | Parcial; no probado en terminal/dispositivo del cliente |

## Hallazgos priorizados

### P0 — Bloqueos de salida comercial

1. **P0 — Valor efectivo de `ARCA_PRODUCTION_ENABLED` y habilitación fiscal no verificados.**
   - Evidencia: la variable existe en Render; su valor efectivo no se pudo consultar. `render.yaml` fija `ARCA_PRODUCTION_ENABLED=0`; `services/fiscal/connection_service.py` falla de forma cerrada si el flag no está habilitado.
   - Riesgo: no poder emitir CAE en producción, aunque la interfaz y homologación funcionen. No se debe inferir habilitación a partir de que la variable exista o el deploy esté LIVE.
   - Acción: responsable de Render debe confirmar el valor efectivo, revisar secretos/certificados de producción y ejecutar el preflight y la emisión controlada descritos en [AUDITORIA_ARCA.md](./AUDITORIA_ARCA.md). No habilitar el flag sin autorización y homologación aprobada.
   - Estado: **bloqueado P0** hasta verificar el valor y completar las validaciones fiscales; no se cambió configuración ni secreto.
2. **P0 — No hay evidencia de cadena completa de contratación y activación en un entorno real controlado.**
   - Evidencia: pruebas automatizadas con dobles de Mercado Pago; no se hicieron transacciones sandbox ni se verificó una activación de extremo a extremo.
   - Riesgo: un prospecto puede pagar sin completar el onboarding o la habilitación.
   - Estado: **bloqueado** hasta ensayo sandbox y validación de conciliación.

### P1 — Riesgos relevantes antes de vender

- No se verificaron en navegador los flujos de todos los módulos, sucursales, usuarios y permisos.
- No se probó emisión fiscal real en homologación ni el ciclo real de certificados/delegación; no emitir facturas reales en producción para probar.
- No se validaron credenciales, webhooks ni renovaciones reales de Mercado Pago.
- Sólo se verificaron los logs de deploy indicados arriba y el HTTP 200 de `/readyz`; no se revisaron logs completos/errores, reinicios, métricas, cron/workers, configuración efectiva de base ni migraciones aplicadas en Render.
- No se ejecutó restauración sobre una copia real aislada de un backup productivo.
- Los agentes IA tienen herramientas y controles de tenant probados con fixtures; no se midieron consumo, costos ni calidad con proveedor real.

### P2 — Calidad y operación

- GitHub reporta 493 advertencias pytest. Deben clasificarse y asignarse; el resultado verde no las convierte en irrelevantes.
- Los precios del catálogo son valores de bootstrap modificables por Superadmin. Sin lectura aprobada de la configuración productiva no se deben presentar como precio vigente.
- No hay evidencia actual de browser E2E, impresoras físicas, lectores, dispositivos móviles ni carga HTTP externa.

### P3 — Mejoras

- Añadir telemetría de build/commit visible en un endpoint administrativo no público y controles de release reproducibles.
- Automatizar recorridos UI con cuentas sintéticas y reportes de accesibilidad/usabilidad.
- Definir SLOs y pruebas de carga antes de aumentar workers, pool o instancias.

## Seguridad, aislamiento y arquitectura

- ARCA: modelos `FiscalConnection`, `FiscalCredential`, `FiscalAuthTicket`, `FiscalPointOfSale` y `FiscalDocument` contienen restricciones únicas y claves foráneas compuestas por empresa. Las pruebas fiscales de PostgreSQL validan concurrencia, aislamiento y restricciones de tenant.
- Credenciales fiscales: el código cifra certificados/claves, valida CUIT, vigencia y par criptográfico; credenciales de operador se cargan desde secretos del servidor, no desde formularios del tenant.
- POS ARCA: los permisos `arca_pos` están separados de la administración fiscal; el endpoint de emitir/PDF está diferenciado de configuración. Las pruebas de regresión cubren el mapeo y la visibilidad en POS.
- Tickets: se filtra la información fiscal a documentos autorizados con CAE válido; hay pruebas para estados pendiente/rechazado y QR.
- Mercado Pago: hay pruebas de firma/contrato, idempotencia y aislamiento por conexión de comercio. Son pruebas con sustitutos, no pruebas contra la API real.
- Agentes: herramientas reciben `company_id` explícito, y hay pruebas de historial, conversación, permisos y datos de tenant. La ejecución con proveedores reales queda pendiente.
- No se realizó un test de penetración, revisión exhaustiva IDOR de cada ruta ni análisis forense de todo el historial Git. No se debe interpretar el CI verde como certificación de seguridad.

## Pruebas y estado de producción

| Verificación | Resultado | Límite |
|---|---|---|
| Suite `StockArMobile tests` en GitHub | 1.565 passed, 0 failed, 4 skipped, 493 warnings | Fixtures/DB de test; no es E2E externo |
| Suite local | 1.565 passed, 0 failed, 4 skipped, 492 warnings, 773,24 s | Los cuatro skips son casos PostgreSQL; se ejecutaron aparte en CI PostgreSQL |
| CI compile/security/Alembic | Pasos aprobados en el commit revisado | No cubre todo riesgo de seguridad; artefactos de diagnóstico acotados |
| CI PostgreSQL | Aprobadas migración/validación, backup/restore, concurrencia fiscal/DB y carga de 100 tenants | PostgreSQL efímero y pruebas de aplicación |
| Render servicio web | LIVE; deploy `dep-dcita3vlot8c73dk9a70`; build/deploy correctos; SHA coincide con `56fe5e749038e3aa43c851039ea37db7f5f4cdd4` (verificado 2026-12-19 01:41 UTC) | Evidencia del servicio web; no cubre cron, workers ni otros procesos |
| `/readyz` en logs de deploy | HTTP 200 | Sólo confirma respuesta y query `SELECT 1` |
| Variable `ARCA_PRODUCTION_ENABLED` en Render | Existe; valor efectivo no consultado | `render.yaml` declara `0`; producción permanece bloqueada/no verificada |
| Migraciones, logs completos, cron/workers, métricas y configuración efectiva de DB | No verificados | Requiere revisión adicional del responsable de Render |
| Sitio público | HTTP 200 | No confirma operación autenticada ni integraciones reales |
| Mercado Pago/ARCA/IA/Meta en vivo | No ejecutado | Requiere sandbox y credenciales controladas |
| Backup productivo | No ejecutado | Requiere copia aislada y autorización |

## Cambios hechos y pendientes

- Cambios funcionales: **ninguno**. No se encontró una deficiencia reproducible que justificara un parche de código en este corte.
- Cambios de documentación: los siete documentos de esta auditoría y puesta en marcha.
- Mercado Pago: código y configuración de pagos intactos.
- No se aplicaron migraciones, no se escribieron datos productivos y no se emitieron comprobantes.
- Evidencia Render agregada: servicio web LIVE, deploy y SHA coincidente; valor efectivo del flag ARCA y estado de cron/workers quedan expresamente pendientes.
- El inventario y los pasos pendientes se detallan en [PLAN_PUESTA_PRODUCCION.md](./PLAN_PUESTA_PRODUCCION.md) y [CHECKLIST_GO_LIVE.md](./CHECKLIST_GO_LIVE.md).

## Fuentes

- [CI del commit 56fe5e7](https://github.com/camilojm33-debug/stockARmobile/actions/runs/50421135278)
- [CI principal y job PostgreSQL](https://github.com/camilojm33-debug/stockARmobile/actions/runs/50421135288)
- Evidencia de Render consultada el 2026-12-19 01:41 UTC: servicio `stockARmobile`, deploy `dep-dcita3vlot8c73dk9a70`, SHA `56fe5e749038e3aa43c851039ea37db7f5f4cdd4`.
- [Auditoría integral histórica](./docs/auditoria-integral-stockarmobile.md) (corte anterior; no sustituye este informe)
- [Auditoría de capacidad histórica](./docs/auditoria-capacidad-100-comercios-20261117.md)
- [Configuración Render como código](./render.yaml)
- Documentación oficial ARCA: [WSAA](https://www.arca.gob.ar/ws/documentacion/wsaa.asp), [Webservices de factura electrónica](https://www.arca.gob.ar/ws/documentacion/ws-factura-electronica.asp), [ayuda de webservices](https://www.arca.gob.ar/fe/ayuda/webservice.asp).
