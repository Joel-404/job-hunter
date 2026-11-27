@echo off
REM Ejecucion manual: muestra todo en pantalla y no se cierra al terminar
cd /d "%~dp0"
title Job Hunter

where python >nul 2>&1
if errorlevel 1 (
  echo [ERROR] Python no esta instalado o no esta en el PATH.
  echo Instalalo desde python.org y marca "Add python.exe to PATH".
  goto fin
)

if not exist ".venv\Scripts\python.exe" (
  echo [INFO] Primera vez: creando entorno virtual e instalando librerias...
  python -m venv .venv || goto fin
  ".venv\Scripts\python.exe" -m pip install --upgrade pip
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto fin
)

if not exist ".env" (
  echo [AVISO] No existe .env. Copia .env.example como .env y pon tu token y chat id.
  echo Corriendo en modo prueba ^(--dry-run^), no se enviara nada a Telegram.
  ".venv\Scripts\python.exe" hunter.py --dry-run
  goto fin
)

".venv\Scripts\python.exe" hunter.py %*

:fin
echo.
pause
