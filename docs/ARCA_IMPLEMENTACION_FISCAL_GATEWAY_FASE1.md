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
- No se implementaron CAEA, notas de crédito/débito, Factura E, WSMTXCA ni envío automático fiscal por email/WhatsApp.
- El flujo actual se limita a Facturas A/B/C por WSFEv1 y totales globales de impuesto; no transmite detalle comercial completo por línea como WSMTXCA.

La integración deberá superar las pruebas de CI, compilación, migraciones y regresión antes de habilitarse. Después habrá que probarla con certificados de homologación y CUITs de prueba, revisar cada resultado/CAE/QR y recién entonces planificar producción.

## Bloqueos y validación adicional

- La bandera de producción también se verifica al utilizar una conexión ya configurada; retirarla bloquea nuevas operaciones ARCA de esa conexión.
- Si cambia la identidad, modalidad, ambiente o estado de la conexión durante la preparación, la emisión se detiene antes de reservar numeración. Una respuesta de puntos de venta con errores o sin resultado no se informa como conexión exitosa.
- Una respuesta de autorización sin CAE numérico de 14 dígitos **y** fecha de vencimiento válida queda indeterminada, conserva el bloqueo y requiere conciliación. Una respuesta inválida al consultar el último número no se interpreta como cero.
- Para conciliar una autorización o rechazo, `FECompConsultar` debe coincidir en numeración, receptor, condición IVA, fechas aplicables, moneda, importes y detalle de IVA y tributos; una respuesta incompleta o distinta queda indeterminada. Estructuras adicionales que todavía no tienen comparación semántica impiden la conciliación automática. La respuesta directa también debe identificar el emisor y comprobante. Se contrastó la estructura con el [WSDL de homologación WSFEv1](https://wswhomo.afip.gov.ar/wsfev1/service.asmx?wsdl), pero falta verificar respuestas reales en homologación.
- No se libera automáticamente un bloqueo de preparación solo por haber transcurrido diez minutos: el proceso original podría seguir activo. Un bloqueo interrumpido sin documento requiere intervención de soporte después de verificar que ningún proceso siga ejecutándolo; aún no existe un procedimiento automatizado seguro de recuperación.
- La actualización desde un esquema previo con empresa, usuario, producto y stock sembrados se validó con PostgreSQL 16 y 18, y llegó a la cabeza actual. La instalación vacía se validó en SQLite; estas pruebas no sustituyen una copia/restauración con datos reales anonimizados ni una revisión del esquema particular de cada instalación existente.
- Las pruebas PostgreSQL cubren procesos independientes que compiten con claves iguales/distintas, emisión independiente entre empresas, bloqueo previamente cargado y protección de intentos/eventos inmutables. No cubren todavía todos los escenarios de fallo durante reserva, caídas de proceso o recuperación operativa de un bloqueo huérfano.
- Los mocks cubren timeout previo al envío, resultado ambiguo, consulta coincidente, consulta diferente/incompleta, ausencia de reenvío automático y errores sin rechazo explícito. No se realizaron llamadas reales a ARCA ni una revisión independiente de conformidad fiscal.

## Registro de validación local

En Codespaces, con bases exclusivamente locales y credenciales ficticias:

- `python -m pytest -q tests/fiscal`: 81 aprobadas, 0 fallidas (10 advertencias preexistentes de `datetime.utcnow()`).
- `python -m pytest -q tests/fiscal tests/test_sales_services.py`: 104 aprobadas, 0 fallidas (12 advertencias deprecadas).
- `python -m pytest -q`: 1.362 aprobadas, 4 omitidas, 0 fallidas (477 advertencias del conjunto; se conservaron los skips preexistentes).
- `tests/postgresql_fiscal_scenarios.py` y `tests/postgresql_fiscal_history_guards.py` contra PostgreSQL 16 desechable: 5 aprobadas, incluyendo competencia multiproceso con claves iguales/distintas, independencia entre empresas, locks y triggers fiscales.
- `tests/postgresql_fiscal_history_guards.py` contra PostgreSQL 18 desechable: 1 aprobada.
- `scripts/validate_wholesale_migration.py` contra PostgreSQL 16 y 18 desechables: ambas ejecuciones aprobaron la actualización desde el esquema previo sembrado, incluida la cadena fiscal hasta `20261203_01_fiscal_guards`.
- `DATABASE_URL=sqlite:///:memory: python -m flask --app app db upgrade`: actualización completa desde una base SQLite vacía aprobada.
- `python -m flask --app app db heads`: una sola cabeza, `20261203_01_fiscal_guards`.
- `python -m compileall -q .`: completado sin errores.
- `pip-audit -r requirements.txt` desde el entorno temporal aislado: no encontró vulnerabilidades conocidas.
- Pruebas existentes generaron PDF/QR ficticios y rechazaron certificados sintéticos inválidos/vencidos. Estas comprobaciones no reemplazan homologación oficial.

Para homologar, se necesitan CUIT y certificados de prueba válidos, relación/delegación y servicio WSFE habilitados en ARCA, puntos de venta de homologación y secretos configurados en el servidor mediante su gestor seguro. Deben verificarse autorización y rechazo A/B/C, numeración, resultados inciertos, CAE/vencimiento y QR contra ARCA, sin introducir credenciales por chat ni activar producción.

## Referencias oficiales

- ARCA — Webservices y documentación de factura electrónica: https://www.arca.gob.ar/ws/documentacion/ws-factura-electronica.asp
- ARCA — Homologación externa y manuales: https://www.arca.gob.ar/ws/documentacion/homologacion-externa.asp
- ARCA — Especificación del QR: https://www.arca.gob.ar/fe/qr/documentos/QRespecificaciones.pdf
- ARCA — Comprobantes según condición del emisor/receptor: https://www.arca.gob.ar/fe/ayuda/comprobantes.asp
