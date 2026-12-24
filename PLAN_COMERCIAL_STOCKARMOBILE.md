# Plan comercial de StockArMobile

**Corte del código:** 2026-12-19, commit `56fe5e749038e3aa43c851039ea37db7f5f4cdd4`.
**Importante:** es un inventario del código y de valores de bootstrap, no una cotización ni confirmación de precios productivos. El catálogo de planes persiste en la base y puede ser modificado por Superadmin; la base de producción no fue consultada.

El servicio web de Render está LIVE en el deploy `dep-dcita3vlot8c73dk9a70` con el mismo SHA (evidencia consultada 2026-12-19 01:41 UTC). Esto no verifica precios efectivos, cron/workers, cobros reales ni emisión ARCA productiva.

## Producto que puede describirse con evidencia de código

StockArMobile es una aplicación SaaS de gestión para comercios con inventario, productos, clientes, ventas/POS, caja, compras, reportes, sucursales, CRM, presupuestos, promociones, precios mayoristas, integraciones y herramientas de IA. Algunas funciones dependen de permisos, módulos contratados, límites y configuración externa.

### Módulos detectados

- Gestión: empresa, usuarios, permisos, sucursales, dashboard y soporte.
- Operación: productos/códigos/stock, clientes, compras/proveedores, ventas/POS, caja/tesorería, gastos y reportes.
- Comercial: presupuestos, CRM, promociones, listas mayoristas, referidos y canales.
- Integraciones: Mercado Pago, ARCA (WSFEv1 y WSFEXv1 en código), WhatsApp/Meta, proveedores IA, email/SMTP y Redis.
- Operación técnica: importación/exportación, respaldos, restauración y tareas programadas.

La cobertura de cada flujo y su estado de producción debe consultarse en [auditoría histórica del 19/12/2026](./docs/archive/audits/2026-12-19-AUDITORIA_INTEGRAL_STOCKARMOBILE.md). No presentar un módulo como comercialmente verificado sólo porque existe en el repositorio.

## Planes SaaS: valores de bootstrap del repositorio

Fuente: `services/plan_service.py`. `ensure_defaults()` sólo crea planes ausentes; no sobrescribe cambios de Superadmin. Por ello, estos importes son los defaults en el código, **no los precios efectivos de la base productiva**.

| Plan | Precio bootstrap | Duración | Usuarios | Productos | Clientes | Sucursales | Funciones declaradas |
|---|---:|---:|---:|---:|---:|---:|---|
| Trial | ARS 0 | 10 días | 2 | 150 | 250 | 1 | Inventario, ventas, clientes, reportes básicos |
| Emprendedor | ARS 15.598,80 | 30 días | 3 | 1.200 | 2.000 | 1 | Inventario, ventas, clientes, reportes, Excel |
| Negocio | ARS 35.998,80 | 30 días | 8 | 12.000 | 12.000 | 1 | Emprendedor + compras, caja, kardex, controlador de precios, promociones, mayoristas y facturación electrónica ARCA |
| Premium | ARS 65.998,80 | 30 días | 50 | 100.000 | 100.000 | 5 | `all` según catálogo de bootstrap |

Confirmar en la base efectiva precio, moneda, duración, límites, estado y `features_json` de cada plan antes de anunciarlo. El literal `all` debe contrastarse con el gating de cada endpoint para evitar prometer disponibilidad no verificada.

## Planes de IA declarados por código

Fuente: `services/ai_agent/usage_service.py`. Valores mensuales definidos en código; no se hizo una transacción productiva ni se verificó si el catálogo de cobro vigente coincide.

| Plan IA | Precio fuente | Límite indicado | Agentes/funciones declaradas |
|---|---:|---:|---|
| Inicio | ARS 13.662/mes | 300 | Asistente Empresarial |
| Vendedor | ARS 57.468/mes | 1.500 | Asistente + Vendedor IA |
| Negocio IA | ARS 81.468/mes | 5.000 | Asistente, Vendedor, Analista; controlador de precios |
| IA PRO | ARS 206.868/mes | 15.000 | Asistente, Vendedor, Analista, Marketing; procesamiento de facturas, controlador y rollback de precios |

Verificar si los límites representan mensajes/uso facturable y si los precios están vigentes antes de ofrecerlos; la tabla de código no certifica el coste real del proveedor IA ni la configuración de producción.

## Agentes y utilidad comercial demostrable

- **Asistente Empresarial:** herramientas sobre ventas, productos, stock, clientes, precios y consultas de negocio, con aislamiento y uso sujeto a plan.
- **Vendedor IA:** atención de consultas, recomendaciones, preparación de presupuestos/pedidos y canales; integración con checkout depende de configuración.
- **Analista IA:** indicadores/alertas y análisis de datos de comercio.
- **Marketing IA:** propuesta de campañas y borradores; las opciones declaran aprobación requerida.
- **Comercial IA:** herramientas de oferta y checkout para prospectos de StockArMobile.

Pruebas actuales verifican herramientas, cuotas, aislamiento, permisos y borradores con datos sintéticos. No se validaron proveedores/modelos reales, coste por conversación, calidad comercial ni entrega real de Meta.

## Pagos y contratación

- El repositorio implementa checkout/portal, suscripciones, webhooks y reconciliación de Mercado Pago.
- Existe checkout comercial asistido y proceso de activación; el flujo efectivo debe probarse con sandbox antes de prometer alta automática.
- La integración no quedó validada con una transacción real en esta auditoría.
- No usar los retornos del navegador como evidencia de pago; verificar webhook firmado y estado conciliado.
- No modificar el flujo de pago sin una justificación técnica indispensable y revisión explícita.

## ARCA como oferta comercial

- Entitlement: la función comercial `arca` está incluida desde Negocio; Premium la incluye por su atributo `all`. La migración `20261224_01_arca_business_plan` actualiza el plan Negocio ya existente sin sobrescribir otros atributos.
- El acceso al Centro fiscal, la configuración fiscal y las operaciones ARCA se valida en servidor contra la suscripción comercial vigente. La autorización productiva de Super Admin y las condiciones fiscales por empresa siguen siendo obligatorias.
- Código: Facturas A/B/C en POS y componentes para exportación E/WSFEX separados.
- Verificado en CI: reglas, estados, aislamiento, concurrencia y tickets con CAE condicionado a autorización persistida.
- No validado en vivo: certificados, delegaciones, CAE de homologación/productivo y PDF/ticket con hardware real.
- El manifiesto Render declara `ARCA_PRODUCTION_ENABLED=0`; la variable existe en Render, pero su valor efectivo no fue verificado. No afirmar que ARCA productivo esté habilitado.
- No comercializar “emisión productiva ARCA lista” hasta completar [AUDITORIA_ARCA.md](./AUDITORIA_ARCA.md).

## Elementos que faltan para vender sin intervención manual

1. Confirmar precios/beneficios actuales desde el catálogo real y probar límites por endpoint.
2. Probar contratación, cobro, webhook y activación sin intervención manual en sandbox.
3. Confirmar alta de primer administrador y recuperación de acceso con email.
4. Completar onboarding de empresa, usuarios, sucursal, inventario y configuración fiscal.
5. Cerrar pruebas ARCA de homologación y aclarar responsabilidades de certificados/delegación.
6. Confirmar soporte, backups, recuperación y estados ante pago/CAE pendiente.
7. Publicar manuales validados contra el despliegue.
8. Confirmar precio adicional de licencias por sucursal; el código permite que esté sin configurar y deshabilite la contratación.

## Mensajes comerciales permitidos en este corte

Puede describirse como una plataforma que **incluye código para** gestión comercial, POS, inventario, permisos, módulos SaaS y asistentes IA. No afirmar como hecho probado:

- emisión ARCA productiva lista;
- cobro/activación reales sin intervención;
- disponibilidad 24/7 o SLA;
- calidad/coste de agentes IA en vivo;
- límites/precios productivos actuales;
- restauración de backup de producción;
- compatibilidad de impresión con cualquier dispositivo.

**Recomendación comercial:** no abrir el lanzamiento integral hasta aprobar [CHECKLIST_GO_LIVE.md](./CHECKLIST_GO_LIVE.md).
