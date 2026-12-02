import base64
import json
import logging
import mimetypes
import os
import tempfile
import urllib.error
import urllib.request
from time import perf_counter
from pathlib import Path
from threading import RLock

from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from faster_whisper import WhisperModel
from faster_whisper.utils import available_models
from pydantic import BaseModel, Field

import paddle_ocr

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

MODEL_SIZE = os.getenv("WHISPER_MODEL", "large-v3-turbo")
AVAILABLE_MODELS = frozenset(available_models())
if MODEL_SIZE not in AVAILABLE_MODELS:
    raise ValueError(f"Unbekanntes Whisper-Modell: {MODEL_SIZE}")
MAX_AUDIO_BYTES = 100 * 1024 * 1024
MAX_IMAGE_BYTES = 20 * 1024 * 1024
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
SUPPORTED_SUFFIXES = {
    ".aac",
    ".flac",
    ".m4a",
    ".mp3",
    ".mp4",
    ".mpeg",
    ".ogg",
    ".wav",
    ".webm",
    ".wma",
}
EDENAI_API_URL = "https://api.edenai.run/v3/universal-ai"
EDENAI_API_KEY = os.getenv("EDENAI_API_KEY", "").strip()
EDENAI_IMAGE_MODEL = os.getenv(
    "EDENAI_IMAGE_MODEL", "image/generation/ovhcloud/stable-diffusion-xl-base-v10"
)
EDENAI_CHAT_URL = "https://api.edenai.run/v3/chat/completions"
EDENAI_VISION_MODEL = os.getenv("EDENAI_VISION_MODEL", "google/gemma-4-31b-it")
IMAGE_TO_TEXT_PROMPT = (
    "Transkribiere den gesamten Text in diesem Bild exakt und in Lesereihenfolge. "
    "Gib ausschließlich den erkannten Text aus, ohne Erklärungen. "
    "Wenn kein Text vorhanden ist, gib nichts aus."
)
MAX_PROMPT_LENGTH = 1000
MAX_GENERATED_IMAGE_BYTES = 20 * 1024 * 1024
_model: WhisperModel | None = None
_model_name: str | None = None
_model_lock = RLock()

app = FastAPI(title="Leser OCR & Audio")


class ImageGenerationRequest(BaseModel):
    prompt: str = Field(max_length=MAX_PROMPT_LENGTH)


def get_model(model_size: str) -> WhisperModel:
    global _model, _model_name
    with _model_lock:
        if _model is None or _model_name != model_size:
            _model = None
            _model_name = None
            _model = WhisperModel(model_size, device="cpu", compute_type="int8")
            _model_name = model_size
    return _model


def transcribe_file(path: str, language: str, model_size: str) -> dict[str, Any]:
    with _model_lock:
        model = get_model(model_size)
        started_at = perf_counter()
        segments, info = model.transcribe(
            path,
            beam_size=5,
            language=None if language == "auto" else language,
        )
        text = " ".join(segment.text.strip() for segment in segments).strip()
        processing_seconds = perf_counter() - started_at
    prob = getattr(info, "language_probability", None)
    return {
        "text": text,
        "language": info.language,
        "languageProbability": round(float(prob), 3) if prob is not None else None,
        "duration": info.duration,
        "processingSeconds": processing_seconds,
        "model": model_size,
    }


@app.get("/api/health")
def health() -> dict[str, str | bool]:
    return {
        "status": "ready",
        "modelLoaded": _model is not None,
        "model": _model_name or MODEL_SIZE,
        "paddleOcrAvailable": paddle_ocr.is_available(),
        "imageGenerationAvailable": bool(EDENAI_API_KEY),
        "imageToTextAvailable": bool(EDENAI_API_KEY),
    }


def _download_bytes(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read(MAX_GENERATED_IMAGE_BYTES + 1)


def _image_bytes_from_output(output: dict[str, Any]) -> bytes:
    items = output.get("items")
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        raise ValueError("Die Antwort enthält keine Bilddaten.")
    image = items[0].get("image")
    resource_url = items[0].get("image_resource_url")
    if isinstance(image, str) and image.startswith(("http://", "https://")):
        return _download_bytes(image)
    if isinstance(resource_url, str) and resource_url.startswith(("http://", "https://")):
        return _download_bytes(resource_url)
    if isinstance(image, str) and image:
        payload = image.split(",", 1)[1] if image.startswith("data:") else image
        return base64.b64decode(payload)
    raise ValueError("Die Antwort enthält keine Bilddaten.")


def _image_media_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    raise ValueError("Das generierte Bildformat wird nicht unterstützt.")


def generate_image(prompt: str) -> tuple[bytes, str]:
    body = json.dumps({"model": EDENAI_IMAGE_MODEL, "input": {"text": prompt}}).encode("utf-8")
    request = urllib.request.Request(
        EDENAI_API_URL,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {EDENAI_API_KEY}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=180) as response:
        result = json.load(response)
    if result.get("status") != "success":
        logger.error("Eden AI image generation failed: %s", result.get("error"))
        raise RuntimeError("Eden AI hat keine Bilder geliefert.")
    output = result.get("output")
    if not isinstance(output, dict):
        raise ValueError("Die Antwort enthält keine Bilddaten.")
    image = _image_bytes_from_output(output)
    if not image or len(image) > MAX_GENERATED_IMAGE_BYTES:
        raise ValueError("Das generierte Bild hat eine ungültige Größe.")
    return image, _image_media_type(image)



def recognize_text_with_vision(image: bytes, media_type: str) -> str:
    data_url = f"data:{media_type};base64,{base64.b64encode(image).decode('ascii')}"
    body = json.dumps(
        {
            "model": EDENAI_VISION_MODEL,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": IMAGE_TO_TEXT_PROMPT},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                }
            ],
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        EDENAI_CHAT_URL,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {EDENAI_API_KEY}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=180) as response:
        result = json.load(response)
    try:
        content = result["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as error:
        raise ValueError("Die Antwort enthält keinen Text.") from error
    return content if isinstance(content, str) else ""


@app.post("/api/ocr")
async def ocr_image(
    file: UploadFile = File(...),
    language: str = Form("auto"),
) -> dict[str, Any]:
    if not paddle_ocr.is_available():
        raise HTTPException(
            status_code=503,
            detail="PaddleOCR ist nicht installiert. Bitte requirements.txt installieren.",
        )
    if language not in paddle_ocr.SUPPORTED_UI_LANGUAGES:
        raise HTTPException(status_code=422, detail="Bitte wähle eine unterstützte OCR-Sprache.")

    filename = Path(file.filename or "image").name
    suffix = Path(filename).suffix.lower()
    if suffix not in IMAGE_SUFFIXES:
        raise HTTPException(status_code=415, detail="Dieses Bildformat wird nicht unterstützt.")

    content = await file.read(MAX_IMAGE_BYTES + 1)
    await file.close()
    if len(content) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="Das Bild darf höchstens 20 MB groß sein.")

    temporary_path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as temporary_file:
            temporary_file.write(content)
            temporary_path = temporary_file.name
        return await run_in_threadpool(paddle_ocr.recognize_image, temporary_path, language)
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("PaddleOCR failed")
        raise HTTPException(status_code=500, detail="PaddleOCR konnte den Text nicht erkennen.") from error
    finally:
        if temporary_path:
            Path(temporary_path).unlink(missing_ok=True)


@app.post("/api/transcribe")
async def transcribe(
    file: UploadFile = File(...),
    language: str = Form("auto"),
    model: str = Form(MODEL_SIZE),
) -> dict[str, Any]:
    filename = Path(file.filename or "recording.webm").name
    suffix = Path(filename).suffix.lower()
    if not suffix and file.content_type:
        if "webm" in file.content_type:
            suffix = ".webm"
        elif "wav" in file.content_type:
            suffix = ".wav"
        elif "ogg" in file.content_type:
            suffix = ".ogg"
        elif "mp4" in file.content_type or "m4a" in file.content_type:
            suffix = ".m4a"
    if not suffix:
        suffix = ".webm"

    if suffix not in SUPPORTED_SUFFIXES:
        raise HTTPException(status_code=415, detail="Dieses Audioformat wird nicht unterstützt.")
    if language != "auto" and (len(language) > 10 or not language.replace("-", "").isalnum()):
        raise HTTPException(status_code=422, detail="Bitte wähle eine gültige Sprache.")
    if model not in AVAILABLE_MODELS:
        raise HTTPException(status_code=422, detail="Dieses Whisper-Modell ist nicht verfügbar.")

    content = await file.read(MAX_AUDIO_BYTES + 1)
    await file.close()
    if len(content) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="Die Audiodatei darf höchstens 100 MB groß sein.")

    temporary_path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as temporary_file:
            temporary_file.write(content)
            temporary_path = temporary_file.name
        return await run_in_threadpool(transcribe_file, temporary_path, language, model)
    except Exception as error:
        logger.exception("Audio transcription failed")
        raise HTTPException(status_code=500, detail="Die Audio-Datei konnte nicht transkribiert werden.") from error
    finally:
        if temporary_path:
            Path(temporary_path).unlink(missing_ok=True)


@app.post("/api/generate-image")
async def generate_image_endpoint(request: ImageGenerationRequest) -> Response:
    if not EDENAI_API_KEY:
        raise HTTPException(
            status_code=503,
            detail="Die Bildgenerierung ist nicht konfiguriert. Bitte setze die Umgebungsvariable EDENAI_API_KEY.",
        )
    prompt = request.prompt.strip()
    if not prompt:
        raise HTTPException(status_code=422, detail="Bitte gib eine Beschreibung für das Bild ein.")

    try:
        image, media_type = await run_in_threadpool(generate_image, prompt)
    except (urllib.error.URLError, TimeoutError) as error:
        logger.exception("Eden AI request failed")
        raise HTTPException(status_code=502, detail="Die Bildgenerierung ist nicht erreichbar.") from error
    except Exception as error:
        logger.exception("Image generation failed")
        raise HTTPException(status_code=502, detail="Das Bild konnte nicht generiert werden.") from error
    return Response(content=image, media_type=media_type, headers={"Cache-Control": "no-store"})


@app.post("/api/image-to-text")
async def image_to_text(file: UploadFile = File(...)) -> dict[str, str]:
    if not EDENAI_API_KEY:
        raise HTTPException(
            status_code=503,
            detail="Die Texterkennung mit Gemma ist nicht konfiguriert. Bitte setze die Umgebungsvariable EDENAI_API_KEY.",
        )
    filename = Path(file.filename or "image").name
    if Path(filename).suffix.lower() not in IMAGE_SUFFIXES:
        raise HTTPException(status_code=415, detail="Dieses Bildformat wird nicht unterstützt.")
    media_type = mimetypes.guess_type(filename)[0]
    if not media_type or not media_type.startswith("image/"):
        raise HTTPException(status_code=415, detail="Dieses Bildformat wird nicht unterstützt.")

    content = await file.read(MAX_IMAGE_BYTES + 1)
    await file.close()
    if len(content) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="Das Bild darf höchstens 20 MB groß sein.")

    try:
        text = await run_in_threadpool(recognize_text_with_vision, content, media_type)
    except (urllib.error.URLError, TimeoutError) as error:
        logger.exception("Eden AI request failed")
        raise HTTPException(status_code=502, detail="Die Texterkennung mit Gemma ist nicht erreichbar.") from error
    except Exception as error:
        logger.exception("Image-to-text failed")
        raise HTTPException(status_code=502, detail="Gemma konnte den Text nicht erkennen.") from error
    return {"text": text.strip()}

