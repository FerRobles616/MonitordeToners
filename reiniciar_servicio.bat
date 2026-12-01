@echo off
REM ===========================================================================
REM  Reinicia el servicio de monitoreo.
REM  Hay que ejecutarlo cada vez que se cambia impresoras.json o se actualizan
REM  los archivos del programa: el servicio que ya esta corriendo sigue con la
REM  version vieja cargada en memoria.
REM ===========================================================================
title Reiniciar servicio de toner
cd /d "%~dp0"

echo.
echo   Deteniendo el servicio...

REM Cierra solo los Python que estan corriendo servidor_toner.py
powershell -NoProfile -Command ^
  "Get-CimInstance Win32_Process -Filter \"Name like 'python%%'\" | Where-Object { $_.CommandLine -like '*servidor_toner.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force; Write-Host '   proceso' $_.ProcessId 'detenido' }" 2>nul

timeout /t 2 /nobreak >nul

echo   Iniciando de nuevo...
echo.

set PY=
where py >nul 2>&1 && set PY=py
if not defined PY (where python >nul 2>&1 && set PY=python)
if not defined PY (
    echo   [ERROR] No se encontro Python.
    pause
    exit /b 1
)

start "" /min %PY% "%~dp0abrir_panel.py"

echo   Listo. El panel deberia abrirse en unos segundos.
echo.
timeout /t 4 /nobreak >nul
