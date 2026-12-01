@echo off
REM ===========================================================================
REM  Abre el panel de toner.
REM  Si el servicio no esta encendido, lo enciende solo y despues abre el
REM  navegador. Es el unico acceso que necesitas usar.
REM ===========================================================================
title Panel de toner
cd /d "%~dp0"

set PY=
where py >nul 2>&1 && set PY=py
if not defined PY (where python >nul 2>&1 && set PY=python)
if not defined PY (
    echo.
    echo   [ERROR] No se encontro Python en este equipo.
    echo   Instalalo desde python.org marcando "Add python.exe to PATH".
    echo.
    pause
    exit /b 1
)

%PY% abrir_panel.py
