#!/usr/bin/env python3
"""
sync_pcloud_encriptado.py - Encriptado de sync_pcloud (compatible con rclone crypt)

Dos usos:
  1) Herramienta con menú (la lanza sync_pcloud_encriptado.bat):
       - definir la clave de encriptado (se guarda en config.ini, [cuenta]
         clave_encriptado, cifrada con DPAPI de Windows: solo la lee tu
         usuario en este PC);
       - descifrar ficheros o carpetas enteras (con sus subcarpetas);
       - activar, desactivar o cambiar el encriptado de una carpeta
         sincronizada con la nube;
       - cambiar la clave.
  2) Módulo que usa sync_pcloud.py para encriptar mientras sube.

FORMATO: el mismo que "rclone crypt" (https://rclone.org/crypt/), así que lo
subido también se puede descifrar con rclone:
  - contenido: cabecera "RCLONE\\0\\0" + nonce de 24 bytes, y bloques de 64 KiB
    cifrados con NaCl secretbox (XSalsa20 + Poly1305, 16 bytes de firma por
    bloque);
  - clave: scrypt(N=16384, r=8, p=1) de tu contraseña con la sal por defecto
    de rclone (sin "password2");
  - nombres visibles (encriptar_nombres = no): se añade ".cry" al nombre
    (en rclone: filename_encryption = off, suffix = .cry);
  - nombres encriptados (encriptar_nombres = si): como rclone por defecto
    (filename_encryption = standard, directory_name_encryption = true):
    AES-EME + base32 en minúsculas.

Si pierdes la clave, NADIE puede recuperar los ficheros encriptados.
"""

import base64
import hashlib
import os
import sys

# --------------------------------------------------------------------------- #
#  Constantes del formato rclone crypt (backend/crypt/cipher.go)
# --------------------------------------------------------------------------- #
MAGIA = b"RCLONE\x00\x00"
NONCE = 24
CABECERA = len(MAGIA) + NONCE            # 32
FIRMA = 16                               # secretbox.Overhead
BLOQUE = 64 * 1024
SAL_RCLONE = bytes([0xA8, 0x0D, 0xF4, 0x3A, 0x8F, 0xBD, 0x03, 0x08,
                    0xA7, 0xCA, 0xB8, 0x3E, 0x58, 0x1F, 0x86, 0xB1])
SUFIJO = ".cry"
MAX_SEGMENTO = 255                        # nombre máximo que aceptamos en la nube

_DOS192 = 1 << 192


def tamano_encriptado(n):
    """Tamaño exacto en la nube de un fichero de n bytes."""
    bloques, resto = divmod(n, BLOQUE)
    return CABECERA + bloques * (FIRMA + BLOQUE) + ((FIRMA + resto) if resto else 0)


def tamano_desencriptado(n):
    """Inverso de tamano_encriptado; None si n no es un tamaño válido."""
    n -= CABECERA
    if n < 0:
        return None
    bloques, resto = divmod(n, FIRMA + BLOQUE)
    if resto:
        resto -= FIRMA
        if resto <= 0:
            return None
    return bloques * BLOQUE + resto


def libreria_disponible():
    """None si se puede encriptar; si no, el motivo."""
    try:
        import nacl.secret  # noqa: F401
    except ImportError:
        return "falta la librería PyNaCl (pip install pynacl)"
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher  # noqa: F401
    except ImportError:
        return "falta la librería cryptography (pip install cryptography)"
    return None


# --------------------------------------------------------------------------- #
#  EME (ECB-Mix-ECB) con AES, como github.com/rfjakob/eme (lo usa rclone)
# --------------------------------------------------------------------------- #
def _por_dos(b):
    out = bytearray(16)
    out[0] = (2 * b[0]) & 0xFF
    if b[15] >> 7:
        out[0] ^= 135
    for j in range(1, 16):
        out[j] = ((2 * b[j]) & 0xFF) + (b[j - 1] >> 7)
    return bytes(out)


def _xor(a, b):
    return bytes(x ^ y for x, y in zip(a, b))


def _eme(aes_enc, aes_dec, tweak, datos, cifrar):
    m = len(datos) // 16
    if len(datos) % 16 or not 1 <= m <= 128:
        raise ValueError("EME: longitud no válida")
    f = aes_enc if cifrar else aes_dec
    L, tabla = aes_enc(bytes(16)), []
    for _ in range(m):
        L = _por_dos(L)
        tabla.append(L)
    C = [f(_xor(datos[j * 16:(j + 1) * 16], tabla[j])) for j in range(m)]
    MP = _xor(C[0], tweak)
    for j in range(1, m):
        MP = _xor(MP, C[j])
    MC = f(MP)
    M = _xor(MP, MC)
    for j in range(1, m):
        M = _por_dos(M)
        C[j] = _xor(C[j], M)
    CCC1 = _xor(MC, tweak)
    for j in range(1, m):
        CCC1 = _xor(CCC1, C[j])
    C[0] = CCC1
    return b"".join(_xor(f(C[j]), tabla[j]) for j in range(m))


def _b32(b):
    return base64.b32hexencode(b).decode("ascii").rstrip("=").lower()


def _de_b32(s):
    if s.endswith("=") or s != s.lower():
        raise ValueError("base32 no válido")
    return base64.b32hexdecode(s.upper() + "=" * ((8 - len(s) % 8) % 8))


# --------------------------------------------------------------------------- #
#  Cifrador
# --------------------------------------------------------------------------- #
class ClaveIncorrecta(Exception):
    """La firma de un bloque no cuadra: clave equivocada o fichero dañado."""


class Cifrador:
    def __init__(self, clave):
        if not clave:
            raise ValueError("la clave no puede estar vacía")
        import nacl.secret
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        k = hashlib.scrypt(clave.encode("utf-8"), salt=SAL_RCLONE, n=16384, r=8, p=1,
                           maxmem=64 * 1024 * 1024, dklen=80)
        self._caja = nacl.secret.SecretBox(k[:32])
        aes = Cipher(algorithms.AES(k[32:64]), modes.ECB())
        self._aes_enc = lambda b: aes.encryptor().update(b)
        self._aes_dec = lambda b: aes.decryptor().update(b)
        self._tweak = k[64:80]

    # ---- contenido -----------------------------------------------------
    def bloque(self, datos, nonce_int):
        n = (nonce_int % _DOS192).to_bytes(NONCE, "little")
        return self._caja.encrypt(datos, n).ciphertext       # firma (16) + datos

    def abrir_bloque(self, datos, nonce_int):
        import nacl.exceptions
        n = (nonce_int % _DOS192).to_bytes(NONCE, "little")
        try:
            return self._caja.decrypt(datos, n)
        except nacl.exceptions.CryptoError:
            raise ClaveIncorrecta() from None

    def lector(self, f, tam, nonce=None):
        """Objeto con read() que entrega el fichero ya encriptado (para subirlo)."""
        return LectorEncriptado(self, f, tam, nonce)

    def sha1_encriptado(self, ruta, nonce, progreso=None):
        """SHA-1 de lo que daría encriptar el fichero local con ese nonce
        (para compararlo con el SHA-1 que calcula pCloud sin bajar nada)."""
        h = hashlib.sha1()
        with open(ruta, "rb") as f:
            lec = LectorEncriptado(self, f, os.fstat(f.fileno()).st_size, nonce)
            while True:
                b = lec.read(4 * 1024 * 1024)
                if not b:
                    break
                h.update(b)
                if progreso:
                    progreso(len(b))
        return h.hexdigest()

    def desencriptar(self, entrada, salida):
        """Descifra el flujo 'entrada' en 'salida'. Lanza ClaveIncorrecta o ValueError."""
        cab = entrada.read(CABECERA)
        if len(cab) < CABECERA or cab[:len(MAGIA)] != MAGIA:
            raise ValueError("no es un fichero encriptado (falta la cabecera RCLONE)")
        nonce = int.from_bytes(cab[len(MAGIA):], "little")
        i = 0
        while True:
            b = entrada.read(FIRMA + BLOQUE)
            if not b:
                break
            if len(b) <= FIRMA:
                raise ValueError("fichero encriptado cortado o dañado")
            salida.write(self.abrir_bloque(b, nonce + i))
            i += 1

    # ---- nombres -------------------------------------------------------
    def _segmento(self, s):
        if not s:
            return ""
        b = s.encode("utf-8")
        pad = 16 - len(b) % 16
        return _b32(_eme(self._aes_enc, self._aes_dec, self._tweak, b + bytes([pad]) * pad, True))

    def _de_segmento(self, s):
        if not s:
            return ""
        raw = _de_b32(s)
        if not raw or len(raw) % 16 or len(raw) > 2048:
            raise ValueError("no es un nombre encriptado")
        p = _eme(self._aes_enc, self._aes_dec, self._tweak, raw, False)
        pad = p[-1]
        if not 1 <= pad <= 16 or p[-pad:] != bytes([pad]) * pad:
            raise ValueError("no es un nombre encriptado")
        return p[:-pad].decode("utf-8")

    def nombre(self, rel, es_dir, nombres):
        """Ruta relativa local -> ruta en la nube ("a/b/doc.pdf")."""
        if not nombres:
            return rel if es_dir else rel + SUFIJO
        return "/".join(self._segmento(s) for s in rel.split("/"))

    def nombre_original(self, rel, es_dir, nombres):
        """Ruta en la nube -> ruta original, o None si no está encriptada."""
        if not nombres:
            if es_dir:
                return rel
            return rel[:-len(SUFIJO)] if rel.endswith(SUFIJO) and len(rel) > len(SUFIJO) else None
        try:
            return "/".join(self._de_segmento(s) for s in rel.split("/"))
        except (ValueError, UnicodeDecodeError):
            return None


class LectorEncriptado:
    """Lee un fichero y entrega su versión encriptada (formato rclone).
    Nunca lee más de 'tam' bytes del original (por si crece mientras se sube),
    calcula el SHA-1 de lo entregado y expone la longitud total para la subida."""

    def __init__(self, cif, f, tam, nonce=None, progreso=None):
        self.cif, self.f, self.tam = cif, f, tam
        self.nonce = nonce if nonce is not None else os.urandom(NONCE)
        self._n0 = int.from_bytes(self.nonce, "little")
        self._buf = MAGIA + self.nonce
        self._i = 0
        self._leido = 0
        self.total = tamano_encriptado(tam)
        self.n = 0
        self.h = hashlib.sha1()
        self.progreso = progreso

    def __len__(self):
        return self.total

    def read(self, size=-1):
        if size is None or size < 0:
            size = self.total
        while len(self._buf) < size and self._leido < self.tam:
            datos = self.f.read(min(BLOQUE, self.tam - self._leido))
            if not datos:
                break                     # el fichero ha encogido: se nota en el tamaño
            self._leido += len(datos)
            self._buf += self.cif.bloque(datos, self._n0 + self._i)
            self._i += 1
        b, self._buf = self._buf[:size], self._buf[size:]
        self.h.update(b)
        self.n += len(b)
        if self.progreso and b:
            self.progreso(self.n, self.total)
        return b

    def __iter__(self):
        while True:
            b = self.read(1 << 20)
            if not b:
                return
            yield b


# --------------------------------------------------------------------------- #
#  La clave en config.ini ([cuenta] clave_encriptado, cifrada con DPAPI)
# --------------------------------------------------------------------------- #
_ENTROPIA = b"sync_pcloud/encriptado"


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
    if not fn(ctypes.byref(entrada), None, ctypes.byref(entropia), None, None, 0x1, ctypes.byref(salida)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(salida.pbData, salida.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(salida.pbData, ctypes.c_void_p))


def proteger_clave(clave):
    raw = clave.encode("utf-8")
    if os.name == "nt":
        return "dpapi:" + base64.b64encode(_dpapi(raw, True)).decode("ascii")
    return "plano:" + base64.b64encode(raw).decode("ascii")     # solo fuera de Windows (pruebas)


def leer_clave(valor):
    """Valor de config.ini -> clave. None si no hay; ValueError si no se puede leer
    (p. ej. config.ini copiado de otro PC u otro usuario de Windows)."""
    valor = (valor or "").strip()
    if not valor:
        return None
    tipo, _, b64 = valor.partition(":")
    try:
        raw = base64.b64decode(b64)
        if tipo == "dpapi":
            if os.name != "nt":
                raise ValueError("solo se puede leer en Windows")
            raw = _dpapi(raw, False)
        elif tipo != "plano":
            raise ValueError("formato desconocido")
        return raw.decode("utf-8")
    except ValueError:
        raise
    except Exception as e:  # noqa  (WinError de DPAPI, base64...)
        raise ValueError(f"no se puede descifrar ({e})") from None


def si(v):
    return str(v).strip().lower() in ("si", "sí", "yes", "true", "1")


def guardar_en_ini(ruta, seccion, clave, valor):
    """Cambia o añade 'clave = valor' en [seccion], sin tocar comentarios ni el resto."""
    with open(ruta, encoding="utf-8-sig") as f:
        lineas = f.read().splitlines()
    dentro, fin_sec, hecho = False, None, False
    for i, l in enumerate(lineas):
        s = l.strip()
        if s.startswith("[") and s.endswith("]"):
            if dentro and fin_sec is None:
                fin_sec = i
            dentro = s[1:-1].strip().lower() == seccion.lower()
            continue
        if dentro and not s.startswith((";", "#")) and "=" in s \
                and s.split("=", 1)[0].strip().lower() == clave.lower():
            lineas[i] = f"{clave} = {valor}"
            hecho = True
            break
    if not hecho:
        if dentro and fin_sec is None:
            fin_sec = len(lineas)               # la sección es la última del fichero
        if fin_sec is None:
            lineas += ["", f"[{seccion}]", f"{clave} = {valor}"]
        else:
            # Al final de la sección, antes de las líneas en blanco o comentarios que la cierran
            j = fin_sec
            while j > 0 and (not lineas[j - 1].strip() or lineas[j - 1].strip().startswith((";", "#"))):
                j -= 1
            lineas.insert(j, f"{clave} = {valor}")
    tmp = ruta + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\r\n" if os.name == "nt" else "\n") as f:
        f.write("\n".join(lineas) + "\n")
    os.replace(tmp, ruta)


def cifrador_de_config(cfg):
    """(Cifrador, None) o (None, motivo) para usar desde sync_pcloud.py."""
    falta = libreria_disponible()
    if falta:
        return None, falta
    valor = cfg["cuenta"].get("clave_encriptado", "") if cfg.has_section("cuenta") else ""
    try:
        clave = leer_clave(valor)
    except ValueError as e:
        return None, (f"la clave guardada en config.ini no se puede leer en este PC o con este "
                      f"usuario de Windows ({e}). Ábrela de nuevo con sync_pcloud_encriptado.bat")
    if not clave:
        return None, "no hay clave de encriptado. Defínela con sync_pcloud_encriptado.bat"
    return Cifrador(clave), None


# =========================================================================== #
#  HERRAMIENTA (sync_pcloud_encriptado.bat)
# =========================================================================== #
LINEA = "  " + "═" * 68


def _pedir(texto):
    try:
        return input(texto).strip()
    except EOFError:
        return ""


def _confirmar_si(texto):
    """Pide escribir SI (en mayúsculas o no) para algo que no tiene vuelta atrás."""
    return _pedir(texto + "\n  Escribe SI para continuar (otra cosa = cancelar): ").lower() in ("si", "sí")


def _leer_cfg(ruta):
    import configparser
    cfg = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=None)
    cfg.optionxform = str
    cfg.read(ruta, encoding="utf-8-sig")
    if not cfg.has_section("cuenta"):
        cfg.add_section("cuenta")
    return cfg


def _carpetas(cfg):
    """[(seccion, nombre, local, remota, encriptado, nombres)] de las [sync ...] activas."""
    out = []
    for sec in cfg.sections():
        if sec.lower().startswith("sync"):
            c = cfg[sec]
            out.append((sec, sec.split(" ", 1)[1].strip() if " " in sec else sec,
                        c.get("local", "").strip(), c.get("remota", "").strip(),
                        si(c.get("encriptado", "no")), si(c.get("encriptar_nombres", "no"))))
    return out


def _estado(enc, nombres):
    if not enc:
        return "sin encriptar"
    return "encriptado, nombres encriptados" if nombres else f"encriptado, nombres visibles + {SUFIJO}"


def _pedir_clave_nueva():
    """Pide la clave dos veces. Devuelve la clave o None si se cancela."""
    import getpass
    print("""
  La clave encripta todo lo que subas encriptado. APÚNTALA en un sitio seguro
  (un gestor de contraseñas, un papel guardado...): en config.ini se guarda
  cifrada para este PC y este usuario de Windows, y si este PC se estropea,
  solo te salvará haberla apuntado. Si se pierde, NADIE puede recuperar los
  ficheros encriptados, ni tú, ni pCloud, ni nadie.
  Usa al menos 12 caracteres. (No se ve al escribir.)""")
    for _ in range(3):
        c1 = getpass.getpass("\n  Clave: ")
        if not c1:
            return None
        if len(c1) < 8:
            print("  Demasiado corta: al menos 8 caracteres (mejor 12 o más).")
            continue
        if getpass.getpass("  Repítela: ") != c1:
            print("  No coinciden. Otra vez.")
            continue
        if _confirmar_si("\n  ¿La has apuntado en un sitio seguro?"):
            return c1
        print("  Apúntala primero y vuelve a escribirla.")
    return None


def _cifrador_o_clave(ruta_config, cfg):
    """Al abrir: lee la clave; si no hay o no se puede leer, la pide y la guarda.
    Devuelve (Cifrador, primera_vez) o (None, False) si no se define."""
    valor = cfg["cuenta"].get("clave_encriptado", "")
    try:
        clave = leer_clave(valor)
    except ValueError:
        print(f"\n{LINEA}\n  La clave guardada en config.ini no se puede leer con este PC o este usuario\n"
              "  de Windows (por ejemplo, porque config.ini viene de otro PC).\n"
              "  Escribe la MISMA clave que usaste para encriptar; si pones otra, lo ya\n"
              f"  subido no se podrá descifrar con ella.\n{LINEA}")
        clave = _pedir_clave_nueva()
        if not clave:
            return None, False
        guardar_en_ini(ruta_config, "cuenta", "clave_encriptado", proteger_clave(clave))
        print("  Clave guardada en config.ini (cifrada para este PC y este usuario).")
        return Cifrador(clave), False
    if clave:
        return Cifrador(clave), False
    print(f"\n{LINEA}\n  Todavía no hay clave de encriptado. Sin clave no se puede encriptar ni\n"
          f"  descifrar nada.\n{LINEA}")
    if _pedir("  ¿La defines ahora? (S/n): ").lower() in ("n", "no"):
        return None, False
    clave = _pedir_clave_nueva()
    if not clave:
        return None, False
    guardar_en_ini(ruta_config, "cuenta", "clave_encriptado", proteger_clave(clave))
    print("  Clave guardada en config.ini (cifrada para este PC y este usuario).")
    return Cifrador(clave), True


# ---------------------------------------------------------------- ventanas
def _ventana(tipo, titulo):
    """Diálogo de Windows. tipo: 'ficheros' (lista) o 'carpeta' (ruta). None = cancelado."""
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        if tipo == "ficheros":
            r = list(filedialog.askopenfilenames(title=titulo, parent=root))
        else:
            r = filedialog.askdirectory(title=titulo, parent=root, mustexist=True) or None
        root.destroy()
        return r or None
    except Exception:  # noqa  (sin entorno gráfico: por consola)
        r = _pedir(f"  {titulo}\n  Escribe la ruta (Intro = cancelar): ").strip('"')
        if not r:
            return None
        return [r] if tipo == "ficheros" else r


# ---------------------------------------------------------------- descifrar
class _Cuenta:
    def __init__(self):
        self.descifrados = self.copiados = self.existian = 0
        self.fallos = []


def _nombre_salida(cif, nombre, es_dir):
    if not es_dir and nombre.endswith(SUFIJO) and len(nombre) > len(SUFIJO):
        return nombre[:-len(SUFIJO)]
    o = cif.nombre_original(nombre, es_dir, True)
    return o if o and "/" not in o else nombre


def _descifrar_fichero(cif, origen, destino, cuenta):
    """origen: fichero; destino: ruta completa de salida (sin el .cry)."""
    import shutil
    if os.path.exists(destino):
        print(f"    ya existe, no se toca: {destino}")
        cuenta.existian += 1
        return
    os.makedirs(os.path.dirname(destino) or ".", exist_ok=True)
    try:
        with open(origen, "rb") as f:
            encriptado = f.read(len(MAGIA)) == MAGIA
    except OSError as e:
        cuenta.fallos.append((origen, f"no se puede leer ({e.strerror or e})"))
        return
    if not encriptado:
        shutil.copy2(origen, destino)
        cuenta.copiados += 1
        print(f"    copiado tal cual (no estaba encriptado): {destino}")
        return
    tmp = destino + ".descifrando"
    try:
        with open(origen, "rb") as f, open(tmp, "wb") as g:
            cif.desencriptar(f, g)
        os.replace(tmp, destino)
        st = os.stat(origen)
        os.utime(destino, (st.st_atime, st.st_mtime))
        cuenta.descifrados += 1
        print(f"    descifrado: {destino}")
    except ClaveIncorrecta:
        cuenta.fallos.append((origen, "clave incorrecta o fichero dañado"))
    except (ValueError, OSError) as e:
        cuenta.fallos.append((origen, str(e)))
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _descifrar_carpeta(cif, origen, destino, cuenta):
    """Todo el árbol de 'origen' dentro de 'destino', con sus subcarpetas."""
    for dp, dn, fn in os.walk(origen):
        rel = os.path.relpath(dp, origen)
        partes = [] if rel == "." else rel.split(os.sep)
        sal = os.path.join(destino, *[_nombre_salida(cif, p, True) for p in partes])
        os.makedirs(sal, exist_ok=True)
        for f in sorted(fn):
            _descifrar_fichero(cif, os.path.join(dp, f), os.path.join(sal, _nombre_salida(cif, f, False)), cuenta)


def _resumen(cuenta):
    print(f"\n  RESULTADO: {cuenta.descifrados} descifrado(s), {cuenta.copiados} copiado(s) tal cual "
          f"(no estaban encriptados), {cuenta.existian} que ya existían (no se tocan), "
          f"{len(cuenta.fallos)} con error.")
    for ruta, motivo in cuenta.fallos[:50]:
        print(f"    ERROR  {ruta}: {motivo}")
    if len(cuenta.fallos) > 50:
        print(f"    ... y {len(cuenta.fallos) - 50} más")


def _dentro(hijo, padre):
    hijo, padre = os.path.normcase(os.path.abspath(hijo)), os.path.normcase(os.path.abspath(padre))
    return hijo == padre or hijo.startswith(padre.rstrip("\\/") + os.sep)


def menu_descifrar_ficheros(cif, rutas=None):
    rutas = rutas or _ventana("ficheros", "Elige el fichero o los ficheros encriptados")
    if not rutas:
        print("  Cancelado.")
        return
    destino = _ventana("carpeta", "Elige la carpeta donde dejar los ficheros descifrados")
    if not destino:
        print("  Cancelado.")
        return
    cuenta = _Cuenta()
    print(f"\n  Descifrando {len(rutas)} fichero(s) en {destino}")
    for r in rutas:
        _descifrar_fichero(cif, r, os.path.join(destino, _nombre_salida(cif, os.path.basename(r), False)), cuenta)
    _resumen(cuenta)


def menu_descifrar_carpeta(cif, origen=None):
    origen = origen or _ventana("carpeta", "Elige la carpeta con los ficheros encriptados (con sus subcarpetas)")
    if not origen:
        print("  Cancelado.")
        return
    destino = _ventana("carpeta", "Elige la carpeta donde dejarlos descifrados")
    if not destino:
        print("  Cancelado.")
        return
    if _dentro(destino, origen):
        print("  El destino no puede estar dentro de la carpeta de origen. Elige otro.")
        return
    destino = os.path.join(destino, _nombre_salida(cif, os.path.basename(os.path.normpath(origen)), True))
    cuenta = _Cuenta()
    print(f"\n  Descifrando {origen}\n  en         {destino}")
    _descifrar_carpeta(cif, origen, destino, cuenta)
    _resumen(cuenta)


# ---------------------------------------------------------------- nube
def _sync_pcloud():
    """El programa principal (para la sesión, el bloqueo y la API de pCloud)."""
    import logging
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import sync_pcloud as SP
    if not SP.log.handlers:
        h = logging.StreamHandler(sys.stdout)
        h.setFormatter(logging.Formatter("  %(message)s"))
        SP.log.addHandler(h)
        SP.log.setLevel(logging.INFO)
    return SP


def _vaciar_en_nube(api, remota):
    """Borra todo el contenido de la carpeta 'remota' de pCloud (la deja vacía)."""
    remota = "/" + remota.strip().strip("/")
    if remota == "/":
        raise ValueError("la carpeta de la nube no puede ser la raíz /")
    try:
        fid = api.call("listfolder", path=remota, nofiles=1)["metadata"]["folderid"]
    except Exception as e:  # noqa
        if getattr(e, "codigo", None) == 2005:      # no existe: nada que borrar
            return "no existe todavía en la nube: nada que borrar"
        raise
    r = api.call("deletefolderrecursive", folderid=fid, timeout=600)
    api.call("createfolderifnotexists", path=remota)
    return f"borrados {r.get('deletedfiles', '?')} fichero(s) y {r.get('deletedfolders', '?')} carpeta(s)"


def aplicar_cambios(ruta_config, cambios, clave_nueva=None):
    """cambios: [(seccion, nombre, remota, encriptado, nombres)].
    Con el bloqueo de sync_pcloud (para no pisar una sincronización en marcha):
    guarda las opciones en config.ini y vacía esas carpetas en la nube."""
    SP = _sync_pcloud()
    bloqueo = SP.Bloqueo(os.path.splitext(ruta_config)[0] + ".lock")
    if not bloqueo.adquirir():
        print("\n  Hay una sincronización en marcha (o la última se cortó hace menos de 10 min).\n"
              "  No se ha cambiado nada: vuelve a intentarlo cuando termine.")
        return "bloqueado"
    try:
        if clave_nueva:
            guardar_en_ini(ruta_config, "cuenta", "clave_encriptado", proteger_clave(clave_nueva))
            print("  Clave nueva guardada en config.ini.")
        for sec, nombre, remota, enc, nombres in cambios:
            guardar_en_ini(ruta_config, sec, "encriptado", "si" if enc else "no")
            guardar_en_ini(ruta_config, sec, "encriptar_nombres", "si" if (enc and nombres) else "no")
            print(f"  [{nombre}] guardado en config.ini: {_estado(enc, nombres)}.")
        if not cambios:
            return True
        print("\n  Conectando con pCloud para vaciar las carpetas...")
        try:
            api = SP.conectar(_leer_cfg(ruta_config), ruta_config, sys.stdin is not None and sys.stdin.isatty())
        except Exception as e:  # noqa
            print(f"\n  No se pudo conectar con pCloud ({e}).\n"
                  "  BORRA TÚ desde la web de pCloud el contenido de estas carpetas:")
            for _, nombre, remota, _, _ in cambios:
                print(f"    pCloud:{remota}   ([{nombre}])")
            return False
        todo_bien = True
        for _, nombre, remota, _, _ in cambios:
            try:
                print(f"  [{nombre}] pCloud:{remota} → {_vaciar_en_nube(api, remota)}.")
            except Exception as e:  # noqa
                todo_bien = False
                print(f"  [{nombre}] NO se pudo vaciar pCloud:{remota} ({e}).\n"
                      "      Bórralo tú desde la web de pCloud.")
        print("\n  La próxima sincronización volverá a subir esas carpetas enteras.")
        return todo_bien
    finally:
        bloqueo.liberar()


def _aviso_vaciar(lista):
    nombres = "\n".join(f"      pCloud:{r}   ([{n}])" for n, r in lista)
    return ("\n  ATENCIÓN: se BORRARÁ de pCloud TODO el contenido de:\n" + nombres +
            "\n  y la próxima sincronización lo volverá a subir entero. Hasta que termine,\n"
            "  NO tendrás esa copia en la nube.")


def menu_cambiar_carpeta(ruta_config):
    cfg = _leer_cfg(ruta_config)
    carpetas = _carpetas(cfg)
    if not carpetas:
        print("  No hay ninguna carpeta [sync ...] activa en config.ini.")
        return
    print("\n  Carpetas sincronizadas con la nube:")
    ancho = max(len(c[1]) for c in carpetas)
    for i, (_, nombre, _, remota, enc, nom) in enumerate(carpetas, 1):
        print(f"    {i}) {nombre:<{ancho}}  →  {_estado(enc, nom)}")
    op = _pedir("  ¿Cuál? (número, Intro = volver): ")
    if not op.isdigit() or not 1 <= int(op) <= len(carpetas):
        return
    sec, nombre, _, remota, enc, nom = carpetas[int(op) - 1]
    print(f"\n  [{nombre}] ahora: {_estado(enc, nom)}. ¿Cómo la quieres?\n"
          "    1) Sin encriptar\n"
          f"    2) Encriptada, con los nombres visibles (documento.pdf{SUFIJO})\n"
          "    3) Encriptada, con los nombres también encriptados")
    nueva = {"1": (False, False), "2": (True, False), "3": (True, True)}.get(_pedir("  Elige 1, 2 o 3: "))
    if not nueva:
        return
    if nueva == (enc, nom and enc):
        print("  Ya está así: no se cambia nada.")
        return
    if not _confirmar_si(_aviso_vaciar([(nombre, remota)])):
        print("  Cancelado: no se ha cambiado nada.")
        return
    aplicar_cambios(ruta_config, [(sec, nombre, remota, *nueva)])


def menu_primera_vez(ruta_config):
    cfg = _leer_cfg(ruta_config)
    carpetas = [c for c in _carpetas(cfg) if not c[4]]
    if not carpetas:
        return
    print("\n  ¿Quieres encriptar alguna de tus carpetas sincronizadas con la nube?")
    cambios = []
    for sec, nombre, _, remota, _, _ in carpetas:
        if _pedir(f"    ¿Encriptar [{nombre}] (pCloud:{remota})? (s/N): ").lower() in ("s", "si", "sí"):
            nom = _pedir("      ¿Encriptar también los nombres? (s/N): ").lower() in ("s", "si", "sí")
            cambios.append((sec, nombre, remota, True, nom))
    if not cambios:
        print("  No se encripta ninguna. Puedes hacerlo cuando quieras con la opción 3.")
        return
    if not _confirmar_si(_aviso_vaciar([(c[1], c[2]) for c in cambios])):
        print("  Cancelado: ninguna carpeta cambia.")
        return
    aplicar_cambios(ruta_config, cambios)


def menu_cambiar_clave(ruta_config):
    cfg = _leer_cfg(ruta_config)
    enc = [c for c in _carpetas(cfg) if c[4]]
    print("\n  Con una clave nueva, lo ya subido encriptado con la vieja NO se podría\n"
          "  descifrar con la nueva. Por eso se borra de pCloud el contenido de todas las\n"
          "  carpetas encriptadas y se vuelve a subir entero con la clave nueva.")
    clave = _pedir_clave_nueva()
    if not clave:
        print("  Cancelado: la clave no cambia.")
        return None
    if enc and not _confirmar_si(_aviso_vaciar([(c[1], c[3]) for c in enc])):
        print("  Cancelado: la clave no cambia.")
        return None
    if aplicar_cambios(ruta_config, [(c[0], c[1], c[3], True, c[5]) for c in enc], clave_nueva=clave) == "bloqueado":
        return None
    return Cifrador(clave)


MENU = """
  ═══════════════════  sync_pcloud · ENCRIPTADO  ═══════════════════
    1) Descifrar fichero(s)
    2) Descifrar una carpeta (con sus subcarpetas)
    3) Activar, desactivar o cambiar el encriptado de una carpeta sincronizada con la nube
    4) Cambiar la clave
    0) Salir
"""


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    falta = libreria_disponible()
    if falta:
        print(f"  No se puede encriptar ni descifrar: {falta}.")
        return 2
    ruta_config = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.ini")
    if not os.path.exists(ruta_config):
        print(f"  No encuentro {ruta_config}: este fichero tiene que estar junto a config.ini.")
        return 2
    try:
        cif, primera = _cifrador_o_clave(ruta_config, _leer_cfg(ruta_config))
        if cif is None:
            print("  Sin clave no se puede hacer nada. Hasta luego.")
            return 0
        if primera:
            menu_primera_vez(ruta_config)
        # Arrastrar ficheros o carpetas encima del .bat: se descifran directamente.
        soltados = [a for a in sys.argv[1:] if os.path.exists(a)]
        if soltados:
            ficheros = [a for a in soltados if os.path.isfile(a)]
            if ficheros:
                menu_descifrar_ficheros(cif, ficheros)
            for d in (a for a in soltados if os.path.isdir(a)):
                menu_descifrar_carpeta(cif, d)
            return 0
        while True:
            print(MENU)
            op = _pedir("  Elige 0-4: ")
            if op == "0" or op == "":
                return 0
            if op == "1":
                menu_descifrar_ficheros(cif)
            elif op == "2":
                menu_descifrar_carpeta(cif)
            elif op == "3":
                menu_cambiar_carpeta(ruta_config)
            elif op == "4":
                nuevo = menu_cambiar_clave(ruta_config)
                cif = nuevo or cif
            else:
                print("  Opción no válida.")
    except KeyboardInterrupt:
        print("\n  Cancelado.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
