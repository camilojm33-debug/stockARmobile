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
2. Abrir PowerShell en `desktop_agent`.
3. Ejecutar `py -m pip install -r requirements.txt`.
4. Conectar e instalar la impresora térmica normalmente en Windows.
5. Ejecutar `py local_print_agent.py`.
6. Verificar `http://127.0.0.1:8765/health`.
7. Consultar `http://127.0.0.1:8765/printers` para obtener el nombre exacto de la impresora.
8. En StockArMobile → Mi Empresa → configuración general, guardar el nombre de la impresora para USB/Windows o el host/puerto para una térmica Ethernet.
9. Abrir una venta y usar "Imprimir en térmica". Si el agente no está disponible, el ticket web cae a la impresión normal del navegador.

## Configuración opcional

Variables de entorno:

- `STOCKAR_PRINT_PORT=8765`
- `STOCKAR_PRINTER_NAME=Nombre exacto de Windows`
- `STOCKAR_PRINTER_HOST=192.168.1.50`
- `STOCKAR_PRINTER_PORT=9100`

## Seguridad

El agente escucha solo en `127.0.0.1` por defecto. No debe exponerse directamente a Internet.

- El puente ya no usa CORS comodín: por defecto admite únicamente `https://www.stockarmobile.com` y `https://stockarmobile.com`. Para una instalación de prueba, configurá `STOCKAR_PRINT_ALLOWED_ORIGINS` con los orígenes exactos separados por comas.
- Las peticiones del navegador con un origen distinto se rechazan también en el servidor; no alcanza con ocultar la respuesta mediante CORS.
- Las impresoras Ethernet deben configurarse con una IP privada de la LAN. Se rechazan destinos públicos, loopback, link-local y puertos no autorizados.
- Por defecto se permite el puerto definido por `STOCKAR_PRINTER_PORT` (9100 si no está configurado). Para varios puertos, configurá `STOCKAR_ALLOWED_PRINTER_PORTS=9100,9101`.
- Cuando `STOCKAR_PRINTER_HOST` está configurado, el agente solo imprime contra esa IP exacta. En caso contrario, limita el destino a IP privadas y a los puertos permitidos.
- Las opciones y destinos rechazados no se envían a la impresora.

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
