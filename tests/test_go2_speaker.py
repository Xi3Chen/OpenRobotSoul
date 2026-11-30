from __future__ import annotations

import asyncio
import json
import threading
import time
import unittest
from unittest.mock import patch

import robotsoul.voice.outputs  # noqa: F401  # initialize robotsoul before the Go2 package
from adapters.unitree_go2.speaker import (
    Go2PcmOutput,
    Go2PcmQueue,
    _attach_pcm_track,
    _interleaved_s16,
    _prepare_playback,
    audio_direction,
    audio_identity,
    body_wav,
    play_body_audio,
    upload_parameters,
    volume_level,
    volume_to_apply,
)
from robotsoul.voice.audio import InterruptibleOutput


class Go2PcmQueueTests(unittest.TestCase):
    def setUp(self):
        self._log = patch("adapters.unitree_go2.speaker.runtime_log")
        self._log.start()

    def tearDown(self):
        self._log.stop()

    def test_short_audio_waits_until_the_firmware_warmup_has_elapsed(self):
        queue = Go2PcmQueue()
        queue.mark_stream_started(time.monotonic() - 8.85)
        started = time.monotonic()
        self.assertTrue(queue.wait_until_warm())
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 0.1)
        self.assertLess(elapsed, 0.4)

    def test_warmup_does_not_delay_audio_after_the_window(self):
        queue = Go2PcmQueue()
        queue.mark_stream_started(time.monotonic() - 9)
        started = time.monotonic()
        self.assertTrue(queue.wait_until_warm())
        self.assertLess(time.monotonic() - started, 0.05)

    def test_warmup_is_skipped_before_the_stream_starts(self):
        queue = Go2PcmQueue()
        started = time.monotonic()
        self.assertTrue(queue.wait_until_warm())
        self.assertLess(time.monotonic() - started, 0.05)

    def test_cancel_ends_the_warmup_wait(self):
        queue = Go2PcmQueue()
        queue.mark_stream_started(time.monotonic())
        cancel = threading.Event()
        threading.Thread(target=lambda: (time.sleep(0.05), cancel.set()), daemon=True).start()
        self.assertFalse(queue.wait_until_warm(cancel))
        self.assertLess(time.monotonic() - queue._stream_started, 1)
    def test_replacement_and_stop_drop_the_previous_utterance(self):
        queue = Go2PcmQueue()
        first = queue.submit((0.1,) * 1000, 16000)
        self.assertTrue(queue.pending(first))
        self.assertTrue(all(chunk[0] == 0.1 for chunk in queue.chunk_samples()))

        second = queue.submit((0.3,) * 1000, 16000)
        self.assertFalse(queue.pending(first))
        self.assertTrue(queue.pending(second))
        self.assertTrue(all(chunk[0] == 0.3 for chunk in queue.chunk_samples()))

        Go2PcmOutput(queue).stop()
        self.assertFalse(queue.pending(second))
        self.assertIsNone(queue.pop())
        self.assertEqual(queue.chunk_samples(), ())

    def test_interruptible_playback_cancels_the_blocked_utterance(self):
        class Backend:
            def __init__(self):
                self.started = threading.Event()

            def play(self, samples, _rate, cancel=None):
                if samples[0] == 0.1:
                    self.started.set()
                    while cancel is not None and not cancel.is_set():
                        time.sleep(0.005)

            def stop(self):
                return

        output = InterruptibleOutput(Backend())
        finished = []
        thread = threading.Thread(target=lambda: finished.append(output.play((0.1, 0.1), 16000)))
        thread.start()
        try:
            self.assertTrue(output._backend.started.wait(2))
            self.assertFalse(output.play((0.3, 0.3), 16000))
            thread.join(2)
            self.assertEqual(finished, [True])
            self.assertFalse(thread.is_alive())
        finally:
            output.stop()
            thread.join(1)

    def test_pcm_track_attaches_to_a_fake_audio_sender(self):
        class Sender:
            def __init__(self):
                self.track = None

            def replaceTrack(self, track):
                self.track = track

        class Transceiver:
            def __init__(self, kind):
                self.kind = kind
                self.sender = Sender()

        class Peer:
            def __init__(self):
                self.transceivers = [Transceiver("video"), Transceiver("audio")]

            def getTransceivers(self):
                return self.transceivers

        peer = Peer()
        track = object()
        _attach_pcm_track(peer, track)
        self.assertIs(peer.transceivers[1].sender.track, track)
        self.assertIsNone(peer.transceivers[0].sender.track)

        with self.assertRaisesRegex(RuntimeError, "no audio transceiver"):
            _attach_pcm_track(type("Empty", (), {"getTransceivers": lambda self: []})(), track)


class SpeakerPlaybackTests(unittest.TestCase):
    def setUp(self):
        self._log = patch("adapters.unitree_go2.speaker.runtime_log")
        self._log.start()

    def tearDown(self):
        self._log.stop()

    def test_frames_duplicate_each_sample_onto_both_channels(self):
        self.assertEqual(_interleaved_s16((1.0, -1.0)), (32767, 32767, -32767, -32767))
        self.assertEqual(_interleaved_s16((2.0,)), (32767, 32767))

    def test_only_a_muted_volume_is_raised(self):
        self.assertEqual(volume_to_apply(None), 6)
        self.assertEqual(volume_to_apply(0), 6)
        self.assertIsNone(volume_to_apply(1))
        self.assertIsNone(volume_to_apply(10))

    def test_volume_level_reads_the_vui_payload(self):
        response = {
            "data": {
                "header": {"status": {"code": 0}},
                "data": json.dumps({"volume": 0}),
            }
        }
        self.assertEqual(volume_level(response), 0)
        response["data"]["header"]["status"]["code"] = 1
        self.assertIsNone(volume_level(response))

    def test_muted_speaker_is_unmuted_and_megaphone_exits(self):
        calls = []

        async def publish(_topic, options):
            calls.append(options)
            payload = {1004: {"volume": 0}, 1002: {"enable": 0}}.get(options["api_id"], {})
            return {
                "data": {
                    "header": {"status": {"code": 0}},
                    "data": json.dumps(payload),
                }
            }

        asyncio.run(_prepare_playback(_connection(publish)))
        self.assertEqual([options["api_id"] for options in calls], [1004, 1003, 1002, 1001, 4002])
        self.assertEqual(calls[1]["parameter"], {"volume": 6})
        self.assertEqual(calls[3]["parameter"], {"enable": 1})

    def test_an_audible_speaker_is_left_unchanged_and_megaphone_exits(self):
        calls = []

        async def publish(_topic, options):
            calls.append(options["api_id"])
            payload = {1004: {"volume": 8}, 1002: {"enable": 1}}.get(options["api_id"], {})
            return {
                "data": {
                    "header": {"status": {"code": 0}},
                    "data": json.dumps(payload),
                }
            }

        asyncio.run(_prepare_playback(_connection(publish)))
        self.assertEqual(calls, [1004, 1002, 4002])

    def test_uploaded_wav_is_played_once_then_deleted(self):
        seen = []

        async def publish(_topic, options):
            seen.append(options)
            payload = {}
            if options["api_id"] == 1001:
                payload = {"audio_list": [{
                    "CUSTOM_NAME": seen[0]["parameter"]["file_name"],
                    "UNIQUE_ID": "clip-1",
                }]}
            return {
                "data": {
                    "header": {"status": {"code": 0}},
                    "data": json.dumps(payload),
                }
            }

        asyncio.run(play_body_audio(publish, (0.2, -0.2), 16000, None, pause=0, hold=0))
        apis = [item["api_id"] for item in seen]
        self.assertEqual(apis[0], 2001)
        self.assertEqual(apis[-3:], [1007, 1002, 1009])
        self.assertEqual(seen[-2]["parameter"], {"unique_id": "clip-1"})
        self.assertEqual(seen[-3]["parameter"], {"play_mode": "no_cycle"})

    def test_a_rejected_upload_does_not_start_playback(self):
        async def publish(_topic, options):
            return {"data": {"header": {"status": {"code": 7}}, "data": "{}"}}

        with self.assertRaisesRegex(RuntimeError, "音频上传失败"):
            asyncio.run(play_body_audio(publish, (0.2,), 16000, None, pause=0, hold=0))

    def test_wav_is_44100_mono_and_upload_blocks_carry_its_md5(self):
        import wave
        from io import BytesIO

        wav = body_wav((0.5, -0.5), 44100)
        with wave.open(BytesIO(wav), "rb") as handle:
            self.assertEqual(handle.getframerate(), 44100)
            self.assertEqual(handle.getnchannels(), 1)
            self.assertEqual(handle.getnframes(), 2)
        blocks = upload_parameters(wav, "ors000001", now_ms=10)
        self.assertEqual(blocks[0]["file_name"], "ors000001")
        self.assertEqual(blocks[0]["current_block_index"], 1)
        self.assertEqual(blocks[-1]["total_block_number"], len(blocks))
        self.assertEqual(
            audio_identity(
                {"data": {"data": json.dumps({"audio_list": [{"CUSTOM_NAME": "ors000001", "UNIQUE_ID": "abc"}]})}},
                "ors000001",
            ),
            "abc",
        )

    def test_audio_direction_names_the_negotiated_track(self):
        class Transceiver:
            kind = "audio"
            direction = "sendrecv"
            currentDirection = "sendonly"

        class Peer:
            def getTransceivers(self):
                return [Transceiver()]

        self.assertEqual(audio_direction(Peer()), "sendrecv/sendonly")
        self.assertEqual(audio_direction(None), "未知")


def _connection(publish):
    class PubSub:
        publish_request_new = staticmethod(publish)

    class DataChannel:
        pub_sub = PubSub()

    class Transceiver:
        kind = "audio"
        direction = "sendrecv"
        currentDirection = "sendrecv"

    class Peer:
        def getTransceivers(self):
            return [Transceiver()]

    class Connection:
        datachannel = DataChannel()
        pc = Peer()

    return Connection()


if __name__ == "__main__":
    unittest.main()
