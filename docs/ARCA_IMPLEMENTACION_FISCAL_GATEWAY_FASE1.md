# Gateway fiscal ARCA multiempresa — implementación inicial

**Estado:** infraestructura de conexión, credenciales, autenticación WSAA, cliente WSFEv1, numeración segura, reconciliación, puntos de venta y QR implementados en rama de trabajo. La emisión automática desde ventas y el PDF fiscal completo quedan bloqueados hasta completar el modelo fiscal de clientes/productos y la validación funcional de los comprobantes.

## Principio de identidad fiscal

Cada conexión pertenece a una única empresa StockArMobile (company_id). El CUIT emisor se obtiene del CUIT fiscal de esa empresa y se vuelve a validar antes de usar la conexión.

- **Propia:** el titular del certificado debe coincidir con el CUIT emisor de la empresa.
- **Delegada:** el certificado pertenece al CUIT operador configurado por StockArMobile; la autenticación WSFE se efectúa en nombre del CUIT emisor de la empresa representada. La delegación formal del servicio debe existir en ARCA.
- El CUIT operador nunca reemplaza al CUIT emisor en Auth.Cuit ni en el comprobante.

## Persistencia y seguridad

Se separa el ciclo fiscal del centro de documentos comerciales existente. BusinessDocument continúa siendo un documento interno y no representa una autorización ARCA. Los documentos fiscales se registran en fiscal_documents y su historial en fiscal_document_events.

Las tablas nuevas son:

- fiscal_connections: modo propio/delegado, ambiente, CUIT emisor/operador, estado y bloqueo duradero de emisión.
- fiscal_credentials: certificado y clave privada cifrados, huella, titular, CUIT y vigencia.
- fiscal_auth_tickets: tickets WSAA cifrados, vencimiento y versión de clave de cifrado.
- fiscal_points_of_sale: puntos de venta ARCA asignables a sucursales.
- fiscal_documents: idempotencia, numeración, importes, CAE, estado y huella/payload de la solicitud.
- fiscal_document_events: historial operativo sin tokens, firmas ni claves.

La clave maestra Fernet no se guarda en la base. En cada entorno debe configurarse en el almacén seguro de variables:

- ARCA_CREDENTIALS_MASTER_KEY: clave Fernet para la versión v1.
- ARCA_CREDENTIALS_KEY_VERSION: versión activa; por defecto v1.
- Para versionado futuro, las claves históricas se configuran como ARCA_CREDENTIALS_MASTER_KEY_<VERSION_EN_MAYÚSCULAS>.
- ARCA_OPERATOR_CUIT: CUIT del operador de StockArMobile, requerido únicamente para el modo delegado.

La clave Fernet debe generarse fuera del repositorio, guardarse en el gestor de secretos del entorno y conservarse mediante un procedimiento seguro de recuperación. Perderla impide descifrar las credenciales cifradas con esa versión. No agregarla a .env, GitHub, logs, tickets de soporte ni preferencias del comercio. El cambio de versión requiere conservar la clave antigua durante la migración/re-cifrado de todas las credenciales y tickets.

Las credenciales se reciben únicamente por el endpoint autenticado de administración de la empresa, se validan (PEM X.509, vigencia, CUIT, correspondencia certificado/clave) y se cifran antes de persistirse. La clave privada nunca se devuelve en respuestas ni se escribe en logs.

## Rutas de configuración

Las siguientes rutas están montadas bajo /admin y requieren una sesión autenticada de administrador de la empresa. Las operaciones POST/PATCH están protegidas por CSRF.

- GET /admin/facturacion/arca/api/estado: estado, huella, vigencia, CUITs y puntos sincronizados; nunca devuelve material de credenciales.
- POST /admin/facturacion/arca/api/conexion: JSON { "mode": "own|delegated", "environment": "homologacion|produccion" }.
- POST /admin/facturacion/arca/api/credenciales: JSON con certificate_pem y private_key_pem. Se recomienda cargar los archivos PEM desde la pantalla de integración; no copiar claves a chats.
- POST /admin/facturacion/arca/api/delegacion/confirmar: JSON { "confirm": true }. Solo se ejecuta después de completar la delegación real del servicio WSFE en ARCA.
- POST /admin/facturacion/arca/api/probar: autentica con WSAA y llama a WSFEv1 para comprobar la conexión y consultar los puntos de venta.
- POST /admin/facturacion/arca/api/puntos-de-venta/sincronizar: trae los puntos informados por ARCA y conserva la asignación local de sucursal.
- PATCH /admin/facturacion/arca/api/puntos-de-venta/<id>/sucursal: JSON { "branch_id": <id|null> }; el backend valida que la sucursal pertenezca al mismo comercio.

## Clientes SOAP y emisión segura

- WSAAClient genera un TRA de corta duración, lo firma como CMS/PKCS#7 con el certificado y clave privada y obtiene el ticket de acceso.
- WSFEv1Client implementa llamadas SOAP 1.1, consulta de último comprobante autorizado, consulta de comprobante, consulta de puntos de venta y solicitud de CAE.
- El validador exige una sola factura por llamada, fecha y concepto válidos, CondicionIVAReceptorId, importes finitos, cuadre de totales y consistencia de las líneas de IVA/tributos.
- FiscalAuthorizationService toma el siguiente número desde ARCA, persiste el intento antes del envío y usa clave idempotente. Ante un timeout no reenvía a ciegas: consulta el comprobante y conserva el estado indeterminado si no puede confirmar el resultado.
- Una conexión mantiene un bloqueo fiscal hasta que se resuelve el intento. Un rechazo permite corregir y volver a intentar con otra clave idempotente, reutilizando el mismo número solo cuando ARCA confirmó el rechazo.
- qr_service.py genera el JSON/URL/PNG QR oficial únicamente para documentos con estado authorized y CAE de 14 dígitos.

## Ambientes y delegación formal

Los endpoints SOAP están separados para homologación y producción. El certificado de homologación debe obtenerse y asociarse al servicio WSFE desde las herramientas de prueba de ARCA. En producción, el certificado y la relación de servicio deben habilitarse mediante los mecanismos oficiales de ARCA. En el modo delegado, el CUIT emisor debe delegar el servicio WSFE al CUIT operador; la marca de confirmación en StockArMobile es una constancia operativa, no una validación automática de la delegación en los sistemas de ARCA.

No cargar certificados de producción ni cambiar el entorno de una empresa hasta completar pruebas de homologación. Cambiar modo, ambiente, CUIT emisor u operador invalida las credenciales/tickets de la conexión anterior.

## Alcance que sigue bloqueado deliberadamente

El gateway ya puede recibir un payload WSFEv1 completo desde un servicio de negocio confiable, pero no se conectó todavía al botón actual de emisión de ventas. El modelo comercial actual no aporta de forma completa y confiable, para cada venta histórica/nueva:

- documento y condición frente al IVA del receptor;
- nombre/razón social y domicilio fiscal del receptor;
- tratamiento tributario y alícuota aplicable por ítem;
- discriminación de bases imponibles, IVA y tributos;
- snapshot inmutable de los renglones y totales que se autorizarán.

No se debe inferir esta información desde el campo comercial Product.tax o desde el total de la venta. Antes de habilitar emisión desde el POS hay que incorporar los campos fiscales al maestro de clientes/productos, guardar snapshots de impuestos por línea al confirmar la venta y validar la letra/tipo de comprobante contra las condiciones fiscales de emisor y receptor. La autorización fiscal debe ser un paso explícito distinto del documento interno existente.

Tampoco se activó CAEA ni se implementó WSMTXCA. WSFEv1 se usa para comprobantes sin detalle de ítems; cuando el requisito sea transmitir detalle de ítems para los tipos alcanzados, evaluar WSMTXCA con su manual y pruebas específicas.

## Validación y despliegue

El baseline anterior a esta implementación en Codespaces fue: **1.278 passed, 4 skipped, 0 failed**. Es una referencia inicial, no valida estos cambios nuevos. La rama debe pasar Actions (compilación, auditoría de dependencias, seguridad estática, chequeo de una sola cabeza Alembic y suite completa) y las nuevas pruebas fiscales deben ejecutarse en Codespaces. No ejecutar migraciones contra producción ni desplegar hasta que esas verificaciones estén verdes y se revise el diff.

## Fuentes oficiales de referencia

- ARCA — Webservices de factura electrónica: https://www.arca.gob.ar/ws/documentacion/ws-factura-electronica.asp
- ARCA — Homologación externa y manuales de desarrollador: https://www.arca.gob.ar/ws/documentacion/homologacion-externa.asp
- ARCA — Especificación QR: https://www.arca.gob.ar/fe/qr/documentos/QRespecificaciones.pdf
- ARCA — Consideraciones para solicitud de autorización y puesta a disposición del comprobante: https://www.arca.gob.ar/fe/emision-autorizacion/consideraciones.asp
