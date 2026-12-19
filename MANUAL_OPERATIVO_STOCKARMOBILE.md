# Manual operativo de StockArMobile

**Alcance:** guía inicial basada en pantallas, rutas, permisos y servicios identificados en el repositorio. El servicio web de Render fue verificado LIVE en el SHA `56fe5e749038e3aa43c851039ea37db7f5f4cdd4` (deploy `dep-dcita3vlot8c73dk9a70`, 2026-12-19). La auditoría no completó recorridos visuales con navegador ni con una cuenta de cliente; los nombres de navegación deben confirmarse visualmente antes de distribuir esta guía como manual definitivo.

## 1. Roles y límites

- **Superadmin:** administra empresas, catálogo de planes, procesos SaaS y habilitación fiscal productiva. La emisión productiva depende además de la guardia global.
- **Administrador de empresa:** configura datos del comercio, usuarios, permisos, productos, ventas y configuración fiscal.
- **Empleado:** accede a las funciones permitidas por su matriz. El permiso `arca_pos` permite emitir/consultar CAE y descargar PDF fiscal, pero no concede acceso a certificados, claves, delegaciones ni configuración fiscal.
- **Soporte técnico:** no debe solicitar contraseñas, claves privadas, tokens, firmas WSAA ni credenciales de Mercado Pago.

## 2. Puesta en marcha de la empresa

1. El administrador inicia sesión con la cuenta de empresa habilitada.
2. Completa los datos de empresa, contacto y facturación desde el área administrativa.
3. Revisa el plan, sus límites de usuarios/productos/clientes/sucursales y fecha de vigencia.
4. Crea usuarios empleados y asigna sólo los permisos necesarios.
5. Crea sucursales antes de vincular inventario, caja y puntos de venta fiscales.
6. Carga productos, precios, códigos, impuestos aplicables y stock inicial.
7. Carga clientes y sus datos fiscales cuando corresponda.
8. Configura caja y prueba ventas internas con datos de prueba antes de operar.
9. Verifica reportes y exportaciones con una cuenta autorizada.

La disponibilidad de cada función depende del estado real de plan/empresa y sus límites; no inferirla sólo de una pantalla visible.

## 3. POS y ticket comercial

1. Ingresar al área Ventas/POS con un usuario que tenga permiso de ventas.
2. Seleccionar cliente si la operación lo requiere.
3. Agregar productos y cantidades; revisar precio, descuento, total y sucursal.
4. Seleccionar forma de pago y caja según el procedimiento del comercio.
5. Confirmar la venta una sola vez; ante respuesta ambigua, consultar el estado antes de repetir.
6. Confirmar que la venta quedó guardada y que los movimientos de caja/stock corresponden.
7. Si no se emitió un CAE autorizado, entregar ticket comercial, sin presentarlo como factura fiscal.

## 4. Habilitar empleados para ARCA en POS

1. El administrador abre la gestión de usuarios/permisos.
2. Activa únicamente el permiso **Facturación ARCA desde POS** (`arca_pos`) para el empleado autorizado.
3. El empleado ingresa al POS y usa el tipo de documento que el comercio habilitó.
4. El permiso no debe dar acceso a configuración fiscal, credenciales, claves privadas ni delegación.
5. Si el empleado no ve el control, comprobar permiso, perfil ARCA seleccionado, tipo de documento habilitado y sucursal/POS.

## 5. Centro fiscal ARCA

La guía de navegación del código/documentación es **Mi Empresa → Facturación → Centro fiscal ARCA**.

### Datos y conexión

1. Revisar CUIT, razón social, domicilio y condición fiscal del emisor.
2. Habilitar sólo los tipos de documento que el comercio realmente utiliza.
3. Crear un perfil de homologación y elegir modo certificado propio u operador delegado.
4. Completar el proceso detallado en [AUDITORIA_ARCA.md](./AUDITORIA_ARCA.md).
5. Ejecutar preflight de conexión (WSAA/WSFEv1) y verificar que sea de sólo lectura.
6. Sincronizar puntos de venta y asignar exactamente un punto activo por sucursal activa.
7. No pasar a producción hasta aprobación fiscal y habilitación de Superadmin.

### Emisión desde una venta

1. Registrar la venta en el POS y seleccionar Factura A, B o C que esté habilitada.
2. En la pantalla de resultado/venta, iniciar la emisión de CAE cuando exista perfil y punto listos.
3. Si la respuesta es pendiente o indeterminada, usar **Consultar ARCA**; no volver a enviar una nueva factura.
4. Si ARCA rechaza, corregir los datos indicados y reconciliar el intento antes de crear otro.
5. Sólo cuando el documento muestre `authorized` y CAE persistido debe considerarse comprobante autorizado.
6. Descargue PDF o imprima el ticket fiscal; verificar CAE, vencimiento, ambiente y QR.
7. Si no hay autorización, emitir únicamente el ticket comercial permitido por el flujo; nunca inventar CAE/QR.

## 6. Certificado propio

- El comercio mantiene custodia de su certificado/clave y asocia el certificado al servicio correspondiente en ARCA.
- Cargar certificado PEM y clave privada PEM sólo por el formulario protegido del Centro Fiscal.
- El servidor valida CUIT, vigencia y coincidencia criptográfica, y cifra el material persistido.
- No enviar la clave privada por correo, mensajería, soporte ni capturas.
- La rotación de certificado requiere volver a probar WSAA/WSFEv1 y puntos; la evidencia anterior puede invalidarse.

## 7. Operador delegado

- El responsable fiscal del comercio debe completar la delegación/relación formal en ARCA.
- StockArMobile carga el certificado/clave del operador desde secretos centrales de servidor; el empleado/admin tenant no debe cargarlos ni recibirlos.
- Confirmar delegación en el Centro Fiscal sólo después de verificar el trámite oficial.
- Comprobar CUIT del emisor, CUIT del operador, servicio, ambiente y POS antes de probar.
- La confirmación dentro del sistema no es prueba de que ARCA haya otorgado la relación.

## 8. Mercado Pago y suscripciones

1. El administrador usa el portal de suscripción y checkout existentes.
2. Para revisar estado, dar prioridad a notificación firmada y reconciliación, no a la URL de retorno del navegador.
3. Un pago pendiente no equivale a pago aprobado ni habilita acceso pagado.
4. No repetir checkout después de timeout sin comprobar si Mercado Pago creó una operación.
5. Cancelación, renovación y cambio de plan deben verificar estado local y remoto.
6. Nunca cambiar o probar estos flujos con una cuenta real durante una auditoría.

Más detalles y estados pendientes en [AUDITORIA_MERCADO_PAGO.md](./AUDITORIA_MERCADO_PAGO.md).

## 9. Agentes IA

- La disponibilidad depende del plan, cuota, agente activado y proveedor configurado.
- El uso de herramientas puede consultar datos de empresa; usar siempre usuarios/contextos correctos y no compartir información entre comercios.
- Herramientas que afectan precios, campañas, checkout u operaciones sensibles requieren permisos/aprobación; no confirmar acciones que el sistema no registró.
- Si el proveedor falla, no duplicar pedidos/acciones; verificar conversación y estado persistido.
- El proveedor/modelo efectivo y sus costes productivos no se verificaron en esta auditoría.

## 10. Copias y problemas operativos

- Antes de restaurar, confirmar empresa, alcance, fecha, base destino y autorización.
- Restaurar únicamente en ambiente aislado hasta validar integridad.
- No restaurar backup de un comercio sobre otro ni ejecutar comandos destructivos en producción.
- Ante CAE pendiente/unknown, no reintentar: conservar clave y consultar/reconciliar.
- Ante problema de pago, no activar manualmente sin verificar evento firmado y estado remoto.
- Escalar a soporte adjuntando hora, empresa ID, ruta/acción y error saneado; quitar CUIT completa, teléfono, correo, tokens, certificados y claves.
- Antes de comunicar que el servicio está operativo, revisar [CHECKLIST_GO_LIVE.md](./CHECKLIST_GO_LIVE.md).

## 11. Qué debe completarse antes de distribuir el manual

- Recorrido visual de onboarding y pantallas con cada rol.
- Capturas saneadas de la versión desplegada y confirmación de etiquetas de navegación.
- Pruebas en navegador, POS, impresión térmica y PDF.
- Confirmación del proceso de soporte y recuperación con el responsable operativo.
