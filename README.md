# whisper-render

Servicio de transcripción (faster-whisper) listo para Render, compatible con el cliente node.

## Endpoints

- `GET /` — health + modelo cargado.
- `POST /api/transcribe`:
  - multipart `audio_file=<archivo>` (compatible con `pipeline-transcribe.mjs`), **o**
  - form `url=<video/x>` (flujo con yt-dlp + ffmpeg; el audio largo se parte en trozos y se unen las transcripciones).
  - Respuesta JSON: `{"text": "..."}`.
- `POST /api/download` — form `url=<video/x>`: descarga el audio con yt-dlp y lo devuelve como mp3.
- `POST /api/split`:
  - form `url=<video/x>` **o** multipart `audio_file=<archivo>`.
  - Descarga (si hace falta) y parte el audio en trozos de `CHUNK_SECONDS` (default 600 s).
  - Respuesta JSON: `{"jobId": "...", "chunks": N}`.
- `GET /api/chunk/<jobId>/<index>` — devuelve un trozo de audio.
- `DELETE /api/job/<jobId>` — borra los archivos del job (también expiran a los `JOB_TTL_SECONDS`, default 1 h).

## Cookies de YouTube

Si `yt-dlp` falla con `403`/`429` ("Too Many Requests", "PO Token"), YouTube está bloqueando la IP del servidor.
Exportá las cookies de una sesión logueada (extensión tipo "Get cookies.txt LOCALLY") y cargalas en Render
como variable de entorno `YT_COOKIES` con el contenido completo del `cookies.txt`.

## Runtime de JavaScript

yt-dlp necesita un runtime JS (deno o node) para los desafíos de YouTube. El servicio detecta `deno`/`node`
en el PATH y, si no hay, descarga deno a `/tmp` al primer uso (solo Linux). Los argumentos del extractor
se pueden forzar con `YT_EXTRACTOR_ARGS`, p. ej. `youtube:player_client=tv`.

## Deploy en Render

El Blueprint (`render.yaml`) usa el runtime nativo **Python 3** y declara explícitamente:

- Build Command: `pip install -r requirements.txt`
- Start Command: `uvicorn main:app --host 0.0.0.0 --port $PORT --workers 1`

`.python-version` fija Python 3.12. El runtime nativo de Render ya incluye `ffmpeg`,
necesario para el endpoint `url=`.

1. En Render → New → Blueprint usá `render.yaml`. Si el servicio ya existe,
   agregalo al Blueprint (o adoptá el recurso) y sincronizalo para que Render
   aplique el `startCommand` correcto.
2. Primer boot descarga el modelo de HuggingFace (tarda unos minutos).
3. Base URL resultante, p. ej. `https://whisper-webservice.onrender.com`.

### Si el servicio sigue ejecutando `npm start`

Un log con `Running 'npm start'` y `ENOENT ... package.json` indica que el Start
Command quedó configurado como el de un servicio Node.js, aunque el build sea
Python. Este repo incluye un `package.json` mínimo cuyo script `start` llama a
`uvicorn`, así que ese comando también arranca la API sin tener que tocar el
dashboard. Aun así, se recomienda dejar en Settings el Start Command con el
comando `uvicorn ...` indicado arriba: es la configuración que usa el Blueprint.

### Docker (opcional)

El `Dockerfile` queda disponible para builds locales o si preferís cambiar el
Runtime a `Docker`: usa `python:3.12-slim`, instala `ffmpeg` y su `CMD` ya es el
mismo `uvicorn ...`. En runtime Docker, Render ejecuta el `CMD` del Dockerfile,
no los campos `buildCommand` / `startCommand` del Blueprint.

Referencias:
[Blueprint spec](https://render.com/docs/blueprint-spec),
[Blueprints / sync](https://render.com/docs/infrastructure-as-code),
[native runtimes](https://render.com/docs/native-runtimes),
[Python version](https://render.com/docs/python-version).

## Probar

```bash
curl -F "audio_file=@clip.mp3" https://<tu-servicio>.onrender.com/api/transcribe
```

## Pipeline node (cliente)

```powershell
$env:WHISPER_URL="https://<tu-servicio>.onrender.com/api/transcribe"
node pipeline-transcribe.mjs   # resumible: mp3 ya cacheados se re-transcriben solos
```

## Notas / rendimiento (plan Free: 0.1 CPU, 512 MB)

- `base` (default): ~74 MB RAM int8, ~1–3 min por clip de 1–2 min. Es lo más seguro para el plan Free.
- Si querés más precisión: cambia `WHISPER_MODEL=small` (~486 MB, lento en CPU Free).
- Los cold starts vuelven a descargar el modelo (sin disco persistente en Free).
- El pool de `media/audio/*.mp3` ya extraído por el pipeline local se reutiliza;
  solo se re-suben los que faltan transcribir.
