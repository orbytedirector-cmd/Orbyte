# Skill de Alexa (Orbitron por voz)

`lambda_function.py` es el código de la Lambda de AWS (región us-east-2) que usa la skill «Orbyte».
Este archivo es la copia de respaldo: lo que corre de verdad es lo que está desplegado en AWS.

## Actualizar la Lambda

1. AWS → **Lambda** → la función → pestaña **Code** → `lambda_function.py`.
2. Reemplazar todo el contenido por el de este archivo y tocar **Deploy**.

## Configuración (en la Lambda, nunca en este repo)

- `ORBYTE_BASE_URL`: URL pública del Funnel, sin barra final.
- `ORBYTE_TOKEN`: clave de Alexa (`alx_…`), generada en el servidor con `./clave_alexa.sh generar`.
- `DYNAMODB_TABLE_NAME` (opcional): por defecto `OrbyteAlexaSkillState`.

## Diagnóstico

- En el servidor: `./clave_alexa.sh estado` muestra cuándo usó Alexa la clave por última vez.
- En CloudWatch, cada pedido deja `ai/playlist OK en N ms` o el motivo de la falla (conexión, plazo agotado, clave).

## Playlists por voz (14-12-2026)

«Alexa, abre Orbitron» → «reproduce la playlist ballads» (o de una vez: «Alexa, pídele a Orbitron la playlist ballads»).
Busca por palabras clave entre las playlists de la cuenta de la clave (propias, compartidas y recomendadas de
Descubrir). Una clara → suena; varias → las ofrece numeradas («la dos»); ninguna → lee el listado de a 6, las más
escuchadas primero («más» para las siguientes). En el Echo Show también se ven y se tocan. «en aleatorio»,
«random» o «mezclada» la desordena.

Para activarlo, además de actualizar la Lambda:

1. Consola de Alexa (developer.amazon.com/alexa/console/ask) → la skill → **Build** → **Interaction Model** →
   **JSON Editor**.
2. Reemplazar todo por `modelo_interaccion.json` (modelo completo, ya incluye las intenciones de `intenciones_playlists.json`).
3. **Save** → **Build skill**.

La cuenta de Orbyte que usa la clave se cambia sin tocar AWS: `./clave_alexa.sh cuenta` (Enter = el administrador).
