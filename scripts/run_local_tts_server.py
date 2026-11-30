#!/usr/bin/env python3
"""OpenAI-compatible local TTS server backed by the pinned Xiao-Ya model.

Serves POST /v1/audio/speech with response_format=wav so Voice Service can use
the installed build/.../tts-zh-xiao-ya-int8 weights without a cloud key.
"""

from __future__ import annotations

import argparse
import array
import io
import json
import os
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import sherpa_onnx

DEFAULT_MODEL_DIR = (
    Path(__file__).resolve().parents[1]
    / "build"
    / "linux-aarch64"
    / "voice"
    / "resources"
    / "models"
    / "tts-zh-xiao-ya-int8"
    / "vits-piper-zh_CN-xiao_ya-medium-int8"
)
DEFAULT_VOICE = "xiao_ya"
DEFAULT_MODEL_NAME = "xiao_ya"


def _build_tts(model_dir: Path, num_threads: int) -> sherpa_onnx.OfflineTts:
    if not model_dir.is_dir():
        raise SystemExit(f"TTS model directory not found: {model_dir}")
    onnx = model_dir / "zh_CN-xiao_ya-medium.onnx"
    tokens = model_dir / "tokens.txt"
    lexicon = model_dir / "lexicon.txt"
    for path in (onnx, tokens, lexicon):
        if not path.is_file():
            raise SystemExit(f"missing TTS file: {path}")
    rule_fsts = ",".join(
        str(model_dir / name)
        for name in ("phone.fst", "date.fst", "number.fst")
        if (model_dir / name).is_file()
    )
    config = sherpa_onnx.OfflineTtsConfig(
        model=sherpa_onnx.OfflineTtsModelConfig(
            vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                model=str(onnx),
                lexicon=str(lexicon),
                tokens=str(tokens),
            ),
            num_threads=num_threads,
            provider="cpu",
        ),
        rule_fsts=rule_fsts,
        max_num_sentences=1,
    )
    if not config.validate():
        raise SystemExit(f"invalid OfflineTtsConfig: {config}")
    return sherpa_onnx.OfflineTts(config)


def _wav_bytes(samples, sample_rate: int) -> bytes:
    pcm = array.array(
        "h",
        (max(-32768, min(32767, int(float(value) * 32767.0))) for value in samples),
    )
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(pcm.tobytes())
    return buffer.getvalue()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9100)
    parser.add_argument("--model-dir", type=Path, default=DEFAULT_MODEL_DIR)
    parser.add_argument("--num-threads", type=int, default=int(os.environ.get("ROBOTSOUL_VOICE_TTS_THREADS", "2")))
    args = parser.parse_args()

    tts = _build_tts(args.model_dir, max(1, args.num_threads))
    print(f"loaded Xiao-Ya TTS from {args.model_dir}", flush=True)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args_msg) -> None:  # noqa: A003
            print(f"tts-api: {format % args_msg}", flush=True)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/") in {"", "/v1", "/health", "/v1/models"}:
                body = json.dumps(
                    {
                        "object": "list",
                        "data": [{"id": DEFAULT_MODEL_NAME, "object": "model", "owned_by": "local"}],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(404)

        def do_POST(self) -> None:  # noqa: N802
            if self.path.rstrip("/") != "/v1/audio/speech":
                self.send_error(404)
                return
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                self.send_error(400, "invalid JSON")
                return
            text = str(payload.get("input") or "").strip()
            if not text:
                self.send_error(400, "input text is required")
                return
            voice = str(payload.get("voice") or DEFAULT_VOICE).strip() or DEFAULT_VOICE
            if voice not in {DEFAULT_VOICE, "alloy", "0"}:
                # Single-speaker model; accept common placeholders.
                pass
            try:
                audio = tts.generate(text, sid=0, speed=1.0)
            except Exception as exc:  # noqa: BLE001
                detail = json.dumps({"error": str(exc)}).encode("utf-8")
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(detail)))
                self.end_headers()
                self.wfile.write(detail)
                return
            body = _wav_bytes(audio.samples, audio.sample_rate)
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"local TTS listening on http://{args.host}:{args.port}/v1/audio/speech", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("stopping", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
