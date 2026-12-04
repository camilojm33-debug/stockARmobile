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
