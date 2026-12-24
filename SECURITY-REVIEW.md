# Revisión de seguridad y aislamiento - Fase 2

**Rama:** `fix/phase2-security-isolation-20261220`
**Línea base:** `f09b9423092f44a82593e61fc18bf80a38bbb43f`
**Alcance:** aislamiento entre empresas y sucursales, membresías, usuarios, roles, permisos, endpoints, exportaciones e importaciones.

## Hallazgo histórico corregido en reportes

| # | Severidad | Archivo | Líneas | Vulnerabilidad | Confianza |
|---|-----------|---------|--------|---------------|-----------|
| 1 | 🟡 MEDIUM | `reports.py` | Histórico, anterior a `7ad6d7c1` | Fórmulas XLSX/CSV sin neutralizar en exportación de clientes | 10/10 |

### Evidencia

El empleado con permiso `clients` puede guardar el nombre `=1+1`. Una exportación administrativa de `GET /reportes/clientes.xlsx` contiene la celda como fórmula (`data_type=f`) y la exportación CSV conserva el prefijo sin neutralización.

### Impacto

Al abrir la exportación en una hoja de cálculo, el valor controlado por un usuario podría interpretarse como fórmula.

### Corrección mínima recomendada

- Neutralizar valores de texto que comiencen con `=`, `+`, `-`, `@`, tabulación o retorno de carro.
- Exportar esas celdas como texto literal en XLSX.
- Aplicar la misma neutralización en CSV.
- Agregar regresiones que cubran nombres legítimos y prefijos de fórmula.

## Corrección aplicada

- Las exportaciones CSV de `reports.py` prefijan con apóstrofe los valores fórmula-like, incluidos los que siguen a espacios o caracteres de control iniciales.
- Las exportaciones XLSX marcan cada cadena como texto (`data_type="s"`) sin convertir importes, cantidades, fechas ni otros tipos numéricos.
- Se agregó una regresión de extremo a extremo para clientes con valores `=`, `+`, `-`, `@`, espacios, tabulaciones y saltos de línea.

## Auditoría complementaria del 20 de diciembre de 2026

**Código revisado:** `7ad6d7c1ed627b83665b19c5af674b1735f28184`.
La rama local y remota apuntaban a ese SHA; `main` remoto apuntaba a
`f09b9423092f44a82593e61fc18bf80a38bbb43f`. El archivo local `.vscode/`
ya existía sin rastrear y no se modificó.

Se inspeccionaron los tres commits posteriores a la línea base:

- `7efa567ac6cce1f6a42f74768a6f0c65f1ddaf4d`: resolución de sucursal por empresa
  en compras y reportes, filtros de reportes y pruebas de sucursal.
- `4e313fb9dcd71fdcfd911b84a49385c76417fb61`: primera versión de este informe.
- `7ad6d7c1ed627b83665b19c5af674b1735f28184`: protección de exportaciones de
  `reports.py` y prueba de regresión. No corrige exportaciones de otros módulos.

### Matriz priorizada

| ID | Severidad | Estado | Ubicación | Hallazgo | Confianza |
|---|---|---|---|---|---|
| SEC-005 | P1 / 🟠 HIGH | Confirmado en SQLite aislado | `stockarmobile/permissions.py:78`; `whatsapp_agent.py:1456, 1470, 1496`; `services/quote_pickup_service.py:154` | Empleado sin `ai_access` puede registrar retiro parcial de pedido IA de su sucursal; el cambio persiste pese al HTTP 500 | 10/10 |
| SEC-002 | P2 / 🟡 MEDIUM | Confirmado | `services/client_excel_service.py:525, 577`; `clients.py:366` | XLSX de clientes serializa datos como fórmulas | 10/10 |
| SEC-003 | P2 / 🟡 MEDIUM | Confirmado | `sales.py:2013, 2029` | Exportaciones CSV/XLSX de ventas serializan cliente sin protección | 10/10 |
| SEC-004 | P2 / 🟡 MEDIUM | Confirmado | `purchases.py:357, 380, 385` | XLSX de compras serializa nombres y notas como fórmulas | 10/10 |
| POT-003 | P1 potencial | Revisión estática; sin reproducción HTTP | `app.py:3796`; `services/search_service.py:4`; `stockarmobile/permissions.py:42, 146` | Búsqueda global parece devolver datos de módulos y sucursales sin comprobar sus permisos específicos | 9/10 en la lectura del código; impacto sin reproducir |
| POT-001 | P2 potencial | Pendiente de reproducción HTTP | `wholesale_pricing.py:846, 879, 910, 932` | Plantilla y exportación mayorista agregan códigos y nombres a XLSX sin forzar texto | 8/10 en la observación de código; explotación no comprobada |
| POT-004 | P2 potencial | Revisión estática; sin reproducción HTTP | `cash.py:602, 656, 675, 706, 764` | Exportaciones de caja interpolan cadenas controlables en CSV/XLSX sin neutralización visible | 9/10 en la lectura del código; impacto sin reproducir |
| POT-005 | Sin severidad asignada | Revisión estática; política pendiente | `support.py:77, 83` | Mis tickets filtra por identidad global, no por empresa activa | 10/10 en la consulta; impacto y política pendientes |
| POT-006 | Sin severidad asignada | Diseño; política pendiente | `quotes.py:1564, 1571`; `stockarmobile/permissions.py:125` | Retiro de presupuesto exige `quotes_view` sin permiso de escritura específico | 10/10 en la lectura del código; autorización esperada pendiente |
| POT-002 | Sin severidad asignada | Pendiente de prueba en aplicaciones de hoja de cálculo | `reports.py:20` | Controles iniciales no seguidos de un signo de fórmula se mantienen en CSV; falta verificar interpretación y política deseada | 10/10 en la salida de la función; riesgo no demostrado |
| DIS-001 | Diseño | Confirmado, no clasificado como vulnerabilidad | `stockarmobile/decorators.py:14`; `reports.py:49`; `tests/test_multibranch_hardening.py:215` | SuperAdmin es rechazado antes de llegar al selector explícito de empresa de reportes | 10/10 |
| DIS-002 | Diseño | Pendiente de revisión integral | `stockarmobile/permissions.py:42`; `app.py:506` | El mapa central devuelve `None` para endpoints no clasificados; pueden existir controles propios | 10/10 en el comportamiento del mapa; no implica acceso indebido |

### SEC-005 — Retiro parcial de pedido IA sin permiso

- **Control existente:** `POST /pedidos-ia/<quote_id>/retirar-item` exige
  autenticación y `_tenant_attention_actor` comprueba empresa activa, rol y
  sucursal; `_tenant_ai_order_query` limita el pedido a esa empresa y sucursal.
  Esos filtros no verifican `ai_access`. El guard central exige ese permiso para
  el detalle y el retiro completo, pero no clasifica
  `whatsapp_agent.ai_order_mark_item_picked_up`.
- **Evidencia reproducida antes de la instrucción de revisión exclusivamente
  documental:** con SQLite en memoria, empresa activa, sucursal asignada,
  empleado con `permissions_json=[]`, pedido IA convertido y línea de dos
  unidades, el detalle devolvió 403; el POST de retiro parcial de una unidad
  devolvió 500, pero quedó un `QuoteItemPickupEvent` de 1.000 y
  `QuoteDelivery.pickup_status=partial`. CSRF estaba deshabilitado en la
  prueba; en funcionamiento normal el actor necesitaría un token válido.
- **Causa adicional:** `register_item_pickup` confirma la transacción antes de
  que la ruta invoque `record_audit`, que en esa ejecución no estaba definido
  y produjo `NameError`. Por ello el HTTP 500 no revierte el retiro ya
  registrado. No se demostró modificación de pagos, stock ni datos de otra
  empresa; el alcance demostrado es la sucursal accesible del empleado.
- **Impacto y prioridad:** un empleado autenticado sin permiso IA puede alterar
  el registro físico de entrega, generando un estado falso o inconsistente; el
  error puede inducir reintentos. Se clasifica P1 por escritura no autorizada y
  confirmación persistida con respuesta de error, sin atribuir pérdida real.
- **Recomendación:** exigir autorización explícita coherente con la acción de
  retiro y registrar auditoría y evento en la misma transacción; revisar los
  llamadores del servicio antes de alterar su contrato.
- **Regresiones:** empleado sin/con `ai_access`, administrador, otra sucursal y
  otra empresa, token CSRF válido, evento inexistente al denegar, y rollback
  frente a fallos posteriores a la escritura. No se agregó ni cambió código.

### SEC-002 — Exportación XLSX de clientes

- **Reproducción:** en SQLite en memoria se creó una empresa, un administrador y
  un cliente cuyo nombre era `=1+1`. El login devolvió 302 y
  `GET /clientes/export.xlsx` devolvió 200. Al abrir el archivo con OpenPyXL
  usando `data_only=False`, la celda B2 contenía `=1+1` con `data_type=f`.
- **Precondición y afectados:** una persona con capacidad de introducir datos
  de cliente y una persona autorizada que exporte y abra el archivo del mismo
  comercio. La prueba insertó el dato directamente en la base de prueba; no
  reprodujo en esta pasada toda la creación por HTTP.
- **Impacto:** una aplicación de planillas puede interpretar el contenido como
  fórmula; sus efectos dependen de la fórmula y de la aplicación/configuración.
  No se demostró acceso entre empresas.
- **Corrección recomendada:** serializar todos los campos textuales controlables
  como texto literal, preservando números, fechas y estructura del workbook.
  Revisar campos adicionales como domicilio, notas y observaciones.
- **Regresión necesaria:** exportar campos con `=`, `+`, `-`, `@`, blancos y
  controles iniciales; reabrir XLSX con `data_only=False`, comprobar tipo de
  celda y valores numéricos/fechas legítimos.

### SEC-003 — Exportaciones de ventas

- **Reproducción:** en SQLite en memoria se insertó una venta confirmada de la
  empresa de prueba con `customer='=1+1'`. Tras login como administrador,
  `GET /ventas/exportar-ventas/excel` devolvió 200 y B2 se leyó como
  `data_type=f`; `GET /ventas/exportar-ventas/csv` devolvió 200 y contenía
  `,=1+1,` sin neutralizar. El dato de prueba se insertó en base, no se creó
  mediante una venta real ni se ejecutó checkout.
- **Afectados e impacto:** usuarios autorizados a exportar ventas del comercio
  y abrirlas en una planilla; posible interpretación de texto controlado como
  fórmula, sin demostración de impacto cross-tenant.
- **Corrección recomendada:** proteger los campos textuales en ambos
  serializadores sin alterar los importes ni las fechas.
- **Regresión necesaria:** comprobar las dos rutas, signos y controles
  iniciales, comillas y separadores CSV, datos legítimos y aislamiento por
  empresa/sucursal.

### SEC-004 — Exportación XLSX de compras por proveedor

- **Reproducción:** en SQLite en memoria se crearon empresa, administrador,
  proveedor, producto con nombre `=1+1` y compra con ese producto.
  `GET /compras/proveedores/<id>/compras/export.xlsx` devolvió 200; la celda
  D2 contenía `=1+1` con `data_type=f`. Los registros se sembraron en la base
  de prueba, sin ejecutar una compra real.
- **Afectados e impacto:** administrador que abre el archivo de su comercio
  cuando proveedor, producto o nota contienen texto controlado. La prueba
  demuestra serialización como fórmula, no ejecución en Excel ni acceso a
  otro comercio.
- **Corrección recomendada:** forzar texto literal para proveedor, producto,
  estado y observaciones; conservar cantidades y formatos numéricos.
- **Regresión necesaria:** cubrir compra con y sin ítems, distintos campos y
  prefijos, dos empresas y dos sucursales, y reabrir el XLSX sin `data_only`.

### Riesgos potenciales y observaciones de diseño

- **POT-001:** ambas rutas mayoristas añaden `product.barcode` y `product.name`
  directamente con `sheet.append`. Falta reproducir las dos rutas con plan,
  permisos y datos de prueba; no se afirma explotación confirmada.
- **POT-002:** `_csv_spreadsheet_value("\\ttexto")` devuelve la cadena sin
  modificar, igual que con `\\rtexto` y `\\ntexto`; `\\t=1+1` sí recibe el
  apóstrofe. La prueba previa cubría controles seguidos de `=`, no controles
  seguidos de texto ordinario. La función importa al inicializar primero `app`:
  importarla directamente antes de `app` produjo un error circular durante
  esta investigación. Falta validar el riesgo real en las aplicaciones
  soportadas y acordar cómo preservar texto legítimo.
- **POT-003, búsqueda global:** `/api/search` usa `login_required` y no está
  clasificado en el mapa central. `global_search` filtra por empresa pero devuelve
  nombres de clientes, WhatsApp/email, productos, proveedor, compras, cajas y
  cliente de una venta buscada por ID sin comprobar permisos de módulo; las
  consultas de ventas, compras y cajas tampoco aplican el filtro de sucursal
  o vendedor utilizado en sus módulos. Un empleado autenticado podría recibir
  información de módulos no habilitados o de otra sucursal de su empresa.
  **No se ha reproducido por HTTP**, y no se afirma acceso a otra empresa.
  Recomendada prueba con empleado sin permisos, con permisos y con dos
  sucursales, además de pruebas negativas entre empresas; la corrección debe
  aplicar al resultado los mismos permisos y alcances de cada módulo.
- **POT-004, caja:** las exportaciones CSV y XLSX de caja exigen administrador
  y filtran sesiones por empresa/sucursal, pero escriben nombres de sucursal,
  caja y usuario, además de notas CSV, sin protección de fórmula visible.
  Confirmar con datos sintéticos y lectores de los dos formatos antes de
  calificarlo como vulnerabilidad; mantener las columnas numéricas.
- **POT-005, soporte:** `my_tickets` exige empresa activa, pero obtiene todos
  los tickets del ID de usuario. Para identidades con membresías en más de una
  empresa, evaluar si un ticket creado en una empresa anterior debe seguir
  visible después de cambiar o revocar esa membresía. Probar ambas políticas y
  no considerar la consulta una filtración confirmada sin decisión funcional.
- **POT-006, presupuesto:** la ruta de retiro exige `tenant_required`,
  consulta por empresa y sucursal, y comprueba propiedad o permiso para ver
  presupuestos de otros vendedores. La autorización del endpoint cae en
  `quotes_view`, y el guard interno para ese permiso no hace nada. Confirmar
  si una persona autorizada solo a ver puede registrar un retiro; en caso
  contrario exigir una autorización explícita de escritura y probarla.
- **DIS-001:** se verificó con una cuenta SuperAdmin de prueba que
  `GET /reportes/ventas.csv?company_id=<id>` devuelve 302 hacia
  `/superadmin/`. Por tanto, el test de helper con SuperAdmin no demuestra
  funcionamiento del endpoint. Confirmar requerimiento antes de cambiarlo.
  Además, la rama de productos/stock de `_rows_for` usa
  `get_active_branch_id()` y no el selector explícito; cualquier habilitación
  futura de esos reportes para SuperAdmin debe probar empresa y sucursal.
- **DIS-002:** en contexto de prueba la aplicación registró 514 reglas,
  509 rutas únicas y 507 endpoints; 322 pares regla/método devolvieron `None`
  desde el mapa central. El conteo incluye endpoints públicos y administrativos
  con controles propios y no es una lista de vulnerabilidades. Una revisión
  completa debe clasificar cada par y verificar decoradores y guards reales.
- **Falso positivo evitado:** la selección de empresa arbitraria por
  SuperAdmin en el helper de reportes no demuestra acceso cross-tenant de un
  usuario normal: el decorador rechaza a SuperAdmin y el helper usa la empresa
  activa para otros roles.
- **Límite del helper de sucursal:** `get_active_branch_id_for_company` acepta
  empresa explícita; sus llamadores deben autorizarla. La firma por sí sola no
  demuestra un endpoint explotable.

### Cobertura y pruebas de esta pasada

- SQLite `:memory:`, sin credenciales reales y sin migraciones.
- `PYTHONDONTWRITEBYTECODE=1 DATABASE_URL='sqlite:///:memory:' FLASK_ENV=testing TESTING=1 SECRET_KEY=audit-test-only PYTHONPATH=. .venv/bin/python -m pytest -p no:cacheprovider -q tests/test_company_memberships.py tests/test_multibranch_hardening.py tests/test_ai_agent_scope_filter.py tests/test_ai_agent_scope_guardrails.py tests/test_smoke.py::test_suppliers_module_isolated_by_company tests/test_smoke.py::test_suppliers_module_blocks_cross_tenant_url_access tests/test_smoke.py::test_purchases_fail_closed_when_admin_has_no_company_context`:
  **49 passed**, código 0.
- Con el mismo entorno y `pytest -p no:cacheprovider -q` se ejecutaron
  `tests/test_ai_agent.py::test_buscar_producto_aisla_company`,
  `::test_consultar_stock_aisla_company`, `::test_buscar_cliente_aisla_company`,
  `::test_tool_rechaza_company_id_inconsistente`,
  `::test_orchestrator_rechaza_conversation_de_otra_company`,
  `::test_orchestrator_rechaza_company_id_del_modelo`,
  `::test_conversation_history_isolated_by_company` y
  `tests/test_security_regressions.py::test_report_client_exports_keep_formula_like_user_values_literal`:
  **8 passed**, código 0. Cada selector abreviado `::` pertenece a
  `tests/test_ai_agent.py`.
- Con el mismo entorno se ejecutaron `tests/test_security_regressions.py` y
  los casos de sucursales `test_branch_stock_is_independent_and_keeps_company_total`,
  `test_branch_stock_rejects_branch_from_another_company`,
  `test_employees_only_see_assigned_active_branches`,
  `test_ai_stock_tools_only_reveal_the_employee_active_branch` y
  `test_ai_sales_metrics_only_aggregate_employee_active_branch`; los casos CRM
  `test_crm_commercial_links_require_same_tenant_and_client`,
  `test_tenant_client_profile_can_generate_consent_link_only_for_own_company` y
  `test_crm_activity_edit_does_not_expose_another_tenant_activity`; y los casos
  de imágenes `test_product_image_service_rejects_fake_image_with_allowed_extension`
  y `test_product_image_service_rejects_images_over_5mb`. Resultado:
  **52 passed, 1 warning**, código 0. Los selectores pertenecen respectivamente a
  `tests/test_multibranch.py`, `tests/test_tenant_crm.py` y
  `tests/test_product_images.py`.
- Las reproducciones HTTP de SEC-002 a SEC-004 usaron cuentas y datos ficticios
  en memoria; se inspeccionaron los bytes devueltos con OpenPyXL/CSV. No se
  añadieron tests persistentes ni se abrieron archivos en Excel o LibreOffice.
- Con CSRF habilitado, un POST autenticado de prueba a `/compras/proveedores`
  sin token devolvió 400. Es un caso representativo, no verificación de todas
  las excepciones CSRF ni de todas las rutas.
- La revisión especializada no informó vulnerabilidades adicionales en los
  cambios que revisó. La revisión manual posterior identificó SEC-002 a
  SEC-004 fuera de la protección de `reports.py`.

**Cobertura incompleta:** no se revisaron exhaustivamente las 514 reglas,
todos los métodos, archivos/adjuntos, importadores, flujos administrativos,
consultas anidadas ni herramientas de IA. Tampoco se realizaron pruebas de
navegador, de proveedores o de PostgreSQL. Las pruebas exitosas no certifican
ausencia de IDOR, filtración cross-tenant ni fallas de permisos. La suite general
de `1573 passed, 4 skipped` se ejecutó en la pasada anterior, no en esta.

## Inventario preventivo adicional: revisión documental

La enumeración previa del contexto de prueba registró **514 reglas y 563 pares
regla/método**, excluyendo `HEAD` y `OPTIONS`. El recuento estático siguiente
cuenta decoradores de ruta presentes en cada archivo; no prueba que cada guard,
consulta, recurso anidado o camino condicional sea correcto. Los decoradores
pueden coexistir con guards de blueprint, hooks globales y rutas públicas.
Los métodos indicados son los declarados; rutas con varios métodos cuentan en
cada columna. **Ningún módulo se declara auditado exhaustivamente.**

| Módulo / archivo | Rutas estáticas; métodos | Controles observados y estado |
|---|---|---|
| Membresías / `stockarmobile/company_memberships.py`, `app.py` | Transversal | Selección de membresía activa y empresa activa; revocación y fallback legado. Pruebas existentes pasadas en la revisión anterior; pendientes todas las transiciones y concurrencia. |
| Permisos / `stockarmobile/permissions.py`, `app.py` | Transversal | Hook global para empleados; endpoints sin clasificación requieren guard propio. Pendiente clasificar uno por uno los 563 pares. |
| Ventas / `sales.py` | 28; GET 20, POST 11 | `tenant_required`, mapa `sales` y `_sale_accessible_query` con empresa, sucursal y vendedor; impresión administrativa histórica usa alcance distinto. Pendientes rutas y relaciones no inspeccionadas; SEC-003. Flujos de Mercado Pago no fueron modificados. |
| Compras / `purchases.py` | 10; GET 7, POST 6 | `login_required`, guard admin y empresa explícita; consultas revisadas aplican sucursal. Pendiente auditar todos los importadores, relaciones e IDs; SEC-004. |
| Inventario / `products.py` | 15; GET 12, POST 6 | `tenant_required`, mapa `inventory`, consultas de empresa y helper de stock por sucursal. Imagen pública es un caso separado que requiere política de publicación; pendientes todos los usos, importaciones y descargas. |
| Clientes / `clients.py` | 18; GET 10, POST 10 | `tenant_required`, mapa `clients` y consultas de empresa; exportador independiente afectado por SEC-002. Pendientes todas las relaciones e importaciones. |
| Caja / `cash.py` | 5; GET 5, POST 1 | `tenant_required`, mapa `cash`; consultas base aplican empresa, sucursal y, para empleados, usuario. Exportaciones requieren admin; POT-004. Pendiente verificar acciones de `index` y todas las relaciones. |
| Tesorería / `cash_treasury.py` | 10; GET 1, POST 9 | `tenant_required` y restricción admin; pendientes todos los IDs de cuentas, transferencias y movimientos y su aislamiento. |
| Reportes / `reports.py` | 7; GET 7 | `tenant_required`, mapa `reports`, empresa activa y filtros de sucursal para modelos aplicables. Protección parcial de CSV/XLSX; DIS-001 y POT-002. Pendiente comprobar todas las relaciones. |
| Presupuestos / `quotes.py` | 20; GET 12, POST 11 | Mapa `quotes`, `_quote_lookup` por empresa/sucursal y control de vendedor; rutas públicas tienen tratamiento diferente. POT-006; pendientes todos los enlaces y operaciones. |
| Sucursales / `branches.py` | 7; GET 1, POST 6 | Selección limitada por empresa y asignación del empleado; administración mediante `company_admin_required`, feature y PIN en operaciones revisadas. Pendientes los métodos no trazados y cambios concurrentes. |
| CRM / `crm.py` | 15; GET 11, POST 10 | Mapa `crm` y controles de tenant/plan en rutas revisadas; consentimiento público es excepción. Pendientes todas las operaciones y referencias anidadas. |
| Pedidos y atención IA / `whatsapp_agent.py` | 10; GET 4, POST 7 | Guards por rol, empresa y sucursal según ruta; el mapa no cubre retiro parcial: SEC-005. Webhook público es una excepción; pendiente revisión completa de handlers sin operaciones externas. |
| Administración IA / `services/ai_agent/admin.py` | 6; GET 3, POST 3 | `company_admin_required` y guard de PIN de blueprint. Pendiente cada mutación/configuración y sus referencias. |
| Agentes / `ai_agents.py`, `services/ai_agent/` | 20 rutas estáticas en `ai_agents.py`; GET 9, POST 13 | Mapa `ai_access` y filtros contextuales en pruebas seleccionadas; rutas públicas y servicios internos necesitan guards propios. Pendiente cada herramienta y llamada interna. |
| Mayoristas / `wholesale_pricing.py` | 14; GET 5, POST 9 | `tenant_required`, controles de plan/admin en rutas revisadas y filtros por empresa. POT-001; pendientes todas las filas importadas/exportadas y permisos. |
| Soporte / `support.py` | 6; GET 4, POST 3 | Acceso personal por usuario y administración mediante `superadmin_required`; POT-005. Pendientes todos los estados y transiciones. |
| Búsqueda / `services/search_service.py`, `app.py` | GET `/api/search` | `login_required` y filtro de empresa por modelo; POT-003 por ausencia visible de filtro de permiso/sucursal. |
| Archivos / `services/invoice_upload_service.py`, `services/product_image_service.py` | Servicios y rutas consumidoras | Factura: extensión, tamaño, contenido, ruta por empresa y comprobación al resolver; imagen: nombre validado y URL pública. Pendiente revisar todos los llamadores, propietarios, descargas y política pública. |
| SuperAdmin / `saas.py`, `referrals.py`, `support.py` | 103 reglas `saas` y 26 `referrals` en inventario de prueba | Existen guards `superadmin_required` en operaciones inspeccionadas; no se ha verificado cada acción, step-up ni ID anidado. Pendiente revisión completa. |
| Sesión / CSRF / `stockarmobile/config.py`, `stockarmobile/extensions.py` | Transversal | Cookies `HttpOnly`, `SameSite=Lax` y `Secure` en producción; `CSRFProtect` inicializado. Un caso sin token devolvió 400 en prueba previa; excepciones y revocación no están completamente auditadas. |
| Facturación/ARCA, integraciones y operación | Resto de reglas | No se modificaron ni se ejecutaron operaciones reales. Faltan clasificación y revisión independiente; configuración efectiva de producción no verificada. |

En la última ampliación se inspeccionó código fuente y se generaron recuentos
estáticos, **sin nuevas pruebas ni cambios de datos o configuraciones**. La
reproducción de SEC-005 ocurrió en SQLite desechable antes de esa restricción.
La cobertura por endpoint/método, las comprobaciones cross-tenant y las pruebas
negativas indicadas siguen pendientes: este documento no certifica cobertura
completa ni ausencia de vulnerabilidades.

## Exclusiones

Esta revisión no modificó Mercado Pago, checkout, QR, webhooks, firmas, suscripciones, renovaciones, cancelaciones, conciliaciones, configuración de ARCA productivo, secretos ni variables de Render.

## Continuación offline del 21 de diciembre de 2026

Los apartados previos son históricos; su estado no debe interpretarse como una certificación actual.

| Observación | Estado | Ubicación y resultado comprobado |
|---|---|---|
| Recuperación de borradores tras cambio de identidad | CORREGIDA PARCIALMENTE | `static/assets/js/offline-drafts.js`: se exige verificación de usuario, empresa y sucursal en servidor y se invalida el contexto entre pestañas; Chromium probó cambio de sucursal y desconexión. Sin conexión no se restauran borradores. |
| Colisión entre borradores activos de pestañas | CORREGIDA Y VERIFICADA | `static/assets/js/offline-drafts.js`: los IDs actuales no se migran como históricos; Chromium verificó dos borradores independientes. |
| Consentimiento de borradores | CORREGIDA Y VERIFICADA | `static/assets/js/offline-drafts.js`: se cancela el guardado aún programado al retirar consentimiento y se ignoran eventos del panel. Chromium verificó conservación del registro anterior. |
| Búsqueda en clientes antiguos | CORREGIDA PARCIALMENTE | `app.py`, `templates/base_master.html`, `static/service-worker.js`: búsqueda nueva y respuesta tardía protegidas en pruebas Chromium. Una respuesta ya entregada a una página antigua no se puede retirar retroactivamente. |
| Cola histórica sin origen verificable | PENDIENTE POR RIESGO TÉCNICO | `static/service-worker.js`, `offline-manager-core.js`: queda conservada, no se reenvía ni expone su contenido; falta procedimiento de atribución y auditoría verificable. |
| Idempotencia fuera de alta de clientes | PENDIENTE POR RIESGO TÉCNICO | `static/service-worker.js`, `clients.py`: no se habilita reenvío automático de productos, importaciones, ediciones ni eliminaciones sin garantía; altas de clientes probadas en PostgreSQL desechable. |
| Privacidad local de borradores | PENDIENTE POR RIESGO TÉCNICO | `static/assets/js/offline-drafts.js`: datos y archivos se guardan sin cifrar con consentimiento; el filtro de nombres no detecta secretos arbitrarios. No usar equipos compartidos ni guardar información sensible. |
| Compatibilidad móvil y cuota real | PENDIENTE POR LIMITACIÓN DEL ENTORNO | Chromium probó aborto de transacción. En emulación Pixel 7, la prueba de interfaz no terminó porque intentó pulsar la barra lateral fuera del viewport sin abrirla; no se certifica como aprobada ni como defecto de producto. No se probaron dispositivos físicos ni cuota realmente agotada. |

PostgreSQL 16 desechable: 9 pruebas de alta offline y 4 de concurrencia/carga adicionales aprobadas. La migración offline se probó directamente en un esquema temporal; no se aplicó la cadena ni ninguna migración fiscal. Detalles, límites y procedimiento de recuperación en `AUDITORIA_INTEGRAL_FINAL_STOCKARMOBILE.md`. No se modificaron controladores, modelos, servicios ni reglas de Mercado Pago, compras, pagos a proveedores, ARCA o backups en esta continuación; la caché y el Service Worker compartidos sí cambiaron, por lo que su regresión indirecta no puede descartarse universalmente.

Suite final `pytest -q -ra`: **1671 aprobadas, 5 omitidas, 502 advertencias**. Las cinco omisiones requerían PostgreSQL y aprobaron por separado en la instancia desechable. Se registran `DeprecationWarning`, `LegacyAPIWarning` y `SAWarning`; la prueba de interfaz en emulación móvil no terminó. La primera suite de esta continuación tuvo un fallo de cambio de sucursal; se corrigió y la suite se repitió. No se considera el sistema listo para producción por estos resultados.

## Cierre acotado posterior: privacidad offline

Este apartado actualiza la situación anterior:

| Observación | Estado | Evidencia y límites |
|---|---|---|
| Nuevos borradores sin cifrado | BLOQUEADA DE FORMA SEGURA en páginas actualizadas; CORREGIDA PARCIALMENTE en instalaciones existentes | `static/assets/js/offline-drafts.js` ya no guarda nuevos borradores de los formularios compatibles, incluidos datos personales, secretos o archivos. Chromium verificó ausencia de nuevos registros en dos pestañas y exclusión de un archivo nuevo. Esto también desactiva los borradores no sensibles. Las páginas antiguas abiertas pueden seguir ejecutando la versión anterior hasta una actualización voluntaria. |
| Borradores históricos | CORREGIDA PARCIALMENTE | Se conservan sin copiar ni borrar automáticamente; requieren verificación online de identidad y consentimiento para consultarlos. Chromium comprobó recuperación de datos históricos, bytes y metadatos de archivo, restauración parcial y rechazo tras cambio de sucursal o pérdida de conexión. Contraseñas y códigos de un solo uso no se restauran. Los registros antiguos permanecen sin cifrar. |
| Operaciones sin usuario, empresa o sucursal verificables | BLOQUEADA DE FORMA SEGURA; recuperación PENDIENTE POR RIESGO TÉCNICO | `static/service-worker.js` conserva los registros pero no publica ni descarga sus cuerpos ni los reenvía; solo informa un contador genérico. Chromium comprobó rechazo y preservación de bytes para una entrada sin sucursal. No existe todavía recuperación administrativa con autorización y auditoría verificables. |
| Destinos sin idempotencia demostrada | BLOQUEADA DE FORMA SEGURA para reenvío automático | Productos, importaciones, ediciones, eliminaciones y procesos protegidos no se reenvían automáticamente. El primer intento puede haber llegado al servidor: se necesita conexión y revisión. El alta de clientes conserva su verificación y reintento idempotente previamente implementados. |
| Mensajes y actualización | CORREGIDA PARCIALMENTE | Los mensajes distinguen operación pendiente, revisión y estado desconocido; no prometen sincronización automática. La caché `stockarmobile-pwa-v25-20261222-draft-privacy-1` no elimina colas ni fuerza recargas. Una página antigua puede mantener resultados ya entregados o seguir usando código previo. |
| Almacenamiento local y dispositivos | PENDIENTE POR RIESGO TÉCNICO Y POR LIMITACIÓN DEL ENTORNO | La cola y los borradores históricos no están cifrados frente a acceso al perfil del navegador. `beforeunload` es solo un aviso y puede no aparecer. No se probó cuota realmente agotada ni dispositivos físicos; la emulación Pixel 7 anterior no terminó. |

Pruebas dirigidas: 89 aprobadas, 1 omitida por requerir PostgreSQL y 10 advertencias WTForms; tras el último ajuste, 2 aprobadas y 10 advertencias. El test independiente de cola con Chromium real también aprobó. PostgreSQL 16 desechable conserva únicamente los resultados anteriores: 9 + 4 aprobadas; no se ejecutaron nuevas pruebas de PostgreSQL ni migraciones reales. La lista de archivos, recuperación y riesgos independientes figuran en `AUDITORIA_INTEGRAL_FINAL_STOCKARMOBILE.md`.

Suite general después de la última modificación de código: **1671 aprobadas, 5 omitidas y 502 advertencias**, 831 segundos (`pytest -q -ra`). Las cinco omisiones requieren PostgreSQL: una prueba de alta concurrente, tres de concurrencia transaccional y una de capacidad. Las advertencias incluyen `DeprecationWarning`, `LegacyAPIWarning` y tres fuentes de `SAWarning` —dos coerciones de subconsultas y una sustitución de identidad durante un test de backups— que no se corrigieron ni declararon inocuas. Una ejecución anterior se interrumpió para ajustar un mensaje y no se presenta como aprobada. `node --check` y `git diff --check` aprobaron.

No se modificaron controladores, modelos, servicios o migraciones protegidos. No se hicieron commit, push, merge, PR ni despliegue. Los recursos PWA compartidos sí cambiaron; la ausencia de regresiones indirectas universales no está demostrada. No se aprueba producción.

## Validación final de preproducción — 2026-12-21 UTC

**NO-GO.** Esta continuación valida el estado local sin corregir código ni reescribir los resultados anteriores.

| # | Severity | File | Lines | Vulnerability | Confidence |
|---|----------|------|-------|---------------|------------|
| 1 | 🟠 HIGH | `static/service-worker.js` | 935-960 | Un fallo de metadatos después de un HTTP exitoso puede presentar una compra o solicitud QR como incierta o fallida. | 10/10 en fixture Node |
| 2 | 🟡 MEDIUM | `static/service-worker.js` | 266-280 | El progreso de una sucursal se muestra en otra del mismo usuario y empresa durante un cambio de contexto. | 10/10 en Chromium con fixture |
| 3 | 🟡 MEDIUM | `services/client_excel_service.py` | 541-577 | La exportación independiente de clientes genera una celda de fórmula con texto sintético. | 10/10 |

La primera reproducción devolvió HTTP 202 para una compra sintética con identidad y HTTP 409 para una solicitud QR sintética sin esas cabeceras, después de que el `fetch` simulado devolviera 200 y fallara `updateMeta`. No se hizo una compra, pago ni commit real. El patrón de captura también existe en `origin/main`; el worker actual bloquea el reenvío automático. La segunda reproducción usó dos pestañas Chromium, identidad simulada y una entrada IndexedDB preparada en estado pendiente: la sucursal B recibió `syncing` y `post_clientes` de A. No se demostró exposición del cuerpo ni filtración entre empresas. Para ambos se proponen cambios mínimos y pruebas aisladas en el informe integral; no se modificaron en esta validación.

| Área | Resultado | Evidencia y límite | ¿Bloquea producción? |
|---|---|---|---|
| Seguridad multiempresa | APROBADA CON LIMITACIONES | Pruebas dirigidas de membresías y aislamiento, sin certificación exhaustiva. | Sí, junto con los demás pendientes esenciales. |
| Permisos y sucursales | RECHAZADA POR RIESGO | Progreso entre sucursales reproducido en Chromium. | Sí |
| PWA y Service Worker | RECHAZADA POR RIESGO | Fallo de metadatos y respuesta protegida; páginas antiguas y formularios conservan limitaciones. | Sí |
| Cola offline | RECHAZADA POR RIESGO | Se bloquean reenvíos inseguros, pero el estado entre sucursales no está aislado. | Sí |
| PostgreSQL | APROBADA CON LIMITACIONES | 8 pruebas de idempotencia, 4 de concurrencia/carga y 1 de migración aislada aprobadas; no equivale al esquema migrado completo. | Sí, hasta validar migraciones. |
| Migraciones | BLOQUEADA POR DEPENDENCIA | 109 revisiones, una cabeza; la revisión offline depende de `20261215_04_fiscal_preflight`, protegida y no ejecutada. | Sí |
| Android físico | PENDIENTE EXTERNO | ADB y dispositivo no disponibles; lista manual en informe integral. | Sí |
| Mercado Pago | RECHAZADA POR RIESGO; solo no regresión | No se modificó su controlador aquí; el worker compartido afecta la respuesta QR simulada. | Sí |
| ARCA | BLOQUEADA POR DEPENDENCIA; solo no regresión | Sin cambio ni ejecución fiscal; cadena fiscal y entorno autorizado pendientes. | Sí |
| Backups | RECHAZADA POR RIESGO; solo no regresión | SEC-002/005 de `AUDITORIA_INTEGRAL_FINAL_STOCKARMOBILE.md` sin resolver ni repetir; no se modificó el servicio aquí. | Sí |
| Compras y proveedores | RECHAZADA POR RIESGO; solo no regresión | Cambio preexistente en `purchases.py` desde `origin/main`, SEC-004 previo y efecto simulado del worker. | Sí |

El HEAD local es `2cf6c28d3e1a53055958895fa03fb38319001d03`, cuatro commits sobre el upstream de la rama. El commit previo `7efa567a` modificó `purchases.py` y el helper de sucursal respecto de `origin/main`; no se revirtió ni se presume accidental. No hay cambios nuevos en áreas protegidas durante esta validación, pero el Service Worker compartido tiene efectos indirectos y no puede afirmarse ausencia universal de regresiones.

Un ensayo exclusivamente en SQLite en memoria confirmó que el alta de cliente con cabeceras idempotentes falla antes de crear el registro si falta `offline_client_creations`. La interfaz actual envía esas cabeceras también en línea. Esto demuestra una dependencia de despliegue; no demuestra que la tabla falte en producción, cuyo estado no se consultó.

Las pruebas nuevas incluyen 42 dirigidas aprobadas, Chromium real para cola, 13 pruebas PostgreSQL aisladas aprobadas y dos ensayos directos de migraciones no fiscales dentro de una transacción revertida. Ninguna aplica ni valida la cadena fiscal. Detalles, límites, lista Android y registros reproducibles figuran en `AUDITORIA_INTEGRAL_FINAL_STOCKARMOBILE.md`. No se realizó commit, push, merge, PR, despliegue ni migración real.

La nueva suite general `pytest -q -ra` terminó con **1671 aprobadas, 5 omitidas y 502 advertencias** en 982,49 segundos. Las cinco omisiones requerían PostgreSQL y se ejecutaron aparte en la base descartable. Entre las advertencias hay `DeprecationWarning`, `LegacyAPIWarning` y tres fuentes `SAWarning`, incluida una sustitución de identidad durante un test de backups; no se declaran inocuas.

## Correcciones autorizadas — 2026-12-22 UTC

| Hallazgo | Estado | Evidencia y límite |
|---|---|---|
| Respuesta de compra/QR | CORREGIDA PARCIALMENTE | Se conserva el HTTP recibido ante fallo de metadatos. En un fixture Chromium con respuesta perdida, el servidor recibió cuatro POST de compra idénticos antes de la cuarentena; la prueba de entrega única falla. No hay idempotencia ni verificación genérica del resultado de compras/QR. |
| Backups | CORREGIDA PARCIALMENTE | Publicación sin sobrescritura y retención diferida al commit; colisión, rollback y concurrencia PostgreSQL probados. Pueden quedar archivos huérfanos y no se modificó el camino de importación. |
| Compra y pagos | CORREGIDA PARCIALMENTE | Validación de pagos y bloqueo compartido en las rutas probadas; dos órdenes de concurrencia PostgreSQL aprobados. No cubre escrituras que eviten esas rutas. |
| Progreso entre sucursales | CORREGIDA Y VERIFICADA | Aislamiento por usuario, empresa y sucursal reproducido en dos pestañas Chromium. |
| XLSX de clientes | CORREGIDA Y VERIFICADA | Celdas textuales literales y valores numéricos preservados; 17 pruebas aprobadas. Los saltos CR/CRLF siguen sujetos a normalización XML existente. |

Los detalles y resultados están en `AUDITORIA_INTEGRAL_FINAL_STOCKARMOBILE.md`. Se mantiene **NO-GO**: el inicio configurado ejecuta migraciones, incluida potencialmente la cadena fiscal no validada; faltan controles de CI sobre estos cambios, copia externa válida y verificación de plataforma. No se ejecutó ningún despliegue ni migración fiscal.

Suite final `pytest -q -ra`: **1698 aprobadas, 8 omitidas, 513 advertencias**; seis omisiones PostgreSQL se ejecutaron aparte en esta continuación y las otras dos solo tienen evidencia de la validación anterior. La prueba Chromium independiente de entrega única sigue fallida: el servidor fixture recibió cuatro solicitudes sintéticas iguales ante pérdida de respuesta. Una prueba sin Service Worker también observó entregas repetidas. La suite aprobada no elimina ese bloqueo.

Commit parcial local `938d862c`: backups, edición de compras y XLSX de clientes con sus pruebas. Los cambios offline y los informes permanecen locales; no se hizo push, integración ni despliegue.

## Continuación de idempotencia — 2026-12-22 UTC

| Área | Estado | Evidencia |
|---|---|---|
| Creación manual de compras | CORREGIDA PARCIALMENTE | Registro de clave global, identidad, sucursal y huella en la misma transacción que compra y stock; replay y conflictos probados en PostgreSQL. La protección no cubre importaciones ni otras rutas. |
| Pérdida de respuesta | CORREGIDA PARCIALMENTE | Chromium con worker actual y v20, cuatro entregas inyectadas por proxy a PostgreSQL y formulario preservado; una única compra. Si la compra original falta o cambia su identidad se rechaza la confirmación; esto no garantiza coherencia tras una restauración parcial. No se demuestra entrega única de red. |
| Prueba histórica de entrega única | PENDIENTE POR RIESGO TÉCNICO | `tests/offline_worker_browser.cjs` conserva su aserción y volvió a fallar: cuatro POST frente a uno esperado. |
| QR | PENDIENTE POR RIESGO TÉCNICO | La API real es `/checkout/preferences`, cuya documentación consultada no demuestra idempotencia para esa cabecera; persisten ventanas de resultado externo incierto y asociación de venta/pago. No se cambió el flujo ni se asumió que un timeout sea rechazo. |
| Migración y despliegue | BLOQUEADA POR DEPENDENCIA | La nueva migración se probó solo en esquema temporal PostgreSQL; la cadena pasa por `20261215_04_fiscal_preflight`, que no se ejecutó. No se conocen estado fiscal real, CI, copia externa ni rollback operativo. |

Pruebas dirigidas finales: **29 aprobadas y 15 advertencias** en PostgreSQL 16.16 descartable. Suite final ejecutada y completada: **1709 aprobadas, 11 omitidas y 513 advertencias** en 870,55 segundos. Las omisiones corresponden a PostgreSQL real; se ejecutaron aparte los casos dirigidos disponibles. Chromium real aprobó la creación de compras con dos versiones de worker, duplicados inyectados y conservación de formulario. Android físico no está disponible y permanece pendiente externo. La restauración no incorpora el ledger nuevo y requiere validación integral antes de producción. No hubo commit nuevo, push, despliegue, cobros ni migraciones reales. **NO-GO.**

## QR y restauración — continuación del 2026-12-23 UTC

| Riesgo | Estado | Evidencia |
|---|---|---|
| POST QR repetido con la misma clave y base intacta | CORREGIDO PARCIALMENTE | Ledger único y pago confirmados antes de llamar al proveedor; identidad, sucursal, huella y snapshot asociados. PostgreSQL y Chromium, con respuestas perdidas, cuatro reintentos, dos pestañas y workers actual/v20, produjeron una operación local y una llamada externa simulada. |
| Resultado externo incierto | APROBADO CON LIMITACIONES | Se bloquean reintentos y se consulta la búsqueda oficial; solo se acepta una preferencia cuyo detalle coincide. Una búsqueda vacía, múltiples coincidencias o discrepancias no autorizan crear otra. Respuestas reales, cambio de cuenta y cobertura de búsqueda de 90 días siguen siendo limitaciones. |
| Restauración de base anterior al ledger | RIESGO ALTO SIN RESOLVER | La ausencia simultánea del ledger y del pago no demuestra ausencia de preferencia externa. El endpoint de creación aún puede tratar la misma clave como nueva y repetir el POST externo tras una restauración; no existe barrera posrestauración ni ledger externo a la base restaurable. También falta validar archivos, registros huérfanos y conciliación comercial si se pierde el ledger de compras. **Bloquea producción.** |
| Migraciones | BLOQUEADAS | 111 revisiones, cabeza `20261220_03_pos_qr_creation`. Las migraciones de compras y QR se probaron aisladamente en PostgreSQL; la cadena depende de `20261215_04_fiscal_preflight`, protegida y no ejecutada. Estado de destino desconocido. |
| Orders API | NO MIGRADA | La [documentación oficial](https://www.mercadopago.com.ar/developers/en/docs/qr-code/payment-processing) documenta órdenes QR y `X-Idempotency-Key`; no se verificó equivalencia de flujo comercial, POS, credenciales, webhooks ni conciliación con Checkout Pro. |
| Entregas de red | PENDIENTE | `tests/offline_worker_browser.cjs` sigue fallando: cuatro entregas observadas donde esperaba una. La deduplicación del destino QR no demuestra una sola entrega de red ni resuelve la pérdida del ledger. |

La primera suite nueva tuvo **1694 aprobadas, 10 fallidas, 16 omitidas y 500 advertencias**; sus diez fallos se corrigieron en pruebas dirigidas. La repetición de la suite se registra aparte al completar. Los datos y pruebas anteriores no se presentan como ejecuciones nuevas. No se tocaron archivos fiscales, backup ni Render; Mercado Pago se modificó únicamente en el flujo QR autorizado. Sin commit, push, integración, despliegue ni migraciones reales. **NO-GO.**

La ejecución dirigida en PostgreSQL descartable terminó con **23 aprobadas y 40 advertencias**, incluidas pruebas Chromium para QR y compras, migraciones aisladas y restauraciones existentes. Una prueba adicional simuló el cambio de cuenta en SQLite: **1 aprobada y 3 advertencias**. El PostgreSQL descartable fue detenido.

Suite general repetida: **1712 aprobadas, 15 omitidas y 526 advertencias**, sin fallos. Las omisiones exigían PostgreSQL: cuatro QR y tres compras se ejecutaron aparte; las seis transaccionales generales, una de búsqueda y una de capacidad no se repitieron en esta continuación. Las advertencias incluyen deprecaciones de fecha y SQLAlchemy y un `SAWarning` del mapa de identidades durante restauración de inventario. La aserción adicional de cambio de cuenta se ejecutó aparte. El log completo es `files/pytest-qr-final-complete.log` en el almacenamiento de sesión. El fallo independiente de entrega única y los riesgos de restauración y migración mantienen el **NO-GO**.

## Cierre crítico de restauración y QR — 2026-12-23 UTC

Se agregó `CriticalOperationJournal` como ledger separado dentro de la base operativa pero excluido de reemplazos destructivos de restore. La restauración conserva filas vivas, registra el evento de restauración y agrega filas ausentes del payload sin reactivar ni cambiar estados confirmados. El payload de backups nuevos incluye el journal. La migración `20261220_04_critical_operation_journal.py` tiene unicidad y downgrade protegido.

Pruebas aprobadas:
- PostgreSQL 16.16: backup con ledger confirmado, backup antiguo sin ledger, fila incierta de backup y referencia externa inconsistente.
- PostgreSQL/Chromium: actual y v20, dos pestañas, reinicio de worker y pérdida de respuesta; **7 POST recibidos, 1 llamada externa simulada, 0 operaciones externas confirmadas**.
- Reinicio de sesión: replay incierto sin nueva llamada externa.
- Migraciones 03 y 04 aisladas: upgrade, unicidad y downgrade protegido.

Android físico: PENDIENTE EXTERNO. ADB no está instalado/disponible.

No se ejecutaron migraciones fiscales ni reales, pagos reales, deploy, push o integración. Mercado Pago se modificó solo en el QR. ARCA, proveedores/compras externas, backups válidos y `render.yaml` no fueron modificados por esta corrección. Si queda una dependencia fiscal sin validar o una copia externa de producción sin verificar, **NO-GO**.

Suite final de cierre: **1715 aprobadas, 16 omitidas y 835 advertencias**, sin fallos, en 925,00 segundos. Las omisiones fueron PostgreSQL/concurrencia/capacidad no ejecutables dentro de esa instancia. Las pruebas dirigidas existentes y nuevas se registraron por separado.

## Journal crítico independiente — 2026-12-23 UTC

`CRITICAL_JOURNAL_DATABASE_URL` selecciona una base externa del journal. Producción no inicia si la variable falta o la conexión no responde. Se reemplazó físicamente una base comercial PostgreSQL descartable y se comprobó que una fila persistida en otra instancia sobrevivió. Se agregó el comando de schema externo `scripts/migrate_critical_operation_journal.py`. Las pruebas dirigidas aprobaron restauración, bloqueo por journal ausente y Chromium con dos pestañas. Sandbox MP, Android físico y Render LIVE siguen pendientes externos.

## CI y publicación — 2026-12-23 UTC

PR borrador: https://github.com/camilojm33-debug/stockARmobile/pull/456.

CI PostgreSQL/backup/restore: **APROBADO** en la última ejecución 51430971589. Las migraciones 20261220_01, 02 y 03 llegaron a la cabeza y las tres tablas fueron inspeccionadas. WhatsApp: **APROBADO**.

El security audit general quedó rojo por Pillow 13.0.0 / CVE-2026-137940. `pip-audit` no informó una versión corregida disponible. Esto no se presenta como aprobado ni se mitigó ocultando el auditor.


## Alcance final y resguardo de flujos — 23/12/2026

La revisión final de esta rama excluye explícitamente los cambios funcionales de Mercado Pago y de backups/restauraciones.

Se verificó por SHA de blob que los siguientes archivos son idénticos a `main`:

- `sales.py`
- `services/mercadopago_service.py`
- `static/assets/js/cart-manager.js`
- `templates/ventas/index.html`
- `services/backup_service.py`
- `tests/test_backup_recovery_stage.py`

No se incorporan cambios de checkout, creación normal de preferencias QR, webhooks, activaciones, renovaciones, cancelaciones ni gestión de pagos.

El Service Worker actualizado mantiene el envío online de los endpoints QR, pero no los encola para reenvío offline. Una operación QR requiere conexión y no se debe volver a enviar automáticamente tras un resultado incierto. Esto es una restricción deliberada de la capa offline; el flujo de cobro online y su endpoint de servidor se conservan.

La lógica de backups/restauraciones y sus pruebas no se modifican. El journal es una base independiente y no forma parte del archivo de backup comercial; las restauraciones comerciales no deben sobrescribirlo.

La pantalla global de búsqueda ahora obtiene del servidor la identidad vigente (usuario, empresa y sucursal) y valida una respuesta con nonce antes de mostrar resultados. El endpoint rechaza clientes antiguos que no envían ese contexto; la plantilla actualizada implementa el contrato requerido.

La creación de compras conserva compatibilidad con formularios ya abiertos: acepta las nuevas claves de contexto cuando están presentes y valida el contexto en el servidor; para formularios anteriores usa el usuario/empresa/sucursal de la sesión y el UUID offline si existe. La rama de empresa sin registros de sucursal conserva `branch_id = NULL`.

No se realizó deploy de esta rama ni se ejecutaron migraciones sobre la base comercial de producción. La integración productiva del journal queda condicionada a CI verde y despliegue controlado del código y del script de inicialización.


## Actualización de correcciones de exportación y regresiones — 24/12/2026

Sobre la misma rama fix/phase2-security-isolation-20261220 se incorporaron las siguientes correcciones de serialización. Los campos de texto se guardan como texto literal en XLSX y los campos CSV peligrosos reciben un prefijo de neutralización; los importes, cantidades y fechas numéricas conservan su tipo.

| Hallazgo | Estado en código | Cobertura añadida |
|---|---|---|
| SEC-002 — exportación XLSX de clientes | Corregido previamente en services/client_excel_service.py | Regresiones existentes |
| SEC-003 — exportaciones CSV/XLSX de ventas | Corregido en sales.py | Valores =, +, -, @, espacios y controles iniciales; conserva columnas numéricas |
| SEC-004 — exportación XLSX de compras | Corregido en purchases.py | Proveedor, producto, estado y observaciones; conserva cantidades y costos numéricos |
| POT-001 — plantilla y exportación XLSX mayorista | Mitigado en wholesale_pricing.py | Prueba para ambas rutas y tipos de celda |
| POT-002 — controles iniciales en CSV de reportes | Corregido en reports.py | Incluye tabulación/CR/LF seguidos de texto ordinario |
| POT-004 — exportaciones CSV/XLSX de caja | Mitigado en cash.py | Prueba de estado, nota y tipos de celda |

Las regresiones nuevas están en tests/test_security_regressions.py y tests/test_wholesale_pricing.py. La aprobación final queda condicionada al resultado de CI sobre el SHA actualizado de la rama.

### Límites que permanecen

- SEC-001: el código nuevo evita cachear búsquedas y hace que clientes desactualizados reciban un requisito de actualización; la transición en navegador/dispositivos móviles y en varias pestañas sigue necesitando validación de aceptación real.
- POT-005 y POT-006: requieren decisión de política y pruebas funcionales sobre tickets de soporte y permisos de retiro de presupuestos.
- DIS-001 y DIS-002: observaciones de diseño/inventario; no se deben presentar como vulnerabilidades confirmadas, pero tampoco como auditoría integral cerrada.
- No se certificó exhaustivamente el repositorio, todos los endpoints, importadores, adjuntos, integraciones externas ni todas las combinaciones de membresías y sucursales.

La rama continúa sin despliegue productivo hasta verificar el baseline real de la base comercial y completar las pruebas de staging/dispositivos. Las integraciones de pagos, activación, renovación, cancelación, webhooks, ARCA y backups/restauraciones no forman parte de estas correcciones de serialización.


## Reconciliación de estado sobre `main` — 2026-12-24

Este apartado complementa la matriz histórica de la Fase 2. La matriz inicial describe el snapshot revisado en diciembre y **no debe leerse como estado actual de cada hallazgo**. La línea base de esta reconciliación es `main` en `8664423fcd01916fe8f74bba8000a09f3a2427c0`. Se conserva la evidencia histórica; no se reescribe como si el defecto nunca hubiera existido.

### Búsqueda global — antecedente POT-003 / SEC-001

**Estado actual: CORREGIDA EN EL CÓDIGO DE MAIN PARA CLIENTES ACTUALIZADOS; TRANSICIÓN PWA PARCIAL.**

La implementación actual:
- Comprueba el permiso del módulo antes de incluir cada tipo de resultado.
- Restringe consultas por empresa; aplica sucursal activa y vendedor a ventas, y sucursal activa a compras y cajas.
- Hace que SuperAdmin falle de forma cerrada cuando no existe un contexto de empresa activa.
- Exige que la petición de búsqueda incluya versión de cliente, usuario, empresa y sucursal coincidentes, además de un nonce válido; responde con `409 CLIENT_UPDATE_REQUIRED` ante un contexto ausente o vencido.
- Marca la respuesta como `private, no-store`; el Service Worker trata `/api/search` como recurso online-only y no lo sirve desde la caché.

**Regresión existente:** `tests/test_search_security.py` cubre permiso de módulo, aislamiento de empresa, sucursal, vendedor y rechazo de SuperAdmin sin contexto. Esto es evidencia de los casos automatizados presentes, no una certificación de todas las rutas ni de todos los dispositivos.

**Riesgo residual:** una versión antigua puede conservar en memoria una respuesta que ya recibió o seguir ejecutando código previo hasta que el usuario complete la actualización. No se puede revocar retroactivamente información ya entregada a una página antigua. La aceptación en móviles y sesiones antiguas sigue pendiente.

### SEC-005 — retiro parcial de pedidos IA

**Estado actual: CORREGIDO EN MAIN EN EL ALCANCE PROBADO.**

Las rutas de retiro parcial y total de pedidos IA están clasificadas con `ai_access`. Los handlers difieren el commit del servicio de retiro hasta después de registrar la auditoría, de modo que un fallo de auditoría o de la respuesta provoca rollback en la transacción. La cobertura existente en `tests/test_quote_item_pickup.py` incluye empleados sin permiso, usuarios autorizados, administradores, límites de empresa/sucursal, CSRF y fallos de auditoría/respuesta. La reproducción histórica de HTTP 500 con retiro persistido debe conservarse como antecedente, no como descripción del comportamiento actual de `main`.

### Decisiones de política todavía abiertas

- **POT-005 — tickets de soporte:** `my_tickets` identifica los tickets por usuario. Falta decidir si la vista es personal y debe sobrevivir al cambio/revocación de una membresía, o si también debe limitarse a la empresa activa. La revisión no demuestra por sí sola una filtración entre identidades; no se cambia el alcance sin esa decisión.
- **POT-006 — retiro de presupuestos:** el retiro de ítems usa actualmente la autorización `quotes_view` y controles de propiedad/empresa/sucursal. Falta decidir si una persona con permiso exclusivamente de lectura puede registrar una entrega física. No se cambia el permiso hasta definir la capacidad de escritura esperada.

### Límites de esta reconciliación

- `DIS-001` y `DIS-002` siguen siendo observaciones de diseño/inventario; no se presentan como vulnerabilidades confirmadas.
- El inventario de rutas, relaciones anidadas, roles y sucursales sigue siendo parcial.
- La transición de Service Worker/PWA, los navegadores/dispositivos antiguos y las operaciones históricas en cuarentena requieren aceptación específica.
- Esta actualización es documental y no equivale a certificación E2E integral, auditoría exhaustiva ni autorización de producción.

No se modifican pagos, checkout, QR, webhooks, activaciones, renovaciones, cancelaciones, ARCA, backups/restauraciones, secretos ni configuración de Render.
