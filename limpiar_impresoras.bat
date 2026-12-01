@echo off
REM ===========================================================================
REM  Revisa todas las impresoras y aparta las que no se pueden leer.
REM  No las borra: quedan guardadas en impresoras_sin_acceso.json
REM ===========================================================================
title Limpiar impresoras sin acceso
cd /d "%~dp0"

set PY=
where py >nul 2>&1 && set PY=py
if not defined PY (where python >nul 2>&1 && set PY=python)
if not defined PY (
    echo.
    echo   [ERROR] No se encontro Python.
    echo.
    pause
    exit /b 1
)

%PY% limpiar_impresoras.py %*

echo.
echo   Presiona una tecla para cerrar...
pause >nul
