@echo off
REM ===========================================================================
REM  ARRANQUE AUTOMATICO DEL MONITOR DE TONER
REM  Deja el servidor encendido solo, sin que tengas que abrir nada a mano.
REM ===========================================================================
setlocal enabledelayedexpansion
title Arranque automatico - Monitor de toner
cd /d "%~dp0"

set "CARPETA=%~dp0"
set "TAREA=Monitor de Toner"
set "INICIO=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
set "ACCESO=%INICIO%\Monitor de Toner.lnk"

echo.
echo  ===========================================================
echo   ARRANQUE AUTOMATICO DEL MONITOR DE TONER
echo  ===========================================================
echo.
echo   Carpeta del proyecto:
echo   %CARPETA%
echo.

REM ---- Donde esta Python, con ruta completa -------------------------------
set "PYEXE="
for /f "delims=" %%i in ('where python 2^>nul') do (
    if not defined PYEXE set "PYEXE=%%i"
)
if not defined PYEXE (
    for /f "delims=" %%i in ('where py 2^>nul') do (
        if not defined PYEXE set "PYEXE=%%i"
    )
)
if not defined PYEXE (
    echo   [ERROR] No encontre Python en este equipo.
    echo   Instalalo desde python.org marcando "Add python.exe to PATH".
    echo.
    pause
    exit /b 1
)
echo   Python encontrado en:
echo   %PYEXE%
echo.

REM ---- Estado actual -------------------------------------------------------
set "ESTADO=no esta configurado"
if exist "%ACCESO%" set "ESTADO=activado al iniciar sesion"
schtasks /Query /TN "%TAREA%" >nul 2>&1
if not errorlevel 1 set "ESTADO=activado al prender la PC (tarea programada)"
echo   Estado actual: %ESTADO%
echo.
echo  -----------------------------------------------------------
echo    1 = Arrancar al iniciar sesion   (lo mas simple)
echo    2 = Arrancar al prender la PC    (necesita administrador)
echo    3 = Quitar el arranque automatico
echo    4 = Salir sin tocar nada
echo  -----------------------------------------------------------
echo.
set "OPCION="
set /p OPCION=  Elegi una opcion y apreta Enter: 

if "%OPCION%"=="1" goto sesion
if "%OPCION%"=="2" goto sistema
if "%OPCION%"=="3" goto quitar
goto fin

REM ===========================================================================
:sesion
echo.
echo   Guardando la ruta de Python para que siempre la encuentre...
> "%CARPETA%python_ruta.txt" echo %PYEXE%

echo   Creando el acceso en la carpeta de Inicio de Windows...
powershell -NoProfile -Command ^
  "$s=(New-Object -ComObject WScript.Shell).CreateShortcut('%ACCESO%');" ^
  "$s.TargetPath='%CARPETA%iniciar_servidor.bat';" ^
  "$s.WorkingDirectory='%CARPETA%';" ^
  "$s.WindowStyle=7;" ^
  "$s.Description='Servidor del monitor de toner';" ^
  "$s.Save()"

if exist "%ACCESO%" (
    echo.
    echo   LISTO. El servidor va a arrancar solo cada vez que inicies sesion
    echo   en Windows, minimizado en la barra de tareas.
    echo.
    echo   Ojo: si la PC se reinicia y nadie inicia sesion, no arranca.
    echo   Para ese caso usa la opcion 2.
) else (
    echo.
    echo   [ERROR] No se pudo crear el acceso. Proba con la opcion 2.
)
goto fin

REM ===========================================================================
:sistema
echo.
net session >nul 2>&1
if errorlevel 1 (
    echo   [FALTA ADMINISTRADOR]
    echo.
    echo   Esta opcion necesita permisos de administrador. Hace esto:
    echo     1^) Cerra esta ventana.
    echo     2^) Clic derecho sobre arranque_automatico.bat
    echo     3^) "Ejecutar como administrador"
    echo     4^) Elegi de nuevo la opcion 2
    echo.
    pause
    exit /b 1
)

echo   Guardando la ruta de Python para que la tarea la encuentre...
> "%CARPETA%python_ruta.txt" echo %PYEXE%

echo   Registrando la tarea programada...
schtasks /Create /TN "%TAREA%" /TR "\"%CARPETA%iniciar_servidor.bat\"" ^
         /SC ONSTART /RU SYSTEM /RL HIGHEST /F >nul 2>&1

if errorlevel 1 (
    echo.
    echo   [ERROR] No se pudo crear la tarea.
    goto fin
)

echo.
echo   LISTO. El servidor arranca solo al prender la PC, aunque nadie
echo   inicie sesion. Corre en segundo plano, sin ventana.
echo.
echo   Para verlo andando, abri el navegador en:  http://localhost:8080
echo   Para apagarlo a mano:  reiniciar_servicio.bat
goto fin

REM ===========================================================================
:quitar
echo.
if exist "%ACCESO%" (
    del "%ACCESO%" >nul 2>&1
    echo   Saque el acceso de la carpeta de Inicio.
)
schtasks /Query /TN "%TAREA%" >nul 2>&1
if not errorlevel 1 (
    net session >nul 2>&1
    if errorlevel 1 (
        echo   La tarea programada necesita administrador para borrarse.
        echo   Volve a abrir este archivo con "Ejecutar como administrador".
    ) else (
        schtasks /Delete /TN "%TAREA%" /F >nul 2>&1
        echo   Borre la tarea programada.
    )
)
echo.
echo   Listo. El servidor ya no arranca solo.
echo   Lo seguis encendiendo a mano con iniciar_servidor.bat

REM ===========================================================================
:fin
echo.
pause
endlocal
