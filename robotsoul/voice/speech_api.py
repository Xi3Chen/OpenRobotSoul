"""OpenAI-compatible speech and the company's CosyVoice zero-shot TTS."""

from __future__ import annotations

import array
import io
import json
import os
import wave
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from sys import byteorder
from typing import Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, urlopen
from uuid import uuid4


COSYVOICE_ZERO_SHOT = "cosyvoice_zero_shot"
_COSYVOICE_RATE = 24000
_END_OF_PROMPT = "<|endofprompt|>"
_COSYVOICE_PREFIX = f"You are a helpful assistant.{_END_OF_PROMPT}"
_PCM_TYPES = {"", "application/octet-stream", "audio/pcm", "audio/raw", "audio/x-pcm"}
_MAX_REFERENCE_BYTES = 32 * 1024 * 1024
_MAX_PCM_BYTES = _COSYVOICE_RATE * 2 * 60


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class SpeechApiError(RuntimeError):
    pass


@dataclass(frozen=True)
class SpeechEndpoint:
    base_url: str
    model: str
    timeout_seconds: int
    voice: str = ""
    api_key_env: str = ""
    protocol: str = "openai"


@dataclass(frozen=True)
class SpeechConfig:
    asr: SpeechEndpoint
    tts: SpeechEndpoint


class SpeechClient:
    def __init__(self, config: SpeechConfig):
        self.config = config
        self._zero_shot_prompt = None
        if config.tts.protocol == COSYVOICE_ZERO_SHOT:
            _zero_shot_url(os.environ.get("ROBOTSOUL_TTS_BASE_URL", "").strip() or config.tts.base_url)
            self._zero_shot_prompt = _load_zero_shot_prompt()

    def transcribe(self, samples: Sequence[float], sample_rate: int, *, language: str = "") -> str:
        base_url, model, _voice, api_key = _resolved(
            self.config.asr,
            "ROBOTSOUL_ASR_BASE_URL",
            "ROBOTSOUL_ASR_MODEL",
        )
        if not base_url or not model:
            raise SpeechApiError("ASR API base_url and model are not configured")
        payload, content_type = _multipart(
            {"model": model, "language": _language_code(language)},
            "audio.wav",
            _wav_bytes(samples, sample_rate),
        )
        body = _request(
            f"{base_url.rstrip('/')}/audio/transcriptions",
            payload,
            content_type,
            api_key,
            self.config.asr.timeout_seconds,
        )
        return _transcript(body)

    def synthesize(self, text: str) -> tuple[tuple[float, ...], int]:
        base_url, model, voice, api_key = _resolved(
            self.config.tts,
            "ROBOTSOUL_TTS_BASE_URL",
            "ROBOTSOUL_TTS_MODEL",
            "ROBOTSOUL_TTS_VOICE",
        )
        if self._zero_shot_prompt is not None:
            return self._synthesize_zero_shot(text, base_url, api_key)
        if not base_url or not model:
            raise SpeechApiError("TTS API base_url and model are not configured")
        if not voice:
            raise SpeechApiError("TTS API voice is not configured")
        payload = json.dumps(
            {"model": model, "input": text, "voice": voice, "response_format": "wav"},
            ensure_ascii=False,
        ).encode("utf-8")
        body = _request(
            f"{base_url.rstrip('/')}/audio/speech",
            payload,
            "application/json",
            api_key,
            self.config.tts.timeout_seconds,
        )
        return _wav_samples(body)

    def _synthesize_zero_shot(self, text: str, base_url: str, api_key: str) -> tuple[tuple[float, ...], int]:
        spoken_text = text.strip().removeprefix(_COSYVOICE_PREFIX).replace(_END_OF_PROMPT, "").strip()
        if not spoken_text:
            raise SpeechApiError("TTS text is empty")
        prompt_text, prompt_wav = self._zero_shot_prompt
        if _END_OF_PROMPT not in prompt_text:
            prompt_text = _COSYVOICE_PREFIX + prompt_text
        body, content_type = _multipart(
            {"prompt_text": prompt_text, "tts_text": spoken_text},
            "reference.wav",
            prompt_wav,
            file_field="prompt_wav",
        )
        pcm = _request(
            _zero_shot_url(base_url), body, content_type, api_key, self.config.tts.timeout_seconds,
            raw_pcm=True,
        )
        return _pcm_samples(pcm), _COSYVOICE_RATE


def _zero_shot_url(base_url: str) -> str:
    target = urlsplit(base_url)
    if (target.scheme not in {"http", "https"} or not target.hostname or target.username is not None
            or target.query or target.fragment or target.path.rstrip("/") not in {"", "/inference_zero_shot"}):
        raise SpeechApiError("CosyVoice TTS requires a service base URL or /inference_zero_shot")
    return f"{target.scheme}://{target.netloc}/inference_zero_shot"


def _load_zero_shot_prompt() -> tuple[str, bytes]:
    path = os.environ.get("ROBOTSOUL_TTS_PROMPT_WAV", "").strip()
    text = os.environ.get("ROBOTSOUL_TTS_PROMPT_TEXT", "").strip()
    if not path or not text:
        raise SpeechApiError("CosyVoice TTS requires ROBOTSOUL_TTS_PROMPT_WAV and ROBOTSOUL_TTS_PROMPT_TEXT")
    try:
        with Path(path).expanduser().open("rb") as source:
            body = source.read(_MAX_REFERENCE_BYTES + 1)
        if len(body) > _MAX_REFERENCE_BYTES:
            raise SpeechApiError("CosyVoice TTS reference WAV is too large")
        with wave.open(io.BytesIO(body), "rb") as wav:
            frames = wav.getnframes()
            channels = wav.getnchannels()
            if (wav.getsampwidth() != 2 or channels not in (1, 2) or wav.getframerate() < 16000
                    or not frames or len(wav.readframes(frames)) != frames * channels * 2):
                raise SpeechApiError("CosyVoice TTS reference must be a complete PCM16 WAV at 16 kHz or above")
    except (OSError, wave.Error, EOFError) as exc:
        raise SpeechApiError("CosyVoice TTS reference WAV could not be read") from exc
    return text, body


def _resolved(endpoint: SpeechEndpoint, url_env: str, model_env: str, voice_env: str = "") -> tuple[str, str, str, str]:
    base_url = os.environ.get(url_env, "").strip() or endpoint.base_url
    model = os.environ.get(model_env, "").strip() or endpoint.model
    voice = os.environ.get(voice_env, "").strip() or endpoint.voice if voice_env else endpoint.voice
    api_key = os.environ.get(endpoint.api_key_env, "").strip() if endpoint.api_key_env else ""
    return base_url, model, voice, api_key


def _language_code(language: str) -> str:
    value = language.strip().lower()
    if value.startswith("zh"):
        return "zh"
    return value.split("-", 1)[0] if value else ""


def _request(url: str, payload: bytes, content_type: str, api_key: str, timeout: int, *, raw_pcm: bool = False) -> bytes:
    headers = {"Content-Type": content_type}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if raw_pcm:
        headers["Accept-Encoding"] = "identity"
    request = Request(url, data=payload, headers=headers, method="POST")
    try:
        open_url = build_opener(ProxyHandler({}), _NoRedirect()).open if raw_pcm else urlopen
        with open_url(request, timeout=timeout) as response:
            if not raw_pcm:
                return response.read()
            if response.status != 200:
                raise SpeechApiError(f"CosyVoice TTS HTTP {response.status}")
            return _read_raw_pcm(response)
    except HTTPError as exc:
        if raw_pcm:
            exc.close()
            raise SpeechApiError(f"CosyVoice TTS HTTP {exc.code}") from exc
        detail = exc.read(300).decode("utf-8", errors="replace")
        raise SpeechApiError(f"Speech API {exc.code}: {detail}") from exc
    except URLError as exc:
        raise SpeechApiError(f"Speech API is unreachable: {exc.reason}") from exc
    except TimeoutError as exc:
        raise SpeechApiError("Speech API timed out") from exc
    except (HTTPException, ConnectionError) as exc:
        raise SpeechApiError("Speech API response was interrupted") from exc


def _read_raw_pcm(response) -> bytes:
    media_type = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
    encoding = response.headers.get("Content-Encoding", "").strip().lower()
    if media_type not in _PCM_TYPES or encoding not in {"", "identity"}:
        raise SpeechApiError("CosyVoice TTS did not return raw PCM")
    length = response.headers.get("Content-Length")
    body = response.read(_MAX_PCM_BYTES + 1)
    if len(body) > _MAX_PCM_BYTES:
        raise SpeechApiError("CosyVoice TTS response is too large")
    if length is not None and (not length.isdecimal() or int(length) != len(body)):
        raise SpeechApiError("CosyVoice TTS response length does not match Content-Length")
    if (body.startswith(b"RIFF") and body[8:12] == b"WAVE") or body.lstrip().startswith((b'{"', b"<html", b"<!DOCTYPE")):
        raise SpeechApiError("CosyVoice TTS did not return raw PCM")
    if not body or len(body) % 2:
        raise SpeechApiError("CosyVoice TTS response has no complete PCM16 samples")
    return body


def _transcript(body: bytes) -> str:
    text = body.decode("utf-8", errors="replace").strip()
    if text.startswith("{"):
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            return text
        transcript = value.get("text", "")
        if not isinstance(transcript, str):
            raise SpeechApiError("Speech API transcript is not text")
        return transcript.strip()
    return text


def _multipart(fields: dict[str, str], filename: str, wav_bytes: bytes, *, file_field: str = "file") -> tuple[bytes, str]:
    boundary = f"----openrobotsoul-speech-{uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        if not value:
            continue
        chunks.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode("utf-8")
        )
    chunks.append(
        (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; filename=\"{filename}\"\r\n"
            "Content-Type: audio/wav\r\n\r\n"
        ).encode("utf-8")
    )
    chunks.append(wav_bytes)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _wav_bytes(samples: Sequence[float], sample_rate: int) -> bytes:
    if sample_rate <= 0:
        raise SpeechApiError("audio sample rate must be positive")
    pcm = array.array("h", (max(-32768, min(32767, int(float(value) * 32767.0))) for value in samples))
    if byteorder != "little":
        pcm.byteswap()
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(pcm.tobytes())
    return buffer.getvalue()


def _wav_samples(body: bytes) -> tuple[tuple[float, ...], int]:
    try:
        with wave.open(io.BytesIO(body), "rb") as handle:
            channels = handle.getnchannels()
            width = handle.getsampwidth()
            rate = handle.getframerate()
            frames = handle.readframes(handle.getnframes())
    except (wave.Error, EOFError) as exc:
        raise SpeechApiError("TTS API did not return a WAV file") from exc
    if channels != 1 or width != 2 or rate <= 0:
        raise SpeechApiError("TTS API WAV must be mono 16-bit PCM")
    return _pcm_samples(frames[: len(frames) - (len(frames) % 2)]), rate


def _pcm_samples(body: bytes) -> tuple[float, ...]:
    pcm = array.array("h", body)
    if byteorder != "little":
        pcm.byteswap()
    return tuple(value / 32768.0 for value in pcm)
