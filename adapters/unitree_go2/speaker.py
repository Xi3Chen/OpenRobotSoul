"""Go2 speaker transport.

Utterances are uploaded to the robot AudioHub and played by UUID. The WebRTC
audio track stays negotiated, but this firmware does not play that stream on
the body speaker. Motion control stays on the DDS bridge; a speaker failure
does not disconnect it.
"""

from __future__ import annotations

import array
import asyncio
import base64
import hashlib
import io
import json
import os
import sys
import time
import wave
from collections import deque
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any, Sequence

from robotsoul.runlog import log as runtime_log
from robotsoul.voice.audio import InterruptibleOutput
from robotsoul.voice.outputs import GO2_OUTPUT, register_output, unregister_output


_FRAME_SECONDS = 0.02
_PLAYBACK_RATE = 48000
_FRAME_SAMPLES = 960
_CONNECT_TIMEOUT_SECONDS = 20.0
_VUI_TOPIC = "rt/api/vui/request"
_AUDIO_HUB_TOPIC = "rt/api/audiohub/request"
_VUI_SET_SWITCH = 1001
_VUI_GET_SWITCH = 1002
_VUI_SET_VOLUME = 1003
_VUI_GET_VOLUME = 1004
_ENTER_MEGAPHONE = 4001
_EXIT_MEGAPHONE = 4002
_AUDIO_LIST = 1001
_AUDIO_PLAY = 1002
_AUDIO_PAUSE = 1003
_AUDIO_PLAY_MODE = 1007
_AUDIO_DELETE = 1009
_AUDIO_UPLOAD = 2001
_UPLOAD_CHUNK_CHARS = 4096
_BODY_RATE = 44100
_AUDIBLE_VOLUME = 6
_PREPARE_TIMEOUT_SECONDS = 2.0
# Go2's audiohub player drops roughly the first 8 s of a new WebRTC audio
# stream. Silence during that window is already sent by the track; real
# samples have to wait until the player has caught up.
_STREAM_WARMUP_SECONDS = 9.0


@dataclass(frozen=True)
class PcmChunk:
    samples: tuple[float, ...]
    sample_rate: int
    generation: int


class Go2PcmQueue:
    """Newest utterance only. Older chunks are removed as soon as a new one is submitted."""

    def __init__(self) -> None:
        self._items: deque[PcmChunk] = deque()
        self._generation = 0
        self._lock = Lock()
        self._stream_started: float | None = None
        self._warmup_noted = False

    def submit(self, samples: Sequence[float], sample_rate: int) -> int:
        if sample_rate <= 0:
            raise ValueError("audio sample rate must be positive")
        pieces = _chunk_samples(samples, sample_rate)
        with self._lock:
            self._generation += 1
            generation = self._generation
            self._items.clear()
            self._items.extend(PcmChunk(piece, sample_rate, generation) for piece in pieces)
            return generation

    def pending(self, generation: int) -> bool:
        with self._lock:
            return any(item.generation == generation for item in self._items)

    def chunk_samples(self) -> tuple[tuple[float, ...], ...]:
        with self._lock:
            return tuple(item.samples for item in self._items)

    def pop(self) -> PcmChunk | None:
        with self._lock:
            if not self._items:
                return None
            return self._items.popleft()

    def discard(self, generation: int) -> None:
        with self._lock:
            if self._generation != generation:
                return
            self._items.clear()

    def clear(self) -> None:
        with self._lock:
            self._generation += 1
            self._items.clear()

    def mark_stream_started(self, at: float | None = None) -> None:
        with self._lock:
            if self._stream_started is None:
                self._stream_started = time.monotonic() if at is None else at

    def wait_until_warm(self, cancel: Event | None = None) -> bool:
        """Block until the firmware will keep incoming audio. False means cancelled."""
        with self._lock:
            started = self._stream_started
        if started is None:
            return not (cancel is not None and cancel.is_set())
        while True:
            if cancel is not None and cancel.is_set():
                return False
            remaining = _STREAM_WARMUP_SECONDS - (time.monotonic() - started)
            if remaining <= 0:
                return True
            with self._lock:
                note = not self._warmup_noted
                self._warmup_noted = True
            if note:
                runtime_log("Go2", "Info", f"机身喇叭预热 {remaining:.0f}s")
            time.sleep(min(0.05, remaining))


class Go2PcmOutput:
    """Blocking playback backend. The body player uploads a wav; the queue remains for the idle track."""

    def __init__(self, queue: Go2PcmQueue, play_body: Any | None = None, pause_body: Any | None = None):
        self.queue = queue
        self._play_body = play_body
        self._pause_body = pause_body

    def play(self, samples: Sequence[float], sample_rate: int, cancel: Event | None = None) -> None:
        if not samples:
            return
        if self._play_body is not None:
            self._play_body(samples, sample_rate, cancel)
            return
        if not self.queue.wait_until_warm(cancel):
            return
        generation = self.queue.submit(samples, sample_rate)
        while self.queue.pending(generation):
            if cancel is not None and cancel.is_set():
                self.queue.discard(generation)
                return
            time.sleep(0.02)

    def stop(self) -> None:
        self.queue.clear()
        pause = self._pause_body
        if pause is None:
            return
        try:
            pause()
        except Exception:
            pass

    def close(self) -> None:
        self.stop()


class Go2Speaker:
    """Owns the WebRTC audio connection and the registered virtual output."""

    def __init__(self, ip: str, aes_key: str | None = None):
        if not ip or ip.strip() != ip:
            raise ValueError("Go2 speaker IP must be a non-empty address")
        self.ip = ip
        self.aes_key = aes_key
        self.queue = Go2PcmQueue()
        self.output = InterruptibleOutput(Go2PcmOutput(self.queue, self._play_on_body, self._pause_on_body))
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: Thread | None = None
        self._connection: Any | None = None
        self._ready = Event()
        self._error: BaseException | None = None
        self._closed = False

    def start(self) -> None:
        self._thread = Thread(target=self._run, name="go2-speaker", daemon=True)
        self._thread.start()
        if not self._ready.wait(_CONNECT_TIMEOUT_SECONDS + 5):
            self.close()
            raise TimeoutError(f"Go2 speaker WebRTC connection timed out for {self.ip}")
        if self._error is not None:
            error = self._error
            self.close()
            raise error
        register_output(GO2_OUTPUT, self.output)
        runtime_log("Go2", "Info", f"机身喇叭已登记 ip={self.ip}")

    def _play_on_body(self, samples: Sequence[float], sample_rate: int, cancel: Event | None) -> None:
        loop = self._loop
        connection = self._connection
        if loop is None or connection is None or not loop.is_running():
            raise RuntimeError("机身喇叭还没有连上")
        future = asyncio.run_coroutine_threadsafe(
            _speak_on_body(connection, samples, sample_rate, cancel), loop,
        )
        while not future.done():
            if cancel is not None and cancel.is_set():
                future.cancel()
                return
            time.sleep(0.05)
        future.result()

    def _pause_on_body(self) -> None:
        loop = self._loop
        connection = self._connection
        if loop is None or connection is None or not loop.is_running():
            return
        asyncio.run_coroutine_threadsafe(_pause_body(connection), loop).result(timeout=2)

    def close(self) -> None:
        self._closed = True
        unregister_output(GO2_OUTPUT, self.output)
        try:
            self.output.close()
        except Exception:
            pass
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                asyncio.run_coroutine_threadsafe(self._shutdown(), loop).result(timeout=5)
            except Exception:
                pass
            loop.call_soon_threadsafe(loop.stop)
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not Thread.current_thread():
            thread.join(timeout=5)

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(asyncio.wait_for(self._connect(), _CONNECT_TIMEOUT_SECONDS))
        except Exception as exc:
            self._error = exc
            self._finish_loop(loop)
            self._ready.set()
            return
        if self._closed:
            self._finish_loop(loop)
            self._ready.set()
            return
        loop.call_soon(self._ready.set)
        try:
            loop.run_forever()
        finally:
            self._finish_loop(loop)

    def _finish_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        try:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending and not loop.is_running():
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        except Exception:
            pass
        if not loop.is_closed():
            loop.close()
        if self._loop is loop:
            self._loop = None

    async def _connect(self) -> None:
        connection_type, method, audio_channel = _load_webrtc()
        track = _pcm_track_type()(self.queue)
        original_init = audio_channel.__init__

        def patched_init(channel: Any, peer: Any, datachannel: Any) -> None:
            original_init(channel, peer, datachannel)
            _attach_pcm_track(peer, track)

        audio_channel.__init__ = patched_init
        try:
            connection = connection_type(method.LocalSTA, ip=self.ip, aes_128_key=self.aes_key)
            self._connection = connection
            await connection.connect()
            switch = getattr(getattr(connection, "audio", None), "switchAudioChannel", None)
            if callable(switch):
                switch(True)
            await _prepare_playback(connection)
        finally:
            audio_channel.__init__ = original_init

    async def _shutdown(self) -> None:
        connection = self._connection
        self._connection = None
        if connection is None:
            return
        try:
            await asyncio.wait_for(_exit_megaphone(connection), _PREPARE_TIMEOUT_SECONDS)
        except Exception as exc:
            runtime_log("Go2", "Warning", f"机身喊话未关闭：{exc}")
        disconnect = getattr(connection, "disconnect", None)
        if callable(disconnect):
            await disconnect()


def start_go2_speaker() -> Go2Speaker | None:
    """Register the Go2 virtual output when OPENROBOTSOUL_GO2_WEBRTC_IP is set."""
    ip = os.environ.get("OPENROBOTSOUL_GO2_WEBRTC_IP", "").strip()
    if not ip:
        return None
    key = os.environ.get("OPENROBOTSOUL_GO2_AES_KEY", "").strip() or None
    speaker = Go2Speaker(ip, key)
    speaker.start()
    return speaker


def _chunk_samples(samples: Sequence[float], sample_rate: int) -> tuple[tuple[float, ...], ...]:
    frame_count = max(1, int(sample_rate * _FRAME_SECONDS))
    values = tuple(float(value) for value in samples)
    if not values:
        return ()
    chunks = []
    for offset in range(0, len(values), frame_count):
        piece = values[offset:offset + frame_count]
        if len(piece) < frame_count:
            piece = piece + (0.0,) * (frame_count - len(piece))
        chunks.append(piece)
    return tuple(chunks)


def _resample(samples: tuple[float, ...], source_rate: int, target_rate: int) -> tuple[float, ...]:
    if not samples or source_rate == target_rate:
        return samples
    count = max(1, int(round(len(samples) * target_rate / source_rate)))
    if count == 1:
        return (samples[0],)
    scale = (len(samples) - 1) / (count - 1)
    converted = []
    for index in range(count):
        position = index * scale
        left = int(position)
        right = min(left + 1, len(samples) - 1)
        fraction = position - left
        converted.append(samples[left] * (1.0 - fraction) + samples[right] * fraction)
    return tuple(converted)


def _load_webrtc() -> tuple[Any, Any, Any]:
    _ensure_sounddevice_importable()
    root = Path(__file__).resolve().parent / "third_party" / "unitree_webrtc_connect"
    root_text = str(root)
    if root_text not in sys.path:
        sys.path.insert(0, root_text)
    from unitree_webrtc_connect.webrtc_audio import WebRTCAudioChannel
    from unitree_webrtc_connect.webrtc_driver import UnitreeWebRTCConnection, WebRTCConnectionMethod

    return UnitreeWebRTCConnection, WebRTCConnectionMethod, WebRTCAudioChannel


def _ensure_sounddevice_importable() -> None:
    """The WebRTC library imports sounddevice even though playback does not use it."""
    try:
        import sounddevice  # noqa: F401
    except (ImportError, OSError):
        import types

        sys.modules["sounddevice"] = types.ModuleType("sounddevice")


def _attach_pcm_track(peer: Any, track: Any) -> None:
    for transceiver in peer.getTransceivers():
        if transceiver.kind == "audio":
            transceiver.sender.replaceTrack(track)
            return
    raise RuntimeError("Go2 WebRTC connection has no audio transceiver")


def _pcm_track_type() -> type:
    try:
        import av
        import numpy as np
        from aiortc import MediaStreamTrack
        from aiortc.mediastreams import MediaStreamError
    except ImportError as exc:
        raise RuntimeError("av, numpy and aiortc are required for the Go2 speaker track") from exc

    class PcmTrack(MediaStreamTrack):
        kind = "audio"

        def __init__(self, queue: Go2PcmQueue):
            super().__init__()
            self._queue = queue
            self._pts = 0
            self._origin: float | None = None
            self._sent = 0
            self._av = av
            self._np = np

        async def recv(self) -> Any:
            if self.readyState != "live":
                raise MediaStreamError
            if self._origin is None:
                self._origin = time.monotonic()
                self._queue.mark_stream_started(self._origin)
            else:
                self._sent += 1
                delay = self._origin + self._sent * _FRAME_SECONDS - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
            chunk = self._queue.pop()
            samples = _silence() if chunk is None else _playback_samples(chunk)
            frame = _audio_frame(self._av, self._np, samples)
            frame.pts = self._pts
            self._pts += _FRAME_SAMPLES
            return frame

    return PcmTrack


def _silence() -> tuple[float, ...]:
    return (0.0,) * _FRAME_SAMPLES


def _playback_samples(chunk: PcmChunk) -> tuple[float, ...]:
    converted = _resample(chunk.samples, chunk.sample_rate, _PLAYBACK_RATE)
    if len(converted) > _FRAME_SAMPLES:
        return converted[:_FRAME_SAMPLES]
    if len(converted) < _FRAME_SAMPLES:
        return converted + (0.0,) * (_FRAME_SAMPLES - len(converted))
    return converted


def _audio_frame(av: Any, np: Any, samples: tuple[float, ...]) -> Any:
    # The body speaker plays the 48 kHz stereo Opus stream. A mono frame is
    # resampled by the encoder, but the robot's own audio path is stereo.
    interleaved = np.asarray(_interleaved_s16(samples), dtype=np.int16)
    frame = av.AudioFrame.from_ndarray(
        interleaved.reshape(1, _FRAME_SAMPLES * 2), format="s16", layout="stereo",
    )
    frame.sample_rate = _PLAYBACK_RATE
    frame.time_base = Fraction(1, _PLAYBACK_RATE)
    return frame


def _interleaved_s16(samples: tuple[float, ...]) -> tuple[int, ...]:
    """Duplicate each sample onto the left and right channels."""
    output: list[int] = []
    for value in samples:
        sample = int(round(float(value) * 32767.0))
        if sample > 32767:
            sample = 32767
        elif sample < -32768:
            sample = -32768
        output.append(sample)
        output.append(sample)
    return tuple(output)


def volume_to_apply(current: int | None) -> int | None:
    """Return a volume to set when the body speaker is muted."""
    if current is None or current < 1:
        return _AUDIBLE_VOLUME
    return None


def vui_value(response: Any, key: str) -> int | None:
    try:
        if int(response["data"]["header"]["status"]["code"]) != 0:
            return None
        payload = response["data"]["data"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        value = int(payload[key])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None
    return value


def volume_level(response: Any) -> int | None:
    value = vui_value(response, "volume")
    if value is None or not 0 <= value <= 10:
        return None
    return value


def switch_enabled(response: Any) -> int | None:
    value = vui_value(response, "enable")
    if value not in (0, 1):
        return None
    return value


def status_code(response: Any) -> int | None:
    try:
        return int(response["data"]["header"]["status"]["code"])
    except (KeyError, TypeError, ValueError):
        return None


def audio_direction(peer: Any) -> str:
    if peer is None or not callable(getattr(peer, "getTransceivers", None)):
        return "未知"
    parts = []
    for transceiver in peer.getTransceivers():
        if getattr(transceiver, "kind", None) != "audio":
            continue
        parts.append(
            f"{getattr(transceiver, 'direction', '?')}/{getattr(transceiver, 'currentDirection', '?')}"
        )
    return ",".join(parts) or "无音频轨"


def _publisher(connection: Any) -> Any:
    publish = getattr(getattr(getattr(connection, "datachannel", None), "pub_sub", None), "publish_request_new", None)
    if not callable(publish):
        raise RuntimeError("Go2 data channel is not ready")
    return publish


async def _request(publish: Any, topic: str, api_id: int, parameter: Any | None = None) -> Any:
    options: dict[str, Any] = {"api_id": api_id}
    if parameter is not None:
        options["parameter"] = parameter
    return await asyncio.wait_for(publish(topic, options), _PREPARE_TIMEOUT_SECONDS)


async def _prepare_playback(connection: Any) -> None:
    """Unmute the body speaker and route the WebRTC track to it."""
    try:
        publish = _publisher(connection)
    except Exception as exc:
        runtime_log("Go2", "Warning", f"机身喇叭通路未打开：{exc}")
        return
    current: int | None = None
    try:
        current = volume_level(await _request(publish, _VUI_TOPIC, _VUI_GET_VOLUME))
    except Exception as exc:
        runtime_log("Go2", "Warning", f"机身音量读取失败：{exc}")
    target = volume_to_apply(current)
    if target is None:
        runtime_log("Go2", "Info", f"机身音量 {current}/10")
    else:
        try:
            response = await _request(publish, _VUI_TOPIC, _VUI_SET_VOLUME, {"volume": target})
            code = status_code(response)
            shown = "未知" if current is None else str(current)
            if code == 0:
                runtime_log("Go2", "Info", f"机身音量 {shown} → {target}/10")
            else:
                runtime_log("Go2", "Warning", f"机身音量未调整：code={code}")
        except Exception as exc:
            runtime_log("Go2", "Warning", f"机身音量未调整：{exc}")
    enabled: int | None = None
    switch_read = False
    try:
        enabled = switch_enabled(await _request(publish, _VUI_TOPIC, _VUI_GET_SWITCH))
        switch_read = True
    except Exception as exc:
        runtime_log("Go2", "Warning", f"语音开关读取失败：{exc}")
    if enabled == 0:
        try:
            response = await _request(publish, _VUI_TOPIC, _VUI_SET_SWITCH, {"enable": 1})
            if status_code(response) == 0:
                runtime_log("Go2", "Info", "语音开关为关，已打开")
            else:
                runtime_log("Go2", "Warning", f"语音开关未打开：code={status_code(response)}")
        except Exception as exc:
            runtime_log("Go2", "Warning", f"语音开关未打开：{exc}")
    elif enabled == 1:
        runtime_log("Go2", "Info", "语音开关为开")
    elif switch_read:
        runtime_log("Go2", "Warning", "语音开关应答无法解析")
    try:
        await _exit_megaphone(connection)
    except Exception as exc:
        runtime_log("Go2", "Warning", f"机身喊话未关闭：{exc}")
    runtime_log("Go2", "Info", f"音频方向 {audio_direction(getattr(connection, 'pc', None))}")


async def _exit_megaphone(connection: Any) -> None:
    publish = _publisher(connection)
    response = await _request(publish, _AUDIO_HUB_TOPIC, _EXIT_MEGAPHONE, {})
    if status_code(response) == 0:
        runtime_log("Go2", "Info", "已关闭机身喊话")
    else:
        runtime_log("Go2", "Warning", f"机身喊话未关闭：code={status_code(response)}")


def body_wav(samples: Sequence[float], sample_rate: int) -> bytes:
    """44100 Hz mono PCM, the rate the AudioHub uploader uses."""
    if sample_rate <= 0:
        raise ValueError("audio sample rate must be positive")
    converted = _resample(tuple(float(value) for value in samples), sample_rate, _BODY_RATE)
    pcm = array.array("h", (
        max(-32768, min(32767, int(round(value * 32767.0)))) for value in converted
    ))
    if sys.byteorder != "little":
        pcm.byteswap()
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(_BODY_RATE)
        handle.writeframes(pcm.tobytes())
    return buffer.getvalue()


def upload_parameters(wav: bytes, name: str, now_ms: int | None = None) -> list[dict[str, Any]]:
    encoded = base64.b64encode(wav).decode("ascii")
    chunks = [encoded[index:index + _UPLOAD_CHUNK_CHARS] for index in range(0, len(encoded), _UPLOAD_CHUNK_CHARS)]
    if not chunks:
        chunks = [""]
    stamp = int(time.time() * 1000) if now_ms is None else now_ms
    digest = hashlib.md5(wav).hexdigest()
    total = len(chunks)
    return [
        {
            "file_name": name,
            "file_type": "wav",
            "file_size": len(wav),
            "current_block_index": index,
            "total_block_number": total,
            "block_content": chunk,
            "current_block_size": len(chunk),
            "file_md5": digest,
            "create_time": stamp,
        }
        for index, chunk in enumerate(chunks, 1)
    ]


def _audio_names(response: Any) -> str:
    try:
        payload = response["data"]["data"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        items = payload.get("audio_list") or []
    except (KeyError, TypeError, ValueError, json.JSONDecodeError, AttributeError):
        return ""
    names = []
    for item in items:
        if isinstance(item, dict):
            custom = item.get("CUSTOM_NAME", item.get("custom_name"))
            if custom:
                names.append(str(custom))
    return ",".join(names[:8])


def audio_identity(response: Any, name: str) -> str | None:
    try:
        payload = response["data"]["data"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        items = payload.get("audio_list") or []
    except (KeyError, TypeError, ValueError, json.JSONDecodeError, AttributeError):
        return None
    for item in items:
        if not isinstance(item, dict):
            continue
        custom = item.get("CUSTOM_NAME", item.get("custom_name"))
        unique = item.get("UNIQUE_ID", item.get("unique_id"))
        if custom == name and unique:
            return str(unique)
    return None


def _clip_name() -> str:
    return f"ors{int(time.time() * 1000) % 1000000:06d}"


async def _pause_body(connection: Any) -> None:
    try:
        await _request(_publisher(connection), _AUDIO_HUB_TOPIC, _AUDIO_PAUSE, {})
    except Exception as exc:
        runtime_log("Go2", "Warning", f"机身播放未暂停：{exc}")


async def _speak_on_body(
    connection: Any, samples: Sequence[float], sample_rate: int, cancel: Event | None,
) -> None:
    await play_body_audio(_publisher(connection), samples, sample_rate, cancel)


async def play_body_audio(
    publish: Any,
    samples: Sequence[float],
    sample_rate: int,
    cancel: Event | None,
    *,
    pause: float = 0.1,
    hold: float | None = None,
    name: str | None = None,
) -> None:
    """Upload one wav and play it once on the body speaker."""
    wav = body_wav(samples, sample_rate)
    clip = name or _clip_name()
    blocks = upload_parameters(wav, clip)
    for block in blocks:
        if cancel is not None and cancel.is_set():
            return
        response = await _request(publish, _AUDIO_HUB_TOPIC, _AUDIO_UPLOAD, block)
        if status_code(response) != 0:
            raise RuntimeError(f"音频上传失败 code={status_code(response)}")
        if pause:
            await asyncio.sleep(pause)
    found = None
    listing: Any = None
    for _attempt in range(5):
        listing = await _request(publish, _AUDIO_HUB_TOPIC, _AUDIO_LIST, {})
        found = audio_identity(listing, clip)
        if found:
            break
        await asyncio.sleep(0.2)
    if not found:
        raise RuntimeError(f"机身没有收下这段音频 names={_audio_names(listing)}")
    mode = await _request(publish, _AUDIO_HUB_TOPIC, _AUDIO_PLAY_MODE, {"play_mode": "no_cycle"})
    if status_code(mode) != 0:
        raise RuntimeError(f"播放模式未设置 code={status_code(mode)}")
    started = await _request(publish, _AUDIO_HUB_TOPIC, _AUDIO_PLAY, {"unique_id": found})
    if status_code(started) != 0:
        raise RuntimeError(f"机身播放失败 code={status_code(started)}")
    runtime_log("Go2", "Info", "机身开始播放")
    duration = (len(samples) / sample_rate) + 1.0 if hold is None else hold
    deadline = time.monotonic() + max(0.0, duration)
    while time.monotonic() < deadline:
        if cancel is not None and cancel.is_set():
            await _request(publish, _AUDIO_HUB_TOPIC, _AUDIO_PAUSE, {})
            break
        await asyncio.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
    try:
        deleted = await _request(publish, _AUDIO_HUB_TOPIC, _AUDIO_DELETE, {"unique_id": found})
        if status_code(deleted) != 0:
            runtime_log("Go2", "Warning", f"机身音频未删除 code={status_code(deleted)}")
    except Exception as exc:
        runtime_log("Go2", "Warning", f"机身音频未删除：{exc}")

