from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from robotsoul.runlog import configure, current
from robotsoul.voice.core import CaptureState
from robotsoul.voice.engine import AsrResult, SynthesizedAudio, WakeDetection
from robotsoul.voice.service import VoiceService


class FakeCapture:
    def __init__(self, available=False):
        self.available = available
        self.opened = False
        self.callback = None
        self.probes = 0

    def probe(self):
        self.probes += 1
        return self.available

    def open(self):
        self.opened = True

    def close(self):
        self.opened = False

    def set_callback(self, callback):
        self.callback = callback


class FakeEngine:
    def __init__(self):
        self.loads = 0
        self.resets = 0
        self.closed = 0
        self.asr_called = threading.Event()
        self.tts_called = threading.Event()
        self.synthesized = []
        self.wake_phrase = "索拉"

    def load(self):
        self.loads += 1

    def reset_asr(self):
        self.resets += 1

    def accept_wake(self, _samples, _sample_rate):
        text = getattr(self, "wake_text", None)
        if text and getattr(self, "wake_once", False):
            if getattr(self, "_woke", False):
                return None
            self._woke = True
        return text

    def accept_vad(self, _samples):
        return False

    def accept_asr(self, _samples, _sample_rate):
        self.asr_called.set()
        pending = getattr(self, "asr_results", None)
        if pending:
            return pending.pop(0)
        return AsrResult("向前", True)

    def drain_speech_segments(self):
        return [type("Seg", (), {"samples": (0.1, 0.2)})()]

    def synthesize(self, _text):
        self.synthesized.append(_text)
        self.tts_called.set()
        return SynthesizedAudio((0.1, -0.1), 16000)

    def close(self):
        self.closed += 1


class VoiceServiceTests(unittest.TestCase):
    def setUp(self):
        self._logs = tempfile.TemporaryDirectory()
        self._previous_log = current().directory
        configure(self._logs.name)

    def tearDown(self):
        configure(self._previous_log)
        self._logs.cleanup()

    def test_no_microphone_sleeps_without_loading_models_until_call(self):
        capture = FakeCapture(available=False)
        engine = FakeEngine()
        runtime_called = threading.Event()
        outputs = []
        service = VoiceService(
            capture=capture,
            engine=engine,
            run_text=lambda text: runtime_called.set() or text,
            idle_probe_seconds=100,
        )
        try:
            self.assertEqual(service.start(), CaptureState.SLEEP)
            self.assertEqual(engine.loads, 0)
            generation = service.begin_call()
            self.assertEqual(service.state, CaptureState.CALL_PENDING)
            generation = service.call_connected()
            self.assertEqual(engine.loads, 1)
            self.assertFalse(capture.opened)
            service.set_call_audio_sink(lambda samples, rate: outputs.append((samples, rate)))
            self.assertTrue(service.accept_call_audio(generation, (0.1, 0.2), 16000))
            self.assertTrue(engine.asr_called.wait(2))
            self.assertTrue(runtime_called.wait(2))
            self.assertTrue(engine.tts_called.wait(2))
            deadline = time.monotonic() + 2
            while not outputs and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(outputs, [((0.1, -0.1), 16000)])
            self.assertEqual(service.end_call(), CaptureState.SLEEP)
        finally:
            service.stop()
        self.assertFalse(capture.opened)
        self.assertGreaterEqual(engine.closed, 1)

    def test_old_generation_audio_is_rejected_after_hangup(self):
        capture = FakeCapture(available=False)
        engine = FakeEngine()
        service = VoiceService(capture=capture, engine=engine, run_text=lambda text: text, idle_probe_seconds=100)
        try:
            service.start()
            generation = service.begin_call()
            generation = service.call_connected()
            service.end_call()
            self.assertFalse(service.accept_call_audio(generation, (0.1,), 16000))
        finally:
            service.stop()

    def test_unanswered_call_releases_lease_after_pending_grace(self):
        capture = FakeCapture(available=False)
        service = VoiceService(
            capture=capture,
            engine=FakeEngine(),
            run_text=lambda text: text,
            idle_probe_seconds=100,
            call_reconnect_grace_seconds=0.05,
        )
        try:
            service.start()
            service.begin_call()
            deadline = time.monotonic() + 2
            while service.state != CaptureState.SLEEP and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(service.state, CaptureState.SLEEP)
            self.assertFalse(capture.opened)
        finally:
            service.stop()

    def test_wake_and_transcript_are_recorded(self):
        capture = FakeCapture(available=True)
        engine = FakeEngine()
        engine.wake_text = "索拉"
        service = VoiceService(
            capture=capture,
            engine=engine,
            run_text=lambda text: text,
            idle_probe_seconds=100,
        )
        try:
            self.assertEqual(service.start(), CaptureState.PASSIVE)
            capture.callback((0.2, 0.1), 16000)
            deadline = time.monotonic() + 2
            lines = []
            while time.monotonic() < deadline:
                lines = current().recent(20)
                if any("唤醒：索拉" in line for line in lines) and any("提交运行时：向前" in line for line in lines):
                    break
                time.sleep(0.01)
            self.assertTrue(any("-Voice-Info] 唤醒：索拉" in line for line in lines))
            self.assertTrue(any("-Voice-Info] 识别：向前（本地麦克风）" in line for line in lines))
            self.assertTrue(any("-Voice-Info] 提交运行时：向前" in line for line in lines))
            names = os.listdir(self._logs.name)
            self.assertTrue(names)
            self.assertTrue(all(name.endswith(".log") for name in names))
            self.assertFalse((Path(self._logs.name) / "voice_events.jsonl").exists())
            self.assertFalse(any(name.endswith(".jsonl.1") for name in names))
        finally:
            service.stop()

    def test_wake_preroll_reaches_vad_before_later_audio(self):
        class Engine(FakeEngine):
            def __init__(self):
                super().__init__()
                self.vad_audio = []
                self._seen = 0

            def accept_wake(self, _samples, _sample_rate):
                self._seen += 1
                return "索拉" if self._seen == 3 else None

            def accept_vad(self, samples):
                self.vad_audio.append(samples)
                return False

            def accept_asr(self, _samples, _sample_rate):
                return AsrResult("", False)

        capture = FakeCapture(available=True)
        engine = Engine()
        service = VoiceService(
            capture=capture,
            engine=engine,
            run_text=lambda text: text,
            idle_probe_seconds=100,
        )
        try:
            self.assertEqual(service.start(), CaptureState.PASSIVE)
            capture.callback((0.1,), 16000)
            capture.callback((0.2,), 16000)
            capture.callback((0.3,), 16000)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and engine.vad_audio != [(0.1,), (0.2,), (0.3,)]:
                time.sleep(0.01)
            self.assertEqual(engine.vad_audio, [(0.1,), (0.2,), (0.3,)])
        finally:
            service.stop()

    def test_wake_crop_uses_timestamp_and_preserves_configured_preroll(self):
        class Engine(FakeEngine):
            def __init__(self):
                super().__init__()
                self.vad_audio = []
                self._seen = 0

            def accept_wake_at(self, _samples, sample_rate, *, sample_offset, generation):
                self._seen += 1
                if self._seen != 3:
                    return None
                return WakeDetection(
                    phrase="索拉",
                    generation=generation,
                    stream_id=1,
                    stream_start_sample=0,
                    anchor_sample=sample_offset,
                    sample_rate=sample_rate,
                    last_token_timestamp=0.008,
                    token_count=2,
                    timestamp_count=2,
                    continuous=True,
                )

            def accept_vad(self, samples):
                self.vad_audio.append(tuple(samples))
                return False

            def accept_asr(self, _samples, _sample_rate):
                return AsrResult("", False)

        capture = FakeCapture(available=True)
        engine = Engine()
        with patch.dict(os.environ, {
            "ROBOTSOUL_VOICE_WAKE_CROP": "1",
            "ROBOTSOUL_VOICE_WAKE_GUARD_MS": "0",
            "ROBOTSOUL_VOICE_COMMAND_PREROLL_MS": "4",
        }):
            service = VoiceService(
                capture=capture,
                engine=engine,
                run_text=lambda text: text,
                sample_rate=1000,
                idle_probe_seconds=100,
            )
        try:
            self.assertEqual(service.start(), CaptureState.PASSIVE)
            capture.callback((0, 1, 2, 3), 1000)
            capture.callback((4, 5, 6, 7), 1000)
            capture.callback((8, 9, 10, 11), 1000)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and len(engine.vad_audio) < 2:
                time.sleep(0.01)
            self.assertEqual(engine.vad_audio, [(4, 5, 6, 7), (8, 9, 10, 11)])
            self.assertTrue(any("A-cropped" in line for line in current().recent(20)))
        finally:
            service.stop()

    def test_wake_crop_falls_back_to_full_preroll_without_timestamp_metadata(self):
        service = VoiceService(
            capture=FakeCapture(available=False),
            engine=FakeEngine(),
            run_text=lambda text: text,
            sample_rate=1000,
            idle_probe_seconds=100,
        )
        service._wake_crop_enabled = True
        frames = (
            service._make_frame(1, (0, 1, 2), 1000),
            service._make_frame(1, (3, 4, 5), 1000),
        )
        try:
            replay, crop_start, fallback = service._select_wake_preroll(
                frames, "索拉", frames[-1]
            )
            self.assertEqual(replay, list(frames))
            self.assertIsNone(crop_start)
            self.assertEqual(fallback, "timestamp_metadata_unavailable")
        finally:
            service.stop()

    def test_wake_crop_refreshes_kws_stream_with_a_contiguous_replay_window(self):
        class Engine(FakeEngine):
            def __init__(self):
                super().__init__()
                self.wake_resets = 0
                self.wake_inputs = []

            def reset_wake(self):
                self.wake_resets += 1

            def accept_wake_at(self, samples, sample_rate, *, sample_offset, generation):
                self.wake_inputs.append((sample_offset, len(samples), sample_rate, generation))
                return None

        engine = Engine()
        service = VoiceService(
            capture=FakeCapture(available=False),
            engine=engine,
            run_text=lambda text: text,
            sample_rate=1000,
            pre_roll_frames=20,
            idle_probe_seconds=100,
        )
        service._wake_crop_enabled = True
        frames = tuple(
            service._make_frame(1, (index,) * 100, 1000)
            for index in range(14)
        )
        service._pre_roll.extend(frames)
        service._wake_stream_origin_sample = 0
        try:
            self.assertIsNone(service._accept_wake_frame(frames[-1]))
            self.assertEqual(engine.wake_resets, 1)
            self.assertEqual(service._wake_stream_origin_sample, 600)
            self.assertEqual(engine.wake_inputs[0], (600, 100, 1000, 1))
            self.assertEqual(engine.wake_inputs[-1], (1300, 100, 1000, 1))
            self.assertEqual(sum(item[1] for item in engine.wake_inputs), 800)
        finally:
            service.stop()

    def test_audio_gap_disables_crop_until_a_contiguous_recovery_window(self):
        class Engine(FakeEngine):
            def __init__(self):
                super().__init__()
                self.wake_resets = 0

            def reset_wake(self):
                self.wake_resets += 1

        service = VoiceService(
            capture=FakeCapture(available=False),
            engine=Engine(),
            run_text=lambda text: text,
            sample_rate=1000,
            idle_probe_seconds=100,
        )
        service._wake_crop_enabled = True
        frames = tuple(service._make_frame(1, (index,) * 100, 1000) for index in range(4))
        try:
            service._prepare_audio_frame(frames[0])
            after_gap = service._prepare_audio_frame(frames[2])
            following = service._prepare_audio_frame(frames[3])
            detection = WakeDetection(
                phrase="索拉",
                generation=1,
                stream_id=1,
                stream_start_sample=200,
                anchor_sample=350,
                sample_rate=1000,
                last_token_timestamp=0.15,
                token_count=1,
                timestamp_count=1,
                continuous=True,
            )
            replay, crop_start, fallback = service._select_wake_preroll(
                (after_gap, following), detection, following
            )
            self.assertEqual(service.engine.wake_resets, 1)
            self.assertEqual(replay, [after_gap, following])
            self.assertIsNone(crop_start)
            self.assertEqual(fallback, "alignment_recovery_window")
        finally:
            service.stop()

    def test_partial_recognition_is_recorded_before_endpoint(self):
        capture = FakeCapture(available=True)
        engine = FakeEngine()
        engine.wake_text = "索拉"
        engine.asr_results = [
            AsrResult("向", False),
            AsrResult("向前走", False),
            AsrResult("向前走", False),
        ]
        submitted = []
        service = VoiceService(
            capture=capture,
            engine=engine,
            run_text=lambda text: submitted.append(text) or text,
            idle_probe_seconds=100,
        )
        try:
            self.assertEqual(service.start(), CaptureState.PASSIVE)
            capture.callback((0.2, 0.1), 16000)
            capture.callback((0.2, 0.1), 16000)
            capture.callback((0.2, 0.1), 16000)
            deadline = time.monotonic() + 2
            lines = []
            while time.monotonic() < deadline:
                lines = current().recent(20)
                if any("识别中：向前走（本地麦克风）" in line for line in lines):
                    break
                time.sleep(0.01)
            partials = [line for line in lines if "识别中：" in line]
            self.assertEqual(len(partials), 2)
            self.assertTrue(any("识别中：向（本地麦克风）" in line for line in partials))
            self.assertTrue(any("识别中：向前走（本地麦克风）" in line for line in partials))
            self.assertFalse(any("] 识别：" in line for line in lines))
            self.assertEqual(submitted, [])
        finally:
            service.stop()

    def test_empty_endpoint_keeps_listening_for_the_command(self):
        capture = FakeCapture(available=True)
        engine = FakeEngine()
        engine.wake_text = "索拉"
        engine.wake_once = True
        engine.asr_results = [
            AsrResult("", True),
            AsrResult("", True),
            AsrResult("请站起来", True),
        ]
        submitted = []
        service = VoiceService(
            capture=capture,
            engine=engine,
            run_text=lambda text: submitted.append(text) or text,
            idle_probe_seconds=100,
        )
        try:
            self.assertEqual(service.start(), CaptureState.PASSIVE)
            capture.callback((0.2, 0.1), 16000)
            capture.callback((0.2, 0.1), 16000)
            capture.callback((0.2, 0.1), 16000)
            deadline = time.monotonic() + 2
            lines = []
            while time.monotonic() < deadline:
                lines = current().recent(30)
                if submitted == ["请站起来"]:
                    break
                time.sleep(0.01)
            self.assertTrue(any("识别：请站起来（本地麦克风）" in line for line in lines))
            self.assertFalse(any("没有识别到指令" in line for line in lines))
            self.assertEqual(submitted, ["请站起来"])
        finally:
            service.stop()

    def test_wake_word_only_transcript_is_not_run_as_command(self):
        capture = FakeCapture(available=True)
        engine = FakeEngine()
        engine.wake_text = "索拉"
        engine.wake_once = True
        engine.asr_results = [AsrResult("索拉", True)]
        calls = []
        service = VoiceService(
            capture=capture,
            engine=engine,
            run_text=lambda text: calls.append(text) or text,
            idle_probe_seconds=100,
        )
        try:
            self.assertEqual(service.start(), CaptureState.PASSIVE)
            capture.callback((0.2, 0.1), 16000)
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                if any("忽略仅唤醒词" in line for line in current().recent(30)):
                    break
                time.sleep(0.01)
            self.assertEqual(calls, [])
        finally:
            service.stop()

    def test_runtime_result_is_recorded(self):
        capture = FakeCapture(available=True)
        engine = FakeEngine()
        engine.wake_text = "索拉"
        engine.wake_once = True

        class Result:
            def __init__(self):
                self.task = type("Task", (), {"task_id": "task-1", "status": "failed", "error": "没有对应技能"})()
                self.evaluation = None

        service = VoiceService(
            capture=capture,
            engine=engine,
            run_text=lambda text: Result(),
            idle_probe_seconds=100,
        )
        try:
            self.assertEqual(service.start(), CaptureState.PASSIVE)
            capture.callback((0.2, 0.1), 16000)
            deadline = time.monotonic() + 2
            lines = []
            while time.monotonic() < deadline:
                lines = current().recent(30)
                if (
                    any("运行时失败 id=task-1" in line for line in lines)
                    and any("回复结束，等待后续指令" in line for line in lines)
                ):
                    break
                time.sleep(0.01)
            self.assertTrue(any("提交运行时：向前" in line for line in lines))
            self.assertTrue(any("运行时失败 id=task-1 状态=failed 原因=没有对应技能" in line for line in lines))
            self.assertTrue(any("回复结束，等待后续指令" in line for line in lines))
        finally:
            service.stop()

    def test_unavailable_device_probe_uses_bounded_backoff(self):
        capture = FakeCapture(available=False)
        service = VoiceService(capture=capture, engine=FakeEngine(), run_text=lambda text: text)
        try:
            self.assertEqual(service.start(), CaptureState.SLEEP)
            probes_after_start = capture.probes
            self.assertEqual(service.refresh_device(), CaptureState.SLEEP)
            self.assertEqual(capture.probes, probes_after_start)
        finally:
            service.stop()

    def test_spoken_reply_stays_chinese_for_english_runtime_messages(self):
        class Task:
            error = "No supported skill matched the request"

        class Result:
            task = Task()
            evaluation = None

        capture = FakeCapture(available=False)
        engine = FakeEngine()
        service = VoiceService(capture=capture, engine=engine, run_text=lambda text: Result(),
                               idle_probe_seconds=100)
        try:
            service.start()
            service.begin_call()
            generation = service.call_connected()
            service.set_call_audio_sink(lambda samples, rate: None)
            service.accept_call_audio(generation, (0.1, 0.2), 16000)
            self.assertTrue(engine.tts_called.wait(2))
            self.assertEqual(engine.synthesized[-1], "抱歉，这个操作没有成功。")
        finally:
            service.stop()

    def test_replaced_playback_does_not_clear_the_next_sentence(self):
        from concurrent.futures import Future

        from robotsoul.voice.audio import InterruptibleOutput

        class Backend:
            def __init__(self):
                self.started = threading.Event()
                self.count = 0

            def play(self, _samples, _rate, cancel=None):
                self.count += 1
                if self.count == 1:
                    self.started.set()
                    while cancel is not None and not cancel.is_set():
                        time.sleep(0.005)

            def stop(self):
                return

        class Task:
            task_id = "task-1"
            error = None

            class status:
                value = "succeeded"

        class Result:
            def __init__(self, text):
                self.task = Task()
                self.evaluation = type("Evaluation", (), {"success": True, "conclusion": text})()

        capture = FakeCapture(available=False)
        engine = FakeEngine()
        backend = Backend()
        clears = []
        service = VoiceService(
            capture=capture,
            engine=engine,
            run_text=lambda text: text,
            speaker=InterruptibleOutput(backend),
            idle_probe_seconds=100,
        )
        service._clear_audio = lambda **_kwargs: clears.append("clear")
        try:
            first = Future()
            first.set_result(Result("第一句还没说完。"))
            second = Future()
            second.set_result(Result("第二句开始说。"))
            generation = service.arbiter.generation
            first_thread = threading.Thread(
                target=service._handle_runtime_result, args=(first, generation)
            )
            first_thread.start()
            self.assertTrue(backend.started.wait(2))
            resets_before_second = engine.resets
            second_thread = threading.Thread(
                target=service._handle_runtime_result, args=(second, generation)
            )
            second_thread.start()
            first_thread.join(2)
            second_thread.join(2)
            self.assertFalse(first_thread.is_alive())
            self.assertFalse(second_thread.is_alive())
            self.assertEqual(clears, ["clear"])
            self.assertEqual(engine.resets, resets_before_second + 1)
        finally:
            service.stop()

    def test_new_transcript_stops_playback_before_the_runtime_submit(self):
        from robotsoul.voice.engine import AsrResult

        order = []

        class Speaker:
            def stop(self):
                order.append("stop")

            def play(self, _samples, _rate):
                order.append("play")
                return False

        class Result:
            task = None
            evaluation = None

        capture = FakeCapture(available=False)
        service = VoiceService(
            capture=capture,
            engine=FakeEngine(),
            run_text=lambda text: order.append("run") or Result(),
            speaker=Speaker(),
            idle_probe_seconds=100,
        )
        try:
            service._handle_asr_result(AsrResult("索拉", True))
            self.assertEqual(order, [])
            service._handle_asr_result(AsrResult("向前走", True))
            self.assertEqual(order[0], "stop")
            deadline = time.monotonic() + 2
            while "run" not in order and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertLess(order.index("stop"), order.index("run"))
        finally:
            service.stop()

    def test_network_transcription_does_not_block_the_audio_thread(self):
        started = threading.Event()
        release = threading.Event()

        class Engine(FakeEngine):
            def __init__(self):
                super().__init__()
                self.vad_calls = 0

            def accept_asr(self, _samples, _sample_rate):
                self.asr_called.set()
                return AsrResult("", False)

            def accept_vad(self, _samples):
                self.vad_calls += 1
                return self.vad_calls == 1

            def transcribe_segments(self, _segments):
                started.set()
                release.wait(2)
                return AsrResult("向前走", True)

        capture = FakeCapture(available=True)
        engine = Engine()
        engine.wake_text = "索拉"
        engine.wake_once = True
        service = VoiceService(
            capture=capture,
            engine=engine,
            run_text=lambda text: text,
            idle_probe_seconds=100,
        )
        try:
            self.assertEqual(service.start(), CaptureState.PASSIVE)
            capture.callback((0.2, 0.1), 16000)
            capture.callback((0.2, 0.1), 16000)
            self.assertTrue(started.wait(2))
            capture.callback((0.2, 0.1), 16000)
            deadline = time.monotonic() + 1
            while engine.vad_calls < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertGreaterEqual(engine.vad_calls, 2)
            release.set()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                if any("识别：向前走（本地麦克风）" in line for line in current().recent(20)):
                    break
                time.sleep(0.01)
            self.assertTrue(any("识别：向前走（本地麦克风）" in line for line in current().recent(20)))
            self.assertFalse(any("识别中：" in line for line in current().recent(20)))
        finally:
            release.set()
            service.stop()

    def test_split_vad_segments_are_merged_into_one_transcript(self):
        started = threading.Event()
        release = threading.Event()
        seen = []
        heard = []

        class Engine(FakeEngine):
            def __init__(self):
                super().__init__()
                self._calls = 0
                self._endpoint = 0

            def accept_asr(self, _samples, _sample_rate):
                return AsrResult("", False)

            def accept_vad(self, _samples):
                # Wake replay is still the same utterance; later frames end segments.
                self._calls += 1
                if self._calls == 1:
                    return False
                self._endpoint += 1
                return True

            def drain_speech_segments(self):
                if self._endpoint == 1:
                    return [type("Seg", (), {"samples": (0.1,)})()]
                return [type("Seg", (), {"samples": (0.2, 0.3)})()]

            def transcribe_segments(self, segments):
                samples = []
                for segment in segments:
                    samples.extend(segment.samples)
                heard.append(tuple(samples))
                if samples == [0.1]:
                    started.set()
                    release.wait(2)
                    return AsrResult("手拉起来然后", True)
                return AsrResult("手拉起来然后向左转弯", True)

        def run_text(text):
            seen.append(text)
            return text

        capture = FakeCapture(available=True)
        engine = Engine()
        engine.wake_text = "索拉"
        engine.wake_once = True
        service = VoiceService(capture=capture, engine=engine, run_text=run_text, idle_probe_seconds=100)
        try:
            service.start()
            capture.callback((0.2,), 16000)
            capture.callback((0.2,), 16000)
            self.assertTrue(started.wait(2))
            capture.callback((0.2,), 16000)
            release.set()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                if any("识别：手拉起来然后向左转弯（本地麦克风）" in line for line in current().recent(30)):
                    break
                time.sleep(0.01)
            self.assertTrue(
                any("识别：手拉起来然后向左转弯（本地麦克风）" in line for line in current().recent(30))
            )
            self.assertEqual(heard, [(0.1,), (0.1, 0.2, 0.3)])
            self.assertEqual(seen, ["手拉起来然后向左转弯"])
        finally:
            release.set()
            service.stop()


    # --- over-segmentation ("one sentence became two ASR results") -----------

    def test_split_transcript_is_held_and_merged_before_dispatch(self):
        from robotsoul.voice.engine import AsrResult

        seen = []
        service = VoiceService(
            capture=FakeCapture(available=False),
            engine=FakeEngine(),
            run_text=lambda text: seen.append(text) or text,
            idle_probe_seconds=100,
        )
        try:
            service._handle_asr_result(AsrResult("手拉起来然后", True))
            self.assertEqual(seen, [])
            service._handle_asr_result(AsrResult("向左转弯", True))
            deadline = time.monotonic() + 2
            while not seen and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(seen, ["手拉起来然后向左转弯"])
            self.assertTrue(
                any("合并被拆开的语音片段" in line for line in current().recent(30))
            )
        finally:
            service.stop()

    def test_continuation_after_dispatch_supersedes_previous_runtime(self):
        from robotsoul.voice.engine import AsrResult

        seen = []
        service = VoiceService(
            capture=FakeCapture(available=False),
            engine=FakeEngine(),
            run_text=lambda text: seen.append(text) or text,
            idle_probe_seconds=100,
        )
        try:
            service._handle_asr_result(AsrResult("把客厅的灯", True))
            deadline = time.monotonic() + 2
            while not seen and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(seen, ["把客厅的灯"])
            epoch_before = service.runtime_executor.epoch
            service._handle_asr_result(AsrResult("打开", True))
            deadline = time.monotonic() + 2
            while len(seen) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(seen, ["把客厅的灯", "把客厅的灯，打开"])
            self.assertGreater(service.runtime_executor.epoch, epoch_before)
        finally:
            service.stop()

    def test_closed_command_is_not_merged_with_the_next_transcript(self):
        from robotsoul.voice.engine import AsrResult

        seen = []

        def matcher(text):
            return type("Intent", (), {"skill": "go_forward"})() if text.strip() == "向前走" else None

        service = VoiceService(
            capture=FakeCapture(available=False),
            engine=FakeEngine(),
            run_text=lambda text: seen.append(text) or text,
            command_matcher=matcher,
            idle_probe_seconds=100,
        )
        try:
            service._handle_asr_result(AsrResult("向前走", True))
            deadline = time.monotonic() + 2
            while not seen and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(seen, ["向前走"])
            service._handle_asr_result(AsrResult("向左转", True))
            deadline = time.monotonic() + 2
            while len(seen) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(seen, ["向前走", "向左转"])
        finally:
            service.stop()

    def test_homophone_wake_only_transcript_is_ignored(self):
        from robotsoul.voice.engine import AsrResult

        seen = []
        service = VoiceService(
            capture=FakeCapture(available=False),
            engine=FakeEngine(),
            run_text=lambda text: seen.append(text) or text,
            idle_probe_seconds=100,
        )
        service.engine.wake_phrases = ("索拉", "小月")
        try:
            pronunciations = {
                "索拉": ["suo", "la"],
                "小月": ["xiao", "yue"],
                "晓悦": ["xiao", "yue"],
            }
            with patch("robotsoul.voice.transcript._toneless_pinyin", side_effect=pronunciations.get):
                service._handle_asr_result(AsrResult("晓悦", True))
                self.assertEqual(seen, [])
                self.assertTrue(any("忽略仅唤醒词" in line for line in current().recent(20)))
        finally:
            service.stop()

    def test_cleaned_closed_match_keeps_original_asr_text_for_runtime(self):
        from robotsoul.models import CapabilitySpec
        from robotsoul.voice.commands import match_closed_command
        from robotsoul.voice.engine import AsrResult

        submitted = []
        completed = threading.Event()

        def run_text(text, intent=None):
            submitted.append((text, intent.skill if intent is not None else None))
            completed.set()
            return text

        pronunciation = {
            "索拉": ["suo", "la"],
            "佐拉": ["zuo", "la"],
        }
        matcher = lambda text: match_closed_command(
            text,
            {"sport.stand_up": CapabilitySpec("sport.stand_up", {})},
            wake_phrase="索拉",
        )
        service = VoiceService(
            capture=FakeCapture(available=False),
            engine=FakeEngine(),
            run_text=run_text,
            command_matcher=matcher,
            idle_probe_seconds=100,
        )
        try:
            with patch("robotsoul.voice.transcript._toneless_pinyin", side_effect=pronunciation.get):
                service._handle_asr_result(AsrResult("佐拉站起来。", True))
            self.assertTrue(completed.wait(2))
            self.assertEqual(submitted, [("佐拉站起来。", "sport.stand_up")])
            self.assertTrue(any("识别：佐拉站起来。" in line for line in current().recent(20)))
        finally:
            service.stop()

    def test_reply_pipeline_streams_reply_units_to_speaker(self):
        from concurrent.futures import Future

        class Speaker:
            supports_streaming = True

            def __init__(self):
                self.started = []
                self.writes = []
                self.finished = 0

            def start(self, sample_rate):
                self.started.append(sample_rate)

            def write(self, samples):
                self.writes.append(tuple(samples))

            def finish(self, timeout=5.0):
                self.finished += 1

            def stop(self):
                return

        class Task:
            task_id = "task-1"
            error = None

            class status:
                value = "succeeded"

        class Result:
            task = Task()
            evaluation = type("Evaluation", (), {"success": True, "conclusion": "好的，我正在打开手电筒。"})()

        engine = FakeEngine()
        speaker = Speaker()
        service = VoiceService(
            capture=FakeCapture(available=False),
            engine=engine,
            run_text=lambda text: text,
            speaker=speaker,
            idle_probe_seconds=100,
        )
        try:
            future = Future()
            future.set_result(Result())
            service._handle_runtime_result(future, service.arbiter.generation)
            self.assertEqual(speaker.started, [16000])
            self.assertEqual(len(speaker.writes), 2)
            self.assertEqual(speaker.finished, 1)
            self.assertIsNotNone(service.last_reply_timing)
        finally:
            service.stop()

    def test_a_completed_sentence_is_spoken_before_the_runtime_result(self):
        from concurrent.futures import Future

        started = threading.Event()

        class Task:
            task_id = "task-2"
            error = None

            class status:
                value = "succeeded"

        class Result:
            task = Task()
            reply = "今天天气不错。我们去公园吧。"
            evaluation = None

        engine = FakeEngine()
        original = engine.synthesize

        def synthesize(text):
            audio = original(text)
            if text.startswith("今天"):
                started.set()
            return audio

        engine.synthesize = synthesize
        speaker = type(self).StreamingProbe()
        service = VoiceService(
            capture=FakeCapture(available=False),
            engine=engine,
            run_text=lambda text: text,
            speaker=speaker,
            idle_probe_seconds=100,
        )
        try:
            service._speech_open = True
            service._speech_epoch = service.runtime_executor.epoch
            service.accept_streamed_sentence("今天天气不错。")
            self.assertTrue(started.wait(2))
            self.assertTrue(engine.synthesized)
            future = Future()
            future.set_result(Result())
            service._handle_runtime_result(future, service.arbiter.generation, service.runtime_executor.epoch)
            spoken = "".join(engine.synthesized)
            self.assertIn("今天", spoken)
            self.assertIn("公园", spoken)
            self.assertEqual(spoken.count("今天"), 1)
            self.assertEqual(speaker.finished, 1)
        finally:
            service.stop()

    class StreamingProbe:
        supports_streaming = True

        def __init__(self):
            self.started = []
            self.writes = []
            self.finished = 0

        def start(self, sample_rate):
            self.started.append(sample_rate)

        def write(self, samples):
            self.writes.append(tuple(samples))

        def finish(self, timeout=5.0):
            self.finished += 1

        def stop(self):
            return


if __name__ == "__main__":
    unittest.main()
