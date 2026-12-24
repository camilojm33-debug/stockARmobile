# Auditoría técnica de StockArMobile

Fecha: 20 de diciembre de 2026
Rama: `fix/phase2-security-isolation-20261220`
HEAD: `2cf6c28d3e1a53055958895fa03fb38319001d03`
Estado examinado: HEAD más los cambios locales preexistentes en `SECURITY-REVIEW.md` y `tests/test_quote_item_pickup.py`. La prueba de SEC-005 está modificada localmente y aún no forma parte de un commit.

## Alcance y límites

Esta es una **revisión focalizada y no exhaustiva**, no una certificación de ausencia de defectos ni un inventario garantizado de todos los problemas. El repositorio tiene 752 archivos rastreados, incluidos 441 Python, 108 revisiones de migración y 140 archivos Python de pruebas. No se verificaron una a una todas las rutas, relaciones, migraciones, variantes de configuración o condiciones de concurrencia.

Se revisaron fuentes, pruebas y los antecedentes disponibles; se ejecutaron pruebas y reproducciones con empresas ficticias y SQLite temporal. No se ejecutaron migraciones, operaciones reales de pagos o facturación ni llamadas externas. ARCA se revisó exclusivamente mediante lectura de código. No se modificaron código productivo, configuración, secretos, Render ni datos reales. Los resultados históricos se identifican como tales.

**Convenciones:** P0 inmediato; P1 antes de nuevas funcionalidades; P2 próximo ciclo; P3 preventivo. La prioridad de un elemento corregido refleja la prioridad histórica, no trabajo pendiente. `CONFIRMADO` describe el comportamiento demostrado por ejecución o lectura inequívoca; `POTENCIAL` identifica impacto, política o reproducción aún pendientes. La confianza se refiere a la observación concreta, no a ausencia de otros riesgos.

## Resumen ejecutivo

| Prioridad | Total | Pendientes | Corregidos |
|---|---:|---:|---:|
| P0 | 0 | 0 | 0 |
| P1 | 6 | 5 | 1 |
| P2 | 16 | 14 | 2 |
| P3 | 6 | 6 | 0 |
| **Total** | **28** | **25** | **3** |

| Estado | Cantidad |
|---|---:|
| Confirmado | 15 |
| Potencial | 10 |
| Corregido, en el alcance indicado | 3 |
| Descartado | 0 |

Se registran 0 críticos, 6 altos, 16 medios y 6 bajos, **incluidos los tres antecedentes corregidos**. No encontrar P0 en la cobertura examinada no demuestra que no existan.

### Matriz de seguridad

| # | Severity | File | Lines | Vulnerability | Confidence |
|---|----------|------|-------|---------------|------------|
| 1 | 🟠 HIGH | `services/search_service.py` | 4-24 | Búsqueda sin permisos ni sucursal | 10/10 |
| 6 | 🟡 MEDIUM | `stockarmobile/supplier_purchase_payments.py` | 44-48 | Pago de otra sucursal; política administrativa pendiente | 10/10 |
| 9 | 🟡 MEDIUM | `services/client_excel_service.py` | 525-578 | Fórmulas en XLSX de clientes | 10/10 |
| 10 | 🟡 MEDIUM | `sales.py` | 2011-2040 | Fórmulas en exportaciones de ventas | 10/10 |
| 11 | 🟡 MEDIUM | `purchases.py` | 355-400 | Fórmulas en XLSX de compras | 10/10 |
| 12 | 🟡 MEDIUM | `wholesale_pricing.py` | 846-955 | Fórmulas en XLSX mayoristas | 10/10 |
| 13 | 🟡 MEDIUM | `cash.py` | 602-780 | Fórmulas en exportaciones de caja | 10/10 |
| 22 | 🟡 MEDIUM | `stockarmobile/permissions.py` | 123-146 | Retiro con permiso de lectura; política pendiente | 9/10 |

### Diez puntos de atención prioritarios

1. **SEC-001:** búsqueda revela información sin permiso de módulo y de otra sucursal, reproducido.
2. **SEC-002:** dos backups en el mismo segundo pueden dejar una copia registrada sin archivo, reproducido con almacenamiento y registros simulados.
3. **SEC-003:** cancelar una compra conserva stock; falta confirmar la semántica deseada de cancelación.
4. **SEC-004:** una edición puede dejar pagos registrados por encima del total de compra, reproducido.
5. **SEC-005:** la eliminación física de backups precede al commit; falta reproducir el fallo transaccional.
6. **SEC-006:** el registro de pago de proveedor no respeta la sucursal seleccionada, reproducido para un administrador de la misma empresa.
7. **SEC-007:** se aceptan costos `NaN` e infinitos en el parser de compras.
8. **SEC-008:** cantidades mayoristas pequeñas se redondean a cero y se guardan, reproducido.
9. **SEC-009 y SEC-010:** exportaciones de clientes y ventas mantienen datos tipo fórmula.
10. **SEC-011 y SEC-014:** exportación de compras con fórmulas y venta confirmada antes de su auditoría.

Estos puntos no demuestran explotación real, pérdida efectiva de datos ni acceso entre empresas. Las reproducciones fueron sintéticas. Para producción faltan, como mínimo, resolver o aceptar explícitamente los P1, confirmar las políticas de sucursal/cancelación, verificar restauración y concurrencia en PostgreSQL aislado, auditar rutas pendientes y validar integración fiscal en un entorno autorizado y separado.

### Orden y dependencias

- Primero investigar y corregir por separado SEC-001 y SEC-002; SEC-005 requiere coordinarse con SEC-002 porque ambos afectan la retención de backups.
- Tratar SEC-003, SEC-004 y SEC-006 juntos en un diseño de compras/pagos, definiendo antes las políticas de cancelación y sucursal. SEC-007 puede ir en el mismo ciclo con pruebas específicas.
- SEC-009 a SEC-013 pueden compartir un diseño de serialización segura de planillas, sin cambiar números, fechas ni el comportamiento de importación; no asumir que XLSX y CSV se comportan igual.
- SEC-008, SEC-014, SEC-018 y las verificaciones de soporte/permisos requieren cambios o decisiones independientes.
- Medir SEC-016 y SEC-017 antes de optimizar. Ejecutar SEC-015 y SEC-028 en infraestructura de pruebas aislada. SEC-019, si se autoriza más adelante, requiere tratamiento independiente y no altera ningún flujo durante esta auditoría.

## Inventario numerado

### SEC-001 — Búsqueda sin permisos ni sucursal

**Prioridad/severidad:** P1 / ALTA. **Estado:** CONFIRMADO. **Confianza:** 10/10. **Antecedente:** POT-003.
**Ubicación:** `app.py:3796-3799`; `services/search_service.py:4-24`; `stockarmobile/permissions.py:42-146`.

La ruta exige login y cada consulta filtra empresa, pero no aplica permisos de cada módulo ni la sucursal/vendedor usados por las rutas correspondientes. Un empleado puede recibir nombres/contactos o datos comerciales que no puede abrir desde el módulo.

**Evidencia:** en SQLite aislado, un empleado sin `clients` obtuvo 403 en `/clientes/`, mientras `/api/search` devolvió 200 y el nombre de un cliente ficticio. Con `sales` y sucursal A seleccionada, una venta ficticia de sucursal B devolvió 404 en su detalle, pero la búsqueda devolvió 200 con su cliente. Se simuló la habilitación multisucursal; no se probó acceso a otra empresa.
**Propuesta:** aplicar por tipo los permisos y las mismas consultas de alcance de cada módulo. **Dependencias:** política de resultados por rol y sucursal. **Riesgo de corrección:** ocultar resultados que actualmente se esperan; revisar UX. **Regresión:** empleados con/sin cada permiso, distintas sucursales, vendedor, administradores y empresas ajenas.

### SEC-002 — Colisión de nombres y pérdida de archivo de backup

**Prioridad/severidad:** P1 / ALTA. **Estado:** CONFIRMADO. **Confianza:** 10/10 para la secuencia simulada.
**Ubicación:** `services/backup_service.py:395-397,772-815`.

El nombre usa empresa y segundos; dos copias de una empresa en el mismo segundo comparten ruta. `write_bytes` sobrescribe y la política de retención puede borrar esa misma ruta al eliminar el registro anterior.

**Evidencia:** con reloj fijo, dos creaciones sintéticas, límite 1, directorio temporal y registros/sesión simulados, ambas rutas coincidieron; quedó un registro y el archivo de la copia restante no existía. No se usó PostgreSQL ni almacenamiento real.
**Propuesta:** nombres únicos y creación atómica sin sobrescritura, coordinados con SEC-005. **Dependencias:** retención e importación de backups. **Riesgo:** compatibilidad con nombres existentes y recuperación. **Regresión:** mismo segundo, ejecuciones concurrentes y límites 1/2/3 en SQLite y PostgreSQL desechables.

### SEC-003 — Estado cancelado sin reversión explícita de stock

**Prioridad/severidad:** P1 / ALTA. **Estado:** POTENCIAL. **Confianza:** 10/10 en el comportamiento; semántica de negocio pendiente.
**Ubicación:** `purchases.py:538-589`; `templates/compras/edit_purchase.html:43`.

La edición ajusta el stock según diferencias de líneas y después asigna `cancelada`, sin una transición específica que retire toda la contribución. Puede quedar stock asociado a una compra identificada como cancelada, si cancelar implica anular la recepción.

**Evidencia:** compra ficticia de 10 unidades, edición a 8 y estado `cancelada`: quedó stock 8. No se determinó si el estado es meramente informativo.
**Propuesta:** acordar semántica, transiciones y tratamiento de costo promedio y pagos; luego implementar las operaciones correspondientes. **Dependencias:** SEC-004, SEC-006 y reglas contables. **Riesgo:** reversión incorrecta si ya hubo ventas o movimientos posteriores. **Regresión:** cancelar/reactivar, stock ya consumido, pagos y concurrencia.

### SEC-004 — Total de compra inferior a pagos ya registrados

**Prioridad/severidad:** P1 / ALTA. **Estado:** CONFIRMADO. **Confianza:** 10/10.
**Ubicación:** `purchases.py:580-591`; `stockarmobile/supplier_purchase_payments.py:13-30,73-102`.

La edición recalcula el total pero no valida ni reconcilia el detalle de pago existente. Puede quedar un registro pagado mayor al total y un estado financiero engañoso.

**Evidencia:** en una empresa ficticia se registró una compra por 100, un pago interno por 90 y se editó a 80; las tres solicitudes devolvieron 302 y una conexión independiente leyó total 80 y pago 90. No se ejecutó ningún pago real.
**Propuesta:** bloquear reducciones incompatibles o introducir ajustes explícitos y auditados. **Dependencias:** SEC-003 y política financiera. **Riesgo:** afectar compras históricas o flujos de corrección. **Regresión:** pagos simples/mixtos, reducción, aumento, cancelación y concurrencia.

### SEC-005 — Backup físico y transacción no coordinados

**Prioridad/severidad:** P1 / ALTA. **Estado:** POTENCIAL. **Confianza:** 9/10 en el orden de operaciones; sin fallo de commit reproducido.
**Ubicación:** `services/backup_service.py:780-815`; `maintenance.py:89-105`; `company_billing.py:5202`.

Se escriben archivos y se eliminan copias antiguas antes del commit del llamador. Si la transacción falla, el rollback de la base no restaura el archivo eliminado y puede dejar uno nuevo huérfano.

**Evidencia:** lectura del orden `write_bytes`, `unlink`, `session.delete` y posterior `commit`; no se forzó ese fallo en el sistema de archivos real de la aplicación.
**Propuesta:** coordinar escritura temporal, publicación y retención tras confirmación con recuperación ante interrupciones. **Dependencias:** SEC-002 y política de almacenamiento. **Riesgo:** perder copias durante una migración del mecanismo. **Regresión:** fallo después de escribir, durante commit y al borrar; restauración posterior y procesos concurrentes.

### SEC-006 — Pago de proveedor fuera de la sucursal seleccionada

**Prioridad/severidad:** P2 / MEDIA. **Estado:** CONFIRMADO para la diferencia de alcance. **Confianza:** 10/10; política de administrador pendiente.
**Ubicación:** `stockarmobile/supplier_purchase_payments.py:40-48,62-69,96-103`; `purchases.py:475-482`.

El detalle de pago filtra empresa y proveedor, pero no sucursal. La edición de esa compra sí filtra la sucursal activa. Un administrador de una empresa puede ver y modificar el detalle de una compra de otra sucursal sin cambiar la sucursal seleccionada.

**Evidencia:** con multisucursal simulada y datos ficticios, editar una compra de sucursal B desde A devolvió 404; GET de pago devolvió 200 y POST devolvió 302. Una conexión independiente encontró el importe interno 55. No hubo pago externo ni acceso a otra empresa.
**Propuesta:** definir si el administrador debe cambiar de sucursal o usar un alcance consolidado explícito; aplicar el mismo criterio al detalle. **Dependencias:** SEC-003/004. **Riesgo:** restringir usos administrativos existentes. **Regresión:** GET/POST con dos sucursales y empresas, admin, empleado y selector consolidado.

### SEC-007 — Costos de compra no finitos

**Prioridad/severidad:** P2 / MEDIA. **Estado:** CONFIRMADO en validación. **Confianza:** 10/10; persistencia depende del dialecto.
**Ubicación:** `purchases.py:77-95,190-209,634-651`; `stockarmobile/helpers/numbers.py:4-8`.

El parser compara el costo con cero sin exigir finitud. Puede aceptar valores no numéricos finitos y producir errores o contaminar cálculos si el backend los admite.

**Evidencia:** con formulario sintético, `_parse_purchase_lines` aceptó tanto `NaN` como `Infinity`; no se verificó su persistencia en PostgreSQL.
**Propuesta:** validar finitud, escala y límites de costo y cantidad antes de calcular, también en importaciones. **Dependencias:** SEC-003/004. **Riesgo:** rechazar formatos previamente aceptados. **Regresión:** NaN, infinitos, valores extremos, decimales legítimos y ambos dialectos.

### SEC-008 — Umbral mayorista positivo guardado como cero

**Prioridad/severidad:** P2 / MEDIA. **Estado:** CONFIRMADO. **Confianza:** 10/10.
**Ubicación:** `wholesale_pricing.py:579-583`; `services/wholesale_pricing_service.py:99-116`.

Se comprueba que la cantidad sea positiva antes de redondearla a tres decimales, pero no después. Una tarifa con umbral cero puede aplicarse a cantidades positivas menores que las pretendidas.

**Evidencia:** POST sintético con `min_quantity=0.0004` devolvió 302 y dejó un tramo `0.000` en SQLite.
**Propuesta:** rechazar precisión no representable o resultado cero. **Dependencias:** importación y reglas mayoristas. **Riesgo:** invalidar datos existentes; evaluar diagnóstico previo. **Regresión:** límites bajo/igual/sobre 0,001, resolver precios y preservar tramos válidos.

### SEC-009 — Fórmulas en XLSX de clientes

**Prioridad/severidad:** P2 / MEDIA. **Estado:** CONFIRMADO. **Confianza:** 10/10. **Antecedente:** SEC-002 anterior.
**Ubicación:** `clients.py:364-366`; `services/client_excel_service.py:525-578`.

Los nombres, contactos, domicilios y notas se agregan directamente a celdas. Un texto controlado que comience por `=` puede serializarse como fórmula y ejecutarse según la aplicación de planillas.

**Evidencia:** con un cliente ficticio `=1+1`, la exportación HTTP actual devolvió 200 y la celda B2 tuvo `data_type=f` al leerla con OpenPyXL. No se ejecutó la fórmula ni se probó la creación del cliente por formulario.
**Propuesta:** serializar campos textuales como literales conservando tipos y columnas. **Dependencias:** SEC-010 a SEC-013. **Riesgo:** importación de vuelta y visualización. **Regresión:** campos controlables, prefijos, blancos, controles y tipos numéricos/fechas.

### SEC-010 — Fórmulas en CSV/XLSX de ventas

**Prioridad/severidad:** P2 / MEDIA. **Estado:** CONFIRMADO. **Confianza:** 10/10. **Antecedente:** SEC-003 anterior.
**Ubicación:** `sales.py:2011-2040`.

El nombre de cliente se escribe directamente en ambos formatos. Un valor controlado puede interpretarse como fórmula al abrir la exportación.

**Evidencia:** con una venta ficticia, ambas rutas devolvieron 200; el CSV contenía `,=1+1,` y la celda B2 del XLSX tenía `data_type=f`. No se ejecutó la fórmula ni se creó una venta por checkout.
**Propuesta:** neutralizar CSV y marcar texto literal XLSX. **Dependencias:** SEC-009, SEC-011 a SEC-013. **Riesgo:** cambiar representación o importes si se aplica indiscriminadamente. **Regresión:** ambos formatos, separadores, signos, controles, fecha, importes y alcance de empresa/sucursal.

### SEC-011 — Fórmulas en XLSX de compras

**Prioridad/severidad:** P2 / MEDIA. **Estado:** CONFIRMADO. **Confianza:** 10/10. **Antecedente:** SEC-004 anterior.
**Ubicación:** `purchases.py:355-400`.

Proveedor, producto y nota se agregan sin forzar texto. Una hoja puede contener una fórmula procedente de datos de la empresa.

**Evidencia:** con producto y compra ficticios, la ruta devolvió 200 y la celda D2 tenía `data_type=f`. No se ejecutó la fórmula ni se creó la compra mediante el formulario.
**Propuesta:** forzar cadenas a texto sin alterar valores numéricos. **Dependencias:** SEC-009/010/012/013. **Riesgo:** compatibilidad de archivo. **Regresión:** compra con/sin renglones, campos y signos, sucursales y reapertura de XLSX.

### SEC-012 — Fórmulas en exportaciones mayoristas

**Prioridad/severidad:** P2 / MEDIA. **Estado:** CONFIRMADO. **Confianza:** 10/10. **Antecedente:** POT-001.
**Ubicación:** `wholesale_pricing.py:846-955`.

La plantilla y la exportación insertan códigos y nombres con `sheet.append` sin forzar texto. Una hoja puede interpretar nombres controlados como fórmulas.

**Evidencia:** con producto ficticio `=1+1`, las dos rutas devolvieron 200 y sus XLSX contenían celdas `B2` y `B3` con `data_type=f`, comprobadas con OpenPyXL. No se ejecutó la fórmula en una planilla.
**Propuesta:** texto literal para códigos y nombres. **Dependencias:** SEC-009 a SEC-011 y SEC-013. **Riesgo:** compatibilidad con la importación mayorista. **Regresión:** ambas rutas con plan válido, datos tipo fórmula y vuelta a importar.

### SEC-013 — Fórmulas en exportaciones de caja

**Prioridad/severidad:** P2 / MEDIA. **Estado:** CONFIRMADO. **Confianza:** 10/10. **Antecedente:** POT-004.
**Ubicación:** `cash.py:602-706,749-780`.

Los nombres de sucursal, caja y usuario, y las notas CSV, se escriben directamente. El administrador que abre el archivo podría recibir contenido interpretado como fórmula.

**Evidencia:** con sucursal y nota ficticias `=1+1`, ambos endpoints devolvieron 200; el CSV contenía el valor y el XLSX tenía `B2` con `data_type=f`. Los registros se insertaron en la base de prueba; no se probó su creación por formulario ni se ejecutó la fórmula en una planilla.
**Propuesta:** neutralizar texto en ambos formatos sin alterar importes. **Dependencias:** SEC-009 a SEC-012. **Riesgo:** diferencias de visualización y reapertura. **Regresión:** notas, nombres, controles iniciales y aislamiento de sucursal.

### SEC-014 — Venta y auditoría en transacciones distintas

**Prioridad/severidad:** P2 / MEDIA. **Estado:** CONFIRMADO por lectura. **Confianza:** 10/10 en el orden; fallo no inyectado.
**Ubicación:** `services/sales/sale_service.py:514-538`; `services/sales/audit_service.py:4-7`.

La venta se confirma antes de registrar `sale_create`; si falla la auditoría se registra una excepción y se continúa con la venta ya guardada. Puede faltar ese evento de auditoría, aunque existen otros registros de actividad de caja.

**Evidencia:** `commit`, intento de auditoría, segundo `commit` y captura con rollback posterior. No se ha reproducido fallo real de auditoría en esta pasada.
**Propuesta:** definir garantía de auditoría; considerar transacción única o mecanismo durable de eventos sin cambiar la semántica de venta ya confirmada. **Dependencias:** idempotencia y recuperación. **Riesgo:** duplicar ventas/reintentos o alterar checkout si se cambia apresuradamente. **Regresión:** fallo de inserción/commit de auditoría y consistencia de venta, stock, caja y respuesta.

### SEC-015 — Verificación de restauración incompleta

**Prioridad/severidad:** P2 / MEDIA. **Estado:** POTENCIAL. **Confianza:** 9/10 en alcance del verificador.
**Ubicación:** `services/backup_service.py:2183-2263`; `tests/test_backup_recovery_stage.py:231`.

El verificador comprueba conteos y campos seleccionados de productos/proveedores, no equivalencia integral de todas las entidades y relaciones. Una restauración con datos erróneos podría pasar esas comprobaciones.

**Evidencia:** lectura de `expected`, comparaciones de conteos y verificaciones de producto/proveedor; existen pruebas adicionales de relaciones, pero no cubren todos los datos.
**Propuesta:** comparar invariantes y campos críticos, con tratamiento explícito de registros conservados. **Dependencias:** SEC-002/005. **Riesgo:** falsos positivos por retención histórica. **Regresión:** restauraciones con campos o vínculos alterados y rollback del ensayo.

### SEC-016 — Resúmenes de caja con crecimiento por sesión

**Prioridad/severidad:** P2 / MEDIA. **Estado:** POTENCIAL. **Confianza:** 9/10 en recorrido; impacto no medido.
**Ubicación:** `cash.py:94-130,528-540,640-646`; `services/sales/sale_service.py:514-525`.

El resumen carga ventas y movimientos completos; se recalcula al registrar ventas y para sesiones listadas/exportadas. Sesiones extensas podrían aumentar latencia y memoria.

**Evidencia:** lectura estática; no se realizó benchmark.
**Propuesta:** medir primero, luego evaluar agregados SQL o acumuladores transaccionales. **Dependencias:** exactitud de caja y auditoría. **Riesgo:** diferencias de redondeo o totales. **Regresión:** comparación de totales y tiempos con volúmenes crecientes.

### SEC-017 — Consultas mayoristas por línea

**Prioridad/severidad:** P2 / MEDIA. **Estado:** POTENCIAL. **Confianza:** 8/10; impacto no medido.
**Ubicación:** `services/wholesale_pricing_service.py:99-127,202`; `sales.py:879-881`.

La resolución puede consultar lista, tramo y regla por producto; un carrito grande puede multiplicar consultas y latencia.

**Evidencia:** lectura de consultas y llamada por línea; no se midieron consultas ni se probaron 250 productos.
**Propuesta:** perfilar y, si corresponde, resolver por lotes manteniendo prioridades y fechas. **Dependencias:** SEC-008. **Riesgo:** elegir un tramo diferente. **Regresión:** conteo de consultas y equivalencia de precios con diferentes listas.

### SEC-018 — Límite final de fecha excluye el último segundo

**Prioridad/severidad:** P2 / MEDIA. **Estado:** CONFIRMADO por lectura. **Confianza:** 10/10.
**Ubicación:** `purchases.py:456-462`.

El filtro `date_to` construye `23:59:59` y usa `<`; excluye compras de ese segundo, incluidas sus fracciones. Puede omitir registros de consulta y exportación filtrada.

**Evidencia:** comparación estricta con el límite construido; sin reproducción HTTP específica.
**Propuesta:** usar inicio exclusivo del día siguiente con política de zona horaria acordada. **Dependencias:** filtros/exportaciones de compras. **Riesgo:** variar resultados históricos en bordes horarios. **Regresión:** 23:59:58, 23:59:59, microsegundos y medianoche.

### SEC-019 — Respuesta externa no JSON fuera del manejador previsto

**Prioridad/severidad:** P3 / BAJA. **Estado:** CONFIRMADO por lectura. **Confianza:** 10/10 en control de flujo; impacto en llamadores no demostrado.
**Ubicación:** `services/mercadopago_service.py:56-80`.

`json.loads(raw)` se ejecuta después del bloque que captura `JSONDecodeError`; una respuesta 2xx no JSON puede propagar esa excepción en lugar del error normalizado. No se realizó ninguna operación real.

**Propuesta:** si se autoriza una fase específica, normalizar y probar el error sin cambiar semántica de pagos. **Dependencias:** llamadores de ese servicio. **Riesgo:** los flujos de Mercado Pago son sensibles y quedan excluidos de cambios ahora. **Regresión:** respuesta simulada inválida, vacía y válida; estados y reintentos.

### SEC-020 — Dependencias mayormente sin versión cerrada

**Prioridad/severidad:** P3 / BAJA. **Estado:** CONFIRMADO. **Confianza:** 10/10.
**Ubicación:** `requirements.txt:1-37`; `.github/workflows/tests.yml:25-33`.

Muchas dependencias tienen solo mínimo, por lo que instalaciones en fechas distintas pueden resolver versiones diferentes. Esto afecta reproducibilidad; no demuestra una vulnerabilidad concreta.

**Propuesta:** evaluar lock reproducible y actualización controlada; mantener auditoría de dependencias. **Dependencias:** compatibilidad con Python y CI. **Riesgo:** bloquear actualizaciones necesarias. **Regresión:** instalación limpia y suite en las plataformas soportadas.

### SEC-021 — Controles iniciales en CSV de reportes

**Prioridad/severidad:** P3 / BAJA. **Estado:** POTENCIAL. **Confianza:** 9/10 en salida; interpretación no verificada. **Antecedente:** POT-002.
**Ubicación:** `reports.py:20-33`.

La función elimina controles y espacios iniciales para detectar un signo; `\\ttexto` no se neutraliza mientras `\\t=1+1` sí. Falta determinar si aplicaciones soportadas interpretan el primer caso de forma peligrosa.

**Propuesta:** probar planillas soportadas y acordar política de controles antes de cambiar datos legítimos. **Dependencias:** SEC-026. **Riesgo:** modificar texto válido. **Regresión:** tabulaciones, retornos y saltos con y sin fórmula.

### SEC-022 — Permiso de lectura y retiro de presupuestos

**Prioridad/severidad:** P2 / MEDIA. **Estado:** POTENCIAL. **Confianza:** 9/10 en asignación; política de negocio pendiente.
**Ubicación:** `stockarmobile/permissions.py:123-146`; `quotes.py:1564-1571`.

Rutas de presupuestos sin entrada específica caen en `quotes_view`; la acción de retiro podría permitir escritura a un usuario con permiso de lectura. La consulta tiene controles de empresa, sucursal y vendedor según el código revisado.

**Propuesta:** decidir permiso de escritura explícito para entregas. **Dependencias:** roles y compatibilidad de permisos existentes. **Riesgo:** bloquear empleados autorizados. **Regresión:** solo lectura, retiro permitido, otro vendedor, sucursal y empresa.

### SEC-023 — Tickets personales al cambiar de empresa

**Prioridad/severidad:** P3 / BAJA. **Estado:** POTENCIAL. **Confianza:** 9/10 en consulta; política pendiente.
**Ubicación:** `support.py:77-83`.

La lista usa identidad global; no se ha establecido si un usuario con varias membresías debe seguir viendo tickets creados bajo otra empresa o una membresía revocada.

**Propuesta:** definir propiedad del ticket y aplicar la política. **Dependencias:** diseño de soporte y membresías. **Riesgo:** ocultar historial personal legítimo. **Regresión:** dos empresas, cambio y revocación de membresía.

### SEC-024 — Reportes de SuperAdmin y selector de empresa

**Prioridad/severidad:** P3 / BAJA. **Estado:** POTENCIAL de diseño. **Confianza:** 9/10.
**Ubicación:** `reports.py:49-64`; `stockarmobile/decorators.py:14`; `tests/test_multibranch_hardening.py:215-237`.

El helper contempla selección explícita de empresa de SuperAdmin, pero el guard de tenant puede rechazar al rol antes de llegar al endpoint. Una prueba del helper no prueba la ruta completa.

**Evidencia:** la revisión anterior documentó redirección de la ruta para SuperAdmin; la prueba actual inspeccionada prueba el helper mediante monkeypatch.
**Propuesta:** aclarar si el reporte consolidado es requisito; si lo es, diseñar autorización explícita. **Dependencias:** política SuperAdmin. **Riesgo:** ampliar acceso transversal inadvertidamente. **Regresión:** HTTP para cada rol, empresa seleccionada y sucursal.

### SEC-025 — Retiro IA parcial y total, antecedente SEC-005

**Prioridad/severidad histórica:** P1 / ALTA. **Estado:** CORREGIDO en el alcance comprobado. **Confianza:** 10/10 para las pruebas ejecutadas.
**Ubicación:** `stockarmobile/permissions.py:80-90`; `whatsapp_agent.py:1472-1514,1528-1577`; `services/quote_pickup_service.py:147-181`; `tests/test_quote_item_pickup.py:310-409`.

Ambas rutas están en el mapa `ai_access`; las rutas emplean el servicio sin commit anticipado, registran auditoría y confirman con rollback ante fallo. La prueba local de `commit_after_flush` confirma mensaje y estado persistido mediante conexión independiente.

**Evidencia:** 27 pruebas aprobadas en esta pasada. El diff de la prueba sigue sin commit; los cambios productivos están en commits anteriores. **Pendiente:** validar concurrencia real en PostgreSQL y mantener la prueba local en el flujo de revisión. **Dependencias/riesgo:** no alterar el comportamiento por defecto de otros llamadores; verificar presupuestos normales.

### SEC-026 — Protección de exportaciones de `reports.py`

**Prioridad/severidad histórica:** P2 / MEDIA. **Estado:** CORREGIDO en el alcance probado. **Confianza:** 10/10 para la regresión ejecutada.
**Ubicación:** `reports.py:20-46`; `tests/test_security_regressions.py:114-179`.

CSV neutraliza valores tipo fórmula y XLSX marca cadenas como texto. La regresión de clientes aprobó en esta pasada. Esto no cubre automáticamente los exportadores separados de SEC-009 a SEC-013 ni resuelve la duda SEC-021.

**Dependencias/riesgo:** preservar números, fechas y representación de datos legítimos al extender la protección. **Regresión pendiente:** todos los campos/exportadores y controles iniciales en aplicaciones de planillas soportadas.

### SEC-027 — Hardening de consultas de compras por sucursal

**Prioridad/severidad histórica:** P2 / MEDIA. **Estado:** CORREGIDO solo para las consultas revisadas. **Confianza:** 9/10.
**Ubicación:** `purchases.py:439-444,475-482`; `stockarmobile/branch_context.py:31-77`; `tests/test_multibranch_hardening.py:179-237`.

Las consultas examinadas de listado/edición usan empresa y sucursal seleccionada; el helper valida sucursales disponibles. Las pruebas seleccionadas pasaron. Esto no certifica todas las rutas de compras: SEC-006 muestra un endpoint separado sin ese filtro.

**Dependencias/riesgo:** no alterar el acceso administrativo consolidado sin definirlo. **Regresión pendiente:** todos los endpoints y las relaciones anidadas, con dos empresas y sucursales.

### SEC-028 — Cobertura crítica y equivalencia de entornos

**Prioridad/severidad:** P3 / BAJA. **Estado:** POTENCIAL. **Confianza:** 10/10 en la limitación de esta pasada.
**Ubicación:** `tests/conftest.py:11-47,80-110`; `.github/workflows/ci.yml:69-112`.

Los fixtures generales deshabilitan CSRF y varias pruebas específicas lo habilitan explícitamente. Esta revisión no ejecutó PostgreSQL, migraciones ni pruebas de carga; su resultado SQLite no prueba bloqueos, concurrencia ni esquema de producción.

**Propuesta:** ampliar casos negativos CSRF por ruta, ejecutar los jobs PostgreSQL y verificar migraciones en entornos desechables autorizados. **Dependencias:** infraestructura y datos sintéticos. **Riesgo:** fixtures destructivos si se apuntan a una base incorrecta; mantener las guardas. **Regresión:** permisos, concurrencia, migraciones de ida/vuelta y restauración.

## Controles observados

- Membresías activas filtran empresa y estado; el cambio de contexto se prueba sin reescribir la identidad primaria (`stockarmobile/company_memberships.py`; `tests/test_company_memberships.py`).
- Resolución de sucursal comprueba empresa activa y asignaciones; hay pruebas de aislamiento seleccionadas (`stockarmobile/branch_context.py`; `tests/test_multibranch_hardening.py`).
- SEC-005 y las exportaciones específicas de reportes tienen las protecciones y pruebas indicadas en SEC-025/026.
- El flujo fiscal inspeccionado registra `pending` antes de llamar y conserva `unknown` ante resultados ambiguos, evitando reintentos automáticos inseguros (`services/fiscal/authorization_service.py:992-1130`). Es una observación estática, no certificación de ARCA.
- Existen CI y pruebas dedicadas a PostgreSQL, concurrencia, recuperación y dependencias; su existencia no implica que se hayan ejecutado en esta pasada.

## Matriz de cobertura y pendientes

| Área solicitada | Estado de esta revisión | Pendiente principal |
|---|---|---|
| Arquitectura y configuración | Parcial | Inventario completo de dependencias entre módulos y despliegues |
| Autenticación, usuarios y membresías | Parcial; pruebas seleccionadas | Todas las transiciones, sesiones y revocaciones |
| Roles y permisos | Parcial | Clasificar cada endpoint y método, incluidos guards propios |
| Empresa, sucursal y depósitos | Parcial; reproducciones sintéticas | Relaciones anidadas y todos los caminos por depósito |
| API, formularios y CSRF | Parcial | Excepciones CSRF, validaciones y pruebas negativas por ruta |
| Excel, CSV y PDF | Parcial | Todos los exportadores/importadores, lectores y formatos |
| Clientes, productos y proveedores | Parcial | Todo CRUD, adjuntos, referencias y cargas |
| Ventas, compras y presupuestos | Parcial | Transiciones, devoluciones, concurrencia e invariantes |
| Entregas y movimientos | Parcial; 27 pruebas de retiro IA | Concurrencia PostgreSQL y otros tipos de entrega |
| Caja y movimientos | Parcial | Conciliación de todos los métodos y rendimiento |
| Mayoristas | Parcial; umbral reproducido | Importación, reglas y todos los descuentos combinados |
| IA y WhatsApp | Parcial | Cada herramienta, contexto y proceso asíncrono |
| Auditoría y transacciones | Parcial | Fallos de commit y auditoría en cada operación crítica |
| Rendimiento y SQL | Lectura focalizada | Medición real de consultas, memoria y volúmenes |
| Tareas programadas y backups | Parcial; colisión simulada | Fallos, concurrencia y restauración integral |
| Migraciones y esquema | Parcial; lectura seleccionada | Todas las revisiones, upgrades/downgrades en base desechable |
| ARCA | Solo lectura focalizada | Todas las variantes y pruebas autorizadas en entorno separado |
| Integraciones externas | Parcial; sin llamadas | Estados, reintentos e idempotencia de cada proveedor |
| Dependencias y mantenimiento | Manifiesto y CI examinados | Resolver versiones y revisar resultados CI reales |
| Pruebas y preparación productiva | Parcial | Cobertura completa, PostgreSQL, navegador y recuperación |

## Validaciones realizadas

- `python -m pytest tests/test_quote_item_pickup.py -q`: **27 aprobadas**.
- `python -m pytest -q tests/test_company_memberships.py tests/test_multibranch_hardening.py tests/test_security_regressions.py::test_report_client_exports_keep_formula_like_user_values_literal`: **15 aprobadas**.
- Reproducciones sintéticas independientes: búsqueda sin permiso y con otra sucursal; pago interno de proveedor en otra sucursal; edición de compra con pago superior al total y cancelación; umbral mayorista cero; aceptación de costos no finitos; exportaciones de clientes, ventas, compras, mayoristas y caja; colisión de backup con reloj, almacenamiento temporal y sesión simulados. Las pruebas de sucursal habilitaron la característica mediante un mock. Los POST usaron los fixtures de prueba con CSRF deshabilitado; no evalúan CSRF.
- En la etapa anterior se ejecutó una suite general con **1585 aprobadas, 4 omitidas, 2 deseleccionadas**; se excluyeron cuatro archivos y dos pruebas de migraciones. Las cuatro omisiones requerían PostgreSQL. Esa suite **no se repitió en esta auditoría** y precedió al último ajuste local de la prueba.
- No se ejecutaron migraciones, benchmarks, ARCA ni operaciones de Mercado Pago. Las bases SQLite temporales creadas para las reproducciones se eliminaron al finalizar.

## Preparación para producción

No es posible declarar el producto técnicamente preparado o no preparado en su totalidad a partir de esta cobertura parcial. Los P1 pendientes, en especial búsqueda, recuperación de backups y consistencia de compras, requieren resolución o aceptación documentada antes de considerar un lanzamiento. Se necesitan pruebas completas en entornos aislados, PostgreSQL, recuperación y verificación de políticas de autorización, además de revisar las áreas pendientes de la matriz.

## Actualización: seguridad offline y estado de validación

Esta sección actualiza el estado del trabajo offline posterior a la revisión histórica anterior; no reemplaza ni invalida los hallazgos de otras áreas del inventario.

### Estado de los problemas offline

- **SEC-001 / búsqueda:** el servidor rechaza solicitudes sin el contexto vigente de usuario, empresa, sucursal y versión. La interfaz invalida respuestas que ya no correspondan a la búsqueda o identidad actuales. El Service Worker nuevo no sirve snapshots de búsqueda y avisa a clientes antiguos para que guarden su trabajo y actualicen manualmente. No se fuerza una recarga. Una respuesta que ya fue entregada a una página antigua no puede revocarse retroactivamente; esa página puede seguir mostrando contenido hasta que el usuario actualice o navegue.
- **Identidad y sucursal:** snapshots y estados actuales se verifican y aíslan por usuario, empresa y sucursal; `/ventas/api/recent` identifica la sucursal en la respuesta. Los registros históricos con identidad incompleta no se reproducen. Los que conservan usuario y empresa verificables pueden recuperar el cuerpo original solo bajo esa misma identidad, mediante acción explícita; una sucursal ausente se muestra como ausente y no se asigna a la activa.
- **Cola y conciliación:** la interfaz distingue pendiente, envío interrumpido/resultado incierto, confirmado por servidor y revisión manual local. Una revisión local no se presenta como confirmación. Solo la creación de clientes tiene verificación de ledger e idempotencia de servidor habilitada para reconciliar/reintentar con la misma clave. Entradas sin origen verificable muestran únicamente que existen y no revelan cuerpo ni destino; no se asignan a otra cuenta y no tienen recuperación automática. Para el contenido de estas entradas se requiere un procedimiento de soporte desde la cuenta original, si la identidad puede verificarse.
- **Idempotencia:** `/clientes/add` y `/clientes/post` comparten una clave y una huella que incluyen empresa, usuario, sucursal, método, destino canónico y contenido normalizado; la creación y el registro se confirman en la transacción del servidor. Mismo contenido devuelve el registro original y una clave reutilizada con distinto contenido se rechaza. Los productos, importaciones, ediciones, eliminaciones y demás destinos sin garantía transaccional demostrada permanecen en atención/cuarentena y no se reenvían automáticamente.
- **Versiones del Service Worker:** la caché activa usa `stockarmobile-pwa-v23-20261221-2`. La instalación precarga en su propia caché y falla sin activar la versión nueva si la precarga no termina. La activación conserva cachés anteriores y no elimina stores ni colas comerciales. No se fuerza la recarga de páginas.
- **Borradores:** las claves son estables por pestaña, usuario, empresa, sucursal, ruta y formulario; se actualiza el registro existente. La escritura solo se anuncia después de `tx.oncomplete`; fallos se muestran como fallos. El guardado es opt-in, excluye nombres de campos sensibles conocidos, conserva metadatos/bytes de archivos y avisa si la restauración es parcial. Los borradores siguen en almacenamiento local sin cifrado; el filtro por nombre no detecta secretos introducidos en campos arbitrarios ni dentro de archivos. La retención de 90 días requiere revisión manual y no borra datos automáticamente.
- **Ámbito protegido:** no se modificaron controladores, servicios, modelos ni reglas de Mercado Pago, compras/pagos a proveedores, ARCA o backups/restauraciones en esta continuación. No se añadió reintento/idempotencia a esos flujos; las operaciones protegidas inciertas no se reenvían automáticamente.

### Migraciones y pruebas de esta actualización

- La inspección de `ScriptDirectory` encontró una sola cabeza, `20261220_01_offline_client`, cuyo padre es `20261215_04_fiscal_preflight`. La migración nueva es aditiva (`offline_client_creations`) y su downgrade rechaza eliminar una tabla no vacía. Esto describe el grafo del repositorio, no el estado de ninguna base; no se aplicó migración.
- Suite completa, después de actualizar los fixtures de caché/identidad: `python -m pytest -q`, con Node/Playwright y Chromium configurados: **1671 aprobadas, 5 omitidas, 502 advertencias** (849,30 s). Los tests de búsqueda y transición real v20 se ejecutaron con Chromium. La suite terminó correctamente; las omisiones no equivalen a pruebas aprobadas.
- Regresiones dirigidas de fixtures de identidad/activación: **9 aprobadas**.
- Prueba independiente real de Chromium para cola offline: **aprobada**; ejercitó cuarentena, cambio de identidad, dos pestañas, bytes, reinicio y conservación de cola.
- PostgreSQL no estuvo disponible: `DATABASE_URL` no estaba definido y `pg_isready` no estaba instalado. Por lo tanto, no se verificaron concurrencia, transacciones ni migración contra PostgreSQL. No se ejecutó ninguna migración real.

### Riesgos residuales y preparación

No está aprobado para producción. La suite general y Chromium no sustituyen PostgreSQL, dispositivos físicos ni matrices de navegadores antiguos. Una página obsoleta no puede borrar un resultado ya recibido; las entradas sin identidad verificable no pueden recuperarse de forma segura por la interfaz; y la idempotencia automática sigue limitada a creación de clientes. Los borradores son datos locales legibles por quien controle el perfil del navegador. Antes de producción se requiere probar la migración y concurrencia en PostgreSQL desechable, revisar los cinco skips con sus razones, completar pruebas en móviles soportados y definir un procedimiento humano auditado para datos históricos sin identidad.

## Continuación del 21 de diciembre de 2026: revisión y correcciones adicionales

Esta sección prevalece sobre la actualización offline anterior cuando los resultados difieren. Se conservó la rama `fix/phase2-security-isolation-20261220`, sus cuatro commits locales y el trabajo sin seguimiento. No se hicieron commits, push, PR, despliegues ni migraciones reales.

| Observación | Estado | Archivos y cambio | Verificación y límites |
|---|---|---|---|
| Recuperación de borrador desde una pestaña con sesión anterior | CORREGIDA PARCIALMENTE | `static/assets/js/offline-drafts.js`: verifica usuario, empresa y sucursal con `/api/offline/identity` antes de listar, restaurar o borrar; invalida el contexto con el canal de cambio. Sin conexión conserva los datos, pero no permite recuperar hasta verificar. | Chromium real: cambio de sucursal entre pestañas y desconexión aprobados. No se ha demostrado aislamiento ante acceso local al perfil ni contra cambios de sesión invisibles para una página ya desconectada. |
| Borradores activos confundidos con históricos de otra pestaña | CORREGIDA Y VERIFICADA | `static/assets/js/offline-drafts.js`: no archiva como históricos los identificadores actuales `draft:`; conserva la migración de la versión 1. | Chromium con dos pestañas reales: dos borradores independientes conservados; migración de históricos y restauración probadas. |
| Retiro de consentimiento y eventos del panel | CORREGIDA Y VERIFICADA | `static/assets/js/offline-drafts.js`: cancelar consentimiento detiene el guardado programado; los controles del panel no se tratan como cambios de datos comerciales. | Chromium: se comprueba que un cambio programado no sustituye el borrador anterior tras retirar el consentimiento. Una transacción iniciada antes del retiro puede terminar. |
| Persistencia y errores | CORREGIDA PARCIALMENTE | `offline-drafts.js` mantiene confirmación por `tx.oncomplete` y aviso antes de salir si hay datos pendientes. | Chromium: transacción abortada y advertencia de salida probadas. Cuota real agotada, cierre abrupto de sistema y navegadores antiguos siguen sin probarse. |
| SEC-001 y clientes antiguos | CORREGIDA PARCIALMENTE | `app.py`, `services/search_service.py`, `templates/base_master.html`, `static/service-worker.js`: permisos/contexto, invalidación y aviso de actualización sin recarga forzada. | Chromium y fixtures Flask: búsqueda en curso, v20 real, worker anterior y cambio de sucursal. Una respuesta ya entregada a una página antigua no puede revocarse; no se certifican todos los dispositivos ni todas las categorías para todas las políticas. |
| Cola, identidad y resultados inciertos | CORREGIDA PARCIALMENTE | `static/service-worker.js`, `offline-manager-core.js`: conserva registros, comprueba identidad y mantiene en revisión las operaciones no verificadas; los estados locales no se presentan como confirmación de servidor. | Chromium aislado con dos pestañas, interrupción, bytes y cambio de identidad; no equivale a certificar todos los escenarios de navegador o dispositivo. |
| Idempotencia de alta de clientes | CORREGIDA PARCIALMENTE | `clients.py`, `app.py`, `migrations/versions/20261220_01_offline_client_creation.py`: registro y efecto en una transacción, con clave y huella ligadas a identidad y contenido. | 9 pruebas en PostgreSQL 16 desechable, incluidas solicitudes concurrentes, conflictos y ejecución directa de upgrade/downgrade en `pg_temp`; no se ejecutó la cadena de migraciones ni se conoce el estado de producción. |
| Otros destinos sin idempotencia comprobada | PENDIENTE POR RIESGO TÉCNICO | `static/service-worker.js`: productos, importaciones, ediciones, eliminaciones y operaciones protegidas permanecen sin reenvío automático verificable. | Las regresiones de cola verifican el bloqueo en los casos ejercitados. Completar garantías transaccionales y reconciliación exige trabajo específico por destino; no se debe habilitar replay por la sola presencia de UUID. |
| Operaciones históricas sin identidad completa | PENDIENTE POR RIESGO TÉCNICO | `offline-manager-core.js`, `static/service-worker.js`: no se asigna identidad ni se reenvían; solo se informa su existencia si faltan usuario o empresa. | No hay procedimiento automático seguro para atribuirlas o exponer sus bytes; conservar el perfil y requerir verificación humana del origen. No se cuenta con auditoría de servidor para esa recuperación. |
| Datos personales o secretos en borradores | PENDIENTE POR RIESGO TÉCNICO | `offline-drafts.js`: consentimiento explícito, advertencia de almacenamiento sin cifrar y exclusión por nombre/tipo/autocomplete. | No existe gestión segura de claves; el filtro no identifica secretos en campos arbitrarios ni contenido de archivos. No usar equipos compartidos ni guardar datos sensibles; controles de acceso locales del navegador no son aislamiento criptográfico. |
| Instalación y caché PWA | CORREGIDA PARCIALMENTE | `static/service-worker.js`, `offline-manager.js`, `base_master.html`: caché nueva `stockarmobile-pwa-v24-20261221-drafts-3` y URLs versionadas sin borrar cachés ni colas previas. | Instalación, actualización y fallas de instalación probadas con Chromium y fixtures; ocupación persistente por cachés históricas requiere gestión futura segura. |
| Compatibilidad móvil y cuota | PENDIENTE POR LIMITACIÓN DEL ENTORNO | No se cambiaron módulos protegidos para intentar cubrir estos casos. | En Chromium con emulación Pixel 7, el test de interfaz no terminó: intentó pulsar el pie de una barra lateral fuera del viewport sin abrirla previamente. No demuestra un defecto del producto ni una prueba aprobada. No se probaron dispositivos físicos, cuota realmente agotada ni una matriz de navegadores móviles. |

### Otros hallazgos del inventario histórico

Estos hallazgos no se declaran resueltos por las pruebas offline. Las ubicaciones y evidencias originales permanecen en sus apartados numerados:

| Hallazgos | Estado | Alcance de esta continuación |
|---|---|---|
| SEC-002 a SEC-007, SEC-011, SEC-015, SEC-018, SEC-019 | PENDIENTE POR RIESGO TÉCNICO | Backups, compras, pagos a proveedores o Mercado Pago protegidos: no se modificaron sus procesos ni se repitieron sus reproducciones específicas. |
| SEC-008, SEC-014, SEC-016, SEC-017 | PENDIENTE POR RIESGO TÉCNICO | Precios o transacciones de venta/caja con posible impacto en checkout: no se cambió su comportamiento ni se validó una corrección. |
| SEC-009, SEC-010, SEC-012, SEC-013 | PENDIENTE POR RIESGO TÉCNICO | Exportaciones independientes de clientes, ventas, mayoristas y caja: no se implementaron ni verificaron sus correcciones en esta continuación. Son tareas de código pendientes, no una limitación demostrada del entorno. |
| SEC-020 a SEC-024 | PENDIENTE POR RIESGO TÉCNICO | Dependencias, interpretación de CSV y políticas de permisos/soporte/reportes: no se modificaron ni se verificaron nuevas políticas. |
| SEC-025 a SEC-027 | CORREGIDA PARCIALMENTE | Se conservan las correcciones anteriores en sus alcances y pruebas históricas; no se amplió la cobertura completa. |
| SEC-028 | CORREGIDA PARCIALMENTE | Se añadieron pruebas PostgreSQL aisladas y Chromium, sin certificar paridad completa de entornos, migraciones, CSRF, dispositivos ni restauración. |

### PostgreSQL y migraciones

Se examinó el grafo completo mediante `ScriptDirectory.walk_revisions()`: 109 revisiones, una base `20260712_01` y una cabeza `20261220_01_offline_client`, cuyo padre es `20261215_04_fiscal_preflight`. La tabla nueva tiene unicidad `(company_id, request_key)` y el downgrade bloquea la eliminación si no está vacía.

Se usaron contenedores PostgreSQL 16 temporales, ligados exclusivamente a `127.0.0.1`, con datos ficticios. Se ejecutaron 9 pruebas seleccionadas de alta offline y 4 pruebas adicionales de concurrencia/carga multiempresa: **13 aprobadas**. El test de migración invocó únicamente la revisión offline sobre `pg_temp`; no ejecutó la migración fiscal ni verificó upgrade/downgrade de la cadena completa. Ambos contenedores temporales se detuvieron. Las pruebas PostgreSQL de compras usaron datos desechables y no realizaron pagos ni efectos externos.

### Suite y advertencias finales

- Después de la última modificación de código, `python -m pytest -q -ra` con Chromium disponible: **1671 aprobadas, 5 omitidas, 502 advertencias**, 859,68 segundos.
- Omisiones SQLite: una concurrencia de alta de clientes, tres pruebas de concurrencia transaccional y una prueba de carga multiempresa requerían PostgreSQL. Las cinco se ejecutaron aparte con PostgreSQL 16 desechable y aprobaron, dentro de los dos grupos de 9 y 4 pruebas arriba indicados.
- Las regresiones dirigidas Chromium de búsqueda, worker v20 y actualización: **3 aprobadas**; la prueba independiente de cola en Chromium aprobó con un servidor fixture. La emulación Pixel 7 **no terminó** por el acceso a la barra lateral mencionado arriba.
- La primera suite de esta continuación tuvo **1 fallo, 1670 aprobadas y 5 omitidas**: la prueba de cambio de sucursal expiró. Se añadió invalidación entre pestañas y se repitieron la prueba y la suite completas; no se eliminó ni deshabilitó la prueba.
- Las 502 advertencias incluyen `DeprecationWarning` (por ejemplo, `datetime.utcnow` y opciones de WTForms), `LegacyAPIWarning` de SQLAlchemy y tres fuentes de `SAWarning` en el reporte anterior, incluida una sustitución de identidad durante un test de backups. No se ocultaron ni corrigieron fuera de alcance; requieren seguimiento independiente. No se desprende de una suite aprobada que todos sus efectos sean inocuos.
- `node --check` de los scripts y `git diff --check`: aprobados. No se probó cuota físicamente agotada ni cierre abrupto del sistema operativo.

### Uso y recuperación

1. Para recuperar un borrador, iniciar sesión con el usuario, empresa y sucursal originales, conectar el dispositivo, aceptar expresamente el almacenamiento local y seleccionar **Recuperar**. Sin conexión no se verifica la identidad y no se restauran datos.
2. No limpiar IndexedDB ni cerrar cuentas/dispositivos con operaciones sin conciliar. Desde la identidad original, consultar **Revisar operaciones conservadas**; verificar el ledger cuando esté disponible y distinguir confirmación del servidor de revisión manual local.
3. Las entradas sin origen verificable no se muestran ni reenvían: conservar el perfil y requerir soporte con evidencia externa del origen. No asignarlas a la identidad actual por su sola presencia.
4. No usar borradores para secretos ni en dispositivos compartidos. La exclusión por nombre es incompleta; los archivos y datos personales son legibles para quien controle el perfil local.

### Estado de archivos

Cambios rastreados existentes o de esta continuación: `SECURITY-REVIEW.md`, `app.py`, `clients.py`, `services/search_service.py`, `static/assets/js/offline-manager-core.js`, `static/assets/js/offline-manager.js`, `static/service-worker.js`, `templates/base_master.html`, `templates/clientes/form.html`, `templates/clientes/index.html`, `templates/productos/index.html`, `tests/test_audit_regressions.py`, `tests/test_branch_transfer_batch.py`, `tests/test_quote_item_pickup.py` y `tests/test_smoke.py`.

Sin seguimiento: `.vscode/`, `AUDITORIA_DE_DESTINOS_OFFLINE_STOCKARMOBILE.md`, este informe, `PLAN_Y_IMPLEMENTACION_OFFLINE_SEGURA_STOCKARMOBILE.md`, `migrations/versions/20261220_01_offline_client_creation.py`, `static/assets/js/offline-drafts.js`, `tests/legacy_update_browser.cjs`, `tests/new_page_v20_worker_browser.cjs`, `tests/offline_worker_browser.cjs`, `tests/search_interface_browser.cjs` y `tests/test_global_search_security.py`. Los cambios heredados no fueron descartados.

## Cierre acotado: privacidad offline y cuarentena

Este apartado prevalece sobre las descripciones anteriores cuando difieren. No es aprobación para producción.

| Observación | Estado | Cambio y verificación |
|---|---|---|
| Nuevos borradores con datos personales, secretos o archivos | BLOQUEADA DE FORMA SEGURA en páginas con el nuevo script; CORREGIDA PARCIALMENTE para instalaciones existentes | `static/assets/js/offline-drafts.js` dejó de escribir todos los borradores nuevos de los formularios compatibles: no hay gestión segura de claves ni forma fiable de detectar secretos en texto libre o archivos. Chromium comprobó que dos pestañas no crean registros y que un archivo nuevo no se guarda. Esta medida también impide guardar datos no sensibles; el formulario avisa y señala los cambios no guardados. Las páginas antiguas ya abiertas pueden seguir ejecutando el código anterior hasta actualizarse; no se fuerzan recargas. |
| Borradores anteriores | CORREGIDA PARCIALMENTE | Se conservan sin migrarlos ni sobrescribirlos y se listan tras verificar usuario, empresa y sucursal en el servidor. La consulta requiere consentimiento; restaurar puede ser parcial y no restaura controles de contraseña ni códigos de un solo uso. Chromium verificó registros antiguos, bytes y metadatos de un archivo, restauración parcial, cambio de sucursal, desconexión y aborto de eliminación. Los datos históricos siguen sin cifrar. |
| Aviso antes de abandonar | CORREGIDA PARCIALMENTE | El navegador recibe `beforeunload` cuando hay cambios; Chromium comprobó el evento. El navegador o sistema puede no mostrarlo, especialmente en móvil, y una interrupción puede perder los datos no guardados. No constituye un borrador ni confirma un envío. |
| Cola sin identidad o sucursal verificable | BLOQUEADA DE FORMA SEGURA; recuperación administrativa PENDIENTE POR RIESGO TÉCNICO | `static/service-worker.js` conserva los cuerpos, no los reenvía ni los muestra o descarga desde la interfaz, aunque coincidan usuario y empresa sin sucursal. La interfaz solo informa un contador genérico. Chromium verificó rechazo de descarga y conservación exacta de bytes. No existe procedimiento administrativo con autorización, atribución y auditoría verificables; no se implementó uno ficticio. |
| Productos, importaciones, ediciones y eliminaciones sin idempotencia demostrada | BLOQUEADA DE FORMA SEGURA para reenvío automático; PENDIENTE POR RIESGO TÉCNICO para sincronización | `static/service-worker.js` conserva los intentos inciertos para revisión sin replay automático. La interfaz explica que requieren conexión y conciliación. No son operaciones confirmadas ni se garantiza que su primer intento no haya llegado al servidor. |
| Alta idempotente de cliente y conciliación | CORREGIDA PARCIALMENTE | Se conserva el protocolo anterior: verificación del ledger y acción explícita antes de un reintento permitido. No se extendió la garantía a otros destinos. Una revisión local no es confirmación del servidor. Las pruebas PostgreSQL documentadas anteriormente no se repitieron en esta continuación. |
| Estado de cola | CORREGIDA Y VERIFICADA en los casos probados | `static/assets/js/offline-manager-core.js` ya no promete sincronización al reconectar si falta advertencia; distingue pendientes/revisión de estado desconocido. `static/service-worker.js` aclara que fallar al publicar el estado no programa ni autoriza reenvíos. Chromium verificó el mensaje de respaldo y la interfaz de cuarentena; la prueba dirigida cubrió también conexión y reconexión. |
| Actualización PWA y SEC-001 | CORREGIDA PARCIALMENTE | Caché nueva `stockarmobile-pwa-v25-20261222-draft-privacy-1` y URLs versionadas; no se borran colas ni cachés anteriores ni se fuerza recarga. Chromium probó instalación interrumpida y actualización; las pruebas previas de v20 siguen siendo históricas. Una página antigua puede seguir mostrando datos ya entregados o ejecutando código anterior: no puede revocarse retroactivamente. Antes de actualizar, preservar manualmente los datos no enviados. |
| Dispositivos antiguos, móviles y cuota real | PENDIENTE POR LIMITACIÓN DEL ENTORNO | No se probaron dispositivos físicos ni cuota realmente agotada en esta continuación. La emulación Pixel 7 anterior no terminó. Los navegadores antiguos pueden carecer de funciones necesarias o no mostrar el aviso de salida; no se certifica compatibilidad universal. |

### Recuperación y límites

1. No limpiar IndexedDB ni el perfil del navegador mientras existan operaciones pendientes o datos históricos necesarios. La cuarentena conserva solicitudes completas, incluidos posibles datos personales, archivos y cabeceras; no está cifrada frente a quien controle el perfil local.
2. Con la identidad original y conexión, consultar la cuarentena y verificar el servidor antes de actuar. El estado local «revisada» no prueba que una operación se haya ejecutado. Para entradas sin identidad completa no hay recuperación administrativa segura disponible; conservar el dispositivo y la evidencia externa, sin atribuir ni reenviar la operación.
3. Para consultar borradores antiguos, conectarse con usuario, empresa y sucursal originales y aceptar su consulta. Verificar los campos restaurados; si faltan archivos o controles se informa restauración parcial. La eliminación es una decisión explícita y no demuestra una operación comercial.
4. Los formularios actuales **no crean borradores nuevos**. Antes de cerrar o actualizar, completar el envío conectado o conservar manualmente la información en un medio apropiado; una operación en cuarentena no equivale a guardado comercial. En equipos compartidos no se garantiza la confidencialidad del almacenamiento anterior.
5. Una página anterior puede continuar usando su política de borradores anterior hasta cerrarse o actualizarse. No cerrarla forzosamente: preservar primero sus datos y luego actualizar voluntariamente.

### Alcance y validaciones de esta continuación

- Cambios acotados a `static/assets/js/offline-drafts.js`, `static/assets/js/offline-manager-core.js`, `static/assets/js/offline-manager.js`, `static/service-worker.js`, `templates/base_master.html`, `tests/search_interface_browser.cjs`, `tests/offline_worker_browser.cjs`, `tests/test_global_search_security.py`, `tests/test_branch_transfer_batch.py` y los dos informes. Los demás cambios existentes se conservaron.
- Suite dirigida de búsqueda y sucursales: **89 aprobadas y 1 omitida**, con 10 advertencias WTForms; la omitida requiere PostgreSQL. Luego del último ajuste de interfaz, pruebas dirigidas de estado y Chromium: **2 aprobadas**, 10 advertencias WTForms. `node tests/offline_worker_browser.cjs` con Chromium real: **aprobado**.
- Suite general posterior a la última modificación de código, `python -m pytest -q -ra` con Chromium configurado: **1671 aprobadas, 5 omitidas, 502 advertencias**, 831 segundos. Se interrumpió una ejecución anterior porque se ajustó un mensaje de estado; no se cuenta como suite aprobada.
- Omisiones: una prueba de concurrencia de alta de clientes, tres pruebas de concurrencia transaccional y una prueba de capacidad multiempresa requieren PostgreSQL. Sus resultados previos en PostgreSQL desechable están documentados arriba; no son ejecuciones nuevas.
- Advertencias: `DeprecationWarning` (incluidos WTForms y `datetime.utcnow`), `LegacyAPIWarning` de SQLAlchemy y tres fuentes `SAWarning`: dos coerciones de subconsultas y una sustitución de identidad durante una prueba de backups. No se ocultaron ni corrigieron fuera de alcance; requieren seguimiento independiente y no se presume que sean inocuas.
- `node --check` de los cuatro scripts modificados y dos pruebas de navegador, y `git diff --check`: aprobados.
- PostgreSQL 16 desechable y migración: se reutilizan exclusivamente los resultados históricos de 9 + 4 pruebas anteriores, sin nueva ejecución ni migración real. No se ejecutó la cadena fiscal ni se verificó el estado de producción.
- No se modificaron controladores, modelos, servicios o migraciones de Mercado Pago, compras, pagos a proveedores, ARCA ni backups. El Service Worker y la interfaz son compartidos: no puede descartarse toda regresión indirecta en procesos protegidos.
- Siguen pendientes los hallazgos independientes y protegidos indicados en las tablas anteriores, incluidas exportaciones SEC-009/010/012/013. No se califican como validados externamente ni quedan resueltos por bloquear la cola.
- No se realizó commit, push, merge, PR, despliegue ni migración real.

## Validación final de preproducción — 2026-12-21 UTC

**Decisión: NO-GO.** Esta sección no modifica ni sustituye los antecedentes. Las pruebas nuevas de esta validación usan datos sintéticos, PostgreSQL descartable y navegadores de prueba; no prueban proveedores reales.

| Área | Resultado | Evidencia | ¿Bloquea producción? |
|---|---|---|---|
| Seguridad multiempresa | APROBADA CON LIMITACIONES | Pruebas de membresía y aislamiento; cobertura no exhaustiva. | Sí, junto con pendientes esenciales. |
| Permisos y sucursales | RECHAZADA POR RIESGO | Progreso entre sucursales reproducido en Chromium con fixture. | Sí |
| PWA y Service Worker | RECHAZADA POR RIESGO | Respuesta protegida ante fallo de metadatos; páginas antiguas y formularios sin garantía universal. | Sí |
| Cola offline | RECHAZADA POR RIESGO | No hay replay inseguro automático en los casos probados; fuga de estado entre sucursales. | Sí |
| PostgreSQL | APROBADA CON LIMITACIONES | 13 pruebas nuevas aisladas; el esquema de despliegue no está validado. | Sí, hasta validar migraciones. |
| Migraciones | BLOQUEADA POR DEPENDENCIA | La cadena alcanza revisiones fiscales protegidas que no se ejecutaron. | Sí |
| Android físico | PENDIENTE EXTERNO | Sin ADB ni dispositivo disponible. | Sí |
| Mercado Pago | RECHAZADA POR RIESGO; solo no regresión | No se modificó su controlador aquí; el worker compartido afecta una respuesta QR simulada. | Sí |
| ARCA | BLOQUEADA POR DEPENDENCIA; solo no regresión | No se ejecutó ni modificó la cadena fiscal. | Sí |
| Backups | RECHAZADA POR RIESGO; solo no regresión | SEC-002/005 de este informe pendientes; no se modificó el servicio aquí. | Sí |
| Compras y proveedores | RECHAZADA POR RIESGO; solo no regresión | Cambio preexistente desde `main`, SEC-004 anterior y efecto simulado del worker. | Sí |

### Hallazgos determinantes

| # | Severity | File | Lines | Vulnerability | Confidence |
|---|----------|------|-------|---------------|------------|
| 1 | 🟠 HIGH | `static/service-worker.js` | 935-960 | Un fallo al actualizar metadatos locales puede sustituir una respuesta HTTP exitosa de compra o QR por 202/409, dejando incierto el resultado para el usuario. | 10/10 en el ensayo sintético |
| 2 | 🟡 MEDIUM | `static/service-worker.js` | 266-280 | El progreso de sincronización de una sucursal se muestra en otra para el mismo usuario y empresa. | 10/10 en Chromium con fixture |
| 3 | 🟡 MEDIUM | `services/client_excel_service.py` | 541-577 | El XLSX independiente de clientes aún serializa texto como fórmula. | 10/10 |

1. **Respuesta exitosa y fallo de metadatos:** `queueWhenOffline` captura conjuntamente fallos de red y, para rutas protegidas, fallos posteriores de `updateMeta`. Un ensayo Node con `fetch` sintético HTTP 200 y fallo de metadatos devolvió HTTP 202 y cuarentena para `/compras/` con cabeceras de identidad, y HTTP 409 para `/ventas/api/mp-qr/create` sin dichas cabeceras, como en la interfaz QR. No hubo pago ni compra real y no se probó un commit real del proveedor. El reenvío automático permanece bloqueado, pero un usuario podría interpretar erróneamente el resultado o volver a intentar. El mismo patrón de captura existe en `origin/main`; no se atribuye como cambio introducido por esta validación. La corrección mínima a evaluar, con autorización específica por afectar un recurso compartido, es separar el tratamiento de un fallo de metadatos de una respuesta de red ya recibida y devolver la respuesta original, sin habilitar replay; requiere pruebas con respuestas, redirecciones y fallos reales simulados.
2. **Progreso entre sucursales:** `getQueueStatus` compara el estado activo con `sameOfflineIdentity`, que omite la sucursal. En Chromium real, dos pestañas compartieron un perfil de prueba; se insertó una entrada sintética en el estado que sigue a una autorización de reintento, se mantuvo su envío en curso y se cambió la identidad de sucursal A a B. B recibió `syncing=true` y el tipo `post_clientes` de A, pese a no tener pendientes propios. Se demuestra exposición de estado/tipo y contadores, no del cuerpo ni acceso entre usuarios o empresas. El servidor y la entrada eran fixtures; no se ejecutó una operación comercial. La corrección mínima propuesta es comparar también sucursal al seleccionar `visibleSync`, con regresión de dos pestañas y cambio durante el envío. No se modificó código en esta validación.
3. **Exportación independiente:** `create_workbook` con un cliente sintético cuyo nombre es `=1+1` produjo una celda B2 `data_type=f` al leerla con OpenPyXL. No se abrió ni ejecutó en una aplicación de planillas. La prueba positiva de `reports.py` no corrige este exportador. Permanecen los demás hallazgos independientes de fórmulas indicados previamente.

### Comparación de línea base y áreas protegidas

- Rama `fix/phase2-security-isolation-20261220`, HEAD `2cf6c28d3e1a53055958895fa03fb38319001d03`, cuatro commits locales sobre `origin/fix/phase2-security-isolation-20261220` (`7ad6d7c1`). Se examinó el diff rastreado completo, los archivos relevantes sin seguimiento y los commits locales; no se sustituyeron por GitHub.
- Frente al upstream de la rama no hay cambios directos en controladores, modelos, servicios o migraciones específicos de Mercado Pago, ARCA, compras, pagos a proveedores o backups. **Frente a `origin/main` sí existe un cambio previo en `purchases.py`**, introducido por `7efa567a`: usa la sucursal resuelta para la empresa en alta, consulta, edición e importación. Se conserva; no se presume accidental ni se afirma que compras esté intacto respecto de `main`. `stockarmobile/branch_context.py` también cambió en ese commit.
- El Service Worker compartido cambió respecto de la línea base: operaciones sin idempotencia, incluidas rutas de compras y QR alcanzadas por el worker, pasan a cuarentena en vez de replay automático. Por ello no puede afirmarse ausencia de cambio indirecto en áreas protegidas. Se propone revisar con sus responsables el cambio preexistente y el fallo de respuesta anterior, sin revertirlos ni habilitar reintentos inseguros.
- Los hallazgos anteriores de prioridad alta SEC-002/004 de este informe y otros riesgos protegidos siguen pendientes; sus reproducciones anteriores no se ejecutaron nuevamente. No se certifican efectos fiscales, comerciales o externos por comparar archivos. Los identificadores SEC no coinciden necesariamente con los de `SECURITY-REVIEW.md`.

### PostgreSQL y migraciones

Se inspeccionó el grafo Alembic completo: **109 revisiones únicas**, una base `20260712_01`, una cabeza `20261220_01_offline_client`, tres bifurcaciones y tres merges, sin referencias faltantes ni dependencias adicionales declaradas. La revisión offline depende directamente de `20261215_04_fiscal_preflight`, contenida en `20261215_04_fiscal_preflight_test.py`. La ruta completa atraviesa la revisión fiscal `20261130_01_fiscal_gateway` y otras, incluida la dependencia fiscal directa: **no se ejecutaron ni omitieron silenciosamente esas revisiones y no se aprueba la cadena completa**.

En PostgreSQL **16.16** en un contenedor nuevo, sin volúmenes y publicado solo en `127.0.0.1`, se usaron bases `stockar_preprod_test` y `stockar_migration_test` separadas. Resultados nuevos:

- **8 pruebas aprobadas** de alta idempotente, conflictos, rollback y concurrencia; **4 aprobadas** de concurrencia comercial y carga multiempresa, todas con datos sintéticos.
- **1 prueba aprobada** de upgrade/downgrade directo de la revisión offline en `pg_temp`: un ledger no vacío impide el downgrade y uno vacío permite retirarlo.
- Ensayo directo adicional, dentro de una transacción que terminó en rollback: upgrade/downgrade de `20260712_01` con unicidad por empresa y de la revisión offline con restricción `(company_id, request_key)` y bloqueo de downgrade no vacío. Estas invocaciones directas de `upgrade`/`downgrade` **no ejecutan, marcan ni validan la cadena Alembic**.
- La base independiente de migración quedó sin tablas públicas tras el rollback. Se guardó el log y se detuvo y eliminó automáticamente únicamente el contenedor descartable creado. No se usaron bases, credenciales ni migraciones de producción.
- Un ensayo SQLite exclusivamente en memoria, retirando la tabla offline del esquema ficticio, confirmó que `POST /clientes/post` con las cabeceras idempotentes falla antes de crear el cliente. La interfaz actual envía esas cabeceras también en línea. **No se conoce el esquema de producción**: este resultado demuestra una dependencia de despliegue, no que la tabla falte allí.

### Android físico — PENDIENTE EXTERNO

No está instalado ADB, no existe `/dev/bus/usb`, no hay servidor ADB escuchando en el puerto local 5037 y `lsusb` no está disponible. No se identificó ni probó ningún dispositivo físico; Chromium de escritorio no sustituye esta prueba.

Lista concreta para un dispositivo y perfil **de prueba sin datos reales**, con cuentas y servicios simulados:

1. Registrar dispositivo, versión de Android, navegador y versión; entrar a una instancia aislada y comprobar pantalla, navegación táctil e instalación PWA.
2. Crear un formulario de prueba, verificar los avisos de datos no guardados y actualizar la PWA voluntariamente sin borrar el perfil ni forzar la recarga; comprobar versión antigua y nueva.
3. Probar desconexión y reconexión, búsqueda en curso y cambio entre dos usuarios, dos empresas y dos sucursales; repetir el cambio de sucursal durante una sincronización para verificar la corrección pendiente.
4. Crear operaciones sintéticas de prueba, revisar estados, cuarentena y recuperación permitida, verificar que no haya reenvíos sin garantía y comprobar persistencia tras reiniciar navegador/worker.
5. Ensayar IndexedDB y cuota únicamente en un perfil descartable, revisar archivos y errores, y comprobar que el formulario no se pierde sin aviso. No limpiar IndexedDB ni desinstalar una aplicación con datos pendientes. No ejecutar pagos, QR, compras o facturación reales.

### Evidencia y límites

- Pruebas dirigidas nuevas de membresías, sucursales, retiros y exportación de reportes: **42 aprobadas**. Prueba independiente de cola en Chromium: **aprobada**. Las reproducciones de progreso entre sucursales y de respuesta protegida **confirman riesgos**, no se contabilizan como correcciones.
- Nueva suite general, `pytest -q -ra`, posterior a todos los cambios de código: **1671 aprobadas, 5 omitidas, 502 advertencias**, 982,49 segundos. Se omitieron una prueba de concurrencia de alta de clientes, tres de concurrencia transaccional y una de capacidad, por requerir PostgreSQL; las cinco se ejecutaron aparte en el PostgreSQL descartable indicado arriba.
- Las advertencias incluyen `DeprecationWarning`, `LegacyAPIWarning` y tres fuentes `SAWarning`: dos coerciones de subconsultas y una sustitución de identidad durante un test de backups. No se ocultaron ni corrigieron, y la suite no demuestra que sean inocuas.
- `node --check` de scripts PWA y cuatro pruebas Chromium, y `git diff --check`: aprobados.
- Los registros reproducibles y los scripts de los ensayos están en el directorio de sesión `/home/codespace/.copilot/session-state/c98277ef-57c8-4341-a9ab-8f03b5372ca7/files/`, nombres `preproduction-*.log`, `preproduction_migration_probe.py`, `preproduction_missing_migration_probe.py`, `preproduction_branch_browser.cjs`, `preproduction_branch_status_probe.cjs` y `preproduction_protected_response_probe.cjs`. Son artefactos de sesión, no registros de producción.
- Para repetir el ensayo de migraciones se necesita otra instancia PostgreSQL descartable local y una base vacía independiente; actualizar el puerto ficticio del script al puerto asignado. No apuntarlo a una base real.
- Sin cambios de lógica o configuración durante esta validación; únicamente se actualizaron los dos informes. No se hizo commit, push, merge, PR, despliegue ni migración real.

## Correcciones autorizadas de los cinco hallazgos — 2026-12-22 UTC

| Hallazgo | Estado | Cambio y evidencia nueva | Limitación |
|---|---|---|---|
| Respuesta de compra/QR | CORREGIDA PARCIALMENTE | `static/service-worker.js` conserva el HTTP recibido si falla IndexedDB; `tests/offline_response_regression.cjs` y Chromium comprobaron respuesta y cuarentena. El POST no usa la caché en ese camino. Una ejecución anterior de `tests/offline_worker_browser.cjs` confirmó que la cola no reenvía automáticamente una compra iniciada sin conexión. | En el nuevo caso de pérdida de respuesta, Chromium entregó cuatro POST sintéticos idénticos al servidor antes de que el worker devolviera cuarentena; la regresión falla. El bloqueo de replay de IndexedDB no impide esos envíos de la capa de red ni los reintentos manuales. No existe aquí idempotencia ni consulta genérica verificable para compras/QR; resolverlo exige cambios de servidor fuera de las operaciones autorizadas. Una petición sin identidad tampoco queda registrada. |
| Colisión de backups | CORREGIDA PARCIALMENTE | `services/backup_service.py` publica archivos completos mediante enlace atómico sin sobrescritura, serializa creaciones manuales por empresa y difiere la eliminación de retención hasta commit, incluso con savepoints. Se probaron colisiones, fallos, rollback y dos creaciones concurrentes en PostgreSQL descartable. | Una interrupción o rollback posterior al flush puede dejar un archivo huérfano sin registro; se conserva en vez de eliminar un archivo potencialmente válido. Falta validar enlace y fsync en el almacenamiento real. La importación/restauración no fue modificada y conserva su propio camino de escritura anterior. |
| Compra con pagos superiores | CORREGIDA PARCIALMENTE | `purchases.py` rechaza el total inferior a los pagos principal y secundario antes de alterar stock; `stockarmobile/supplier_purchase_payments.py` toma el mismo bloqueo de compra para su POST. Cuatro casos HTTP y los dos órdenes de concurrencia en PostgreSQL aprobaron. | El bloqueo se comprobó en las rutas probadas, no en escrituras externas o futuras que no respeten el mismo protocolo. |
| Progreso entre sucursales | CORREGIDA Y VERIFICADA | `getQueueStatus` usa usuario, empresa y sucursal; `tests/offline_branch_progress_browser.cjs` verificó dos pestañas con una sincronización retenida en Chromium. | Una página antigua puede seguir mostrando información ya entregada y debe actualizarse voluntariamente. |
| Fórmulas XLSX de clientes | CORREGIDA Y VERIFICADA | `services/client_excel_service.py` marca cadenas como texto; 17 pruebas de `tests/test_client_excel.py` aprobaron, con prefijos, espacios y controles, y números conservados. | El serializador XML existente normaliza CR/CRLF a LF al reabrir; otros exportadores no están cubiertos. |

Pruebas adicionales: 33 aprobadas de backups en SQLite; 12 aprobadas de compras/concurrencia en PostgreSQL; 3 aprobadas específicamente para las dos carreras compra/pago y backups concurrentes; 6 aprobadas de retención/rollback en PostgreSQL; 9 aprobadas de multisucursal; 2 pruebas Chromium con Flask y datos ficticios aprobadas. `node --check` y `git diff --check` aprobaron. Los ensayos directos iniciales de dos scripts Chromium sin las variables de fixture fallaron; ejecutados mediante su fixture pytest, ambos aprobaron. Dos intentos de un ensayo combinado de reinicio Chromium excedieron el tiempo; el caso se trasladó a la prueba de cola existente y aprobó allí. No se usan estos fallos como evidencia positiva.

La primera ejecución de la prueba nueva de aislamiento de compra falló porque su mock no aceptaba `require_feature`; se corrigió el mock y se ejecutaron nuevamente los cinco casos de edición, todos aprobados, incluidos empresa y sucursal ajenas. Una invocación con un selector de pruebas incorrecto no seleccionó casos; se repitió el archivo multisucursal completo con nueve aprobados.

La primera invocación de pytest sin `PYTHONPATH=.` no pudo importar `app`; se repitió con la ruta correcta. La primera regresión XLSX tuvo tres fallos al exigir conservar CR/CRLF literalmente: el serializador XML instalado los normaliza a LF. La prueba se ajustó para comprobar explícitamente esa limitación preexistente, además de `data_type` y contenido normalizado; no se afirma conservación byte a byte de esos caracteres.

La suite detectó una prueba que dependía del helper retirado `isNonprotectedOfflineRequest`, ya que la corrección autorizada aplica la protección de respuesta también a rutas protegidas. Se actualizó esa regresión para verificar directamente que únicamente las altas idempotentes de clientes son candidatas a replay y que compras, QR y los demás destinos siguen bloqueados; seis pruebas offline dirigidas aprobaron después del ajuste. La ejecución que reportó el fallo no se considera aprobada.

Resultado de esa primera suite: **1 fallida, 1692 aprobadas, 11 omitidas y 501 advertencias** en 960,22 segundos. Dos ejecuciones posteriores se interrumpieron para ajustar el mensaje de resultado incierto y corregir el redondeo de compras; no se presentan como finales.

La suite definitiva `pytest -q -ra` terminó con **1698 aprobadas, 8 omitidas y 513 advertencias** en 908,83 segundos. Las ocho omisiones requieren PostgreSQL: seis pruebas de concurrencia transaccional, una de alta de cliente y una de capacidad. Las seis transaccionales se ejecutaron aparte en esta continuación; las otras dos tienen únicamente evidencia anterior en la sección de validación preproducción. Las advertencias incluyen `DeprecationWarning`, `LegacyAPIWarning` y `SAWarning`, incluidas coerciones de subconsultas y la sustitución de identidad reportada durante un test de backups; no se declaran inocuas. La prueba Chromium independiente de entrega única **falla**, aunque pytest termina sin fallos. El test de página antigua que muestra datos ya recibidos no demuestra que esa limitación esté corregida.

La regresión con un pago de 1,01 y un nuevo subtotal de 1,005 reprodujo en SQLite que validar 1,01 y persistir el flotante original podía guardar 1,00. Ahora la edición persiste el mismo valor decimal redondeado a centavos (`ROUND_HALF_UP`) que se usa en la validación. La prueba falló antes de este ajuste y después aprobaron nueve pruebas de compras en SQLite y 15 de compras/concurrencia en PostgreSQL descartable, con 15 advertencias de deprecación. El redondeo de medio centavo en esta edición es un cambio intencional necesario para la invariante.

Un proceso sintético terminado abruptamente antes del enlace atómico dejó solo un archivo temporal y ningún archivo final publicado. No prueba una caída del host real ni todos los puntos entre publicación y commit.

**Regresión Chromium fallida, reproducida dos veces:** el servidor fixture recibió cuatro POST `/compras/` con el mismo identificador y cuerpo sintético, tras consumir cada cuerpo y cerrar el socket sin responder. El worker llama una vez a `fetch` y posteriormente pone la operación en cuarentena. Un control independiente sin ningún Service Worker también entregó dos POST idénticos al servidor fixture, confirmando que el problema no depende únicamente de la cola. Las pruebas no demuestran compras reales ni identifican el componente interno exacto. Sí demuestran que no puede garantizarse una sola entrega ni considerarse que el bloqueo de la cola evite duplicados. No se alteró la aserción que exige una sola entrega; permanece fallida. Idempotencia transaccional del destino y conciliación requieren autorización específica para los flujos protegidos.

Se creó el commit parcial `938d862c` exclusivamente con cambios y pruebas de backups, edición de compras y XLSX de clientes. El worker, sus pruebas y estos informes siguen locales porque se mezclan o dependen de cambios locales previos fuera de ese commit. No se hizo push, integración ni despliegue. Antes de publicar la rama falta confirmar que la plataforma no la despliega automáticamente y que su arranque no ejecutará migraciones fiscales prohibidas.

**NO-GO:** siguen pendientes la prevención de entregas duplicadas de red, la verificación segura de resultados inciertos y reintentos manuales, el comportamiento de importación de backups, la cadena de migraciones y Android físico. `render.yaml` ejecuta `flask db upgrade` al arrancar: con el estado fiscal de producción desconocido, desplegar podría ejecutar migraciones fiscales prohibidas. No se ha comprobado una copia externa válida, rollback operativo ni CI de los cambios; no se autoriza inferirlos por esta prueba. No se usaron bases ni datos reales, se detuvo el PostgreSQL descartable y no se ejecutaron migraciones fiscales.

## Continuación de idempotencia — 2026-12-22 UTC

Esta sección actualiza el estado de la creación manual en `/compras/`; no sustituye los riesgos de QR, importaciones ni los demás destinos.

| Área | Estado | Evidencia y límites |
|---|---|---|
| Alta manual de compras | CORREGIDA PARCIALMENTE | `purchases.py`, `app.py` y `20261220_02_purchase_creation_request.py` reservan una clave global única y guardan la compra, el stock y el registro en una transacción. El replay válido retorna la misma ubicación; un contenido, usuario, empresa o sucursal diferente recibe 409. Se requiere sucursal verificable. No se garantiza una sola entrega de red ni idempotencia de importaciones u otras rutas. |
| Resultado perdido y formulario | CORREGIDA PARCIALMENTE | `templates/compras/index.html` guarda el identificador antes del envío, consulta el registro del servidor y conserva el formulario ante error. Bloquea una nueva compra cuando otra pestaña tiene un resultado desconocido. El servidor rechaza la confirmación y el replay si la compra original falta o no coincide en ID, empresa, sucursal y fecha. Esta comprobación no valida todos los efectos de una restauración parcial. Una operación sin confirmar cuyo identificador de pestaña se perdió puede requerir intervención; no se afirma recuperación después de borrar el almacenamiento del navegador. La respuesta durable conserva el identificador y la ubicación, no una copia byte a byte de todos los encabezados HTTP. |
| Concurrencia y pérdida de respuesta | CORREGIDA Y VERIFICADA para la ruta indicada | PostgreSQL 16.16 descartable: cuatro solicitudes concurrentes iguales dejaron una sola compra; cuatro con dos contenidos diferentes produjeron dos 302 y dos 409. Chromium con worker actual y v20 usó un proxy que **inyectó** cuatro entregas concurrentes al servidor real de prueba y perdió sus respuestas: una compra y un único incremento de stock, recuperación por consulta, dos pestañas y formulario conservado. También se ensayaron desconexión, error de almacenamiento simulado y validación. No se hicieron compras reales. |
| Entrega única de red | PENDIENTE POR RIESGO TÉCNICO | `tests/offline_worker_browser.cjs` se ejecutó sin modificar su aserción y sigue fallando: el fixture recibió cuatro POST donde esperaba uno. La nueva protección actúa en el destino idempotente, no demuestra una sola entrega de red; la prueba con proxy inyecta duplicados y no pretende probar que Chromium los haya originado. |
| QR Mercado Pago | PENDIENTE POR RIESGO TÉCNICO | Sin cambios en QR. El flujo real usa `POST /checkout/preferences`; la [referencia oficial](https://www.mercadopago.com.ar/developers/es/reference/online-payments/checkout-pro-preferences/create-preference/post) consultada no documenta allí una garantía de `X-Idempotency-Key`. En `sales.py` el borrador local puede revertirse tras un error de la llamada externa y la venta se confirma antes de asociarse al pago. No se puede asumir que un timeout sea rechazo ni afirmar conciliación completa. |
| Migraciones | BLOQUEADA POR DEPENDENCIA | 110 revisiones, una cabeza `20261220_02_purchase_creation`; su padre es `20261220_01_offline_client`, cuyo padre es `20261215_04_fiscal_preflight`. Solo se ensayó la nueva migración directamente en esquema temporal PostgreSQL, incluida unicidad y downgrade vacío o rechazado si hay datos; no se ejecutaron la cadena ni migraciones fiscales. |

Pruebas dirigidas finales: **29 aprobadas, 15 advertencias** en PostgreSQL descartable, incluidos casos Chromium, compra ausente o reemplazada, la migración aislada y regresiones existentes de compras. Una ejecución previa de la prueba de permisos falló por un fixture sin asignación de sucursal; se corrigió el fixture y volvió a aprobar. Una ejecución Chromium con v20 falló porque esperaba un texto de error específico; se ajustó para exigir el aviso de resultado incierto y conservación del formulario, y se repitió. No se presentan esas ejecuciones fallidas como aprobadas.

Los intentos anteriores de suite se interrumpieron al cambiar la implementación; no son resultados finales. La suite definitiva y sus omisiones se informan aparte al finalizar. La restauración no incluye el ledger nuevo y puede restablecer stock u otros datos por separado: la verificación de compra existente no garantiza coherencia integral después de restaurar. Continúan pendientes la cadena Alembic completa, QR, restauración, Android físico, CI, backup externo y rollback de plataforma. No hubo compras, cobros, migraciones reales, push ni despliegue. **NO-GO.**

## Validación final ejecutada — 2026-12-22 UTC

- Suite general final nueva: `pytest -q -ra` terminó con **1709 aprobadas, 11 omitidas y 513 advertencias** en 870,55 segundos.
- Las 11 omisiones fueron PostgreSQL: concurrencia en `test_postgres_transaction_concurrency.py`, pruebas de migración, concurrencia global y capacidad. Los casos PostgreSQL dirigidos se ejecutaron aparte con PostgreSQL 16.16 descartable y terminaron con **29 aprobadas y 15 advertencias**.
- Chromium real: prueba dirigida de compras aprobada con worker actual y v20; proxy inyectó cuatro entregas concurrentes, conservó el formulario ante desconexión y cuota simulada y confirmó una sola compra. No sustituyó Android físico.
- Sintaxis JavaScript: `node --check` aprobó los scripts PWA modificados y la prueba Chromium. Pylance no encontró errores en `app.py` ni `purchases.py`; `python -m py_compile` y `git diff --check` aprobaron.
- Android físico: PENDIENTE EXTERNO; no se encontró ADB/dispositivo mediante esta ejecución.
- Migraciones: la única revisión nueva se probó directamente en PostgreSQL temporal; no se ejecutó la cadena completa por `20261215_04_fiscal_preflight` y no se ejecutó ninguna migración fiscal ni real.
- Estado protegido: no hubo diff nuevo en Mercado Pago, ARCA, proveedores/compras externas, backups/restauraciones ni `render.yaml`. Los cambios nuevos se limitaron a la creación manual de compras y su migración/test/UI.

**Veredicto actualizado: NO-GO.** El aislamiento local de compras quedó mejorado, pero falta validar Android físico, cadena Alembic completa sin migraciones fiscales protegidas, restauración integral y plataforma/CI. Ningún test general aprobado convierte las omisiones externas o de PostgreSQL real en aprobación de producción.

## Continuación QR y recuperación — 2026-12-23 UTC

Esta sección reemplaza únicamente la evaluación vigente; conserva los resultados históricos anteriores. Los cambios siguen locales y **no están autorizados para producción**.

| Bloqueo | Estado | Evidencia y límites |
|---|---|---|
| QR, reintentos con el mismo identificador y base intacta | CORREGIDO PARCIALMENTE | `sales.py`, `app.py` y `20261220_03_pos_qr_creation_request.py` reservan pago y ledger antes del POST externo, con unicidad global, identidad, sucursal, huella y contenido. Repetir la misma clave no ejecuta otro POST; contenido o identidad diferentes reciben 409. Un timeout deja `uncertain`; un proceso interrumpido en `processing` también queda bloqueado. Se valida pago, importe, moneda y snapshot antes de devolver un resultado guardado. |
| Recuperación por preferencia | APROBADA CON LIMITACIONES | La búsqueda oficial por `external_reference` y la consulta de detalle solo recuperan una coincidencia, con cuenta, referencia, artículos y metadatos coincidentes. Cero, varias o inconsistencias bloquean; la búsqueda solo cubre 90 días. Pruebas con proveedor simulado, incluido cambio de cuenta, sin pagos reales. La integración con respuestas reales requiere validación controlada. |
| Pérdida de respuestas, concurrencia y dos pestañas | APROBADA CON LIMITACIONES | `tests/test_pos_qr_idempotency.py` y `tests/pos_qr_idempotency_browser.cjs`: PostgreSQL 16.16 descartable, proveedor simulado que pierde la respuesta, proxy que pierde la respuesta HTTP, cuatro POST repetidos, reinicio del worker y dos pestañas; workers actual y v20. Se observó una operación local y una llamada simulada al proveedor. Esto no demuestra entrega única de red ni comportamiento tras perder el ledger. |
| Restauración anterior al ledger | RECHAZADA POR RIESGO | Una restauración completa de base anterior puede perder simultáneamente el pago y su ledger aunque la preferencia externa siga existiendo. Si se repite la clave, la creación actual no puede distinguir esa ausencia de una operación nueva y **puede volver a llamar al proveedor**. No existe aún bloqueo posrestauración ni registro durable fuera de la base restaurable. La restauración por empresa tampoco incluye el nuevo ledger. No se garantiza seguridad después de restaurar, cambiar dispositivo o perder el almacenamiento local. |
| Pago ausente o alterado con ledger presente | APROBADA CON LIMITACIONES | Las pruebas rechazan el replay si falta el pago o cambia su importe o identificador de preferencia. Esto no demuestra coherencia integral de restauraciones, archivos faltantes, operaciones externas huérfanas ni diferencias entre registros. Las pruebas existentes de restauración y compra no sustituyen esos casos. Si una restauración pierde también el ledger de compras, tampoco hay evidencia de conciliación automática con los hechos comerciales externos. |
| Orders API | BLOQUEADA POR COMPATIBILIDAD | La [documentación oficial](https://www.mercadopago.com.ar/developers/en/docs/qr-code/payment-processing) documenta `POST /v1/orders`, clave idempotente y QR estático, dinámico e híbrido con `external_pos_id`. El flujo actual es Checkout Pro codificado como QR; órdenes, caja, credenciales, respuestas, webhooks y conciliación no se demostraron equivalentes. No se migró. |
| Migraciones | BLOQUEADA POR DEPENDENCIA | 111 revisiones, una base, una cabeza `20261220_03_pos_qr_creation`, tres ramas y tres merges. Compras depende de `20261220_01_offline_client`, que depende de `20261215_04_fiscal_preflight`. No hay prueba para cambiar `down_revision`; no se cambió. Compras y QR se ensayaron directamente en esquema temporal PostgreSQL, incluyendo unicidad y downgrade vacío o bloqueado si contiene filas. No se ejecutó ni se sorteó la cadena fiscal. La revisión aplicada en destino es desconocida; no se consultó Render ni una base real. |
| Worker, Android y plataforma | PENDIENTE EXTERNO / LIMITACIONES | `tests/offline_worker_browser.cjs` volvió a fallar su aserción histórica: cuatro entregas HTTP frente a una esperada. No se ejecutó una prueba QR en Android físico. Continúan pendientes CI, copia externa y rollback operativo. |

Una primera suite de esta continuación terminó con **1694 aprobadas, 10 fallidas, 16 omitidas y 500 advertencias**; cinco fallos eran expectativas de versiones PWA y cinco del protocolo QR anterior. Se adaptaron las pruebas relacionadas y las diez pasaron en ejecuciones dirigidas. La suite repetida se informa por separado cuando termina; las ejecuciones interrumpidas no cuentan como resultado final.

La sintaxis Python y JavaScript, Pylance para `sales.py` y `git diff --check` pasaron. No se ejecutaron migraciones fiscales ni reales. No se modificaron ARCA, `services/backup_service.py` ni `render.yaml` en esta continuación; Mercado Pago se modificó exclusivamente para el QR solicitado, agregando búsqueda y lectura de preferencias. No hubo commit, push, integración ni despliegue.

En PostgreSQL 16.16 descartable, la ejecución dirigida de QR, compras y dos pruebas de restauración terminó con **23 aprobadas y 40 advertencias**, sin omisiones; incluyó Chromium actual/v20 y migraciones aisladas. Una prueba adicional en SQLite rechazó el cambio simulado de cuenta (**1 aprobada, 3 advertencias**). Las advertencias dirigidas son `DeprecationWarning` por `datetime.utcnow()`. Los logs de esta sesión son `files/postgres-qr-final.log` y `files/pytest-qr-final.log` dentro del almacenamiento de sesión; el PostgreSQL descartable se detuvo.

**NO-GO:** la restauración que pierde el ledger puede duplicar un cobro externo y la cadena Alembic permanece sin validar; los casos reales de conciliación, Android físico y plataforma también siguen pendientes.

### Suite general repetida

`python -m pytest -q -ra` terminó con **1712 aprobadas, 15 omitidas y 526 advertencias**, sin fallos, en 1057,02 segundos. La suite usó SQLite temporal y Chromium; las 15 omisiones requirieron PostgreSQL: una prueba de concurrencia de búsqueda, cuatro de QR, seis de transacciones generales, tres de compras y una de capacidad. Las cuatro de QR y tres de compras se ejecutaron por separado en PostgreSQL descartable; no se repitieron en esta continuación las seis generales, la búsqueda ni la capacidad. La aserción adicional de cambio de cuenta se ejecutó por separado.

Las advertencias incluyen `DeprecationWarning` por `datetime.utcnow()`, `LegacyAPIWarning` de SQLAlchemy y tres grupos `SAWarning`: dos por coerción de subconsultas y uno de mapa de identidades durante restauración de inventario. Este último no demuestra por sí solo pérdida de datos, pero tampoco valida la restauración integral. El log completo está en el almacenamiento de sesión, `files/pytest-qr-final-complete.log`.

El ensayo Chromium independiente `tests/offline_worker_browser.cjs` falló en su aserción existente de una entrega de red; la suite aprobada no incluye ni neutraliza ese resultado. **El veredicto permanece NO-GO.**

La invocación directa `pytest` de una prueba dirigida inicialmente no pudo importar `app`; se utilizó `python -m pytest` desde la raíz para las ejecuciones registradas.

## Cierre técnico de restauración y entrega QR — 2026-12-23 UTC

| Bloqueo original | Cambio implementado | Evidencia real | Riesgo restante |
|---|---|---|---|
| Ledger perdido por restauración antigua | Se creó `CriticalOperationJournal` y se integró al payload de backup. La restauración conserva todas las filas vivas, usa bloqueo de transacción PostgreSQL por empresa y solo agrega filas ausentes sin bajar estados confirmados. Las operaciones nuevas quedan con auditoría de restauración. | Migración `20261220_04_critical_operation_journal.py`; pruebas con backup con ledger y backup sin ledger. Las pruebas de recuperación verificaron estado confirmado preservado y fila incierta agregada como `restored_from_backup_but_not_reactivated`, sin reactivación automática. | Sí. La supervivencia absoluta depende de que la plataforma o el procedimiento externo tenga una copia independiente y que la tabla crítica exista. No se probó una restauración física completa fuera de este procedimiento. |
| Cuatro POST QR en pérdida de respuesta | El servidor ya reservaba un ledger antes de llamar a MP. Se agregó journal crítico, contador de llamadas externas, estado incierto, recuperación por referencia y bloqueo posrestauración. No se migró a Orders API ni se cambiaron otros flujos MP. | PostgreSQL 16.16 descartable: escenario Chromium actual/v20 obtuvo **7 POST recibidos por el servidor**, **1 llamada externa simulada**, **0 operaciones externas confirmadas**, una operación local y 0 reenvíos externos. Cuatro pestañas/reintentos y reinicio del worker fueron incluidos. | Falta Android físico y comportamiento real de MP. La API usada no ofrece a esta aplicación una prueba de garantía externa equivalente a una Orders API. |
| Reinicio de servidor y reintento automático | Replay y reinicio de sesión conservan el estado `uncertain`; no ejecutan otra creación externa. | Prueba `test_uncertain_result_is_not_recreated_after_server_restart` aprobada en PostgreSQL y SQLite, con `external_call_count=1`. | Pérdida real de proceso después de reservar pero antes de incrementar/llamar queda bloqueada por diseño; requiere intervención. |
| Migración de journal crítico | Nueva migración aditiva con unicidad `(operation_type, request_key)`, índice por empresa y downgrade protegido contra tabla no vacía. | Cabeza nueva `20261220_04_critical_operation`; upgrade/downgrade directos probados en tabla temporal PostgreSQL. | La cadena completa todavía depende de `20261215_04_fiscal_preflight`; no se ejecutó esa revisión protegida ni se conoce el destino real. |
| Android físico | No disponible en el entorno. | `adb:no-disponible`; no se declaró prueba Android aprobada. | PENDIENTE EXTERNO. |

El ledger de compras sigue con su migración y pruebas previas. No se rehicieron esas correcciones.

No se modificaron migraciones fiscales ni `render.yaml`. Solo el flujo QR de Mercado Pago recibió cambios en su ledger, búsqueda y UI; no se tocaron checkout, webhooks, firmas, activaciones, renovaciones, cancelaciones ni suscripciones.

No hubo commit, push, integración, staging, producción, migraciones reales ni pagos reales. El PostgreSQL aislado se detendrá al concluir las pruebas.

### Suite final de cierre

`python -m pytest -q -ra` terminó con **1715 aprobadas, 16 omitidas y 835 advertencias**, sin fallos, en 925,00 segundos. Las 16 omisiones incluyen PostgreSQL no disponible en la suite general y pruebas de concurrencia/capacidad. Las pruebas dirigidas de PostgreSQL y Chromium se ejecutaron aparte.

### Independencia física del journal — 2026-12-23 UTC

Se implementó `CRITICAL_JOURNAL_DATABASE_URL`. Si falta o falla en producción, las operaciones críticas se bloquean. Dos PostgreSQL 16 descartables fueron reemplazados físicamente: la base A comercial fue eliminada y recreada; la base B conservó una fila del journal y no existía dentro de A. El comando `python scripts/migrate_critical_operation_journal.py` verificó el schema externo. Nueve pruebas dirigidas aprobadas y dos Chromium aprobadas comprobaron restauración, estado incierto y reintento sin recrear el cobro.

`render.yaml` declara ahora una base independiente `stockarmobile-journal` y conecta `CRITICAL_JOURNAL_DATABASE_URL` al servicio web. No se creó ni modificó la base real, y no se desplegó.

## Publicación y CI — 2026-12-23 UTC

- Rama publicada sin force push: `fix/phase2-security-isolation-20261220`.
- PR borrador abierto: https://github.com/camilojm33-debug/stockARmobile/pull/456.
- PostgreSQL backup/restore regression tests: **APROBADO** en CI 51430971589.
- WhatsApp regression suites: **APROBADAS**.
- El job general de tests quedó bloqueado por el security audit: Pillow 13.0.0 presenta CVE-2026-137940 y `pip-audit` no informa una versión corregida disponible.
- Migraciones: las revisiones 20261220_01, 02 y 03 quedaron publicadas. El validador PostgreSQL las aplicó hasta la cabeza 03 y comprobó las tres tablas.
- Android físico: PENDIENTE EXTERNO; no hay ADB/dispositivo disponible.
- Mercado Pago sandbox real: PENDIENTE EXTERNO; no se usaron credenciales reales ni pagos.
- Backup externo independiente, rollback de aplicación, staging y Render LIVE: PENDIENTES EXTERNOS; no se modificaron secretos ni se hizo despliegue.

No se probaron sandbox de Mercado Pago, Android físico ni Render LIVE. No hubo migraciones fiscales ni reales, pagos reales, push, integración, staging ni producción.


## Actualización posterior — endurecimiento de exportaciones y cierre de regresiones

El trabajo de esta fase continuó sobre la misma rama, sin crear una rama alternativa ni modificar los flujos de cobro.

Se incorporó protección de serialización literal para:
- Ventas: exportaciones CSV y XLSX.
- Compras: exportación XLSX por proveedor.
- Caja: exportaciones CSV y XLSX.
- Precios mayoristas: plantilla y exportación XLSX.
- Reportes: controles tab/CR/LF al comienzo de campos CSV, incluso cuando luego aparece texto común.

Las pruebas agregadas verifican que el texto controlado por usuarios se conserva como texto literal y que importes, cantidades y demás celdas numéricas mantienen tipos numéricos. Los hallazgos SEC-003 y SEC-004 quedan corregidos en código; POT-001, POT-002 y POT-004 también cuentan con mitigaciones y pruebas incorporadas.

La actualización no altera lógica de ventas, checkout, Mercado Pago, activaciones, renovaciones, cancelaciones, webhooks, ARCA ni backups/restauraciones. El archivo SECURITY-REVIEW.md mantiene el detalle de hallazgos, evidencia y limitaciones pendientes.

La aprobación se condiciona al resultado final de GitHub Actions para el SHA actual y a la verificación operativa de la base comercial productiva, la base journal y la transición PWA en dispositivos reales. Esta auditoría sigue siendo parcial y no certifica exhaustivamente todo el repositorio.
