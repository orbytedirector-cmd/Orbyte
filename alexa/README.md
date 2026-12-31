# Skill de Alexa de Orbyte

`lambda_function.py` es el código de la Lambda de AWS (región us-east-2) que usa la skill «Orbyte».
Este archivo es la copia de respaldo: lo que corre de verdad es lo que está desplegado en AWS.
`modelo_interaccion.json` es el modelo de interacción completo (se pega entero en la consola de Alexa).

## Cómo se usa (versión 2, 17-12-2026)

- **Abrir:** «Alexa, abre orbi» (nombre de invocación). «Alexa, abre mi app», «Alexa, quiero
  escuchar música» y «Alexa, quiero oír música» funcionan con rutinas de la app Alexa (ver abajo).
- **Al abrir** pregunta «¿Qué ponemos?» y basta con el nombre («Death», «top 5 de Metallica»). En Echo Show, además, tarjetas.
  «Menú» vuelve a él en cualquier momento sin cerrar la skill.
- **Orbitron** (IA): «arma una playlist de rock para manejar».
- **Búsqueda directa** (sin IA): «pon Soda Stereo» (artista, en aleatorio), «pon el disco Signos» (en orden),
  «pon la canción Persiana Americana» (suena una vez). Si no encuentra nada, ofrece Orbitron.
- **Playlists** de la cuenta de la clave (propias, compartidas, recomendadas): «mis playlists», «la playlist Mago»,
  «reproduce de forma aleatoria la playlist Mago».
- **Mientras suena** (sin nombrar la skill): siguiente, anterior, pausa, continúa, vuelve a empezar, aleatorio,
  quita el aleatorio, repite (la lista), deja de repetir.
- **Pidiéndoselo a la skill** («Alexa, pídele a orbi …»): qué está sonando, repite esta canción,
  modo infinito / desactiva el modo infinito, más de este artista, más de Cerati.

Por defecto la lista se repite al terminar. El modo infinito (manual) en cambio sigue con música parecida de la
biblioteca (mismos artistas y géneros), sin repetir lo que ya está en la cola.

La cola vive en el servidor (`alexa_colas.py`, tabla `alexa_colas`, últimas 30 por usuario); el token de cada
pista lleva solo `{c: cola, i: posición, t: pista, s: nonce}`.

## Actualizar

1. Lambda: AWS → **Lambda** → la función → **Code** → `lambda_function.py` → reemplazar todo → **Deploy**.
2. Modelo: consola de Alexa → la skill → **Build** → **Interaction Model** → **JSON Editor** → reemplazar todo por
   `modelo_interaccion.json` → **Save** → **Build skill**. Si el nombre de invocación «orbi» no es
   aceptado, cambiarlo por «mi orbi» (y actualizar `INVOCACION` en la Lambda).
   Para que reconozca los artistas de la biblioteca se pega la salida de `generar_modelo.py` (no se sube al repo).
3. Rutinas (app Alexa → Más → Rutinas → +): «Al decir» = «abre mi app» / «quiero escuchar música» /
   «quiero oír música»; acción = **Skills** → Orbyte (o **Personalizado** → «abre orbi»).

## Configuración (en la Lambda, nunca en este repo)

- `ORBYTE_BASE_URL`: URL pública del Funnel, sin barra final.
- `ORBYTE_TOKEN`: clave de Alexa (`alx_…`), generada en el servidor con `./clave_alexa.sh generar`.
  La cuenta de Orbyte que usa se cambia con `./clave_alexa.sh cuenta` (Enter = el administrador).
- `DYNAMODB_TABLE_NAME` (opcional): por defecto `OrbyteAlexaSkillState`.

## Diagnóstico

- En el servidor: `./clave_alexa.sh estado` muestra cuándo usó Alexa la clave por última vez;
  `journalctl -u orbyte.service | grep -i alexa` muestra las búsquedas (`[alexa] búsqueda '…' → …`).
- En CloudWatch: `Reproduciendo cola N (…)`, `PlaybackNearlyFinished: token=… → i=… t=…` (o `fin`), y
  `ai/playlist OK en N ms` o el motivo de la falla.
- Ojo (bug del 14-12): los eventos de AudioPlayer no tienen sesión; leer `session_attributes` en un `can_handle`
  revienta todos esos eventos y la música se corta tras la primera pista. Usar `_sesion()`.
