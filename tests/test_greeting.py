from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from robotsoul.runlog import configure, current
from robotsoul.voice.engine import SherpaVoiceEngine, SynthesizedAudio
from robotsoul.voice.greeting import greeting_for_local_time
from robotsoul.voice.service import VoiceService


_TZ = timezone(timedelta(hours=8))


def _at(hour: int, minute: int) -> datetime:
    return datetime(2026, 11, 27, hour, minute, tzinfo=_TZ)


class GreetingTests(unittest.TestCase):
    def test_local_clock_selects_the_four_greetings(self) -> None:
        cases = {
            (4, 59): "晚上好",
            (5, 0): "早上好",
            (10, 59): "早上好",
            (11, 0): "中午好",
            (12, 59): "中午好",
            (13, 0): "下午好",
            (17, 59): "下午好",
            (18, 0): "晚上好",
            (23, 30): "晚上好",
            (0, 0): "晚上好",
        }
        for (hour, minute), phrase in cases.items():
            with self.subTest(hour=hour, minute=minute):
                self.assertEqual(greeting_for_local_time(_at(hour, minute)), phrase)

    def test_ready_announcement_is_spoken_without_loading_wake_models(self) -> None:
        spoken: list[tuple[tuple[float, ...], int]] = []

        class Engine:
            def synthesize_speech(self, text: str) -> SynthesizedAudio:
                self.text = text
                return SynthesizedAudio((0.2, -0.2), 16000)

            def close(self) -> None:
                return None

        class Speaker:
            def play(self, samples, sample_rate: int) -> None:
                spoken.append((tuple(samples), sample_rate))

            def close(self) -> None:
                return None

        engine = Engine()
        service = self._service(engine, Speaker())
        service.announce_ready(now=_at(10, 54))
        service._reply_queue.get_nowait()()
        self.assertEqual(engine.text, "早上好")
        self.assertEqual(spoken, [((0.2, -0.2), 16000)])

    def test_missing_speaker_and_synthesis_errors_do_not_raise(self) -> None:
        class Engine:
            def synthesize_speech(self, _text: str) -> SynthesizedAudio:
                raise RuntimeError("tts down")

            def close(self) -> None:
                return None

        class Speaker:
            def play(self, _samples, _rate: int) -> None:
                raise AssertionError("played without audio")

            def close(self) -> None:
                return None

        silent = self._service(Engine(), None)
        silent.announce_ready(now=_at(19, 0))
        silent._reply_queue.get_nowait()()

        failed = self._service(Engine(), Speaker())
        failed.announce_ready(now=_at(15, 0))
        failed._reply_queue.get_nowait()()

    def test_speech_synthesis_does_not_load_the_wake_model(self) -> None:
        class Speech:
            def synthesize(self, text: str):
                self.text = text
                return (0.1, -0.1), 8000

        speech = Speech()
        engine = SherpaVoiceEngine(".", "索拉", speech=speech)

        def fail_load() -> None:
            raise AssertionError("wake model loaded")

        engine._ensure_loaded = fail_load  # type: ignore[method-assign]
        audio = engine.synthesize_speech("中午好")
        self.assertEqual(speech.text, "中午好")
        self.assertEqual(audio.sample_rate, 8000)
        with self.assertRaises(AssertionError):
            engine.synthesize("中午好")

    def _service(self, engine: object, speaker: object | None) -> VoiceService:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        previous = current().directory
        configure(temporary.name)
        self.addCleanup(configure, previous)

        class Capture:
            def set_callback(self, _callback) -> None:
                return None

            def close(self) -> None:
                return None

        service = VoiceService(capture=Capture(), engine=engine, run_text=lambda text: text, speaker=speaker)
        self.addCleanup(service.stop)
        return service


if __name__ == "__main__":
    unittest.main()
