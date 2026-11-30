from __future__ import annotations

import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from robotsoul.agent import DemoAgent
from robotsoul.profiles import load_profile
from robotsoul.runlog import configure, current
from robotsoul.runtime import RobotRuntime
from robotsoul.voice.factory import create_voice_service
from robotsoul.voice.local_tts import LocalTtsSupervisor, prepare_local_tts
from robotsoul.voice.speech_api import SpeechConfig, SpeechEndpoint


def _speech(base_url: str = "") -> SpeechConfig:
    return SpeechConfig(
        asr=SpeechEndpoint("http://192.0.2.10/v1", "qwen3-asr", 30, api_key_env="ROBOTSOUL_ASR_API_KEY"),
        tts=SpeechEndpoint(base_url, "", 30, voice="", api_key_env="ROBOTSOUL_TTS_API_KEY"),
    )


def _install_model(root: Path) -> None:
    model = root / "models" / "tts-zh-xiao-ya-int8" / "vits-piper-zh_CN-xiao_ya-medium-int8"
    model.mkdir(parents=True)
    for name in ("zh_CN-xiao_ya-medium.onnx", "tokens.txt", "lexicon.txt"):
        (model / name).write_bytes(b"x")


class _Proc:
    def __init__(self) -> None:
        self.pid = 424242
        self.returncode: int | None = None
        self.stdout = iter(())
        self.terminated = False
        self._exit = threading.Event()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is not None:
            return self.returncode
        if self._exit.wait(0 if timeout is None else timeout):
            return self.returncode
        raise subprocess.TimeoutExpired(["tts"], timeout or 0)

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15
        self._exit.set()

    def kill(self) -> None:
        self.returncode = -9
        self._exit.set()

    def die(self) -> None:
        self.returncode = 1
        self._exit.set()


class LocalTtsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.script = self.root / "run_local_tts_server.py"
        self.script.write_text("raise SystemExit(0)\n", encoding="utf-8")
        _install_model(self.root)
        self.previous_log = current().directory
        configure(self.root / "logs")
        self.addCleanup(configure, self.previous_log)
        self._env = patch.dict(os.environ, {"ROBOTSOUL_TTS_BASE_URL": ""})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.procs: list[_Proc] = []

    def _popen(self, *args, **kwargs):
        del kwargs
        proc = _Proc()
        self.procs.append(proc)
        self.commands.append(args[0])
        return proc

    def _prepare(self, speech: SpeechConfig, *, healthy=None, health_timeout: float = 0.2):
        self.commands: list[list[str]] = []
        with patch("robotsoul.voice.local_tts.subprocess.Popen", side_effect=self._popen), patch(
            "robotsoul.voice.local_tts._endpoint_ready",
            side_effect=healthy or (lambda _port: True),
        ):
            return prepare_local_tts(
                speech,
                resource_root=self.root,
                script=self.script,
                health_timeout=health_timeout,
            )

    def test_empty_tts_starts_loopback_xiao_ya_without_rewriting_config(self) -> None:
        voice = self.root / "voice.json"
        voice.write_text('{"tts":"untouched"}', encoding="utf-8")
        before = voice.read_bytes()
        speech = _speech("")
        supervisor = None
        try:
            updated, supervisor = self._prepare(speech)
            self.assertIsNotNone(supervisor)
            self.assertEqual(speech.tts.base_url, "")
            self.assertEqual(updated.asr.base_url, speech.asr.base_url)
            self.assertEqual(updated.tts.model, "xiao_ya")
            self.assertEqual(updated.tts.voice, "xiao_ya")
            self.assertTrue(updated.tts.base_url.startswith("http://127.0.0.1:"))
            self.assertTrue(updated.tts.base_url.endswith("/v1"))
            command = self.commands[0]
            self.assertEqual(command[2:4], ["--host", "127.0.0.1"])
            self.assertIn("--model-dir", command)
            self.assertNotIn("0.0.0.0", command)
            self.assertEqual(voice.read_bytes(), before)
        finally:
            if supervisor is not None:
                supervisor.stop()

    def test_configured_url_and_env_override_do_not_spawn(self) -> None:
        updated, supervisor = self._prepare(_speech("https://tts.example/v1"))
        self.assertIsNone(supervisor)
        self.assertEqual(updated.tts.base_url, "https://tts.example/v1")
        self.assertEqual(self.procs, [])
        with patch.dict(os.environ, {"ROBOTSOUL_TTS_BASE_URL": "http://10.0.0.8/v1"}):
            updated, supervisor = self._prepare(_speech(""))
        self.assertIsNone(supervisor)
        self.assertEqual(updated.tts.base_url, "")
        self.assertEqual(self.procs, [])

    def test_missing_model_does_not_spawn(self) -> None:
        for name in ("zh_CN-xiao_ya-medium.onnx", "tokens.txt", "lexicon.txt"):
            (self.root / "models" / "tts-zh-xiao-ya-int8" / "vits-piper-zh_CN-xiao_ya-medium-int8" / name).unlink()
        updated, supervisor = self._prepare(_speech(""))
        self.assertIsNone(supervisor)
        self.assertEqual(updated.tts.base_url, "")
        self.assertEqual(self.procs, [])

    def test_unhealthy_process_is_stopped_and_endpoint_stays_empty(self) -> None:
        updated, supervisor = self._prepare(_speech(""), healthy=lambda _port: False, health_timeout=0.15)
        self.assertIsNone(supervisor)
        self.assertEqual(updated.tts.base_url, "")
        self.assertTrue(self.procs[0].terminated or self.procs[0].returncode is not None)

    def test_exit_restarts_until_the_backoff_sequence_is_exhausted(self) -> None:
        logs: list[tuple[str, str]] = []
        ready = {"calls": 0}

        def healthy(_port: int) -> bool:
            ready["calls"] += 1
            return ready["calls"] == 1

        supervisor = LocalTtsSupervisor(
            ["python", str(self.script)],
            9101,
            health_timeout=0.2,
            backoff=(0.0,),
            popen=self._popen,
            healthy=healthy,
            log=lambda level, message: logs.append((level, message)),
        )
        self.commands = []
        try:
            supervisor.start()
            self.procs[0].die()
            assert supervisor._thread is not None
            supervisor._thread.join(timeout=2)
            self.assertFalse(supervisor._thread.is_alive())
            self.assertGreaterEqual(len(self.procs), 2)
            self.assertTrue(any("已停止重启" in message for _level, message in logs))
        finally:
            supervisor.stop()

    def test_factory_injects_the_local_endpoint_and_stops_it_with_the_service(self) -> None:
        voice = Path(__file__).parents[1] / "robotsoul" / "data" / "voice.json"
        before = voice.read_bytes()
        runtime = RobotRuntime.from_profile(load_profile("simulator-basic"), agent=DemoAgent())
        self.addCleanup(runtime.close)
        service = None
        try:
            with patch("robotsoul.voice.local_tts.subprocess.Popen", side_effect=self._popen), patch(
                "robotsoul.voice.local_tts._endpoint_ready", return_value=True
            ):
                self.commands = []
                service, config = create_voice_service(
                    runtime, config_path=voice, resource_root=self.root
                )
            self.assertEqual(config.speech.tts.base_url, "")
            self.assertEqual(voice.read_bytes(), before)
            endpoint = service.engine._speech.config.tts
            self.assertEqual(endpoint.model, "xiao_ya")
            self.assertEqual(endpoint.voice, "xiao_ya")
            self.assertTrue(endpoint.base_url.startswith("http://127.0.0.1:"))
            self.assertIsNotNone(service.local_tts)
        finally:
            if service is not None:
                service.stop()
                self.assertIsNone(service.local_tts)
        self.assertTrue(self.procs[0].terminated or self.procs[0].returncode is not None)


if __name__ == "__main__":
    unittest.main()
