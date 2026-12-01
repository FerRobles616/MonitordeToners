@echo off
REM ===========================================================================
REM  SERVIDOR DE MONITOREO DE TONER  -  arranque 24/7
REM  Si el proceso se cae por cualquier motivo, vuelve a levantarlo solo.
REM ===========================================================================
title Monitor de toner - servidor
cd /d "%~dp0"

REM Si arranca como tarea programada, el PATH puede no tener Python: por eso
REM arranque_automatico.bat deja la ruta completa anotada en python_ruta.txt.
set "PY="
if exist "%~dp0python_ruta.txt" (
    set /p PY=<"%~dp0python_ruta.txt"
)
if not defined PY (where py >nul 2>&1 && set "PY=py")
if not defined PY (where python >nul 2>&1 && set "PY=python")
if not defined PY (
    echo.
    echo   [ERROR] No se encontro Python.
    echo   Instalalo desde python.org y marca "Add python.exe to PATH".
    echo.
    pause
    exit /b 1
)

REM Si el SMTP necesita clave, definila como variable de entorno del sistema
REM o descomenta la linea siguiente:
REM set TONER_SMTP_CLAVE=tu_clave_aqui

:arrancar
echo.
echo [%date% %time%] Iniciando servidor...
"%PY%" servidor_toner.py --config impresoras.json

REM Si llega aca es porque el proceso termino.
echo [%date% %time%] El servidor se detuvo. Reintentando en 15 segundos...
echo [%date% %time%] El servidor se detuvo, reintentando >> registro_servidor.log
timeout /t 15 /nobreak >nul
goto arrancar
