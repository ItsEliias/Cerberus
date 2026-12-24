# src/tts_service.py
"""Multi-provider TTS service — dispatches to local Kokoro, OpenAI-compatible API, or browser."""

import io
import os
import wave
import logging
import hashlib
from pathlib import Path
from typing import Optional, Dict, Any, List

from src.constants import TTS_CACHE_DIR
from src.url_safety import model_post

# All voices shipped with Kokoro-82M v1.0
KOKORO_VOICES: List[Dict[str, str]] = [
    {"id": "af_heart",    "name": "Heart",    "lang": "en-US", "gender": "female"},
    {"id": "af_bella",    "name": "Bella",    "lang": "en-US", "gender": "female"},
    {"id": "af_nicole",   "name": "Nicole",   "lang": "en-US", "gender": "female"},
    {"id": "af_sarah",    "name": "Sarah",    "lang": "en-US", "gender": "female"},
    {"id": "af_sky",      "name": "Sky",      "lang": "en-US", "gender": "female"},
    {"id": "am_adam",     "name": "Adam",     "lang": "en-US", "gender": "male"},
    {"id": "am_michael",  "name": "Michael",  "lang": "en-US", "gender": "male"},
    {"id": "bf_emma",     "name": "Emma",     "lang": "en-GB", "gender": "female"},
    {"id": "bf_isabella", "name": "Isabella", "lang": "en-GB", "gender": "female"},
    {"id": "bm_george",   "name": "George",   "lang": "en-GB", "gender": "male"},
    {"id": "bm_lewis",    "name": "Lewis",    "lang": "en-GB", "gender": "male"},
]

logger = logging.getLogger(__name__)


def _safe_speed(value, default: float = 1.0) -> float:
    """Parse the stored tts_speed defensively. The settings layer tolerates
    corrupt/agent-written config, so a non-numeric or empty value (e.g. an agent
    setting "speech speed" = "fast", or a hand-edited settings.json) must not
    crash synthesis or the stats endpoint with a ValueError."""
    try:
        speed = float(value)
    except (TypeError, ValueError):
        return default
    return speed if speed > 0 else default


class TTSService:
    """Multi-provider TTS service.

    Reads provider config from data/settings.json on each call.
    Providers:
      "disabled"        — no TTS
      "browser"         — client-side Web Speech API (no server synthesis)
      "local"           — Kokoro-82M on GPU
      "endpoint:<id>"   — OpenAI-compatible /audio/speech via ModelEndpoint
    """

    def __init__(self, cache_dir: str = TTS_CACHE_DIR):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._kokoro = None  # lazy-init

    # ── Settings ──

    def _load_settings(self) -> dict:
        from src.settings import load_settings
        saved = load_settings()
        # Auto-detect default provider: use 'local' if Kokoro loaded successfully, otherwise 'disabled'.
        # Explicit setting in settings.json always wins.
        if "tts_provider" not in saved:
            kokoro = self._get_kokoro()
            default_provider = "local" if (kokoro and kokoro.available) else "disabled"
        else:
            default_provider = saved["tts_provider"]
        return {
            "tts_enabled": saved.get("tts_enabled", True),
            "tts_provider": default_provider,
            "tts_model": saved.get("tts_model", "tts-1"),
            "tts_voice": saved.get("tts_voice", "alloy"),
            "tts_speed": saved.get("tts_speed", "1"),
        }

    @property
    def available(self) -> bool:
        settings = self._load_settings()
        if settings.get("tts_enabled") is False:
            return False
        provider = settings["tts_provider"]
        if provider == "disabled":
            return False
        if provider == "browser":
            return True  # handled client-side
        if provider == "local":
            kokoro = self._get_kokoro()
            return kokoro is not None and kokoro.available
        if provider.startswith("endpoint:"):
            return True  # assume reachable; errors surface at synthesis time
        return False

    # ── Cache ──

    def _cache_key(self, text: str, provider: str, model: str, voice: str, speed: float = 1.0) -> str:
        raw = f"{provider}|{model}|{voice}|{speed}|{text}"
        return hashlib.sha256(raw.encode()).hexdigest()

    def _get_cached(self, key: str) -> Optional[bytes]:
        for ext in (".mp3", ".wav"):
            path = self.cache_dir / f"{key}{ext}"
            if path.exists():
                return path.read_bytes()
        return None

    def _put_cache(self, key: str, data: bytes):
        ext = ".mp3" if (len(data) >= 3 and (data[:3] == b'ID3' or (data[0] == 0xff and (data[1] & 0xe0) == 0xe0))) else ".wav"
        (self.cache_dir / f"{key}{ext}").write_bytes(data)

    def clear_cache(self):
        count = 0
        for f in self.cache_dir.glob("*.*"):
            f.unlink()
            count += 1
        logger.info(f"Cleared {count} cached TTS files")

    # ── Kokoro (local) ──

    def _get_kokoro(self):
        if self._kokoro is None:
            self._kokoro = _KokoroPipeline()
        return self._kokoro

    # ── API endpoint ──

    def _synthesize_api(self, text: str, endpoint_id: str, model: str, voice: str, speed: float = 1.0) -> Optional[bytes]:
        from src.database import SessionLocal, ModelEndpoint

        db = SessionLocal()
        try:
            ep = db.query(ModelEndpoint).filter(ModelEndpoint.id == endpoint_id).first()
            if not ep:
                logger.error(f"TTS endpoint {endpoint_id} not found")
                return None
            base_url = ep.base_url.rstrip("/")
            api_key = ep.api_key
        finally:
            db.close()

        url = base_url + "/audio/speech"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        payload = {
            "model": model,
            "input": text,
            "voice": voice,
            "response_format": "mp3",
            "speed": speed,
        }

        try:
            r = model_post(url, json=payload, headers=headers, timeout=60)
            r.raise_for_status()
            logger.info(f"API TTS: {len(r.content)} bytes from {base_url}")
            return r.content
        except Exception as e:
            logger.error(f"API TTS synthesis failed: {e}")
            return None

    def list_voices(self) -> List[Dict[str, str]]:
        """Return available Kokoro voices (always the full list — not runtime-dependent)."""
        return list(KOKORO_VOICES)

    # ── Public interface ──

    def synthesize(self, text: str, use_cache: bool = True, voice: Optional[str] = None) -> Optional[bytes]:
        settings = self._load_settings()
        if settings.get("tts_enabled") is False:
            return None
        provider = settings["tts_provider"]
        model = settings["tts_model"]
        # Per-call voice override wins over global setting
        voice = voice or settings["tts_voice"]
        speed = _safe_speed(settings.get("tts_speed", "1"))

        if provider in ("disabled", "browser"):
            return None

        if len(text) > 5000:
            text = text[:5000]

        if use_cache:
            key = self._cache_key(text, provider, model, voice, speed)
            cached = self._get_cached(key)
            if cached:
                logger.info(f"TTS cache hit ({len(text)} chars)")
                return cached

        audio_data = None

        if provider == "local":
            kokoro = self._get_kokoro()
            if kokoro and kokoro.available:
                audio_data = kokoro.synthesize_raw(text, voice)
            else:
                logger.warning("Kokoro TTS not available")
                return None
        elif provider.startswith("endpoint:"):
            endpoint_id = provider.split(":", 1)[1]
            audio_data = self._synthesize_api(text, endpoint_id, model, voice, speed)
        else:
            logger.error(f"Unknown TTS provider: {provider}")
            return None

        if audio_data and use_cache:
            key = self._cache_key(text, provider, model, voice, speed)
            self._put_cache(key, audio_data)

        return audio_data

    def synthesize_to_base64(self, text: str, voice: Optional[str] = None) -> Optional[str]:
        import base64
        audio = self.synthesize(text, voice=voice)
        if audio:
            return base64.b64encode(audio).decode("utf-8")
        return None

    def set_voice(self, voice: str):
        """Legacy no-op — voice is now managed via admin settings."""

    def get_stats(self) -> Dict[str, Any]:
        settings = self._load_settings()
        provider = settings["tts_provider"]
        tts_enabled = settings.get("tts_enabled", True)

        cache_files = list(self.cache_dir.glob("*.wav")) + list(self.cache_dir.glob("*.mp3"))
        cache_size = sum(f.stat().st_size for f in cache_files)

        is_available = self.available and tts_enabled
        stats = {
            "available": is_available,
            "ready": is_available,
            "provider": provider,
            "model": settings["tts_model"],
            "voice": settings["tts_voice"],
            "speed": _safe_speed(settings.get("tts_speed", "1")),
            "cache_entries": len(cache_files),
            "cache_size_mb": round(cache_size / (1024 * 1024), 2),
        }

        if provider == "local":
            kokoro = self._get_kokoro()
            if kokoro and kokoro.available:
                stats["model"] = "Kokoro-82M (GPU)" if kokoro._use_cuda else "Kokoro-82M (CPU)"
            else:
                stats["model"] = "Kokoro (not loaded)"
        elif provider == "browser":
            stats["model"] = "Browser (Web Speech API)"
        elif provider.startswith("endpoint:"):
            stats["endpoint_id"] = provider.split(":", 1)[1]

        return stats


class _KokoroPipeline:
    """Encapsulates the Kokoro-82M local TTS pipeline (GPU preferred, CPU fallback)."""

    def __init__(self):
        self.pipeline = None
        self.available = False
        self.device = None
        self._use_cuda = False
        self._init()

    def _init(self):
        # Allow opting out via env without removing the package
        if os.environ.get("KOKORO_ENABLED", "").lower() in ("false", "0", "no"):
            logger.info("Kokoro TTS disabled via KOKORO_ENABLED=false")
            return
        # Check for kokoro before importing torch: importing torch alone costs
        # seconds of CPU at app start (holding the GIL while the desktop window
        # opens) and was wasted whenever kokoro isn't installed.
        import importlib.util
        import sys as _sys
        try:
            _has_kokoro = "kokoro" in _sys.modules or importlib.util.find_spec("kokoro") is not None
        except (ImportError, ValueError):
            _has_kokoro = False
        if not _has_kokoro:
            logger.info("Kokoro TTS not installed (pip install kokoro soundfile to enable)")
            return
        try:
            import torch
            from kokoro import KPipeline

            if torch.cuda.is_available():
                self.device = torch.device("cuda:0")
                self._use_cuda = True
                with torch.cuda.device(0):
                    self.pipeline = KPipeline(lang_code="a")
                    if hasattr(self.pipeline, "model"):
                        self.pipeline.model = self.pipeline.model.to(self.device)
                logger.info("Kokoro-82M TTS pipeline loaded on GPU")
            else:
                logger.warning("CUDA not available — Kokoro falling back to CPU (slower)")
                self.device = torch.device("cpu")
                self._use_cuda = False
                self.pipeline = KPipeline(lang_code="a")
                if hasattr(self.pipeline, "model"):
                    self.pipeline.model = self.pipeline.model.to(self.device)
                logger.info("Kokoro-82M TTS pipeline loaded on CPU")

            self.available = True
        except ImportError as e:
            logger.warning(f"Kokoro TTS not available: {e}")
            logger.warning("Install with: pip install kokoro soundfile")
        except Exception as e:
            logger.error(f"Kokoro init failed: {e}", exc_info=True)

    def synthesize_raw(self, text: str, voice: str = "af_heart") -> Optional[bytes]:
        if not self.available:
            return None
        try:
            import numpy as np

            if self._use_cuda:
                import torch
                with torch.cuda.device(self.device):
                    chunks = [audio for _, _, audio in self.pipeline(text, voice=voice)]
            else:
                chunks = [audio for _, _, audio in self.pipeline(text, voice=voice)]

            if not chunks:
                return None

            full = np.concatenate(chunks)
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(24000)
                wf.writeframes((full * 32767).astype(np.int16).tobytes())
            return buf.getvalue()
        except Exception as e:
            logger.error(f"Kokoro synthesis failed: {e}", exc_info=True)
            return None


# Module-level singleton
_tts_service = None

def get_tts_service() -> TTSService:
    global _tts_service
    if _tts_service is None:
        _tts_service = TTSService()
        kokoro = _tts_service._get_kokoro()
        if kokoro and kokoro.available:
            cpu_or_gpu = "GPU" if kokoro._use_cuda else "CPU"
            logger.info(f"Kokoro TTS ready ({cpu_or_gpu}) — provider: local")
        else:
            logger.info("Kokoro TTS not available — provider: disabled (install kokoro package)")
    return _tts_service
