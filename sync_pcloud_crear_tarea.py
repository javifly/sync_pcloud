#!/usr/bin/env python3
"""
sync_pcloud_crear_tarea.py - Asistente para la tarea programada de Windows
"script_sync_pcloud", que ejecuta  sync_pcloud.bat --auto  cada X tiempo.

Lo lanza sync_pcloud_crear_tarea.bat. Es independiente de sync_pcloud.py:
solo usa la biblioteca estándar de Python y el comando schtasks de Windows.
La tarea se crea a partir de un XML (fechas ISO), así que no depende del
idioma ni del formato de fecha de Windows.

Pregunta: cada cuánto, cuándo es la primera ejecución y si se ejecuta con tu
sesión iniciada (ventana minimizada) o en segundo plano (pide tu contraseña de
Windows, que guarda el propio Windows; este script no la guarda en ningún sitio).
"""

import configparser
import datetime as dt
import getpass
import ntpath
import os
import subprocess
import sys
from xml.sax.saxutils import escape as _esc

NOMBRE_TAREA = "script_sync_pcloud"
_FRECUENCIAS = [("cada 5 minutos", 5), ("cada 15 minutos", 15), ("cada 30 minutos", 30),
                ("cada hora", 60), ("cada 6 horas", 360), ("cada 12 horas", 720),
                ("cada 24 horas (una vez al día)", 1440)]


def _leer_intervalo(texto):
    """'10m', '2h', '3d' o un número de minutos -> minutos (1 min .. 31 días), o None."""
    t = texto.strip().lower().replace(" ", "")
    mult = {"m": 1, "min": 1, "h": 60, "d": 1440}
    for suf in ("min", "m", "h", "d"):
        if t.endswith(suf):
            t, f = t[: -len(suf)], mult[suf]
            break
    else:
        f = 1
    try:
        n = float(t.replace(",", ".")) * f
    except ValueError:
        return None
    n = int(round(n))
    return n if 1 <= n <= 31 * 1440 else None


def _texto_intervalo(minutos):
    if minutos % 1440 == 0:
        d = minutos // 1440
        return "cada 24 horas" if d == 1 else f"cada {d} días"
    if minutos % 60 == 0:
        h = minutos // 60
        return "cada hora" if h == 1 else f"cada {h} horas"
    return "cada minuto" if minutos == 1 else f"cada {minutos} minutos"


def _leer_inicio(texto, ahora=None):
    """'' = dentro de 1 minuto · 'HH:MM' = hoy (o mañana si ya pasó) ·
    'DD/MM HH:MM' o 'DD/MM/AAAA HH:MM'. Devuelve datetime o None."""
    ahora = ahora or dt.datetime.now()
    t = " ".join(texto.strip().replace("-", "/").replace(".", ":").split())
    if not t:
        return (ahora + dt.timedelta(minutes=2)).replace(second=0, microsecond=0)
    try:
        if " " not in t:
            h = dt.datetime.strptime(t, "%H:%M")
            r = ahora.replace(hour=h.hour, minute=h.minute, second=0, microsecond=0)
            return r if r > ahora else r + dt.timedelta(days=1)
        fecha, hora = t.split(" ", 1)
        partes = fecha.split("/")
        if len(partes) == 2:
            fecha += f"/{ahora.year}"
        elif len(partes) == 3 and len(partes[2]) == 2:
            fecha = f"{partes[0]}/{partes[1]}/20{partes[2]}"
        r = dt.datetime.strptime(f"{fecha} {hora}", "%d/%m/%Y %H:%M")
        if len(partes) == 2 and r < ahora:
            r = r.replace(year=r.year + 1)
        return r if r > ahora - dt.timedelta(minutes=1) else None
    except ValueError:
        return None


def xml_tarea(bat, minutos, inicio, usuario, en_segundo_plano):
    """XML del Programador de tareas (formato independiente del idioma de Windows)."""
    carpeta = ntpath.dirname(bat)
    if en_segundo_plano:
        comando, argumentos, logon = bat, "--auto", "Password"
    else:
        # Minimizada en la barra de tareas: no salta encima de lo que estés haciendo.
        # Ojo: "start" abre los .bat con "cmd /K" y la ventana se quedaría abierta
        # al terminar; por eso se lanza "cmd /c" explícito, que se cierra solo.
        # Sin rutas ni comillas anidadas: la tarea arranca en la carpeta del
        # programa (WorkingDirectory) y la ventana nueva hereda esa carpeta.
        comando = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe")
        argumentos = f'/c start "sync_pcloud" /min cmd.exe /c {ntpath.basename(bat)} --auto'
        logon = "InteractiveToken"
    intervalo = f"P{minutos // 1440}D" if minutos % 1440 == 0 else f"PT{minutos}M"
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>{_esc(f"sync_pcloud: copia espejo de carpetas a pCloud ({_texto_intervalo(minutos)}). Creada con sync_pcloud_crear_tarea.bat")}</Description>
  </RegistrationInfo>
  <Triggers>
    <TimeTrigger>
      <Repetition>
        <Interval>{intervalo}</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <StartBoundary>{inicio.strftime("%Y-%m-%dT%H:%M:%S")}</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{_esc(usuario)}</UserId>
      <LogonType>{logon}</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{_esc(comando)}</Command>
      <Arguments>{_esc(argumentos)}</Arguments>
      <WorkingDirectory>{_esc(carpeta)}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _schtasks(*args):
    r = subprocess.run(["schtasks", *args], capture_output=True)
    salida = (r.stdout + r.stderr)
    for cod in ("utf-8", "cp850", "mbcs"):
        try:
            return r.returncode, salida.decode(cod).strip()
        except (UnicodeDecodeError, LookupError):
            continue
    return r.returncode, salida.decode("latin-1").strip()


def _pedir(texto):
    """input() que trata Ctrl+Z / fin de entrada como cadena vacía."""
    try:
        return input(texto).strip()
    except EOFError:
        return ""


def _leer_config(ruta_config):
    """config.ini, solo para avisar de problemas. None si no se puede leer."""
    cfg = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=None)
    try:
        if not cfg.read(ruta_config, encoding="utf-8-sig"):
            return None
    except configparser.Error:
        return None
    return cfg


def crear_tarea(ruta_config):
    """Asistente: crea, cambia o borra la tarea programada NOMBRE_TAREA."""
    if os.name != "nt":
        print("Este asistente solo funciona en Windows (usa el Programador de tareas).")
        return 2
    bat = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sync_pcloud.bat")
    if not os.path.exists(bat):
        print(f"No encuentro {bat}: tiene que estar junto a sync_pcloud.py.")
        return 2

    print(f"""
  ═══════════  TAREA PROGRAMADA "{NOMBRE_TAREA}"  ═══════════
  Ejecutará:  {bat} --auto
  Si una sincronización sigue en marcha cuando toca la siguiente (por
  ejemplo, una subida de muchas horas), la nueva ve el bloqueo y sale sola
  sin hacer nada. Así que una frecuencia alta no hace daño.""")

    # Avisos de config.ini que harían fallar la tarea
    cfg = _leer_config(ruta_config)
    if cfg is None:
        print(f"\n  OJO: no puedo leer {ruta_config}. Revisa que exista y esté bien antes de que se ejecute.")
    elif not [s for s in cfg.sections() if s.lower().startswith("sync")]:
        print("\n  OJO: config.ini no tiene ninguna carpeta [sync ...] activa: la tarea no hará nada.")
    if cfg is not None and not (cfg["cuenta"].get("sesion", "").strip() if cfg.has_section("cuenta") else "") \
            and not (cfg["cuenta"].get("token_manual", "").strip() if cfg.has_section("cuenta") else ""):
        print("\n  OJO: aún no hay sesión de pCloud guardada. Antes ejecuta sync_pcloud.bat a mano una vez\n"
              "  e inicia sesión; si no, la tarea terminará siempre con código 5.")

    existe = _schtasks("/query", "/tn", NOMBRE_TAREA)[0] == 0
    if existe:
        print(f"\n  La tarea \"{NOMBRE_TAREA}\" ya existe.\n"
              "    1) Cambiarla (se sustituye por la nueva)\n"
              "    2) Borrarla\n"
              "    0) Salir sin tocar nada")
        while True:
            op = _pedir("  Elige 0, 1 o 2: ")
            if op in ("0", "1", "2"):
                break
        if op == "0":
            return 0
        if op == "2":
            rc, txt = _schtasks("/delete", "/tn", NOMBRE_TAREA, "/f")
            print(("\n  Tarea borrada." if rc == 0 else f"\n  No se pudo borrar: {txt}"))
            return 0 if rc == 0 else 2

    # 1) Frecuencia
    print("\n  ¿Cada cuánto quieres que se ejecute?")
    for i, (txt, _) in enumerate(_FRECUENCIAS, 1):
        print(f"    {i}) {txt}")
    print(f"    {len(_FRECUENCIAS) + 1}) otro: lo escribes tú (ejemplos: 10m, 2h, 3d)")
    print("    0) Salir sin crear nada")
    while True:
        op = _pedir(f"  Elige 0-{len(_FRECUENCIAS) + 1}: ")
        if op == "0":
            return 0
        if op.isdigit() and 1 <= int(op) <= len(_FRECUENCIAS):
            minutos = _FRECUENCIAS[int(op) - 1][1]
            break
        if op == str(len(_FRECUENCIAS) + 1):
            while True:
                minutos = _leer_intervalo(_pedir("  Intervalo (10m = minutos, 2h = horas, 3d = días; de 1m a 31d): "))
                if minutos:
                    break
                print("  No lo entiendo. Ejemplos: 5m, 45m, 2h, 1d")
            break

    # 2) Primera ejecución
    print("\n  ¿Cuándo quieres la PRIMERA ejecución? (luego se repite "
          f"{_texto_intervalo(minutos)})\n"
          "    Intro             -> dentro de 2 minutos\n"
          "    03:30             -> hoy a esa hora (o mañana, si ya ha pasado)\n"
          "    24/12 03:30       -> ese día a esa hora\n"
          "    24/12/2026 03:30  -> igual, con año")
    while True:
        inicio = _leer_inicio(_pedir("  Primera ejecución: "))
        if inicio:
            break
        print("  No lo entiendo o ya ha pasado. Ejemplos: 03:30   24/12 03:30")

    # 3) Cómo se ejecuta
    print("""
  ¿Cómo quieres que se ejecute?
    1) Solo con tu sesión de Windows iniciada (recomendada). Se abre
       MINIMIZADA en la barra de tareas: puedes ver cómo va. No pide contraseña.
    2) En segundo plano, aunque no hayas iniciado sesión, sin ventana
       (lo verás solo en sync_pcloud.log y estadisticas.html). Pide tu
       contraseña de Windows: si usas cuenta Microsoft, la de la cuenta, no el PIN.""")
    while True:
        modo = _pedir("  Elige 1 o 2: ")
        if modo in ("1", "2"):
            break
    usuario = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}".lstrip("\\")
    password = None
    if modo == "2":
        password = getpass.getpass(f"  Contraseña de Windows de {usuario} (no se ve al escribir): ")
        if not password:
            print("  Sin contraseña no se puede en segundo plano. Vuelve a lanzarlo y elige la 1.")
            return 2

    dias = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
    hoy = dt.date.today()
    cuando = ("hoy" if inicio.date() == hoy else "mañana" if inicio.date() == hoy + dt.timedelta(days=1)
              else f"el {dias[inicio.weekday()]} {inicio:%d/%m/%Y}")
    print(f"""
  RESUMEN
    Tarea:      {NOMBRE_TAREA}
    Ejecuta:    {bat} --auto
    Frecuencia: {_texto_intervalo(minutos)}
    Primera:    {cuando} a las {inicio:%H:%M}
    Modo:       {"en segundo plano, aunque no hayas iniciado sesión" if modo == "2" else "con tu sesión iniciada, ventana minimizada"}
    Usuario:    {usuario}""")
    if _pedir("  ¿La creo? (S/n): ").lower() in ("n", "no"):
        print("  No se ha creado nada.")
        return 0

    ruta_xml = os.path.join(os.environ.get("TEMP", os.path.dirname(bat)), f"{NOMBRE_TAREA}.xml")
    with open(ruta_xml, "w", encoding="utf-16") as f:
        f.write(xml_tarea(bat, minutos, inicio, usuario, modo == "2"))
    try:
        extra = ["/ru", usuario, "/rp", password] if password else []
        rc, txt = _schtasks("/create", "/tn", NOMBRE_TAREA, "/xml", ruta_xml, "/f", *extra)
    finally:
        try:
            os.remove(ruta_xml)
        except OSError:
            pass
    if rc != 0:
        print(f"\n  No se pudo crear la tarea:\n  {txt}")
        if password:
            print("  (¿Contraseña incorrecta? Si usas cuenta Microsoft, es la de la cuenta, no el PIN.\n"
                  "   También puedes volver a lanzarlo y elegir el modo 1.)")
        return 2
    print(f"""
  Tarea "{NOMBRE_TAREA}" creada: {_texto_intervalo(minutos)}, la primera {cuando} a las {inicio:%H:%M}.
  Para verla o cambiarla a mano: Programador de tareas (taskschd.msc) > Biblioteca.
  Para cambiarla o borrarla: vuelve a ejecutar sync_pcloud_crear_tarea.bat.""")
    return 0



def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    carpeta = os.path.dirname(os.path.abspath(__file__))
    try:
        return crear_tarea(os.path.join(carpeta, "config.ini"))
    except (KeyboardInterrupt, EOFError):
        print("\n  Cancelado: no se ha creado nada.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
