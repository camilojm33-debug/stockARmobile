# StockArMobile

SaaS multiempresa para gestión comercial: inventario, ventas/POS, caja, compras, clientes, sucursales, presupuestos, reportes, facturación e integraciones.

Este repositorio contiene la aplicación Flask, migraciones Alembic, recursos de interfaz, workers, documentación y pruebas automatizadas.

## Documentación principal

- [Manual operativo](MANUAL_OPERATIVO_STOCKARMOBILE.md): roles, uso de la aplicación, POS, ARCA, Mercado Pago, agentes IA y backups.
- [Plan de puesta en producción](PLAN_PUESTA_PRODUCCION.md): secuencia y puertas de validación para releases.
- [Checklist Go-Live](CHECKLIST_GO_LIVE.md): evidencia y pruebas pendientes antes de abrir la comercialización integral.
- [Plan comercial](PLAN_COMERCIAL_STOCKARMOBILE.md): módulos, planes y límites conocidos; distingue los valores de bootstrap de los precios reales de producción.
- [Auditoría técnica y de seguridad](AUDITORIA_INTEGRAL_FINAL_STOCKARMOBILE.md): auditoría focalizada, limitaciones y actualizaciones posteriores.
- [Revisión de seguridad](SECURITY-REVIEW.md): hallazgos, mitigaciones y puntos que requieren validación.
- [Auditoría ARCA](AUDITORIA_ARCA.md): diseño, guardas, certificados y pruebas fiscales pendientes.
- [Auditoría Mercado Pago](AUDITORIA_MERCADO_PAGO.md): contratos, webhooks, suscripciones y pruebas pendientes.
- [Documentación técnica](docs/): implementación fiscal, arquitectura, agentes IA, capacidad y procesos específicos.

## Estructura

- `app.py`, `wsgi.py`: aplicación Flask y punto de entrada WSGI.
- `services/`, `stockarmobile/`, `config/`: servicios, contexto multiempresa y configuración.
- `migrations/`: historial Alembic; las revisiones son sensibles al estado real de la base.
- `templates/`, `static/`: interfaz, JavaScript, CSS, imágenes y recursos.
- `tests/`: pruebas de regresión, seguridad, integraciones y PostgreSQL.
- `scripts/`: validaciones, tareas operativas, mantenimiento y workers.
- `docs/archive/`: informes y diagnósticos históricos conservados como referencia, no como instrucciones vigentes.

## Desarrollo y validación

- Runtime declarado: Python 3.14 (`.python-version`).
- Dependencias: `requirements.txt`.
- Variables de entorno de ejemplo: `.env.example`.
- CI: workflows de GitHub Actions en `.github/workflows/`.

Usá el entorno de pruebas y fixtures de `tests/`; no ejecutes pruebas, migraciones ni restauraciones contra datos productivos. La cadena Alembic de producción depende de una línea base existente y debe validarse con el procedimiento versionado antes de aplicar migraciones.

## Precauciones de producción

- No modificar los flujos de Mercado Pago: checkout QR de pago único, suscripciones recurrentes, webhooks, activación, renovaciones, cancelaciones y cambios de plan sin autorización expresa y pruebas de regresión.
- No habilitar emisión ARCA productiva sin verificar certificados, delegaciones, puntos de venta, autorización de Superadmin y pruebas fiscales aprobadas.
- No cambiar backups, restauración ni retención sin revisar el procedimiento y ejecutar una prueba aislada.
- No publicar secretos, tokens, certificados, claves privadas ni datos reales de comercios.
- Todo cambio debe entrar por rama y Pull Request, con CI aprobada y revisión del impacto en migraciones y Render.
