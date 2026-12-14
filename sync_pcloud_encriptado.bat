@echo off
rem =====================================================================
rem  sync_pcloud_encriptado.bat
rem  Todo lo del encriptado de sync_pcloud:
rem    1) Descifrar fichero(s)
rem    2) Descifrar una carpeta (con sus subcarpetas)
rem    3) Activar, desactivar o cambiar el encriptado de una carpeta
rem       sincronizada con la nube
rem    4) Cambiar la clave
rem  La primera vez pide la clave de encriptado y la guarda en config.ini
rem  (cifrada para tu usuario de Windows en este PC).
rem
rem  Tambien puedes ARRASTRAR ficheros o carpetas encriptados encima de
rem  este .bat para descifrarlos directamente.
rem
rem  Necesita junto a el: sync_pcloud_encriptado.py, sync_pcloud.py y
rem  config.ini. Instala solo las librerias que falten (PyNaCl, cryptography).
rem =====================================================================
chcp 65001 >nul
setlocal
cd /d "%~dp0"

if not exist "%~dp0sync_pcloud_encriptado.py" (
    echo No encuentro sync_pcloud_encriptado.py junto a este .bat.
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
rem --- Librerias del encriptado (y requests, por si es la primera vez) --
%PY% -c "import nacl.secret, cryptography, requests" >nul 2>&1
if errorlevel 1 (
    echo Instalando las librerias del encriptado ^(PyNaCl, cryptography^)...
    %PY% -m pip install --user --disable-pip-version-check pynacl cryptography requests
)

%PY% "%~dp0sync_pcloud_encriptado.py" %*
set "RC=%ERRORLEVEL%"

:fin
rem Al arrastrar ficheros, o si algo fallo, se deja leer el resultado.
if "%RC%"=="0" if "%~1"=="" exit /b 0
echo.
echo Esta ventana se cerrara sola en 60 segundos (o pulsa una tecla).
timeout /t 60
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
