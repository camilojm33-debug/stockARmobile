# StockArMobile — agente local de impresión

Este agente es opcional y se instala únicamente en la PC del comercio. No reemplaza ni modifica el flujo web existente.

## Qué resuelve

- Impresoras térmicas USB instaladas en Windows.
- Impresoras térmicas ESC/POS por Ethernet/TCP (puerto 9100 por defecto).
- El ticket web usa la configuración de "Mi Empresa": si hay host de impresora, usa red/TCP; si no, usa la impresora instalada en Windows.
- Detección de impresoras Windows mediante `GET /printers`.
- Estado del agente mediante `GET /health`.
- Impresión RAW ESC/POS mediante `POST /print`.

## Instalación en Windows

1. Instalar Python 3.11+.
2. Conectar e instalar la impresora térmica normalmente en Windows.
3. Generar y registrar la clave local obligatoria (ver "Seguridad y configuración obligatoria" más abajo). Para Windows, se recomienda guardarla como variable de usuario con PowerShell:
   ```powershell
   $token = py -c "import secrets; print(secrets.token_urlsafe(32))"
   [Environment]::SetEnvironmentVariable("STOCKAR_PRINT_AGENT_TOKEN", $token, "User")
   $env:STOCKAR_PRINT_AGENT_TOKEN = $token
   ```
   La segunda línea registra la clave para futuros inicios de Windows; la tercera también la carga en la sesión actual.
4. Configurar en esa PC la impresora permitida:
   - USB/Windows: `STOCKAR_PRINTER_NAME` con el nombre exacto de la cola, o `STOCKAR_ALLOWED_PRINTER_NAMES` con una lista separada por comas.
   - Ethernet/TCP: `STOCKAR_PRINTER_HOST` y `STOCKAR_PRINTER_PORT`.
5. Desde esa misma ventana de PowerShell, ejecutar `.\install_windows.bat`. El instalador valida que la clave esté presente, instala dependencias y arranca el agente únicamente en localhost. Si se inicia desde otra sesión, comprobá que herede `STOCKAR_PRINT_AGENT_TOKEN`.
6. Verificar `http://127.0.0.1:8765/health` y consultar `http://127.0.0.1:8765/printers`.
7. En StockArMobile → Mi Empresa → configuración general, guardar el nombre de la impresora USB/Windows o el host/puerto Ethernet que coincida con la configuración local.
8. Abrir una venta, presionar "Imprimir en térmica" y guardar la misma clave en el navegador. Aceptá el permiso del navegador para Red de bucle invertido cuando se solicite. Si falla la térmica, el ticket conserva la impresión estándar del navegador como alternativa.

## Configuración opcional

Variables de entorno:

- `STOCKAR_PRINT_PORT=8765`
- `STOCKAR_PRINTER_NAME=Nombre exacto de Windows`
- `STOCKAR_ALLOWED_PRINTER_NAMES=Impresora 1,Impresora 2`
- `STOCKAR_PRINTER_HOST=192.168.1.50`
- `STOCKAR_PRINTER_PORT=9100`

## Seguridad y configuración obligatoria

El agente escucha únicamente en `127.0.0.1` (localhost) y no admite enlazarse a una interfaz de red pública. No debe exponerse directamente a Internet.

Desde la versión 1.1, **la impresión queda bloqueada hasta configurar una clave local**. Generá una clave aleatoria en PowerShell:

```powershell
py -c "import secrets; print(secrets.token_urlsafe(32))"
```

Guardá esa clave en el equipo del cajero (reemplazá el valor por el generado):

```powershell
setx STOCKAR_PRINT_AGENT_TOKEN "PEGAR_CLAVE_ALEATORIA"
$env:STOCKAR_PRINT_AGENT_TOKEN = [Environment]::GetEnvironmentVariable("STOCKAR_PRINT_AGENT_TOKEN", "User")
```

La primera línea persiste la clave para próximos inicios de Windows; la segunda la carga también en la sesión actual. Ejecutá `install_windows.bat` desde esa misma ventana o reiniciá el agente. En la pantalla del ticket de StockArMobile ingresá la misma clave y elegí **Guardar en este navegador**. La clave del agente no se envía ni se almacena en la configuración de la empresa; queda en el navegador de esa PC.

El agente acepta llamadas de navegador únicamente desde los orígenes exactos configurados. Por defecto:

- `https://stockarmobile.com`
- `https://www.stockarmobile.com`
- `https://stockarmobile.onrender.com`

### Permiso de acceso local del navegador (Chrome/Chromium)

StockArMobile se sirve por HTTPS y se conecta al agente en `127.0.0.1`. Las versiones actuales de Chrome/Chromium pueden pedir permiso explícito de **Red de bucle invertido / Loopback network** para permitir esa conexión. La primera solicitud se inicia al presionar **Imprimir en térmica**; aceptá el permiso para el sitio `www.stockarmobile.com`. No se solicita desde segundo plano.

Si se bloqueó o se denegó el permiso, abrí el candado/controles del sitio en el navegador → Configuración del sitio → Red local (o Red de bucle invertido) y permitilo para StockArMobile. Después recargá la venta y volvé a presionar el botón de impresión. El ticket también conserva la impresión estándar del navegador como alternativa.

Para cambiar la lista, configurá `STOCKAR_PRINT_ALLOWED_ORIGINS` como una lista separada por comas, sin comodines. Nunca uses `*`.

Para impresoras Ethernet/TCP, el destino se configura en la PC y **no se acepta que la página web elija otro host o puerto**:

```powershell
setx STOCKAR_PRINTER_HOST "192.168.1.50"
setx STOCKAR_PRINTER_PORT "9100"
```

El host y puerto configurados en Mi Empresa deben coincidir con los del agente instalado en esa PC. Para impresoras USB/Windows, la cola debe estar permitida explícitamente. Configurá `STOCKAR_PRINTER_NAME` para una sola cola o `STOCKAR_ALLOWED_PRINTER_NAMES` como lista separada por comas para varias colas instaladas. Si la lista está vacía, el agente no imprime por Windows. El nombre elegido por la empresa debe coincidir exactamente con uno de los nombres permitidos.

Variables disponibles:

- `STOCKAR_PRINT_HOST=127.0.0.1` (solo loopback)
- `STOCKAR_PRINT_PORT=8765`
- `STOCKAR_PRINT_AGENT_TOKEN` (obligatoria para imprimir)
- `STOCKAR_PRINT_ALLOWED_ORIGINS` (orígenes exactos separados por coma)
- `STOCKAR_PRINTER_NAME` (cola Windows única permitida y predeterminada)
- `STOCKAR_ALLOWED_PRINTER_NAMES` (lista opcional de colas Windows permitidas, separadas por coma; prevalece como allowlist)
- `STOCKAR_PRINTER_HOST` y `STOCKAR_PRINTER_PORT` (destino Ethernet confiable de esta PC)

Si el agente responde que falta la clave, configurala y reinicialo. Si la impresora es de red y el destino no coincide, corregí la configuración local o la configuración del comercio; no intentes enviar otro destino desde el navegador.

## Ejemplo de impresión

`POST /print` con JSON:

```json
{
  "printer_type": "windows",
  "printer_name": "EPSON TM-T20III",
  "ticket": {
    "brand": "Mi Comercio",
    "sale_id": 520,
    "date": "2026-08-25 23:43",
    "customer": "Consumidor final",
    "payment_method": "Efectivo",
    "items": [
      {"name": "machimbre", "quantity": 1, "unit_price": 5600, "total": 5600},
      {"name": "coca", "quantity": 2, "unit_price": 5300, "total": 10600}
    ],
    "subtotal": 16200,
    "discount": 0,
    "surcharge": 0,
    "tax": 0,
    "total": 16200
  }
}
```
