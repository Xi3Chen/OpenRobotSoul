"""Lazy sounddevice adapters. Importing this module never probes or opens hardware."""

from __future__ import annotations

import inspect
import os
from array import array
import shutil
import subprocess
from threading import Event, Lock, Thread
from typing import Any, Callable, Sequence


class VoiceAudioError(RuntimeError):
    pass


def _sounddevice() -> Any:
    try:
        import sounddevice
    except ImportError as exc:
        raise VoiceAudioError("sounddevice is required for local audio I/O") from exc
    return sounddevice


def resolve_pulse_source(device: str | None) -> str | None:
    """Map a voice device id to a PulseAudio source name."""
    if device in (None, "", "default"):
        return os.environ.get("ROBOTSOUL_VOICE_PULSE_SOURCE") or None
    if device != "usb-microphone":
        return device
    return _pulse_usb_source()


def resolve_pulse_sink(device: str | None) -> str | None:
    """Map a voice device id to a PulseAudio sink name."""
    if device in (None, "", "default"):
        return os.environ.get("ROBOTSOUL_VOICE_PULSE_SINK") or None
    if device != "usb-speaker":
        return device
    return _pulse_usb_sink()


def _pulse_usb_sink() -> str | None:
    """Return the first USB playback sink, such as a USB2.0 Audio adapter."""
    pactl = shutil.which("pactl")
    if pactl is None:
        return None
    completed = _pulse_run(pactl, "list", "sinks", "short")
    if completed is None or completed.returncode != 0:
        return None
    for line in completed.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        name = parts[1].strip()
        if name and "usb" in name.lower():
            return name
    return None


def _is_preferred_wireless_mic(name: str) -> bool:
    """Prefer DJI Wireless Mic RX (and similar USB wireless receivers) over other USB mics."""
    lowered = name.lower().replace(" ", "_")
    return "wireless_mic" in lowered or "dji" in lowered


def _pulse_run(pactl: str, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            [pactl, *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _pulse_source_records(pactl: str) -> list[dict[str, str]]:
    """Parse ``pactl list sources`` into name/property records (skips monitors)."""
    completed = _pulse_run(pactl, "list", "sources")
    if completed is None or completed.returncode != 0:
        return []
    records: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for raw in completed.stdout.splitlines():
        line = raw.strip()
        if line.startswith("Source #"):
            if current and current.get("name") and not current["name"].endswith(".monitor"):
                records.append(current)
            current = {}
            continue
        if current is None:
            continue
        if line.startswith("Name:"):
            current["name"] = line.split(":", 1)[1].strip()
        elif line.startswith("Description:"):
            current["description"] = line.split(":", 1)[1].strip()
        elif " = " in line:
            key, value = line.split(" = ", 1)
            current[key.strip()] = value.strip().strip('"')
    if current and current.get("name") and not current["name"].endswith(".monitor"):
        records.append(current)
    return records


def _pulse_source_is_usb_mic(record: dict[str, str]) -> bool:
    blob = " ".join(
        (
            record.get("name", ""),
            record.get("description", ""),
            record.get("device.bus", ""),
            record.get("device.product.name", ""),
            record.get("alsa.card_name", ""),
            record.get("udev.id", ""),
            record.get("device.icon_name", ""),
        )
    ).lower()
    if record.get("name", "").endswith(".monitor"):
        return False
    return (
        "usb" in blob
        or "wireless_mic" in blob.replace(" ", "_")
        or "dji" in blob
        or record.get("device.bus", "").lower() == "usb"
    )


def _pulse_card_input_profiles(card_text: str) -> tuple[str, str, list[str]]:
    """Return ``(card_name, active_profile, input_profiles)`` from one card block."""
    card_name = ""
    active = ""
    profiles: list[str] = []
    in_profiles = False
    for raw in card_text.splitlines():
        line = raw.strip()
        if line.startswith("Name:"):
            card_name = line.split(":", 1)[1].strip()
        elif line.startswith("Profiles:"):
            in_profiles = True
        elif line.startswith("Active Profile:"):
            in_profiles = False
            active = line.split(":", 1)[1].strip()
        elif line.startswith("Ports:"):
            in_profiles = False
        elif in_profiles and line.startswith("input:"):
            # e.g. input:analog-stereo: Analog Stereo Input (...)
            parts = line.split(":", 2)
            if len(parts) >= 2:
                profiles.append(f"input:{parts[1]}")
    return card_name, active, profiles


def _pulse_card_source_present(card_name: str, source_names: Sequence[str]) -> bool:
    """True when Pulse already exposes a source belonging to ``card_name``."""
    # alsa_card.usb-DJI_... ↔ alsa_input.usb-DJI_....analog-stereo
    token = card_name.removeprefix("alsa_card.").lower()
    if not token:
        return False
    return any(token in name.lower() for name in source_names)


def _ensure_pulse_usb_card_profile(pactl: str) -> None:
    """Activate an input profile on a DJI/USB card when udev left it silent.

    After reboot Pulse sometimes keeps ``Active Profile: input:...`` while the
    matching source is missing. Toggle the profile off/on to recreate it.
    """
    completed = _pulse_run(pactl, "list", "cards")
    if completed is None or completed.returncode != 0 or not completed.stdout.strip():
        return
    source_names = [record.get("name", "") for record in _pulse_source_records(pactl)]
    blocks = completed.stdout.split("Card #")
    for block in blocks[1:]:
        card_name, active, profiles = _pulse_card_input_profiles(block)
        marker = " ".join((card_name, block[:400]))
        if not card_name or not _is_preferred_wireless_mic(marker):
            continue
        if not profiles:
            continue
        has_source = _pulse_card_source_present(card_name, source_names)
        if has_source and active not in ("", "off") and active.startswith("input:"):
            continue
        if has_source and active not in ("", "off"):
            continue
        # Ghost profile (active input, no source) or profile still off.
        if active not in ("", "off"):
            _pulse_run(pactl, "set-card-profile", card_name, "off")
        for profile in profiles:
            result = _pulse_run(pactl, "set-card-profile", card_name, profile)
            if result is not None and result.returncode == 0:
                break


def _pulse_unmute_source(pactl: str, source: str) -> None:
    """Clear soft mute on a capture source; ignore failures on older Pulse builds."""
    if not source:
        return
    _pulse_run(pactl, "set-source-mute", source, "0")


def _pulse_usb_source() -> str | None:
    """Return the best available USB input source, preferring a DJI wireless mic RX.

    On Jetson, a freshly plugged DJI RX may appear as ``alsa_input.N.analog-stereo``
    (no ``usb`` substring in the source name). Match by bus/product/description too.
    """
    pactl = shutil.which("pactl")
    if pactl is None:
        return None
    _ensure_pulse_usb_card_profile(pactl)
    records = _pulse_source_records(pactl)
    usb_sources = [record["name"] for record in records if _pulse_source_is_usb_mic(record)]
    for record in records:
        name = record.get("name", "")
        if name in usb_sources and _is_preferred_wireless_mic(
            " ".join((name, record.get("description", ""), record.get("device.product.name", ""), record.get("udev.id", "")))
        ):
            _pulse_unmute_source(pactl, name)
            return name
    if usb_sources:
        _pulse_unmute_source(pactl, usb_sources[0])
        return usb_sources[0]
    # Fall back to the short listing used by older Pulse builds / tests.
    completed = _pulse_run(pactl, "list", "sources", "short")
    if completed is None or completed.returncode != 0:
        return None
    short_sources: list[str] = []
    for line in completed.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        name = parts[1].strip()
        lowered = name.lower()
        if not name or name.endswith(".monitor"):
            continue
        if "usb" in lowered or _is_preferred_wireless_mic(name):
            short_sources.append(name)
    for name in short_sources:
        if _is_preferred_wireless_mic(name):
            _pulse_unmute_source(pactl, name)
            return name
    if short_sources:
        _pulse_unmute_source(pactl, short_sources[0])
        return short_sources[0]
    return None


def _pulse_source_exists(name: str) -> bool:
    """True when PulseAudio currently exposes the named source."""
    pactl = shutil.which("pactl")
    if pactl is None or not name:
        return False
    try:
        completed = subprocess.run(
            [pactl, "list", "sources", "short"],
            check=False,
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if completed.returncode != 0:
        return False
    for line in completed.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[1].strip() == name:
            return True
    return False


def _resolve_device(sd: Any, device: Any, direction: str) -> Any:
    aliases = {"usb-microphone": ("input", "max_input_channels"), "usb-speaker": ("output", "max_output_channels")}
    if device not in aliases:
        return device
    expected_direction, channel_key = aliases[device]
    if direction != expected_direction:
        raise VoiceAudioError(f"{device} cannot be used as an audio {direction} device")
    try:
        usb_indexes: list[int] = []
        for index, info in enumerate(sd.query_devices()):
            name = str(info.get("name", ""))
            if "usb" in name.lower() and int(info.get(channel_key, 0)) > 0:
                if device == "usb-microphone" and _is_preferred_wireless_mic(name):
                    return index
                usb_indexes.append(index)
        return usb_indexes[0] if usb_indexes else None
    except Exception as exc:
        raise VoiceAudioError(f"Unable to enumerate USB {direction} devices: {exc}") from exc


class SoundDeviceCapture:
    def __init__(self, callback: Callable[[Sequence[float], int], None], device: Any = None,
                 sample_rate: int = 16000, block_duration: float = 0.1, channels: int = 1):
        self.callback = callback
        self.device = device
        self.sample_rate = sample_rate
        self.block_duration = block_duration
        self.channels = channels
        self._stream: Any = None

    def set_callback(self, callback: Callable[[Sequence[float], int], None]) -> None:
        self.callback = callback

    def probe(self) -> bool:
        sd = _sounddevice()
        try:
            device = _resolve_device(sd, self.device, "input")
            if self.device == "usb-microphone" and device is None:
                return False
            info = sd.query_devices(device, "input")
            return int(info.get("max_input_channels", 0)) >= self.channels
        except Exception:
            return False

    def open(self) -> None:
        if self._stream is not None:
            return
        sd = _sounddevice()
        device = _resolve_device(sd, self.device, "input")
        if self.device == "usb-microphone" and device is None:
            raise VoiceAudioError("No USB microphone is available")
        if not self.probe():
            raise VoiceAudioError(f"No input device with {self.channels} channel(s) available")

        def on_audio(indata: Any, _frames: int, _time: Any, status: Any) -> None:
            if status:
                return
            # Own the callback data before returning to PortAudio.
            copied = indata.copy()
            if getattr(copied, "ndim", 1) > 1:
                copied = copied[:, 0]
            if hasattr(copied, "tolist"):
                copied = copied.tolist()
            self.callback(tuple(float(value) for value in copied), self.sample_rate)

        try:
            self._stream = sd.InputStream(device=device, samplerate=self.sample_rate,
                                          channels=self.channels, dtype="float32",
                                          blocksize=max(1, int(self.sample_rate * self.block_duration)),
                                          callback=on_audio)
            self._stream.start()
        except Exception as exc:
            self._stream = None
            raise VoiceAudioError(f"Unable to open input audio device: {exc}") from exc

    def close(self) -> None:
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop()
            finally:
                stream.close()


class SoundDeviceOutput:
    def __init__(self, device: Any = None):
        self.device = device

    def play(self, samples: Sequence[float], sample_rate: int, cancel: Event | None = None) -> None:
        if not samples:
            return
        sd = _sounddevice()
        device = _resolve_device(sd, self.device, "output")
        if self.device == "usb-speaker" and device is None:
            raise VoiceAudioError("No USB speaker is available")
        try:
            sd.play(samples, samplerate=sample_rate, device=device, blocking=False)
            if cancel is None:
                wait = getattr(sd, "wait", None)
                if callable(wait):
                    wait()
                return
            while not cancel.is_set():
                active = _sounddevice_active(sd)
                if active is False:
                    return
                cancel.wait(0.02)
        except Exception as exc:
            raise VoiceAudioError(f"Unable to play audio: {exc}") from exc

    def stop(self) -> None:
        _sounddevice().stop()

    def close(self) -> None:
        self.stop()


class PulseAudioCapture:
    """Linux PulseAudio capture adapter used on phones without PortAudio.

    ``device`` may be a stable alias such as ``usb-microphone`` (resolved fresh on
    every open so a replugged DJI RX is rediscovered) or a concrete Pulse source
    name. The last successfully opened source is exposed on ``device`` for status.
    """

    def __init__(self, callback: Callable[[Sequence[float], int], None], device: str | None = None,
                 sample_rate: int = 48000, block_duration: float = 0.1):
        self.callback = callback
        requested = device if device is not None else os.environ.get("ROBOTSOUL_VOICE_PULSE_SOURCE")
        self._requested_device = requested
        self.device = requested
        self.sample_rate = sample_rate
        self.block_bytes = max(2, int(sample_rate * block_duration) * 2)
        self._process: subprocess.Popen[bytes] | None = None
        self._stop = Event()
        self._thread: Thread | None = None

    def set_callback(self, callback: Callable[[Sequence[float], int], None]) -> None:
        self.callback = callback

    def probe(self) -> bool:
        if shutil.which("parec") is None or shutil.which("pactl") is None:
            return False
        # A dead parec means the source went away; report unavailable so the
        # arbiter closes and the next successful probe reopens on a fresh source.
        if self._process is not None and self._process.poll() is not None:
            return False
        requested = self._requested_device
        if requested == "usb-microphone":
            return _pulse_usb_source() is not None
        if requested in (None, "", "default"):
            return True
        # Concrete source names must still be present after unplug/replug.
        return _pulse_source_exists(str(requested))

    def open(self) -> None:
        if self._process is not None:
            if self._process.poll() is None:
                return
            self.close()
        if shutil.which("parec") is None or shutil.which("pactl") is None:
            raise VoiceAudioError("parec and pactl are required for PulseAudio capture")
        source = resolve_pulse_source(self._requested_device)
        if self._requested_device == "usb-microphone" and not source:
            raise VoiceAudioError("No USB microphone is available")
        if (
            self._requested_device not in (None, "", "default", "usb-microphone")
            and source
            and not _pulse_source_exists(source)
        ):
            raise VoiceAudioError(f"PulseAudio source is unavailable: {source}")
        command = ["parec", "--raw", "--format=s16le", f"--rate={self.sample_rate}", "--channels=1"]
        if source:
            command.append(f"--device={source}")
        try:
            self._process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as exc:
            raise VoiceAudioError(f"Unable to open PulseAudio input: {exc}") from exc
        self.device = source or self._requested_device
        self._stop.clear()
        self._thread = Thread(target=self._read, name="pulseaudio-capture", daemon=True)
        self._thread.start()

    def _read(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            return
        while not self._stop.is_set():
            data = process.stdout.read(self.block_bytes)
            if not data:
                return
            samples = array("h")
            samples.frombytes(data[: len(data) - (len(data) % 2)])
            self.callback(tuple(value / 32768.0 for value in samples), self.sample_rate)

    def close(self) -> None:
        self._stop.set()
        process, self._process = self._process, None
        if process is not None:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=1)
        # Keep the stable alias so the next open() re-resolves a replugged RX.
        self.device = self._requested_device


class PulseAudioOutput:
    """Linux PulseAudio playback adapter used on phones without PortAudio.

    ``play`` is the blocking path used for one-off sounds.  ``start``/``write``/
    ``finish`` keep a single pacat process for a whole reply, so every TTS unit
    can be written as soon as it is synthesized instead of restarting the player
    per unit.
    """

    supports_streaming = True

    def __init__(self, device: str | None = None):
        self._requested_device = device
        self.device = device or os.environ.get("ROBOTSOUL_VOICE_PULSE_SINK")
        self._process: subprocess.Popen[bytes] | None = None
        self._sample_rate: int | None = None
        self._lock = Lock()

    def _sink(self) -> str | None:
        requested = self._requested_device
        if requested in (None, "", "default"):
            return os.environ.get("ROBOTSOUL_VOICE_PULSE_SINK") or None
        sink = resolve_pulse_sink(requested)
        if requested == "usb-speaker" and not sink:
            raise VoiceAudioError("No USB speaker is available")
        self.device = sink
        return sink

    def _command(self, sample_rate: int) -> list[str]:
        command = ["pacat", "--raw", "--format=s16le", f"--rate={sample_rate}", "--channels=1"]
        sink = self._sink()
        if sink:
            command.append(f"--device={sink}")
        return command

    @staticmethod
    def _pcm(samples: Sequence[float]) -> bytes:
        values = array("h", (max(-32768, min(32767, int(float(value) * 32767.0))) for value in samples))
        return values.tobytes()

    def play(self, samples: Sequence[float], sample_rate: int, cancel: Event | None = None) -> None:
        if not samples:
            return
        if shutil.which("pacat") is None:
            raise VoiceAudioError("pacat is required for PulseAudio playback")
        data = self._pcm(samples)
        command = self._command(sample_rate)
        process: subprocess.Popen[bytes] | None = None
        try:
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            with self._lock:
                self._process = process
            if cancel is None:
                process.communicate(data, timeout=max(2.0, len(data) / (sample_rate * 2) + 2.0))
                return
            writer = Thread(target=_write_pacat, args=(process, data), name="pulseaudio-playback", daemon=True)
            writer.start()
            while writer.is_alive() or process.poll() is None:
                if cancel.is_set():
                    process.kill()
                    break
                try:
                    process.wait(timeout=0.05)
                except subprocess.TimeoutExpired:
                    continue
            writer.join(timeout=1)
        except (OSError, subprocess.TimeoutExpired) as exc:
            if process is not None and process.poll() is None:
                process.kill()
            raise VoiceAudioError(f"Unable to play through PulseAudio: {exc}") from exc
        finally:
            with self._lock:
                if self._process is process:
                    self._process = None

    def start(self, sample_rate: int) -> None:
        """Start a persistent pacat process for chunked playback."""
        with self._lock:
            process = self._process
            self._process = None
        if process is not None:
            _kill(process)
        if shutil.which("pacat") is None:
            raise VoiceAudioError("pacat is required for PulseAudio playback")
        try:
            process = subprocess.Popen(self._command(sample_rate), stdin=subprocess.PIPE,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except OSError as exc:
            raise VoiceAudioError(f"Unable to start PulseAudio playback: {exc}") from exc
        with self._lock:
            self._process = process
            self._sample_rate = sample_rate

    def write(self, samples: Sequence[float]) -> None:
        """Write one PCM chunk to the persistent player (blocks only on backpressure)."""
        with self._lock:
            process = self._process
        if process is None or process.stdin is None:
            raise VoiceAudioError("PulseAudio playback has not been started")
        if not samples:
            return
        try:
            process.stdin.write(self._pcm(samples))
            process.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            self.stop()
            raise VoiceAudioError(f"Unable to write audio to PulseAudio: {exc}") from exc

    def finish(self, timeout: float = 5.0) -> None:
        """Close stdin so pacat drains, then wait for it to exit."""
        with self._lock:
            process, self._process = self._process, None
            self._sample_rate = None
        if process is None:
            return
        try:
            if process.stdin is not None:
                process.stdin.close()
            process.wait(timeout=timeout)
        except (OSError, subprocess.TimeoutExpired):
            _kill(process)

    def stop(self) -> None:
        with self._lock:
            process, self._process = self._process, None
            self._sample_rate = None
        if process is not None:
            _kill(process)

    def close(self) -> None:
        self.stop()


def _kill(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        try:
            process.kill()
        except OSError:
            return


def _write_pacat(process: subprocess.Popen[bytes], data: bytes) -> None:
    try:
        if process.stdin is None:
            return
        process.stdin.write(data)
        process.stdin.close()
    except Exception:
        return


def _sounddevice_active(sd: Any) -> bool | None:
    get_stream = getattr(sd, "get_stream", None)
    if not callable(get_stream):
        return None
    try:
        return bool(get_stream().active)
    except Exception:
        return False


class InterruptibleOutput:
    """One current utterance. A new play() or stop() drops whatever is still queued.

    When the backend supports streaming (``start``/``write``/``finish``), a whole
    reply is written into one player process; the low-latency reply pipeline
    uses that path and falls back to one ``play`` call per TTS unit otherwise.
    """

    def __init__(self, backend: Any):
        self._backend = backend
        self._state = Lock()
        self._playback = Lock()
        self._generation = 0
        self._cancel = Event()

    @property
    def supports_streaming(self) -> bool:
        starter = getattr(self._backend, "start", None)
        writer = getattr(self._backend, "write", None)
        return callable(starter) and callable(writer)

    def start(self, sample_rate: int) -> None:
        """Begin one streamed utterance; a previous one is stopped first."""
        with self._state:
            self._generation += 1
            previous = self._cancel
            self._cancel = Event()
        previous.set()
        _stop_backend(self._backend)
        self._backend.start(sample_rate)

    def write(self, samples: Sequence[float]) -> None:
        writer = getattr(self._backend, "write", None)
        if not callable(writer):
            raise VoiceAudioError("audio backend does not support streamed playback")
        writer(samples)

    def finish(self, timeout: float = 5.0) -> None:
        finisher = getattr(self._backend, "finish", None)
        if callable(finisher):
            finisher(timeout)

    def play(self, samples: Sequence[float], sample_rate: int) -> bool:
        """Play one utterance. Returns True when this utterance is replaced or stopped."""
        if not samples:
            return False
        my_cancel = Event()
        with self._state:
            self._generation += 1
            token = self._generation
            previous = self._cancel
            self._cancel = my_cancel
        previous.set()
        _stop_backend(self._backend)
        with self._playback:
            with self._state:
                if token != self._generation:
                    return True
            _invoke_play(self._backend, samples, sample_rate, my_cancel)
        with self._state:
            return token != self._generation or my_cancel.is_set()

    def stop(self) -> None:
        with self._state:
            self._generation += 1
            previous = self._cancel
            self._cancel = Event()
        previous.set()
        _stop_backend(self._backend)

    def close(self) -> None:
        self.stop()
        closer = getattr(self._backend, "close", None)
        if callable(closer):
            closer()


def _stop_backend(backend: Any) -> None:
    stopper = getattr(backend, "stop", None)
    if callable(stopper):
        stopper()


def _invoke_play(backend: Any, samples: Sequence[float], sample_rate: int, cancel: Event) -> None:
    play = backend.play
    try:
        parameters = inspect.signature(play).parameters
    except (TypeError, ValueError):
        parameters = {}
    if "cancel" in parameters:
        play(samples, sample_rate, cancel=cancel)
        return
    play(samples, sample_rate)
