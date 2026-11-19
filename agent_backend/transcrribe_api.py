"""
Speech-to-text REST API (FastAPI) for IndicTranscribe - Fast & Scalable.

Run:
    pip install fastapi "uvicorn[standard]" python-multipart torch torchaudio scipy
    # ffmpeg must be installed (sudo apt install ffmpeg)
    uvicorn transcribe_app:app --host 0.0.0.0 --port 8008 --workers 2

Endpoints:
    POST /transcribe        -> one audio file  -> {"text": "..."}   (use this for the mic button)
    POST /transcribe/batch  -> many audio files -> {"results": [...]}
    GET  /health
    GET  /                  -> demo page (mic -> input box)
"""
# ============= IMPORTANT: Set these BEFORE importing indic_transcribe =============
import os
os.environ["HF_HUB_OFFLINE"] = "1"  # Use offline mode for Hugging Face models

import sys
# Configuration - Update these paths
MODEL_DIR = "/home/manotr/stt/models/bodhan-ai/Indic-Transcribe-Flex"
sys.path.insert(0, MODEL_DIR)  # Add model directory to Python path (required!)
# ================================================================================

import asyncio
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List, Optional
import logging

import numpy as np
import soundfile as sf
import torch
import torchaudio
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from indic_transcribe import IndicTranscribe
from long_form import transcribe_long

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
SR = 16000
MAX_UPLOAD_MB = 50
VALID_MODES = {"itn", "mixed", "native", "romanised", "romanized"}  # Valid transcribe_long modes
VALID_LANGUAGES = {"hi", "mr", "ta", "te", "kn", "ml", "or", "gu", "bn", "pa", "en"}

state = {
    "model": None,
    "executor": ThreadPoolExecutor(max_workers=2),  # for CPU-bound transcription
    "model_load_error": None,  # track load errors for health endpoint
}
infer_lock = threading.Lock()   # model serialization (safe on GPU/CPU)
model_load_lock = threading.Lock()  # ensure model loads only once


def _ensure_model_loaded():
    """Load model on first request (lazy loading). Safe for sub-app mounting."""
    if state["model"] is not None or state["model_load_error"] is not None:
        return  # Already attempted to load
    
    with model_load_lock:
        if state["model"] is not None or state["model_load_error"] is not None:
            return  # Another thread already loaded
        
        logger.info(f"Loading IndicTranscribe model from {MODEL_DIR}...")
        try:
            state["model"] = IndicTranscribe.from_pretrained(MODEL_DIR)
            logger.info("â Model loaded successfully")
        except Exception as e:
            state["model_load_error"] = str(e)
            logger.error(f"â Failed to load model: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Cleanup on shutdown."""
    yield
    logger.info("Cleaning up resources...")
    if state["executor"]:
        state["executor"].shutdown(wait=True)
    state.clear()


app = FastAPI(title="IndicTranscribe STT API", lifespan=lifespan)

# CORS middleware - allow browser requests
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------- Audio Helpers ----------
def decode_audio(raw: bytes) -> tuple:
    """Decode any format (webm/opus from browser, wav, mp3, m4a, ogg...) to 16 kHz mono numpy array."""
    try:
        proc = subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", "pipe:0",
             "-f", "f32le", "-ac", "1", "-ar", str(SR), "pipe:1"],
            input=raw, capture_output=True, timeout=30
        )
        if proc.returncode != 0:
            error_msg = proc.stderr.decode(errors='ignore')[:200]
            raise HTTPException(400, f"Audio decode failed: {error_msg}")
        
        if not proc.stdout:
            raise HTTPException(400, "No audio data after decode")
        
        # Convert to numpy array
        wav_array = np.frombuffer(proc.stdout, dtype=np.float32).copy()
        duration_s = len(wav_array) / SR
        
        return wav_array, duration_s
    except subprocess.TimeoutExpired:
        raise HTTPException(400, "Audio decoding timeout")
    except Exception as e:
        raise HTTPException(400, f"Audio processing error: {str(e)}")


def run_transcription(wav_array: np.ndarray, language: str, mode: str) -> str:
    """
    Run transcription using long_form transcribe for better accuracy on longer audio.
    Handles multi-threaded access safely with infer_lock.
    Writes numpy array to temp file (required by transcribe_long).
    """
    tmp_path = None
    try:
        with infer_lock:
            # transcribe_long requires a file path, so write wav_array to temp file
            tmp_path = tempfile.NamedTemporaryFile(suffix=".wav", delete=False).name
            sf.write(tmp_path, wav_array, SR)
            
            # Use long_form transcribe for better accuracy on longer audio
            text = transcribe_long(state["model"], tmp_path, lang=language, mode=mode)
            
            # Clean output
            if isinstance(text, dict):
                text = text.get("text", "")
            text = str(text).strip()
            
            return text
    except Exception as e:
        logger.error(f"Transcription error: {e}")
        raise HTTPException(500, f"Transcription failed: {str(e)}")
    finally:
        # Clean up temp file
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception as e:
                logger.warning(f"Failed to delete temp file {tmp_path}: {e}")


async def read_upload(file: UploadFile) -> bytes:
    """Read and validate uploaded file."""
    try:
        raw = await file.read()
        if not raw:
            raise HTTPException(400, "Empty audio file")
        if len(raw) > MAX_UPLOAD_MB * 1024 * 1024:
            raise HTTPException(413, f"File larger than {MAX_UPLOAD_MB} MB")
        return raw
    except Exception as e:
        raise HTTPException(400, f"File read error: {str(e)}")


def validate_language(language: str) -> str:
    """Validate and normalize language code."""
    lang = language.lower().strip()
    if lang not in VALID_LANGUAGES:
        return "hi"  # default to Hindi
    return lang


def validate_mode(mode: str) -> str:
    """Validate output mode (text format)."""
    m = mode.lower().strip()
    if m not in VALID_MODES:
        raise HTTPException(400, f"Mode must be one of {sorted(VALID_MODES)}, got '{m}'")
    return m


# ---------- REST Endpoints ----------
@app.get("/health")
def health():
    """Health check endpoint."""
    return {
        "status": "ok",
        "model_loaded": state["model"] is not None,
        "model_load_error": state["model_load_error"],
        "model_path": MODEL_DIR,
        "supported_languages": sorted(VALID_LANGUAGES),
        "supported_modes": sorted(VALID_MODES),
    }


@app.post("/transcribe")
async def transcribe(
    file: UploadFile = File(..., description="Audio file (webm, wav, mp3, etc)"),
    language: str = Form("en", description="Language code (hi, mr, ta, te, kn, ml, or, gu, bn, pa, en)"),
    mode: str = Form("mixed", description="Output format (itn, mixed, native, romanised, romanized)"),
):
    """
    Transcribe a single audio file.
    
    - **file**: Audio file (wav, webm, mp3, m4a, ogg, etc)
    - **language**: Language code (default: en for English)
    - **mode**: Output text format (default: mixed)
      - `itn` - Inverse text normalization
      - `mixed` - Mixed format (recommended)
      - `native` - Native script
      - `romanised`/`romanized` - Latin characters
    
    Returns: {"text": "transcription", "language": "en", "duration_s": 5.2, "processing_s": 2.1}
    """
    # Ensure model is loaded (lazy loading on first request)
    _ensure_model_loaded()
    
    if not state["model"]:
        error_msg = state["model_load_error"] or "Unknown error"
        raise HTTPException(503, f"Model not loaded yet. Wait for startup. Error: {error_msg}")
    
    language = validate_language(language)
    mode = validate_mode(mode)
    
    logger.info(f"Transcribing {file.filename} ({language}, mode={mode})")
    
    try:
        t0 = time.time()
        raw = await read_upload(file)
        wav_array, duration_s = decode_audio(raw)
        
        # Run transcription in thread pool (CPU-bound)
        text = await asyncio.get_event_loop().run_in_executor(
            state["executor"],
            run_transcription,
            wav_array,
            language,
            mode
        )
        
        processing_time = time.time() - t0
        
        logger.info(f"â Done: {file.filename} â {len(text)} chars in {processing_time:.2f}s")
        
        return {
            "text": text,
            "language": language,
            "duration_s": round(duration_s, 2),
            "processing_s": round(processing_time, 2),
        }
    except HTTPException as e:
        raise e
    except Exception as e:
        logger.error(f"Transcription error: {e}", exc_info=True)
        raise HTTPException(500, f"Transcription failed: {str(e)}")


@app.post("/transcribe/batch")
async def transcribe_batch(
    files: List[UploadFile] = File(...),
    language: str = Form("en"),
    mode: str = Form("mixed"),
):
    """
    Transcribe multiple audio files in batch.
    
    Returns: {"results": [{"filename": "...", "text": "...", "duration_s": ..., "processing_s": ...}, ...]}
    """
    # Ensure model is loaded (lazy loading on first request)
    _ensure_model_loaded()
    
    if not state["model"]:
        error_msg = state["model_load_error"] or "Unknown error"
        raise HTTPException(503, f"Model not loaded yet. Wait for startup. Error: {error_msg}")
    
    if not files:
        raise HTTPException(400, "No files provided")
    
    language = validate_language(language)
    mode = validate_mode(mode)
    
    results = []
    for f in files:
        try:
            logger.info(f"Batch processing: {f.filename}")
            raw = await read_upload(f)
            wav_array, duration_s = decode_audio(raw)
            
            text = await asyncio.get_event_loop().run_in_executor(
                state["executor"],
                run_transcription,
                wav_array,
                language,
                mode
            )
            
            results.append({
                "filename": f.filename,
                "text": text,
                "duration_s": round(duration_s, 2),
                "status": "success"
            })
        except HTTPException as e:
            results.append({
                "filename": f.filename,
                "error": e.detail,
                "status": "error"
            })
        except Exception as e:
            logger.error(f"Batch error for {f.filename}: {e}")
            results.append({
                "filename": f.filename,
                "error": str(e),
                "status": "error"
            })
    
    return {"results": results, "total": len(files), "successful": sum(1 for r in results if r.get("status") == "success")}


@app.get("/")
def demo():
    """Serve the demo HTML page with mic input."""
    html_path = Path(__file__).with_name("demo.html")
    if not html_path.exists():
        return {
            "message": "Demo page not found at " + str(html_path),
            "api_endpoint": "POST /transcribe",
            "example_curl": "curl -F 'file=@audio.wav' -F 'language=hi' -F 'decoding=ctc' http://localhost:8008/transcribe"
        }
    return FileResponse(html_path)