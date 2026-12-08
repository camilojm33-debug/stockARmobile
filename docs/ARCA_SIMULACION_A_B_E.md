# Simulación técnica ARCA: comprobantes A, B, C y E

**Estado:** pruebas automatizadas con datos y respuestas sintéticas. No utilizan certificados reales, no llaman a ARCA, no consumen numeración fiscal ni generan CAE válidos.

## Qué cubre la matriz

- **Factura A:** recorre el constructor fiscal y la validación WSFEv1 con emisor Responsable Inscripto y receptor Responsable Inscripto. Usa un cliente simulado, persiste el comprobante en la base efímera de tests y verifica autorización, consulta, QR y PDF.
- **Factura B:** recorre el mismo circuito con emisor Responsable Inscripto, receptor consumidor final y precio con IVA incluido.
- **Factura C:** recorre el constructor y la autorización WSFEv1 con un emisor de prueba Monotributista. Verifica tipo 11, IVA no discriminado (ImpIVA=0), persistencia, CAE sintético, consulta, QR y PDF.
- **Factura E:** prueba el flujo implementado con el adaptador WSFEXv1 independiente: campos de exportación, autorización simulada, consulta y reintento idempotente con el mismo identificador. También cubre los controles de confirmación, condición fiscal y protección ante resultados ambiguos.

Las pruebas de construcción también comprueban que un emisor Monotributista no pueda generar Facturas A o B y que un Responsable Inscripto no pueda generar Factura C.

## Alcance real de Factura E en StockArMobile

La integración productiva de software está implementada por separado de WSFEv1:

- Servicio WSAA `wsfex` y tickets independientes de WSFE.
- Punto de venta de exportación FEEWS separado de los puntos domésticos.
- Catálogos WSFEX para países, monedas, cotizaciones, unidades e idiomas.
- Factura E tipo 19 para **exportación de servicios** (Tipo_expo=2), creada desde una venta confirmada.
- Snapshot fiscal inmutable, reserva de identificador y numeración, bloqueo e idempotencia.
- Conciliación por FEXGetCMP antes de repetir una solicitud con resultado incierto.
- PDF y QR construidos a partir de los datos WSFEX persistidos.

**La matriz automatizada demuestra el contrato y los controles del software; no acredita que una CUIT, certificado, delegación o punto de venta real esté habilitado por ARCA.** La homologación real con credenciales autorizadas y la validación fiscal del emisor siguen pendientes antes de considerar habilitada la emisión con ARCA.

## Límites actuales

- Esta fase admite exportación de **servicios** (Tipo_expo=2). No habilita exportación de bienes (Tipo_expo=1), otros conceptos, notas de crédito/débito de exportación, permisos aduaneros ni reglas simplificadas.
- Para emisores Monotributo (condición IVA 6), WSFEX queda bloqueado. El sistema orienta al circuito de ARCA Comprobantes en Línea y permite marcar la venta como emitida manualmente después de que el usuario confirme la autorización externa.
- La compuerta de producción permanece cerrada. Las pruebas CI no modifican credenciales, variables de Render ni documentos fiscales reales.
- Ante un estado pendiente/desconocido, se consulta el mismo intento persistido; no se debe volver a enviar a ciegas ni crear una segunda factura.

## Próximo paso para homologación

1. Confirmar el régimen fiscal de la CUIT emisora y que ARCA habilite WSFEXv1 para esa CUIT.
2. Verificar certificado, clave, delegación WSAA para `wsfex` y punto de venta FEEWS en homologación.
3. Sincronizar y asignar el punto de venta de exportación a la sucursal correspondiente.
4. Ejecutar una operación de prueba que represente una exportación efectiva de servicios, verificar los datos del comprador exterior y consultar el resultado desde StockArMobile.
5. Revisar el comprobante autorizado y su PDF/QR; conservar producción bloqueada hasta la aprobación fiscal y operativa.

## Documentación relacionada

- [Integración WSFEXv1 y uso de Factura E](ARCA_WSFEXV1_FACTURA_E.md)
- [Documentación de Web Services de ARCA](https://www.arca.gob.ar/ws/documentacion/ws-factura-electronica.asp)
- [Manual técnico WSFEXv1](https://www.arca.gob.ar/fe/ayuda/documentos/manual-desarrollador-WSFEXv1.pdf)
