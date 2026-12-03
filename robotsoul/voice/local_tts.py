"""Start the pinned local Xiao-Ya server when TTS has no configured endpoint.

An empty ``speech.tts.base_url`` means this process should launch the OpenAI-compatible
server and point the speech client at it. ``ROBOTSOUL_TTS_BASE_URL`` counts as configured,
so an environment override does not launch a second server. The injected address stays in
memory: ``config/voice.json`` is not rewritten. A configured URL that cannot be reached is
left alone. ASR is not started here.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from threading import Event, Lock, Thread, current_thread
from urllib.request import urlopen

from robotsoul.runlog import log as runtime_log
from robotsoul.voice.speech_api import COSYVOICE_ZERO_SHOT, SpeechConfig, SpeechEndpoint


LOCAL_TTS_MODEL = "xiao_ya"
LOCAL_TTS_VOICE = "xiao_ya"
_MODEL_DIR = Path("models/tts-zh-xiao-ya-int8/vits-piper-zh_CN-xiao_ya-medium-int8")
_MODEL_FILES = ("zh_CN-xiao_ya-medium.onnx", "tokens.txt", "lexicon.txt")
_BACKOFF_SECONDS = (1.0, 2.0, 4.0, 8.0, 16.0)
_PREFERRED_PORT = 9100


def tts_is_configured(endpoint: SpeechEndpoint) -> bool:
    """True when a remote protocol or URL was explicitly selected."""
    if endpoint.protocol == COSYVOICE_ZERO_SHOT:
        return True
    if os.environ.get("ROBOTSOUL_TTS_BASE_URL", "").strip():
        return True
    return bool(endpoint.base_url.strip())


def prepare_local_tts(
    speech: SpeechConfig,
    *,
    resource_root: str | Path,
    script: str | Path,
    health_timeout: float = 30.0,
) -> tuple[SpeechConfig, LocalTtsSupervisor | None]:
    """Return speech unchanged when TTS is configured or the local model cannot start."""
    if tts_is_configured(speech.tts):
        return speech, None
    script_path = Path(script)
    model_dir = Path(resource_root) / _MODEL_DIR
    if not script_path.is_file():
        runtime_log("Voice", "Warning", f"未配置 TTS，本地启动脚本不存在：{script_path}")
        return speech, None
    missing = [name for name in _MODEL_FILES if not (model_dir / name).is_file()]
    if missing:
        runtime_log("Voice", "Warning", f"未配置 TTS，本地小雅模型不完整：{model_dir} 缺少 {', '.join(missing)}")
        return speech, None
    port = _choose_port()
    command = [
        sys.executable,
        str(script_path),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--model-dir",
        str(model_dir),
    ]
    supervisor = LocalTtsSupervisor(command, port, health_timeout=health_timeout)
    try:
        base_url = supervisor.start()
    except Exception as exc:
        runtime_log("Voice", "Warning", f"本地 TTS 启动失败：{exc}")
        supervisor.stop()
        return speech, None
    runtime_log("Voice", "Info", f"未配置 TTS，已启动本地小雅 {base_url}")
    endpoint = replace(speech.tts, base_url=base_url, model=LOCAL_TTS_MODEL, voice=LOCAL_TTS_VOICE)
    return replace(speech, tts=endpoint), supervisor


class LocalTtsSupervisor:
    """Owns one loopback TTS process and restarts it with capped backoff."""

    def __init__(
        self,
        command: list[str],
        port: int,
        *,
        health_timeout: float = 30.0,
        backoff: tuple[float, ...] = _BACKOFF_SECONDS,
        popen=None,
        healthy=None,
        log=None,
    ) -> None:
        self._command = command
        self._port = port
        self._health_timeout = health_timeout
        self._backoff = backoff
        self._popen = subprocess.Popen if popen is None else popen
        self._healthy = _endpoint_ready if healthy is None else healthy
        self._log = log or _voice_log
        self.base_url = f"http://127.0.0.1:{port}/v1"
        self._process: subprocess.Popen[str] | None = None
        self._thread: Thread | None = None
        self._stop = Event()
        self._lock = Lock()
        self._tail: list[str] = []

    def start(self) -> str:
        self._stop.clear()
        self._spawn()
        if not self._wait_healthy():
            time.sleep(0.05)
            detail = self._last_output()
            code = self._process.poll() if self._process is not None else None
            self.stop()
            raise RuntimeError(f"local TTS exited before it was ready (code={code}): {detail}")
        self._thread = Thread(target=self._watch, name="local-tts", daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            process = self._process
        if process is not None:
            _terminate(process)
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not current_thread():
            thread.join(timeout=5)

    def _spawn(self) -> None:
        if self._stop.is_set():
            return
        process = self._popen(
            self._command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        with self._lock:
            if self._stop.is_set():
                _terminate(process)
                return
            self._process = process
        stream = process.stdout
        if stream is not None:
            Thread(target=self._drain, args=(stream,), name="local-tts-log", daemon=True).start()

    def _watch(self) -> None:
        failures = 0
        while not self._stop.is_set():
            process = self._process
            if process is None:
                return
            while process.poll() is None and not self._stop.is_set():
                try:
                    process.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    continue
            if self._stop.is_set():
                return
            failures += 1
            if failures > len(self._backoff):
                self._log("Error", f"本地 TTS 连续退出 {failures} 次，已停止重启")
                return
            delay = self._backoff[failures - 1]
            self._log("Warning", f"本地 TTS 退出 code={process.returncode}，{delay:g} 秒后重启")
            if self._stop.wait(delay):
                return
            self._spawn()
            if self._wait_healthy():
                failures = 0
                self._log("Info", f"本地 TTS 已重新监听 {self.base_url}")
                continue
            self._log("Warning", f"本地 TTS 重启后未就绪：{self._last_output()}")
            with self._lock:
                current = self._process
            if current is not None:
                _terminate(current)

    def _wait_healthy(self) -> bool:
        deadline = time.monotonic() + self._health_timeout
        while time.monotonic() < deadline:
            if self._stop.is_set():
                return False
            process = self._process
            if process is None or process.poll() is not None:
                return False
            if self._healthy(self._port):
                return True
            if self._stop.wait(0.1):
                return False
        return False

    def _drain(self, stream) -> None:
        try:
            for line in stream:
                text = line.strip()
                if not text:
                    continue
                with self._lock:
                    self._tail.append(text)
                    del self._tail[:-20]
        except Exception:
            return

    def _last_output(self) -> str:
        with self._lock:
            return " | ".join(self._tail[-5:])


def _choose_port(preferred: int = _PREFERRED_PORT) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", preferred))
        except OSError:
            sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _endpoint_ready(port: int) -> bool:
    try:
        with urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=0.5) as response:
            return 200 <= response.status < 300
    except Exception:
        return False


def _voice_log(level: str, message: str) -> None:
    runtime_log("Voice", level, message)


def _terminate(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    pid = getattr(process, "pid", 0) or 0
    if os.name == "posix" and pid > 1:
        try:
            if os.getpgid(pid) == pid:
                os.killpg(pid, signal.SIGTERM)
                _wait_or_kill_group(process, pid)
                return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        process.terminate()
    except Exception:
        return
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except Exception:
            return


def _wait_or_kill_group(process: subprocess.Popen[str], pid: int) -> None:
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.kill()
            except Exception:
                return
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            return
