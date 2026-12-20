# Revisión de seguridad y aislamiento - Fase 2

**Rama:** `fix/phase2-security-isolation-20261220`
**Línea base:** `f09b9423092f44a82593e61fc18bf80a38bbb43f`
**Alcance:** aislamiento entre empresas y sucursales, membresías, usuarios, roles, permisos, endpoints, exportaciones e importaciones.

## Hallazgo confirmado

| # | Severidad | Archivo | Líneas | Vulnerabilidad | Confianza |
|---|-----------|---------|--------|---------------|-----------|
| 1 | 🟡 MEDIUM | `reports.py` | 342 | Fórmulas XLSX/CSV sin neutralizar en exportación de clientes | 10/10 |

### Evidencia

El empleado con permiso `clients` puede guardar el nombre `=1+1`. Una exportación administrativa de `GET /reportes/clientes.xlsx` contiene la celda como fórmula (`data_type=f`) y la exportación CSV conserva el prefijo sin neutralización.

### Impacto

Al abrir la exportación en una hoja de cálculo, el valor controlado por un usuario podría interpretarse como fórmula.

### Corrección mínima recomendada

- Neutralizar valores de texto que comiencen con `=`, `+`, `-`, `@`, tabulación o retorno de carro.
- Exportar esas celdas como texto literal en XLSX.
- Aplicar la misma neutralización en CSV.
- Agregar regresiones que cubran nombres legítimos y prefijos de fórmula.

## Corrección aplicada

- Las exportaciones CSV de `reports.py` prefijan con apóstrofe los valores fórmula-like, incluidos los que siguen a espacios o caracteres de control iniciales.
- Las exportaciones XLSX marcan cada cadena como texto (`data_type="s"`) sin convertir importes, cantidades, fechas ni otros tipos numéricos.
- Se agregó una regresión de extremo a extremo para clientes con valores `=`, `+`, `-`, `@`, espacios, tabulaciones y saltos de línea.

## Exclusiones

Esta revisión no modificó Mercado Pago, checkout, QR, webhooks, firmas, suscripciones, renovaciones, cancelaciones, conciliaciones, configuración de ARCA productivo, secretos ni variables de Render.
