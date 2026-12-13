@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>&1
if errorlevel 1 (
  echo Python no esta instalado o no esta en PATH.
  echo Instala Python 3.11+ y vuelve a ejecutar este archivo.
  pause
  exit /b 1
)
py -m pip install -r requirements.txt
if errorlevel 1 (
  echo No se pudieron instalar las dependencias.
  pause
  exit /b 1
)
if not defined STOCKAR_PRINT_AGENT_TOKEN (
  echo.
  echo CONFIGURACION DE SEGURIDAD OBLIGATORIA
  echo El agente no se iniciara hasta tener una clave local configurada.
  echo.
  echo En PowerShell ejecuta:
  echo   $token = py -c "import secrets; print(secrets.token_urlsafe(32))"
  echo   [Environment]::SetEnvironmentVariable("STOCKAR_PRINT_AGENT_TOKEN", $token, "User")
  echo   [Environment]::GetEnvironmentVariable("STOCKAR_PRINT_AGENT_TOKEN", "User")
  echo.
  echo Cierra esta ventana, abre una nueva y vuelve a ejecutar install_windows.bat.
  pause
  exit /b 1
)
echo.
echo Agente de impresion StockArMobile protegido.
echo Escuchando solo en http://127.0.0.1:8765
py local_print_agent.py
