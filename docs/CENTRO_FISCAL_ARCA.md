# Centro fiscal ARCA de StockArMobile

## Objetivo
Centralizar la preparación fiscal de cada empresa y hacer visible el progreso de homologación sin mezclar credenciales entre comercios.

## Experiencia
La entrada principal es **Mi Empresa → Facturación → Centro fiscal ARCA**. La configuración fiscal y la integración se muestran como etapas de una misma puesta en marcha:
1. Datos fiscales del emisor.
2. Modalidad y ambiente.
3. Certificado/clave o credencial del operador delegado.
4. Autenticación WSAA y respuesta de WSFEv1.
5. Sincronización de puntos de venta y vínculo a sucursales.

La pestaña de configuración fiscal contiene orientación para transcribir la constancia de inscripción. La pantalla heredada de Mi Empresa ya no presenta un estado falso de "Próximamente disponible"; deriva al centro fiscal unificado.

## Seguridad y aislamiento
- Las operaciones usan el contexto de empresa autenticado y los endpoints existentes con permisos de administrador.
- Las claves privadas se cargan como archivos, se validan y se cifran antes de persistirse.
- El resumen de estado expone únicamente si hay un ticket WSAA vigente; nunca expone token ni firma.
- La autenticación usa WSAA y la consulta de puntos usa WSFEv1. La prueba no emite comprobantes ni genera CAE.
- Los puntos se consultan y mantienen asociados a la empresa; el vínculo a sucursales conserva validación de pertenencia.
- Los secretos del operador delegado permanecen en el entorno servidor.

## Alcance y límites
El progreso de UI es una guía operativa, no una certificación oficial ni una habilitación de emisión productiva. La disponibilidad de emisión continúa dependiendo de validaciones de receptor, impuestos, comprobantes y controles del gateway. Homologación y producción usan certificados distintos; el servidor debe conservar su guardia de producción.

## Pruebas
tests/test_fiscal_center_ux.py protege los textos/contratos principales de navegación, pasos, formularios y la respuesta de estado sin secretos. Debe ejecutarse junto con las suites fiscales completas y CI del repositorio antes de integrar o desplegar.


## Perfiles fiscales independientes

Una empresa puede conservar simultáneamente más de un perfil de conexión por ambiente:
- Certificado propio del comercio.
- Certificado de operador delegado de StockArMobile.

Cada perfil tiene su propia conexión, credencial, ticket WSAA, estado, puntos domésticos y puntos FEEWS. Las claves privadas del operador siguen siendo secretos centrales de Render; nunca se almacenan en las tablas de credenciales del comercio.

Solamente un perfil puede quedar **seleccionado para emitir** nuevas operaciones. Los perfiles disponibles se pueden consultar y probar individualmente sin cambiar el perfil principal. La selección valida que el perfil esté listo y bloquea el cambio si existe una emisión en curso o un intento fiscal pendiente/indeterminado para la misma CUIT y ambiente.

El cambio entre certificado propio y operador delegado no elimina credenciales, tickets ni puntos de venta del perfil anterior. Las autorizaciones y notas históricas permanecen ligadas al perfil que realizó la operación original.

La migración `20261209_01_fiscal_dual` conserva como seleccionado el perfil único que ya existía. La numeración activa se protege por identidad fiscal (CUIT, ambiente, tipo, punto de venta y número), no por el certificado utilizado, para evitar duplicados al alternar modalidades.


## Controles de readiness y preflight

El estado de conexión diferencia tres validaciones que no deben confundirse:

- **WSAA vigente:** el ticket no venció y su huella de certificado coincide con el certificado actualmente configurado.
- **WSFEv1 probado:** se completó una consulta autenticada de solo lectura y la evidencia quedó asociada a la huella del certificado actual. Renovar el certificado invalida esa evidencia.
- **Puntos de venta:** cada sucursal activa que opera debe tener exactamente un punto fiscal doméstico activo asignado. En una empresa sin sucursales se requiere un único punto sin sucursal asignada.

La prueba desde el Centro Fiscal puede ejecutarse antes de habilitar la autorización productiva individual, siempre que la protección global de producción esté activa. El preflight obtiene o renueva WSAA y consulta parámetros de WSFEv1; no llama a FECAESolicitar, no reserva numeración y no solicita ni emite un CAE. La autorización individual sigue siendo una etapa separada.

### Factura E / WSFEX

La preparación de exportación se informa por separado de la preparación doméstica WSFEv1. Se muestra la vigencia del ticket WSFEX con la huella del certificado actual y la asignación de un punto de venta de exportación por sucursal. La aplicación no considera la emisión E funcionalmente lista hasta que exista una prueba WSFEX específica; ticket y punto de venta por sí solos no acreditan esa prueba.

### Carga masiva de datos fiscales

Las planillas de productos incluyen:

- fiscal_iva_treatment: gravado, exento o no_gravado.
- fiscal_iva_rate_id: ID de alícuota ARCA 3, 4, 5, 6, 8 o 9.
- fiscal_price_includes_iva: Sí o No.

Para tratamientos gravados se requiere alícuota y definición de si el precio incluye IVA. Los productos exentos o no gravados no deben llevar alícuota ni marca de IVA en precio. Estos campos no alteran el precio comercial ni el stock.

Las planillas de clientes incluyen fiscal_legal_name, fiscal_doc_type, fiscal_doc_number y fiscal_iva_condition_id. Los IDs se importan como enteros positivos y el número de documento se normaliza a dígitos. Las celdas fiscales vacías no borran datos fiscales que ya existían en el cliente.
