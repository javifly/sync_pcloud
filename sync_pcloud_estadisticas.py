#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sync_pcloud_estadisticas.py - Estadísticas de sync_pcloud

Guarda en estadisticas.db (SQLite, incluido en Python) lo que hace cada
ejecución y genera estadisticas.html: un informe con gráficas, filtros y
exportación a Excel que se abre con doble clic y funciona sin internet.

Qué se guarda (y cuánto tiempo):
  muestra    velocidad total de subida, minuto a minuto ........ 365 días
  fichero    cada fichero subido o borrado ...................... 365 días
  ejecucion  cada carpeta, en cada ejecución que hizo algo ...... 365 días
  bajada     test de bajada al final de la ejecución ............ 365 días
  dia        subido y borrado por carpeta y día ................. siempre
  cuenta     espacio usado y total de la cuenta, por día ........ siempre
  estado     última ejecución y última copia correcta por carpeta

Estadísticas de varios equipos (opcional, "estadisticas_nube" en config.ini):
cada equipo sube a esa carpeta de pCloud una copia de su base (comprimida,
"código_nombre.db.gz") y baja las de los demás a la carpeta estadisticas_equipos. El
informe muestra GENERAL (todos los equipos) y LOCAL (solo este). En las
carpetas con los nombres encriptados, la copia que se sube no lleva los
nombres de los ficheros: solo "(nombre oculto)".

Regla de oro: las estadísticas NUNCA rompen la copia. Si algo falla aquí,
se avisa una vez y se desactivan para el resto de esa ejecución.

Este fichero debe estar en la misma carpeta que sync_pcloud.py.
"""

import gzip
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time

VERSION_ESQUEMA = 5         # 2: columna "oculto" (nombres que no se suben a la nube) · 3: motivo de los abortos · 4: avance · 5: problema
NOMBRE_OCULTO = "(nombre oculto)"
PATRON_NUBE = re.compile(r"^(\d{8}-[0-9a-f]{6})_(.+)\.db\.gz$")
DIAS_DETALLE = 365          # muestra, fichero, ejecucion y bajada
MUESTRA_SEG = 60            # una muestra de velocidad por minuto
log = logging.getLogger("sync_pcloud")

ESQUEMA = """
CREATE TABLE IF NOT EXISTS meta (
    clave TEXT PRIMARY KEY,
    valor TEXT
);
CREATE TABLE IF NOT EXISTS ejecucion (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_inicio        INTEGER NOT NULL,
    ts_fin           INTEGER,
    carpeta          TEXT NOT NULL,
    remota           TEXT,
    subido_bytes     INTEGER NOT NULL DEFAULT 0,   -- verificado en la nube
    subido_ficheros  INTEGER NOT NULL DEFAULT 0,
    borrado_bytes    INTEGER NOT NULL DEFAULT 0,
    borrado_ficheros INTEGER NOT NULL DEFAULT 0,
    enviado_bytes    INTEGER NOT NULL DEFAULT 0,   -- tráfico real, con reintentos
    segundos_subida  REAL    NOT NULL DEFAULT 0,
    pico_bps         REAL    NOT NULL DEFAULT 0,   -- mejor minuto, bytes/s
    paralelas        INTEGER,
    pendientes       INTEGER NOT NULL DEFAULT 0,
    errores          INTEGER NOT NULL DEFAULT 0,
    resultado        TEXT                          -- OK, OK_PENDIENTES, ERRORES, ABORTADO, ERROR, CORTADA
);
CREATE INDEX IF NOT EXISTS ix_ejecucion_ts ON ejecucion(ts_inicio);
CREATE TABLE IF NOT EXISTS fichero (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           INTEGER NOT NULL,
    ejecucion_id INTEGER,
    carpeta      TEXT,
    nombre       TEXT,
    accion       TEXT,        -- SUBIDA o BORRADO
    bytes        INTEGER,
    ficheros     INTEGER NOT NULL DEFAULT 1,   -- >1 si se borró una carpeta entera
    segundos     REAL,
    pico_bps     REAL,
    intentos     INTEGER,
    resultado    TEXT         -- OK, ERROR, EN_USO
);
CREATE INDEX IF NOT EXISTS ix_fichero_ts ON fichero(ts);
CREATE TABLE IF NOT EXISTS muestra (
    ts           INTEGER NOT NULL,   -- final del intervalo
    ejecucion_id INTEGER,
    bytes        INTEGER NOT NULL,
    segundos     REAL    NOT NULL,
    activas      INTEGER
);
CREATE INDEX IF NOT EXISTS ix_muestra_ts ON muestra(ts);
CREATE TABLE IF NOT EXISTS bajada (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           INTEGER NOT NULL,
    ejecucion_id INTEGER,
    carpeta      TEXT,
    nombre       TEXT,
    bytes        INTEGER,
    segundos     REAL,
    resultado    TEXT,        -- OK o FALLO
    detalle      TEXT
);
CREATE INDEX IF NOT EXISTS ix_bajada_ts ON bajada(ts);
CREATE TABLE IF NOT EXISTS problema (             -- qué falló y por qué, fichero a fichero
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           INTEGER NOT NULL,
    ejecucion_id INTEGER,
    carpeta      TEXT,
    pasada       INTEGER NOT NULL DEFAULT 1,
    que          TEXT,        -- SUBIR, VERIFICAR, COMPROBAR, BORRAR, CARPETA
    nombre       TEXT,
    bytes        INTEGER,
    detalle      TEXT,
    oculto       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_problema_ts ON problema(ts);
CREATE TABLE IF NOT EXISTS dia (
    fecha            TEXT NOT NULL,   -- AAAA-MM-DD, hora local
    carpeta          TEXT NOT NULL,
    subido_bytes     INTEGER NOT NULL DEFAULT 0,
    subido_ficheros  INTEGER NOT NULL DEFAULT 0,
    borrado_bytes    INTEGER NOT NULL DEFAULT 0,
    borrado_ficheros INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (fecha, carpeta)
);
CREATE TABLE IF NOT EXISTS cuenta (
    fecha  TEXT PRIMARY KEY,   -- último valor de cada día
    ts     INTEGER NOT NULL,
    usado  INTEGER NOT NULL,
    total  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS estado (
    carpeta          TEXT PRIMARY KEY,
    remota           TEXT,
    ts_ultima        INTEGER,
    resultado_ultima TEXT,
    ts_ultima_ok     INTEGER
);
CREATE TABLE IF NOT EXISTS avance (              -- subida en marcha; se quita al terminar
    ejecucion_id INTEGER PRIMARY KEY,
    ts           INTEGER NOT NULL,   -- cuándo se apuntó
    ts_inicio    INTEGER NOT NULL,   -- cuándo empezó a subir
    hecho        INTEGER NOT NULL,   -- bytes
    total        INTEGER NOT NULL,
    terminados   INTEGER NOT NULL,   -- ficheros
    ficheros     INTEGER NOT NULL,
    quedan       INTEGER             -- segundos estimados
);
"""

_SUMA_DIA = """
INSERT INTO dia (fecha, carpeta, subido_bytes, subido_ficheros, borrado_bytes, borrado_ficheros)
VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT (fecha, carpeta) DO UPDATE SET
    subido_bytes     = subido_bytes     + excluded.subido_bytes,
    subido_ficheros  = subido_ficheros  + excluded.subido_ficheros,
    borrado_bytes    = borrado_bytes    + excluded.borrado_bytes,
    borrado_ficheros = borrado_ficheros + excluded.borrado_ficheros
"""

RESULTADOS_OK = ("OK", "OK_PENDIENTES")


def _fecha(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts))


class Estadisticas:
    """Acceso a estadisticas.db. Todas las operaciones son a prueba de fallos:
    si algo va mal se avisa una vez y el resto de llamadas no hacen nada."""

    def __init__(self, ruta_db, dias=DIAS_DETALLE, mantenimiento=True):
        self.ruta = ruta_db
        self.dias = dias
        self.activo = True
        self._lock = threading.RLock()
        self.con = sqlite3.connect(ruta_db, timeout=30, check_same_thread=False)
        # DELETE (no WAL): así no aparecen ficheros -wal/-shm junto a la base.
        # synchronous=FULL: lo confirmado sobrevive a un corte de luz.
        self.con.execute("PRAGMA journal_mode=DELETE")
        self.con.execute("PRAGMA synchronous=FULL")
        with self.con:
            self.con.executescript(ESQUEMA)
            self.con.execute("INSERT OR IGNORE INTO meta VALUES ('version_esquema', ?)",
                             (str(VERSION_ESQUEMA),))
            self.con.execute("INSERT OR IGNORE INTO meta VALUES ('creada', ?)",
                             (str(int(time.time())),))
            for tabla, col, tipo in (("fichero", "oculto", "INTEGER NOT NULL DEFAULT 0"),      # esquema 2
                                     ("bajada", "oculto", "INTEGER NOT NULL DEFAULT 0"),
                                     ("ejecucion", "motivo", "TEXT"),                         # esquema 3
                                     ("estado", "motivo_ultima", "TEXT")):
                cols = [r[1] for r in self.con.execute(f"PRAGMA table_info({tabla})")]
                if col not in cols:
                    self.con.execute(f"ALTER TABLE {tabla} ADD COLUMN {col} {tipo}")
            self.con.execute("UPDATE meta SET valor=? WHERE clave='version_esquema' AND CAST(valor AS INTEGER) < ?",
                             (str(VERSION_ESQUEMA), VERSION_ESQUEMA))
        self.hubo_cambios = False      # ¿esta ejecución ha registrado algo? (para subirla a la nube)
        if mantenimiento:
            self._reparar_cortadas()
            self.podar()

    # --- utilidades internas ------------------------------------------------
    def _desactivar(self, e):
        if self.activo:
            self.activo = False
            log.warning("Estadísticas desactivadas en esta ejecución (%s). La copia sigue con normalidad.", e)

    def _tx(self, fn):
        """Ejecuta fn(con) en una transacción. Nunca lanza excepciones."""
        if not self.activo:
            return None
        try:
            with self._lock:
                with self.con:
                    return fn(self.con)
        except Exception as e:  # noqa
            self._desactivar(e)
            return None

    def cerrar(self):
        try:
            self.con.close()
        except Exception:  # noqa
            pass

    # --- mantenimiento --------------------------------------------------------
    def _reparar_cortadas(self):
        """Ejecuciones sin terminar = se cortaron (corte de luz, ventana cerrada).
        Solo la ejecución que tiene el bloqueo abre la base con mantenimiento,
        así que cualquier ejecución a medias es de una anterior que se cortó.
        Sus datos se reconstruyen con lo que llegó a guardarse."""
        def f(c):
            c.execute("DELETE FROM avance")
            for (ej_id, ts0) in c.execute("SELECT id, ts_inicio FROM ejecucion WHERE ts_fin IS NULL").fetchall():
                env, seg, ts_m, pico = c.execute(
                    "SELECT COALESCE(SUM(bytes),0), COALESCE(SUM(segundos),0), MAX(ts), "
                    "COALESCE(MAX(CASE WHEN segundos >= 30 THEN bytes / segundos END), 0) "
                    "FROM muestra WHERE ejecucion_id=?", (ej_id,)).fetchone()
                sb, sf, ts_f = c.execute(
                    "SELECT COALESCE(SUM(CASE WHEN accion='SUBIDA' AND resultado='OK' THEN bytes END),0), "
                    "COALESCE(SUM(CASE WHEN accion='SUBIDA' AND resultado='OK' THEN 1 END),0), MAX(ts) "
                    "FROM fichero WHERE ejecucion_id=?", (ej_id,)).fetchone()
                bb, bf = c.execute(
                    "SELECT COALESCE(SUM(bytes),0), COALESCE(SUM(ficheros),0) FROM fichero "
                    "WHERE ejecucion_id=? AND accion='BORRADO'", (ej_id,)).fetchone()
                fin = max(x for x in (ts0, ts_m, ts_f) if x is not None)
                self.hubo_cambios = True
                c.execute("UPDATE ejecucion SET ts_fin=?, resultado='CORTADA', enviado_bytes=?, "
                          "segundos_subida=?, pico_bps=?, subido_bytes=?, subido_ficheros=?, "
                          "borrado_bytes=?, borrado_ficheros=? WHERE id=?",
                          (fin, env, seg, pico or (env / seg if seg else 0), sb, sf, bb, bf, ej_id))
        self._tx(f)

    def podar(self):
        """Borra el detalle de hace más de `dias` días. 'dia' y 'cuenta' no se borran nunca."""
        limite = int(time.time()) - self.dias * 86400

        def f(c):
            c.execute("DELETE FROM muestra WHERE ts < ?", (limite,))
            c.execute("DELETE FROM fichero WHERE ts < ?", (limite,))
            c.execute("DELETE FROM bajada WHERE ts < ?", (limite,))
            c.execute("DELETE FROM problema WHERE ts < ?", (limite,))
            # Hasta la 2.19, el error de una conexión cortada podía llevar el token de la sesión.
            for tabla, col in (("bajada", "detalle"), ("ejecucion", "motivo"), ("estado", "motivo_ultima")):
                for rid, txt in c.execute(f"SELECT rowid, {col} FROM {tabla} WHERE {col} LIKE '%auth=%' "
                                          f"OR {col} LIKE '%access_token=%'").fetchall():
                    nuevo = re.sub(r"(?i)\b(auth|access_token)=[^&\s)'\"]+", r"\1=***", txt)
                    if nuevo != txt:
                        self.hubo_cambios = True
                        c.execute(f"UPDATE {tabla} SET {col}=? WHERE rowid=?", (nuevo, rid))
            c.execute("DELETE FROM ejecucion WHERE ts_inicio < ?", (limite,))
        self._tx(f)

    # --- registro -------------------------------------------------------------
    def ejecucion(self, carpeta, remota, paralelas):
        return Ejecucion(self, carpeta, remota, paralelas)

    def cuenta(self, usado, total):
        ts = int(time.time())
        self._tx(lambda c: c.execute(
            "INSERT INTO cuenta (fecha, ts, usado, total) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (fecha) DO UPDATE SET ts=excluded.ts, usado=excluded.usado, total=excluded.total",
            (_fecha(ts), ts, int(usado), int(total))))

    def bajada(self, ejecucion_id, carpeta, nombre, bytes_, segundos, resultado, detalle="", oculto=False):
        self.hubo_cambios = True
        self._tx(lambda c: c.execute(
            "INSERT INTO bajada (ts, ejecucion_id, carpeta, nombre, bytes, segundos, resultado, detalle, oculto) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (int(time.time()), ejecucion_id, carpeta, nombre, int(bytes_), float(segundos), resultado,
             detalle[:500], 1 if oculto else 0)))

    def avance(self, ejecucion_id, a):
        """Por dónde va la subida en marcha (a=None: ya no hay ninguna)."""
        if a is None:
            self._tx(lambda c: c.execute("DELETE FROM avance WHERE ejecucion_id=?", (ejecucion_id,)))
            return
        self._tx(lambda c: c.execute(
            "INSERT OR REPLACE INTO avance VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (ejecucion_id, int(time.time()), int(a["ts_inicio"]), int(a["hecho"]), int(a["total"]),
             int(a["terminados"]), int(a["ficheros"]), None if a["quedan"] is None else int(a["quedan"]))))

    # --- meta y varios equipos ----------------------------------------------
    def meta(self, clave, defecto=None):
        try:
            with self._lock:
                r = self.con.execute("SELECT valor FROM meta WHERE clave=?", (clave,)).fetchone()
            return r[0] if r else defecto
        except Exception:  # noqa
            return defecto

    def poner_meta(self, clave, valor):
        self._tx(lambda c: c.execute("INSERT INTO meta (clave, valor) VALUES (?, ?) "
                                     "ON CONFLICT (clave) DO UPDATE SET valor=excluded.valor", (clave, str(valor))))

    def identidad(self, nombre_equipo, nombre_pc):
        """Código de este equipo en la nube (AAAAMMDD-xxxxxx). Se crea una vez y se
        guarda en la base junto al nombre del PC: si la base se copia a otro PC,
        allí se crea uno nuevo (así dos equipos nunca comparten fichero)."""
        codigo, pc = self.meta("codigo"), self.meta("codigo_pc")
        if not codigo or not re.fullmatch(r"\d{8}-[0-9a-f]{6}", codigo) or (pc or "").lower() != nombre_pc.lower():
            codigo = time.strftime("%Y%m%d") + "-" + secrets.token_hex(3)
            self.poner_meta("codigo", codigo)
            self.poner_meta("codigo_pc", nombre_pc)
            self.poner_meta("nube_ultima_subida", 0)
        self.poner_meta("equipo", nombre_equipo)
        return codigo

    def exportar(self, ruta_gz, version=""):
        """Copia de la base para subirla a la nube: consistente (aunque la base esté
        abierta), sin los nombres marcados como ocultos (y compactada, para que no
        queden restos del texto borrado dentro del fichero) y comprimida."""
        tmp = ruta_gz + ".tmp.db"
        for x in (tmp, tmp + "-journal"):
            if os.path.exists(x):
                os.remove(x)
        try:
            dst = sqlite3.connect(tmp)
            with self._lock:
                self.con.backup(dst)
            with dst:
                dst.execute("UPDATE fichero SET nombre=? WHERE oculto=1", (NOMBRE_OCULTO,))
                dst.execute("UPDATE bajada SET nombre=? WHERE oculto=1", (NOMBRE_OCULTO,))
                dst.execute("UPDATE problema SET nombre=? WHERE oculto=1", (NOMBRE_OCULTO,))
                for k, v in (("version_programa", version), ("actualizado", int(time.time()))):
                    dst.execute("INSERT INTO meta (clave, valor) VALUES (?, ?) ON CONFLICT (clave) "
                                "DO UPDATE SET valor=excluded.valor", (k, str(v)))
            dst.execute("VACUUM")
            dst.close()
            with open(tmp, "rb") as f, gzip.open(ruta_gz, "wb", compresslevel=6) as g:
                shutil.copyfileobj(f, g, 1 << 20)
        finally:
            for x in (tmp, tmp + "-journal"):
                if os.path.exists(x):
                    os.remove(x)
        return ruta_gz

    # --- lectura para el informe ------------------------------------------
    def datos(self, version="", otros=(), multi=False, equipo="", enlaces=None):
        """Datos del informe. 'otros' = bases de otros equipos (ya bajadas de la nube);
        multi = hay estadísticas en la nube (el informe muestra GENERAL / LOCAL)."""
        ahora = int(time.time())
        with self._lock:
            propio = _seccion(self.con, self.dias)
        equipos = [{"cod": self.meta("codigo", "local"), "nombre": equipo or self.meta("equipo", "") or "Este equipo",
                    "version": version, "actualizado": ahora, "senal": int(self.meta("senal", 0) or 0), "propio": True, "datos": propio}]
        for ruta in otros:
            try:
                con = sqlite3.connect(f"file:{ruta}?mode=ro", uri=True)
                try:
                    m = dict(con.execute("SELECT clave, valor FROM meta").fetchall())
                    equipos.append({"cod": m.get("codigo", os.path.basename(ruta)),
                                    "nombre": m.get("equipo") or m.get("codigo", "?"),
                                    "version": m.get("version_programa", ""),
                                    "actualizado": int(m.get("actualizado") or 0),
                                    "senal": int(m.get("actualizado") or 0), "propio": False,
                                    "datos": _seccion(con, self.dias)})
                finally:
                    con.close()
            except Exception as e:  # noqa
                log.warning("No se pudieron leer las estadísticas de %s: %s", os.path.basename(ruta), e)
        enlaces = dict(enlaces or {})
        if multi and self.meta("nube_carpeta_id"):
            enlaces["nube_carpeta"] = self.meta("nube_carpeta_id")
        return {"generado": ahora, "version": version, "dias_detalle": self.dias, "multi": bool(multi),
                "equipos": equipos, "enlaces": enlaces}

    def generar_html(self, ruta_html, version="", otros=(), multi=False, equipo="", enlaces=None):
        """Escribe estadisticas.html con los datos dentro. Devuelve True si lo consigue."""
        try:
            datos = json.dumps(self.datos(version, otros, multi, equipo, enlaces), ensure_ascii=False, separators=(",", ":"))
            # Que ningún nombre de fichero pueda cerrar el <script> del informe.
            datos = datos.replace("</", "<\\/").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
            html = PLANTILLA.replace("/*__DATOS__*/null", datos, 1)
            tmp = ruta_html + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                f.write(html)
            os.replace(tmp, ruta_html)
            return True
        except Exception as e:  # noqa
            log.warning("No se pudo generar %s: %s", os.path.basename(ruta_html), e)
            return False


def _seccion(c, dias):
    """Los datos de una base (la propia o la de otro equipo) para el informe."""
    limite = int(time.time()) - dias * 86400

    def q(sql, a=()):
        try:
            return [list(r) for r in c.execute(sql, a).fetchall()]
        except sqlite3.Error:          # base de una versión antigua sin esa tabla
            return []

    def col(tabla, nombre):
        """La columna si existe; si la base es de una versión anterior, NULL."""
        try:
            existe = any(r[1] == nombre for r in c.execute(f"PRAGMA table_info({tabla})"))
        except sqlite3.Error:
            existe = False
        return nombre if existe else "NULL"
    d = {
        "estado": q(f"SELECT carpeta, remota, ts_ultima, resultado_ultima, ts_ultima_ok, {col('estado', 'motivo_ultima')} "
                    "FROM estado ORDER BY carpeta"),
        "dia": q("SELECT fecha, carpeta, subido_bytes, subido_ficheros, borrado_bytes, borrado_ficheros "
                 "FROM dia ORDER BY fecha"),
        "cuenta": q("SELECT fecha, ts, usado, total FROM cuenta ORDER BY fecha"),
        "ejecuciones": q("SELECT id, ts_inicio, ts_fin, carpeta, subido_bytes, subido_ficheros, "
                         "borrado_bytes, borrado_ficheros, enviado_bytes, ROUND(segundos_subida, 1), ROUND(pico_bps), "
                         f"paralelas, pendientes, errores, resultado, {col('ejecucion', 'motivo')} FROM ejecucion "
                         "WHERE ts_inicio >= ? ORDER BY ts_inicio", (limite,)),
        "ficheros": q("SELECT ts, ejecucion_id, carpeta, nombre, accion, bytes, ficheros, ROUND(segundos, 1), "
                      "ROUND(pico_bps), intentos, resultado FROM fichero WHERE ts >= ? ORDER BY ts", (limite,)),
        "muestras": q("SELECT ts, ejecucion_id, bytes, ROUND(segundos, 1), activas FROM muestra "
                      "WHERE ts >= ? ORDER BY ts", (limite,)),
        "bajadas": q("SELECT ts, ejecucion_id, carpeta, nombre, bytes, ROUND(segundos, 1), resultado, detalle "
                     "FROM bajada WHERE ts >= ? ORDER BY ts", (limite,)),
        "problemas": q("SELECT ts, ejecucion_id, carpeta, pasada, que, nombre, bytes, detalle FROM problema "
                       "WHERE ts >= ? ORDER BY ts", (limite,)),
        "avance": q("SELECT ejecucion_id, ts, ts_inicio, hecho, total, terminados, ficheros, quedan FROM avance"),
    }
    return d


def base_valida(ruta, codigo=None):
    """¿Es una base de estadísticas sana (y del equipo 'codigo')? Para lo bajado de la nube."""
    try:
        con = sqlite3.connect(f"file:{ruta}?mode=ro", uri=True)
        try:
            if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                return False
            m = dict(con.execute("SELECT clave, valor FROM meta").fetchall())
            return codigo is None or m.get("codigo") == codigo
        finally:
            con.close()
    except Exception:  # noqa
        return False


class Ejecucion:
    """Una carpeta [sync ...] dentro de una ejecución. Se va rellenando mientras
    trabaja; al final, si no hizo nada, se borra (así la tabla solo guarda
    ejecuciones con cambios o con problemas)."""

    def __init__(self, est, carpeta, remota, paralelas):
        self.est = est
        self.carpeta, self.remota, self.paralelas = carpeta, remota, paralelas
        self.ts_inicio = int(time.time())
        self.subido_bytes = self.subido_ficheros = 0
        self.borrado_bytes = self.borrado_ficheros = 0
        self.enviado_bytes = 0
        self.segundos_subida = 0.0
        self.pico_bps = 0.0
        self.errores = 0
        self.subidos_ok = []          # (bytes, fileid, nombre) -> candidatos al test de bajada
        self.oculto = False           # carpeta con nombres encriptados: sus nombres no se suben a la nube
        self.pasada = 1
        self.fallos = []              # (pasada, qué) de cada fichero que dio error
        self.motivo = None            # por qué abortó o falló (se muestra en el informe)
        self.mayor_nube = None        # (bytes, fileid, nombre) del fichero más grande en la nube
        self.cif = None               # cifrador, si la carpeta es encriptada
        self._lock = threading.Lock()
        self.id = est._tx(lambda c: c.execute(
            "INSERT INTO ejecucion (ts_inicio, carpeta, remota, paralelas) VALUES (?, ?, ?, ?)",
            (self.ts_inicio, carpeta, remota, paralelas)).lastrowid)

    def subida(self, nombre, bytes_, segundos, pico_bps, intentos, resultado, fileid=None):
        ts = int(time.time())

        def f(c):
            c.execute("INSERT INTO fichero (ts, ejecucion_id, carpeta, nombre, accion, bytes, ficheros, "
                      "segundos, pico_bps, intentos, resultado, oculto) VALUES (?, ?, ?, ?, 'SUBIDA', ?, 1, ?, ?, ?, ?, ?)",
                      (ts, self.id, self.carpeta, nombre, int(bytes_), float(segundos), float(pico_bps),
                       int(intentos), resultado, 1 if self.oculto else 0))
            if resultado == "OK":
                c.execute(_SUMA_DIA, (_fecha(ts), self.carpeta, int(bytes_), 1, 0, 0))
        self.est._tx(f)
        if resultado == "OK":
            with self._lock:
                self.subido_bytes += int(bytes_)
                self.subido_ficheros += 1
                if fileid is not None:
                    self.subidos_ok.append((int(bytes_), fileid, nombre))

    def problema(self, que, nombre, detalle, bytes_=None):
        """Apunta qué fichero falló y por qué (el detalle nunca debe llevar rutas)."""
        with self._lock:
            self.fallos.append((self.pasada, que))
        self.est.hubo_cambios = True
        self.est._tx(lambda c: c.execute(
            "INSERT INTO problema (ts, ejecucion_id, carpeta, pasada, que, nombre, bytes, detalle, oculto) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (int(time.time()), self.id, self.carpeta, self.pasada, que, nombre,
             None if bytes_ is None else int(bytes_), str(detalle)[:500], 1 if self.oculto else 0)))

    def _resumen_fallos(self):
        """«2 ficheros no se pudieron subir, 1 no se pudo borrar», con lo de la última pasada."""
        ultima = max((p for p, _ in self.fallos), default=0)
        ques = [q for p, q in self.fallos if p == ultima]
        partes = []
        for que, uno, varios in (("SUBIR", "1 fichero no se pudo subir", "{} ficheros no se pudieron subir"),
                                 ("VERIFICAR", "1 fichero no se pudo verificar", "{} ficheros no se pudieron verificar"),
                                 ("COMPROBAR", "1 fichero no se pudo comparar", "{} ficheros no se pudieron comparar"),
                                 ("BORRAR", "1 elemento no se pudo borrar de la nube",
                                  "{} elementos no se pudieron borrar de la nube"),
                                 ("CARPETA", "1 carpeta no se pudo crear", "{} carpetas no se pudieron crear")):
            n = ques.count(que)
            if n:
                partes.append(uno if n == 1 else varios.format(n))
        return ", ".join(partes) or None

    def borrado(self, nombre, bytes_, ficheros=1):
        ts = int(time.time())

        def f(c):
            c.execute("INSERT INTO fichero (ts, ejecucion_id, carpeta, nombre, accion, bytes, ficheros, "
                      "segundos, pico_bps, intentos, resultado, oculto) VALUES (?, ?, ?, ?, 'BORRADO', ?, ?, 0, 0, 1, 'OK', ?)",
                      (ts, self.id, self.carpeta, nombre, int(bytes_), int(ficheros), 1 if self.oculto else 0))
            c.execute(_SUMA_DIA, (_fecha(ts), self.carpeta, 0, 0, int(bytes_), int(ficheros)))
        self.est._tx(f)
        with self._lock:
            self.borrado_bytes += int(bytes_)
            self.borrado_ficheros += int(ficheros)

    def muestra(self, ts, bytes_, segundos, activas):
        self.est._tx(lambda c: c.execute(
            "INSERT INTO muestra (ts, ejecucion_id, bytes, segundos, activas) VALUES (?, ?, ?, ?, ?)",
            (int(ts), self.id, int(bytes_), float(segundos), int(activas))))

    def fase_subida(self, enviado_bytes, segundos, pico_bps):
        with self._lock:
            self.enviado_bytes += int(enviado_bytes)
            self.segundos_subida += float(segundos)
            self.pico_bps = max(self.pico_bps, float(pico_bps))

    def fin(self, resultado, errores=None, pendientes=0):
        ts = int(time.time())
        errores = self.errores if errores is None else errores
        if resultado == "ERRORES" and not self.motivo:
            self.motivo = self._resumen_fallos()
        hizo_algo = (self.subido_ficheros or self.borrado_ficheros or self.enviado_bytes
                     or errores or pendientes or resultado not in RESULTADOS_OK)
        if hizo_algo:
            self.est.hubo_cambios = True

        def f(c):
            c.execute("DELETE FROM avance WHERE ejecucion_id=?", (self.id,))
            if hizo_algo:
                c.execute("UPDATE ejecucion SET ts_fin=?, subido_bytes=?, subido_ficheros=?, borrado_bytes=?, "
                          "borrado_ficheros=?, enviado_bytes=?, segundos_subida=?, pico_bps=?, pendientes=?, "
                          "errores=?, resultado=?, motivo=? WHERE id=?",
                          (ts, self.subido_bytes, self.subido_ficheros, self.borrado_bytes, self.borrado_ficheros,
                           self.enviado_bytes, self.segundos_subida, self.pico_bps, int(pendientes),
                           int(errores), resultado, self.motivo, self.id))
            else:
                c.execute("DELETE FROM ejecucion WHERE id=?", (self.id,))
            c.execute("INSERT INTO estado (carpeta, remota, ts_ultima, resultado_ultima, ts_ultima_ok, motivo_ultima) "
                      "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (carpeta) DO UPDATE SET remota=excluded.remota, "
                      "ts_ultima=excluded.ts_ultima, resultado_ultima=excluded.resultado_ultima, "
                      "ts_ultima_ok=COALESCE(excluded.ts_ultima_ok, ts_ultima_ok), motivo_ultima=excluded.motivo_ultima",
                      (self.carpeta, self.remota, ts, resultado, ts if resultado in RESULTADOS_OK else None, self.motivo))
        self.est._tx(f)


class Muestreador:
    """Hilo que, mientras dura la fase de subida, guarda cada MUESTRA_SEG los
    bytes enviados en ese intervalo (entre todas las subidas en paralelo).
    leer() debe devolver (bytes_enviados_acumulados, subidas_activas)."""

    def __init__(self, ej, leer, intervalo=None):
        self.ej, self.leer = ej, leer
        self.intervalo = intervalo or MUESTRA_SEG
        self._parar = threading.Event()
        self._hilo = None
        self.t_ini = self.t_ult = time.time()
        self.b_ini = self.b_ult = 0
        self.pico_bps = 0.0

    def _tomar(self, final=False):
        ahora = time.time()
        b, activas = self.leer()
        seg, delta = ahora - self.t_ult, b - self.b_ult
        if seg <= 0 or (final and (seg < 5 or delta <= 0)):
            return
        self.ej.muestra(ahora, max(0, delta), seg, activas)
        if seg >= self.intervalo * 0.8:      # solo intervalos completos cuentan para el pico
            self.pico_bps = max(self.pico_bps, delta / seg)
        self.t_ult, self.b_ult = ahora, b

    def _bucle(self):
        while not self._parar.wait(self.intervalo):
            try:
                self._tomar()
            except Exception as e:  # noqa
                log.warning("Muestra de velocidad no guardada: %s", e)

    def iniciar(self):
        self.t_ini = self.t_ult = time.time()
        self.b_ini = self.b_ult = self.leer()[0]
        self._hilo = threading.Thread(target=self._bucle, daemon=True)
        self._hilo.start()
        return self

    def parar(self):
        """Para el hilo, guarda el último trozo y devuelve (enviado, segundos, pico_bps)."""
        self._parar.set()
        if self._hilo:
            self._hilo.join(timeout=5)
        try:
            self._tomar(final=True)
        except Exception:  # noqa
            pass
        seg = time.time() - self.t_ini
        enviado = self.leer()[0] - self.b_ini
        pico = self.pico_bps or (enviado / seg if seg > 0 else 0)
        return enviado, seg, pico


PLANTILLA = r"""<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Estadísticas · sync_pcloud</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCA2NCA2NCI+PHJlY3Qgd2lkdGg9IjY0IiBoZWlnaHQ9IjY0IiByeD0iMTQiIGZpbGw9IiMyZjZmZDgiLz48cGF0aCBkPSJNMTcuNSA0NGgzMGExMC41IDEwLjUgMCAwIDAgMS42LTIwLjlBMTUgMTUgMCAwIDAgMjAuMyAxOS42IDEyLjMgMTIuMyAwIDAgMCAxNy41IDQ0eiIgZmlsbD0iI2ZmZiIgdHJhbnNmb3JtPSJ0cmFuc2xhdGUoLTIgLTEpIi8+PGcgZmlsbD0ibm9uZSIgc3Ryb2tlPSIjMmY2ZmQ4IiBzdHJva2UtbGluZWNhcD0icm91bmQiIHN0cm9rZS1saW5lam9pbj0icm91bmQiPjxwYXRoIGQ9Ik0zNS42IDI1LjZjLTEuNC0xLjYtMy40LTIuNC01LjgtMi40LTMuMiAwLTUuNSAxLjYtNS41IDQuMSAwIDIuNiAyLjMgMy40IDUuNyA0LjMgMy43IDEgNi4zIDIgNi4zIDUuMSAwIDIuOC0yLjYgNC41LTYgNC41LTIuOCAwLTUuMS0xLTYuNi0yLjgiIHN0cm9rZS13aWR0aD0iNSIgdHJhbnNmb3JtPSJ0cmFuc2xhdGUoMy40IDEyLjkpIHNjYWxlKDAuNjIpIi8+PHBhdGggZD0iTTMwLjYgMzkuNFYyNy4yaDMuNGEzLjggMy44IDAgMCAxIDAgNy42aC0zLjQiIHN0cm9rZS13aWR0aD0iMy4xIi8+PC9nPjxjaXJjbGUgY3g9IjQ3IiBjeT0iNDciIHI9IjEyIiBmaWxsPSIjMTZhMzdiIiBzdHJva2U9IiMyZjZmZDgiIHN0cm9rZS13aWR0aD0iMyIvPjxnIGZpbGw9Im5vbmUiIHN0cm9rZT0iI2ZmZiIgc3Ryb2tlLXdpZHRoPSIyLjYiIHN0cm9rZS1saW5lY2FwPSJyb3VuZCIgc3Ryb2tlLWxpbmVqb2luPSJyb3VuZCI+PHBhdGggZD0iTTQxLjggNDUuNmE1LjYgNS42IDAgMCAxIDkuNi0yLjQiLz48cGF0aCBkPSJNNTIgNDAuNHYzLjRoLTMuNCIvPjxwYXRoIGQ9Ik01Mi4yIDQ4LjRhNS42IDUuNiAwIDAgMS05LjYgMi40Ii8+PHBhdGggZD0iTTQyIDUzLjZ2LTMuNGgzLjQiLz48L2c+PC9zdmc+">
<style>
:root{
  --bg:#f4f6f9; --panel:#ffffff; --texto:#1c2430; --suave:#5d6b7e; --borde:#dde3ea; --rejilla:#e9edf2;
  --acento:#2f6fd8; --c-sub:#2f7ed8; --c-bor:#e4572e; --c-pico:#8b5cf6; --c-baj:#16a37b; --c-acum:#64748b;
  --c-usado:#2f7ed8; --c-total:#94a3b8; --ok:#16a37b; --aviso:#d99100; --mal:#d64545; --info:#2f6fd8;
  --sombra:0 1px 2px rgba(16,24,40,.06),0 1px 3px rgba(16,24,40,.08); --radio:10px;
}
@media (prefers-color-scheme: dark){
  :root:not([data-theme="light"]){
    --bg:#0f141b; --panel:#171e27; --texto:#e6ebf1; --suave:#9aa7b7; --borde:#2a3441; --rejilla:#222c38;
    --acento:#5b9bff; --c-sub:#4f9cff; --c-bor:#ff7a52; --c-pico:#a78bfa; --c-baj:#2fd19f; --c-acum:#94a3b8;
    --c-usado:#4f9cff; --c-total:#64748b; --ok:#2fd19f; --aviso:#f5b83d; --mal:#ff6b6b; --info:#5b9bff;
    --sombra:0 1px 2px rgba(0,0,0,.4);
  }
}
:root[data-theme="dark"]{
  --bg:#0f141b; --panel:#171e27; --texto:#e6ebf1; --suave:#9aa7b7; --borde:#2a3441; --rejilla:#222c38;
  --acento:#5b9bff; --c-sub:#4f9cff; --c-bor:#ff7a52; --c-pico:#a78bfa; --c-baj:#2fd19f; --c-acum:#94a3b8;
  --c-usado:#4f9cff; --c-total:#64748b; --ok:#2fd19f; --aviso:#f5b83d; --mal:#ff6b6b; --info:#5b9bff;
  --sombra:0 1px 2px rgba(0,0,0,.4);
}
*{box-sizing:border-box}
[hidden]{display:none !important}
html,body{margin:0}
body{background:var(--bg);color:var(--texto);font:14px/1.45 "Segoe UI",system-ui,-apple-system,Roboto,Helvetica,Arial,sans-serif;-webkit-text-size-adjust:100%}
.contenedor{max-width:1280px;margin:0 auto;padding:0 16px}
header.cab{padding:18px 0 10px;display:flex;gap:12px;align-items:flex-end;justify-content:space-between;flex-wrap:wrap}
header.cab h1{font-size:22px;margin:0;font-weight:650;letter-spacing:-.01em}
header.cab .sub{color:var(--suave);font-size:13px;margin-top:2px}
.boton{appearance:none;border:1px solid var(--borde);background:var(--panel);color:var(--texto);border-radius:8px;padding:7px 12px;font:inherit;cursor:pointer;display:inline-flex;align-items:center;gap:6px;box-shadow:var(--sombra)}
.boton:hover{border-color:var(--acento)}
.boton.primario{background:var(--acento);color:#fff;border-color:var(--acento)}
.boton.primario:hover{filter:brightness(1.08)}
.filtros{position:sticky;top:0;z-index:20;background:color-mix(in srgb,var(--bg) 92%,transparent);backdrop-filter:blur(6px);border-bottom:1px solid var(--borde);margin:0 -16px;padding:10px 16px}
.filtros .fila{display:flex;flex-wrap:wrap;gap:10px 18px;align-items:center}
.filtro{display:flex;align-items:center;gap:6px;font-size:13px;color:var(--suave)}
.filtro select,.filtro input[type=date],.buscar{font:inherit;color:var(--texto);background:var(--panel);border:1px solid var(--borde);border-radius:7px;padding:5px 8px;min-height:32px}
.segmentado{display:inline-flex;border:1px solid var(--borde);border-radius:7px;overflow:hidden;background:var(--panel)}
.segmentado button{appearance:none;border:0;background:transparent;color:var(--suave);font:inherit;padding:5px 10px;cursor:pointer;min-height:32px}
.segmentado button.on{background:var(--acento);color:#fff}
.chk{display:inline-flex;align-items:center;gap:5px;cursor:pointer;color:var(--texto);user-select:none}
.chk input{accent-color:var(--acento);width:15px;height:15px;margin:0}
.punto{display:inline-block;width:10px;height:10px;border-radius:3px}
.nota-filtros{font-size:12px;color:var(--suave);margin-top:6px}
section{margin:18px 0 6px}
section > h2{font-size:16px;margin:0 0 10px;font-weight:650}
.avisos{display:flex;flex-direction:column;gap:6px;margin-top:14px}
.aviso{border-radius:8px;padding:8px 12px;border:1px solid;font-size:13px;display:flex;gap:8px;align-items:flex-start}
.aviso.mal{border-color:color-mix(in srgb,var(--mal) 45%,transparent);background:color-mix(in srgb,var(--mal) 10%,var(--panel))}
.aviso.info{border-color:color-mix(in srgb,var(--acento) 45%,transparent);background:color-mix(in srgb,var(--acento) 9%,var(--panel))}
.aviso .mini{display:block;height:5px;border-radius:3px;background:var(--borde);margin-top:5px;max-width:420px;overflow:hidden}
.aviso .mini i{display:block;height:100%;background:var(--c-sub)}
.aviso .err-item{display:block;margin-top:6px;padding-left:10px;border-left:3px solid color-mix(in srgb,var(--mal) 55%,transparent);overflow-wrap:anywhere}
.aviso .err-pie{display:block;margin-top:6px}
button.enlace{font:inherit;background:none;border:0;padding:0;color:var(--acento);text-decoration:underline;cursor:pointer}
.aviso.amarillo{border-color:color-mix(in srgb,var(--aviso) 45%,transparent);background:color-mix(in srgb,var(--aviso) 12%,var(--panel))}
.tarjetas{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}
@media (max-width:1000px){.tarjetas{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media (max-width:620px){.tarjetas{grid-template-columns:1fr}}
.tarjeta{background:var(--panel);border:1px solid var(--borde);border-radius:var(--radio);padding:14px 16px;box-shadow:var(--sombra);min-width:0}
.tarjeta h3{margin:0 0 6px;font-size:12px;font-weight:600;color:var(--suave);text-transform:uppercase;letter-spacing:.04em}
.tarjeta .grande{font-size:24px;font-weight:650;letter-spacing:-.01em;line-height:1.2}
.tarjeta .peq{font-size:12.5px;color:var(--suave)}
.tarjeta .trio{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-top:2px}
.tarjeta .trio div{min-width:0}
.tarjeta .trio b{display:block;font-size:16px;font-weight:650;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.barra-uso{height:8px;border-radius:5px;background:var(--rejilla);overflow:hidden;margin:8px 0 6px}
.barra-uso span{display:block;height:100%;background:var(--c-usado);border-radius:5px}
.lista-carpetas{display:flex;flex-direction:column;gap:5px;margin-top:2px}
.lista-carpetas div{display:flex;justify-content:space-between;align-items:baseline;gap:4px 12px;font-size:13px;flex-wrap:wrap}
.lista-carpetas .nom{font-weight:600;word-break:break-word}
.estado-ok{color:var(--ok)} .estado-mal{color:var(--mal)} .estado-av{color:var(--aviso)}
.rejilla2{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,520px),1fr));gap:12px}
.panel{background:var(--panel);border:1px solid var(--borde);border-radius:var(--radio);padding:12px 14px 10px;box-shadow:var(--sombra);min-width:0}
.panel .tit{display:flex;justify-content:space-between;align-items:baseline;gap:10px;flex-wrap:wrap;margin-bottom:4px}
.panel .tit h3{margin:0;font-size:14px;font-weight:650}
.panel .tit .peq{font-size:12px;color:var(--suave)}
.leyenda{display:flex;gap:12px;flex-wrap:wrap;font-size:12px;color:var(--suave);margin:2px 0 4px}
.leyenda span{display:inline-flex;align-items:center;gap:5px}
.grafica{position:relative;width:100%;min-height:120px}
.grafica svg{display:block;width:100%;overflow:visible}
.grafica .vacio{height:180px;display:flex;align-items:center;justify-content:center;color:var(--suave);font-size:13px;border:1px dashed var(--borde);border-radius:8px}
.tooltip{position:absolute;pointer-events:none;background:var(--panel);color:var(--texto);border:1px solid var(--borde);border-radius:8px;padding:7px 9px;font-size:12px;box-shadow:0 4px 14px rgba(0,0,0,.18);white-space:nowrap;z-index:5;display:none}
.tooltip b{font-weight:650}
.tooltip .t-fila{display:flex;align-items:center;gap:6px}
.eje text{fill:var(--suave);font-size:11px}
.eje line,.eje path{stroke:var(--rejilla)}
.pestanas{display:flex;gap:4px;flex-wrap:wrap;border-bottom:1px solid var(--borde);margin-bottom:10px}
.pestanas button{appearance:none;border:0;background:transparent;color:var(--suave);font:inherit;padding:8px 12px;cursor:pointer;border-bottom:2px solid transparent;margin-bottom:-1px}
.pestanas button.on{color:var(--texto);border-bottom-color:var(--acento);font-weight:600}
.barra-tabla{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:8px}
.buscar{min-width:min(100%,280px)}
.cuenta-filas{font-size:12.5px;color:var(--suave)}
.tabla-cont{overflow-x:auto;border:1px solid var(--borde);border-radius:8px}
table{border-collapse:collapse;width:100%;font-size:13px}
th,td{padding:7px 10px;text-align:left;border-bottom:1px solid var(--rejilla);white-space:nowrap}
th{position:sticky;top:0;background:var(--panel);font-weight:600;color:var(--suave);cursor:pointer;user-select:none}
th:hover{color:var(--texto)}
th.num,td.num{text-align:right;font-variant-numeric:tabular-nums}
td.nombre{white-space:normal;min-width:220px;word-break:break-word}
tbody tr:hover{background:color-mix(in srgb,var(--acento) 6%,transparent)}
.etq{display:inline-block;padding:1px 7px;border-radius:999px;font-size:11.5px;font-weight:600;border:1px solid}
.etq.ok{color:var(--ok);border-color:color-mix(in srgb,var(--ok) 40%,transparent)}
.etq.av{color:var(--aviso);border-color:color-mix(in srgb,var(--aviso) 40%,transparent)}
.etq.mal{color:var(--mal);border-color:color-mix(in srgb,var(--mal) 40%,transparent)}
.etq.gris{color:var(--suave);border-color:var(--borde)}
.etq.info{color:var(--info);border-color:color-mix(in srgb,var(--info) 40%,transparent)}
.mas{margin-top:8px}
.vistas{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.vistas label{display:inline-flex;align-items:center;gap:8px;color:var(--suave)}
.vistas select{font:inherit;font-weight:650;color:var(--texto);background:var(--panel);border:2px solid var(--acento);border-radius:8px;padding:6px 10px;min-height:38px;max-width:min(80vw,320px)}
#f-carpeta{max-width:min(70vw,360px)}
.tit .der{display:inline-flex;align-items:center;gap:8px;flex-wrap:wrap}
.sel-eq{font:inherit;font-size:12px;color:var(--texto);background:var(--panel);border:1px solid var(--borde);border-radius:7px;padding:3px 6px;min-height:28px;max-width:min(60vw,210px)}
.desglose{margin-top:8px;padding-top:6px;border-top:1px solid var(--borde)}
.desglose .eq-nom{font-size:12px;color:var(--suave);margin-top:5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.desglose .eq-nom:first-child{margin-top:0}
.tarjeta .desglose .trio{margin-top:0}
.tarjeta .desglose .trio b{font-size:13px;font-weight:600}
.vistas .peq{color:var(--suave);font-size:12px}
.eq-punto{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:5px;vertical-align:baseline}
.lista-carpetas .eq-cab{display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;font-weight:650;margin-top:8px;padding-top:6px;border-top:1px solid var(--borde)}
.lista-carpetas .eq-cab:first-child{margin-top:0;padding-top:0;border-top:0}
.lista-carpetas .eq-fila{padding-left:16px}
.enlaces-log{font-weight:400;font-size:12px;white-space:nowrap}
.enlaces-log a,.aviso a{color:var(--acento)}
footer{color:var(--suave);font-size:12px;padding:18px 0 28px;line-height:1.6}
.sin-datos{background:var(--panel);border:1px solid var(--borde);border-radius:var(--radio);padding:24px;margin-top:20px}
@media (max-width:640px){
  .filtros{position:static;backdrop-filter:none}
  header.cab h1{font-size:19px}
  .tarjeta .grande{font-size:21px}
  .filtros .fila{gap:8px 12px}
}
</style>
</head>
<body>
<div class="contenedor">
  <header class="cab">
    <div>
      <h1>Estadísticas · sync_pcloud</h1>
      <div class="sub" id="generado"></div>
    </div>
    <div class="vistas" id="vistas" hidden>
      <label>Ver <select id="f-vista" autocomplete="off" title="Todos los equipos sumados, o solo uno"></select></label>
      <span class="peq" id="vista-info"></span>
    </div>
    <button class="boton primario" id="exportar" type="button" title="Descarga un .xlsx con lo que estás viendo">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M12 3v12m0 0 4-4m-4 4-4-4M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/></svg>
      Exportar a Excel
    </button>
  </header>

  <div class="filtros">
    <div class="fila">
      <label class="filtro">Carpeta <select id="f-carpeta"></select></label>
      <label class="filtro">Periodo
        <select id="f-periodo">
          <option value="7">Últimos 7 días</option>
          <option value="30">Últimos 30 días</option>
          <option value="90">Últimos 90 días</option>
          <option value="365">Último año</option>
          <option value="todo">Todo</option>
          <option value="rango">Entre fechas…</option>
        </select>
      </label>
      <span class="filtro" id="f-rango" hidden>
        <input type="date" id="f-desde" aria-label="Desde"> – <input type="date" id="f-hasta" aria-label="Hasta">
      </span>
      <span class="filtro">Velocidad
        <span class="segmentado" id="f-unidad">
          <button type="button" data-u="Mbps">Mbps</button><button type="button" data-u="MBs">MB/s</button>
        </span>
      </span>
      <span class="filtro" id="f-series">
        <label class="chk"><input type="checkbox" data-s="media"><span class="punto" style="background:var(--c-sub)"></span>Subida media</label>
        <label class="chk"><input type="checkbox" data-s="pico"><span class="punto" style="background:var(--c-pico)"></span>Pico</label>
        <label class="chk"><input type="checkbox" data-s="bajada"><span class="punto" style="background:var(--c-baj)"></span>Bajada</label>
      </span>
    </div>
    <div class="nota-filtros" id="nota-filtros"></div>
  </div>

  <div id="avisos" class="avisos"></div>

  <div id="contenido">
    <section>
      <h2>Resumen</h2>
      <div class="tarjetas" id="tarjetas"></div>
    </section>

    <section>
      <h2>Volumen subido y borrado</h2>
      <div class="rejilla2">
        <div class="panel"><div class="tit"><h3>Por día</h3><span class="der"><span class="peq">últimos 30 días</span><select class="sel-eq" data-g="dia" autocomplete="off" aria-label="Equipo de la gráfica por día" hidden></select></span></div>
          <div class="leyenda"><span><i class="punto" style="background:var(--c-sub)"></i>Subido</span><span><i class="punto" style="background:var(--c-bor)"></i>Borrado</span></div>
          <div class="grafica" id="g-dia"></div></div>
        <div class="panel"><div class="tit"><h3>Por mes</h3><span class="der"><span class="peq">todo el historial</span><select class="sel-eq" data-g="mes" autocomplete="off" aria-label="Equipo de la gráfica por mes" hidden></select></span></div>
          <div class="leyenda"><span><i class="punto" style="background:var(--c-sub)"></i>Subido</span><span><i class="punto" style="background:var(--c-bor)"></i>Borrado</span><span><i class="punto" style="background:var(--c-acum);height:3px"></i>Subido acumulado (eje derecho)</span></div>
          <div class="grafica" id="g-mes"></div></div>
        <div class="panel"><div class="tit"><h3>Por año</h3><span class="der"><span class="peq">todo el historial</span><select class="sel-eq" data-g="anio" autocomplete="off" aria-label="Equipo de la gráfica por año" hidden></select></span></div>
          <div class="leyenda"><span><i class="punto" style="background:var(--c-sub)"></i>Subido</span><span><i class="punto" style="background:var(--c-bor)"></i>Borrado</span></div>
          <div class="grafica" id="g-anio"></div></div>
        <div class="panel"><div class="tit"><h3>Espacio usado en la cuenta</h3><span class="peq">toda la cuenta · periodo elegido</span></div>
          <div class="leyenda"><span><i class="punto" style="background:var(--c-usado)"></i>Usado</span><span><i class="punto" style="background:var(--c-total);height:3px"></i>Capacidad</span></div>
          <div class="grafica" id="g-cuenta"></div></div>
      </div>
    </section>

    <section>
      <h2>Velocidades</h2>
      <div class="rejilla2">
        <div class="panel" style="grid-column:1/-1"><div class="tit"><h3>Por ejecución</h3><span class="peq" id="peq-vel"></span></div>
          <div class="leyenda" id="ley-vel"></div>
          <div class="grafica" id="g-vel"></div></div>
        <div class="panel" style="grid-column:1/-1"><div class="tit"><h3>Minuto a minuto</h3>
            <label class="filtro">Ejecución <select id="f-ejec" style="max-width:min(70vw,460px)"></select></label></div>
          <div class="leyenda"><span><i class="punto" style="background:var(--c-sub)"></i>Velocidad de cada minuto</span><span><i class="punto" style="background:var(--c-acum);height:3px"></i>Media</span></div>
          <div class="grafica" id="g-minuto"></div></div>
        <div class="panel"><div class="tit"><h3>Según la hora del día</h3><span class="peq">media de subida · periodo elegido</span></div>
          <div class="grafica" id="g-hora"></div></div>
        <div class="panel"><div class="tit"><h3>Según el día de la semana</h3><span class="peq">media de subida · periodo elegido</span></div>
          <div class="grafica" id="g-semana"></div></div>
      </div>
    </section>

    <section>
      <h2>Detalle</h2>
      <div class="panel">
        <div class="pestanas" id="pestanas">
          <button type="button" data-t="subidos">Ficheros subidos</button>
          <button type="button" data-t="borrados">Borrados</button>
          <button type="button" data-t="ejecuciones">Ejecuciones</button>
          <button type="button" data-t="errores">Errores</button>
          <button type="button" data-t="bajadas">Tests de bajada</button>
        </div>
        <div class="barra-tabla">
          <input class="buscar" id="buscar" type="search" placeholder="Buscar por nombre, carpeta o resultado…">
          <span class="cuenta-filas" id="cuenta-filas"></span>
        </div>
        <div class="tabla-cont"><table id="tabla"></table></div>
        <button class="boton mas" id="mas" type="button" hidden>Mostrar 25 más</button>
      </div>
    </section>
  </div>

  <footer id="pie"></footer>
</div>

<script>
"use strict";
const D = /*__DATOS__*/null;

/* ======================== utilidades ======================== */
const $ = s => document.querySelector(s);
const NF = (d) => new Intl.NumberFormat("es-ES", {minimumFractionDigits: d, maximumFractionDigits: d});
const nf0 = NF(0), nf1 = NF(1), nf2 = NF(2);
const UNI = ["B", "KB", "MB", "GB", "TB", "PB", "EB"];
function fmtBytes(b) {
  if (b == null || isNaN(b)) return "–";
  let i = 0, v = Math.abs(b);
  while (v >= 1024 && i < UNI.length - 1) { v /= 1024; i++; }
  if (b < 0) v = -v;
  return (i === 0 ? nf0.format(v) : (Math.abs(v) < 10 ? nf2 : Math.abs(v) < 100 ? nf1 : nf0).format(v)) + " " + UNI[i];
}
function velVal(bps) { return estado.unidad === "Mbps" ? bps * 8 / 1e6 : bps / 1048576; }
function velUni() { return estado.unidad === "Mbps" ? "Mbps" : "MB/s"; }
function fmtVel(bps) {
  if (bps == null || isNaN(bps) || bps <= 0) return "–";
  const v = velVal(bps);
  return (v < 10 ? nf2 : v < 100 ? nf1 : nf0).format(v) + " " + velUni();
}
function fmtNumEje(v) { return (Math.abs(v) < 10 && v % 1 ? nf1 : nf0).format(v); }
function fmtDur(s) {
  if (s == null || isNaN(s)) return "–";
  s = Math.round(s);
  if (s < 90) return s + " s";
  if (s < 5400) return Math.round(s / 60) + " min";
  if (s < 172800) return Math.floor(s / 3600) + " h " + String(Math.floor(s % 3600 / 60)).padStart(2, "0") + " min";
  return Math.floor(s / 86400) + " d " + Math.floor(s % 86400 / 3600) + " h";
}
const MESES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"];
const DIAS_SEM = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"];
const p2 = n => String(n).padStart(2, "0");
function fmtFechaHora(ts) { const d = new Date(ts * 1000); return `${p2(d.getDate())}/${p2(d.getMonth() + 1)}/${d.getFullYear()} ${p2(d.getHours())}:${p2(d.getMinutes())}`; }
function fmtFechaCorta(ts) { const d = new Date(ts * 1000); return `${d.getDate()} ${MESES[d.getMonth()]} ${p2(d.getHours())}:${p2(d.getMinutes())}`; }
function isoDia(d) { return `${d.getFullYear()}-${p2(d.getMonth() + 1)}-${p2(d.getDate())}`; }
function diaDeIso(s) { const [y, m, d] = s.split("-").map(Number); return new Date(y, m - 1, d); }
function fmtDiaIso(s, conAnio) { const d = diaDeIso(s); return `${d.getDate()} ${MESES[d.getMonth()]}` + (conAnio ? " " + d.getFullYear() : ""); }
function fmtMes(s) { const [y, m] = s.split("-").map(Number); return `${MESES[m - 1]} ${y}`; }
function fmtHace(ts) {
  const s = Date.now() / 1000 - ts;
  if (s < 60) return "hace un momento";
  if (s < 3600) return `hace ${Math.round(s / 60)} min`;
  if (s < 86400 * 2) return `hace ${fmtDur(s)}`;
  return `hace ${Math.round(s / 86400)} días`;
}
function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;"}[c])); }
function css(v) { return getComputedStyle(document.documentElement).getPropertyValue(v).trim(); }

const ETQ = {
  OK: ["OK", "ok"], OK_PENDIENTES: ["OK con pendientes", "av"], ERRORES: ["Con errores", "mal"],
  ABORTADO: ["Abortado", "mal"], ERROR: ["Error", "mal"], CORTADA: ["Cortada", "gris"],
  EN_USO: ["En uso", "av"], FALLO: ["Fallo", "mal"], EN_CURSO: ["En curso", "info"]
};
function etiqueta(r) { const e = ETQ[r] || [r || "–", "gris"]; return `<span class="etq ${e[1]}">${esc(e[0])}</span>`; }

/* ======================== estado de la vista ======================== */
const CLAVE = "sync_pcloud_estadisticas_vista_v1";
const estado = {carpeta: "", periodo: "30", desde: "", hasta: "", unidad: "Mbps",
  series: {media: true, pico: true, bajada: true}, tab: "subidos", buscar: "", orden: {}, limite: 25, ejec: ""};
try { Object.assign(estado, JSON.parse(localStorage.getItem(CLAVE) || "{}")); } catch (e) { /* sin almacenamiento */ }
estado.limite = 25; estado.buscar = "";
estado.unidad = "Mbps";                 // al abrir, siempre Mbps (como GENERAL): no se recuerda
function guardarVista() {
  try {
    const {carpeta, periodo, desde, hasta, series, tab, orden} = estado;
    localStorage.setItem(CLAVE, JSON.stringify({carpeta, periodo, desde, hasta, series, tab, orden}));
  } catch (e) { /* nada */ }
}

/* ======================== datos ======================== */
const AHORA = Date.now() / 1000;
const datos = (D && typeof D === "object") ? D : null;
// Un equipo (solo local) o varios (estadísticas en la nube). Informes antiguos: un solo bloque de datos.
const EQUIPOS = !datos ? [] : (datos.equipos || [{cod: "local", nombre: "", propio: true, version: datos.version, actualizado: datos.generado, datos}]);
(() => { const vistos = {}; EQUIPOS.forEach(e => { const b = e.nombre || "Este equipo"; vistos[b] = (vistos[b] || 0) + 1; e.nom = vistos[b] > 1 ? `${b} (${vistos[b]})` : b; }); })();
const PROPIO = EQUIPOS.find(e => e.propio) || EQUIPOS[0];
const MULTI = !!(datos && datos.multi);
const VARIOS = MULTI && EQUIPOS.length > 1;
const COLORES_EQ = ["#2f7ed8", "#f28e2b", "#16a37b", "#8b5cf6", "#d64545", "#17becf", "#9c6b4e", "#e377c2"];
const colorEq = i => COLORES_EQ[i % COLORES_EQ.length];
let vista = "general";                 // al abrir, siempre GENERAL; si no, la posición de un equipo en EQUIPOS ("0", "1"...)
const eqVista = () => vista === "general" ? null : EQUIPOS[Number(vista)];
const VOL = {dia: "", mes: "", anio: ""};   // equipo de cada gráfica de volumen ("" = todos); no se recuerda
const nomEq = eq => eq.nom + (eq.propio ? " (este equipo)" : "");
let EQV = [], EJ = [], FI = [], MU = [], BA = [], PR = [], DI = [], CU = [], ES = [], CARPETAS = [], MARCHA = new Map();
const SIN_SENAL = 12 * 3600;            // más de esto sin saber de un equipo: apagado, cortado o parado
let EJ_POR_ID = new Map();
const porEquipo = () => EQV.length > 1;
function cargarVista() {
  EQV = !VARIOS ? [PROPIO] : vista === "general" ? EQUIPOS.slice() : [eqVista()];
  const pref = EQV.length > 1;
  EJ = []; FI = []; MU = []; BA = []; PR = []; DI = []; ES = [];
  const cuenta = new Map();
  EQV.forEach(eq => {
    const d = eq.datos, k = eq.cod + ":", eqi = EQUIPOS.indexOf(eq), P = c => pref ? `${eq.nom} · ${c}` : c;
    const b = c => ({carpeta: P(c), carpetaSola: c, eq: eq.nom, eqi});
    d.ejecuciones.forEach(r => EJ.push(Object.assign(b(r[3]), {id: k + r[0], ts: r[1], fin: r[2], sub: r[4], subN: r[5], bor: r[6], borN: r[7],
      env: r[8], seg: r[9], pico: r[10], par: r[11], pend: r[12], err: r[13], res: r[14] || (r[2] ? "–" : "EN_CURSO"), motivo: r[15] || ""})));
    d.ficheros.forEach(r => FI.push(Object.assign(b(r[2]), {ts: r[0], ej: k + r[1], nombre: r[3], accion: r[4], bytes: r[5], n: r[6], seg: r[7], pico: r[8], int: r[9], res: r[10]})));
    d.muestras.forEach(r => MU.push({ts: r[0], ej: k + r[1], bytes: r[2], seg: r[3], act: r[4], eqi}));
    (d.problemas || []).forEach(r => PR.push(Object.assign(b(r[2]), {ts: r[0], ej: k + r[1], pasada: r[3], que: r[4], nombre: r[5], bytes: r[6], det: r[7]})));
    d.bajadas.forEach(r => BA.push(Object.assign(b(r[2]), {ts: r[0], ej: k + r[1], nombre: r[3], bytes: r[4], seg: r[5], res: r[6], det: r[7]})));
    d.dia.forEach(r => DI.push(Object.assign(b(r[1]), {fecha: r[0], sub: r[2], subN: r[3], bor: r[4], borN: r[5]})));
    d.estado.forEach(r => ES.push(Object.assign(b(r[0]), {remota: r[1], ts: r[2], res: r[3], tsOk: r[4], motivo: r[5] || ""})));
  });
  // Es la misma cuenta para todos: se mire el equipo que se mire, una sola lectura por día (la más reciente).
  EQUIPOS.forEach(eq => eq.datos.cuenta.forEach(r => { const a = cuenta.get(r[0]); if (!a || r[1] > a.ts) cuenta.set(r[0], {fecha: r[0], ts: r[1], usado: r[2], total: r[3]}); }));
  const porTs = (a, b) => a.ts - b.ts;
  EJ.sort(porTs); FI.sort(porTs); MU.sort(porTs); BA.sort(porTs);
  DI.sort((a, b) => a.fecha < b.fecha ? -1 : a.fecha > b.fecha ? 1 : 0);
  ES.sort((a, b) => a.carpeta.localeCompare(b.carpeta, "es"));
  CU = [...cuenta.values()].sort(porTs);
  EJ_POR_ID = new Map(EJ.map(e => [e.id, e]));
  // Lo que está en marcha ahora: la última ejecución sin terminar de cada equipo.
  MARCHA = new Map();
  EQV.forEach(eq => {
    const eqi = EQUIPOS.indexOf(eq), e = EJ.filter(x => x.eqi === eqi && x.res === "EN_CURSO").slice(-1)[0];
    if (!e) return;
    const a = (eq.datos.avance || []).find(x => eq.cod + ":" + x[0] === e.id), senal = Math.max(eq.senal || 0, a ? a[1] : 0, e.ts);
    MARCHA.set(eqi, {eqi, carpeta: e.carpeta, carpetaSola: e.carpetaSola, ts: e.ts, senal, viva: AHORA - senal <= SIN_SENAL,
      av: a ? {ts: a[1], ini: a[2], hecho: a[3], total: a[4], listos: a[5], n: a[6], quedan: a[7], pct: a[4] ? Math.min(100, 100 * a[3] / a[4]) : 0} : null});
  });
  // Errores fichero a fichero. Las ejecuciones de antes de la 2.20 no guardaban el
  // porqué: de esas se saca al menos qué ficheros fallaron y no se llegaron a subir.
  const conPr = new Set(PR.map(p => p.ej)), okEj = new Set(FI.filter(f => f.res === "OK").map(f => f.ej + "|" + f.nombre)), vistos = new Set();
  FI.forEach(f => {
    const id = f.ej + "|" + f.nombre;
    if (f.res !== "ERROR" || conPr.has(f.ej) || okEj.has(id) || vistos.has(id)) return;
    vistos.add(id);
    PR.push(Object.assign({}, f, {pasada: 0, que: "SUBIR", det: "sin detalle: es de una versión anterior a la 2.20 (míralo en el log)"}));
  });
  PR.sort((a, b) => a.ts - b.ts);
  const cs = new Set();
  [ES, DI, EJ].forEach(a => a.forEach(x => x.carpeta && cs.add(x.carpeta)));
  CARPETAS = [...cs].sort((a, b) => a.localeCompare(b, "es"));
}
const ENL = (datos && datos.enlaces) || {};
const MIN_SEG_MEDIDA = 1;               // un test de bajada más corto no da una velocidad fiable
const medible = b => b.res === "OK" && b.seg >= MIN_SEG_MEDIDA;
function enlacesLog(eq) {
  const a = [];
  if (MULTI && ENL.nube_carpeta) a.push(`<a href="https://my.pcloud.com/#page=filemanager&folder=${encodeURIComponent(ENL.nube_carpeta)}" target="_blank" rel="noopener" title="Abre en la web de pCloud la carpeta con los logs de cada equipo (${esc(eq.cod)}_….log.txt)">Ver log en pCloud</a>`);
  if (eq.propio && ENL.log_local) a.push(`<a href="${esc(ENL.log_local)}" target="_blank" title="sync_pcloud.log de este equipo">Ver log local</a>`);
  return a.join(" · ");
}
function cmpVersion(a, b) {
  const pa = String(a || "0").split(".").map(Number), pb = String(b || "0").split(".").map(Number);
  for (let i = 0; i < Math.max(pa.length, pb.length); i++) { const d = (pa[i] || 0) - (pb[i] || 0); if (d) return d; }
  return 0;
}
const deCarpeta = c => !estado.carpeta || c === estado.carpeta;

function rango() {
  if (estado.periodo === "todo") {
    let min = AHORA;
    [EJ, FI, MU, BA, CU].forEach(a => { if (a.length) min = Math.min(min, a[0].ts); });
    return [min - 60, AHORA + 60];
  }
  if (estado.periodo === "rango") {
    const d = estado.desde ? diaDeIso(estado.desde).getTime() / 1000 : AHORA - 30 * 86400;
    const h = estado.hasta ? diaDeIso(estado.hasta).getTime() / 1000 + 86400 : AHORA + 60;
    return [Math.min(d, h), Math.max(d, h)];
  }
  const dias = Number(estado.periodo) || 30;
  return [AHORA - dias * 86400, AHORA + 60];
}
const enRango = (ts, r) => ts >= r[0] && ts <= r[1];
function textoPeriodo() {
  const sel = $("#f-periodo");
  if (estado.periodo === "rango") return `del ${estado.desde || "…"} al ${estado.hasta || "…"}`;
  return sel.options[sel.selectedIndex].text.toLowerCase();
}

/* ======================== gráficas (SVG propio) ======================== */
const NS = "http://www.w3.org/2000/svg";
function el(tag, at, padre) {
  const e = document.createElementNS(NS, tag);
  for (const k in at) e.setAttribute(k, at[k]);
  if (padre) padre.appendChild(e);
  return e;
}
function escalaBonita(max, n) {
  if (!(max > 0)) return {max: 1, paso: 0.25};
  const bruto = max / (n || 4), pot = Math.pow(10, Math.floor(Math.log10(bruto)));
  const f = bruto / pot, paso = (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * pot;
  return {max: Math.ceil(max / paso - 1e-9) * paso, paso};
}
function pasoBonito(bruto) {
  if (!(bruto > 0)) return 1;
  const pot = Math.pow(10, Math.floor(Math.log10(bruto))), f = bruto / pot;
  return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * pot;
}
function escalaN(max, n) { const paso = pasoBonito((max > 0 ? max : 1) / n); return {max: paso * n, paso}; }
function escalaBytesN(max, n) {
  let i = 0, v = max;
  while (v >= 1024 && i < UNI.length - 1) { v /= 1024; i++; }
  const e = escalaN(v, n), f = Math.pow(1024, i);
  return {max: e.max * f, paso: e.paso * f, fmt: x => fmtNumEje(x / f) + " " + UNI[i]};
}
function escalaBytes(max) {
  // ejes de volumen: en la unidad que toque (GB, TB...)
  let i = 0, v = max;
  while (v >= 1024 && i < UNI.length - 1) { v /= 1024; i++; }
  const e = escalaBonita(v, 4), f = Math.pow(1024, i);
  return {max: e.max * f, paso: e.paso * f, fmt: x => fmtNumEje(x / f) + " " + UNI[i]};
}
function vacio(cont, texto) { cont.innerHTML = `<div class="vacio">${esc(texto || "Sin datos en este periodo")}</div>`; }
function tooltip(cont) {
  let t = cont.querySelector(".tooltip");
  if (!t) { t = document.createElement("div"); t.className = "tooltip"; cont.appendChild(t); }
  return {
    mostrar(html, x, y) {
      t.innerHTML = html; t.style.display = "block";
      const w = t.offsetWidth, h = t.offsetHeight, W = cont.clientWidth;
      let left = x + 14; if (left + w > W) left = Math.max(0, x - w - 14);
      t.style.left = left + "px"; t.style.top = Math.max(0, y - h - 8) + "px";
    },
    ocultar() { t.style.display = "none"; }
  };
}
function filaTip(color, nombre, valor) {
  return `<div class="t-fila"><span class="punto" style="background:${color}"></span>${esc(nombre)}: <b>${valor}</b></div>`;
}

/* Gráfica por categorías: barras agrupadas y, opcionalmente, una línea en el eje derecho. */
function graficaCategorias(cont, cfg) {
  cont.innerHTML = "";
  const W = Math.max(280, cont.clientWidth), H = cfg.alto || 240;
  const barras = cfg.series.filter(s => s.tipo !== "linea"), lineas = cfg.series.filter(s => s.tipo === "linea");
  const n = cfg.cats.length;
  if (!n || !cfg.series.some(s => s.vals.some(v => v > 0))) return vacio(cont, cfg.vacio);
  const maxL = Math.max(0, ...barras.flatMap(s => s.vals)), maxR = Math.max(0, ...lineas.flatMap(s => s.vals));
  const eL = cfg.escala ? cfg.escala(maxL) : escalaBytes(maxL);
  const ticksL = []; for (let v = 0; v <= eL.max + 1e-9; v += eL.paso) ticksL.push(v);
  const eR = lineas.length ? (cfg.escalaR || escalaBytesN)(maxR, ticksL.length - 1) : null;
  const etL = ticksL.map(eL.fmt), mL = Math.max(34, 8 + 6.6 * Math.max(...etL.map(s => s.length)));
  let mR = 10, etR = [];
  if (eR) { etR = ticksL.map((_, i) => eR.fmt(eR.paso * i)); mR = Math.max(34, 8 + 6.6 * Math.max(...etR.map(s => s.length))); }
  const m = {l: mL, r: mR, t: 8, b: 26}, iw = W - m.l - m.r, ih = H - m.t - m.b;
  const svg = el("svg", {viewBox: `0 0 ${W} ${H}`, height: H, role: "img", "aria-label": cfg.titulo || "gráfica"}, cont);
  const g = el("g", {class: "eje"}, svg);
  ticksL.forEach((v, i) => {
    const y = m.t + ih - ih * v / eL.max;
    el("line", {x1: m.l, x2: m.l + iw, y1: y, y2: y, "stroke-width": 1}, g);
    el("text", {x: m.l - 6, y: y + 4, "text-anchor": "end"}, g).textContent = etL[i];
    if (eR) el("text", {x: m.l + iw + 6, y: y + 4, "text-anchor": "start"}, g).textContent = etR[i];
  });
  const banda = iw / n, cada = Math.max(1, Math.ceil(n / Math.max(1, Math.floor(iw / (cfg.anchoEtq || 46)))));
  cfg.cats.forEach((c, i) => {
    if (i % cada && i !== n - 1) return;
    if (i === n - 1 && i % cada && (n - 1) % cada < cada * 0.6) return;
    el("text", {x: m.l + banda * (i + 0.5), y: H - 8, "text-anchor": "middle"}, g).textContent = c;
  });
  const gb = el("g", {}, svg), anchoGrupo = Math.min(banda * 0.78, 22 * barras.length + 6), ab = anchoGrupo / Math.max(1, barras.length);
  barras.forEach((s, j) => s.vals.forEach((v, i) => {
    if (!(v > 0)) return;
    const h = Math.max(1, ih * v / eL.max), x = m.l + banda * i + (banda - anchoGrupo) / 2 + ab * j;
    el("rect", {x: x + 0.5, y: m.t + ih - h, width: Math.max(1, ab - 1), height: h, rx: Math.min(3, ab / 3), fill: s.color}, gb);
  }));
  lineas.forEach(s => {
    const pts = s.vals.map((v, i) => [m.l + banda * (i + 0.5), m.t + ih - ih * v / eR.max]);
    el("polyline", {points: pts.map(p => p.join(",")).join(" "), fill: "none", stroke: s.color, "stroke-width": 2, "stroke-linejoin": "round"}, svg);
    if (n <= 40) pts.forEach(p => el("circle", {cx: p[0], cy: p[1], r: 2.5, fill: s.color}, svg));
  });
  const resalte = el("rect", {x: 0, y: m.t, width: banda, height: ih, fill: css("--texto"), opacity: 0, "pointer-events": "none"}, svg);
  svg.insertBefore(resalte, gb);
  const tip = tooltip(cont);
  const zona = el("rect", {x: m.l, y: m.t, width: iw, height: ih, fill: "transparent"}, svg);
  zona.addEventListener("mousemove", ev => {
    const r = svg.getBoundingClientRect(), x = (ev.clientX - r.left) * W / r.width;
    const i = Math.min(n - 1, Math.max(0, Math.floor((x - m.l) / banda)));
    resalte.setAttribute("x", m.l + banda * i); resalte.setAttribute("opacity", 0.06);
    let html = `<b>${esc(cfg.tips ? cfg.tips[i] : cfg.cats[i])}</b>`;
    cfg.series.forEach(s => { html += filaTip(s.color, s.nombre, (s.fmt || fmtBytes)(s.vals[i])); });
    if (cfg.extraTip) html += cfg.extraTip(i);
    tip.mostrar(html, ev.clientX - cont.getBoundingClientRect().left, ev.clientY - cont.getBoundingClientRect().top);
  });
  zona.addEventListener("mouseleave", () => { tip.ocultar(); resalte.setAttribute("opacity", 0); });
}

/* Gráfica temporal: líneas y/o puntos sobre un eje de tiempo. */
const PASOS_T = [3600, 3 * 3600, 6 * 3600, 12 * 3600, 86400, 2 * 86400, 7 * 86400, 14 * 86400, 30 * 86400, 91 * 86400, 182 * 86400, 365 * 86400];
function ticksTiempo(t0, t1, maxTicks) {
  const span = t1 - t0;
  let paso = PASOS_T.find(p => span / p <= maxTicks) || PASOS_T[PASOS_T.length - 1];
  const out = [];
  if (paso >= 28 * 86400) {
    const meses = Math.round(paso / (30 * 86400)) || 1, d = new Date(t0 * 1000);
    let c = new Date(d.getFullYear(), d.getMonth() + 1, 1);
    while (c.getTime() / 1000 <= t1) {
      if (c.getMonth() % meses === 0) out.push(c.getTime() / 1000);
      c = new Date(c.getFullYear(), c.getMonth() + 1, 1);
    }
  } else if (paso >= 86400) {
    const d = new Date(t0 * 1000);
    let c = new Date(d.getFullYear(), d.getMonth(), d.getDate() + 1);
    const salto = paso / 86400;
    while (c.getTime() / 1000 <= t1) { out.push(c.getTime() / 1000); c = new Date(c.getFullYear(), c.getMonth(), c.getDate() + salto); }
  } else {
    const d = new Date(t0 * 1000), h = paso / 3600;
    let c = new Date(d.getFullYear(), d.getMonth(), d.getDate(), Math.ceil((d.getHours() + d.getMinutes() / 60) / h) * h);
    while (c.getTime() / 1000 <= t1) { out.push(c.getTime() / 1000); c = new Date(c.getTime() + paso * 1000); }
  }
  return {ticks: out, paso};
}
function etqTiempo(ts, paso) {
  const d = new Date(ts * 1000);
  if (paso >= 28 * 86400) return d.getMonth() === 0 ? String(d.getFullYear()) : MESES[d.getMonth()] + (paso >= 182 * 86400 ? " " + String(d.getFullYear()).slice(2) : "");
  if (paso >= 86400) return `${d.getDate()} ${MESES[d.getMonth()]}`;
  return d.getHours() === 0 ? `${d.getDate()} ${MESES[d.getMonth()]}` : `${p2(d.getHours())}:00`;
}
function graficaTiempo(cont, cfg) {
  cont.innerHTML = "";
  const series = cfg.series.filter(s => s.pts.length);
  if (!series.length) return vacio(cont, cfg.vacio);
  const W = Math.max(280, cont.clientWidth), H = cfg.alto || 260;
  let t0 = cfg.t0, t1 = cfg.t1;
  const todos = series.flatMap(s => s.pts);
  if (t0 == null) t0 = Math.min(...todos.map(p => p[0]));
  if (t1 == null) t1 = Math.max(...todos.map(p => p[0]));
  if (t1 - t0 < 3600) { const c = (t0 + t1) / 2; t0 = c - 1800; t1 = c + 1800; }
  const izq = series.filter(s => s.eje !== "d"), der = series.filter(s => s.eje === "d");
  const maxV = Math.max(0, ...izq.flatMap(s => s.pts.map(p => p[1])), ...(cfg.lineasH || []).map(l => l.v));
  const e = cfg.escala ? cfg.escala(maxV) : escalaBonita(maxV, 4);
  const fmtY = cfg.fmtEje || fmtNumEje;
  const ticksY = []; for (let v = 0; v <= e.max + 1e-9; v += e.paso) ticksY.push(v);
  const etY = ticksY.map(v => fmtY(v));
  const eD = der.length ? escalaN(Math.max(0, ...der.flatMap(s => s.pts.map(p => p[1]))), ticksY.length - 1) : null;
  const etD = eD ? ticksY.map((_, i) => fmtY(eD.paso * i)) : [];
  const hayTit = !!(cfg.tituloIzq || cfg.tituloDer);
  const m = {l: Math.max(34, 8 + 6.6 * Math.max(...etY.map(s => s.length))), r: eD ? Math.max(34, 8 + 6.6 * Math.max(...etD.map(s => s.length))) : 12,
    t: hayTit ? 22 : 10, b: 26};
  const iw = W - m.l - m.r, ih = H - m.t - m.b;
  const X = t => m.l + iw * (t - t0) / (t1 - t0), Y = v => m.t + ih - ih * v / e.max, YD = v => m.t + ih - ih * v / eD.max;
  const Ys = s => (s.eje === "d" ? YD : Y);
  const svg = el("svg", {viewBox: `0 0 ${W} ${H}`, height: H, role: "img", "aria-label": cfg.titulo || "gráfica"}, cont);
  const g = el("g", {class: "eje"}, svg);
  ticksY.forEach((v, i) => {
    el("line", {x1: m.l, x2: m.l + iw, y1: Y(v), y2: Y(v), "stroke-width": 1}, g);
    el("text", {x: m.l - 6, y: Y(v) + 4, "text-anchor": "end", style: cfg.colorIzq ? `fill:${cfg.colorIzq}` : ""}, g).textContent = etY[i];
    if (eD) el("text", {x: m.l + iw + 6, y: Y(v) + 4, "text-anchor": "start", style: cfg.colorDer ? `fill:${cfg.colorDer}` : ""}, g).textContent = etD[i];
  });
  if (cfg.tituloIzq) el("text", {x: m.l - 6, y: 11, "text-anchor": "start", style: `font-weight:600;${cfg.colorIzq ? "fill:" + cfg.colorIzq : ""}`}, g).textContent = cfg.tituloIzq;
  if (cfg.tituloDer && eD) el("text", {x: m.l + iw + 6, y: 11, "text-anchor": "end", style: `font-weight:600;${cfg.colorDer ? "fill:" + cfg.colorDer : ""}`}, g).textContent = cfg.tituloDer;
  const tt = ticksTiempo(t0, t1, Math.max(2, Math.floor(iw / 70)));
  tt.ticks.forEach(t => {
    el("line", {x1: X(t), x2: X(t), y1: m.t + ih, y2: m.t + ih + 4, "stroke-width": 1}, g);
    el("text", {x: X(t), y: H - 8, "text-anchor": "middle"}, g).textContent = etqTiempo(t, tt.paso);
  });
  (cfg.lineasH || []).forEach(l => {
    el("line", {x1: m.l, x2: m.l + iw, y1: Y(l.v), y2: Y(l.v), stroke: l.color, "stroke-width": 1.5, "stroke-dasharray": "5 4"}, svg);
  });
  series.forEach(s => {
    const pts = s.pts.slice().sort((a, b) => a[0] - b[0]), Y = Ys(s);
    if (s.tipo !== "puntos") {
      let d = "", corte = s.corte || Infinity, prev = null;
      pts.forEach(p => {
        const x = X(p[0]).toFixed(1), y = Y(p[1]).toFixed(1);
        d += (prev == null || p[0] - prev > corte ? "M" : "L") + x + "," + y;
        prev = p[0];
      });
      if (s.area) {
        el("path", {d: d + `L${X(pts[pts.length - 1][0]).toFixed(1)},${Y(0)}L${X(pts[0][0]).toFixed(1)},${Y(0)}Z`, fill: s.color, opacity: 0.12, stroke: "none"}, svg);
      }
      el("path", {d, fill: "none", stroke: s.color, "stroke-width": s.grosor || 2, "stroke-linejoin": "round", "stroke-dasharray": s.dash || ""}, svg);
    }
    if (s.tipo === "puntos" || (s.puntos && pts.length <= 120)) {
      pts.forEach(p => el("circle", {cx: X(p[0]), cy: Y(p[1]), r: s.tipo === "puntos" ? 3.2 : 2.4, fill: s.color, opacity: 0.9}, svg));
    }
  });
  const guia = el("line", {x1: 0, x2: 0, y1: m.t, y2: m.t + ih, stroke: css("--suave"), "stroke-width": 1, "stroke-dasharray": "3 3", opacity: 0}, svg);
  const marca = el("circle", {r: 5, fill: "none", "stroke-width": 2, opacity: 0}, svg);
  const tip = tooltip(cont);
  const zona = el("rect", {x: m.l, y: m.t, width: iw, height: ih, fill: "transparent"}, svg);
  zona.addEventListener("mousemove", ev => {
    const r = svg.getBoundingClientRect(), x = (ev.clientX - r.left) * W / r.width, y = (ev.clientY - r.top) * H / r.height;
    let mejor = null, dm = Infinity;
    series.forEach(s => s.pts.forEach(p => {
      const dx = X(p[0]) - x, dy = (Ys(s)(p[1]) - y) * 0.35, dd = dx * dx + dy * dy;
      if (dd < dm) { dm = dd; mejor = {s, p}; }
    }));
    if (!mejor || dm > 60 * 60) { tip.ocultar(); guia.setAttribute("opacity", 0); marca.setAttribute("opacity", 0); return; }
    const px = X(mejor.p[0]), py = Ys(mejor.s)(mejor.p[1]);
    guia.setAttribute("x1", px); guia.setAttribute("x2", px); guia.setAttribute("opacity", 0.7);
    marca.setAttribute("cx", px); marca.setAttribute("cy", py); marca.setAttribute("stroke", mejor.s.color); marca.setAttribute("opacity", 1);
    const html = cfg.tip ? cfg.tip(mejor.s, mejor.p) : `<b>${fmtFechaHora(mejor.p[0])}</b>` + filaTip(mejor.s.color, mejor.s.nombre, fmtY(mejor.p[1]));
    const cr = cont.getBoundingClientRect();
    tip.mostrar(html, px * r.width / W + (r.left - cr.left), py * r.height / H + (r.top - cr.top));
  });
  zona.addEventListener("mouseleave", () => { tip.ocultar(); guia.setAttribute("opacity", 0); marca.setAttribute("opacity", 0); });
}

/* ======================== cálculos ======================== */
// eq: "" o sin poner = todos los de la vista; si no, la posición de un equipo en EQUIPOS
function diasFiltrados(eq) { return DI.filter(d => deCarpeta(d.carpeta) && (eq == null || eq === "" || d.eqi === Number(eq))); }
function sumaDias(filtro, eq) {
  let sub = 0, bor = 0, subN = 0, borN = 0;
  diasFiltrados(eq).forEach(d => { if (filtro(d.fecha)) { sub += d.sub; bor += d.bor; subN += d.subN; borN += d.borN; } });
  return {sub, bor, subN, borN};
}
function serieDias30(eq) {
  const hoy = new Date(), cats = [], tips = [], claves = [];
  for (let i = 29; i >= 0; i--) {
    const d = new Date(hoy.getFullYear(), hoy.getMonth(), hoy.getDate() - i), k = isoDia(d);
    claves.push(k); cats.push(`${d.getDate()}`); tips.push(`${DIAS_SEM[(d.getDay() + 6) % 7]} ${d.getDate()} ${MESES[d.getMonth()]} ${d.getFullYear()}`);
  }
  const m = new Map(claves.map(k => [k, {sub: 0, bor: 0, subN: 0, borN: 0}]));
  diasFiltrados(eq).forEach(d => { const x = m.get(d.fecha); if (x) { x.sub += d.sub; x.bor += d.bor; x.subN += d.subN; x.borN += d.borN; } });
  return {claves, cats, tips, vals: claves.map(k => m.get(k))};
}
function serieMeses(eq) {
  const ds = diasFiltrados(eq);
  if (!ds.length) return {claves: [], vals: []};
  const primero = ds[0].fecha.slice(0, 7), hoy = new Date();
  const claves = [];
  let [y, mo] = primero.split("-").map(Number);
  while (y < hoy.getFullYear() || (y === hoy.getFullYear() && mo <= hoy.getMonth() + 1)) {
    claves.push(`${y}-${p2(mo)}`); mo++; if (mo > 12) { mo = 1; y++; }
  }
  const m = new Map(claves.map(k => [k, {sub: 0, bor: 0, subN: 0, borN: 0}]));
  ds.forEach(d => { const x = m.get(d.fecha.slice(0, 7)); if (x) { x.sub += d.sub; x.bor += d.bor; x.subN += d.subN; x.borN += d.borN; } });
  let acum = 0;
  const vals = claves.map(k => { const v = m.get(k); acum += v.sub; return Object.assign({acum}, v); });
  return {claves, vals};
}
function serieAnios(eq) {
  const ds = diasFiltrados(eq);
  if (!ds.length) return {claves: [], vals: []};
  const y0 = Number(ds[0].fecha.slice(0, 4)), y1 = new Date().getFullYear(), claves = [];
  for (let y = y0; y <= y1; y++) claves.push(String(y));
  const m = new Map(claves.map(k => [k, {sub: 0, bor: 0, subN: 0, borN: 0}]));
  ds.forEach(d => { const x = m.get(d.fecha.slice(0, 4)); if (x) { x.sub += d.sub; x.bor += d.bor; x.subN += d.subN; x.borN += d.borN; } });
  return {claves, vals: claves.map(k => m.get(k))};
}
function ejecucionesFiltradas(r) { return EJ.filter(e => deCarpeta(e.carpeta) && enRango(e.ts, r)); }
function velMedia(e) { return e.seg > 0 ? e.env / e.seg : 0; }
function bajadasFiltradas(r) { return BA.filter(b => deCarpeta(b.carpeta) && enRango(b.ts, r)); }
function muestrasFiltradas(r) {
  return MU.filter(mu => { const e = EJ_POR_ID.get(mu.ej); return enRango(mu.ts, r) && (!estado.carpeta || (e && e.carpeta === estado.carpeta)); });
}
function previsionLlenado() {
  if (CU.length < 2) return null;
  const ult = CU[CU.length - 1], desde = ult.ts - 30 * 86400;
  const ps = CU.filter(c => c.ts >= desde);
  if (ps.length < 2) return null;
  const tm = ps.reduce((a, c) => a + c.ts, 0) / ps.length, um = ps.reduce((a, c) => a + c.usado, 0) / ps.length;
  let num = 0, den = 0;
  ps.forEach(c => { num += (c.ts - tm) * (c.usado - um); den += (c.ts - tm) * (c.ts - tm); });
  if (!den) return null;
  const pend = num / den;            // bytes por segundo
  if (pend <= 0) return {crece: false, porDia: pend * 86400};
  const faltan = (ult.total - ult.usado) / pend;
  return {crece: true, porDia: pend * 86400, ts: ult.ts + faltan};
}

/* ======================== render: avisos y tarjetas ======================== */
function renderAvisos() {
  const av = [];
  const carpetasVista = ES.filter(e => deCarpeta(e.carpeta));
  const enMarcha = [...MARCHA.values()].filter(m => m.viva);
  enMarcha.filter(m => deCarpeta(m.carpeta)).forEach(m => {
    const a = m.av, queda = a && a.quedan != null ? a.quedan - (AHORA - a.ts) : null;
    av.push(["info", `<b>${esc(m.carpeta)}</b>: ` + (a
      ? `subiendo desde hace ${fmtDur(AHORA - a.ini)} · ${fmtBytes(a.hecho)} de ${fmtBytes(a.total)} (${nf0.format(Math.floor(a.pct))} %)` +
        (a.n > 1 ? ` · ${a.listos} de ${a.n} ficheros terminados` : "") + (queda != null ? (queda > 60 ? ` · quedan unas ${fmtDur(queda)}` : " · a punto de terminar") : "")
      : `en marcha desde ${fmtHace(m.ts)} (leyendo, comparando o verificando)`) +
      ` · señal ${fmtHace(m.senal)}. ${enlacesLog(EQUIPOS[m.eqi])}` + (a ? `<span class="mini"><i style="width:${a.pct.toFixed(1)}%"></i></span>` : "")]);
  });
  carpetasVista.forEach(e => {
    const m = enMarcha.find(x => x.eqi === e.eqi);
    if (m && m.carpeta === e.carpeta) { /* se está copiando ahora mismo: no se avisa de que la copia es antigua */ }
    else if (!e.tsOk) av.push(["mal", `<b>${esc(e.carpeta)}</b>: todavía no hay ninguna copia correcta registrada.`]);
    else if (AHORA - e.tsOk > 86400) av.push(["amarillo", `<b>${esc(e.carpeta)}</b>: la última copia correcta fue ${fmtHace(e.tsOk)} (${fmtFechaHora(e.tsOk)}).` + (m ? ` Espera su turno: ese equipo está ahora con «${esc(m.carpetaSola)}».` : "")]);
    if (e.res && !["OK", "OK_PENDIENTES"].includes(e.res) && e.ts) {
      const eq = EQUIPOS[e.eqi], enl = enlacesLog(eq);
      av.push(["mal", `<b>${esc(e.carpeta)}</b>: la última ejecución (${fmtFechaHora(e.ts)}) terminó como «${esc((ETQ[e.res] || [e.res])[0])}»` +
        (e.motivo ? `: ${esc(e.motivo)}.` : ".") + " " + (enl || `Mira sync_pcloud.log${porEquipo() ? " en " + esc(eq.nom) : ""}.`) + detalleErrores(e)]);
    }
  });
  const ultB = BA.filter(b => deCarpeta(b.carpeta)).slice(-1)[0];
  if (ultB && ultB.res !== "OK") av.push(["amarillo", `El último test de bajada${porEquipo() ? " (" + esc(ultB.eq) + ")" : ""} (${fmtFechaHora(ultB.ts)}) falló: ${esc(ultB.det || "sin detalle")}. ${enlacesLog(EQUIPOS[ultB.eqi])}`]);
  EQV.filter(eq => !eq.propio).forEach(eq => {
    const m = MARCHA.get(EQUIPOS.indexOf(eq));
    if (AHORA - eq.actualizado > SIN_SENAL) av.push(["amarillo", `El equipo <b>${esc(eq.nom)}</b> no actualiza sus estadísticas desde ${eq.actualizado ? fmtHace(eq.actualizado) + " (" + fmtFechaHora(eq.actualizado) + ")" : "hace mucho"}. ${m ? `Estaba con «${esc(m.carpetaSola)}»${m.av ? ` (${nf0.format(Math.floor(m.av.pct))} % subido)` : ""} y dejó de dar señal: ¿se ha apagado o se ha cortado?` : "¿Está apagado o ha dejado de sincronizar?"} ${enlacesLog(eq)}`]);
    if (cmpVersion(eq.version, PROPIO.version) < 0) av.push(["amarillo", `El equipo <b>${esc(eq.nom)}</b> usa sync_pcloud ${esc(eq.version || "antiguo")} y este ${esc(PROPIO.version)}: conviene actualizarlo.`]);
  });
  const c = CU[CU.length - 1];
  if (c && c.total > 0 && c.usado / c.total >= 0.9) av.push([c.usado / c.total >= 0.97 ? "mal" : "amarillo", `La cuenta está al ${nf0.format(100 * c.usado / c.total)} % (${fmtBytes(c.usado)} de ${fmtBytes(c.total)}).`]);
  $("#avisos").innerHTML = av.map(a => `<div class="aviso ${a[0]}"><span>${{mal: "⛔", info: "⏳"}[a[0]] || "⚠️"}</span><span>${a[1]}</span></div>`).join("");
}
const QUE = {SUBIR: "No se pudo subir", VERIFICAR: "No se pudo verificar", COMPROBAR: "No se pudo comparar", BORRAR: "No se pudo borrar de la nube", CARPETA: "No se pudo crear la carpeta"};
const MAX_EN_AVISO = 5;
function detalleErrores(e) {
  // Los errores de la última ejecución de esa carpeta, los de su última pasada (lo que falló antes y luego fue bien, no cuenta).
  const ej = EJ.filter(x => x.carpeta === e.carpeta && x.res === e.res).slice(-1)[0];
  if (!ej || Math.abs((ej.fin || 0) - e.ts) > 5) return "";
  const todos = PR.filter(p => p.ej === ej.id), ult = Math.max(0, ...todos.map(p => p.pasada)), ps = todos.filter(p => p.pasada === ult);
  if (!ps.length) return "";
  return (ej.subN ? `<span class="err-pie">Sí se subieron bien ${nf0.format(ej.subN)} fichero(s), ${fmtBytes(ej.sub)}.</span>` : "") +
    ps.slice(0, MAX_EN_AVISO).map(p => `<span class="err-item"><b>${esc(p.nombre)}</b>${p.bytes ? " (" + fmtBytes(p.bytes) + ")" : ""}<br>${esc(QUE[p.que] || p.que)}: ${esc(p.det)}.</span>`).join("") +
    `<span class="err-pie">${ps.length > MAX_EN_AVISO ? `Y ${nf0.format(ps.length - MAX_EN_AVISO)} más. ` : ""}En la próxima ejecución se vuelve a intentar. <button type="button" class="enlace" data-errores="${esc(e.carpeta)}">Ver en la tabla de errores</button></span>`;
}
function renderTarjetas() {
  const t = [], hoy = isoDia(new Date()), mes = hoy.slice(0, 7), anio = hoy.slice(0, 4);
  // Espacio de la cuenta
  const c = CU[CU.length - 1];
  if (c) {
    const pct = c.total > 0 ? 100 * c.usado / c.total : 0, pr = previsionLlenado();
    let prev = "Aún no hay datos suficientes para una previsión.";
    if (pr && pr.crece) { const d = new Date(pr.ts * 1000); prev = `Crece ${fmtBytes(pr.porDia)}/día: se llenaría hacia <b>${MESES[d.getMonth()]} ${d.getFullYear()}</b>.`; }
    else if (pr) prev = "No ha crecido en los últimos 30 días.";
    t.push(`<div class="tarjeta"><h3>Espacio de la cuenta</h3><div class="grande">${fmtBytes(c.usado)}</div>
      <div class="peq">de ${fmtBytes(c.total)} · libre ${fmtBytes(Math.max(0, c.total - c.usado))}</div>
      <div class="barra-uso"><span style="width:${Math.min(100, pct).toFixed(1)}%;background:${pct >= 90 ? "var(--mal)" : pct >= 75 ? "var(--aviso)" : "var(--c-usado)"}"></span></div>
      <div class="peq">${nf1.format(pct)} % usado. ${prev}</div></div>`);
  } else {
    t.push(`<div class="tarjeta"><h3>Espacio de la cuenta</h3><div class="grande">–</div><div class="peq">Se registra al terminar cada ejecución.</div></div>`);
  }
  // Última copia por carpeta
  const filaCopia = (e, nombre, cls0) => {
    const bien = e.tsOk && AHORA - e.tsOk <= 86400, m = MARCHA.get(e.eqi);
    if (m && m.viva && m.carpeta === e.carpeta)
      return `<div class="${cls0 || ""}"><span class="nom" title="${esc(e.remota || "")}">${esc(nombre)}</span><span title="${e.tsOk ? "Última copia correcta: " + fmtFechaHora(e.tsOk) : "Primera copia"}">⏳ ${m.av ? "subiendo, " + nf0.format(Math.floor(m.av.pct)) + " %" : "en marcha"}${e.tsOk ? " · " + fmtHace(e.tsOk) : ""}</span></div>`;
    const cls = !e.tsOk ? "estado-mal" : bien ? "estado-ok" : "estado-av";
    return `<div class="${cls0 || ""}"><span class="nom" title="${esc(e.remota || "")}">${esc(nombre)}</span><span class="${cls}" title="${e.tsOk ? fmtFechaHora(e.tsOk) : ""}">${e.tsOk ? (bien ? "✓ " : "⚠ ") + fmtHace(e.tsOk) : "sin copia correcta"}</span></div>`;
  };
  // Una carpeta que se está subiendo por primera vez aún no tiene estado: se añade.
  const nuevas = [...MARCHA.values()].filter(m => m.viva && !ES.some(e => e.carpeta === m.carpeta));
  const visibles = ES.concat(nuevas).filter(e => deCarpeta(e.carpeta));
  // Con varios equipos: el nombre del equipo una vez y sus carpetas debajo.
  const lista = porEquipo()
    ? EQV.map(eq => { const i = EQUIPOS.indexOf(eq), es = visibles.filter(e => e.eqi === i); if (!es.length) return "";
        const enl = enlacesLog(eq);
        return `<div class="eq-cab"><span><i class="eq-punto" style="background:${colorEq(i)}"></i>${esc(eq.nom)}</span>${enl ? `<span class="enlaces-log">${enl}</span>` : ""}</div>` +
          es.map(e => filaCopia(e, e.carpetaSola, "eq-fila")).join(""); }).join("")
    : visibles.map(e => filaCopia(e, e.carpeta)).join("");
  t.push(`<div class="tarjeta"><h3>Última copia correcta</h3><div class="lista-carpetas">${lista || '<div class="peq">Todavía no hay ejecuciones registradas.</div>'}</div></div>`);
  // Subido y borrado
  const TRAMOS = [["Hoy", f => f === hoy], ["Este mes", f => f.slice(0, 7) === mes], ["Este año", f => f.slice(0, 4) === anio]];
  const sumas = eq => TRAMOS.map(([, f]) => sumaDias(f, eq));
  const total = sumas();
  // Con varios equipos a la vista, debajo del total lo de cada uno (con una carpeta elegida no: es de un solo equipo).
  const partes = porEquipo() && !estado.carpeta ? EQV.map(eq => { const i = EQUIPOS.indexOf(eq); return {eq, i, v: sumas(i)}; }) : [];
  [["Subido", "sub"], ["Borrado de la nube", "bor"]].forEach(([titulo, k]) => {
    t.push(`<div class="tarjeta"><h3>${titulo}</h3><div class="trio">` +
      TRAMOS.map(([n], x) => `<div><span class="peq">${n}</span><b>${fmtBytes(total[x][k])}</b><span class="peq">${total[x][k + "N"]} fich.</span></div>`).join("") + `</div>` +
      (partes.length ? `<div class="desglose">` + partes.map(({eq, i, v}) => `<div class="eq-nom" title="${esc(eq.nom)}"><i class="eq-punto" style="background:${colorEq(i)}"></i>${esc(eq.nom)}</div><div class="trio">` +
        v.map(x => `<div title="${x[k + "N"]} fichero(s)"><b>${fmtBytes(x[k])}</b></div>`).join("") + `</div>`).join("") + `</div>` : "") + `</div>`);
  });
  // Velocidad de subida, últimos 30 días
  const e30 = EJ.filter(e => deCarpeta(e.carpeta) && e.ts >= AHORA - 30 * 86400 && e.seg > 0);
  const bs = BA.filter(b => deCarpeta(b.carpeta));
  if (porEquipo()) {
    // Cada equipo tiene su conexión: no tiene sentido mezclar sus velocidades.
    const filas = (fn) => EQV.map(eq => { const i = EQUIPOS.indexOf(eq); return `<div><span class="nom"><i class="eq-punto" style="background:${colorEq(i)}"></i>${esc(eq.nom)}</span><span>${fn(i)}</span></div>`; }).join("");
    t.push(`<div class="tarjeta"><h3>Subida · últimos 30 días</h3><div class="lista-carpetas">${filas(i => {
      const es = e30.filter(e => e.eqi === i), env = es.reduce((a, e) => a + e.env, 0), seg = es.reduce((a, e) => a + e.seg, 0);
      return es.length ? `${fmtVel(seg ? env / seg : 0)} · pico ${fmtVel(Math.max(0, ...es.map(e => e.pico)))}` : "sin subidas";
    })}</div><div class="peq">media de cada equipo (su propia conexión)</div></div>`);
    t.push(`<div class="tarjeta"><h3>Último test de bajada</h3><div class="lista-carpetas">${filas(i => {
      const u = bs.filter(b => b.eqi === i).slice(-1)[0];
      return !u ? "–" : medible(u) ? `${fmtVel(u.bytes / u.seg)} · ${fmtHace(u.ts)}` : u.res === "OK" ? `<span title="El fichero bajó en menos de 1 s: no da una velocidad fiable">fichero demasiado pequeño para medir · ${fmtHace(u.ts)}</span>` : `<span class="estado-mal">Falló · ${fmtHace(u.ts)}</span>`;
    })}</div></div>`);
  } else {
    const env = e30.reduce((a, e) => a + e.env, 0), seg = e30.reduce((a, e) => a + e.seg, 0), pico = Math.max(0, ...e30.map(e => e.pico));
    t.push(`<div class="tarjeta"><h3>Subida · últimos 30 días</h3><div class="grande">${fmtVel(seg ? env / seg : 0)}</div>
       <div class="peq">media de ${e30.length} ejecución(es) con subidas · pico ${fmtVel(pico)}</div></div>`);
    // Última bajada
    const ub = bs[bs.length - 1], buenas = bs.filter(b => medible(b) && b.ts >= AHORA - 30 * 86400);
    const medB = buenas.length ? buenas.reduce((a, b) => a + b.bytes, 0) / buenas.reduce((a, b) => a + b.seg, 0) : 0;
    t.push(`<div class="tarjeta"><h3>Último test de bajada</h3><div class="grande">${ub ? (medible(ub) ? fmtVel(ub.bytes / ub.seg) : ub.res === "OK" ? '<span style="font-size:15px">Fichero demasiado pequeño para medir</span>' : '<span class="estado-mal">Falló</span>') : "–"}</div>
       <div class="peq">${ub ? fmtFechaHora(ub.ts) + " · " + fmtBytes(ub.bytes) + " en " + fmtDur(ub.seg) : "Se hace al terminar una ejecución que haya subido algo."}${buenas.length ? "<br>Media 30 días: " + fmtVel(medB) : ""}</div></div>`);
  }
  $("#tarjetas").innerHTML = t.join("");
}

/* ======================== render: gráficas ======================== */
function pintarSelectoresVolumen() {
  // Solo en GENERAL y sin carpeta elegida (una carpeta ya es de un solo equipo).
  const hay = porEquipo() && !estado.carpeta;
  document.querySelectorAll(".sel-eq").forEach(sel => {
    const g = sel.dataset.g;
    if (!hay) VOL[g] = "";
    sel.hidden = !hay;
    sel.innerHTML = `<option value="">Todos los equipos</option>` + EQV.map(eq => `<option value="${EQUIPOS.indexOf(eq)}">${esc(nomEq(eq))}</option>`).join("");
    sel.value = VOL[g];
  });
}
function renderGraficas() {
  pintarSelectoresVolumen();
  const r = rango(), cSub = css("--c-sub"), cBor = css("--c-bor"), cAcum = css("--c-acum");
  // Volumen diario
  const d30 = serieDias30(VOL.dia);
  graficaCategorias($("#g-dia"), {titulo: "Volumen por día", cats: d30.cats, tips: d30.tips, anchoEtq: 26,
    series: [{nombre: "Subido", color: cSub, vals: d30.vals.map(v => v.sub)}, {nombre: "Borrado", color: cBor, vals: d30.vals.map(v => v.bor)}],
    extraTip: i => `<div class="peq" style="color:var(--suave)">${d30.vals[i].subN} subido(s) · ${d30.vals[i].borN} borrado(s)</div>`,
    vacio: "Sin subidas ni borrados en los últimos 30 días"});
  // Mensual
  const sm = serieMeses(VOL.mes);
  graficaCategorias($("#g-mes"), {titulo: "Volumen por mes", cats: sm.claves.map(k => { const [y, m] = k.split("-"); return m === "01" || sm.claves.length <= 12 ? MESES[m - 1] + (m === "01" ? " " + y.slice(2) : "") : MESES[m - 1]; }),
    tips: sm.claves.map(fmtMes), anchoEtq: 44,
    series: [{nombre: "Subido", color: cSub, vals: sm.vals.map(v => v.sub)}, {nombre: "Borrado", color: cBor, vals: sm.vals.map(v => v.bor)},
      {nombre: "Subido acumulado", color: cAcum, tipo: "linea", vals: sm.vals.map(v => v.acum)}],
    vacio: "Todavía no hay historial"});
  // Anual
  const sa = serieAnios(VOL.anio);
  graficaCategorias($("#g-anio"), {titulo: "Volumen por año", cats: sa.claves, anchoEtq: 40,
    series: [{nombre: "Subido", color: cSub, vals: sa.vals.map(v => v.sub)}, {nombre: "Borrado", color: cBor, vals: sa.vals.map(v => v.bor)}],
    extraTip: i => `<div class="peq" style="color:var(--suave)">${sa.vals[i].subN} subido(s) · ${sa.vals[i].borN} borrado(s)</div>`,
    vacio: "Todavía no hay historial"});
  // Espacio de la cuenta
  const cu = CU.filter(c => enRango(c.ts, r));
  graficaTiempo($("#g-cuenta"), {titulo: "Espacio usado en la cuenta", t0: estado.periodo === "todo" ? null : r[0], t1: Math.min(r[1], AHORA),
    series: [{nombre: "Usado", color: css("--c-usado"), area: true, puntos: true, pts: cu.map(c => [c.ts, c.usado])},
      {nombre: "Capacidad", color: css("--c-total"), dash: "6 4", grosor: 1.5, pts: cu.map(c => [c.ts, c.total])}],
    escala: escalaBytesT, fmtEje: x => escalaBytesT.ultimo.fmt(x),
    tip: (s, p) => { const c = cu.find(x => x.ts === p[0]); return `<b>${fmtFechaHora(p[0])}</b>` + filaTip(css("--c-usado"), "Usado", fmtBytes(c.usado)) + filaTip(css("--c-total"), "Capacidad", fmtBytes(c.total)) + `<div>${nf1.format(100 * c.usado / c.total)} % usado</div>`; },
    vacio: "Sin datos de espacio en este periodo"});
  // Velocidades por ejecución
  const ejs = ejecucionesFiltradas(r).filter(e => e.seg >= 5 && e.env > 0), bas = bajadasFiltradas(r).filter(medible);
  const series = [], pe = porEquipo();
  (pe ? EQV.map(eq => EQUIPOS.indexOf(eq)) : [null]).forEach(i => {
    const ej = i == null ? ejs : ejs.filter(e => e.eqi === i), ba = i == null ? bas : bas.filter(b => b.eqi === i);
    const suf = i == null ? "" : " · " + EQUIPOS[i].nom, col = v => i == null ? css(v) : colorEq(i);
    if (estado.series.media) series.push({nombre: "Subida media" + suf, color: col("--c-sub"), puntos: true, pts: ej.map(e => [e.ts, velVal(velMedia(e)), e])});
    if (estado.series.pico) series.push({nombre: (pe ? "Pico" : "Pico de subida (mejor minuto)") + suf, color: col("--c-pico"), puntos: true, dash: "4 3", pts: ej.filter(e => e.pico > 0).map(e => [e.ts, velVal(e.pico), e])});
    if (estado.series.bajada) series.push({nombre: "Bajada (test)" + suf + " · eje derecho", color: col("--c-baj"), puntos: true, eje: "d", dash: pe ? "1 3" : "", pts: ba.map(b => [b.ts, velVal(b.bytes / b.seg), b])});
  });
  if (!series.some(s => s.eje !== "d")) series.forEach(s => { delete s.eje; s.nombre = s.nombre.replace(" · eje derecho", ""); });
  const hayIzq = series.some(s => s.eje !== "d"), hayDer = series.some(s => s.eje === "d");
  $("#ley-vel").innerHTML = !series.length ? "<span>Elige qué series ver en los filtros de arriba.</span>" :
    series.filter(s => s.pts.length || !pe).map(s => `<span><i class="punto" style="background:${s.color}"></i>${esc(s.nombre)}</span>`).join("");
  $("#peq-vel").textContent = `${velUni()} · ${textoPeriodo()}`;
  graficaTiempo($("#g-vel"), {titulo: "Velocidades por ejecución", t0: estado.periodo === "todo" ? null : r[0], t1: Math.min(r[1], AHORA), series, alto: 290,
    tituloIzq: hayIzq && hayDer ? `Subida (${velUni()})` : "", tituloDer: hayIzq && hayDer ? `Bajada (${velUni()})` : "",
    colorIzq: hayIzq && hayDer && !pe ? css("--c-sub") : "", colorDer: hayIzq && hayDer && !pe ? css("--c-baj") : "",
    tip: (s, p) => {
      const x = p[2];
      if (x.det !== undefined) return `<b>Bajada · ${fmtFechaHora(x.ts)}</b><div>${esc(x.carpeta || "")}</div>` + filaTip(s.color, "Velocidad", fmtVel(x.bytes / x.seg)) + `<div>${fmtBytes(x.bytes)} en ${fmtDur(x.seg)}</div><div class="peq" style="max-width:340px;white-space:normal">${esc(x.nombre || "")}</div>`;
      return `<b>${esc(x.carpeta)} · ${fmtFechaHora(x.ts)}</b>` + filaTip(css("--c-sub"), "Media", fmtVel(velMedia(x))) + filaTip(css("--c-pico"), "Pico", fmtVel(x.pico)) +
        `<div>${fmtBytes(x.sub)} subido(s) en ${fmtDur(x.seg)} · ${x.subN} fichero(s)</div><div>${x.par || 1} en paralelo · ${(ETQ[x.res] || [x.res])[0]}</div>`;
    },
    fmtEje: fmtNumEje, vacio: series.length ? "Sin subidas ni tests de bajada en este periodo" : "Ninguna serie seleccionada"});
  renderMinuto();
  // Perfiles por hora y día de la semana
  const mus = muestrasFiltradas(r), grupos = pe ? EQV.map(eq => EQUIPOS.indexOf(eq)) : [null];
  const perfil = grupos.map(i => {
    const hB = new Array(24).fill(0), hS = new Array(24).fill(0), wB = new Array(7).fill(0), wS = new Array(7).fill(0);
    mus.forEach(mu => {
      if (!(mu.seg > 0) || (i != null && mu.eqi !== i)) return;
      const d = new Date((mu.ts - mu.seg / 2) * 1000), h = d.getHours(), w = (d.getDay() + 6) % 7;
      hB[h] += mu.bytes; hS[h] += mu.seg; wB[w] += mu.bytes; wS[w] += mu.seg;
    });
    return {i, hB, hS, wB, wS};
  });
  const escV = m => { const e = escalaBonita(m, 4); return {max: e.max, paso: e.paso, fmt: fmtNumEje}; };
  const fmtV = v => v ? (v < 10 ? nf2 : nf1).format(v) + " " + velUni() : "sin datos";
  const serieP = (B, S) => perfil.map(p => ({nombre: p.i == null ? "Subida media" : EQUIPOS[p.i].nom, color: p.i == null ? cSub : colorEq(p.i),
    vals: p[B].map((b, k) => p[S][k] ? velVal(b / p[S][k]) : 0), fmt: fmtV}));
  const medido = (S, k) => fmtDur(perfil.reduce((a, p) => a + p[S][k], 0));
  graficaCategorias($("#g-hora"), {titulo: "Velocidad según la hora", cats: [...Array(24).keys()].map(h => p2(h) + "h"), tips: [...Array(24).keys()].map(h => `${p2(h)}:00 – ${p2(h)}:59`), anchoEtq: 30,
    escala: escV, series: serieP("hB", "hS"),
    extraTip: k => `<div class="peq" style="color:var(--suave)">${medido("hS", k)} de subida medidos</div>`, vacio: "Sin muestras de velocidad en este periodo"});
  graficaCategorias($("#g-semana"), {titulo: "Velocidad según el día", cats: DIAS_SEM, tips: ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"], anchoEtq: 30,
    escala: escV, series: serieP("wB", "wS"),
    extraTip: k => `<div class="peq" style="color:var(--suave)">${medido("wS", k)} de subida medidos</div>`, vacio: "Sin muestras de velocidad en este periodo"});
}
function escalaBytesT(max) { const e = escalaBytes(max); escalaBytesT.ultimo = e; return e; }
escalaBytesT.ultimo = escalaBytes(1);

function opcionesEjecucion() {
  const r = rango(), conMuestras = new Set(muestrasFiltradas(r).map(m => m.ej));
  const ejs = EJ.filter(e => conMuestras.has(e.id)).sort((a, b) => b.ts - a.ts);
  const sel = $("#f-ejec");
  sel.innerHTML = ejs.map(e => `<option value="${e.id}">${fmtFechaHora(e.ts)} · ${esc(e.carpeta)} · ${fmtBytes(e.sub)} · ${fmtDur(e.seg)}</option>`).join("") || '<option value="">(sin subidas en este periodo)</option>';
  if (ejs.some(e => String(e.id) === String(estado.ejec))) sel.value = estado.ejec;
  else { sel.value = ejs.length ? String(ejs[0].id) : ""; }
  return sel.value;
}
function renderMinuto() {
  const id = opcionesEjecucion(), e = EJ_POR_ID.get(id);
  const mus = MU.filter(m => String(m.ej) === String(id) && m.seg > 0);
  const media = e && e.seg > 0 ? velVal(e.env / e.seg) : 0;
  graficaTiempo($("#g-minuto"), {titulo: "Minuto a minuto", alto: 240,
    series: [{nombre: "Velocidad", color: css("--c-sub"), area: true, corte: 300, pts: mus.map(m => [m.ts, velVal(m.bytes / m.seg), m])}],
    lineasH: media ? [{v: media, color: css("--c-acum")}] : [],
    tip: (s, p) => `<b>${fmtFechaHora(p[0])}</b>` + filaTip(s.color, "Velocidad", fmtVel(p[2].bytes / p[2].seg)) + `<div>${p[2].act || 0} subida(s) en curso</div>` + (media ? `<div>Media de la ejecución: ${fmtVel(e.env / e.seg)}</div>` : ""),
    fmtEje: fmtNumEje, vacio: "Elige una ejecución con subidas"});
}

/* ======================== tablas ======================== */
const COLS = {
  subidos: [
    {k: "ts", t: "Fecha", f: r => fmtFechaHora(r.ts), x: "fecha"},
    {k: "carpeta", t: "Carpeta"},
    {k: "nombre", t: "Fichero", c: "nombre"},
    {k: "bytes", t: "Tamaño", f: r => fmtBytes(r.bytes), n: 1, x: "gb"},
    {k: "seg", t: "Duración", f: r => fmtDur(r.seg), n: 1, x: "dur"},
    {k: "vel", t: "Media", f: r => fmtVel(r.vel), n: 1, x: "vel", v: r => r.seg > 0 ? r.bytes / r.seg : 0},
    {k: "pico", t: "Pico", f: r => fmtVel(r.pico), n: 1, x: "vel"},
    {k: "int", t: "Intentos", n: 1},
    {k: "res", t: "Resultado", f: r => etiqueta(r.res), html: 1, x: "res"}],
  borrados: [
    {k: "ts", t: "Fecha", f: r => fmtFechaHora(r.ts), x: "fecha"},
    {k: "carpeta", t: "Carpeta"},
    {k: "nombre", t: "Borrado de la nube", c: "nombre"},
    {k: "bytes", t: "Tamaño", f: r => fmtBytes(r.bytes), n: 1, x: "gb"},
    {k: "n", t: "Ficheros", n: 1}],
  ejecuciones: [
    {k: "ts", t: "Inicio", f: r => fmtFechaHora(r.ts), x: "fecha"},
    {k: "carpeta", t: "Carpeta"},
    {k: "sub", t: "Subido", f: r => fmtBytes(r.sub), n: 1, x: "gb"},
    {k: "subN", t: "Fich. subidos", n: 1},
    {k: "bor", t: "Borrado", f: r => fmtBytes(r.bor), n: 1, x: "gb"},
    {k: "borN", t: "Fich. borrados", n: 1},
    {k: "seg", t: "Tiempo subiendo", f: r => r.seg ? fmtDur(r.seg) : "–", n: 1, x: "dur"},
    {k: "vel", t: "Media", f: r => fmtVel(r.vel), n: 1, x: "vel", v: r => velMedia(r)},
    {k: "pico", t: "Pico", f: r => fmtVel(r.pico), n: 1, x: "vel"},
    {k: "par", t: "Paralelas", n: 1},
    {k: "pend", t: "Pendientes", n: 1},
    {k: "err", t: "Errores", n: 1},
    {k: "res", t: "Resultado", f: r => etiqueta(r.res), html: 1, x: "res"},
    {k: "motivo", t: "Motivo", c: "nombre"}],
  errores: [
    {k: "ts", t: "Fecha", f: r => fmtFechaHora(r.ts), x: "fecha"},
    {k: "carpeta", t: "Carpeta"},
    {k: "nombre", t: "Fichero", c: "nombre"},
    {k: "bytes", t: "Tamaño", f: r => r.bytes ? fmtBytes(r.bytes) : "–", n: 1, x: "gb"},
    {k: "queTxt", t: "Qué pasó", v: r => QUE[r.que] || r.que},
    {k: "det", t: "Motivo", c: "nombre"}],
  bajadas: [
    {k: "ts", t: "Fecha", f: r => fmtFechaHora(r.ts), x: "fecha"},
    {k: "carpeta", t: "Carpeta"},
    {k: "nombre", t: "Fichero", c: "nombre"},
    {k: "bytes", t: "Bajado", f: r => fmtBytes(r.bytes), n: 1, x: "gb"},
    {k: "seg", t: "Duración", f: r => fmtDur(r.seg), n: 1, x: "dur"},
    {k: "vel", t: "Velocidad", f: r => r.vel ? fmtVel(r.vel) : r.res === "OK" ? "fichero demasiado pequeño para medir" : "–", n: 1, x: "vel", v: r => medible(r) ? r.bytes / r.seg : 0},
    {k: "res", t: "Resultado", f: r => etiqueta(r.res), html: 1, x: "res"},
    {k: "det", t: "Detalle", c: "nombre"}]
};
function filasTabla(tab) {
  const r = rango(), q = estado.buscar.trim().toLowerCase();
  let filas;
  if (tab === "subidos") filas = FI.filter(f => f.accion === "SUBIDA");
  else if (tab === "borrados") filas = FI.filter(f => f.accion === "BORRADO");
  else if (tab === "ejecuciones") filas = EJ.slice();
  else if (tab === "errores") filas = PR.slice();
  else filas = BA.slice();
  filas = filas.filter(f => deCarpeta(f.carpeta) && enRango(f.ts, r)).map(f => {
    const o = Object.assign({}, f);
    COLS[tab].forEach(c => { if (c.v) o[c.k] = c.v(f); });
    return o;
  });
  if (q) filas = filas.filter(f => [f.nombre, f.carpeta, f.res, (ETQ[f.res] || [""])[0], f.det, f.motivo].some(x => x && String(x).toLowerCase().includes(q)));
  const o = estado.orden[tab] || {k: "ts", d: -1};
  filas.sort((a, b) => {
    const x = a[o.k], y = b[o.k];
    if (typeof x === "number" || typeof y === "number") return ((x || 0) - (y || 0)) * o.d;
    return String(x || "").localeCompare(String(y || ""), "es") * o.d;
  });
  return filas;
}
function renderTabla() {
  document.querySelectorAll("#pestanas button").forEach(b => b.classList.toggle("on", b.dataset.t === estado.tab));
  const cols = COLS[estado.tab], filas = filasTabla(estado.tab), o = estado.orden[estado.tab] || {k: "ts", d: -1};
  const cab = "<thead><tr>" + cols.map(c => `<th class="${c.n ? "num" : ""}" data-k="${c.k}">${esc(c.t)}${o.k === c.k ? (o.d < 0 ? " ↓" : " ↑") : ""}</th>`).join("") + "</tr></thead>";
  const cuerpo = filas.slice(0, estado.limite).map(f => "<tr>" + cols.map(c => {
    const v = c.f ? c.f(f) : (f[c.k] == null ? "–" : f[c.k]);
    return `<td class="${c.n ? "num" : ""} ${c.c || ""}">${c.html ? v : esc(v)}</td>`;
  }).join("") + "</tr>").join("");
  $("#tabla").innerHTML = cab + "<tbody>" + (cuerpo || `<tr><td colspan="${cols.length}" style="color:var(--suave);padding:16px">Nada que mostrar con estos filtros.</td></tr>`) + "</tbody>";
  $("#cuenta-filas").textContent = `${nf0.format(filas.length)} fila(s)` + (filas.length > estado.limite ? ` · mostrando ${nf0.format(estado.limite)}` : "");
  $("#mas").hidden = filas.length <= estado.limite;
  $("#tabla thead").addEventListener("click", ev => {
    const th = ev.target.closest("th"); if (!th) return;
    const k = th.dataset.k, act = estado.orden[estado.tab] || {k: "ts", d: -1};
    estado.orden[estado.tab] = {k, d: act.k === k ? -act.d : (k === "ts" ? -1 : 1)};
    guardarVista(); renderTabla();
  });
}

/* ======================== exportar a Excel (.xlsx real, sin librerías) ======================== */
const CRC = (() => { const t = new Uint32Array(256); for (let n = 0; n < 256; n++) { let c = n; for (let k = 0; k < 8; k++) c = c & 1 ? 0xEDB88320 ^ (c >>> 1) : c >>> 1; t[n] = c >>> 0; } return t; })();
function crc32(b) { let c = 0xFFFFFFFF; for (let i = 0; i < b.length; i++) c = CRC[(c ^ b[i]) & 0xFF] ^ (c >>> 8); return (c ^ 0xFFFFFFFF) >>> 0; }
function zip(ficheros) {
  // ZIP sin compresión ("store"): válido para .xlsx.
  const enc = new TextEncoder(), partes = [], central = [];
  let off = 0;
  const d = new Date(), dosT = (d.getHours() << 11) | (d.getMinutes() << 5) | (d.getSeconds() >> 1),
    dosD = ((d.getFullYear() - 1980) << 9) | ((d.getMonth() + 1) << 5) | d.getDate();
  ficheros.forEach(([nombre, texto]) => {
    const n = enc.encode(nombre), datos = enc.encode(texto), crc = crc32(datos);
    const h = new DataView(new ArrayBuffer(30));
    h.setUint32(0, 0x04034b50, true); h.setUint16(4, 20, true); h.setUint16(6, 0x0800, true); h.setUint16(8, 0, true);
    h.setUint16(10, dosT, true); h.setUint16(12, dosD, true); h.setUint32(14, crc, true);
    h.setUint32(18, datos.length, true); h.setUint32(22, datos.length, true); h.setUint16(26, n.length, true); h.setUint16(28, 0, true);
    partes.push(new Uint8Array(h.buffer), n, datos);
    const c = new DataView(new ArrayBuffer(46));
    c.setUint32(0, 0x02014b50, true); c.setUint16(4, 20, true); c.setUint16(6, 20, true); c.setUint16(8, 0x0800, true); c.setUint16(10, 0, true);
    c.setUint16(12, dosT, true); c.setUint16(14, dosD, true); c.setUint32(16, crc, true);
    c.setUint32(20, datos.length, true); c.setUint32(24, datos.length, true); c.setUint16(28, n.length, true);
    c.setUint16(30, 0, true); c.setUint16(32, 0, true); c.setUint16(34, 0, true); c.setUint16(36, 0, true); c.setUint32(38, 0, true); c.setUint32(42, off, true);
    central.push(new Uint8Array(c.buffer), n);
    off += 30 + n.length + datos.length;
  });
  const tamC = central.reduce((a, b) => a + b.length, 0), fin = new DataView(new ArrayBuffer(22));
  fin.setUint32(0, 0x06054b50, true); fin.setUint16(8, ficheros.length, true); fin.setUint16(10, ficheros.length, true);
  fin.setUint32(12, tamC, true); fin.setUint32(16, off, true);
  return new Blob([...partes, ...central, new Uint8Array(fin.buffer)], {type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"});
}
function xmlEsc(s) { return String(s).replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F]/g, "").replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;"}[c])); }
function colLetra(i) { let s = ""; i++; while (i > 0) { const m = (i - 1) % 26; s = String.fromCharCode(65 + m) + s; i = Math.floor((i - 1) / 26); } return s; }
function serialExcel(ts) { const d = new Date(ts * 1000); return (ts * 1000 - d.getTimezoneOffset() * 60000) / 86400000 + 25569; }
// estilos: 0 normal · 1 cabecera · 2 fecha+hora · 3 fecha · 4 número 0,00 · 5 entero
const ESTILOS = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<numFmts count="3"><numFmt numFmtId="164" formatCode="dd/mm/yyyy hh:mm"/><numFmt numFmtId="165" formatCode="dd/mm/yyyy"/><numFmt numFmtId="166" formatCode="#,##0.00"/></numFmts>
<fonts count="2"><font><sz val="11"/><name val="Calibri"/><family val="2"/></font><font><b/><sz val="11"/><name val="Calibri"/><family val="2"/></font></fonts>
<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FFDDEBF7"/><bgColor indexed="64"/></patternFill></fill></fills>
<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="6"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/><xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/><xf numFmtId="165" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/><xf numFmtId="166" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/><xf numFmtId="3" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/></cellXfs>
<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>`;
function hojaXml(cab, filas, anchos) {
  // cab: [[texto, tipo]] con tipo: t (texto) · fh (fecha y hora) · f (fecha) · n (decimal) · i (entero)
  let x = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews><cols>`;
  cab.forEach((c, i) => { x += `<col min="${i + 1}" max="${i + 1}" width="${(anchos && anchos[i]) || Math.max(12, c[0].length + 3)}" customWidth="1"/>`; });
  x += `</cols><sheetData><row r="1">`;
  cab.forEach((c, i) => { x += `<c r="${colLetra(i)}1" t="inlineStr" s="1"><is><t>${xmlEsc(c[0])}</t></is></c>`; });
  x += `</row>`;
  filas.forEach((f, j) => {
    const r = j + 2;
    x += `<row r="${r}">`;
    f.forEach((v, i) => {
      const ref = colLetra(i) + r, tipo = cab[i][1];
      if (v == null || v === "" || (typeof v === "number" && !isFinite(v))) return;
      if (tipo === "t" || typeof v !== "number") x += `<c r="${ref}" t="inlineStr"><is><t xml:space="preserve">${xmlEsc(v)}</t></is></c>`;
      else x += `<c r="${ref}" s="${{fh: 2, f: 3, n: 4, i: 5}[tipo] || 0}"><v>${v}</v></c>`;
    });
    x += `</row>`;
  });
  return x + `</sheetData></worksheet>`;
}
function exportarExcel() {
  const r = rango(), GB = 1024 ** 3, U = velUni(), vv = b => b > 0 ? +velVal(b).toFixed(3) : null, gb = b => b == null ? null : +(b / GB).toFixed(3);
  const resTxt = x => (ETQ[x] || [x || ""])[0];
  const hojas = [];
  hojas.push(["Filtros", [["Dato", "t"], ["Valor", "t"]], [
    ["Generado", fmtFechaHora(datos.generado)], ["Exportado", fmtFechaHora(Date.now() / 1000)],
    ["Vista", textoVista()],
    ...(porEquipo() ? [["Días", "dia"], ["Meses", "mes"], ["Años", "anio"]].map(([n, g]) => [`Equipo de la hoja ${n}`, VOL[g] === "" ? "Todos" : EQUIPOS[Number(VOL[g])].nom]) : []),
    ["Carpeta", estado.carpeta || "Todas"], ["Periodo (velocidades, espacio y tablas)", textoPeriodo()],
    ["Búsqueda en tablas", estado.buscar || "(ninguna)"], ["Unidad de velocidad", U],
    ["Nota", "Volúmenes en GB (1 GB = 1024³ bytes). 'Días' son siempre los últimos 30; 'Meses' y 'Años', todo el historial."]], [40, 70]]);
  const d30 = serieDias30(VOL.dia);
  hojas.push(["Días (30)", [["Fecha", "f"], ["Subido (GB)", "n"], ["Ficheros subidos", "i"], ["Borrado (GB)", "n"], ["Ficheros borrados", "i"]],
    d30.claves.map((k, i) => [serialExcel(diaDeIso(k).getTime() / 1000), gb(d30.vals[i].sub), d30.vals[i].subN, gb(d30.vals[i].bor), d30.vals[i].borN])]);
  const sm = serieMeses(VOL.mes);
  hojas.push(["Meses", [["Mes", "t"], ["Subido (GB)", "n"], ["Ficheros subidos", "i"], ["Borrado (GB)", "n"], ["Ficheros borrados", "i"], ["Subido acumulado (GB)", "n"]],
    sm.claves.map((k, i) => [k, gb(sm.vals[i].sub), sm.vals[i].subN, gb(sm.vals[i].bor), sm.vals[i].borN, gb(sm.vals[i].acum)])]);
  const sa = serieAnios(VOL.anio);
  hojas.push(["Años", [["Año", "t"], ["Subido (GB)", "n"], ["Ficheros subidos", "i"], ["Borrado (GB)", "n"], ["Ficheros borrados", "i"]],
    sa.claves.map((k, i) => [k, gb(sa.vals[i].sub), sa.vals[i].subN, gb(sa.vals[i].bor), sa.vals[i].borN])]);
  hojas.push(["Cuenta", [["Fecha", "fh"], ["Usado (GB)", "n"], ["Capacidad (GB)", "n"], ["Usado (%)", "n"]],
    CU.filter(c => enRango(c.ts, r)).map(c => [serialExcel(c.ts), gb(c.usado), gb(c.total), c.total ? +(100 * c.usado / c.total).toFixed(2) : null])]);
  const T = tab => filasTabla(tab), pe = porEquipo();
  // Con varios equipos, una columna "Equipo" delante y la carpeta sola.
  const EQ = (cab, filas, anchos, conEq) => pe ? [[["Equipo", "t"], ...cab], filas.map((f, i) => [conEq[i].eq, ...f]), anchos ? [16, ...anchos] : null] : [cab, filas, anchos];
  const cp = x => pe ? x.carpetaSola : x.carpeta;
  const hojaEq = (nombre, cab, datosT, fila, anchos) => { const [c, f, a] = EQ(cab, datosT.map(fila), anchos, datosT); hojas.push(a ? [nombre, c, f, a] : [nombre, c, f]); };
  hojaEq("Ejecuciones", [["Inicio", "fh"], ["Fin", "fh"], ["Carpeta", "t"], ["Subido (GB)", "n"], ["Ficheros subidos", "i"], ["Borrado (GB)", "n"], ["Ficheros borrados", "i"],
    ["Enviado con reintentos (GB)", "n"], ["Tiempo subiendo (min)", "n"], [`Media (${U})`, "n"], [`Pico (${U})`, "n"], ["Paralelas", "i"], ["Pendientes", "i"], ["Errores", "i"], ["Resultado", "t"], ["Motivo", "t"]],
    T("ejecuciones"), e => [serialExcel(e.ts), e.fin ? serialExcel(e.fin) : null, cp(e), gb(e.sub), e.subN, gb(e.bor), e.borN, gb(e.env), +(e.seg / 60).toFixed(2), vv(velMedia(e)), vv(e.pico), e.par, e.pend, e.err, resTxt(e.res), e.motivo || ""]);
  hojaEq("Subidos", [["Fecha", "fh"], ["Carpeta", "t"], ["Fichero", "t"], ["Tamaño (GB)", "n"], ["Duración (min)", "n"], [`Media (${U})`, "n"], [`Pico (${U})`, "n"], ["Intentos", "i"], ["Resultado", "t"]],
    T("subidos"), f => [serialExcel(f.ts), cp(f), f.nombre, gb(f.bytes), +(f.seg / 60).toFixed(2), vv(f.vel), vv(f.pico), f.int, resTxt(f.res)], [17, 14, 60]);
  hojaEq("Borrados", [["Fecha", "fh"], ["Carpeta", "t"], ["Borrado de la nube", "t"], ["Tamaño (GB)", "n"], ["Ficheros", "i"]],
    T("borrados"), f => [serialExcel(f.ts), cp(f), f.nombre, gb(f.bytes), f.n], [17, 14, 60]);
  hojaEq("Errores", [["Fecha", "fh"], ["Carpeta", "t"], ["Fichero", "t"], ["Tamaño (GB)", "n"], ["Qué pasó", "t"], ["Motivo", "t"]],
    T("errores"), p => [serialExcel(p.ts), cp(p), p.nombre, p.bytes ? gb(p.bytes) : null, p.queTxt, p.det], [17, 14, 60]);
  hojaEq("Bajadas", [["Fecha", "fh"], ["Carpeta", "t"], ["Fichero", "t"], ["Bajado (GB)", "n"], ["Duración (s)", "n"], [`Velocidad (${U})`, "n"], ["Resultado", "t"], ["Detalle", "t"]],
    T("bajadas"), b => [serialExcel(b.ts), cp(b), b.nombre, gb(b.bytes), +(+b.seg).toFixed(1), vv(b.vel), resTxt(b.res), b.det], [17, 14, 60]);

  const ct = [`<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>`];
  let wb = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>`;
  let rels = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">`;
  const ficheros = [];
  hojas.forEach((h, i) => {
    const n = i + 1;
    ct.push(`<Override PartName="/xl/worksheets/sheet${n}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>`);
    wb += `<sheet name="${xmlEsc(h[0].replace(/[\[\]:*?\/\\]/g, "").slice(0, 31))}" sheetId="${n}" r:id="rId${n}"/>`;
    rels += `<Relationship Id="rId${n}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet${n}.xml"/>`;
    ficheros.push([`xl/worksheets/sheet${n}.xml`, hojaXml(h[1], h[2], h[3])]);
  });
  rels += `<Relationship Id="rId${hojas.length + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>`;
  wb += `</sheets></workbook>`;
  ct.push(`</Types>`);
  const blob = zip([
    ["[Content_Types].xml", ct.join("")],
    ["_rels/.rels", `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>`],
    ["xl/workbook.xml", wb], ["xl/_rels/workbook.xml.rels", rels], ["xl/styles.xml", ESTILOS], ...ficheros]);
  const a = document.createElement("a"), hoy = new Date();
  a.href = URL.createObjectURL(blob);
  a.download = `estadisticas_sync_pcloud_${VARIOS ? (eqVista() ? eqVista().nom.replace(/[^\p{L}\p{N}._-]+/gu, "_") : "general") + "_" : ""}${isoDia(hoy)}_${p2(hoy.getHours())}${p2(hoy.getMinutes())}.xlsx`;
  document.body.appendChild(a); a.click();
  setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 2000);
}

/* ======================== montaje ======================== */
function textoVista() {
  if (!VARIOS) return PROPIO && PROPIO.nom && MULTI ? `este equipo (${PROPIO.nom})` : "este equipo";
  return eqVista() ? `solo ${nomEq(eqVista())}` : `GENERAL: ${EQUIPOS.length} equipos (${EQUIPOS.map(e => e.nom).join(", ")})`;
}
function pintarCarpetas() {
  const selC = $("#f-carpeta");
  selC.innerHTML = `<option value="">Todas</option>` + CARPETAS.map(c => `<option value="${esc(c)}">${esc(c)}</option>`).join("");
  if (!CARPETAS.includes(estado.carpeta)) estado.carpeta = "";
  selC.value = estado.carpeta;
}
function pintarVista() {
  const eq = eqVista();
  $("#f-vista").value = vista;
  // De los demás equipos se ve lo último que bajó este PC.
  $("#vista-info").innerHTML = eq ? [eq.propio ? "" : eq.actualizado ? `<span title="${fmtFechaHora(eq.actualizado)}">datos de ${fmtHace(eq.actualizado)}</span>` : "", `<span class="enlaces-log">${enlacesLog(eq)}</span>`].filter(Boolean).join(" · ") : "";
  $("#generado").innerHTML = `Actualizado el ${fmtFechaHora(datos.generado)} · sync_pcloud ${esc(datos.version || "")} · detalle de los últimos ${datos.dias_detalle} días` +
    (MULTI ? `<br>${VARIOS ? "Vista " + esc(eqVista() ? textoVista() : `GENERAL: ${EQUIPOS.length} equipos`) : "Estadísticas en la nube activadas: de momento solo hay datos de este equipo (" + esc(PROPIO.nom) + ")."}` : "");
}
function renderTodo() {
  renderAvisos(); renderTarjetas(); renderGraficas(); renderTabla();
  $("#nota-filtros").textContent = `Mostrando: ${VARIOS ? (eqVista() ? nomEq(eqVista()) : "GENERAL") + " · " : ""}${estado.carpeta || "todas las carpetas"} · ${textoPeriodo()}. ` +
    "Los volúmenes por día, mes y año tienen su propio periodo (30 días / todo); el resto sigue el periodo elegido.";
}
function iniciar() {
  if (!datos) {
    $("#contenido").innerHTML = `<div class="sin-datos"><h2 style="margin-top:0">Sin datos</h2><p>Esta página la genera <b>sync_pcloud</b> al terminar cada ejecución, con los datos de <code>estadisticas.db</code>. Ejecuta <code>sync_pcloud.bat</code> (o <code>sync_pcloud.bat --informe</code>) y vuelve a abrirla.</p></div>`;
    $("#exportar").hidden = true; document.querySelector(".filtros").hidden = true;
    return;
  }
  cargarVista();
  pintarVista();
  $("#pie").innerHTML = (MULTI ? `<b>GENERAL</b> suma todos los equipos que suben sus estadísticas a pCloud; en el selector de arriba puedes ver uno solo (de los demás, con los datos que este equipo bajó la última vez). Las velocidades no se mezclan: cada equipo tiene su línea, porque cada uno tiene su conexión. El espacio de la cuenta es el mismo para todos.
    En las carpetas con los nombres encriptados, los demás equipos ven «${esc("(nombre oculto)")}» en vez del nombre de cada fichero.<br>` : "") + `Volúmenes en unidades de 1024 (como Windows): 1 GB = 1024³ bytes. Velocidades en MB/s (1024² bytes/s) o Mbps (millones de bits/s, como tu contrato de fibra).<br>
    «Pico» = el mejor minuto. La velocidad de subida es la que quedaba libre en tu línea: si a la vez hay otros envíos, baja aunque pCloud no tenga la culpa.<br>
    El detalle (ficheros, ejecuciones, minutos y bajadas) se guarda ${datos.dias_detalle} días; los totales por día, mes y año, siempre.`;
  const selC = $("#f-carpeta");
  pintarCarpetas();
  if (VARIOS) {
    $("#vistas").hidden = false;
    const selV = $("#f-vista");
    selV.innerHTML = `<option value="general">GENERAL (todos los equipos)</option>` + EQUIPOS.map((eq, i) => `<option value="${i}">${esc(nomEq(eq))}</option>`).join("");
    selV.value = vista;
    selV.addEventListener("change", () => {
      vista = selV.value; estado.limite = 25;
      Object.keys(VOL).forEach(g => { VOL[g] = ""; });
      cargarVista(); pintarVista(); pintarCarpetas(); renderTodo();
    });
    document.querySelectorAll(".sel-eq").forEach(sel => sel.addEventListener("change", () => { VOL[sel.dataset.g] = sel.value; renderGraficas(); }));
  }
  $("#avisos").addEventListener("click", ev => {
    const b = ev.target.closest("[data-errores]"); if (!b) return;
    estado.tab = "errores"; estado.limite = 25; estado.buscar = ""; $("#buscar").value = "";
    guardarVista(); renderTabla();
    $("#pestanas").scrollIntoView({behavior: "smooth", block: "start"});
  });
  const selP = $("#f-periodo");
  if (![...selP.options].some(o => o.value === estado.periodo)) estado.periodo = "30";
  selP.value = estado.periodo;
  $("#f-rango").hidden = estado.periodo !== "rango";
  $("#f-desde").value = estado.desde; $("#f-hasta").value = estado.hasta;
  const pintaUnidad = () => document.querySelectorAll("#f-unidad button").forEach(b => b.classList.toggle("on", b.dataset.u === estado.unidad));
  pintaUnidad();
  document.querySelectorAll("#f-series input").forEach(i => { i.checked = !!estado.series[i.dataset.s]; });

  selC.addEventListener("change", () => { estado.carpeta = selC.value; estado.limite = 25; guardarVista(); renderTodo(); });
  selP.addEventListener("change", () => {
    estado.periodo = selP.value; $("#f-rango").hidden = estado.periodo !== "rango";
    if (estado.periodo === "rango" && !estado.desde) {
      const h = new Date(), d = new Date(h.getFullYear(), h.getMonth(), h.getDate() - 30);
      estado.desde = isoDia(d); estado.hasta = isoDia(h); $("#f-desde").value = estado.desde; $("#f-hasta").value = estado.hasta;
    }
    estado.limite = 25; guardarVista(); renderTodo();
  });
  ["#f-desde", "#f-hasta"].forEach(s => $(s).addEventListener("change", () => { estado.desde = $("#f-desde").value; estado.hasta = $("#f-hasta").value; guardarVista(); renderTodo(); }));
  $("#f-unidad").addEventListener("click", ev => { const b = ev.target.closest("button"); if (!b) return; estado.unidad = b.dataset.u; pintaUnidad(); guardarVista(); renderTodo(); });
  $("#f-series").addEventListener("change", ev => { const i = ev.target; if (!i.dataset.s) return; estado.series[i.dataset.s] = i.checked; guardarVista(); renderGraficas(); });
  $("#f-ejec").addEventListener("change", () => { estado.ejec = $("#f-ejec").value; guardarVista(); renderMinuto(); });
  $("#pestanas").addEventListener("click", ev => { const b = ev.target.closest("button"); if (!b) return; estado.tab = b.dataset.t; estado.limite = 25; guardarVista(); renderTabla(); });
  let tb; $("#buscar").addEventListener("input", () => { clearTimeout(tb); tb = setTimeout(() => { estado.buscar = $("#buscar").value; estado.limite = 25; renderTabla(); }, 150); });
  $("#mas").addEventListener("click", () => { estado.limite += 25; renderTabla(); });
  $("#exportar").addEventListener("click", () => {
    try { exportarExcel(); }
    catch (e) { $("#avisos").insertAdjacentHTML("afterbegin", `<div class="aviso mal"><span>⛔</span><span>No se pudo exportar a Excel: ${esc(e.message)}</span></div>`); }
  });
  let tr; window.addEventListener("resize", () => { clearTimeout(tr); tr = setTimeout(renderGraficas, 150); });
  try { matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => { renderGraficas(); }); } catch (e) { /* nada */ }
  renderTodo();
}
iniciar();
</script>
</body>
</html>
"""
