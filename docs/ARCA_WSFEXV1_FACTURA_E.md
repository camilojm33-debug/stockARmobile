# WSFEXv1 · Factura E de exportación de servicios

## Alcance de esta implementación

Esta primera fase incorpora un adaptador separado para ARCA WSFEXv1 y el flujo de Factura E de exportación de servicios:

- Tipo de comprobante 19 (Factura E).
- Tipo de exportación 2 (servicios).
- Autenticación WSAA separada con `service=wsfex`; el ticket WSFEv1 existente permanece independiente.
- Punto de venta de exportación FEEWS separado de los puntos domésticos WSFEv1.
- Consulta de catálogos de países, monedas, unidades e idiomas WSFEX.
- Para esta versión, emisión en pesos argentinos (PES) solamente. Las monedas extranjeras se bloquean antes de reservar/enviar un comprobante hasta verificar automáticamente el tipo vendedor divisa del Banco Nación del día hábil anterior.
- Construcción desde una venta confirmada y snapshot fiscal inmutable.
- Reserva de `Id` y numeración bajo el bloqueo de emisión existente.
- Registro previo al envío, idempotencia y conciliación por FEXGetCMP ante respuestas ambiguas. Una solicitud incierta no se reenvía automáticamente.
- PDF y QR construidos a partir de la fotografía inmutable de WSFEX.
- Pruebas con respuestas y CAE sintéticos. No se emite ningún comprobante real durante CI.

No se habilitan en esta etapa exportaciones de bienes (Tipo_expo=1), otros conceptos, notas de crédito/débito de exportación, permisos aduaneros, ni reglas simplificadas de exportación. Tampoco se redirige Factura E al cliente WSFEv1 doméstico.

## Cómo se usa en homologación

1. Configurar primero la conexión fiscal y confirmar que el ambiente sea homologación.
2. Comprobar con ARCA que la CUIT emisora y el certificado están habilitados para WSFEXv1 y que la delegación/autorización del servicio `wsfex` está concedida cuando corresponda.
3. En Centro fiscal ARCA, consultar/sincronizar los puntos FEEWS de exportación y asignar uno a la sucursal correspondiente. Los puntos domésticos no se reutilizan.
4. Registrar una venta real de prueba que represente una exportación efectiva de servicios, marcarla Factura E y abrir su detalle.
5. Completar los datos del comprador del exterior, seleccionar el país, moneda PES, unidad e idioma desde los catálogos vigentes de ARCA. Confirmar explícitamente que es una exportación de servicios.
6. No emitir en USD ni en otra moneda extranjera desde esta versión. Aunque el catálogo WSFEX/ARCA informe una cotización, el sistema bloquea la emisión porque todavía no verifica la fuente cambiaria exigida: tipo vendedor divisa del Banco Nación del día hábil anterior. No se genera número ni se solicita CAE para ese caso.
7. Enviar una sola vez. Ante estado pendiente/desconocido, usar la consulta del mismo intento; no crear una segunda factura. Si el PDF queda disponible, descargarlo desde el comprobante autorizado.

## Tratamiento de emisores monotributistas

La ayuda oficial de ARCA para monotributo indica que, para operaciones de exportación, corresponde Factura E y describe como modalidades del régimen Comprobantes en línea, Facturador móvil y controlador fiscal. ARCA identifica por separado el punto de venta **“Comprobantes de Exportación - Comprobante en Línea”**. Ese punto no es un punto FEEWS de WSFEXv1. La guía oficial de tipos de comprobante confirma que un monotributista puede emitir clase E por exportaciones.

Por eso, este adaptador WSFEXv1 **bloquea expresamente nuevas emisiones cuando el perfil fiscal del emisor tiene condición IVA 6 (Monotributo)**. En StockArMobile, esa venta muestra la instrucción de emitir en ARCA Comprobantes en línea y permite marcarla como emitida manualmente después de que ARCA la autorice. El dato no se marca como emitido antes de esa confirmación. Este flujo manual no guarda CAE ni numeración ARCA dentro de StockArMobile; solo actualiza la marca comercial existente.

Para la factura E del monotributista, la guía/régimen de ARCA debe seguirse para la modalidad del punto de venta y el tipo de cambio aplicable; no se debe aplicar automáticamente la regla de cotización del servicio WSFEX a una factura emitida por Comprobantes en línea.

El adaptador WSFEXv1 se reserva para emisores cuyo perfil y punto de venta estén habilitados por ARCA para Web Services FEEWS. El bloqueo de Monotributo se aplica tanto en el constructor como en el servicio de autorización; un intento WSFEX pendiente o desconocido preexistente sigue pudiendo conciliarse con FEXGetCMP y nunca se deja abandonado por el cambio de perfil.

## Controles de seguridad

- Las credenciales no se devuelven al navegador ni se guardan en las respuestas de API.
- No se cambia el servicio principal de la conexión doméstica; los tickets WSAA se almacenan por servicio.
- Se conservan los controles de tenant, certificado, ambiente, bloqueos de emisión e idempotencia ya existentes.
- Producción sigue bloqueada por la compuerta de configuración existente. Este PR no cambia variables de Render ni emite CAE reales.
- Ante timeout/resultado ambiguo, primero se consulta FEXGetCMP usando el intento persistido. No se vuelve a enviar la autorización a ciegas.

## Fuentes oficiales para revisar antes de producción

- ARCA, manual técnico WSFEXv1: https://www.arca.gob.ar/fe/ayuda/documentos/manual-desarrollador-WSFEXv1.pdf
- ARCA, Facturación para monotributistas: https://www.arca.gob.ar/monotributo/ayuda/facturacion.asp
- ARCA, modalidades de facturación del monotributo: https://www.arca.gob.ar/facturacion/monotributo/modalidades.asp
- ARCA, clases de comprobantes por tipo de emisor/receptor: https://www.arca.gob.ar/facturacion/regimen-general/comprobantes.asp
- ARCA, puntos de venta y sistema “Comprobantes de Exportación - Comprobante en Línea”: https://www.arca.gob.ar/facturacion/documentos/puntos-de-venta.pdf
- ARCA, facturación de exportaciones: https://www.arca.gob.ar/fe/ayuda/documentos/Factura_E.asp

Este documento describe alcance de software; no reemplaza la validación fiscal de la operación ni confirma que la CUIT de una empresa tenga el servicio habilitado.


## Restricción temporal de moneda extranjera — actualización 13 de diciembre de 2026

El servicio de autorización ahora falla de forma cerrada para cualquier moneda distinta de PES. La cotización indicativa devuelta por ARCA no demuestra por sí sola que se haya cumplido el control del tipo vendedor divisa del Banco Nación del día hábil anterior para servicios exportados en moneda extranjera.

La restricción se aplica antes de reservar numeración o solicitar autorización. Las operaciones WSFEX ya persistidas como `pending` o `unknown` siguen usando su flujo de conciliación original; no se deben abandonar ni generar claves nuevas.

Para reabrir monedas extranjeras debe implementarse y probarse una fuente oficial/fiable de cotización BNA, calendario de días hábiles, fecha aplicable, trazabilidad de la consulta y casos de error. Hasta entonces la interfaz y el mensaje de validación deben indicar que Factura E está limitada a servicios en PES. Esta restricción no habilita exportación de bienes.
