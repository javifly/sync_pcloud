#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sync_pcloud.py - Espejo unidireccional: carpeta local  ->  carpeta en pCloud

LO LOCAL MANDA:
  * Sube lo que no existe en la nube o es distinto.
  * Borra de la nube lo que ya no existe en local (ficheros y carpetas),
    incluso si la carpeta local está vacía.
  * Crea en la nube las carpetas locales (también las vacías).

COMPARACIÓN (sin descargar nada):
  * comparar = tamano -> misma ruta/nombre + mismo tamaño exacto en bytes.
  * comparar = sha1   -> además, si el tamaño coincide, compara el SHA-1 local
                         con el que calcula pCloud en su servidor (checksumfile).

VERIFICACIÓN: tras cada subida se compara el SHA-1 de lo enviado con el que
calcula pCloud; si no coincide se borra en la nube y se vuelve a subir.
Al terminar se repite la comparación completa (hasta "pasadas_maximas" veces)
hasta que nube y local coinciden.

SESIÓN: se guarda el token de sesión de pCloud en config.ini, cifrado con
DPAPI de Windows (solo tu usuario en este PC puede descifrarlo). Para volver
a iniciar sesión, deja vacío "sesion =" en el ini.
Opcional: key.ini junto a config.ini (1ª línea email, 2ª contraseña), creado
por ti, para no tener que escribirlos en la consola. El script solo lo lee,
nunca lo modifica; tras el primer login correcto puedes borrarlo.

BLOQUEO: solo puede haber una ejecución a la vez (ver clase Bloqueo).

ENCRIPTADO (sync_pcloud_encriptado.py, junto a este fichero): cada carpeta
puede subirse encriptada ("encriptado = si" en su [sync ...]), en el formato de
rclone crypt. La clave y el encriptado de cada carpeta se gestionan con
sync_pcloud_encriptado.bat. Sin clave, esa carpeta NO se sincroniza (nunca se
sube sin encriptar lo que debe ir encriptado).

ESTADÍSTICAS (sync_pcloud_estadisticas.py, junto a este fichero): cada
ejecución guarda velocidades, volúmenes subidos/borrados y el espacio de la
cuenta en estadisticas.db, hace un test de bajada del fichero más grande que
haya subido y regenera estadisticas.html (gráficas, filtros, exportar a Excel).
Con "estadisticas_nube" en config.ini, además sube las de este equipo a esa
carpeta de pCloud y baja las de los demás: el informe muestra GENERAL (todos
los equipos) o el equipo que se elija.

USO:
  python sync_pcloud.py [--config config.ini] [--simular] [--auto] [--informe]
    --simular  Solo muestra lo que haría, sin tocar nada en la nube.
    --auto     Modo desatendido (Programador de tareas): nunca pregunta nada.
    --informe  Solo regenera estadisticas.html y lo abre (no sincroniza).

CÓDIGOS DE SALIDA:
  0 = todo bien             1 = terminó con errores en algún fichero
  2 = error de config/red   3 = abortado por seguridad
  4 = ya había otra ejecución en marcha (no se hizo nada)
  5 = hace falta iniciar sesión (ejecuta el .bat a mano, sin --auto)

API: https://docs.pcloud.com
"""

import argparse
import base64
import configparser
import fnmatch
import getpass
import hashlib
import json
import logging
import os
import re
import socket
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

try:
    import requests
except ImportError:
    print("Falta la librería 'requests'. Instálala con:  python -m pip install requests")
    sys.exit(2)

try:
    import sync_pcloud_estadisticas as ESTAD      # opcional: si falta, sincroniza igual
except ImportError:
    ESTAD = None

try:
    import sync_pcloud_encriptado as ENC          # opcional: solo hace falta si se encripta
except ImportError:
    ENC = None

VERSION = "2.21"
HOSTS = {"eu": "https://eapi.pcloud.com", "us": "https://api.pcloud.com"}
# Duración máxima de un token de sesión según docs.pcloud.com (global parameters):
AUTH_EXPIRE = 63072000           # 2 años
AUTH_INACTIVE_EXPIRE = 5356800   # 62 días sin usarse
AVISO_PROGRESO_SEG = 15          # cada cuánto se muestra el progreso en consola
PROGRESO_LOG_SEG = 300           # cada cuánto se guarda el progreso en el .log
GUARDAR_CACHE_SEG = 60           # guardado periódico de la caché SHA-1
log = logging.getLogger("sync_pcloud")


class Salida(Exception):
    """Termina el programa con un código concreto."""
    def __init__(self, codigo, mensaje):
        super().__init__(mensaje)
        self.codigo = codigo


# =========================================================================== #
#  Bloqueo de instancia única
# =========================================================================== #
class Bloqueo:
    """
    Dos capas (basta una para impedir arrancar):
      1) "Arrendamiento" escrito en el fichero .lock: cada 5 min se escribe
         bloqueado_hasta = ahora + 10 min. Mientras esa hora no haya pasado,
         NO arranca otra instancia, aunque la anterior haya muerto (corte de
         luz, cierre...). Tras un corte, como mucho 10 min después ya se
         puede ejecutar de nuevo: nunca se queda bloqueado para siempre.
      2) Bloqueo del sistema operativo sobre el mismo fichero mientras el
         proceso vive (por si una ejecución larga no pudiera renovar a tiempo).
         Windows lo suelta solo si el proceso muere.
    """
    RENOVAR = 300       # cada 5 minutos
    DURACION = 600      # bloqueo de 10 minutos por delante
    OFFSET = 1 << 20    # byte bloqueado (lejos del texto, para poder leerlo)
    TAM = 512

    def __init__(self, ruta):
        self.ruta = ruta
        self.fd = None
        self.os_ok = False
        self._parar = threading.Event()
        self._hilo = None
        self.inicio = time.time()
        self.cortada = False

    # --- bloqueo del SO ---------------------------------------------------
    def _lock(self):
        if os.name == "nt":
            import msvcrt
            os.lseek(self.fd, self.OFFSET, os.SEEK_SET)
            msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.lockf(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, self.OFFSET, os.SEEK_SET)

    def _unlock(self):
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(self.fd, self.OFFSET, os.SEEK_SET)
                msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.lockf(self.fd, fcntl.LOCK_UN, 1, self.OFFSET, os.SEEK_SET)
        except OSError:
            pass

    # --- arrendamiento ------------------------------------------------------
    def leer(self):
        try:
            if self.fd is not None:
                # Leer por el mismo descriptor: en Linux/macOS cerrar OTRO
                # descriptor del mismo fichero soltaría el bloqueo.
                os.lseek(self.fd, 0, os.SEEK_SET)
                txt = os.read(self.fd, self.TAM).decode("utf-8", "replace")
            else:
                with open(self.ruta, "rb") as f:
                    txt = f.read(self.TAM).decode("utf-8", "replace")
        except OSError:
            return {}
        d = {}
        for linea in txt.splitlines():
            if "=" in linea:
                k, v = linea.split("=", 1)
                d[k.strip()] = v.strip()
        return d

    def _escribir(self, estado):
        ahora = time.time()
        hasta = ahora + self.DURACION if estado == "en_ejecucion" else ahora
        txt = (f"estado = {estado}\n"
               f"pid = {os.getpid()}\n"
               f"equipo = {socket.gethostname()}\n"
               f"inicio = {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(self.inicio))}\n"
               f"bloqueado_hasta = {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(hasta))}\n"
               f"bloqueado_hasta_ts = {int(hasta)}\n")
        data = txt.encode("utf-8").ljust(self.TAM, b" ")[:self.TAM]
        os.lseek(self.fd, 0, os.SEEK_SET)
        os.write(self.fd, data)
        try:
            os.fsync(self.fd)
        except OSError:
            pass

    def _latido(self):
        while not self._parar.wait(self.RENOVAR):
            try:
                self._escribir("en_ejecucion")
            except OSError as e:
                log.warning("No se pudo renovar el bloqueo: %s", e)

    # --- API pública -------------------------------------------------------
    def adquirir(self):
        """Devuelve True si se obtiene el bloqueo; False si hay otra instancia viva."""
        self.fd = os.open(self.ruta, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            self._lock()
            self.os_ok = True
        except OSError as e:
            import errno
            ocupado = {errno.EACCES, errno.EAGAIN, getattr(errno, "EDEADLK", -1),
                       getattr(errno, "EDEADLOCK", -1)}
            if e.errno in ocupado:
                os.close(self.fd)
                self.fd = None
                return False
            log.warning("El sistema no admite bloqueo de ficheros aquí (%s); "
                        "se usa solo el bloqueo por tiempo.", e)

        previo = self.leer()
        if previo.get("estado") == "en_ejecucion":
            try:
                hasta = int(previo.get("bloqueado_hasta_ts", "0"))
            except ValueError:
                hasta = 0
            if hasta > time.time():
                # La anterior no terminó limpiamente y su bloqueo de 10 min
                # aún no ha vencido: se respeta SIEMPRE, aunque el proceso
                # ya no exista (p. ej. tras un corte de luz).
                self.cortada = self.os_ok   # con bloqueo del SO libre = proceso muerto
                if self.os_ok:
                    self._unlock()
                os.close(self.fd)
                self.fd = None
                return False
            log.warning("La ejecución anterior (pid %s, iniciada %s) no terminó limpiamente "
                        "(¿corte de luz o cierre?) y su bloqueo ya venció. Se continúa.",
                        previo.get("pid", "?"), previo.get("inicio", "?"))

        self._escribir("en_ejecucion")
        self._hilo = threading.Thread(target=self._latido, daemon=True)
        self._hilo.start()
        return True

    def liberar(self):
        if self.fd is None:
            return
        self._parar.set()
        try:
            self._escribir("terminado")
        except OSError:
            pass
        if self.os_ok:
            self._unlock()
        os.close(self.fd)
        self.fd = None


# =========================================================================== #
#  Cifrado del token (DPAPI de Windows)
# =========================================================================== #
_ENTROPIA = b"sync_pcloud/v2"


def _dpapi(datos, cifrar):
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def blob(b):
        buf = ctypes.create_string_buffer(b, len(b))
        return BLOB(len(b), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    fn = crypt32.CryptProtectData if cifrar else crypt32.CryptUnprotectData
    fn.argtypes = [ctypes.POINTER(BLOB), ctypes.c_void_p, ctypes.POINTER(BLOB),
                   ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(BLOB)]
    fn.restype = wintypes.BOOL

    entrada, _b1 = blob(datos)
    entropia, _b2 = blob(_ENTROPIA)
    salida = BLOB()
    CRYPTPROTECT_UI_FORBIDDEN = 0x1
    if not fn(ctypes.byref(entrada), None, ctypes.byref(entropia), None, None,
              CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(salida)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(salida.pbData, salida.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(salida.pbData, ctypes.c_void_p))


def cifrar_sesion(d):
    raw = json.dumps(d).encode("utf-8")
    if os.name == "nt":
        return "dpapi:" + base64.b64encode(_dpapi(raw, True)).decode("ascii")
    log.warning("Fuera de Windows no hay DPAPI: la sesión se guarda SIN cifrar.")
    return "plano:" + base64.b64encode(raw).decode("ascii")


def descifrar_sesion(valor):
    valor = (valor or "").strip()
    if not valor:
        return None
    tipo, _, b64 = valor.partition(":")
    raw = base64.b64decode(b64)
    if tipo == "dpapi":
        if os.name != "nt":
            raise ValueError("sesión cifrada con DPAPI: solo se puede leer en Windows")
        raw = _dpapi(raw, False)
    elif tipo != "plano":
        raise ValueError("formato de sesión desconocido")
    return json.loads(raw.decode("utf-8"))


def guardar_en_ini(ruta, seccion, clave, valor):
    """Cambia/añade 'clave = valor' en [seccion] conservando comentarios y orden."""
    with open(ruta, encoding="utf-8-sig") as f:
        lineas = f.read().splitlines()
    dentro, ini_sec, hecho = False, None, False
    for i, l in enumerate(lineas):
        s = l.strip()
        if s.startswith("[") and s.endswith("]"):
            dentro = s[1:-1].strip().lower() == seccion.lower()
            if dentro:
                ini_sec = i
            continue
        if dentro and not s.startswith((";", "#")) and "=" in s \
                and s.split("=", 1)[0].strip().lower() == clave.lower():
            lineas[i] = f"{clave} = {valor}"
            hecho = True
            break
    if not hecho:
        if ini_sec is None:
            lineas += ["", f"[{seccion}]", f"{clave} = {valor}"]
        else:
            lineas.insert(ini_sec + 1, f"{clave} = {valor}")
    tmp = ruta + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\r\n" if os.name == "nt" else "\n") as f:
        f.write("\n".join(lineas) + "\n")
    os.replace(tmp, ruta)


# =========================================================================== #
#  Cliente mínimo de la API HTTP/JSON de pCloud
# =========================================================================== #
class PCloudError(Exception):
    def __init__(self, metodo, codigo, mensaje):
        super().__init__(f"{metodo} -> error {codigo}: {mensaje}")
        self.codigo, self.mensaje = codigo, mensaje


_SECRETOS = re.compile(r"(?i)\b(auth|access_token|token|password|passworddigest|digest|username|client_id|"
                       r"client_secret|code)=[^&\s)'\"<>]+")


def sin_secretos(txt):
    """Los errores de conexión llevan la dirección completa de la llamada, con el
    token de la sesión dentro: aquí se tapa, para que nunca llegue al log."""
    return _SECRETOS.sub(r"\1=***", str(txt))


class ErrorLectura(ValueError):
    """Falló la lectura del fichero local (disco o NAS). No hereda de OSError para
    que no se confunda con un corte de la conexión con pCloud."""


class _FicheroLocal:
    def __init__(self, f):
        self.f = f

    def read(self, n=-1):
        try:
            return self.f.read(n)
        except OSError as e:
            raise ErrorLectura(f"no se pudo leer del disco o de la red local: {e.strerror or e}") from e


def motivo_error(e, con_detalle=True):
    """Un error, en una frase corta para el informe: sin rutas ni datos de la sesión."""
    if isinstance(e, ErrorLectura):
        return str(e)
    if isinstance(e, PCloudError):
        return f"pCloud respondió: {e.mensaje} (error {e.codigo})"
    if isinstance(e, requests.Timeout):
        return "pCloud no respondió a tiempo"
    if isinstance(e, requests.HTTPError) and e.response is not None:
        return f"pCloud respondió con el error HTTP {e.response.status_code}"
    if isinstance(e, requests.RequestException):      # antes que OSError, de la que hereda
        return "se cortó la conexión con pCloud"
    if isinstance(e, PermissionError):
        return "Windows no deja leer el fichero (en uso o sin permiso)"
    if isinstance(e, FileNotFoundError):
        return "el fichero ya no estaba en el PC (se borró o se movió mientras tanto)"
    if isinstance(e, OSError):
        return f"no se pudo leer el fichero: {e.strerror or e.__class__.__name__}"
    return f"{e.__class__.__name__}: {sin_secretos(e)}"[:300] if con_detalle else e.__class__.__name__


class _FormatoLog(logging.Formatter):
    def format(self, record):
        return sin_secretos(super().format(record))


class _LectorSHA1:
    """Envuelve el fichero: calcula el SHA-1 de lo que se va enviando y nunca
    envía más bytes que el tamaño anunciado (por si el fichero crece)."""
    def __init__(self, f, tam, progreso=None):
        self.f, self.tam, self.n = f, tam, 0
        self.h = hashlib.sha1()
        self.progreso = progreso

    def read(self, size=-1):
        resto = self.tam - self.n
        if resto <= 0:
            return b""
        size = resto if size is None or size < 0 else min(size, resto)
        b = self.f.read(size)
        self.h.update(b)
        self.n += len(b)
        if self.progreso and b:
            self.progreso(self.n, self.tam)
        return b

    def __len__(self):
        return self.tam

    def __iter__(self):
        while True:
            b = self.read(1 << 20)
            if not b:
                return
            yield b


# Entre intentos de una subida que se corta: reintentar a los pocos segundos solo
# sirve para volver a fallar en el mismo corte.
ESPERAS_SUBIDA = (60, 300, 900)
SUBIDA_LARGA = 300      # si llevaba más de esto enviando, la conexión funcionaba
ESPERA_ENVIO = 120      # segundos que puede quedarse parado el envío antes de darlo por cortado


class PCloud:
    # 5000/5001 = error interno, 2041 = conexión rota  -> se reintenta
    REINTENTABLES = {5000, 5001, 2041}

    def __init__(self, base, auth=None, oauth=None):
        self.base = base.rstrip("/")
        self.auth = auth          # token de sesión (login con email/contraseña)
        self.oauth = oauth        # access_token OAuth2
        self._tls = threading.local()
        self._con_calma = True    # False: ya se agotaron las esperas largas y nada ha vuelto a subir

    @property
    def s(self):
        if not hasattr(self._tls, "s"):   # una sesión HTTP por hilo
            s = requests.Session()
            s.headers["User-Agent"] = f"sync_pcloud/{VERSION}"
            self._tls.s = s
        return self._tls.s

    def _params(self, p):
        p = {k: v for k, v in p.items() if v is not None}
        if self.auth:
            p["auth"] = self.auth
        if self.oauth:
            p["access_token"] = self.oauth
        return p

    @staticmethod
    def _check(metodo, r):
        r.raise_for_status()
        data = r.json()
        codigo = data.get("result", 0)
        if codigo != 0:
            raise PCloudError(metodo, codigo, data.get("error", "?"))
        return data

    def _reintentar(self, metodo, funcion, intentos, con_calma=False):
        """con_calma (subida de ficheros): espera 1, 5 y 15 minutos entre intentos. Si
        aun así no hay manera, los demás ficheros ya no esperan tanto hasta que alguno
        vuelva a subir: sin internet, 200 ficheros serían días esperando."""
        i = 0
        while True:
            i += 1
            t = time.time()
            try:
                r = funcion()
                if con_calma:
                    self._con_calma = True
                return r
            except (PCloudError, requests.RequestException, ValueError) as e:
                if isinstance(e, PCloudError) and e.codigo not in self.REINTENTABLES:
                    raise
                if con_calma and time.time() - t >= SUBIDA_LARGA:
                    self._con_calma = True
                # Un fallo al leer el disco o el NAS no es un corte de internet.
                calma = con_calma and self._con_calma and not isinstance(e, ErrorLectura)
                n = len(ESPERAS_SUBIDA) + 1 if calma else intentos
                if i >= n:
                    if calma:
                        self._con_calma = False
                    raise
                espera = ESPERAS_SUBIDA[i - 1] if calma else 3 * i
                log.warning("    reintento %d/%d de %s en %s (%s)", i, n - 1, metodo, duracion(espera), e)
            time.sleep(espera)

    def raw(self, metodo, timeout=60, **params):
        """Llamada sin interpretar el código de error (para el login)."""
        r = self.s.get(f"{self.base}/{metodo}", params=self._params(params), timeout=timeout)
        r.raise_for_status()
        return r.json()

    def call(self, metodo, intentos=3, timeout=60, **params):
        url = f"{self.base}/{metodo}"
        return self._reintentar(
            metodo,
            lambda: self._check(metodo, self.s.get(url, params=self._params(params), timeout=timeout)),
            intentos,
        )

    def subir(self, folderid, nombre, ruta, mtime, intentos=3, progreso=None, cifrador=None, con_calma=False):
        """PUT con el fichero en crudo (streaming, sin cargarlo en memoria).
        Con 'cifrador', lo que se envía es el fichero encriptado (formato rclone).
        Devuelve (metadata, sha1_de_lo_enviado, bytes_enviados, nonce_hex o None)."""
        url = f"{self.base}/uploadfile"
        params = self._params({"folderid": folderid, "filename": nombre,
                               "nopartial": 1, "mtime": int(mtime)})

        def _una_vez():
            with open(ruta, "rb") as f:
                tam = os.fstat(f.fileno()).st_size
                if cifrador is not None:
                    lector = ENC.LectorEncriptado(cifrador, _FicheroLocal(f), tam, progreso=progreso)
                    r = self.s.put(url, params=params, data=lector, timeout=(ESPERA_ENVIO, 3600))
                    return (self._check("uploadfile", r)["metadata"][0], lector.h.hexdigest(),
                            lector.n, lector.nonce.hex())
                if tam > 0:
                    lector = _LectorSHA1(_FicheroLocal(f), tam, progreso)
                    r = self.s.put(url, params=params, data=lector, timeout=(ESPERA_ENVIO, 3600))
                    sha, n = lector.h.hexdigest(), lector.n
                else:
                    # pCloud no acepta un PUT de 0 bytes -> multipart POST
                    r = self.s.post(url, params=params, files={"file": (nombre, b"")},
                                    timeout=(30, 600))
                    sha, n = hashlib.sha1(b"").hexdigest(), 0
            return self._check("uploadfile", r)["metadata"][0], sha, n, None

        return self._reintentar("uploadfile", _una_vez, intentos, con_calma)

    def sha1_subido(self, meta, esperado, timeout):
        """SHA-1 de lo que se acaba de subir. Al SUSTITUIR un fichero, pCloud puede
        contestar durante unos segundos con los datos de la versión anterior: antes
        de dar la copia por mala (y borrarla), se vuelve a preguntar."""
        for espera in (2, 4, 8, 15, None):
            r = self.call("checksumfile", fileid=meta["fileid"], timeout=timeout)
            sha, m = r["sha1"].lower(), r.get("metadata") or {}
            if sha == esperado or espera is None:
                return sha
            if espera > 2 and "hash" in m and m["hash"] == meta.get("hash"):
                return sha                # ya es la versión nueva y de verdad no coincide
            log.info("    el SHA-1 que da pCloud aún no coincide (puede ser el de la versión anterior): "
                     "se vuelve a preguntar en %d s", espera)
            time.sleep(espera)

    def descargar(self, fileid, ruta, timeout=(30, 300)):
        """Baja un fichero de la nube entero a 'ruta'."""
        r = self.call("getfilelink", fileid=fileid)
        url = f"{urlparse(self.base).scheme or 'https'}://{r['hosts'][0]}{r['path']}"
        with self.s.get(url, stream=True, timeout=timeout) as resp:
            resp.raise_for_status()
            with open(ruta, "wb") as f:
                for trozo in resp.iter_content(1 << 20):
                    f.write(trozo)

    def cabecera(self, fileid, n=32):
        """Primeros n bytes de un fichero de la nube (sin bajarlo entero)."""
        r = self.call("getfilelink", fileid=fileid)
        url = f"{urlparse(self.base).scheme or 'https'}://{r['hosts'][0]}{r['path']}"
        datos = b""
        with self.s.get(url, stream=True, timeout=(30, 60), headers={"Range": f"bytes=0-{n - 1}"}) as resp:
            resp.raise_for_status()
            for trozo in resp.iter_content(n):
                datos += trozo
                if len(datos) >= n:
                    break
        return datos[:n]


# =========================================================================== #
#  Inicio de sesión
# =========================================================================== #
def _hosts(c):
    servidor = c.get("servidor_api", "").strip()
    if servidor:
        return [servidor]
    region = c.get("region", "auto").strip().lower()
    return [HOSTS[region]] if region in HOSTS else [HOSTS["eu"], HOSTS["us"]]


MENSAJE_2FA = (
    "Tu cuenta de pCloud tiene 2FA y pCloud no permite completarlo con email y contraseña "
    "desde un programa. Inicia sesión de una de estas dos formas (ver config.ini, [cuenta]):\n"
    "  A) OAuth: rellena oauth_client_id y oauth_client_secret y vuelve a ejecutar a mano.\n"
    "  B) Token del navegador: copia el auth=... de my.pcloud.com (F12 > Network) en token_manual.\n"
    "  O, si ya tenías el programa funcionando en otra carpeta de este PC con tu usuario de\n"
    "  Windows, copia de su config.ini la línea 'sesion = dpapi:...' a este config.ini.\n"
    "key.ini no sirve con 2FA: puedes borrarlo.")


class Necesita2FA(Salida):
    """La cuenta tiene 2FA: por email + contraseña no se puede entrar."""
    def __init__(self):
        super().__init__(5, MENSAJE_2FA)


def _pide_2fa(r):
    """¿La respuesta del login indica que falta el código 2FA?
    Observado en eapi.pcloud.com: result 1022, "Please provide 'code'."."""
    return bool(r.get("token")) or r.get("result") in (1022, 2297) \
        or "'code'" in str(r.get("error", ""))


def _diag(r):
    """Respuesta de pCloud para el log, ocultando tokens."""
    return ", ".join(f"{k}=<oculto>" if k in ("auth", "token", "access_token") else f"{k}={v!r}"
                     for k, v in sorted(r.items()))


def leer_key(ruta):
    """key.ini (lo creas tú, el script solo lo LEE y nunca lo modifica):
    1ª línea = email, 2ª línea = contraseña. Devuelve (email, password)."""
    if not os.path.exists(ruta):
        return None, None
    with open(ruta, encoding="utf-8-sig") as f:
        lineas = f.read().splitlines()
    email = lineas[0].strip() if lineas and lineas[0].strip() else None
    pw = lineas[1].rstrip("\r\n") if len(lineas) > 1 and lineas[1].strip() else None
    return email, pw


def _login_password(c, hosts, ruta_key, interactivo):
    """Email + contraseña (+ código 2FA si la cuenta lo tiene).
    Email y contraseña salen de key.ini si existe; si no, se preguntan."""
    k_email, k_pw = leer_key(ruta_key)
    if interactivo and not k_pw:
        if not os.path.exists(ruta_key):
            log.info("No hay ningún key.ini (%s): por eso te pido el email y la contraseña.", ruta_key)
            if os.path.exists(ruta_key + ".txt"):
                log.warning("Hay un key.ini.txt: Windows oculta la extensión. Renómbralo a key.ini "
                            "(quitando el .txt) para que se use.")
            log.info("Para no escribirlos la próxima vez, crea key.ini junto a config.ini "
                     "(1ª línea email, 2ª contraseña).")
        else:
            log.info("key.ini existe pero le falta %s (1ª línea email, 2ª contraseña): te lo pido.",
                     "el email y la contraseña" if not k_email else "la contraseña")
    defecto = k_email or c.get("usuario", "").strip()
    if defecto.lower().endswith("@ejemplo.com"):
        defecto = ""          # el valor de ejemplo del config.ini no se propone
    if k_email:
        email = k_email
    elif interactivo:
        email = input(f"Email de pCloud{f' [{defecto}]' if defecto else ''}: ").strip() or defecto
    else:
        email = defecto
    if k_pw:
        password = k_pw
        log.info("Usando email y contraseña de key.ini (%s).", email)
    elif interactivo:
        password = getpass.getpass("Contraseña de pCloud (no se ve al escribir): ")
    else:
        raise Salida(5, "No hay sesión válida ni contraseña en key.ini. Ejecuta el .bat a mano.")

    def exito(h, r):
        # key.ini NUNCA se modifica: solo se lee. Lo que se guarda es el token.
        if k_pw:
            log.info("Login correcto con los datos de key.ini. La sesión queda guardada "
                     "en config.ini: ya puedes borrar key.ini si quieres.")
        return "auth", h, r["auth"], r.get("email", email)

    exp = dict(authexpire=AUTH_EXPIRE, authinactiveexpire=AUTH_INACTIVE_EXPIRE)
    errores = []
    for h in hosts:
        api = PCloud(h)
        try:
            r = api.raw("userinfo", getauth=1, username=email, password=password, **exp)
        except requests.RequestException as e:
            errores.append(f"{h}: {e}")
            continue
        if r.get("result") == 0 and r.get("auth"):
            return exito(h, r)

        if _pide_2fa(r):
            # Contraseña correcta en este servidor; falta el código 2FA.
            log.info("%s pide el código 2FA. Respuesta: %s", h, _diag(r))
            if not r.get("token"):
                # pCloud no da el token temporal para tfa_login: por esta vía el 2FA
                # no se puede completar (responde 1022 aunque se le mande el código).
                raise Necesita2FA()
            if not interactivo:
                raise Salida(5, "pCloud pide el código 2FA y en modo --auto no se puede "
                                "preguntar. Ejecuta el .bat a mano.")
            for intento in range(3):
                codigo = input("Código 2FA (6 dígitos de tu app o SMS): ").strip().replace(" ", "")
                try:
                    if r.get("token"):
                        # Variante A: pCloud dio un token temporal -> tfa_login
                        r2 = api.raw("tfa_login", token=r["token"], code=codigo, trustdevice=1, **exp)
                    else:
                        # Variante B: se repite el login añadiendo el código
                        r2 = api.raw("userinfo", getauth=1, username=email, password=password,
                                     code=codigo, trustdevice=1, **exp)
                        if r2.get("result") != 0 and r2.get("token"):
                            r = r2   # pidió el paso intermedio: probar tfa_login con este código
                            r2 = api.raw("tfa_login", token=r["token"], code=codigo,
                                         trustdevice=1, **exp)
                except requests.RequestException as e:
                    raise Salida(2, f"Error de red en el 2FA: {e}")
                if r2.get("result") == 0 and r2.get("auth"):
                    return exito(h, r2)
                log.warning("2FA no aceptado (intento %d/3). Respuesta: %s", intento + 1, _diag(r2))
            raise Salida(5, "No se pudo completar el 2FA.\n" + MENSAJE_2FA)
        errores.append(f"{h}: error {r.get('result')} - {r.get('error')}")
    if k_pw and any("2000" in e for e in errores):
        errores.append("(la contraseña viene de key.ini: revisa que sea correcta)")
    raise Salida(5, "No se pudo iniciar sesión en pCloud:\n  " + "\n  ".join(errores))


def _login_oauth(c, hosts):
    """OAuth2 documentado: el login (con 2FA) se hace en el navegador."""
    cid = c.get("oauth_client_id", "").strip()
    secret = c.get("oauth_client_secret", "").strip()
    url = f"https://my.pcloud.com/oauth2/authorize?client_id={cid}&response_type=code"
    print("\nAbre esta dirección, inicia sesión en pCloud (con tu 2FA) y autoriza la app:")
    print("  " + url)
    try:
        webbrowser.open(url)
    except Exception:  # noqa
        pass
    code = input("\nPega aquí el código que te muestra pCloud: ").strip()
    errores = []
    for h in hosts:
        try:
            r = PCloud(h).raw("oauth2_token", client_id=cid, client_secret=secret, code=code)
        except requests.RequestException as e:
            errores.append(f"{h}: {e}")
            continue
        if r.get("result") == 0 and r.get("access_token"):
            return "oauth", h, r["access_token"], None
        errores.append(f"{h}: error {r.get('result')} - {r.get('error')}")
    raise Salida(5, "No se pudo obtener el token OAuth:\n  " + "\n  ".join(errores))


def _validar_token(hosts, token):
    """Prueba un token "auth" en cada servidor. Devuelve (host, info) o lanza Salida(5)."""
    errores = []
    for h in hosts:
        try:
            info = PCloud(h, auth=token).raw("userinfo")
        except requests.RequestException as e:
            errores.append(f"{h}: {e}")
            continue
        if info.get("result") == 0:
            return h, info
        errores.append(f"{h}: error {info.get('result')} - {info.get('error')}")
    raise Salida(5, "El token no es válido:\n  " + "\n  ".join(errores))


def _pedir(texto):
    """input() que trata Ctrl+Z / fin de entrada como cadena vacía."""
    try:
        return input(texto).strip()
    except EOFError:
        return ""


def _guia_app_oauth(c, ruta_config):
    """Opción 2 sin app configurada: explica cómo pedirla y guarda Client ID y Secret.
    Devuelve True si quedan guardados."""
    print("""
  Para entrar con 2FA, pCloud exige hacer el login en su web (OAuth). Para eso
  hace falta una "app" de pCloud, que se pide UNA vez y sirve para siempre
  (y para otras cuentas: cada una hace luego su propio login):

    1. Abre https://docs.pcloud.com e inicia sesión con tu cuenta.
    2. Ve a "My Apps" y crea una app nueva:
         - tipo: Personal use     - carpetas: All folders     - Write access: Yes
    3. pCloud tiene que aprobarla (puede tardar unos días; te llega un email).
    4. Ya aprobada, en "My Apps" verás su Client ID y su Client Secret.
       Cópialos aquí: se guardan en config.ini y no se vuelven a pedir.
""")
    if _pedir("  ¿Abro ahora docs.pcloud.com en el navegador? (S/n): ").lower() not in ("n", "no"):
        try:
            webbrowser.open("https://docs.pcloud.com/my_apps/")
        except Exception:  # noqa
            pass
    cid = _pedir("\n  Client ID (Intro sin nada = volver al menú): ")
    if not cid:
        return False
    secret = _pedir("  Client Secret: ")
    if not secret:
        return False
    guardar_en_ini(ruta_config, "cuenta", "oauth_client_id", cid)
    guardar_en_ini(ruta_config, "cuenta", "oauth_client_secret", secret)
    c["oauth_client_id"], c["oauth_client_secret"] = cid, secret
    log.info("Client ID y Client Secret guardados en config.ini ([cuenta]).")
    return True


def _menu_login(c, hosts, ruta_config, ruta_key):
    """Menú para iniciar sesión a mano. Devuelve (tipo, host, token, email)."""
    hay_oauth = bool(c.get("oauth_client_id", "").strip() and c.get("oauth_client_secret", "").strip())
    hay_key = os.path.exists(ruta_key)
    while True:
        print(f"""
  ════════════════  INICIAR SESIÓN EN PCLOUD  ════════════════
  No hay una sesión guardada (o ha caducado). Solo hay que hacerlo
  una vez: luego se guarda cifrada en config.ini y entra solo,
  también desde el Programador de tareas.

  ¿Tu cuenta tiene verificación en dos pasos (2FA, código en el móvil)?

    1) NO tiene 2FA  -> email y contraseña{"   [key.ini encontrado]" if hay_key else ""}
    2) SÍ tiene 2FA  -> login en el navegador (OAuth){"   [app ya configurada]" if hay_oauth else ""}
    3) Tengo un token copiado del navegador (avanzado)
    0) Salir

  (Si ya usabas sync_pcloud en otra carpeta de este PC, también puedes
   salir con 0 y copiar su línea "sesion = dpapi:..." a este config.ini.)
""")
        op = _pedir("  Elige 0, 1, 2 o 3: ")
        try:
            if op == "0":
                raise Salida(5, "Inicio de sesión cancelado: no se ha sincronizado nada.")
            if op == "1":
                return _login_password(c, hosts, ruta_key, True)
            if op == "2":
                if not hay_oauth:
                    if not _guia_app_oauth(c, ruta_config):
                        continue
                    hay_oauth = True
                return _login_oauth(c, hosts)
            if op == "3":
                print("""
  Cómo sacar el token:
    1. Entra en https://my.pcloud.com con Chrome o Edge (con tu 2FA).
    2. Pulsa F12 -> pestaña Network (Red) -> F5 -> escribe  eapi  en el filtro.
    3. Pincha en una petición (userinfo, listfolder...): en su URL verás
       auth=XXXX...  Copia solo lo que va detrás de "auth=" (hasta el siguiente &).
    No pulses "Cerrar sesión" en la web: invalidaría el token.
""")
                token = _pedir("  Pega el token (Intro sin nada = volver al menú): ")
                if token.lower().startswith("auth="):
                    token = token[5:]
                token = token.split("&", 1)[0].strip()
                if not token:
                    continue
                h, info = _validar_token(hosts, token)
                return "auth", h, token, info.get("email")
            print("  Opción no válida.")
        except Necesita2FA:
            log.warning("Tu cuenta TIENE 2FA: con email y contraseña pCloud no deja entrar. "
                        "Elige la opción 2 (login en el navegador).")
        except Salida as e:
            if e.codigo != 5 or op == "0":
                raise
            log.warning("%s", e)
            log.warning("Vuelve a intentarlo o elige otra opción.")


def conectar(cfg, ruta_config, interactivo):
    c = cfg["cuenta"]
    hosts = _hosts(c)

    # 0) Token pegado a mano (p. ej. copiado del navegador): se valida, se
    #    guarda cifrado en "sesion" y se borra de "token_manual".
    manual = c.get("token_manual", "").strip()
    if manual:
        try:
            h, info = _validar_token(hosts, manual)
        except Salida as e:
            raise Salida(5, f"El token_manual de config.ini no es válido. {e}")
        valor = cifrar_sesion({"tipo": "auth", "host": h, "token": manual})
        guardar_en_ini(ruta_config, "cuenta", "sesion", valor)
        guardar_en_ini(ruta_config, "cuenta", "token_manual", "")
        log.info("token_manual válido en %s (%s). Guardado en 'sesion'%s y borrado de "
                 "'token_manual'.", h, info.get("email", "?"),
                 " cifrado con DPAPI" if valor.startswith("dpapi:") else "")
        return PCloud(h, auth=manual)

    # 1) Sesión guardada
    valor = c.get("sesion", "").strip()
    if valor:
        try:
            ses = descifrar_sesion(valor)
        except Exception as e:  # noqa
            log.warning("No se puede descifrar la sesión guardada (%s). "
                        "¿Otro usuario de Windows u otro PC? Hay que iniciar sesión de nuevo.", e)
            ses = None
        if ses:
            api = PCloud(ses["host"], **{ses["tipo"]: ses["token"]})
            try:
                info = api.call("userinfo")
                log.info("Conectado a %s como %s (sesión guardada)", ses["host"], info.get("email", "?"))
                return api
            except PCloudError as e:
                log.warning("La sesión guardada ya no es válida (%s).", e)
            except requests.RequestException as e:
                raise Salida(2, f"Sin conexión con pCloud: {e}")

    # 2) Hay que iniciar sesión
    ruta_key = os.path.join(os.path.dirname(ruta_config), "key.ini")
    if interactivo:
        tipo, host, token, email = _menu_login(c, hosts, ruta_config, ruta_key)
    elif os.path.exists(ruta_key) and not c.get("oauth_client_id", "").strip():
        # Desatendido con key.ini (cuentas sin 2FA): puede entrar solo.
        tipo, host, token, email = _login_password(c, hosts, ruta_key, False)
    else:
        raise Salida(5, "No hay una sesión válida de pCloud. Ejecuta sync_pcloud.bat a mano "
                        "(sin --auto) para iniciar sesión; después ya funcionará en automático.")

    valor = cifrar_sesion({"tipo": tipo, "host": host, "token": token})
    guardar_en_ini(ruta_config, "cuenta", "sesion", valor)
    log.info("Sesión iniciada en %s%s. Token guardado en config.ini%s.",
             host, f" como {email}" if email else "",
             " (cifrado con DPAPI)" if valor.startswith("dpapi:") else "")
    return PCloud(host, **{tipo: token})


# =========================================================================== #
#  Utilidades
# =========================================================================== #
def ruta_larga_windows(p):
    """Prefijo \\\\?\\ para soportar rutas de más de 260 caracteres en Windows."""
    p = os.path.abspath(p)
    if os.name != "nt":
        return p
    if not p.startswith("\\\\?\\"):
        p = ("\\\\?\\UNC\\" + p[2:]) if p.startswith("\\\\") else ("\\\\?\\" + p)
    # La raíz de un recurso compartido (\\servidor\recurso) o de un disco tiene
    # que acabar en "\": si no, Windows/Python pegan las subcarpetas sin
    # separador ("...\VMware" + "vCenter" -> "...\VMwarevCenter").
    if not os.path.splitdrive(p)[1]:
        p += "\\"
    return p


def unir(a, b):
    return f"{a}/{b}" if a else b


def ancestros(rel):
    partes = rel.split("/")[:-1]
    return ["/".join(partes[:i + 1]) for i in range(len(partes))]


def bajo_alguno(rel, conjunto):
    return any(a in conjunto for a in ancestros(rel))


def preciso(n):
    """Tamaño con 2 decimales para el progreso (412.37 GB): así cambia a
    menudo aunque el porcentaje avance despacio."""
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.2f} {u}"
        n /= 1024


_DIAS = ("lun", "mar", "mié", "jue", "vie", "sáb", "dom")


def hora_fin(seg_restantes):
    """'hoy 18:40', 'mañana 03:15' o 'jue 23 10:05'."""
    t = time.localtime(time.time() + max(0, seg_restantes))
    hoy = time.localtime()
    dias = (time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1)) -
            time.mktime((hoy.tm_year, hoy.tm_mon, hoy.tm_mday, 0, 0, 0, 0, 0, -1))) / 86400
    hm = time.strftime("%H:%M", t)
    if round(dias) == 0:
        return f"hoy {hm}"
    if round(dias) == 1:
        return f"mañana {hm}"
    return f"{_DIAS[t.tm_wday]} {t.tm_mday} {hm}"


def linea_progreso(etiqueta, ancho_et, hecho, total, vel, resto_txt, cola=""):
    """Una línea de progreso con columnas fijas, empezando siempre por la barra:
    [1/2] [█████████░░░]  77.04%   241.60 GB de 313.6 GB    1.4 MB/s   quedan 14 h 07 min  · nombre
    """
    frac = hecho / max(total, 1)
    vel_txt = velocidad(vel) if vel is not None else ""
    txt = (f"{etiqueta:<{ancho_et}} {barra(frac, 12)} {frac * 100:6.2f}%  "
           f"{preciso(hecho):>10} de {legible(total):<9} {vel_txt:>22}   {resto_txt}")
    return txt + (f"  · {cola}" if cola else "")


def rango_fin(seg_a, seg_b):
    """'entre mañana 07:42 y 23:07' (mismo día) o 'entre mañana 07:42 y sáb 25 10:00'."""
    a, b = hora_fin(seg_a), hora_fin(seg_b)
    dia_a, _, hm_a = a.rpartition(" ")
    dia_b, _, hm_b = b.rpartition(" ")
    return f"entre {a} y {hm_b}" if dia_a == dia_b else f"entre {a} y {b}"


def velocidad(bps):
    """'1.4 MB/s (12 Mbps)': las dos unidades, como en el informe."""
    mbps = bps * 8 / 1e6
    return f"{legible(bps)}/s ({mbps:.1f} Mbps)" if mbps < 10 else f"{legible(bps)}/s ({mbps:.0f} Mbps)"


def legible(n):
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


class Exclusiones:
    def __init__(self, texto):
        self.patrones = [p.strip().lower() for p in texto.replace("\n", ";").split(";") if p.strip()]

    def __call__(self, rel):
        """¿Está excluido? También si lo está alguna de las carpetas que lo contienen:
        lo que hay dentro de una carpeta excluida no se sube ni se borra de la nube."""
        rel_l = rel.lower()
        return any(fnmatch.fnmatchcase(r if "/" in p else r.rsplit("/", 1)[-1], p)
                   for r in [rel_l, *ancestros(rel_l)] for p in self.patrones)


def sha1_fichero(ruta, bloque=4 * 1024 * 1024, progreso=None):
    """SHA-1 de un fichero local. progreso(n) se llama con cada bloque leído."""
    h = hashlib.sha1()
    with open(ruta, "rb") as f:
        while True:
            b = f.read(bloque)
            if not b:
                break
            h.update(b)
            if progreso:
                progreso(len(b))
    return h.hexdigest()


def duracion(seg):
    seg = int(seg)
    if seg < 90:
        return f"{seg} s"
    if seg < 5400:
        return f"{round(seg / 60)} min"
    return f"{seg // 3600} h {seg % 3600 // 60:02d} min"


def timeout_checksum(tam):
    """pCloud calcula el SHA-1 en su servidor: con ficheros enormes puede
    tardar. Margen de 60 s + 1 s por cada 50 MB (p. ej. 100 GB -> ~35 min)."""
    return 60 + int(tam / (50 * 1024 * 1024))


# =========================================================================== #
#  Escaneo local y remoto
# =========================================================================== #
def escanear_local(raiz, excluido):
    items, ilegibles = {}, set()

    def on_error(e):
        try:
            rel = os.path.relpath(e.filename, raiz).replace(os.sep, "/") if e.filename else "?"
        except ValueError:
            rel = str(e.filename)
        ilegibles.add("" if rel == "." else rel)
        log.error("  No se puede leer la carpeta local %s (%s)", e.filename, e.strerror)

    for dirpath, dirnames, filenames in os.walk(raiz, onerror=on_error):
        rel_dir = os.path.relpath(dirpath, raiz).replace(os.sep, "/")
        rel_dir = "" if rel_dir == "." else rel_dir
        seguir = []
        for d in dirnames:
            rel = unir(rel_dir, d)
            full = os.path.join(dirpath, d)
            if excluido(rel):
                continue
            if os.path.islink(full) or (hasattr(os.path, "isjunction") and os.path.isjunction(full)):
                log.info("  (se ignora enlace/junction %s)", rel)
                continue
            items[rel] = {"dir": True}
            seguir.append(d)
        dirnames[:] = seguir
        for f in filenames:
            rel = unir(rel_dir, f)
            if excluido(rel):
                continue
            full = os.path.join(dirpath, f)
            try:
                st = os.stat(full)
            except OSError as e:
                ilegibles.add(rel)
                log.error("  No se puede leer %s (%s)", rel, e.strerror)
                continue
            items[rel] = {"dir": False, "size": st.st_size, "mtime": st.st_mtime,
                          "mtime_ns": st.st_mtime_ns, "full": full}
    return items, ilegibles


def aplanar_remoto(meta, prefijo, out):
    for it in meta.get("contents", []):
        rel = unir(prefijo, it["name"])
        if it.get("isfolder"):
            out[rel] = {"dir": True, "id": it["folderid"]}
            aplanar_remoto(it, rel, out)
        else:
            out[rel] = {"dir": False, "id": it["fileid"], "size": int(it.get("size", 0)),
                        "hash": str(it.get("hash", ""))}


def asegurar_carpeta_remota(api, ruta, simular):
    partes = [p for p in ruta.split("/") if p]
    actual, fid = "", 0
    for p in partes:
        actual += "/" + p
        if simular:
            try:
                fid = api.call("listfolder", path=actual, nofiles=1)["metadata"]["folderid"]
            except PCloudError as e:
                if e.codigo in (2005, 2002):
                    return None
                raise
        else:
            fid = api.call("createfolderifnotexists", path=actual)["metadata"]["folderid"]
    return fid


# =========================================================================== #
#  Una pasada de sincronización local -> remota
# =========================================================================== #
def barra(frac, ancho=20):
    frac = 0.0 if frac < 0 else 1.0 if frac > 1 else frac
    k = int(round(frac * ancho))
    return "[" + "█" * k + "░" * (ancho - k) + "]"


def puntos(texto, ancho=34):
    return texto + " " + "." * max(2, ancho - len(texto))


_ULTIMO_PROGRESO_LOG = [0.0]


def progreso_extra():
    """extra= para log.info de líneas de progreso: devuelve si esta tanda
    debe ir también al fichero de log (una vez cada PROGRESO_LOG_SEG)."""
    ahora = time.time()
    if ahora - _ULTIMO_PROGRESO_LOG[0] >= PROGRESO_LOG_SEG:
        _ULTIMO_PROGRESO_LOG[0] = ahora
        return {"al_log": True}
    return {"al_log": False}


class _FormatoConsola(logging.Formatter):
    """Consola: las líneas que salen juntas se agrupan bajo una cabecera
        <línea en blanco>
        <línea en blanco>
        ─── 2026-10-23 02:09:15 ───
        línea
        línea
    Empieza una tanda nueva si han pasado CABECERA_PAUSA_SEG sin escribir
    nada, o CABECERA_MAX_SEG desde la última cabecera. (El fichero .log
    mantiene la fecha y hora en cada línea.)"""
    CABECERA_PAUSA_SEG = 2
    CABECERA_MAX_SEG = 15

    def __init__(self):
        super().__init__("%(message)s")
        self._ultima = 0.0
        self._cabecera = 0.0

    def format(self, record):
        txt = sin_secretos(super().format(record))
        t = record.created
        if (t - self._ultima >= self.CABECERA_PAUSA_SEG or
                t - self._cabecera >= self.CABECERA_MAX_SEG):
            self._cabecera = t
            cab = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))
            txt = f"\n\n─── {cab} ───\n{txt}"
        self._ultima = t
        return txt


def _norm_remota(r):
    return "/" + r.strip().strip("/").lower()


def validar_trabajos(trabajos):
    """Comprueba las [sync ...] antes de tocar nada. Lo peligroso es que una
    carpeta de la nube esté DENTRO de otra (o sea la misma): la de fuera vería
    la de dentro como 'solo en la nube' y la borraría entera."""
    ok = True
    vistos = []
    for nombre, sec in trabajos:
        local, remota = sec.get("local", "").strip(), sec.get("remota", "").strip()
        if not local or not remota:
            log.error("config.ini: a [sync %s] le falta local= o remota=", nombre)
            ok = False
            continue
        r = _norm_remota(remota)
        if r == "/":
            log.error("config.ini: [sync %s] tiene remota = / (la raíz de pCloud). No se permite.", nombre)
            ok = False
            continue
        for otro, r2, remota2 in vistos:
            if r == r2:
                log.error("config.ini: [sync %s] y [sync %s] usan la MISMA carpeta en la nube (%s). "
                          "Cada una borraría lo de la otra.", otro, nombre, remota)
                ok = False
            elif r.startswith(r2 + "/") or r2.startswith(r + "/"):
                fuera, dentro = (otro, nombre) if r.startswith(r2 + "/") else (nombre, otro)
                log.error("config.ini: la carpeta de la nube de [sync %s] está DENTRO de la de "
                          "[sync %s] (%s / %s). [sync %s] la borraría entera. Usa carpetas "
                          "separadas, p. ej. /Backup/Fotos y /Backup/Documentos.",
                          dentro, fuera, remota2, remota, fuera)
                ok = False
        vistos.append((nombre, r, remota))
    if not ok:
        log.error("No se ha hecho nada. Corrige config.ini y vuelve a ejecutar.")
    return ok


def rotar_log(ruta, max_bytes, copias):
    """Si el log supera max_bytes: log.(copias) se borra, log.2 -> log.3,
    log.1 -> log.2, log -> log.1. Con copias = 0 simplemente se vacía.
    max_bytes = 0 -> nunca rota. Devuelve True si ha rotado."""
    try:
        if max_bytes <= 0 or not os.path.exists(ruta) or os.path.getsize(ruta) < max_bytes:
            return False
        if copias == 0:
            open(ruta, "w").close()
            return True
        for i in range(copias, 0, -1):
            origen = ruta if i == 1 else f"{ruta}.{i - 1}"
            destino = f"{ruta}.{i}"
            if os.path.exists(origen):
                os.replace(origen, destino)
        return True
    except OSError as e:
        print(f"Aviso: no se pudo rotar el log ({e}); se sigue escribiendo en el mismo.")
        return False


def limpiar_secretos_log(ruta):
    """Hasta la 2.19, un corte de conexión podía dejar el token de la sesión
    escrito en el log: se tapa en los que ya hay (también en .1, .2...)."""
    for r in [ruta] + [f"{ruta}.{i}" for i in range(1, 21)]:
        try:
            if not os.path.exists(r):
                continue
            with open(r, encoding="utf-8", errors="replace", newline="") as f:
                if not any(_SECRETOS.search(ln) and sin_secretos(ln) != ln for ln in f):
                    continue
            with open(r, encoding="utf-8", errors="replace", newline="") as f, \
                    open(r + ".tmp", "w", encoding="utf-8", newline="") as g:
                for ln in f:
                    g.write(sin_secretos(ln))
            os.replace(r + ".tmp", r)
        except OSError as e:
            print(f"Aviso: no se pudo limpiar {os.path.basename(r)} ({e}).")


class _FiltroLog(logging.Filter):
    def filter(self, record):
        return getattr(record, "al_log", True)


def fase(n, lado, texto):
    log.info("")
    log.info("[%d/5] %-13s %s", n, lado, texto)


SANGRIA = ""   # todo pegado a la izquierda (cada tanda ya lleva su cabecera de fecha)


def sincronizar(api, nombre, local_raiz, remota_raiz, opc, excluido, cache, simular, ej=None, enc=None):
    """Devuelve (codigo, acciones_realizadas_o_previstas).
    enc = {"cif": Cifrador, "nombres": bool} si esta carpeta se sube encriptada."""
    t0 = time.time()

    def motivo(texto):
        if ej:
            ej.motivo = texto

    def problema(que, fichero, detalle, bytes_=None):
        """Lo que salió mal con un fichero, para que el informe lo explique."""
        if ej:
            if isinstance(detalle, Exception):
                detalle = motivo_error(detalle, con_detalle=not ej.oculto)
            ej.problema(que, fichero, detalle, bytes_)

    if not os.path.isdir(local_raiz):
        log.error("La carpeta local NO existe o no está accesible: %s", local_raiz)
        log.error("Abortado (si fuera un disco desconectado, se borraría toda la nube).")
        motivo(f"la carpeta local no existe o no está accesible ({local_raiz})")
        return 3, 0, []
    remota_raiz = "/" + remota_raiz.strip().strip("/")
    if remota_raiz == "/":
        log.error("La ruta remota no puede ser la raíz '/' de pCloud. Abortado.")
        motivo("la carpeta de la nube no puede ser la raíz /")
        return 2, 0, []

    # ===================== [1/5] LOCAL ======================================
    fase(1, "LOCAL", "Leyendo la carpeta de tu PC")
    loc, ilegibles = escanear_local(ruta_larga_windows(local_raiz), excluido)
    if "" in ilegibles:
        log.error("No se puede leer la carpeta raíz local. Abortado.")
        motivo(f"no se puede leer la carpeta local ({local_raiz})")
        return 3, 0, []
    n_loc = sum(1 for v in loc.values() if not v["dir"])
    log.info("%s→ %d ficheros, %d carpetas, %s", SANGRIA, n_loc, len(loc) - n_loc,
             legible(sum(v.get("size", 0) for v in loc.values())))

    # Carpeta encriptada: a partir de aquí todo se compara con los nombres y
    # tamaños que tiene (o tendrá) cada fichero en la nube ya encriptado.
    largos = []
    if enc:
        cif, nombres = enc["cif"], enc["nombres"]
        nuevo = {}
        for rel, v in loc.items():
            en_nube = cif.nombre(rel, v["dir"], nombres)
            if any(len(seg) > ENC.MAX_SEGMENTO for seg in en_nube.split("/")):
                largos.append(rel)
                continue
            w = dict(v, plano=rel)
            if not v["dir"]:
                w["size_plano"], w["size"] = v["size"], ENC.tamano_encriptado(v["size"])
            nuevo[en_nube] = w
        loc = nuevo
        ilegibles = ({cif.nombre(i, True, True) for i in ilegibles if i} if nombres
                     else {x for i in ilegibles if i for x in (i, i + ENC.SUFIJO)}) | ({""} & ilegibles)
        log.info("%s  (se sube ENCRIPTADO%s)", SANGRIA,
                 ", con los nombres también encriptados" if nombres else f", con los nombres visibles + {ENC.SUFIJO}")
        for rel in largos:
            problema("SUBIR", rel, "el nombre es demasiado largo para encriptarlo (máx. unos 143 caracteres): acórtalo")
        for rel in largos[:20]:
            log.error("%sNOMBRE DEMASIADO LARGO para encriptarlo (máx. unos 143 caracteres por nombre): "
                      "%s → no se sube", SANGRIA, rel)
        if len(largos) > 20:
            log.error("%s... y %d más con el nombre demasiado largo", SANGRIA, len(largos) - 20)

    def ver(rel):
        """Cómo se muestra una ruta de la nube: con los nombres encriptados, la original."""
        if not enc or not enc["nombres"]:
            return rel
        if rel in loc:
            return loc[rel]["plano"]
        o = enc["cif"].nombre_original(rel, bool(rem.get(rel, {}).get("dir")), True)
        return o if o is not None else rel

    def plano(rel, es_dir):
        """Nombre local que corresponde a una ruta de la nube (para las exclusiones)."""
        if not enc:
            return rel
        o = enc["cif"].nombre_original(rel, es_dir, enc["nombres"])
        return o if o is not None else rel

    # ===================== [2/5] NUBE =======================================
    fase(2, "NUBE", "Leyendo la carpeta en pCloud")
    raiz_id = asegurar_carpeta_remota(api, remota_raiz, simular)
    rem = {}
    if raiz_id is not None:
        meta = api.call("listfolder", folderid=raiz_id, recursive=1, timeout=600)["metadata"]
        aplanar_remoto(meta, "", rem)
    n_rem = sum(1 for v in rem.values() if not v["dir"])
    log.info("%s→ %d ficheros, %d carpetas, %s", SANGRIA, n_rem, len(rem) - n_rem,
             legible(sum(v.get("size", 0) for v in rem.values())))

    if ej:
        # El fichero más grande que ya hay en la nube: por si lo que se sube en esta
        # ejecución es pequeño, el test de bajada usa este para medir bien.
        mayor = max(((v["size"], rel) for rel, v in rem.items() if not v["dir"]), default=None)
        if mayor:
            ej.mayor_nube = (mayor[0], rem[mayor[1]]["id"], ver(mayor[1]))
        ej.cif = enc["cif"] if enc else None

    # ¿La clave actual descifra lo que ya hay encriptado? (por si se escribió otra
    # clave en otro PC: con nombres visibles y comparando por tamaño no se notaría
    # y se mezclarían dos claves en la misma carpeta). Se baja solo el primer bloque
    # del fichero encriptado más pequeño.
    if enc:
        candidatos = sorted((v["size"], rel) for rel, v in rem.items() if not v["dir"]
                            and v["size"] > ENC.CABECERA + ENC.FIRMA
                            and ENC.tamano_desencriptado(v["size"]) is not None)
        for tam, rel in candidatos[:3]:
            try:
                ini = api.cabecera(rem[rel]["id"], min(tam, ENC.CABECERA + ENC.FIRMA + ENC.BLOQUE))
            except Exception as e:  # noqa
                log.warning("%sNo se pudo comprobar la clave con %s (%s)", SANGRIA, rel, e)
                continue
            if ini[:len(ENC.MAGIA)] != ENC.MAGIA:
                continue                  # no está encriptado: se mira otro
            try:
                enc["cif"].abrir_bloque(ini[ENC.CABECERA:], int.from_bytes(ini[len(ENC.MAGIA):ENC.CABECERA], "little"))
            except ENC.ClaveIncorrecta:
                log.error("La clave de encriptado actual NO descifra lo que ya hay encriptado en esta carpeta "
                          "de pCloud (por ejemplo %s). ¿Se escribió otra clave? NO se sincroniza esta carpeta, "
                          "para no mezclar dos claves. Escribe la clave de siempre con "
                          "sync_pcloud_encriptado.bat; si de verdad quieres otra, usa su opción 4.", rel)
                motivo("la clave de encriptado actual no descifra lo que ya hay en la nube")
                return 2, 0, []
            break

    # Lo que está en la nube en el otro modo (en claro en una carpeta encriptada,
    # o .cry en una que ya no se encripta) no se toca: lo borra
    # sync_pcloud_encriptado.bat al cambiar el encriptado, o tú desde la web.
    ajenos = []
    if enc:
        dirs_ajenos = set()
        for rel in sorted(rem, key=lambda r: (r.count("/"), r)):
            v = rem[rel]
            if bajo_alguno(rel, dirs_ajenos) or \
                    enc["cif"].nombre_original(rel, v["dir"], enc["nombres"]) is None:
                ajenos.append(rel)
                if v["dir"]:
                    dirs_ajenos.add(rel)
    else:
        ajenos = [rel for rel, v in rem.items() if not v["dir"] and rel.endswith(".cry") and rel not in loc]
    if ajenos:
        f_aj = [r for r in ajenos if not rem[r]["dir"]]
        log.warning("%s%d fichero(s) de la nube (%s) están %s: NO se tocan. Bórralos con "
                    "sync_pcloud_encriptado.bat (opción 3) o desde la web de pCloud.", SANGRIA, len(f_aj),
                    legible(sum(rem[r]["size"] for r in f_aj)),
                    "SIN ENCRIPTAR (de antes de activar el encriptado)" if enc else
                    "ENCRIPTADOS (.cry), pero esta carpeta ya no se encripta")
        for r in sorted(ajenos)[:5]:
            log.warning("%s    %s%s", SANGRIA, r, "/" if rem[r]["dir"] else "")
        for r in ajenos:
            rem.pop(r, None)

    # ===================== [3/5] COMPARAR ===================================
    fase(3, "COMPARAR", "nombre + tamaño" + (" + SHA-1" if opc["comparar"] == "sha1" else ""))

    # borrados (de menos a más profundidad; una carpeta borrada arrastra su contenido)
    borrar, borrar_dirs = [], set()
    for rel in sorted(rem, key=lambda r: (r.count("/"), r)):
        if bajo_alguno(rel, borrar_dirs):
            continue
        if excluido(plano(rel, rem[rel]["dir"])):
            continue                      # excluido: no se toca en la nube
        if rel in ilegibles or bajo_alguno(rel, ilegibles):
            continue                      # no se pudo leer en local: no se borra por si acaso
        r, l = rem[rel], loc.get(rel)
        if l is None or l["dir"] != r["dir"]:
            borrar.append(rel)
            if r["dir"]:
                borrar_dirs.add(rel)
    n_borrados = sum(1 if not rem[b]["dir"] else
                     sum(1 for k, v in rem.items() if not v["dir"] and k.startswith(b + "/"))
                     for b in borrar)

    borrar_set = set(borrar)
    crear = sorted((rel for rel, v in loc.items() if v["dir"]
                    and not (rel in rem and rem[rel]["dir"] and rel not in borrar_set)),
                   key=lambda r: (r.count("/"), r))

    subir, iguales_tam = [], []
    n_nuevos = n_tam = 0
    # Ficheros modificados hace muy poco: probablemente se están escribiendo
    # (p. ej. una copia del NAS en curso). Se dejan para la próxima ejecución.
    limite_reciente = time.time() - opc["recientes_min"] * 60
    recientes = sorted(rel for rel, l in loc.items()
                       if not l["dir"] and opc["recientes_min"] > 0 and l["mtime"] > limite_reciente)
    pendientes = list(recientes)       # en uso o recientes: no son error
    for rel, l in loc.items():
        if l["dir"] or rel in recientes:
            continue
        r = rem.get(rel)
        if r is None or r["dir"] or rel in borrar_set:
            subir.append((rel, "nuevo"))
            n_nuevos += 1
        elif r["size"] != l["size"]:
            subir.append((rel, f"distinto tamaño: nube {legible(r['size'])}, local {legible(l['size'])}"))
            n_tam += 1
        else:
            iguales_tam.append(rel)

    b_iguales = sum(loc[r]["size"] for r in iguales_tam)
    sha = opc["comparar"] == "sha1"
    log.info("%s%s %4d  (%s)%s", SANGRIA, puntos("· Mismo nombre y tamaño"), len(iguales_tam),
             legible(b_iguales), "  → se comprueban por SHA-1" if sha and iguales_tam else
             "  → iguales, no se tocan")
    log.info("%s%s %4d%s", SANGRIA, puntos("· Distinto tamaño"), n_tam, "  → se subirán" if n_tam else "")
    log.info("%s%s %4d%s", SANGRIA, puntos("· Solo en local (nuevos)"), n_nuevos,
             "  → se subirán" if n_nuevos else "")
    log.info("%s%s %4d%s", SANGRIA, puntos("· Solo en la nube"), len(borrar),
             "  → se borrarán de la nube" if borrar else "")
    if recientes:
        log.info("%s%s %4d  → se dejan para la próxima ejecución", SANGRIA,
                 puntos(f"· Modificados hace < {opc['recientes_min']:g} min"), len(recientes))
        for rel in recientes:
            log.info("%s    %s  (modificado %s: puede que aún se esté escribiendo)", SANGRIA, ver(rel),
                     time.strftime("%H:%M:%S", time.localtime(loc[rel]["mtime"])))

    clave_l = f"{local_raiz}|{remota_raiz}"
    c_loc = cache["local"].setdefault(clave_l, {})
    c_rem = cache["remoto"]

    # --- comparación SHA-1 (opcional) -----------------------------------------
    # Encriptado: pCloud da el SHA-1 del fichero encriptado. Se leen de la nube
    # solo sus 32 primeros bytes (el nonce con que se encriptó), se vuelve a
    # encriptar el fichero local con ese nonce y se comparan los SHA-1.
    if sha and iguales_tam:
        def en_cache_loc(rel, nonce=None):
            l, ent = loc[rel], c_loc.get(rel)
            if not ent or ent[0] != l["size"] or ent[1] != l["mtime_ns"]:
                return False
            return not enc or (len(ent) >= 4 and (nonce is None or ent[3] == nonce))

        def en_cache_rem(rel):
            r = rem[rel]
            ent = c_rem.get(str(r["id"]))
            return bool(ent) and ent[0] == r["hash"] and (not enc or len(ent) >= 3)

        a_leer = [rel for rel in iguales_tam if not en_cache_loc(rel)]
        a_pedir = [rel for rel in iguales_tam if not en_cache_rem(rel)]
        bytes_leer = sum(loc[rel]["size"] for rel in a_leer)
        log.info("")
        log.info("%sComprobación SHA-1 de los %d ficheros con mismo nombre y tamaño:",
                 SANGRIA, len(iguales_tam))
        log.info("%sNUBE  > pCloud calcula el SHA-1 en su servidor: %d fichero(s)%s",
                 SANGRIA, len(a_pedir), " (el resto ya en caché)" if len(a_pedir) < len(iguales_tam) else "")
        log.info("%sLOCAL > hay que leer tu disco: %d fichero(s), %s%s", SANGRIA, len(a_leer),
                 legible(bytes_leer), " (el resto ya en caché)" if len(a_leer) < len(iguales_tam) else "")

        def sha_remoto(rel):
            # Solo hace las llamadas; la caché la actualiza el hilo principal.
            r = rem[rel]
            sr = api.call("checksumfile", fileid=r["id"],
                          timeout=timeout_checksum(r["size"]))["sha1"].lower()
            if not enc:
                return sr
            cab = api.cabecera(r["id"], ENC.CABECERA)
            if len(cab) < ENC.CABECERA or cab[:len(ENC.MAGIA)] != ENC.MAGIA:
                raise ValueError("no tiene la cabecera de un fichero encriptado")
            return sr, cab[len(ENC.MAGIA):ENC.CABECERA].hex()

        est = {"leidos": 0, "i": 0, "fich": "", "f_leido": 0, "f_tam": 0,
               "t_aviso": time.time(), "nube_aviso": -1}
        t_ini = t_guardado = time.time()

        def aviso(n=0):
            # Se llama con cada bloque leído: hay progreso aunque los ficheros
            # sean enormes (cientos de GB).
            est["leidos"] += n
            est["f_leido"] += n
            ahora = time.time()
            if ahora - est["t_aviso"] < AVISO_PROGRESO_SEG:
                return
            est["t_aviso"] = ahora
            vel = est["leidos"] / max(ahora - t_ini, 0.001)
            resto = (bytes_leer - est["leidos"]) / vel if vel > 0 else 0
            ex = progreso_extra()
            log.info("%s", linea_progreso(
                "LOCAL", 5, est["leidos"], bytes_leer, vel,
                f"quedan {duracion(resto)} – fin estimado {hora_fin(resto)}",
                f"leyendo [{est['i']}/{len(iguales_tam)}] {est['fich']} "
                f"({est['f_leido'] * 100 / max(est['f_tam'], 1):.2f}% de {legible(est['f_tam'])})"),
                extra=ex)
            hechos = sum(1 for f in futuros.values() if f.done())
            log.info("NUBE  > %d de %d SHA-1 recibidos de pCloud", hechos, len(futuros), extra=ex)

        def sha_local(rel, nonce):
            l = loc[rel]
            if en_cache_loc(rel, nonce):
                return c_loc[rel][2]
            try:
                if enc:
                    sl = enc["cif"].sha1_encriptado(l["full"], bytes.fromhex(nonce), progreso=aviso)
                else:
                    sl = sha1_fichero(l["full"], progreso=aviso)
            except PermissionError:
                log.warning("%sLOCAL > %s está EN USO por otro programa: se deja para la "
                            "próxima ejecución", SANGRIA, ver(rel))
                pendientes.append(rel)
                return None
            except OSError as e:
                log.error("%sLOCAL > no se puede leer %s (%s)", SANGRIA, ver(rel), e)
                problema("COMPROBAR", ver(rel), e, l["size"])
                return None
            c_loc[rel] = [l["size"], l["mtime_ns"], sl] + ([nonce] if enc else [])
            return sl

        def resultado_remoto(rel):
            r = rem[rel]
            if rel in futuros:
                if not futuros[rel].done():
                    log.info("%sNUBE  > esperando a que pCloud calcule el SHA-1 de %s (%s)...",
                             SANGRIA, ver(rel), legible(r["size"]))
                try:
                    res = futuros[rel].result()
                except Exception as e:  # noqa
                    log.error("%sNUBE  > falló el SHA-1 de %s: %s", SANGRIA, ver(rel), e)
                    problema("COMPROBAR", ver(rel), e, r["size"])
                    return None
                c_rem[str(r["id"])] = [r["hash"]] + (list(res) if enc else [res])
                return res
            ent = c_rem[str(r["id"])]
            return (ent[1], ent[2]) if enc else ent[1]

        with ThreadPoolExecutor(max_workers=opc["hilos"]) as pool:
            futuros = {rel: pool.submit(sha_remoto, rel) for rel in a_pedir}
            for i, rel in enumerate(iguales_tam, 1):
                l = loc[rel]
                est.update(i=i, fich=ver(rel), f_leido=0, f_tam=l["size"])
                calculado = rel in futuros or not en_cache_loc(rel)
                if enc:                       # primero el nonce de la nube, luego lo local
                    res = resultado_remoto(rel)
                    if res is None:
                        continue
                    sr, nonce = res
                    sl = sha_local(rel, nonce)
                    if sl is None:
                        continue
                else:                         # lo local mientras pCloud calcula
                    sl = sha_local(rel, None)
                    if sl is None:
                        continue
                    sr = resultado_remoto(rel)
                    if sr is None:
                        continue
                if sl != sr:
                    subir.append((rel, "mismo tamaño pero SHA-1 distinto"))
                    log.info("%s≠ DISTINTO  %s  → se subirá", SANGRIA, ver(rel))
                elif calculado:
                    log.info("%s= IDÉNTICO  %s", SANGRIA, ver(rel))
                if time.time() - t_guardado >= GUARDAR_CACHE_SEG and opc.get("guardar_cache"):
                    t_guardado = time.time()
                    opc["guardar_cache"]()   # si se corta, no se pierde lo ya calculado
        n_dist = sum(1 for _, m in subir if m.startswith("mismo tamaño"))
        n_uso = sum(1 for rel in iguales_tam if rel in pendientes)
        log.info("%sResultado SHA-1: %d idénticos, %d distintos%s", SANGRIA,
                 len(iguales_tam) - n_dist - n_uso, n_dist,
                 f", {n_uso} en uso (sin comprobar)" if n_uso else "")
    for k in list(c_loc):
        if k not in loc:
            del c_loc[k]

    subir.sort()
    total_subir = sum(loc[r]["size"] for r, _ in subir)
    acciones = len(borrar) + len(crear) + len(subir)

    # ===================== [4/5] PLAN =======================================
    fase(4, "PLAN", "Qué hay que hacer")
    if not acciones:
        if pendientes:
            log.info("%sNada más: la nube ya coincide con la carpeta local, salvo %d fichero(s) "
                     "pendiente(s) que se revisarán en la próxima ejecución.", SANGRIA, len(pendientes))
        else:
            log.info("%sNada: la nube ya es una copia exacta de la carpeta local.", SANGRIA)
        return (1 if largos else 0), 0, pendientes
    log.info("%s%s %d elemento(s), %d fichero(s)", SANGRIA, puntos("NUBE         > borrar", 30),
             len(borrar), n_borrados)
    log.info("%s%s %d", SANGRIA, puntos("NUBE         > crear carpetas", 30), len(crear))
    log.info("%s%s %d fichero(s), %s", SANGRIA, puntos("LOCAL → NUBE > subir", 30),
             len(subir), legible(total_subir))
    for b in borrar[:30]:
        log.info("%s- borrar  %s%s", SANGRIA, ver(b), "/  (carpeta entera)" if rem[b]["dir"] else "")
    for c in crear[:30]:
        log.info("%s+ carpeta %s/", SANGRIA, ver(c))
    for rel, motivo in subir[:30]:
        log.info("%s↑ subir   %s  (%s, %s)", SANGRIA, ver(rel), legible(loc[rel]["size"]), motivo)
    if max(len(borrar), len(crear), len(subir)) > 30:
        log.info("%s... (lista recortada a 30 por apartado)", SANGRIA)

    if opc["max_borrados"] > 0 and n_borrados > opc["max_borrados"]:
        log.error("Se borrarían %d ficheros en la nube y el límite es max_borrados = %d.",
                  n_borrados, opc["max_borrados"])
        log.error("Abortado sin tocar nada. Revisa con --simular y sube el límite si es correcto.")
        motivo(f"se iban a borrar {n_borrados} ficheros de la nube y el límite es max_borrados = {opc['max_borrados']}")
        return 3, 0, []

    if simular:
        log.info("")
        log.info("%s(SIMULACIÓN: no se ha tocado nada en la nube)", SANGRIA)
        return 0, acciones, pendientes

    # ===================== [5/5] EJECUTAR ===================================
    fase(5, "EJECUTAR", "Aplicando el plan")
    errores = len(largos)

    if borrar:
        log.info("%sNUBE > borrando %d elemento(s)...", SANGRIA, len(borrar))
    for b in borrar:
        r = rem[b]
        try:
            if r["dir"]:
                api.call("deletefolderrecursive", folderid=r["id"])
                log.info("%sborrada carpeta  %s/", SANGRIA, ver(b))
                if ej:
                    hijos = [v for k, v in rem.items() if not v["dir"] and k.startswith(b + "/")]
                    ej.borrado(ver(b) + "/", sum(v["size"] for v in hijos), len(hijos))
            else:
                api.call("deletefile", fileid=r["id"])
                log.info("%sborrado          %s", SANGRIA, ver(b))
                if ej:
                    ej.borrado(ver(b), r["size"], 1)
        except Exception as e:  # noqa
            errores += 1
            log.error("%sERROR borrando %s: %s", SANGRIA, ver(b), e)
            problema("BORRAR", ver(b) + ("/" if r["dir"] else ""), e, r.get("size"))

    ids = {"": raiz_id}
    for rel, v in rem.items():
        if v["dir"] and rel not in borrar_set and not bajo_alguno(rel, borrar_dirs):
            ids[rel] = v["id"]
    if crear:
        log.info("%sNUBE > creando %d carpeta(s)...", SANGRIA, len(crear))
    for c in crear:
        try:
            meta = api.call("createfolderifnotexists", path=f"{remota_raiz}/{c}")["metadata"]
            ids[c] = meta["folderid"]
            log.info("%screada carpeta   %s/", SANGRIA, ver(c))
        except Exception as e:  # noqa
            errores += 1
            log.error("%sERROR creando carpeta %s: %s", SANGRIA, ver(c), e)
            problema("CARPETA", ver(c) + "/", e)

    # --- subidas, con un panel de progreso común ----------------------------
    N = len(subir)
    if N:
        log.info("%sLOCAL → NUBE > subiendo %d fichero(s), %s, %s", SANGRIA, N, legible(total_subir),
                 "de uno en uno" if opc["paralelas"] == 1 else f"de {opc['paralelas']} en {opc['paralelas']}")
    panel = {"activos": {}, "hechos_bytes": 0, "hechos": 0, "t_ini": time.time(),
             "t_aviso": time.time(), "lock": threading.Lock(),
             "bytes_red": 0}      # bytes realmente enviados (con reintentos), para las estadísticas

    def pintar_panel(forzar=False):
        """Panel de progreso: una línea por fichero y una de TOTAL, todas con
        el mismo formato (etiqueta, barra, %, tamaño, velocidad, tiempo · detalle):
        [1/2] [█████████░░░]  77.04%   241.60 GB de 313.6 GB    1.4 MB/s   quedan 14 h 07 min  · nombre
        TOTAL [███████░░░░░]  61.59%   483.04 GB de 784.3 GB    2.9 MB/s   quedan ... – fin estimado ...  · 0 de 2 terminados
        """
        ahora = time.time()
        if not forzar and ahora - panel["t_aviso"] < AVISO_PROGRESO_SEG:
            return
        panel["t_aviso"] = ahora
        ex = progreso_extra()
        ancho = max(len(f"[{N}/{N}]"), len("TOTAL"))
        peor_fichero = 0.0
        for n in sorted(panel["activos"]):
            a = panel["activos"][n]
            vel = a["enviado"] / max(ahora - a["t"], 0.001)
            resto = (a["total"] - a["enviado"]) / vel if vel > 0 else 0
            if a["enviado"] >= a["total"]:
                resto_txt, vel = "esperando a pCloud", None   # enviado entero; pCloud lo guarda
            else:
                resto_txt = f"quedan {duracion(resto)}"
                peor_fichero = max(peor_fichero, resto)
            log.info("%s", linea_progreso(f"[{n}/{N}]", ancho, a["enviado"], a["total"], vel,
                                          f"{resto_txt:<20}", a["rel"]), extra=ex)
        hecho = panel["hechos_bytes"] + sum(a["enviado"] for a in panel["activos"].values())
        vel = hecho / max(ahora - panel["t_ini"], 0.001)
        # Optimista: la velocidad total se mantiene (al acabar un fichero, los
        # demás aprovechan su ancho de banda). Pesimista: cada fichero sigue a
        # su propio ritmo. El total no puede acabar antes que su fichero más lento.
        optimista = (total_subir - hecho) / vel if vel > 0 else 0
        pesimista = max(optimista, peor_fichero)
        if pesimista > optimista * 1.1 and pesimista - optimista > 600:
            resto_txt = (f"quedan entre {duracion(optimista)} y {duracion(pesimista)}"
                         f" – fin estimado {rango_fin(optimista, pesimista)}")
        else:
            resto_txt = f"quedan {duracion(pesimista)} – fin estimado {hora_fin(pesimista)}"
        log.info("%s", linea_progreso("TOTAL", ancho, hecho, total_subir, vel, resto_txt,
                                      f"{panel['hechos']} de {N} terminados"), extra=ex)

    def avance():
        """Por dónde va la subida, para la señal de vida y el informe."""
        ahora = time.time()
        with panel["lock"]:
            act = [(a["enviado"], a["total"], a["t"]) for a in panel["activos"].values()]
            hecho, listos = panel["hechos_bytes"] + sum(a[0] for a in act), panel["hechos"]
        vel = hecho / max(ahora - panel["t_ini"], 0.001)
        quedan = None
        if vel > 0:
            peor = [(tot - env) / (env / max(ahora - t, 0.001)) for env, tot, t in act if env > 0]
            quedan = max([(total_subir - hecho) / vel, 0] + peor)
        return {"ts_inicio": panel["t_ini"], "hecho": hecho, "total": total_subir, "terminados": listos,
                "ficheros": N, "quedan": quedan}

    def subir_uno(n, rel, motivo):
        l = loc[rel]
        vr = ver(rel)
        padre = rel.rsplit("/", 1)[0] if "/" in rel else ""
        nombre_f = rel.rsplit("/", 1)[-1]
        etiqueta = f"[{n}/{N}]"

        def registrar(resultado, intento, segundos=0.0, pico=0.0, fileid=None):
            if ej:
                ej.subida(vr, l["size"], segundos, pico, intento, resultado, fileid)

        if padre not in ids:
            log.error("%s ERROR: no existe la carpeta remota para %s", etiqueta, vr)
            registrar("ERROR", 1)
            problema("SUBIR", vr, "no se pudo crear antes su carpeta en la nube", l["size"])
            return False
        max_int = opc["intentos_verificacion"]
        intento = 1
        try:
            for intento in range(1, max_int + 1):
                log.info("%s empieza  %s  (%s)%s%s", etiqueta, vr, legible(l["size"]),
                         "  [encriptado]" if enc else "",
                         f"  intento {intento}/{max_int}" if intento > 1 else "")
                t = time.time()
                with panel["lock"]:
                    panel["activos"][n] = {"rel": vr, "enviado": 0, "total": l["size"], "t": t,
                                           "ck_t": t, "ck_b": 0, "pico": 0.0}

                def progreso(enviado, total):
                    with panel["lock"]:
                        a = panel["activos"][n]
                        panel["bytes_red"] += enviado - a["enviado"] if enviado >= a["enviado"] else enviado
                        a["enviado"] = enviado
                        ahora = time.time()
                        if ahora - a["ck_t"] >= 60:          # pico del fichero: su mejor minuto
                            a["pico"] = max(a["pico"], (enviado - a["ck_b"]) / (ahora - a["ck_t"]))
                            a["ck_t"], a["ck_b"] = ahora, enviado
                        pintar_panel()

                try:
                    meta, sha_env, enviados, nonce = api.subir(
                        ids[padre], nombre_f, l["full"], l["mtime"], progreso=progreso,
                        cifrador=enc["cif"] if enc else None, con_calma=True)
                except PermissionError:
                    # Windows no deja leerlo: otro programa lo tiene abierto
                    # (p. ej. la copia del NAS aún se está escribiendo).
                    log.warning("%s %s está EN USO por otro programa: no se sube ahora, se "
                                "intentará en la próxima ejecución", etiqueta, vr)
                    registrar("EN_USO", intento)
                    return "en_uso"
                except Exception as e:  # noqa
                    log.error("%s ERROR subiendo %s: %s", etiqueta, vr, e)
                    problema("SUBIR", vr, e, l["size"])
                    registrar("ERROR", intento, time.time() - t)
                    return False

                fallo = None
                if int(meta.get("size", -1)) != enviados:
                    fallo = f"tamaño en la nube {meta.get('size')} != enviado {enviados}"
                elif opc["verificar"]:
                    if enviados >= 1024 ** 3:
                        log.info("%s NUBE > verificando SHA-1 de %s...", etiqueta, vr)
                    try:
                        sha_nube = api.sha1_subido(meta, sha_env, timeout_checksum(enviados))
                    except Exception as e:  # noqa
                        log.error("%s ERROR verificando %s: %s", etiqueta, vr, e)
                        problema("VERIFICAR", vr, e, l["size"])
                        registrar("ERROR", intento, time.time() - t)
                        return False
                    if sha_nube != sha_env:
                        fallo = (f"el SHA-1 en la nube no coincide con lo enviado (enviado {sha_env[:12]}…, "
                                 f"nube {sha_nube[:12]}…, fileid {meta['fileid']})")

                if fallo:
                    log.warning("%s VERIFICACIÓN FALLIDA %s: %s. Se borra y se repite.",
                                etiqueta, vr, fallo)
                    try:
                        api.call("deletefile", fileid=meta["fileid"])
                    except Exception as e:  # noqa
                        log.error("%s no se pudo borrar la copia defectuosa: %s", etiqueta, e)
                    continue

                try:
                    st = os.stat(l["full"])
                    intacto = st.st_size == l.get("size_plano", enviados) and st.st_mtime_ns == l["mtime_ns"]
                except OSError:
                    intacto = False
                if not intacto:
                    log.warning("%s %s cambió mientras se subía; se revisará en la siguiente pasada",
                                etiqueta, vr)
                else:
                    extra = [nonce] if enc else []
                    c_loc[rel] = [l["size"], l["mtime_ns"], sha_env] + extra
                    c_rem[str(meta["fileid"])] = [str(meta.get("hash", "")), sha_env] + extra
                if enc:                       # para que el test de bajada pruebe a descifrarlo
                    opc.setdefault("encriptados", {})[meta.get("fileid")] = enc["cif"]
                dt = max(time.time() - t, 0.001)
                with panel["lock"]:
                    a = panel["activos"].pop(n, None) or {}
                    panel["hechos_bytes"] += l["size"]
                    panel["hechos"] += 1
                registrar("OK", intento, dt, a.get("pico") or l["size"] / dt, meta.get("fileid"))
                log.info("%s OK  %s  (%s en %s, %s)%s%s", etiqueta, vr,
                         legible(l["size"]), duracion(dt), velocidad(l["size"] / dt),
                         "  · encriptado" if enc else "",
                         "  · verificado: SHA-1 igual en local y en nube" if opc["verificar"] else "")
                return True
            log.error("%s ERROR: %s no se pudo subir correctamente tras %d intentos",
                      etiqueta, vr, max_int)
            registrar("ERROR", max_int)
            problema("SUBIR", vr, ("lo que guardó pCloud no coincide con lo enviado (SHA-1 distinto)"
                                   if "SHA-1" in (fallo or "") else "pCloud no guardó el fichero entero (tamaño distinto)")
                     + f" en {max_int} intento(s); la copia mala se borró de la nube", l["size"])
            return False
        finally:
            with panel["lock"]:
                panel["activos"].pop(n, None)

    muestreo = None
    if ej and N:
        muestreo = ESTAD.Muestreador(ej, lambda: (panel["bytes_red"], len(panel["activos"]))).iniciar()
        opc["avance"] = (ej.id, avance)
    try:
        with ThreadPoolExecutor(max_workers=opc["paralelas"]) as pool:
            resultados = list(pool.map(lambda a: subir_uno(*a),
                                       [(n, rel, m) for n, (rel, m) in enumerate(subir, 1)]))
    finally:
        if muestreo:
            opc["avance"] = None
            ej.est.avance(ej.id, None)
            ej.fase_subida(*muestreo.parar())
    errores += sum(1 for r in resultados if r is False)
    if ej:
        ej.errores += errores
    en_uso = [rel for (rel, _), r in zip(subir, resultados) if r == "en_uso"]
    pendientes += en_uso

    log.info("")
    log.info("%sPasada terminada en %s. Subido %s. Errores: %d%s", SANGRIA,
             duracion(time.time() - t0), legible(panel["hechos_bytes"]), errores,
             f". Pendientes (en uso o recientes): {len(pendientes)}" if pendientes else "")
    # Los ficheros en uso no cuentan como "cambios pendientes de esta pasada":
    # repetir la pasada no los va a liberar.
    return (1 if errores else 0), acciones - len(en_uso), pendientes


# =========================================================================== #
#  Estadísticas (estadisticas.db + estadisticas.html, junto a config.ini)
# =========================================================================== #
def rutas_estadisticas(ruta_config):
    carpeta = os.path.dirname(os.path.abspath(ruta_config))
    return os.path.join(carpeta, "estadisticas.db"), os.path.join(carpeta, "estadisticas.html")


def abrir_estadisticas(ruta_config):
    """Abre la base de datos. Si algo falla, avisa y devuelve None: la copia sigue igual."""
    if ESTAD is None:
        log.warning("No se encuentra sync_pcloud_estadisticas.py junto al programa: "
                    "se sincroniza igual, pero sin estadísticas.")
        return None
    try:
        return ESTAD.Estadisticas(rutas_estadisticas(ruta_config)[0])
    except Exception as e:  # noqa
        log.warning("No se pueden abrir las estadísticas (%s). Se sincroniza igual, sin ellas.", e)
        return None


MIN_TEST_BAJADA = 100 * 1024 * 1024    # por debajo, el test usa un fichero más grande de la nube
MIN_SEG_MEDIDA = 1.0                   # menos tiempo que esto no da una velocidad fiable


def test_bajada(api, est, ejecuciones, segundos, encriptados=None):
    """Si en esta ejecución se ha subido algo, baja durante `segundos` el fichero
    más grande subido (o, si es menor de 100 MB, el más grande que haya en la nube
    en estas carpetas), leyendo y descartando: no escribe nada en disco. Mide la
    velocidad de bajada y comprueba que pCloud lo sirve. Si falla, solo avisa."""
    encriptados = encriptados or {}
    subidos = [(b, fid, nombre, ej, encriptados.get(fid)) for ej in ejecuciones
               for (b, fid, nombre) in ej.subidos_ok if b > 0]
    if not subidos:
        return
    tam, fid, nombre, ej, cif = max(subidos, key=lambda x: x[0])
    origen = "del fichero recién subido"
    if tam < MIN_TEST_BAJADA:
        en_nube = [(m[0], m[1], m[2], e, getattr(e, "cif", None)) for e in ejecuciones
                   for m in [getattr(e, "mayor_nube", None)] if m]
        if en_nube:
            grande = max(en_nube, key=lambda x: x[0])
            if grande[0] > tam:
                tam, fid, nombre, ej, cif = grande
                origen = "del fichero más grande de la nube (lo subido era pequeño)"
    log.info("")
    log.info("[BAJADA] Test de bajada (%s) %s: %s (%s)", duracion(segundos), origen, nombre, legible(tam))
    bajado, t_ini = 0, None
    inicio = b""                       # principio del fichero, para probar a descifrarlo
    try:
        r = api.call("getfilelink", fileid=fid)
        url = f"{urlparse(api.base).scheme or 'https'}://{r['hosts'][0]}{r['path']}"
        with api.s.get(url, stream=True, timeout=(30, 60)) as resp:
            resp.raise_for_status()
            t_ini = t_aviso = time.time()
            for trozo in resp.iter_content(1 << 20):
                bajado += len(trozo)
                if cif and len(inicio) < ENC.CABECERA + ENC.FIRMA + ENC.BLOQUE:
                    inicio += trozo[:ENC.CABECERA + ENC.FIRMA + ENC.BLOQUE - len(inicio)]
                ahora = time.time()
                if ahora - t_aviso >= AVISO_PROGRESO_SEG:
                    t_aviso = ahora
                    t = ahora - t_ini
                    log.info("BAJADA %s %6.2f%% del test   %s bajados en %s   %s",
                             barra(t / segundos, 12), min(100, 100 * t / segundos), preciso(bajado), duracion(t),
                             velocidad(bajado / t), extra=progreso_extra())
                if ahora - t_ini >= segundos:
                    break
        seg = max(time.time() - t_ini, 0.001)
        completo = bajado >= tam
        if seg < MIN_SEG_MEDIDA:
            log.info("[BAJADA] OK: %s en %s%s. pCloud sirve el fichero; es demasiado pequeño para medir la "
                     "velocidad.", legible(bajado), duracion(seg), " (fichero completo)" if completo else "")
        else:
            log.info("[BAJADA] OK: %s en %s → %s%s. pCloud sirve el fichero.",
                     legible(bajado), duracion(seg), velocidad(bajado / seg), " (fichero completo)" if completo else "")
        if cif:
            try:
                n = min(len(inicio), ENC.CABECERA + ENC.FIRMA + ENC.BLOQUE)
                if inicio[:len(ENC.MAGIA)] != ENC.MAGIA or n < ENC.CABECERA:
                    raise ValueError("no empieza como un fichero encriptado")
                if n > ENC.CABECERA:          # si no, es un fichero vacío: solo lleva la cabecera
                    cif.abrir_bloque(inicio[ENC.CABECERA:n], int.from_bytes(inicio[len(ENC.MAGIA):ENC.CABECERA], "little"))
                log.info("[BAJADA] Encriptado: el principio del fichero bajado se descifra bien con tu clave.")
            except Exception as e:  # noqa
                log.warning("[BAJADA] OJO: el fichero bajado NO se pudo descifrar con la clave actual (%s).",
                            e.__class__.__name__ if not str(e) else e)
        est.bajada(ej.id, ej.carpeta, nombre, bajado, seg, "OK", "fichero completo" if completo else "",
                   oculto=getattr(ej, "oculto", False))
    except Exception as e:  # noqa
        log.warning("[BAJADA] El test de bajada falló: %s (solo es un aviso; la copia está verificada por SHA-1)", e)
        est.bajada(ej.id, ej.carpeta, nombre, bajado, (time.time() - t_ini) if t_ini else 0, "FALLO", motivo_error(e),
                   oculto=getattr(ej, "oculto", False))


def cerrar_estadisticas(api, est, ejecuciones, opc, ruta_config):
    """Al final de la ejecución: espacio de la cuenta, test de bajada y estadisticas.html."""
    try:
        info = api.call("userinfo")
        if "usedquota" in info and "quota" in info:
            est.cuenta(info["usedquota"], info["quota"])
            log.info("")
            log.info("[CUENTA] Espacio usado en pCloud: %s de %s (%.1f %%)", legible(info["usedquota"]),
                     legible(info["quota"]), 100 * info["usedquota"] / max(1, info["quota"]))
    except Exception as e:  # noqa
        log.warning("[CUENTA] No se pudo leer el espacio de la cuenta: %s", e)
    if opc["test_bajada"] > 0:
        test_bajada(api, est, ejecuciones, opc["test_bajada"], opc.get("encriptados", {}))
    with PUBLICANDO:                   # por si la última señal de vida aún se está enviando
        publicar_estadisticas(api, est, opc, ruta_config)
        est.cerrar()


PUBLICANDO = threading.Lock()


def publicar_estadisticas(api, est, opc, ruta_config, senal=False):
    """Sube las de este equipo, baja las de los demás y regenera el informe."""
    otros = []
    if opc.get("estadisticas_nube"):
        otros = estadisticas_en_nube(api, est, opc, ruta_config, senal)
    ruta_html = rutas_estadisticas(ruta_config)[1]
    if est.generar_html(ruta_html, VERSION, otros, bool(opc.get("estadisticas_nube")), opc.get("equipo", ""),
                        enlaces_informe(opc)) and not senal:
        log.info("[ESTADÍSTICAS] Actualizado %s", ruta_html)


PRIMERA_SENAL = 10 * 60                # las ejecuciones cortas no mandan ninguna
CADA_SENAL = 60 * 60
REINTENTO_SENAL = 10 * 60              # si no se pudo enviar
CADA_AVANCE = 60                       # el avance se apunta en local cada minuto


class SenalDeVida:
    """Hilo que, mientras dura la ejecución, manda cada hora a pCloud las
    estadísticas y el log de este equipo, baja las de los demás y regenera el
    informe. Así una subida de varios días no parece un equipo apagado. No para
    la subida, y si algo falla solo avisa."""

    def __init__(self, api, est, opc, ruta_config):
        self.args = (api, est, opc, ruta_config)
        self._parar = threading.Event()
        self._hilo = threading.Thread(target=self._bucle, daemon=True)
        self._hilo.start()

    def _bucle(self):
        api, est, opc, ruta_config = self.args
        proxima = time.time() + PRIMERA_SENAL
        while not self._parar.wait(CADA_AVANCE):
            try:
                av = opc.get("avance")
                if av:
                    datos = av[1]()
                    if opc.get("avance"):          # que no haya terminado mientras se calculaba
                        est.avance(av[0], datos)
                est.poner_meta("senal", int(time.time()))
                if time.time() < proxima:
                    continue
                with PUBLICANDO:
                    if self._parar.is_set():
                        return
                    proxima = time.time() + (CADA_SENAL if self._enviar(api, est, opc, ruta_config) else REINTENTO_SENAL)
            except Exception as e:  # noqa
                proxima = time.time() + REINTENTO_SENAL
                log.warning("[SEÑAL] No se pudo mandar la señal de vida: %s", e)

    @staticmethod
    def _enviar(api, est, opc, ruta_config):
        try:
            info = api.call("userinfo")
            if "usedquota" in info and "quota" in info:
                est.cuenta(info["usedquota"], info["quota"])
        except Exception:  # noqa
            pass                        # el espacio de la cuenta puede esperar
        opc["nube_ok"] = True
        publicar_estadisticas(api, est, opc, ruta_config, senal=True)
        # Al terminar hay que volver a subirlas aunque no haya más cambios: en la
        # nube ha quedado esta ejecución como «en marcha».
        est.hubo_cambios = True
        if opc["nube_ok"]:
            log.info("[SEÑAL] Sigue en marcha: %s.", "estadísticas y log enviados a pCloud, informe actualizado"
                     if opc.get("estadisticas_nube") else "informe actualizado")
        return opc["nube_ok"]

    def parar(self):
        self._parar.set()
        self._hilo.join(timeout=5)


# =========================================================================== #
#  Estadísticas de varios equipos en pCloud (estadisticas_nube)
# =========================================================================== #
CADA_SUBIDA_SIN_CAMBIOS = 6 * 3600     # señal de vida aunque no haya cambios
DIAS_LOG_NUBE = 7                      # días de log que se suben a la nube


_OCULTO = "(nombre oculto)"
# En las carpetas con los nombres encriptados, lo que se sube del log es SOLO esto:
# líneas fijas del programa, que nunca llevan nombres de ficheros...
_LOG_FIJAS = re.compile(
    r"$|=+$|\[.*\]  PASADA \d+ de|LOCAL: |NUBE:  pCloud:|\[[1-5]/5\] (LOCAL|NUBE|COMPARAR|PLAN|EJECUTAR)  |→ \d|"
    r"  \(se sube ENCRIPTADO|"
    r"· (Mismo nombre y tamaño|Distinto tamaño|Solo en local|Solo en la nube)[ (]|"
    r"NUBE +> (borrar|crear carpetas) \.|NUBE > (borrando|creando) \d|LOCAL → NUBE > (subir \.|subiendo \d)|"
    r"Nada: la nube ya es|Pasada terminada en |La carpeta local NO existe|Abortado|\[SEÑAL\] |\[ESTADÍSTICAS\] |"
    r"TOTAL +\[[█░]+\] |NUBE  > \d+ de \d+ SHA-1|"
    r"Ya hay otra ejecución en marcha|La ejecución anterior ")
# ... y estas otras con el nombre tapado. Lo demás se quita: ante la duda, no se sube.
_LOG_TAPAR = (
    (re.compile(r"(\[\d+/\d+\] (?:empieza|OK)  ).*(  \(\d[^()]*(?:\([^()]*\))?\)"
                r"(?:  \[encriptado\])?(?:  intento \d+/\d+)?(?:  · encriptado)?"
                r"(?:  · verificado: SHA-1 igual en local y en nube)?)$"), r"\1%s\2" % _OCULTO),
    (re.compile(r"(↑ subir   ).*(  \(\d[^()]*\))$"), r"\1%s\2" % _OCULTO),
    (re.compile(r"(- borrar  |\+ carpeta |borrada carpeta  |borrado          |creada carpeta   ).*$"), r"\1%s" % _OCULTO),
    # líneas de progreso: la barra y las cifras sí; el fichero (tras el ·), no
    (re.compile(r"((?:\[\d+/\d+\]|LOCAL|NUBE) +\[[█░]+\] [^·]*· ).*$"), r"\1%s" % _OCULTO),
    (re.compile(r"(\[\d+/\d+\] NUBE > verificando SHA-1 de ).*$"), r"\1%s" % _OCULTO),
    (re.compile(r"(\[\d+/\d+\] (?:ERROR|VERIFICACIÓN FALLIDA)).*$"), r"\1 %s" % _OCULTO),
    (re.compile(r"(\[[^\]]*\] (?:VERIFICADO|Error inesperado)).*$"), r"\1"),
)


class _SinNombres:
    """Quita del log los nombres de los ficheros de las carpetas que se suben con
    los nombres encriptados. Lee las líneas en orden, porque la cabecera de cada
    pasada («NUBE: ... nombres encriptados») dice a qué carpeta pertenecen."""

    def __init__(self):
        self.oculta = True             # hasta ver una cabecera, no se sabe: se tapa
        self.alguna = True             # ¿alguna carpeta de esta ejecución va así?

    def linea(self, linea):
        m = re.match(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \S+ +?)(?<=.{28})(.*)$", linea.rstrip("\r\n"))
        if not m:                      # continuación (p. ej. el detalle de un error)
            return None if self.oculta else linea
        cab, txt = m.group(1), m.group(2)
        if re.match(r"sync_pcloud \d", txt):
            self.oculta = self.alguna = False
        elif txt.startswith("NUBE:  pCloud:"):
            self.oculta = txt.endswith("nombres encriptados)")
            self.alguna = self.alguna or self.oculta
        elif re.match(r"\[.*\]  PASADA \d+ de", txt):
            self.oculta = True         # lo dirá la línea «NUBE:» que viene justo después
        elif txt.startswith(("[CUENTA] ", "RESUMEN DE ", "FIN")):
            self.oculta = False
        elif txt.startswith("[BAJADA] Test de bajada (") and self.alguna:
            return cab + re.sub(r"(\) del fichero [^:]*: ).*$", r"\1" + _OCULTO, txt) + "\n"
        elif txt.startswith("[BAJADA] ") and "falló" in txt and self.alguna:
            return cab + "[BAJADA] El test de bajada falló (detalle en el log local)\n"
        if not self.oculta or _LOG_FIJAS.match(txt):
            return linea
        for patron, nuevo in _LOG_TAPAR:
            if patron.match(txt):
                return cab + patron.sub(nuevo, txt) + "\n"
        return cab + "(línea oculta: carpeta con los nombres encriptados; está en el log local de ese equipo)\n"


def log_ultimos_dias(ruta, dias, sin_nombres=False):
    """Las líneas de los últimos 'dias' días de sync_pcloud.log (y sus copias
    rotadas .1, .2...), de la más antigua a la más reciente. Las líneas sin fecha
    (p. ej. las de un error) van con la última línea con fecha. sin_nombres: tapa
    los nombres de las carpetas que los llevan encriptados (para subirlo a la nube)."""
    limite = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - dias * 86400))
    rutas = [f"{ruta}.{i}" for i in range(20, 0, -1) if os.path.exists(f"{ruta}.{i}")] + [ruta]
    salida, dentro, filtro = [], False, _SinNombres()
    for r in rutas:
        try:
            with open(r, encoding="utf-8", errors="replace") as f:
                for linea in f:
                    m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) ", linea)
                    if m:
                        dentro = m.group(1) >= limite
                    linea = sin_secretos(linea)
                    if sin_nombres:
                        linea = filtro.linea(linea)
                    if dentro and linea is not None:
                        salida.append(linea)
        except OSError:
            continue
    return "".join(salida)


def enlaces_informe(opc):
    """Enlace al log de este equipo para el informe (file:///...)."""
    import pathlib
    ruta = opc.get("fichero_log") or ""
    try:
        return {"log_local": pathlib.Path(ruta).resolve().as_uri()} if ruta and os.path.exists(ruta) else {}
    except Exception:  # noqa
        return {}


def nombre_pc():
    return (os.environ.get("COMPUTERNAME") or socket.gethostname() or "equipo").strip()


def nombre_fichero_seguro(nombre):
    """Nombre de equipo apto para un nombre de fichero en Windows y pCloud."""
    n = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", nombre).strip(" .")
    return (n or "equipo")[:60]


def problema_carpeta_estadisticas(ruta, trabajos):
    """None si la carpeta de estadísticas de la nube es válida; si no, el motivo.
    No puede ser la raíz ni estar dentro de ninguna 'remota' (el espejo la vería
    como sobrante y la borraría) ni contener ninguna."""
    r = _norm_remota(ruta)
    if r == "/":
        return "no puede ser la raíz / de pCloud"
    for nombre, sec in trabajos:
        r2 = _norm_remota(sec.get("remota", ""))
        if r == r2 or r.startswith(r2 + "/"):
            return f"está dentro de la carpeta de [sync {nombre}] ({sec.get('remota', '').strip()}), que la borraría"
        if r2.startswith(r + "/"):
            return f"contiene la carpeta de [sync {nombre}] ({sec.get('remota', '').strip()})"
    return None


def carpeta_equipos(ruta_config):
    return os.path.join(os.path.dirname(os.path.abspath(ruta_config)), "estadisticas_equipos")


def copias_locales_equipos(ruta_config, codigo_propio=None):
    """Bases de los demás equipos ya bajadas (estadisticas_equipos\\<código>.db)."""
    d = carpeta_equipos(ruta_config)
    if not os.path.isdir(d):
        return []
    return sorted(os.path.join(d, f) for f in os.listdir(d)
                  if f.endswith(".db") and f[:-3] != codigo_propio and re.fullmatch(r"\d{8}-[0-9a-f]{6}", f[:-3]))


def estadisticas_en_nube(api, est, opc, ruta_config, senal=False):
    """Sube las estadísticas de este equipo (si cambiaron, cada 6 h, al cambiar de
    versión o siempre si es una señal de vida a media ejecución) y baja las de
    los demás que hayan cambiado. Devuelve las rutas locales de las de los demás.
    Nunca rompe nada: si algo falla, avisa y usa las copias que ya hubiera."""
    import gzip
    import shutil
    nivel = logging.DEBUG if senal else logging.INFO    # la señal ya pone su propia línea
    local = carpeta_equipos(ruta_config)
    try:
        os.makedirs(local, exist_ok=True)
        codigo = est.identidad(opc["equipo"], nombre_pc())
        mio = f"{codigo}_{nombre_fichero_seguro(opc['equipo'])}.db.gz"
        remota = "/" + opc["estadisticas_nube"].strip().strip("/")
        fid = api.call("createfolderifnotexists", path=remota)["metadata"]["folderid"]
        contenido = api.call("listfolder", folderid=fid)["metadata"].get("contents", [])
        ficheros = [c for c in contenido if not c.get("isfolder")]
        nube = {}                         # código -> lista de ficheros con ese código
        for c in ficheros:
            m = ESTAD.PATRON_NUBE.match(c["name"])
            if m:
                nube.setdefault(m.group(1), []).append(c)

        # --- subir las de este equipo (y su log de los últimos 7 días) -----
        est.poner_meta("nube_carpeta_id", fid)          # para el enlace «Ver log en pCloud»
        base_mio = f"{codigo}_{nombre_fichero_seguro(opc['equipo'])}"
        propios = nube.pop(codigo, [])
        logs = [c for c in ficheros if c["name"].startswith(codigo + "_") and c["name"].endswith(".log.txt")]
        renombrado = False
        actual = {}
        for ext, lista in ((".db.gz", propios), (".log.txt", logs)):
            mio_k = base_mio + ext
            act = next((c for c in lista if c["name"] == mio_k), None)
            if act is None and lista:
                # Se cambió el nombre del equipo: se renombra el fichero, no se crea otro.
                viejo = lista[0]
                api.call("renamefile", fileid=viejo["fileid"], toname=mio_k)
                log.info("[ESTADÍSTICAS] Nube: renombrado %s → %s", viejo["name"], mio_k)
                act = dict(viejo, name=mio_k)
                renombrado = True         # dentro va el nombre del equipo: hay que subirla de nuevo
            for sobra in (c for c in lista if act is None or c["fileid"] != act["fileid"]):
                api.call("deletefile", fileid=sobra["fileid"])     # duplicados de este mismo equipo
            actual[ext] = act
        mio = base_mio + ".db.gz"
        ultima = float(est.meta("nube_ultima_subida", 0) or 0)
        if senal or est.hubo_cambios or actual[".db.gz"] is None or renombrado or \
                est.meta("nube_version") != VERSION or \
                time.time() - ultima >= CADA_SUBIDA_SIN_CAMBIOS:
            tmp = os.path.join(local, mio + ".subiendo")
            try:
                est.exportar(tmp, VERSION)
                api.subir(fid, mio, tmp, time.time())
                if opc.get("fichero_log") and os.path.exists(opc["fichero_log"]):
                    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                        f.write(log_ultimos_dias(opc["fichero_log"], DIAS_LOG_NUBE, sin_nombres=True))
                    api.subir(fid, base_mio + ".log.txt", tmp, time.time())
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
            est.poner_meta("nube_ultima_subida", int(time.time()))
            est.poner_meta("nube_version", VERSION)
            log.log(nivel, "[ESTADÍSTICAS] Nube: subidas las de este equipo (%s), estadísticas y log de los últimos %d "
                     "días, a pCloud:%s", opc["equipo"], DIAS_LOG_NUBE, remota)

        # --- bajar las de los demás que hayan cambiado ---------------------
        ruta_indice = os.path.join(local, "indice.json")
        try:
            with open(ruta_indice, encoding="utf-8") as f:
                indice = json.load(f)
        except Exception:  # noqa
            indice = {}
        bajados = 0
        for cod, lista in nube.items():
            c = max(lista, key=lambda x: str(x.get("modified", "")))     # por si hubiera dos
            dest = os.path.join(local, cod + ".db")
            if indice.get(cod, {}).get("hash") == str(c.get("hash")) and os.path.exists(dest):
                continue
            tmp_gz, tmp_db = dest + ".gz.bajando", dest + ".bajando"
            try:
                api.descargar(c["fileid"], tmp_gz)
                with gzip.open(tmp_gz, "rb") as g, open(tmp_db, "wb") as f:
                    shutil.copyfileobj(g, f, 1 << 20)
                if not ESTAD.base_valida(tmp_db, cod):
                    raise ValueError("el fichero no es una base de estadísticas válida")
                os.replace(tmp_db, dest)
                indice[cod] = {"hash": str(c.get("hash")), "fichero": c["name"]}
                bajados += 1
            except Exception as e:  # noqa
                log.warning("[ESTADÍSTICAS] Nube: no se pudo bajar %s (%s); se usa la copia anterior si la hay.",
                            c["name"], e)
            finally:
                for x in (tmp_gz, tmp_db):
                    if os.path.exists(x):
                        os.remove(x)
        # Equipos que ya no están en la nube: fuera también de aquí.
        for cod in [k for k in indice if k not in nube]:
            indice.pop(cod, None)
        for ruta in copias_locales_equipos(ruta_config, codigo):
            if os.path.basename(ruta)[:-3] not in nube:
                os.remove(ruta)
        with open(ruta_indice + ".tmp", "w", encoding="utf-8") as f:
            json.dump(indice, f)
        os.replace(ruta_indice + ".tmp", ruta_indice)
        if bajados:
            log.log(nivel, "[ESTADÍSTICAS] Nube: bajadas las de %d equipo(s) que habían cambiado.", bajados)
    except Exception as e:  # noqa
        opc["nube_ok"] = False
        log.warning("[ESTADÍSTICAS] Nube: no se pudieron sincronizar las estadísticas con pCloud (%s). "
                    "El informe usa las copias que ya había.", e)
    return copias_locales_equipos(ruta_config, est.meta("codigo"))


def generar_informe(ruta_config, abrir=True, opc=None):
    """--informe: regenera estadisticas.html con lo guardado (no conecta ni sincroniza).
    Con estadisticas_nube usa las copias de los demás equipos que ya hay en local."""
    opc = opc or {}
    if ESTAD is None:
        log.error("No se encuentra sync_pcloud_estadisticas.py junto al programa.")
        return 2
    ruta_db, ruta_html = rutas_estadisticas(ruta_config)
    if not os.path.exists(ruta_db):
        log.info("Todavía no hay estadísticas: se crean en la primera sincronización. "
                 "Genero el informe vacío.")
    try:
        est = ESTAD.Estadisticas(ruta_db, mantenimiento=False)
    except Exception as e:  # noqa
        log.error("No se puede abrir %s: %s", ruta_db, e)
        return 2
    multi = bool(opc.get("estadisticas_nube"))
    otros = copias_locales_equipos(ruta_config, est.meta("codigo")) if multi else []
    ok = est.generar_html(ruta_html, VERSION, otros, multi, opc.get("equipo", ""), enlaces_informe(opc))
    est.cerrar()
    if not ok:
        return 2
    log.info("Informe actualizado: %s", ruta_html)
    if abrir and hasattr(os, "startfile"):
        try:
            os.startfile(ruta_html)        # se abre en el navegador predeterminado
        except OSError:
            pass
    return 0


# =========================================================================== #
#  main
# =========================================================================== #
def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    base = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="Espejo carpeta local -> pCloud (lo local manda)")
    ap.add_argument("--config", default=os.path.join(base, "config.ini"))
    ap.add_argument("--simular", action="store_true", help="no cambia nada, solo muestra el plan")
    ap.add_argument("--auto", action="store_true", help="modo desatendido: nunca pregunta nada")
    ap.add_argument("--comparar", choices=("tamano", "sha1"),
                    help="ignora 'comparar' del config.ini en esta ejecución")
    ap.add_argument("--informe", action="store_true",
                    help="solo regenera estadisticas.html con los datos guardados y lo abre")
    args = ap.parse_args()
    ruta_config = os.path.abspath(args.config)

    cfg = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=None)
    cfg.optionxform = str
    try:
        leido = cfg.read(ruta_config, encoding="utf-8-sig")
    except configparser.DuplicateSectionError as e:
        print(f"config.ini: la sección [{e.section}] está repetida (línea {e.lineno}). "
              f"Cada [sync NOMBRE] debe tener un nombre distinto.")
        return 2
    except configparser.Error as e:
        print(f"config.ini tiene un error de formato: {e}")
        return 2
    if not leido:
        print(f"No encuentro el fichero de configuración: {ruta_config}")
        return 2
    if not cfg.has_section("cuenta"):
        cfg.add_section("cuenta")

    o = cfg["opciones"] if cfg.has_section("opciones") else {}
    si = lambda v: str(v).strip().lower() in ("si", "sí", "yes", "true", "1")  # noqa
    try:
        opc = {
            "comparar": o.get("comparar", "tamano").strip().lower(),
            "max_borrados": int(o.get("max_borrados", "200")),
            "hilos": max(1, int(o.get("hilos_checksum", "8"))),
            "paralelas": max(1, int(o.get("subidas_paralelas", "1"))),
            "verificar": si(o.get("verificar_subidas", "si")),
            "intentos_verificacion": max(1, int(o.get("intentos_por_fichero", "3"))),
            "recientes_min": max(0.0, float(o.get("ignorar_recientes_min", "60"))),
            "pasadas": max(1, int(o.get("pasadas_maximas", "3"))),
            "estadisticas": si(o.get("estadisticas", "si")),
            "test_bajada": max(0, int(o.get("test_bajada_segundos", "15"))),
            "estadisticas_nube": o.get("estadisticas_nube", "").strip(),
            "equipo": o.get("equipo", "").strip() or nombre_pc(),
        }
    except ValueError as e:
        print(f"config.ini: valor numérico no válido ({e})")
        return 2
    simular = args.simular or si(o.get("simular", "no"))
    if args.comparar:
        opc["comparar"] = args.comparar
    if opc["comparar"] not in ("tamano", "sha1"):
        print("config.ini: comparar debe ser 'tamano' o 'sha1'")
        return 2

    # --- logging ---------------------------------------------------------
    log.setLevel(logging.INFO)
    h1 = logging.StreamHandler(sys.stdout)
    h1.setFormatter(_FormatoConsola())
    log.addHandler(h1)

    fichero_log = o.get("log", "sync_pcloud.log").strip()
    if fichero_log and not os.path.isabs(fichero_log):
        fichero_log = os.path.join(base, fichero_log)
    opc["fichero_log"] = fichero_log

    if args.informe:
        return generar_informe(ruta_config, abrir=not args.auto, opc=opc)
    try:
        log_max = max(0.0, float(o.get("log_max_mb", "10"))) * 1024 * 1024
        log_copias = max(0, int(o.get("log_copias", "3")))
    except ValueError as e:
        print(f"config.ini: log_max_mb / log_copias no válidos ({e})")
        return 2

    def abrir_log():
        h2 = logging.FileHandler(fichero_log, encoding="utf-8")
        h2.setFormatter(_FormatoLog("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S"))
        h2.addFilter(_FiltroLog())
        log.addHandler(h2)

    # --- bloqueo de instancia única --------------------------------------
    bloqueo = Bloqueo(os.path.splitext(ruta_config)[0] + ".lock")
    if not bloqueo.adquirir():
        if fichero_log:
            abrir_log()      # solo añade su línea; no rota (el fichero lo usa la otra)
        otro = bloqueo.leer()
        if bloqueo.cortada:
            log.info("La ejecución anterior (pid %s, desde %s) se cortó sin terminar. Su bloqueo "
                     "sigue vigente hasta %s; hasta entonces no se ejecuta. No se hace nada.",
                     otro.get("pid", "?"), otro.get("inicio", "?"), otro.get("bloqueado_hasta", "?"))
        else:
            log.info("Ya hay otra ejecución en marcha (pid %s en %s, desde %s, bloqueo renovado hasta %s). "
                     "No se hace nada.", otro.get("pid", "?"), otro.get("equipo", "?"),
                     otro.get("inicio", "?"), otro.get("bloqueado_hasta", "?"))
        return 4

    if fichero_log:
        # Solo quien tiene el bloqueo rota el log, y antes de abrirlo: así
        # nunca se renombra un fichero que otra ejecución tenga abierto.
        limpiar_secretos_log(fichero_log)
        rotado = rotar_log(fichero_log, log_max, log_copias)
        abrir_log()
        if rotado:
            log.info("(%s superaba %s: se ha guardado como %s.1 y se empieza uno nuevo)",
                     os.path.basename(fichero_log), legible(log_max), os.path.basename(fichero_log))

    try:
        return _ejecutar(args, cfg, ruta_config, base, opc, simular, o)
    finally:
        bloqueo.liberar()


def _ejecutar(args, cfg, ruta_config, base, opc, simular, o):
    trabajos = [(s.split(" ", 1)[1].strip() if " " in s else s, cfg[s])
                for s in cfg.sections() if s.lower().startswith("sync")]
    if not trabajos:
        log.error("config.ini: no hay ninguna carpeta que sincronizar. Añade al final de config.ini "
                  "una sección por cada carpeta (sin ; delante), por ejemplo:\n"
                  "    [sync Documentos]\n"
                  "    local = D:\\Documentos\n"
                  "    remota = /Backup/Documentos\n"
                  "No se ha tocado nada.")
        return 2
    if not validar_trabajos(trabajos):
        return 2
    if opc["estadisticas_nube"]:
        motivo = problema_carpeta_estadisticas(opc["estadisticas_nube"], trabajos)
        if motivo:
            log.warning("estadisticas_nube = %s: %s. Las estadísticas se quedan solo en este equipo.",
                        opc["estadisticas_nube"], motivo)
            opc["estadisticas_nube"] = ""

    cache_path = os.path.join(base, "cache_sha1.json")
    cache = {"local": {}, "remoto": {}}
    if os.path.exists(cache_path):
        try:
            with open(cache_path, encoding="utf-8") as f:
                cache.update(json.load(f))
        except Exception:  # noqa
            log.warning("Caché de SHA-1 dañada; se regenera.")

    def guardar_cache():
        # Se llama al final y cada minuto durante la comparación SHA-1, para
        # no perder lo calculado si la ejecución se corta. (La caché solo
        # describe ficheros, así que también se guarda al simular.)
        try:
            tmp = cache_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cache, f)
            os.replace(tmp, cache_path)
        except Exception as e:  # noqa
            log.warning("No se pudo guardar la caché: %s", e)
    opc["guardar_cache"] = guardar_cache

    log.info("sync_pcloud %s - %s%s", VERSION, time.strftime("%Y-%m-%d %H:%M:%S"),
             "   (SIMULACIÓN)" if simular else "")
    interactivo = not args.auto and sys.stdin is not None and sys.stdin.isatty()
    try:
        api = conectar(cfg, ruta_config, interactivo)
    except Salida as e:
        log.error(str(e))
        return e.codigo
    except (KeyboardInterrupt, EOFError):
        log.error("Inicio de sesión cancelado.")
        return 5

    est = None
    if opc["estadisticas"] and not simular:
        est = abrir_estadisticas(ruta_config)
    senal = SenalDeVida(api, est, opc, ruta_config) if est else None
    ejecuciones = []

    peor = 0
    max_pasadas = 1 if simular else opc["pasadas"]
    resumen = []
    cifrador = motivo_sin_clave = None
    try:
        for nombre, sec in trabajos:
            local, remota = sec.get("local", "").strip(), sec.get("remota", "").strip()
            rc, acciones, pend, t_job = 0, 0, [], time.time()
            si_ = lambda v: str(v).strip().lower() in ("si", "sí", "yes", "true", "1")  # noqa
            # Lo general de [opciones] más lo propio de esta carpeta.
            excluido = Exclusiones(o.get("excluir", "") + ";" + sec.get("excluir", ""))
            encriptar = si_(sec.get("encriptado", "no"))
            nombres = si_(sec.get("encriptar_nombres", "no"))
            enc = None
            if nombres and not encriptar:
                log.warning("[%s] encriptar_nombres = si, pero encriptado no está en si: se ignora.", nombre)
            if encriptar:
                if cifrador is None and motivo_sin_clave is None:
                    if ENC is None:
                        motivo_sin_clave = "falta sync_pcloud_encriptado.py junto al programa"
                    else:
                        cifrador, motivo_sin_clave = ENC.cifrador_de_config(cfg)
                if cifrador is None:
                    log.info("")
                    log.error("[%s] Esta carpeta está marcada para subirse ENCRIPTADA, pero %s. "
                              "NO se sincroniza (nunca se sube sin encriptar lo que debe ir encriptado).",
                              nombre, motivo_sin_clave)
                    peor = max(peor, 2)
                    resumen.append((nombre, remota, "ERROR: sin clave de encriptado, no se tocó nada",
                                    time.time() - t_job))
                    if est:
                        ej = est.ejecucion(nombre, remota, opc["paralelas"])
                        ej.motivo = f"está marcada para encriptar, pero {motivo_sin_clave}"
                        ej.fin("ERROR")
                    continue
                enc = {"cif": cifrador, "nombres": nombres}
            ej = est.ejecucion(nombre, remota, opc["paralelas"]) if est else None
            if ej:
                ej.oculto = bool(enc and nombres)   # sus nombres no se suben a las estadísticas de la nube
                ejecuciones.append(ej)
            for pasada in range(1, max_pasadas + 1):
                log.info("")
                log.info("=" * 74)
                log.info("[%s]  PASADA %d de %d  ·  %s", nombre, pasada, max_pasadas,
                         "sincronizar" if pasada == 1 else "comprobación: ¿nube = local?")
                log.info("LOCAL: %s", local)
                log.info("NUBE:  pCloud:%s%s", remota,
                         ("  (ENCRIPTADO" + (", nombres encriptados)" if nombres else ", nombres visibles + .cry)"))
                         if enc else "")
                log.info("=" * 74)
                if ej:
                    ej.pasada = pasada
                try:
                    rc, acciones, pend = sincronizar(api, nombre, local, remota, opc, excluido,
                                                     cache, simular, ej, enc)
                except Exception as e:  # noqa
                    log.exception("[%s] Error inesperado: %s", nombre, e)
                    rc, acciones, pend = 2, -1, []
                    if ej:
                        # El motivo se sube a la nube: sin rutas si los nombres van encriptados.
                        ej.motivo = (f"error inesperado ({e.__class__.__name__}); el detalle, en su log local"
                                     if enc and nombres else f"error inesperado: {sin_secretos(e)}")
                if rc in (2, 3) or simular:
                    break
                if acciones == 0:
                    if pasada > 1 and not pend:
                        log.info("[%s] VERIFICADO: nube y local son idénticos.", nombre)
                    elif pend:
                        log.info("[%s] VERIFICADO, salvo %d fichero(s) pendiente(s) (en uso o recién "
                                 "modificados) que se revisarán en la próxima ejecución.", nombre, len(pend))
                    break
                if pasada == max_pasadas:
                    log.warning("[%s] Tras %d pasadas aún hubo cambios; se revisará en la próxima ejecución.",
                                nombre, max_pasadas)
            peor = max(peor, rc)
            if rc == 2:
                estado = "ERROR (configuración o conexión)"
            elif rc == 3:
                estado = "ABORTADO por seguridad, no se tocó nada"
            elif rc == 1:
                estado = "terminado CON ERRORES en algún fichero"
            elif simular:
                estado = f"simulación: {acciones} cambio(s) previsto(s)" if acciones else "simulación: ya está igual"
            elif acciones:
                estado = "quedan cambios: se revisará en la próxima ejecución"
            elif pend:
                estado = f"OK, salvo {len(pend)} pendiente(s) en uso o recientes (próxima ejecución)"
            else:
                estado = "OK: nube = local"
            resumen.append((nombre, remota, estado, time.time() - t_job))
            if ej:
                ej.fin({2: "ERROR", 3: "ABORTADO", 1: "ERRORES"}.get(
                    rc, "OK_PENDIENTES" if (pend or acciones) else "OK"), pendientes=len(pend))
    finally:
        if senal:
            senal.parar()
        guardar_cache()

    if len(resumen) > 1:
        ancho = max(len(n) for n, _, _, _ in resumen)
        anchor = max(len(r) for _, r, _, _ in resumen)
        log.info("")
        log.info("=" * 74)
        log.info("RESUMEN DE %d CARPETAS", len(resumen))
        log.info("=" * 74)
        for nombre, remota, estado, dur in resumen:
            log.info("%-*s  →  pCloud:%-*s   %-8s  %s", ancho, nombre, anchor, remota, duracion(dur), estado)

    if est:
        cerrar_estadisticas(api, est, ejecuciones, opc, ruta_config)

    log.info("")
    log.info({0: "FIN: todo correcto.", 1: "FIN con errores (revisa el log).",
              2: "FIN: error de configuración o conexión.",
              3: "FIN: abortado por seguridad."}.get(peor, f"FIN (código {peor})"))
    return peor


if __name__ == "__main__":
    sys.exit(main())
