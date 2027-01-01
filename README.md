# sync_pcloud

Copia **espejo** de una o varias carpetas de un PC con Windows a **pCloud**, con un script de Python y un `.bat`.

**Lo local manda**:
- sube lo que falta en la nube o es distinto;
- **borra de la nube** lo que ya no existe en local (ficheros y carpetas);
- crea en la nube las carpetas locales, también las vacías.

Para saber si dos ficheros son iguales **no descarga nada**: compara nombre y tamaño y, opcionalmente, la huella **SHA-1** del fichero local con la que calcula el propio servidor de pCloud. Cada fichero que sube se verifica por SHA-1 en la nube y, si no coincide (tras preguntarlo varias veces, porque al sustituir un fichero pCloud puede tardar unos segundos en dar el nuevo), se borra y se vuelve a subir.

> ⚠️ Es un **espejo con borrado**: si borras algo en local, se borrará en pCloud. Prueba primero con `--simular` y con una carpeta de prueba.

---

## Características

- Varias parejas **carpeta local → carpeta en pCloud** en un mismo `config.ini`, con un **resumen final** por carpeta.
- Comparación por **tamaño** (rápida) o por **SHA-1** (a fondo), con caché para no recalcular, guardada cada minuto (si se corta, sigue donde lo dejó).
- **Verificación SHA-1 de cada subida** y reintentos configurables.
- **Pasadas de comprobación** al final: vuelve a comparar todo hasta que nube y local coinciden (`VERIFICADO: nube y local son idénticos`).
- **Subidas en paralelo** configurables (de 1 en 1, de 3 en 3...).
- Inicio de sesión por **OAuth** (sirve con 2FA), por **token** copiado del navegador o por **email y contraseña** (cuentas sin 2FA).
- La sesión se guarda **cifrada con DPAPI** de Windows: solo tu usuario en ese PC puede descifrarla. La contraseña no se guarda nunca.
- **Una sola ejecución a la vez** (bloqueo con renovación cada 5 min); tras un corte de luz espera 10 min y luego se recupera solo.
- Seguridades: aborta si la carpeta local no existe (disco desconectado), límite `max_borrados`, no permite carpetas de la nube solapadas, nunca la raíz `/`.
- Progreso legible para subidas de días: barras, % con 2 decimales, velocidad, tiempo restante y **hora estimada de fin**.
- Log con **rotación** automática (`log_max_mb`, `log_copias`).
- **Encriptado opcional por carpeta**, compatible con [rclone crypt](https://rclone.org/crypt/): en pCloud queda `documento.pdf.cry` (o con los nombres también encriptados), y quien lo encuentre no puede abrirlo. Herramienta propia para descifrar ficheros o carpetas enteras.
- **Estadísticas de varios equipos** (opcional): cada PC comparte las suyas en pCloud y el informe muestra GENERAL (todos) o el equipo que elijas.
- **Estadísticas** en `estadisticas.db` y un informe `estadisticas.html` con gráficas, filtros y exportación a Excel: lo subido y borrado por día, mes y año, velocidades de subida y bajada, espacio de la cuenta.

## Requisitos

- **Windows** (el cifrado de la sesión usa DPAPI y el bloqueo usa `msvcrt`).
- **Python 3.8 o superior**. Si no lo tienes, `sync_pcloud.bat` te ofrece instalarlo con `winget`; o descárgalo de [python.org](https://www.python.org/downloads/) marcando *Add python.exe to PATH*.
- La librería [`requests`](https://pypi.org/project/requests/): el `.bat` la instala sola la primera vez (`requirements.txt`).
- Solo para el encriptado: [`PyNaCl`](https://pypi.org/project/PyNaCl/) y [`cryptography`](https://pypi.org/project/cryptography/). Las instala `sync_pcloud_encriptado.bat` la primera vez.
- Una cuenta de [pCloud](https://www.pcloud.com/).

## Ficheros

| Fichero | Qué es |
|---|---|
| `sync_pcloud.bat` | El que se ejecuta (doble clic o Programador de tareas). Busca Python y lo lanza. |
| `sync_pcloud_crear_tarea.bat` + `.py` | Asistente que crea, cambia o borra la tarea programada `script_sync_pcloud`. Independiente del programa. |
| `sync_pcloud.py` | El programa. |
| `sync_pcloud_estadisticas.py` | Las estadísticas y el informe HTML. Opcional: si falta, se sincroniza igual (avisa). |
| `sync_pcloud_encriptado.bat` + `.py` | Todo lo del encriptado: la clave, descifrar ficheros y carpetas, y activar o cambiar el encriptado de cada carpeta. El `.py` lo usa también el programa para encriptar al subir. |
| `config.ini` | La configuración, con valores de ejemplo y todas las opciones explicadas. |
| `key.ini` | *(Opcional, no viene en el repo)* lo crea el usuario si quiere: email y contraseña. |

El programa crea solo, junto a ellos: `sync_pcloud.log` (y `.log.1`, `.log.2`...), `cache_sha1.json`, `config.lock`, `estadisticas.db`, `estadisticas.html` y, si compartes estadísticas entre equipos, la carpeta `estadisticas_equipos`. Ninguno va al repositorio (`.gitignore`).

---

## Puesta en marcha

### 1. Configura las carpetas

Abre `config.ini` con el Bloc de notas y, al final, pon una sección `[sync NOMBRE]` por cada carpeta:

```ini
[sync Documentos]
local = D:\Documentos
remota = /Backup/Documentos

[sync Fotos]
local = E:\Fotos
remota = /Backup/Fotos
```

- Los ejemplos del `config.ini` vienen **desactivados** (con `;` delante): pon las tuyas sin `;`. Si no hay ninguna activa, el programa lo dice y no hace nada.
- `remota` se crea sola si no existe. Nunca `/` a secas.
- Cada `NOMBRE` distinto y cada `remota` en su propia carpeta: **ni repetida ni una dentro de otra** (mal: `/Backup` y `/Backup/Fotos`, porque la de fuera borraría la de dentro). Si no se cumple, el programa lo dice y no hace nada.
- Se procesan una detrás de otra, en el orden del fichero.

Repasa también `[opciones]`: cada una está explicada dentro del fichero.

### 2. Inicia sesión en pCloud (elige una forma)

La primera vez que lo ejecutas a mano sale un **menú** que pregunta si tu cuenta tiene 2FA y te guía por la opción que toque (1 = sin 2FA, 2 = con 2FA por OAuth, 3 = token del navegador). Estos son los detalles de cada forma:

**A) OAuth — recomendada, funciona con 2FA**
1. Entra en [docs.pcloud.com](https://docs.pcloud.com), inicia sesión y ve a **My Apps**.
2. Solicita una app: *Personal use*, *All folders*, *Write access = Yes*. pCloud tiene que aprobarla.
3. En `config.ini`, `[cuenta]`, pon su `oauth_client_id` y `oauth_client_secret`, y deja `sesion =` vacío. (O elige la opción 2 del menú y pégalos cuando te los pida: los guarda él.)
4. Al ejecutar a mano se abre el navegador: inicias sesión (con tu 2FA), autorizas y pegas en la consola el código que te muestra pCloud.

El Client ID y el Client Secret identifican a la app, no a la cuenta: la misma app sirve para varias cuentas, cada una con su propio login.

**B) Token del navegador — mientras no tengas la app OAuth**
1. Entra en [my.pcloud.com](https://my.pcloud.com) con Chrome o Edge e inicia sesión.
2. Pulsa **F12** → pestaña **Network** → **F5** → escribe `eapi` en el filtro.
3. Pincha en una petición (`userinfo`, `listfolder`...). En la URL verás `auth=XXXX...`: copia la cadena **sin** `auth=`.
4. En `config.ini`, `[cuenta]`: `token_manual = XXXX...` y `sesion =` vacío.

No pulses *Cerrar sesión* en la web de pCloud: invalidaría el token.

**C) Email y contraseña — solo cuentas sin 2FA**
El programa te los pide en la consola. Para no escribirlos, crea tú un `key.ini` junto a `config.ini` con dos líneas: el email en la primera y la contraseña en la segunda. El programa solo lo lee y nunca lo modifica. Con 2FA activado esta forma **no funciona**: pCloud no acepta el código por esta vía.

En las tres, tras el primer login correcto la sesión se guarda **cifrada** en `config.ini` (`sesion = dpapi:...`) y `token_manual` se vacía solo. Si usaste `key.ini`, ya puedes borrarlo.

### 3. Primera ejecución

Haz doble clic en `sync_pcloud.bat`. Inicia sesión, muestra lo que hay en local y en la nube y el **PLAN** (qué borrará, creará y subirá).

> ⚠️ No es una simulación: justo después del PLAN empieza a borrar y subir. Para ver solo el plan: `sync_pcloud.bat --simular`.

Si quieres comprobar el bloqueo, corta la ejecución **cerrando la ventana con la X** (no con Ctrl+C, que la termina limpiamente) y vuelve a lanzarla: saldrá sin hacer nada (código 4) hasta que pasen 10 minutos.

### 4. Sincroniza

```
sync_pcloud.bat
```

Al final repite la comparación y, si todo coincide, escribe `VERIFICADO: nube y local son idénticos`, seguido del resumen de todas las carpetas.

---

## Uso

| Comando | Qué hace |
|---|---|
| `sync_pcloud.bat` | Sincroniza. Al terminar, la ventana se cierra sola tras una cuenta atrás de 60 s. |
| `sync_pcloud.bat --simular` | Solo muestra lo que haría, sin tocar la nube. |
| `sync_pcloud.bat --auto` | Sin preguntas ni pausa (para automatizar). |
| `sync_pcloud.bat --comparar tamano` / `sha1` | Ignora `comparar` del `config.ini` solo en esa ejecución. |
| `sync_pcloud_crear_tarea.bat` | Asistente de la tarea programada. |
| `sync_pcloud_encriptado.bat` | Menú del encriptado. También puedes **arrastrar** ficheros o carpetas encriptados encima para descifrarlos. |
| `sync_pcloud.bat --informe` | Solo regenera `estadisticas.html` y lo abre. No inicia sesión ni sincroniza; funciona aunque haya otra ejecución en marcha. |

Se pueden combinar: `sync_pcloud.bat --auto --comparar sha1`.

Al terminar sin `--auto`, la ventana **nunca se queda abierta**: hace una cuenta atrás y se cierra sola, haya ido bien o con errores (60 s, `ESPERA`), o a los 10 s si ya había otra ejecución en marcha o tras `--informe` (`ESPERA_OCUPADO`). Pulsar una tecla la cierra antes. Los errores quedan siempre en `sync_pcloud.log`. Los segundos se cambian al principio de `sync_pcloud.bat`.

### Ficheros en uso o recién modificados

Si un fichero lo tiene abierto otro programa (por ejemplo, una copia del NAS que aún se está escribiendo), Windows no deja leerlo: el programa lo marca **EN USO**, no lo sube y lo revisa en la próxima ejecución. Tampoco sube los ficheros modificados hace menos de `ignorar_recientes_min` minutos (60 por defecto), porque probablemente aún se están escribiendo. Ninguno de los dos casos cuenta como error: la carpeta termina como `OK, salvo N pendiente(s)`.

### Programador de tareas de Windows (por ejemplo, cada hora)

Haz doble clic en **`sync_pcloud_crear_tarea.bat`** (antes, ejecuta `sync_pcloud.bat` a mano una vez para iniciar sesión). Te pregunta:

1. **Cada cuánto**: 5, 15 o 30 minutos, cada hora, 6, 12 o 24 horas, u otro intervalo que escribas (`10m`, `2h`, `3d`...).
2. **Cuándo es la primera ejecución**: Intro = dentro de 2 minutos, `03:30` = hoy (o mañana si ya pasó), `24/12 03:30` = ese día.
3. **Cómo se ejecuta**:
   - *Con tu sesión de Windows iniciada* (recomendada): se abre **minimizada** en la barra de tareas y no pide contraseña.
   - *En segundo plano*, aunque no hayas iniciado sesión y sin ventana: pide tu contraseña de Windows (con cuenta Microsoft, la de la cuenta, no el PIN), que guarda Windows.

Crea la tarea **`script_sync_pcloud`** con tu usuario (así puede descifrar la sesión y ver las carpetas de red), sin límite de duración (para subidas de días), y si el PC estaba apagado a la hora prevista, se ejecuta en cuanto pueda. Si ya existe, te deja cambiarla o borrarla. Una frecuencia alta no hace daño: si una sincronización sigue en marcha, la siguiente ve el bloqueo y sale sin hacer nada (código 4).

Si prefieres crearla a mano: acción *Iniciar un programa* → `sync_pcloud.bat`, argumentos `--auto`, *Iniciar en*: la carpeta del programa, y con **tu mismo usuario de Windows**.

### Modo `sha1`

La primera vez es lenta: lee enteros los ficheros locales que coinciden en tamaño con la nube (lo limita la velocidad del disco) y pide a pCloud su SHA-1. Después solo recalcula lo que cambia. Una opción práctica: `comparar = tamano` en la tarea de cada hora y otra tarea semanal con `--auto --comparar sha1`. Aun en modo `tamano`, cada fichero que se **sube** se verifica por SHA-1.

---

## Cómo se ve

Cada pasada tiene 5 fases (`[1/5] LOCAL`, `[2/5] NUBE`, `[3/5] COMPARAR`, `[4/5] PLAN`, `[5/5] EJECUTAR`) y cada línea dice dónde ocurre: **LOCAL** (tu PC), **NUBE** (pCloud) o **LOCAL → NUBE** (subida). En la consola, cada tanda de mensajes lleva una cabecera con la fecha y la hora:

```
─── 2026-10-23 02:09:27 ───
[1/2] [█████████░░░]  77.04%   241.60 GB de 313.6 GB     1.4 MB/s (12 Mbps)   quedan 14 h 07 min    · Copia A 2026-10-06 (Completo).7z
[2/2] [██████░░░░░░]  51.29%   241.44 GB de 470.7 GB     1.4 MB/s (12 Mbps)   quedan 44 h 58 min    · Copia B 2026-10-08 (Completo).7z
TOTAL [███████░░░░░]  61.59%   483.04 GB de 784.3 GB     2.9 MB/s (24 Mbps)   quedan entre 29 h 32 min y 44 h 58 min – fin estimado entre mañana 07:42 y 23:07  · 0 de 2 terminados
```

Con varias subidas a la vez, el fin estimado es un margen: la primera hora supone que, al acabar un fichero, los demás aprovechan su velocidad; la segunda, que cada uno sigue a su ritmo. `esperando a pCloud` significa que el fichero ya se envió entero y pCloud lo está guardando.

Al terminar, con varias carpetas:

```
RESUMEN DE 3 CARPETAS
Documentos  →  pCloud:/Backup/Documentos   12 min       OK: nube = local
Fotos       →  pCloud:/Backup/Fotos        3 h 05 min   OK: nube = local
Obra        →  pCloud:/Backup/Obra         2 min        terminado CON ERRORES en algún fichero
```

En `sync_pcloud.log` cada línea lleva su fecha. Las líneas de progreso se guardan solo cada 5 minutos, y al arrancar, si el log supera `log_max_mb` (10 MB), se rota a `.log.1`, `.log.2`, `.log.3` (unos 40 MB como máximo).

---

## Estadísticas

Con `estadisticas = si` (por defecto), cada ejecución guarda en `estadisticas.db` (SQLite, junto a `config.ini`) qué ha hecho y regenera `estadisticas.html`. Ábrelo con doble clic: funciona sin Internet y no envía nada a ningún sitio.

**Qué se guarda**

| Dato | Cuánto tiempo |
|---|---|
| Cada fichero subido o borrado (tamaño, tiempo, velocidad media y pico, intentos, resultado) | 365 días |
| Cada ejecución por carpeta (subido, borrado, enviado, velocidades, pendientes, errores, resultado) | 365 días |
| Velocidad de subida minuto a minuto | 365 días |
| Tests de bajada | 365 días |
| Totales por día y carpeta (bytes y ficheros subidos y borrados) | Siempre |
| Espacio usado y total de la cuenta, uno por día | Siempre |

Las ejecuciones que no hacen nada (nube = local) no se guardan, para no llenarlo de filas vacías. Si una ejecución se corta, en la siguiente aparece como `CORTADA` con lo que llegó a subir. Las ejecuciones con `--simular` no se guardan.

**Test de bajada.** Al terminar, si se ha subido algo, descarga durante `test_bajada_segundos` (15 por defecto) el fichero más grande de esa ejecución: lo lee y lo descarta, no ocupa disco. Si lo subido no llega a 100 MB, usa el fichero más grande que ya haya en la nube en las carpetas de esa ejecución, para que la medida sea fiable. Mide la velocidad de bajada y comprueba que pCloud sirve el fichero. Si baja en menos de 1 segundo, se anota como «fichero demasiado pequeño para medir» y no cuenta en las gráficas. Si falla, solo avisa (no cambia el código de salida). `0` lo desactiva. Ojo: usa toda tu velocidad de bajada; un test largo (más de 30 segundos) puede cortar la subida de otro equipo que esté en la misma conexión.

```
[CUENTA] Espacio usado en pCloud: 1.4 TB de 2.0 TB (69.0 %)
[BAJADA] Test de bajada (15 s) del fichero recién subido: Copia 2026-11-21 (Completo).7z (38.2 GB)
[BAJADA] OK: 1.4 GB en 15 s → 96.0 MB/s (805 Mbps). pCloud sirve el fichero.
[ESTADÍSTICAS] Actualizado C:\sync_pcloud\estadisticas.html
```

**El informe (`estadisticas.html`)**

- **Avisos** arriba: carpetas sin una copia correcta en más de 24 h, última ejecución con errores o abortada (con el **motivo**, por ejemplo «la carpeta local no existe o no está accesible (\\NAS\copias)» o «se iban a borrar 350 ficheros de la nube y el límite es max_borrados = 200»), último test de bajada fallido, cuenta al 90 % o más.
- **Tarjetas**: espacio de la cuenta con previsión de cuándo se llena, última copia correcta de cada carpeta (con varios equipos, agrupada por equipo), subido y borrado hoy / este mes / este año, velocidad media y pico de los últimos 30 días, último test de bajada.
- **Gráficas**: volumen diario (30 días), mensual (con el acumulado) y anual; espacio de la cuenta; velocidad por ejecución (subida media, pico y bajada); minuto a minuto de una ejecución; velocidad media por hora del día y por día de la semana.
- **Filtros**: carpeta, periodo (7, 30, 90, 365 días, todo o entre dos fechas), Mbps o MB/s y qué series de velocidad mostrar. Se recuerdan al volver a abrir, salvo la unidad: siempre abre en Mbps.
- **Ver log local**: enlace a `sync_pcloud.log` de este equipo.
- **Errores explicados**: si una ejecución termina «Con errores», el aviso dice qué fichero falló y por qué, y cuántos sí se subieron. Todos quedan en la pestaña **Errores** y en el Excel.
- **Tablas** de ficheros subidos, borrados, ejecuciones, errores y tests de bajada, con búsqueda y orden por columnas.
- **Exportar a Excel**: descarga un `.xlsx` con **lo que estás viendo** (con los filtros aplicados), una hoja por tabla.
- Tema claro u oscuro según el de Windows. Las unidades se ajustan solas (MB, GB, TB, PB).

Si el programa se actualiza, `sync_pcloud.bat --informe` regenera el HTML sin esperar a la próxima sincronización.

### Varios equipos: estadísticas GENERAL y por equipo

Si varios PC suben al mismo pCloud, cada uno comparte sus estadísticas con los demás. En el `config.ini`:

```ini
estadisticas_nube = /sync_pcloud_estadisticas   ; una carpeta de pCloud solo para esto (la misma en todos los PC)
equipo = Oficina                                ; vacío = el nombre del PC en Windows
```

`estadisticas_nube` **viene puesta por defecto**, así que funciona sin tocar nada; con un solo equipo no molesta (el informe sale solo con ese equipo). Lo que se sube lleva los nombres de los ficheros (salvo en las carpetas con `encriptar_nombres = si`) y las líneas del log: si no quieres subir nada de esto a tu pCloud, déjala vacía y todo se queda en tu equipo.

- Cada equipo sube a esa carpeta su base de estadísticas, comprimida, con un nombre como `20261228-7f3a9c_Oficina.db.gz`: un código que no se repite y el nombre del equipo, para que veas de quién es cada fichero. La sube cuando ha subido o borrado algo, ha tenido errores o ha abortado, y si no, cada 6 horas como señal de vida.
- En cada ejecución baja las de los demás que hayan cambiado, a la carpeta `estadisticas_equipos` (junto a `config.ini`). Cada equipo solo escribe su fichero: nunca se pisan.
- El informe tiene arriba un **selector**: **GENERAL**, la suma de todos los equipos, que sale siempre al abrir, o **un equipo concreto**, tanto este como cualquiera de los demás (con los datos que este PC bajó la última vez; al lado pone de cuándo son). Cambia todo el informe y también el Excel.
- En GENERAL, las carpetas salen como «Equipo · carpeta», «Subido» y «Borrado de la nube» llevan debajo del total lo de cada equipo, las velocidades y los tests de bajada tienen una línea por equipo (cada uno tiene su conexión) y el Excel lleva una columna Equipo. El espacio de la cuenta se cuenta una sola vez.
- En GENERAL, las gráficas de volumen por día, por mes y por año tienen además **su propio selector de equipo**, que cambia solo esa gráfica. Al abrir salen todas con todos los equipos.
- **Señal de vida.** Si una ejecución dura más de 10 minutos, el equipo manda a pCloud sus estadísticas y su log en ese momento y luego **cada hora**, baja las de los demás y regenera su informe, sin parar la subida. Así una subida de varios días se ve en el informe como «subiendo desde hace 2 d 5 h · 620 GB de 1,1 TB (56 %) · quedan unas 40 h · señal hace 25 min». Mientras dé señal, esa carpeta no sale con el aviso de más de 24 h sin copia, y las demás de ese equipo dicen que esperan su turno.
- Avisos nuevos: un equipo que lleva más de 12 horas sin dar señal (apagado, o cortado a mitad de una subida), o que usa una versión más antigua del programa. Para que las subidas largas no lo hagan saltar, ese equipo tiene que tener la 2.19 o posterior.
- **Logs**: junto a su base, cada equipo sube un fichero de texto con su log de los **últimos 7 días** (`20261228-7f3a9c_Oficina.log.txt`). En los avisos y en «Última copia correcta», **Ver log en pCloud** abre esa carpeta en la web de pCloud, para leer el log de cualquier equipo desde el tuyo. Los logs no se bajan: solo se leen en pCloud.
- Si cambias `equipo =`, sus ficheros en la nube se renombran (el código no cambia). Si copias la carpeta del programa a otro PC, allí se crea un código nuevo. Para quitar un equipo retirado, borra su fichero de esa carpeta de pCloud.
- La carpeta tiene que estar fuera de todas las `remota` (el espejo la borraría): si no, el programa avisa y las estadísticas se quedan solo en local.
- En las carpetas con `encriptar_nombres = si`, lo que se sube a la nube (estadísticas y log) no lleva los nombres de los ficheros: los demás equipos ven «(nombre oculto)». En tu propio equipo los ves siempre.
- `--informe` usa las copias que ya tenga de los demás, sin conectarse.

---

## Encriptado

Cada carpeta `[sync ...]` puede subirse **encriptada**: se encripta en tu PC mientras se sube, y en pCloud solo queda el fichero encriptado. Sin la clave nadie puede abrirlo, tampoco pCloud.

Todo se gestiona con **`sync_pcloud_encriptado.bat`**:

```
  ═══════════════════  sync_pcloud · ENCRIPTADO  ═══════════════════
    1) Descifrar fichero(s)
    2) Descifrar una carpeta (con sus subcarpetas)
    3) Activar, desactivar o cambiar el encriptado de una carpeta sincronizada con la nube
    4) Cambiar la clave
    0) Salir
```

- **La primera vez** pide la clave (dos veces) y luego pregunta qué carpetas quieres encriptar. La clave se guarda en `config.ini` (`clave_encriptado`, en `[cuenta]`), cifrada con DPAPI: solo vale para tu usuario de Windows en ese PC. **Apúntala en un sitio seguro: si se pierde, nadie puede recuperar los ficheros encriptados.** En otro PC, la herramienta te la vuelve a pedir.
- **1 y 2 (descifrar):** eliges con las ventanas de Windows el fichero o la carpeta, y dónde dejarlo descifrado. Con una carpeta recorre todas sus subcarpetas y deja el mismo árbol. Los ficheros que no estén encriptados se copian tal cual, nunca sobrescribe nada y avisa si la clave no es la correcta o el fichero está dañado. También puedes **arrastrar** ficheros o carpetas encima del `.bat`.
- **3 (encriptado de una carpeta):** sin encriptar, encriptada con los nombres visibles (`documento.pdf.cry`) o encriptada con los nombres también encriptados (ilegibles en la web de pCloud). Al cambiarlo, **borra de pCloud el contenido de esa carpeta** (tras pedirte que escribas `SI`) y la próxima sincronización la vuelve a subir entera. Si no puede borrarlo, te dice que lo hagas desde la web.
- **4 (cambiar la clave):** borra de pCloud el contenido de todas las carpetas encriptadas, para que se vuelvan a subir con la clave nueva. Así nunca quedan dos claves mezcladas.
- Si hay una sincronización en marcha, las opciones 3 y 4 no cambian nada y te piden que esperes.

En `config.ini` queda así (lo escribe la herramienta):

```ini
[sync Obra]
local = D:\Obra
remota = /Backup/Obra
encriptado = si
encriptar_nombres = no
```

**Cómo se comporta la sincronización con una carpeta encriptada:**

- Compara sin descargar nada: el tamaño encriptado se calcula exacto. En modo `sha1` usa la huella guardada al subir; si no la tiene (por ejemplo, en un PC nuevo), lee solo los 32 primeros bytes del fichero en pCloud y vuelve a encriptar el fichero local para comparar.
- **No mezcla claves**: en cada ejecución intenta descifrar el principio de un fichero que ya esté encriptado en esa carpeta. Si la clave actual no lo descifra (por ejemplo, porque en otro PC se escribió otra), esa carpeta no se sincroniza y te lo dice.
- **Nunca sube en claro lo que debe ir encriptado**: si no hay clave, o no se puede leer, esa carpeta no se sincroniza (las demás sí) y el RESUMEN lo marca como error.
- Lo que haya en la nube en el otro modo (ficheros sin encriptar en una carpeta encriptada, o `.cry` en una que ya no lo está) **no se toca**: avisa para que lo borres con la opción 3 o desde la web.
- El test de bajada comprueba además que el fichero bajado se descifra bien con tu clave.
- Los nombres encriptados tienen un límite de unos 143 caracteres por nombre; los que lo superan no se suben y se avisa.

**Compatible con rclone.** El formato es el de [rclone crypt](https://rclone.org/crypt/) (XSalsa20-Poly1305 en bloques de 64 KiB, clave derivada con scrypt). Probado en los dos sentidos con rclone 1.68. Para descifrar con rclone, crea un remoto `crypt` sobre tu pCloud con tu misma clave como `password` y sin `password2`, y además:

| En `config.ini` | En rclone |
|---|---|
| `encriptar_nombres = no` | `filename_encryption = off` y `suffix = .cry` |
| `encriptar_nombres = si` | `filename_encryption = standard` y `directory_name_encryption = true` (los valores por defecto) |

Con eso puedes incluso montar la carpeta encriptada como una unidad (`rclone mount`) y ver los ficheros descifrados al vuelo.

## Seguridades

- **Una ejecución a la vez**: mientras corre, renueva cada 5 min un bloqueo de 10 min en `config.lock`. Tras un corte de luz o un cierre brusco no arranca otra hasta que vencen esos 10 minutos; nunca queda bloqueado para siempre.
- **Carpeta local inexistente** (por ejemplo, un disco desconectado): aborta, para no vaciar la nube.
- **`excluir`**: ficheros o carpetas que se ignoran: ni se suben ni se borran de la nube (si es una carpeta, tampoco lo que tenga dentro). En `[opciones]` vale para todas las carpetas; dentro de una `[sync ...]`, solo para esa, y se suma a lo general. Ejemplo para GoodSync: `excluir = _gsdata_`.
- **`max_borrados`**: si una pasada fuese a borrar más ficheros que ese número, aborta sin tocar nada. Se aplica a cada carpeta por separado.
- **Carpetas de la nube solapadas o repetidas** entre secciones `[sync ...]`: no hace nada y lo explica.
- Si una subcarpeta local no se puede leer, **no se borra** su copia en la nube.
- Los ficheros **en uso** o **recién modificados** no se suben a medias: se dejan para la próxima ejecución.
- Al sobrescribir un fichero, pCloud guarda la versión anterior como **revisión**.
- Una carpeta marcada para encriptar **nunca se sube sin encriptar**: sin clave, no se sincroniza.

## Códigos de salida

| Código | Significado |
|---|---|
| 0 | Todo correcto. |
| 1 | Terminó, pero algún fichero dio error (ver `sync_pcloud.log`). Los ficheros en uso o recientes **no** cuentan como error. |
| 2 | Error de configuración, de red, o falta Python. |
| 3 | Abortado por seguridad (carpeta local inexistente o `max_borrados`). |
| 4 | Ya había otra ejecución en marcha, o bloqueo de 10 min tras un corte. |
| 5 | Hay que iniciar sesión: ejecuta el `.bat` **a mano**, sin `--auto`. |

## Problemas frecuentes

- **"No hay una sesión válida de pCloud" (código 5)**: la sesión caducó o se cerró en la web. Repite el paso 2 y ejecuta a mano.
- **"No se puede descifrar la sesión guardada"**: se está ejecutando con otro usuario de Windows o en otro PC. Deja `sesion =` vacío y vuelve a iniciar sesión con el usuario correcto.
- **"marcada para subirse ENCRIPTADA, pero no hay clave" o "la clave guardada no se puede leer"**: abre `sync_pcloud_encriptado.bat` y escribe la clave (en otro PC, la misma de siempre).
- **"Ya hay otra ejecución en marcha" / "se cortó sin terminar" (código 4)**: es normal. Espera a que termine la otra, o a que pasen los 10 minutos tras un corte.

## Limitaciones

- **Si se corta una subida**, se reintenta al cabo de 1, 5 y 15 minutos. Si internet sigue sin funcionar, el resto de ficheros no espera tanto y se deja para la siguiente ejecución.
- **Una subida cortada empieza desde cero** en cada intento: la API pública de pCloud no documenta subidas reanudables. No se corrompe nada; el fichero incompleto se detecta por tamaño o SHA-1 y se repite.
- **El login con contraseña no admite 2FA** (pCloud responde siempre *Please provide 'code'*). Con 2FA usa OAuth o el token del navegador.
- Solo **Windows**. En otros sistemas el programa funciona, pero guarda la sesión **sin cifrar**.
- Sincronización **en un solo sentido** (local → nube). Para comparar no descarga nada; lo único que baja es el test de bajada (se descarta al leerlo, y se desactiva con `test_bajada_segundos = 0`) y, en carpetas encriptadas con `comparar = sha1`, los 32 primeros bytes de los ficheros que no estén en la caché.
- El **espacio de la cuenta** es el total que informa pCloud (todo lo de la cuenta), no solo lo que sincroniza este programa.

## Licencia

[MIT](LICENSE).

API de pCloud: <https://docs.pcloud.com>
