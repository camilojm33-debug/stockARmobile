# Simulación técnica ARCA: Facturas A, B y E

**Alcance:** pruebas automatizadas con datos sintéticos. No utiliza certificados reales, no llama a ARCA, no consume numeración fiscal y no emite CAE válidos.

## Matriz

- **Factura A:** recorre el constructor fiscal real, valida el payload WSFEv1, utiliza un cliente WSFEv1 simulado, persiste el comprobante en la base efímera de tests, verifica el evento de autorización, concilia una respuesta simulada de consulta, construye el QR y genera PDF.
- **Factura B:** ejecuta el mismo recorrido con receptor consumidor final y precio con IVA incluido.
- **Factura E:** ejecuta una simulación de contrato WSFEXv1 con un adaptador de prueba aislado. Comprueba los campos de exportación, la respuesta con CAE, la consulta y el reproceso con el mismo identificador. También verifica que el constructor actual de StockArMobile rechaza Factura E y no intenta enviarla por WSFEv1.

## Límite importante de la Factura E

La prueba E no significa que StockArMobile ya pueda emitir Facturas E. El código funcional actual implementa WSFEv1 para A/B/C y rechaza factura_e. ARCA separa los servicios: WSFEv1 atiende A/B/C/M; WSFEXv1 atiende comprobantes E. La integración productiva de E requiere un cliente WSFEXv1 independiente, autenticación WSAA con servicio wsfex, catálogo de parámetros de exportación, punto de venta específico FEEWS, persistencia propia del pedido/respuesta y conciliación/reproceso con el identificador Cmp.Id.

El PDF y el QR de exportación también requieren una revisión de los datos específicos del comprobante E, moneda/cotización, país/destinatario y fecha de pago antes de considerarlos listos.

## Próximas etapas para habilitar E en el producto

1. Implementar cliente WSFEXv1 separado del cliente WSFEv1 y su autenticación WSAA wsfex.
2. Implementar constructor de exportación para bienes/servicios/otros, monedas, país, identificación fiscal extranjera, ítems, fecha de pago, permisos e Incoterms cuando correspondan.
3. Modelar puntos de venta de exportación FEEWS separados de los POS nacionales WSFEv1.
4. Persistir Cmp.Id, numeración, CAE, vencimiento, moneda, cotización y respuesta WSFEX; resolver timeout/reproceso sin duplicar.
5. Adaptar conciliación, resumen de estado, PDF y QR al esquema WSFEXv1.
6. Agregar homologación real con credenciales autorizadas de exportación, siempre con producción bloqueada hasta aprobación fiscal.

## Fuentes técnicas oficiales revisadas

- ARCA, documentación de webservices: https://www.arca.gob.ar/ws/documentacion/ws-factura-electronica.asp
- ARCA, Manual WSFEXv1 para desarrolladores, revisión 3.1.1 (18/08/2025): https://www.arca.gob.ar/ws/documentacion/manuales/WSFEX-Manualparaeldesarrollador_V3.1.1_ARCA.pdf
- ARCA, Monotributo / facturación: https://www.arca.gob.ar/monotributo/ayuda/facturacion.asp
