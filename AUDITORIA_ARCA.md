# Auditoría de integración ARCA

**Corte:** 2026-12-19
**Commit:** `56fe5e749038e3aa43c851039ea37db7f5f4cdd4`
**Estado:** implementación significativa y pruebas de CI aprobadas; **no habilitada/verificada para emisión productiva en esta revisión**.

## Resumen ejecutivo

La aplicación contiene perfiles fiscales por empresa para certificado propio y operador delegado, usa WSAA, WSFEv1 y un cliente separado WSFEXv1, cifra material fiscal y mantiene estados/eventos de emisión. La suite actual incluye pruebas unitarias, de integración y PostgreSQL para aislamiento, concurrencia y recuperación.

La evidencia de Render consultada el 2026-12-19 01:41 UTC confirma que el servicio web `stockARmobile` está LIVE en el deploy `dep-dcita3vlot8c73dk9a70`, con SHA `56fe5e749038e3aa43c851039ea37db7f5f4cdd4`; los logs consultados registran `/readyz` HTTP 200. La integración confirmó que la variable `ARCA_PRODUCTION_ENABLED` existe, pero no permitió consultar su valor efectivo. La configuración versionada de [render.yaml](./render.yaml) declara `ARCA_PRODUCTION_ENABLED=0`; también declara secretos de operador para homologación, no los secretos productivos de operador. El servicio bloquea producción cuando el flag global está desactivado. Por eso:

- Homologación/código: **probado en CI con certificados/servicios simulados**, no probado en ARCA real durante esta revisión.
- Producción: **NO VERIFICADA; bloqueada por configuración declarada** hasta confirmar valores efectivos y autorización.
- Ninguna factura real fue emitida durante la auditoría.

## Diseño y controles observados

| Control | Evidencia del repositorio | Evaluación |
|---|---|---|
| Separación por empresa | Modelos fiscales guardan `company_id`; restricciones compuestas para conexión, credencial, ticket, punto y documento. | Pruebas PostgreSQL verifican FKs de tenant y concurrencia. No sustituye una matriz de acceso para cada endpoint. |
| CUIT emisor/operador | Certificado propio debe coincidir con CUIT emisora; modo delegado conserva CUIT emisora del comercio y CUIT distinta del operador. | Rechazo de CUIT/par certificado inválido probado. |
| Custodia de claves | Credenciales propias cifradas con vault; credenciales operador se cargan desde variables de proceso. | No se imprime token/firma en respuesta del status; secretos efectivos no inspeccionados. |
| WSAA | Ticket separado por empresa/conexión/ambiente/servicio y atado a huella del certificado. | Renovación y rotación cubiertas por tests. |
| WSFEv1/WSFEXv1 | Clientes separados; WSFEX usa puntos/tickets propios, no reutiliza el POS doméstico. | Especificación de código inspeccionada; sin llamada en vivo. |
| Perfil seleccionado | Un perfil seleccionado por empresa; cambios fallan si hay emisión en curso o intento irresuelto. | Controles de selección y locks probados. |
| POS/sucursal | Un punto activo por sucursal activa; el flujo de venta valida pertenencia empresa/sucursal. | Tests PostgreSQL de concurrencia y referencias cruzadas aprobados. |
| Idempotencia/duplicados | Documento único por clave idempotente; identifica CUIT/ambiente/tipo/POS/número y origen; intenta consultar, no reenviar, cuando el resultado es pendiente/desconocido. | Pruebas de estados ambiguos y concurrencia aprobadas. |
| Venta vs autorización | Venta y documento fiscal son entidades/estados separados. | Tickets sólo muestran contenido fiscal para documento autorizado y CAE informado válido. |
| Auditoría | Eventos de documento y operaciones append-only con detalles saneados. | Restricciones históricas de PostgreSQL probadas en CI. |

### A/B/C desde el POS

`company_billing.arca_fiscal_issue_sale` revisa que el tipo sea Factura A, B o C, que esté habilitado en la configuración del comercio y que exista exactamente un punto activo asociado a la sucursal. El gateway construye y valida el payload contra el total persistido antes de enviar. El permiso de empleado `arca_pos` permite emitir/consultar y descargar el PDF fiscal sin habilitar la administración de certificados.

Los tests de UI/flujo distinguen:

- `authorized`: mostrar CAE/vencimiento y QR fiscal.
- `pending` o `unknown`: consultar el intento original; no solicitar otra factura.
- `rejected`: mostrar rechazo y resolver datos/corrección antes de una nueva emisión permitida.
- venta sin comprobante autorizado: ticket comercial, explícitamente no equivalente a factura ARCA.

La prueba de ticket fiscal incluye estados pendiente, rechazado y entorno inválido. Esto no demuestra impresión física en una impresora de cliente.

## Diferencia certificado propio y delegado

### Certificado propio del comercio

1. El administrador del comercio selecciona su perfil `own` y el ambiente de homologación.
2. Carga certificado X.509 PEM y clave privada PEM en el Centro Fiscal.
3. El servidor valida CUIT, vencimiento, clave RSA, coincidencia de clave pública y correspondencia con CUIT del emisor.
4. Se cifra el material en reposo y el ticket WSAA se almacena cifrado y asociado a la huella.
5. La empresa asocia el certificado al servicio fiscal en la plataforma oficial correspondiente.
6. Se ejecuta prueba de sólo lectura WSAA/WSFEv1, sincronizan puntos y se asigna un único POS a cada sucursal activa.

No usar certificados de producción en pruebas de homologación ni copiar material a tickets/logs.

### Operador delegado

1. El comercio selecciona `delegated`, ambiente de homologación.
2. El CUIT del operador se configura centralmente en el entorno de servidor y debe ser distinto del CUIT emisor.
3. El comercio realiza la delegación/relación del servicio desde las aplicaciones oficiales de ARCA y confirma que está formalizada.
4. El servidor carga certificado y clave privada del operador desde secretos centrales del entorno; no se suben ni guardan en la base del tenant.
5. Se valida que el certificado corresponda al CUIT del operador y que el servicio solicitado esté asociado.
6. Se prueba WSAA/WSFEv1 y se configuran los puntos de venta propios del emisor.

Esta modalidad requiere trámite y autorización formal externos. El estado `delegation_confirmed_at` de la aplicación no sustituye el registro de ARCA.

## Bloqueos y riesgos abiertos

1. **P0 de lanzamiento:** la variable existe, su valor efectivo no se verificó y el manifiesto declara la guardia global de producción en `0`. Confirmar el valor en el entorno efectivo y aprobar formalmente antes de habilitarla; el deploy LIVE no implica que ARCA productivo esté habilitado.
2. **P0 de facturación:** no se verificó la existencia/validez de certificados productivos, sus vigencias, servicios asociados ni CUIT operadora en Render.
3. **P1:** no se ejecutó homologación real para ambas modalidades en este corte.
4. **P1:** no se verificó el tipo de responsable fiscal, actividad y datos del receptor con una empresa real de prueba; no afirmar cumplimiento tributario sólo por validaciones de software.
5. **P1:** emitir A/B/C de homologación desde POS y validar PDF/QR/ticket impresos en hardware real.
6. **P1 condicional:** `Factura E` requiere prueba específica WSFEX; no se debe ofrecer como disponible por el hecho de que exista código de WSFEX. Para Monotributo, la configuración orienta a comprobantes en línea externos y no convierte ese flujo en emisión desde la app.
7. El status HTTP 200 público no realiza prueba WSAA, no prueba CAE ni verifica habilitación fiscal.

## Pruebas revisadas

- `tests/fiscal/test_fiscal_connection_service.py`
- `tests/fiscal/test_fiscal_gateway_primitives.py`
- `tests/test_fiscal_ticket_receipt.py`
- `tests/test_audit_regressions.py`
- `tests/postgresql_fiscal_scenarios.py`
- `tests/postgresql_fiscal_history_guards.py`
- `tests/postgresql_fiscal_recovery.py`
- Suite CI del commit: 1.565 aprobadas, 4 omitidas; jobs PostgreSQL aprobados.

No se ejecutó prueba contra ARCA live ni homologación real durante este corte.

## Referencias oficiales

La página de ARCA consultada el 2026-12-19 indica que el WSAA requiere certificado X.509 y asociación del certificado al Web Service de Negocio. La guía de factura electrónica describe WSFEv1 para comprobantes A/B/C/M sin detalle de ítems y WSFEXv1 para Factura E. Confirmar siempre manuales/versiones vigentes con el responsable fiscal antes de emitir.

- [ARCA WSAA](https://www.arca.gob.ar/ws/documentacion/wsaa.asp)
- [ARCA Webservices de factura electrónica](https://www.arca.gob.ar/ws/documentacion/ws-factura-electronica.asp)
- [ARCA ayuda de Webservice](https://www.arca.gob.ar/fe/ayuda/webservice.asp)
- [Guía del Centro Fiscal del proyecto](./docs/CENTRO_FISCAL_ARCA.md)
