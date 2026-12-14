import os
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response

MODEL_NAME = os.environ.get("WHISPER_MODEL", "base")
DEVICE = os.environ.get("WHISPER_DEVICE", "cpu")
COMPUTE = os.environ.get("WHISPER_COMPUTE", "int8")
THREADS = int(os.environ.get("WHISPER_THREADS", "4"))
# beam_size: 5 es más preciso pero 2-3x más lento en CPU. Greedy (1) es el mejor
# compromiso en el plan Free.
BEAM = int(os.environ.get("WHISPER_BEAM", "1"))
MAX_AUDIO_MB = int(os.environ.get("MAX_AUDIO_MB", "100"))
# Contenido de un cookies.txt (formato Netscape) o ruta a un archivo de cookies.
# YouTube suele bloquear IPs de datacenter: con cookies de una sesión logueada funciona.
YT_COOKIES = os.environ.get("YT_COOKIES", "")
# Argumentos extra para el extractor de yt-dlp, p. ej. "youtube:player_client=tv".
YT_EXTRACTOR_ARGS = os.environ.get("YT_EXTRACTOR_ARGS", "")
# Duración de cada trozo de audio. Videos largos se parten para no transcribir
# todo de una sola vez (memoria y tiempos del plan Free).
CHUNK_SECONDS = int(os.environ.get("CHUNK_SECONDS", "600"))
# Tiempo de vida de los jobs de /api/split antes de borrar sus archivos.
JOB_TTL_SECONDS = int(os.environ.get("JOB_TTL_SECONDS", "3600"))

model = None
JOBS = {}
STARTED_AT = time.time()

app = FastAPI(title="whisper-webservice", version="1.2.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def load_model():
    global model
    from faster_whisper import WhisperModel

    model = WhisperModel(
        MODEL_NAME, device=DEVICE, compute_type=COMPUTE, cpu_threads=THREADS
    )


def transcribe(path: Path) -> str:
    segments, _info = model.transcribe(
        str(path),
        beam_size=BEAM,
        vad_filter=True,
        condition_on_previous_text=False,
    )
    return "".join(seg.text for seg in segments).strip()


def split_audio(src: Path, outdir: Path) -> list:
    """Parte el audio en trozos WAV de CHUNK_SECONDS con ffmpeg."""
    outdir.mkdir(parents=True, exist_ok=True)
    pattern = str(outdir / "chunk_%03d.wav")
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(src),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-f",
        "segment",
        "-segment_time",
        str(CHUNK_SECONDS),
        "-reset_timestamps",
        "1",
        "-c:a",
        "pcm_s16le",
        pattern,
    ]
    subprocess.run(cmd, check=True, capture_output=True)
    return sorted(outdir.glob("chunk_*.wav"))


def transcribe_long(path: Path, outdir: Path) -> str:
    """Transcribe por trozos y une el texto; si no se puede partir, transcribe entero."""
    try:
        chunks = split_audio(path, outdir)
    except Exception:
        chunks = []
    if len(chunks) <= 1:
        return transcribe(path)
    texts = [transcribe(chunk) for chunk in chunks]
    return " ".join(text for text in texts if text).strip()


def transcribe_audio_bytes(data: bytes, suffix: str) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        src = tmpdir / f"audio{suffix}"
        src.write_bytes(data)
        return transcribe_long(src, tmpdir / "chunks")


def cookies_file(outdir: Path):
    """Escribe/ubica el cookies.txt de YT_COOKIES. Devuelve None si no hay."""
    if not YT_COOKIES:
        return None
    if Path(YT_COOKIES).is_file():
        return YT_COOKIES
    path = outdir / "cookies.txt"
    path.write_text(YT_COOKIES, encoding="utf-8")
    return str(path)


def ensure_deno():
    """Descarga el binario de deno a /tmp si no hay runtime JS disponible (solo Linux)."""
    import sys
    import urllib.request
    import zipfile

    if not sys.platform.startswith("linux"):
        return None
    target = Path(tempfile.gettempdir()) / "deno"
    if target.exists():
        return str(target)
    url = (
        "https://github.com/denoland/deno/releases/latest/download/"
        "deno-x86_64-unknown-linux-gnu.zip"
    )
    zip_path = target.with_suffix(".zip")
    try:
        urllib.request.urlretrieve(url, zip_path)
        with zipfile.ZipFile(zip_path) as z:
            z.extract("deno", path=target.parent)
        target.chmod(0o755)
        return str(target)
    except Exception:
        return None


def js_runtime_args() -> list:
    """yt-dlp necesita un runtime JS (deno/node) para resolver los desafíos de YouTube."""
    for name in ("deno", "node"):
        path = shutil.which(name)
        if path:
            return ["--js-runtimes", f"{name}:{path}"]
    deno = ensure_deno()
    if deno:
        return ["--js-runtimes", f"deno:{deno}"]
    return []


async def download_audio(url: str, outdir: Path) -> Path:
    """Descarga el audio de `url` con yt-dlp dentro de outdir."""
    import asyncio

    cookies = cookies_file(outdir)
    extra = ["--cookies", cookies] if cookies else []
    if YT_EXTRACTOR_ARGS:
        extra += ["--extractor-args", YT_EXTRACTOR_ARGS]
    proc = await asyncio.create_subprocess_exec(
        "yt-dlp",
        "-x",
        "--audio-format",
        "mp3",
        "--audio-quality",
        "5",
        "--no-playlist",
        *(await run_in_threadpool(js_runtime_args)),
        *extra,
        "-o",
        str(outdir / "%(id)s.%(ext)s"),
        url,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise HTTPException(502, f"yt-dlp falló: {stderr.decode(errors='ignore')[:500]}")

    candidates = sorted(outdir.glob("*.mp3"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not candidates:
        raise HTTPException(502, "yt-dlp no generó audio")
    return candidates[0]


def cleanup_jobs() -> None:
    now = time.time()
    for job_id in list(JOBS):
        job = JOBS[job_id]
        if now - job["created"] > JOB_TTL_SECONDS:
            shutil.rmtree(job["dir"], ignore_errors=True)
            JOBS.pop(job_id, None)


@app.get("/")
def health():
    return {
        "ok": True,
        "model": MODEL_NAME,
        "device": DEVICE,
        "compute": COMPUTE,
        "chunkSeconds": CHUNK_SECONDS,
        "jobs": len(JOBS),
        "uptimeSeconds": int(time.time() - STARTED_AT),
    }


@app.post("/api/split")
async def api_split(
    url: str = Form(None),
    audio_file: UploadFile = File(None),
):
    """Descarga (o recibe) el audio y lo parte en trozos listos para transcribir."""
    if not url and not audio_file:
        raise HTTPException(400, "envía `url` o `audio_file`")

    cleanup_jobs()
    job_dir = Path(tempfile.mkdtemp(prefix="whisper-job-"))
    try:
        if url:
            src = await download_audio(url, job_dir)
        else:
            raw = await audio_file.read()
            if len(raw) > MAX_AUDIO_MB * 1024 * 1024:
                raise HTTPException(413, f"audio mayor a {MAX_AUDIO_MB} MB")
            src = job_dir / f"audio{Path(audio_file.filename or 'clip.mp3').suffix or '.mp3'}"
            src.write_bytes(raw)

        chunks = await run_in_threadpool(split_audio, src, job_dir / "chunks")
        if not chunks:
            raise HTTPException(500, "no se pudo dividir el audio")
    except Exception:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise

    job_id = uuid.uuid4().hex
    JOBS[job_id] = {"dir": job_dir, "chunks": chunks, "created": time.time()}
    return {"jobId": job_id, "chunks": len(chunks)}


@app.get("/api/chunk/{job_id}/{index}")
def api_chunk(job_id: str, index: int):
    """Entrega un trozo de audio del job."""
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "job no encontrado o expirado")
    chunks = job["chunks"]
    if index < 0 or index >= len(chunks):
        raise HTTPException(404, "trozo fuera de rango")
    chunk = chunks[index]
    return FileResponse(chunk, media_type="audio/wav", filename=chunk.name)


@app.post("/api/download")
async def api_download(url: str = Form(...)):
    """Descarga el audio de `url` (yt-dlp) y lo devuelve como archivo mp3."""
    outdir = Path(tempfile.mkdtemp(prefix="whisper-dl-"))
    try:
        src = await download_audio(url, outdir)
        data = src.read_bytes()
        filename = src.name
    finally:
        shutil.rmtree(outdir, ignore_errors=True)
    return Response(
        content=data,
        media_type="audio/mpeg",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.delete("/api/job/{job_id}")
def api_job_delete(job_id: str):
    job = JOBS.pop(job_id, None)
    if job:
        shutil.rmtree(job["dir"], ignore_errors=True)
    return {"ok": True}


@app.post("/api/transcribe")
async def api_transcribe(
    audio_file: UploadFile = File(None),
    url: str = Form(None),
):
    if not audio_file and not url:
        raise HTTPException(400, "envía `audio_file` (multipart) o `url`")

    if url:
        with tempfile.TemporaryDirectory() as tmp:
            outdir = Path(tmp)
            src = await download_audio(url, outdir)
            text = await run_in_threadpool(transcribe_long, src, outdir / "chunks")
        return {"text": text}

    raw = await audio_file.read()
    if len(raw) > MAX_AUDIO_MB * 1024 * 1024:
        raise HTTPException(413, f"audio mayor a {MAX_AUDIO_MB} MB")
    name = audio_file.filename or "clip.mp3"
    suffix = Path(name).suffix or ".mp3"
    try:
        # La transcripción es CPU pura: fuera del event loop para no bloquear el server.
        text = await run_in_threadpool(transcribe_audio_bytes, raw, suffix)
    except Exception as e:
        raise HTTPException(500, f"transcripción falló: {e}")
    if not text:
        raise HTTPException(422, "no se detectó voz en el audio")
    return {"text": text}
