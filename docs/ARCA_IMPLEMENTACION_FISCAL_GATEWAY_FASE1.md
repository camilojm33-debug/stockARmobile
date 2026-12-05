# Gateway fiscal ARCA multiempresa — Fase 1

**Estado de código:** implementado en la rama `feat/arca-fiscal-gateway-implementation` y Pull Request #412 Draft. Incluye configuración propia/delegada, bóveda cifrada, WSAA/WSFEv1, datos fiscales de emisor/receptor/productos, snapshots por venta, solicitud de CAE, conciliación, consulta de puntos de venta y PDF con QR. **No está desplegado ni validado todavía en homologación.** No cargar certificados reales hasta que CI, pruebas automatizadas y revisión estén aprobados.

## Identidad fiscal y modalidades

Cada conexión pertenece a una única empresa StockArMobile (`company_id`). El CUIT emisor se obtiene del CUIT fiscal del comercio y se vuelve a validar antes de cada operación.

- **Propia:** el titular del certificado debe coincidir con el CUIT emisor del comercio.
- **Delegada:** el certificado debe pertenecer al CUIT operador configurado en `ARCA_OPERATOR_CUIT`; la solicitud WSFE se realiza en nombre del CUIT emisor del comercio representado.
- El CUIT operador no reemplaza al CUIT emisor en `Auth.Cuit`, el comprobante, el QR ni el PDF.
- La confirmación de delegación en StockArMobile registra que el administrador completó el trámite formal. No consulta automáticamente el Administrador de Relaciones de ARCA.

## Persistencia y secretos

La integración fiscal se separa de los documentos comerciales internos. `BusinessDocument` no es un comprobante autorizado por ARCA. El ciclo fiscal se conserva en estas tablas:

- `fiscal_connections`: modo, ambiente, CUIT emisor/operador, estado y bloqueo durable de emisión.
- `fiscal_credentials`: certificado X.509 y clave privada cifrados por comercio, huella, titular, CUIT y vigencia. Solo se usa para modalidad propia.
- `fiscal_auth_tickets`: token/firma WSAA cifrados, expiración y versión de clave.
- `fiscal_points_of_sale`: puntos de venta ARCA asociados opcionalmente a sucursales.
- `fiscal_documents`: idempotencia, ambiente, tipo, punto de venta, número, CAE, importes, solicitud y estado.
- `fiscal_document_events`: eventos de auditoría sin guardar tokens, firmas ni claves.

La revisión `20261202_01_fiscal_attempts` conserva cada rechazo en un documento separado y permite reutilizar su número en un intento nuevo. Un índice único parcial impide dos intentos no rechazados con el mismo número. La revisión `20261203_01_fiscal_guards` instala triggers en PostgreSQL y SQLite: los documentos fiscales no se pueden borrar, la identidad y solicitud original de un intento no se pueden cambiar, los estados terminales son inmutables y los eventos son append-only. La migración de intentos inspecciona el esquema de origen y falla explícitamente si el índice parcial existente tiene otra definición.

Los detalles de solicitudes y respuestas que se anexan a eventos se recorren recursivamente para censurar claves de token, firma, certificado, clave privada, contraseña o credencial. No se registran secretos WSAA ni credenciales en esos eventos.

La clave maestra Fernet no se guarda en PostgreSQL, `preferences_json`, logs ni Git. Variables que deberán configurarse en el gestor seguro del entorno cuando se autorice esa etapa:

- `ARCA_CREDENTIALS_MASTER_KEY`: clave Fernet para la versión `v1`.
- `ARCA_CREDENTIALS_KEY_VERSION`: versión activa, por defecto `v1`.
- `ARCA_CREDENTIALS_MASTER_KEY_<VERSION>`: nombre usado para conservar claves históricas versionadas.
- `ARCA_OPERATOR_CUIT`: CUIT del operador de StockArMobile, requerido solo para modo delegado.
- `ARCA_OPERATOR_CERTIFICATE_B64_HOMOLOGACION` y `ARCA_OPERATOR_PRIVATE_KEY_B64_HOMOLOGACION`: par certificado/clave del operador para homologación.
- `ARCA_OPERATOR_CERTIFICATE_B64_PRODUCCION` y `ARCA_OPERATOR_PRIVATE_KEY_B64_PRODUCCION`: par certificado/clave separado para producción. Nunca se reutiliza el certificado de homologación en producción.
- `ARCA_PRODUCTION_ENABLED`: debe permanecer apagado/ausente hasta completar homologación y aprobar el paso a producción.

Perder una clave histórica impide descifrar las credenciales y tickets que se cifraron con ella. La rotación de claves requiere una migración/re-cifrado controlado que conserve temporalmente ambas versiones.

El endpoint autenticado de administración valida PEM X.509, vigencia, CUIT titular y correspondencia entre certificado y clave antes de cifrar. En modalidad propia, el comercio carga su certificado y se cifra en `fiscal_credentials`. En modalidad delegada, el certificado y la clave del operador se cargan una sola vez como secretos centrales de Render y solo se leen en memoria del proceso; nunca se copian a la base de datos de cada comercio. La clave privada no vuelve en respuestas ni se registra en logs. Los certificados del operador se seleccionan estrictamente por ambiente (homologación o producción); la conexión de producción no puede recurrir a una credencial de homologación. Los viejos campos libres de certificado/CAE en `billing_business.electronic` se ocultan y dejaron de ser el mecanismo de credenciales.

## Pantalla y API administrativa

Las rutas usan el blueprint de administración bajo `/admin`, requieren autenticación de administrador de la empresa y CSRF en POST/PATCH.

- `GET /admin/facturacion/arca/api/estado`: estado, huella, vigencia, CUITs y puntos sincronizados; no devuelve secretos.
- `POST /admin/facturacion/arca/api/conexion`: `{"mode":"own|delegated","environment":"homologacion|produccion"}`.
- `POST /admin/facturacion/arca/api/credenciales`: recibe `certificate_pem` y `private_key_pem` únicamente para modalidad propia; la pantalla lee los archivos localmente y los envía por HTTPS para validación/cifrado. En modalidad delegada, el comercio no carga ni recibe el certificado operador.
- `POST /admin/facturacion/arca/api/delegacion/confirmar`: `{"confirm":true}`, solamente después de la delegación formal en ARCA.
- `POST /admin/facturacion/arca/api/probar`: prueba WSAA y una consulta WSFEv1.
- `POST /admin/facturacion/arca/api/puntos-de-venta/sincronizar`: sincroniza los puntos informados por ARCA.
- `PATCH /admin/facturacion/arca/api/puntos-de-venta/<id>/sucursal`: asigna un punto a una sucursal de la misma empresa; cada sucursal solo puede quedar asociada a un punto por conexión.

Al cambiar modo, ambiente o CUIT, la configuración invalida credenciales, tickets y mapeos de POS anteriores. No permite cambiar la identidad/ambiente mientras existan intentos fiscales pendientes o indeterminados. Producción permanece bloqueada por defecto: solo puede seleccionarse con `ARCA_PRODUCTION_ENABLED=true`, después de aprobar la homologación.

## Datos fiscales de clientes, productos y ventas

Se añadieron campos explícitos, distintos de los impuestos comerciales existentes:

- En clientes: razón social/nombre fiscal, tipo y número de documento y condición frente al IVA.
- En productos: tratamiento (gravado, exento o no gravado), código de alícuota ARCA y si el precio ya incluye IVA.
- En ventas y renglones: snapshots de identidad del receptor y de tratamiento/alícuota por producto, capturados al crear o actualizar la operación.

Las ventas históricas que no tienen fotografía fiscal no se completan retroactivamente ni se facturan automáticamente: el constructor las rechaza hasta que exista una venta nueva con datos verificables. Tampoco infiere IVA ARCA desde `Product.tax` ni desde el total comercial.

## Solicitud de autorización y control de duplicados

- `WSAAClient` genera un TRA de corta duración y lo firma CMS/PKCS#7 con el certificado de la conexión.
- `WSFEv1Client` implementa SOAP 1.1 para WSFEv1, obtiene parámetros de IVA, consulta puntos de venta, último comprobante y comprobante, y solicita CAE.
- `FiscalInvoiceBuilder` arma Factura A/B/C con los datos fiscales capturados. Verifica CUIT emisor/receptor, condición IVA, alícuotas, importes, fechas, tratamiento de líneas, IVA y cuadre con el total comercial. No cubre aún notas de crédito/débito.
- La condición IVA del receptor y las alícuotas se contrastan con tablas consultadas a ARCA antes de reservar numeración.
- `FiscalAuthorizationService` serializa la emisión por conexión, toma el número desde ARCA, persiste el intento antes de solicitar CAE y usa idempotencia. Ante timeout o respuesta incierta consulta el comprobante; no reenvía a ciegas.
- Un resultado pendiente/indeterminado bloquea nuevas emisiones en esa conexión hasta conciliar. Solo un rechazo confirmado permite corregir y volver a intentar con otro fingerprint, reutilizando el número no consumido.
- El botón **Emitir CAE / Consultar ARCA** está separado del documento comercial interno.
- El PDF fiscal se genera únicamente para documentos con estado `authorized`, CAE válido y QR versión 1 según el esquema oficial de ARCA.

## Alcance no habilitado todavía

- No se conectaron certificados ni CUITs reales.
- No se validó la delegación consultando ARCA; la confirmación es administrativa y exige completar el trámite externo.
- No se ejecutaron todavía pruebas de homologación con WSAA/WSFEv1 reales.
- No se habilitó emisión en producción ni se desplegó la migración en Render.
- No se implementaron CAEA, Factura E, WSMTXCA ni envío automático fiscal por email/WhatsApp.
- Se añadió un flujo inicial de notas de crédito/débito A/B independiente del constructor de facturas. Está disponible únicamente en homologación, con una factura original, desglose explícito y revisión tributaria. No habilita NC/ND en producción ni notas C.
- El flujo actual se limita a Facturas A/B/C por WSFEv1 y totales globales de impuesto; no transmite detalle comercial completo por línea como WSMTXCA.

La integración deberá superar las pruebas de CI, compilación, migraciones y regresión antes de habilitarse. Después habrá que probarla con certificados de homologación y CUITs de prueba, revisar cada resultado/CAE/QR y recién entonces planificar producción.

## Bloqueos y validación adicional

- La bandera de producción también se verifica al utilizar una conexión ya configurada; retirarla bloquea nuevas operaciones ARCA de esa conexión.
- Si cambia la identidad, modalidad, ambiente o estado de la conexión durante la preparación, la emisión se detiene antes de reservar numeración. Una respuesta de puntos de venta con errores o sin resultado no se informa como conexión exitosa.
- Una respuesta de autorización sin CAE numérico de 14 dígitos **y** fecha de vencimiento válida queda indeterminada, conserva el bloqueo y requiere conciliación. Una respuesta inválida al consultar el último número no se interpreta como cero.
- Para conciliar una autorización o rechazo, `FECompConsultar` debe coincidir en numeración, receptor, condición IVA, fechas aplicables, moneda, importes y detalle de IVA y tributos; una respuesta incompleta o distinta queda indeterminada. Estructuras adicionales que todavía no tienen comparación semántica impiden la conciliación automática. La respuesta directa también debe identificar el emisor y comprobante. Se contrastó la estructura con el [WSDL de homologación WSFEv1](https://wswhomo.afip.gov.ar/wsfev1/service.asmx?wsdl), pero falta verificar respuestas reales en homologación.
- No se libera automáticamente un bloqueo por antigüedad. La recuperación administrativa se realiza con `POST /admin/facturacion/arca/api/recuperar-bloqueo`, disponible para un administrador autenticado de la empresa y protegida por CSRF. En PostgreSQL se comprueba primero un advisory lock de sesión, compartido entre procesos; si hay un emisor activo, la operación registra el operador e informa `process_active` sin tocar el bloqueo durable. Para un intento pendiente/indeterminado consulta `FECompConsultar`, contrasta numeración, receptor, importes, moneda, IVA/tributos y fechas, y solo libera ante un resultado terminal íntegro. Si falta el intento, no se puede consultar, la respuesta es incompleta/diferente o producción está bloqueada, el resultado permanece indeterminado y no se reenvía la solicitud. Un bloqueo huérfano sin intento requiere conciliación manual con ARCA y soporte; el endpoint no lo borra.
- La actualización desde un esquema previo con empresa, usuario, producto y stock sembrados se validó con PostgreSQL 16 y 18, y llegó a la cabeza actual. La instalación vacía se validó en SQLite; estas pruebas no sustituyen una copia/restauración con datos reales anonimizados ni una revisión del esquema particular de cada instalación existente.
- Las pruebas PostgreSQL cubren procesos independientes que compiten con claves iguales/distintas, emisión independiente entre empresas, bloqueo previamente cargado, intentos/eventos inmutables y recuperación con respuesta coincidente, incompleta, sin intento y con emisor activo. No sustituyen pruebas de homologación ni validan conectividad/resultado real de ARCA.

## Backup, restauración y recuperación ante desastres

El backup incluye el esquema, tablas, índices, claves foráneas, datos y triggers PostgreSQL. Las claves Fernet no forman parte del backup: deben conservarse por separado en el gestor de secretos, junto con todas las versiones históricas que aparezcan en `fiscal_credentials.key_version` o `fiscal_auth_tickets.key_version`. Sin la clave correspondiente se conserva el ciphertext, pero no puede recuperarse el certificado, la clave privada ni el ticket.

Procedimiento recomendado en una ventana controlada:

1. Verificar identidad/estado del servicio y elegir un destino de backup con acceso restringido y cifrado.
2. Crear un dump consistente en formato custom con `pg_dump --format=custom --no-owner --no-acl --file=stockarmobile.dump "$DATABASE_URL"`.
3. Registrar el resultado, fecha, versión de aplicación y cabeza Alembic; proteger el dump como dato sensible.
4. Crear una base vacía de restauración fuera de producción y restaurar con `pg_restore --no-owner --no-acl --dbname="$RESTORE_DATABASE_URL" stockarmobile.dump`.
5. Verificar conteos y relaciones comerciales/fiscales, `alembic_version`, índices, triggers, y descifrado de credenciales únicamente con las claves del gestor seguro.
6. Ejecutar smoke tests de la aplicación contra la copia restaurada. No conectar esa copia con ARCA ni permitir que emita.
7. Conservar evidencia de la restauración y destruir el dump/copia temporal conforme a la política de retención.

La restauración de producción debe seguir un procedimiento de cambio aprobado: detener escrituras/servicios que muten la base, restaurar a una base aislada, validar integridad, aprobar el destino y cambiar conexión solo con autorización operativa. No ejecutar `pg_restore --clean` sobre una base activa. Nunca probar restauración destructiva en la base productiva.

Se agregó `tests/postgresql_backup_restore.py` para una prueba repetible en bases PostgreSQL locales descartables cuyo nombre incluya `test`. `seed` carga una muestra enteramente sintética de empresa, usuario, cliente, producto, sucursal, venta, compra, caja, documento interno y registros fiscales; la credencial cifrada usa material y clave Fernet de prueba, sin certificado real ni comunicación ARCA. `verify`, ejecutado después de dump/restore, valida relaciones, descifra el material con la misma versión de clave de prueba, comprueba Alembic, el índice parcial y el funcionamiento de triggers de inmutabilidad. No se usaron datos productivos o personales.

## Preparación Render

`render.yaml` declara el web service, `/readyz`, migración previa al arranque y PostgreSQL administrado. La rama especifica `ARCA_PRODUCTION_ENABLED=0` y `ARCA_CREDENTIALS_KEY_VERSION=v1`. Las variables `ARCA_CREDENTIALS_MASTER_KEY`, `ARCA_OPERATOR_CUIT`, `ARCA_OPERATOR_CERTIFICATE_B64_HOMOLOGACION` y `ARCA_OPERATOR_PRIVATE_KEY_B64_HOMOLOGACION` se declaran como `sync: false`: son nombres a configurar por un operador autorizado en el gestor de secretos, no valores incluidos en Git. La clave maestra y certificado/clave de operador solo son necesarios para la modalidad y etapa que los utilicen; la modalidad propia almacena credenciales cifradas por empresa.

La configuración versionada no demuestra el estado efectivo del servicio Render. No se inspeccionaron variables, logs, backups ni el estado de despliegue del servicio activo y no se cambiaron secretos ni se desplegó. Antes de habilitar homologación, comprobar en Render el valor efectivo de producción apagado, configurar solo secretos de prueba autorizados, comprobar backup/restauración de la base administrada y validar el arranque y `/readyz`. No crear secretos de producción hasta superar revisión independiente y homologación oficial.
- Los mocks cubren timeout previo al envío, resultado ambiguo, consulta coincidente, consulta diferente/incompleta, ausencia de reenvío automático y errores sin rechazo explícito. No se realizaron llamadas reales a ARCA ni una revisión independiente de conformidad fiscal.

## Registro de validación local

En Codespaces, con bases exclusivamente locales y material sintético:

- `python -m pytest -q tests/fiscal`: 82 aprobadas, 0 fallidas (10 advertencias deprecadas de `datetime.utcnow()`).
- `python -m pytest -q tests/fiscal tests/test_sales_services.py`: 105 aprobadas, 0 fallidas (12 advertencias deprecadas).
- `python -m pytest -q`: 1.363 aprobadas, 4 omitidas, 0 fallidas (477 advertencias; se conservaron los skips preexistentes).
- `tests/postgresql_fiscal_scenarios.py tests/postgresql_fiscal_history_guards.py tests/postgresql_fiscal_recovery.py` contra PostgreSQL 16 desechable: 9 aprobadas, incluyendo procesos competidores, aislamiento tenant, triggers e intervención con proceso activo/conciliación.
- `tests/postgresql_fiscal_history_guards.py tests/postgresql_fiscal_recovery.py` contra PostgreSQL 18 desechable: 5 aprobadas.
- `tests/postgresql_backup_restore.py`: dump/restore en bases PostgreSQL 16 sintéticas; verificó relaciones comerciales y fiscales, descifrado de ciphertext con clave QA, cabeza Alembic, índice parcial y triggers. No se usaron datos productivos.
- `scripts/validate_wholesale_migration.py` contra PostgreSQL 16 y 18 desechables: ambas ejecuciones aprobaron la actualización desde el esquema previo sembrado, incluida la cadena fiscal hasta `20261203_01_fiscal_guards`.
- `DATABASE_URL=sqlite:///:memory: python -m flask --app app db upgrade`: actualización completa desde una base SQLite vacía aprobada.
- `python -m flask --app app db heads`: una sola cabeza, `20261203_01_fiscal_guards`.
- `python -m compileall -q .`: completado sin errores.
- `pip-audit -r requirements.txt`: no encontró vulnerabilidades conocidas.
- Para el commit `5f610305`, los checks del PR `CI`, `StockArMobile tests` y `PostgreSQL backup/restore regression tests` finalizaron exitosamente. El workflow separado `whatsapp-embedded-signup-ci.yml` falló sin crear jobs: su `DATABASE_URL` terminaba en `:` sin comillas, lo que hacía inválido el YAML. Corregido esto, el commit `06ee87f4` ejecutó el job, pero `pytest` no encontró `app` en el path. Se cambió a `python -m pytest`, se incluyeron las ramas `feat/**` en su disparador push y no se eliminaron pruebas.
- La selección de pruebas configurada por el workflow WhatsApp se reprodujo localmente con Python del entorno: 73 aprobadas. El resultado remoto debe comprobarse para el commit que incluye la corrección.
- Una revisión de seguridad automatizada adicional del cambio no identificó vulnerabilidades explotables. No equivale a aprobación independiente por un revisor humano ni a una auditoría de conformidad ARCA.
- Las pruebas existentes generan PDF/QR ficticios y rechazan certificados sintéticos inválidos/vencidos; estas comprobaciones no reemplazan homologación oficial.

Para homologar, se necesitan CUIT y certificados de prueba válidos, relación/delegación y servicio WSFE habilitados en ARCA, puntos de venta de homologación y secretos configurados en el servidor mediante su gestor seguro. Deben verificarse autorización y rechazo A/B/C, numeración, resultados inciertos, CAE/vencimiento y QR contra ARCA, sin introducir credenciales por chat ni activar producción.

## Referencias oficiales

- ARCA — Webservices y documentación de factura electrónica: https://www.arca.gob.ar/ws/documentacion/ws-factura-electronica.asp
- ARCA — Homologación externa y manuales: https://www.arca.gob.ar/ws/documentacion/homologacion-externa.asp
- ARCA — Especificación del QR: https://www.arca.gob.ar/fe/qr/documentos/QRespecificaciones.pdf
- ARCA — Comprobantes según condición del emisor/receptor: https://www.arca.gob.ar/fe/ayuda/comprobantes.asp

## Remediación de auditoría: estado de la rama

Esta sección describe cambios en la rama de remediación; no implica que estén desplegados ni homologados. La emisión productiva debe permanecer deshabilitada. El WSDL público de homologación WSFEv1 se conserva como fixture en `tests/fiscal/wsfev1_homologacion.wsdl`; su esquema se contrasta en pruebas sin conectarse a ARCA. Manual oficial consultado: WSFEv1 versión 4.8, https://www.arca.gob.ar/ws/documentacion/manuales/manual-desarrollador-ARCA-COMPG.pdf. El WSDL no sustituye la homologación ni la revisión tributaria profesional.

| Hallazgo | Estado | Alcance y validación pendiente |
| --- | --- | --- |
| A01 | Parcial | Consulta y clave de idempotencia separadas por ambiente y emisor; los PDF de homologación se identifican. Falta validar todos los recorridos y respuestas con homologación real. |
| A02 | Parcial | Orden de WSFE y estructuras IVA/tributos contrastados contra el XSD oficial para A/B/C sintéticos. Falta probar respuestas reales y todas las estructuras opcionales. |
| A03 | Parcial | Advisory locks por conexión e identidad CUIT/ambiente/punto/tipo y control del número persistido. No coordina sistemas emisores externos; requiere pruebas con ARCA. |
| A04 | Parcial | PDF usa snapshots y rechaza identidad histórica incompleta. Requiere revisión fiscal de campos obligatorios y de documentos anteriores. |
| A05 | Parcial, homologación A/B | Se incorpora interfaz administrativa y API de notas de crédito/débito A/B asociadas a una factura original autorizada, con PDF histórico, desglose tributario explícito y clave idempotente. El backend bloquea el ambiente de producción. No calcula impuestos ni aprueba la causa fiscal; los importes deben ser revisados profesionalmente. Las notas C siguen bloqueadas por discrepancia documental oficial. Falta homologación real, revisión tributaria y completar conciliación de ajustes externos. |
| A06 | Parcial | La conexión se bloquea al crear o renovar el ticket y se prueban trabajadores PostgreSQL. Falta validar concurrencia real de la credencial delegada ante WSAA. |
| A07 | Parcial | Se exige RSA y se rechazan certificados autofirmados; no se valida la cadena de confianza ni la revocación. Una validación local no acredita autorización de ARCA. |
| A08 | Parcial | Se valida CUIT del receptor y no se descartan caracteres inválidos. CUIL/CDI y reglas de identificación requieren revisión oficial y tributaria. |
| A09 | Parcial | Los resúmenes y eventos redactan campos sensibles anidados. Falta revisar ecos de secretos dentro de textos libres y logs de infraestructura. |
| A10 | Parcial | El asistente diferencia ticket WSAA de WSFE y exige sucursal para puntos; no conserva evidencia fechada de WSFE ni acredita homologación. |
| A11 | Parcial | Nueva revisión `20261204_01_fiscal_tenant_fk` comprueba inconsistencias y establece integridad multiempresa. Debe revisarse el esquema productivo y cualquier dato inconsistente antes del despliegue. |
| A12 | Parcial | Se agregó acceso administrativo a conciliación. Los bloqueos sin intento persistido permanecen bloqueados y requieren revisión manual; no se liberan por antigüedad. |
| A13 | Parcial | CI incluye explícitamente escenarios fiscales PostgreSQL. El resultado remoto y una demostración controlada de fallo del workflow todavía deben verificarse. |

Comandos de validación local con datos sintéticos: `python -m pytest -q tests/fiscal tests/test_fiscal_center_ux.py tests/test_sales_services.py` y, contra una base PostgreSQL local descartable cuyo nombre incluya `test`, `python -m pytest -q tests/postgresql_fiscal_scenarios.py tests/postgresql_fiscal_history_guards.py tests/postgresql_fiscal_recovery.py`. Nunca usar una base ni certificados reales.

La migración nueva aborta si detecta relaciones históricas entre empresas incompatibles; no corrige ni borra registros. Antes de desplegar se requiere copia restaurable verificada, diagnóstico de inconsistencias, revisión del esquema efectivo y plan de rollback. El downgrade elimina las nuevas restricciones, no revierte documentos fiscales ni autoriza reenvíos. Las claves Fernet y sus versiones históricas deben conservarse separadamente del backup. No activar producción ni emitir CAE hasta completar homologación, revisión independiente y aprobación tributaria.


### A05 — Notas de crédito y débito: alcance inicial

Se implementa una interfaz administrativa y un endpoint autenticado para emitir en homologación una nota asociada a una factura A/B autorizada generada en la misma empresa, conexión, CUIT y ambiente. El servicio rechaza explícitamente cualquier conexión de producción hasta que una revisión independiente autorice esa etapa. Las notas sobre facturas C se rechazan hasta resolver la diferencia documental oficial: la página de consideraciones indica los códigos 02, 03, 07 y 08; el manual WSFEv1 v4.8 también enumera 12 y 13 como notas C:
`POST /facturacion/arca/api/comprobantes/<id_fiscal_original>/nota`.

Contrato JSON:
- `kind`: `credit` o `debit`.
- `reason_code`: uno de `refund`, `price_adjustment`, `discount`, `billing_error` o `other`; se registra en AuditLog.
- `idempotency_key`: identificador estable de 8 a 96 caracteres; debe reutilizarse ante respuestas indeterminadas.
- `amounts`: desglose explícito `ImpTotal`, `ImpTotConc`, `ImpNeto`, `ImpOpEx`, `ImpIVA`, `ImpTrib`, y los grupos `Iva`/`Tributos` cuando correspondan.
- Para `credit`, `confirm_no_external_adjustments=true` es obligatorio. El operador debe revisar en ARCA que no existan otras notas/ajustes externos sobre el original.
- La interfaz de composición se ofrece solo cuando el comprobante original y la conexión activa pertenecen a homologación. El backend vuelve a validar el ambiente; no alcanza con ocultar el botón.
- La API también exige un código de motivo administrativo permitido, registrado en AuditLog. El texto libre no se incorpora al historial fiscal.

La implementación asocia exactamente una factura original de la misma clase y copia CUIT, punto de venta, número y fecha del original. La nota conserva la fotografía histórica del emisor/receptor y se identifica como comprobante de ajuste en el PDF. No infiere importes, IVA, descuentos, devoluciones ni causa legal. El control de saldo de notas de crédito cubre las notas registradas en StockArMobile; la confirmación del operador y la validación final de ARCA son necesarias para detectar ajustes emitidos fuera del sistema.

Este alcance inicial incluye una pantalla gráfica administrativa para una factura original por nota, con importe y desglose tributario explícitos; no ofrece asociación de múltiples originales ni conciliación automática de notas externas. El control de saldo considera las notas locales y no puede descubrir por sí solo notas externas. La confirmación administrativa no reemplaza esa consulta. No se considera aprobado fiscalmente hasta validar manuales vigentes, XSD de NC/ND, respuestas de homologación y revisión profesional de las reglas aplicables.

Fuentes oficiales consultadas: [ARCA — Consideraciones para la solicitud](https://www.arca.gob.ar/fe/emision-autorizacion/consideraciones.asp) y [Manual para el desarrollador WSFEv1 v4.8](https://www.arca.gob.ar/fe/ayuda/documentos/wsfev1-RG-4291.pdf). La discrepancia sobre notas C se mantiene abierta y requiere confirmación escrita antes de habilitarlas.
