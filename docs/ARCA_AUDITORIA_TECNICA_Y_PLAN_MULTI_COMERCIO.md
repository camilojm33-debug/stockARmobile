# Auditoría técnica y plan de integración ARCA multi-comercio

**Fecha:** 2026-11-29  
**Repositorio:** `camilojm33-debug/stockARmobile`  
**Rama base revisada:** `main`  
**Alcance:** auditoría de solo lectura del módulo de facturación comercial y definición de implementación para conexión propia y delegada.

## 1. Resumen ejecutivo

StockArMobile ya tiene una base de gestión documental comercial multiempresa: configuración por empresa, puntos de venta, sucursales, numeración interna, centro de documentos, reportes y asociación de comprobantes con ventas.

**No existe todavía una integración técnica comprobada con ARCA.** No se identificaron clientes WSAA/WSFEv1, obtención de TA, firma CMS, autorización CAE ni consulta oficial del último comprobante autorizado. La configuración electrónica usa valores de presentación como `coming_soon`, `connected=false` y ambiente `homologacion`.

La función actual `BusinessBillingService.issue_sale_document()` crea un registro interno, consume una secuencia propia y marca `Sale.comprobante_emitido=True`. Eso no acredita autorización fiscal. Este comportamiento debe preservarse para documentos comerciales no fiscales, pero separarse de la futura emisión fiscal para evitar que una factura interna se muestre como autorizada por ARCA.

**Recomendación:** no reemplazar el módulo actual. Incorporar una capa fiscal independiente (Fiscal Gateway) y migrar el estado fiscal de forma compatible, manteniendo el centro documental como interfaz común.

## 2. Inventario observado

### 2.1 Modelos y datos existentes

- `Company`: contiene CUIT/datos fiscales básicos (`tax_id`, `legal_name`, domicilio y datos relacionados).
- `Branch`: sucursales pertenecientes a una empresa.
- `Sale`: incluye `requiere_comprobante`, `tipo_comprobante`, `observacion_comprobante` y `comprobante_emitido`.
- `BusinessDocumentSequence`: secuencia interna con unicidad por empresa, tipo de documento y punto de venta.
- `BusinessDocument`: registro documental asociado a empresa, sucursal, origen, tipo, punto de venta, número, estado, importe y metadatos.
- Migraciones existentes: `20260716_04_sales_comprobante_fields.py` y `20260729_02_business_billing_documents.py`.

### 2.2 Servicios y rutas relevantes

- `services/business_billing_service.py`: configuración, centro documental, numeración interna, emisión interna desde ventas y reportes.
- `company_billing.py`: rutas de configuración, consulta y emisión interna del comprobante de venta.
- `services/sales/receipt_service.py`: generación de tickets/recibos comerciales; no es un cliente fiscal ARCA.
- `services/invoice_service.py`: facturación de suscripciones SaaS; no debe reutilizarse como facturación fiscal de los comercios.
- `sales.py` y `services/sales/sale_service.py`: ciclo de ventas y flags de solicitud/emisión.
- `tests/test_multibranch.py` y `tests/test_prelaunch_critical_regressions.py`: cobertura de numeración documental, asignación de PV por sucursal y centro de documentos.

### 2.3 Hallazgos críticos

1. **Estado ambiguo:** `comprobante_emitido` puede interpretarse como comprobante fiscal emitido, aunque el servicio actual solo registra un documento interno.
2. **Numeración duplicada conceptualmente:** existe numeración interna propia. La numeración ARCA debe derivarse del último autorizado por ARCA para CUIT emisor + PV + tipo; no debe avanzar independientemente como si fuese oficial.
3. **Configuración sensible en JSON:** `billing_business` se persiste dentro de `Company.preferences_json`. No guardar certificados, claves privadas, tokens WSAA ni secretos allí.
4. **CUIT emisor y modo de conexión ausentes:** el modelo actual no diferencia credenciales propias de una empresa de una autorización delegada al CUIT operador.
5. **Sin trazabilidad de autorización:** faltan estados de solicitud, CAE/CAEA real, vencimiento, respuesta ARCA, request idempotente, consultas de reconciliación y eventos.
6. **Sucursal/PV:** ya existe una lógica comercial de asignación de PV por sucursal; debe evolucionar a una relación fiscal explícita, sin inferir asignaciones por texto libre del nombre de sucursal.
7. **Separación de responsabilidades:** no mezclar facturación SaaS, ticket comercial y factura fiscal.

## 3. Arquitectura objetivo

Una sola interfaz de emisión y consulta, con dos modos de conexión por empresa:

### Modo A — credenciales propias del comercio

- El comercio aporta certificado y clave privada para el CUIT emisor.
- La aplicación valida identidad, vigencia, ambiente y asociación del certificado al web service.
- El CUIT emisor se toma de la conexión fiscal verificada, nunca de un dato libre enviado por el navegador.

### Modo B — delegación formal al CUIT operador

- El comercio realiza en ARCA la delegación del servicio al CUIT operador de StockArMobile.
- Se registra evidencia/estado de la autorización y su vigencia.
- La credencial del operador permite autenticarse, pero el emisor del comprobante sigue siendo el CUIT del comercio representado.
- No se debe emitir bajo el CUIT del operador por el solo hecho de usar sus credenciales.
- La disponibilidad de este esquema queda condicionada a validar con ARCA y asesoría fiscal/legal el alcance de la delegación y la operatoria contractual del servicio.

### Componentes

```
Venta confirmada
  -> FiscalApplicationService
      -> TenantFiscalConnectionResolver
      -> FiscalCredentialVault
      -> FiscalDocumentValidator
      -> FiscalNumberingService
      -> ARCA WSAA adapter
      -> ARCA WSFEv1 adapter
      -> FiscalAuthorization/Reconciliation
      -> Persistencia de documento y eventos
  -> Centro documental / PDF / QR / envío
```

La capa de negocio no debe hablar directamente con SOAP ni manejar claves privadas.

## 4. Modelo de datos propuesto

Crear modelos/migraciones nuevas sin borrar ni renombrar las tablas actuales:

- `FiscalConnection`: `company_id`, `mode` (own/delegated), `environment`, `issuer_cuit`, `operator_cuit`, `status`, timestamps y referencia a autorización.
- `FiscalCredential`: conexión, secreto cifrado o referencia a vault externo, fingerprint, vencimiento, versión y estado. Nunca exponer material secreto en serialización/API.
- `FiscalAuthorization`: CUIT representado, CUIT operador, servicio delegado, evidencia, fecha de verificación, estado y revocación.
- `FiscalPointOfSale`: empresa/conexión, sucursal, número, tipo de sistema, estado y validación contra ARCA.
- `FiscalAuthTicket`: cache controlada de TA por servicio/ambiente/identidad, expiración y referencia segura; no guardar tokens en logs.
- `FiscalDocument`: company, sale/source, CUIT emisor, PV, tipo ARCA, número, fecha, moneda, importes, estado, CAE/CAEA, vencimiento, QR/datos de autorización, idempotency key y ambiente.
- `FiscalDocumentEvent`: transición de estado, actor, motivo, códigos y correlación.
- `FiscalWebserviceLog`: metadatos técnicos redactados, latencia, servicio, ambiente, request/correlation id y resultado; nunca certificados, claves ni TA completos.

Restricciones/índices:
- unicidad fiscal por `issuer_cuit + pos_number + doc_type + document_number + environment`;
- unicidad de idempotencia por operación de emisión;
- índice de documentos por `company_id + issued_at`;
- validar consistencia de company_id en todas las relaciones;
- usar transacciones y bloqueo al reservar/coordinar emisión, pero reconciliar siempre contra el último autorizado ARCA.

## 5. Flujos funcionales

### Conexión

1. Administrador de empresa elige modo propio o delegado.
2. Se valida CUIT y rol autorizado.
3. Se carga certificado/clave mediante canal seguro; se valida par criptográfico, vigencia y CUIT.
4. Se comprueba asociación/delegación del web service.
5. Se prueba autenticación en homologación.
6. Se habilita el estado conectado solo después de una prueba exitosa.
7. Producción requiere una habilitación explícita y controles adicionales.

### Emisión

1. Validar venta confirmada, importes, moneda, condición IVA, receptor y tipo de comprobante.
2. Resolver empresa, conexión, CUIT emisor y PV desde servidor.
3. Verificar que el PV existe y corresponde a la sucursal configurada.
4. Obtener/reutilizar TA vigente mediante WSAA.
5. Consultar último comprobante autorizado por CUIT/PV/tipo.
6. Construir solicitud WSFEv1 con número siguiente y datos fiscales.
7. Enviar con clave de idempotencia y persistir intento antes/después de la llamada.
8. Si ARCA autoriza, guardar CAE y vencimiento y marcar autorizado.
9. Si rechaza, guardar códigos/mensajes y permitir corrección controlada.
10. Si hay timeout o respuesta incierta, marcar `unknown/pending_reconciliation`, consultar a ARCA antes de reintentar. Nunca repetir a ciegas.
11. Generar representación PDF/QR únicamente desde datos autorizados y conservar el payload de respuesta.
12. Registrar eventos y auditoría.

### Notas de crédito/débito

No permitir que una anulación interna borre o revierta una factura autorizada. La corrección fiscal requiere el comprobante relacionado y el flujo fiscal correspondiente. Las reglas de tipos/letras y relación entre comprobantes deben validarse con la normativa aplicable.

## 6. Plan de implementación por archivos

### Fase 0 — cerrar ambigüedad y compatibilidad

- Revisar `services/business_billing_service.py`, `company_billing.py`, `sales.py`, `services/sales/sale_service.py` y templates del centro documental.
- Introducir un campo/estado explícito de naturaleza documental (comercial vs fiscal) o una relación clara con `FiscalDocument`.
- Mantener `BusinessDocument` para el centro documental y documentos comerciales; no afirmar que el documento está autorizado fiscalmente.
- Dejar `Sale.comprobante_emitido` en compatibilidad temporal, con definición documentada y migración posterior sin romper reportes existentes.

### Fase 1 — persistencia fiscal

- `app.py`: modelos fiscales nuevos o módulo de modelos separado conforme a la organización actual.
- `migrations/versions/*_fiscal_connections.py`: conexiones, autorizaciones, PV fiscales, documentos, eventos y logs.
- Tests de aislamiento multiempresa, FK, índices, unicidad e idempotencia.
- Backfill: no convertir documentos internos históricos en facturas ARCA; quedan identificados como internos/no autorizados.

### Fase 2 — seguridad y credenciales

- `services/fiscal/credential_vault.py`: interfaz de vault/cifrado autenticado.
- Clave maestra fuera de la base de datos, provista por secret manager/env seguro; rotación y versionado.
- En Render, configurar secretos únicamente después de definir mecanismo de vault y política de rotación.
- Redacción de logs, límites de tamaño/tipo de archivo, validación de certificados y permisos administrativos.
- Tests para confirmar que respuestas, logs, HTML y JSON nunca exponen secretos.

### Fase 3 — clientes ARCA

- `services/fiscal/wsaa_client.py`: CMS/TRA, loginCms, cache TA y renovación.
- `services/fiscal/wsfev1_client.py`: FECompUltimoAutorizado, FECAESolicitar, consultas y mapeo de errores.
- Adaptadores separados por homologación/producción.
- Timeouts, TLS, retries solo en operaciones seguras y circuit breaker.
- Contratos/mocks SOAP y pruebas de integración contra homologación.

### Fase 4 — orquestación y UI

- `services/fiscal/connection_resolver.py`
- `services/fiscal/authorization_service.py`
- `services/fiscal/document_numbering.py`
- `services/fiscal/reconciliation_service.py`
- `routes/fiscal.py` o blueprint fiscal dentro de la estructura existente.
- Pantallas: conexión, modo, certificado (sin volver a mostrar clave), delegación, ambiente, PV/sucursal, prueba de conexión, estado y diagnóstico.
- Centro documental: distinguir claramente “interno”, “pendiente ARCA”, “autorizado ARCA”, “rechazado” y “requiere conciliación”.

### Fase 5 — representación fiscal y operación

- PDF fiscal con datos autorizados, CAE, vencimiento y QR conforme a especificación vigente.
- Notas de crédito/débito y relación con documento origen.
- Reconciliación periódica/manual de intentos inciertos.
- Exportación y auditoría por empresa, sucursal, PV y CUIT emisor.

### Fase 6 — homologación y producción

- Pruebas con CUIT de prueba, certificados de homologación y servicios habilitados.
- Casos A/B/C, consumidor final, responsable inscripto, exentos, percepciones/tributos, redondeos, moneda, PV múltiples, notas de crédito, errores y timeouts.
- Piloto con una empresa y una sucursal; luego modo delegado con autorización real; luego expansión.
- Activación de producción por empresa con checklist, aprobación y monitoreo.

## 7. Estrategia de pruebas y criterios de aceptación

- Aislamiento: ningún usuario/empresa puede leer o emitir usando conexión, certificado, PV o documento de otra empresa.
- Identidad: CUIT emisor siempre resuelto desde conexión verificada en servidor.
- Delegación: sin autorización activa no se puede emitir en modo delegado.
- Numeración: cada combinación CUIT/PV/tipo se consulta y reconcilia con ARCA; dos procesos concurrentes no duplican comprobantes.
- Idempotencia: reenvío de la misma operación no genera otra factura.
- Timeout: se consulta estado antes de reintentar.
- Seguridad: secretos no aparecen en DB en claro, logs, HTML, respuestas API ni trazas.
- Compatibilidad: tickets, recibos, presupuestos, centro documental, reportes, ventas y suscripciones SaaS siguen funcionando.
- Pruebas automatizadas de regresión completas y pruebas de integración en homologación.
- Producción: no habilitar hasta tener resultados de homologación documentados y aprobación operativa.

## 8. Decisiones técnicas que se deben mantener

- Empezar con WSFEv1 para comprobantes compatibles con el alcance del servicio; evaluar WSMTXCA solo si se necesita transmitir detalle de ítems al web service.
- El PDF propio puede mostrar detalle de ítems aunque el servicio usado no transmita cada ítem, siempre que los datos representados sean consistentes con lo autorizado.
- Homologación y producción deben tener credenciales, endpoints, tickets y estados separados.
- Los tickets WSAA son temporales; cachear según expiración real y renovar de forma segura.
- El operador delegado no se convierte por eso en emisor fiscal.
- No emitir automáticamente desde la venta hasta que exista conexión válida, datos fiscales completos y consentimiento/configuración de la empresa.

## 9. Bloqueos externos antes de producción

1. CUIT del operador y definición legal/contractual del servicio.
2. Certificados de homologación y producción correspondientes.
3. Asociación de certificados al web service correcto.
4. Delegación formal de servicios por cada comercio para el modo delegado.
5. Alta y configuración de puntos de venta ARCA de cada emisor.
6. Validación profesional de condiciones fiscales, tipos de comprobante y responsabilidades.
7. Secret manager/vault y política de respuesta ante compromiso o expiración de claves.

## 10. Estado de este trabajo

- Auditoría de código: realizada sobre los archivos y referencias listados en el inventario.
- Cambios de lógica de negocio: ninguno.
- Migraciones: ninguna.
- Tests: no ejecutados en esta etapa de auditoría documental.
- Deploy: no realizado.
- Emisión ARCA real: no disponible todavía.

Este documento define la ruta de implementación y los controles de seguridad; no constituye certificación fiscal ni reemplaza validación con documentación vigente de ARCA y asesoramiento contable/legal.
