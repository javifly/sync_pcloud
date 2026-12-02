@echo off
rem =====================================================================
rem  sync_pcloud_crear_tarea.bat
rem  Crea, cambia o borra la tarea programada de Windows "script_sync_pcloud",
rem  que ejecuta  sync_pcloud.bat --auto  cada X tiempo.
rem  Te pregunta cada cuanto (5 min, 1 h, 24 h, lo que quieras), cuando es
rem  la primera ejecucion y si quieres verla minimizada o en segundo plano.
rem
rem  Es independiente: solo necesita sync_pcloud_crear_tarea.py a su lado
rem  y Python 3 (el mismo que usa sync_pcloud). No toca sync_pcloud.py.
rem =====================================================================
chcp 65001 >nul
setlocal
cd /d "%~dp0"

if not exist "%~dp0sync_pcloud_crear_tarea.py" (
    echo No encuentro sync_pcloud_crear_tarea.py junto a este .bat.
    set "RC=2"
    goto :fin
)

call :buscar_python
if defined PY goto :python_ok
echo.
echo No se encuentra ningun Python 3 instalado en este equipo.
echo Ejecuta antes sync_pcloud.bat: te ofrece instalarlo.
set "RC=2"
goto :fin

:python_ok
%PY% "%~dp0sync_pcloud_crear_tarea.py"
set "RC=%ERRORLEVEL%"

:fin
echo.
echo Esta ventana se cerrara sola en 30 segundos (o pulsa una tecla).
timeout /t 30
exit /b %RC%


rem =====================================================================
rem  Subrutinas (las mismas que sync_pcloud.bat)
rem =====================================================================
:buscar_python
set "PY="
call :probar py -3
if not defined PY call :probar python
if not defined PY call :probar python3
if not defined PY for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if not defined PY call :probar "%%~fD\python.exe"
if not defined PY for /d %%D in ("%ProgramFiles%\Python3*") do if not defined PY call :probar "%%~fD\python.exe"
exit /b 0

:probar
%* -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>&1
if not errorlevel 1 set "PY=%*"
exit /b 0
