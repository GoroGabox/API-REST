"""Text-to-Speech agnóstico al proveedor para los audio-cursos.

Igual que el email (SMTP/Resend por env), la síntesis de voz se elige por
configuración: ElevenLabs (mejor voz) u OpenAI (barato); mañana Azure/Polly sin tocar el resto del
pipeline. El generador de media solo depende de la interfaz `TTSProvider`.

Config (settings o entorno):
    TTS_PROVIDER          -> 'elevenlabs' (default) | 'openai' | 'azure'
    ELEVENLABS_API_KEY    -> API key
    ELEVENLABS_VOICE_ID   -> id de la voz
    ELEVENLABS_MODEL      -> 'eleven_v4' (default; ajustes ELEVENLABS_* en ElevenLabsTTS)
    OPENAI_API_KEY        -> API key (proveedor barato, para iterar)
    OPENAI_TTS_MODEL      -> 'gpt-4o-mini-tts' (default)
    OPENAI_TTS_VOICE      -> 'coral' (default)
    AZURE_SPEECH_KEY      -> clave del recurso Speech (voces nativas es-CL)
    AZURE_SPEECH_REGION   -> región del recurso (p. ej. 'brazilsouth')
    AZURE_TTS_VOICE       -> 'es-CL-CatalinaNeural' (default) | 'es-CL-LorenzoNeural'
    AZURE_TTS_FORMAT      -> 'audio-24khz-96kbitrate-mono-mp3' (default)
    AZURE_TTS_RATE        -> '0%' (default), p. ej. '-5%' más pausado
"""
from __future__ import annotations

import os
from typing import Protocol


class TTSError(RuntimeError):
    pass


def _conf(name: str, default=""):
    """Lee de Django settings y cae al entorno (como content_pipeline.llm.client)."""
    try:
        from django.conf import settings
        if hasattr(settings, name):
            return getattr(settings, name)
    except Exception:  # pragma: no cover - Django siempre presente en runtime
        pass
    return os.environ.get(name, default)


def _chunk_text(text: str, max_chars: int = 2000) -> list[str]:
    """Parte el texto en trozos <= max_chars respetando límites de oración.

    ElevenLabs (y la mayoría de TTS) tienen un tope por request; una lección
    completa se sintetiza por partes y luego se concatena.
    """
    text = text.strip()
    if len(text) <= max_chars:
        return [text] if text else []
    import re
    sentences = re.split(r"(?<=[.!?…])\s+", text)
    chunks: list[str] = []
    current = ""
    for sentence in sentences:
        if len(current) + len(sentence) + 1 > max_chars and current:
            chunks.append(current.strip())
            current = ""
        # Oración sola más larga que el tope: trocear duro.
        while len(sentence) > max_chars:
            chunks.append(sentence[:max_chars])
            sentence = sentence[max_chars:]
        current = f"{current} {sentence}".strip()
    if current.strip():
        chunks.append(current.strip())
    return chunks


class TTSProvider(Protocol):
    name: str
    voice_id: str
    max_chars: int

    def synthesize(self, text: str) -> bytes: ...
    def extension(self) -> str: ...


# Reintentos ante rate limit / errores transitorios del proveedor.
_RETRY_STATUS = {408, 409, 429, 500, 502, 503, 504}
_RETRIES = 3


def _post_with_retry(url: str, *, headers: dict, payload: dict | None = None, label: str,
                     data: bytes | None = None) -> bytes:
    """POST con reintentos. ``payload`` va como JSON; ``data`` como cuerpo crudo (SSML)."""
    import time

    import requests

    body = {"data": data} if data is not None else {"json": payload}
    last = ""
    for attempt in range(_RETRIES + 1):
        try:
            resp = requests.post(url, headers=headers, timeout=180, **body)
        except requests.RequestException as exc:
            last = f"{label} red: {exc}"
        else:
            if resp.status_code == 200:
                return resp.content
            last = f"{label} {resp.status_code}: {resp.text[:300]}"
            if resp.status_code not in _RETRY_STATUS:
                break
        if attempt < _RETRIES:
            time.sleep(min(2 ** (attempt + 1), 20))
    raise TTSError(last)


class ElevenLabsTTS:
    """Proveedor ElevenLabs (HTTP API). Devuelve MP3. Voz más natural.

    Config (settings o entorno), pensada para ``eleven_v4``:
      ELEVENLABS_MODEL (def. eleven_v4), ELEVENLABS_VOICE_ID, ELEVENLABS_STABILITY (0.5),
      ELEVENLABS_SIMILARITY (0.75), ELEVENLABS_LANGUAGE (es; vacío = no se envía),
      ELEVENLABS_NORMALIZACION (auto|on|off), ELEVENLABS_FORMATO (mp3_44100_128),
      ELEVENLABS_SEED (entero; vacío = sin seed), ELEVENLABS_MAX_CHARS (3500),
      ELEVENLABS_ETIQUETA (etiqueta de entrega al inicio de cada tramo, p. ej. «[tono sereno]»).
    v4 ignora *style* y *speed* y no acepta SSML. ``firma`` resume modelo + ajustes:
    entra al hash del archivo, así que cambiar un ajuste genera otro audio.
    """

    name = "elevenlabs"
    acepta_contexto = True      # synthesize(previous_text=, next_text=) entre secciones
    API_ROOT = "https://api.elevenlabs.io/v1/text-to-speech"
    DEFAULT_MODEL = "eleven_v4"

    def __init__(self, *, api_key: str | None = None, voice_id: str | None = None, model: str | None = None,
                 ajustes: dict | None = None):
        a = ajustes or {}

        def conf(clave, env, default=""):
            valor = a.get(clave)
            if valor is None:
                valor = _conf(env, "")
            return default if valor in (None, "") else valor

        self.api_key = api_key or _conf("ELEVENLABS_API_KEY")
        self.voice_id = voice_id or _conf("ELEVENLABS_VOICE_ID")
        self.model = model or _conf("ELEVENLABS_MODEL", "") or self.DEFAULT_MODEL
        self.stability = float(conf("stability", "ELEVENLABS_STABILITY", 0.5))
        self.similarity = float(conf("similarity", "ELEVENLABS_SIMILARITY", 0.75))
        self.language = str(conf("language", "ELEVENLABS_LANGUAGE", "es")).strip()
        if self.language.lower() in ("no", "none", "-"):
            self.language = ""
        self.normalizacion = str(conf("normalizacion", "ELEVENLABS_NORMALIZACION", "auto")).strip()
        self.formato = str(conf("formato", "ELEVENLABS_FORMATO", "mp3_44100_128")).strip()
        seed = str(conf("seed", "ELEVENLABS_SEED", "")).strip()
        self.seed = int(seed) if seed.lstrip("-").isdigit() else None
        self.max_chars = int(conf("max_chars", "ELEVENLABS_MAX_CHARS", 3500))
        self.etiqueta = str(conf("etiqueta", "ELEVENLABS_ETIQUETA", "")).strip()
        if not self.api_key:
            raise TTSError("Falta ELEVENLABS_API_KEY.")
        if not self.voice_id:
            raise TTSError("Falta ELEVENLABS_VOICE_ID (elige una voz en el panel de ElevenLabs).")

    @property
    def firma(self) -> str:
        """Modelo + ajustes que cambian el sonido (entra al hash del archivo)."""
        partes = [self.model, f"s{self.stability:g}", f"m{self.similarity:g}", self.formato,
                  f"l{self.language or '-'}", f"n{self.normalizacion}"]
        if self.seed is not None:
            partes.append(f"seed{self.seed}")
        if self.etiqueta:
            partes.append(self.etiqueta)
        return "|".join(partes)

    def extension(self) -> str:
        return "mp3"

    def payload(self, text: str, previous_text: str = "", next_text: str = "") -> dict:
        if self.etiqueta:
            text = f"{self.etiqueta} {text}"
        payload: dict = {
            "text": text,
            "model_id": self.model,
            "voice_settings": {"stability": self.stability, "similarity_boost": self.similarity},
            "apply_text_normalization": self.normalizacion,
        }
        if self.language:
            payload["language_code"] = self.language
        if self.seed is not None:
            payload["seed"] = self.seed
        # Contexto vecino: mantiene la prosodia continua entre trozos.
        if previous_text:
            payload["previous_text"] = previous_text[-500:]
        if next_text:
            payload["next_text"] = next_text[:500]
        return payload

    def _synthesize_chunk(self, text: str, previous_text: str = "", next_text: str = "") -> bytes:
        headers = {
            "xi-api-key": self.api_key,
            "accept": "audio/mpeg",
            "content-type": "application/json",
        }
        url = f"{self.API_ROOT}/{self.voice_id}?output_format={self.formato}"
        return _post_with_retry(url, headers=headers, payload=self.payload(text, previous_text, next_text),
                                label="ElevenLabs")

    def synthesize(self, text: str, *, previous_text: str = "", next_text: str = "") -> bytes:
        """Sintetiza ``text`` por tramos. ``previous_text``/``next_text`` = contexto externo
        (la sección vecina de la lección) para el primer y el último tramo."""
        chunks = _chunk_text(text, self.max_chars)
        if not chunks:
            raise TTSError("Texto vacío para sintetizar.")
        parts = []
        for i, chunk in enumerate(chunks):
            prev = chunks[i - 1] if i > 0 else previous_text
            nxt = chunks[i + 1] if i + 1 < len(chunks) else next_text
            parts.append(self._synthesize_chunk(chunk, prev, nxt))
        return b"".join(parts)


class OpenAITTS:
    """Proveedor OpenAI (`/v1/audio/speech`). Devuelve MP3. Barato; bueno para iterar.

    Config: OPENAI_API_KEY, OPENAI_TTS_MODEL (def. gpt-4o-mini-tts),
    OPENAI_TTS_VOICE (def. coral), OPENAI_TTS_INSTRUCTIONS (tono/acento).
    """

    name = "openai"
    API_URL = "https://api.openai.com/v1/audio/speech"
    max_chars = 4000  # tope de la API: 4096
    DEFAULT_INSTRUCTIONS = (
        "Habla en español de Chile, con tono claro, cercano y pausado de instructor "
        "de conducción. Pronuncia las cifras y unidades de forma natural."
    )

    def __init__(self, *, api_key: str | None = None, voice_id: str | None = None, model: str | None = None):
        self.api_key = api_key or _conf("OPENAI_API_KEY")
        self.voice_id = voice_id or _conf("OPENAI_TTS_VOICE", "coral") or "coral"
        self.model = model or _conf("OPENAI_TTS_MODEL", "gpt-4o-mini-tts") or "gpt-4o-mini-tts"
        self.instructions = _conf("OPENAI_TTS_INSTRUCTIONS", "") or self.DEFAULT_INSTRUCTIONS
        if not self.api_key:
            raise TTSError("Falta OPENAI_API_KEY.")

    def extension(self) -> str:
        return "mp3"

    def _synthesize_chunk(self, text: str) -> bytes:
        payload = {
            "model": self.model,
            "input": text,
            "voice": self.voice_id,
            "response_format": "mp3",
        }
        # `instructions` solo lo aceptan los modelos gpt-4o-*-tts (no tts-1).
        if self.model.startswith("gpt-"):
            payload["instructions"] = self.instructions
        headers = {"Authorization": f"Bearer {self.api_key}", "content-type": "application/json"}
        return _post_with_retry(self.API_URL, headers=headers, payload=payload, label="OpenAI TTS")

    def synthesize(self, text: str) -> bytes:
        chunks = _chunk_text(text, self.max_chars)
        if not chunks:
            raise TTSError("Texto vacío para sintetizar.")
        return b"".join(self._synthesize_chunk(c) for c in chunks)


class AzureTTS:
    """Proveedor Azure AI Speech (REST + SSML). Devuelve MP3. Voces nativas de Chile.

    Config: AZURE_SPEECH_KEY, AZURE_SPEECH_REGION (p. ej. ``brazilsouth``),
    AZURE_TTS_VOICE (def. es-CL-CatalinaNeural; también es-CL-LorenzoNeural),
    AZURE_TTS_FORMAT (def. audio-24khz-96kbitrate-mono-mp3), AZURE_TTS_RATE (def. 0%).
    ``model`` = formato de salida: entra al hash del archivo de audio.
    """

    name = "azure"
    max_chars = 3000
    DEFAULT_VOICE = "es-CL-CatalinaNeural"
    DEFAULT_FORMAT = "audio-24khz-96kbitrate-mono-mp3"

    def __init__(self, *, api_key: str | None = None, region: str | None = None,
                 voice_id: str | None = None, model: str | None = None):
        self.api_key = api_key or _conf("AZURE_SPEECH_KEY")
        self.region = (region or _conf("AZURE_SPEECH_REGION") or "").strip()
        self.voice_id = voice_id or _conf("AZURE_TTS_VOICE", "") or self.DEFAULT_VOICE
        self.model = model or _conf("AZURE_TTS_FORMAT", "") or self.DEFAULT_FORMAT
        self.rate = (_conf("AZURE_TTS_RATE", "") or "0%").strip()
        if not self.api_key:
            raise TTSError("Falta AZURE_SPEECH_KEY (recurso Speech en el portal de Azure).")
        if not self.region:
            raise TTSError("Falta AZURE_SPEECH_REGION (región del recurso Speech, p. ej. brazilsouth).")

    def extension(self) -> str:
        return "mp3"

    def _lang(self) -> str:
        # "es-CL-CatalinaNeural" → "es-CL"
        partes = self.voice_id.split("-")
        return "-".join(partes[:2]) if len(partes) >= 3 else "es-CL"

    def _ssml(self, text: str) -> str:
        """Tramo como SSML. Punto único para agregar un léxico de pronunciación."""
        from xml.sax.saxutils import escape, quoteattr

        return (
            f'<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="{self._lang()}">'
            f"<voice name={quoteattr(self.voice_id)}><prosody rate={quoteattr(self.rate)}>"
            f"{escape(text)}</prosody></voice></speak>"
        )

    def _synthesize_chunk(self, text: str) -> bytes:
        headers = {
            "Ocp-Apim-Subscription-Key": self.api_key,
            "Content-Type": "application/ssml+xml",
            "X-Microsoft-OutputFormat": self.model,
            "User-Agent": "autotest-tts",
        }
        url = f"https://{self.region}.tts.speech.microsoft.com/cognitiveservices/v1"
        return _post_with_retry(url, headers=headers, data=self._ssml(text).encode("utf-8"),
                                label="Azure TTS")

    def synthesize(self, text: str) -> bytes:
        chunks = _chunk_text(text, self.max_chars)
        if not chunks:
            raise TTSError("Texto vacío para sintetizar.")
        return b"".join(self._synthesize_chunk(c) for c in chunks)


_PROVIDERS = {
    "elevenlabs": ElevenLabsTTS,
    "openai": OpenAITTS,
    "azure": AzureTTS,
}


def get_tts_provider(name: str | None = None) -> TTSProvider:
    name = (name or _conf("TTS_PROVIDER", "elevenlabs") or "elevenlabs").lower()
    factory = _PROVIDERS.get(name)
    if factory is None:
        raise TTSError(f"Proveedor TTS desconocido: {name}. Disponibles: {sorted(_PROVIDERS)}.")
    return factory()


def tts_available(name: str | None = None) -> bool:
    """True si el proveedor configurado tiene sus credenciales listas."""
    try:
        get_tts_provider(name)
        return True
    except TTSError:
        return False


# ---------------------------------------------------------------------------
# Utilidades compartidas por generate_media y presentacion_curso
# ---------------------------------------------------------------------------

# Precio aproximado en USD por 1.000 caracteres sintetizados (solo para estimar;
# ajustar por env según el plan contratado). ElevenLabs API (nov. 2026): 0,08 por
# 1k en multilingual v2 / v3 / v4; 0,04 en Flash/Turbo; igual en todos los planes.
# Azure neural: ~US$15-16 por 1M (el nivel F0 trae 500k caracteres gratis al mes).
_USD_1K_DEFAULT = {"elevenlabs": 0.08, "openai": 0.017, "azure": 0.016}


def usd_por_1k(provider_name: str) -> float | None:
    """Precio estimado por 1k caracteres (`TTS_USD_1K_<PROVIDER>` o el default)."""
    raw = _conf(f"TTS_USD_1K_{provider_name.upper()}", "")
    try:
        return float(raw) if str(raw).strip() else _USD_1K_DEFAULT.get(provider_name)
    except ValueError:
        return _USD_1K_DEFAULT.get(provider_name)


def audio_hash(script: str, provider) -> str:
    """Huella del audio: mismo guion + proveedor + voz + modelo/ajustes (``firma``) ⇒ mismo archivo."""
    import hashlib

    base = "|".join([
        (script or "").strip(),
        getattr(provider, "name", ""),
        str(getattr(provider, "voice_id", "")),
        str(getattr(provider, "firma", None) or getattr(provider, "model", "")),
    ])
    return hashlib.sha1(base.encode("utf-8")).hexdigest()[:16]


def audio_filename(codigo: str, script: str, provider) -> str:
    """``{codigo}/{hash}.{ext}``: re-correr no re-sintetiza; otro guion/voz ⇒ otro archivo."""
    from django.utils.text import slugify

    carpeta = slugify(codigo or "curso") or "curso"
    return f"{carpeta}/{audio_hash(script, provider)}.{provider.extension()}"


# Bitrates MPEG-1 / MPEG-2(.5) Layer III en kbps (índice 1-14 del header).
_BITRATES_V1 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
_BITRATES_V2 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)


def mp3_duracion_seg(data: bytes) -> int | None:
    """Duración aproximada de un MP3 (bitrate del primer frame × tamaño).

    Ambos proveedores entregan MP3 de bitrate constante; los tramos concatenados
    comparten bitrate, así que basta el primer frame. ``None`` si no se reconoce.
    """
    if not data:
        return None
    i = 0
    if data[:3] == b"ID3" and len(data) >= 10:
        size = ((data[6] & 0x7F) << 21) | ((data[7] & 0x7F) << 14) | ((data[8] & 0x7F) << 7) | (data[9] & 0x7F)
        i = 10 + size
    limite = min(len(data) - 4, i + 64 * 1024)
    while i < limite:
        if data[i] == 0xFF and (data[i + 1] & 0xE0) == 0xE0:
            version = (data[i + 1] >> 3) & 0x03      # 3 = MPEG1, 2 = MPEG2, 0 = MPEG2.5
            layer = (data[i + 1] >> 1) & 0x03        # 1 = Layer III
            idx = (data[i + 2] >> 4) & 0x0F
            if layer == 1 and version != 1 and 0 < idx < 15:
                kbps = (_BITRATES_V1 if version == 3 else _BITRATES_V2)[idx]
                return max(1, round((len(data) - i) * 8 / (kbps * 1000)))
        i += 1
    return None
