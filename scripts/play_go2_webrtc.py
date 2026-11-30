#!/usr/bin/env python3
"""Play audio on the Go2 body speaker through the WebRTC audio track only.

The dashboard holds the robot's only WebRTC slot. Stop it and wait about 15
seconds before running this script:

    ./start-dashboard.sh -kill
    # wait 15 seconds
    .venv/bin/python scripts/play_go2_webrtc.py

With no --wav, the script sends silence for --warmup seconds and then a tone.
Pass a wav or mp3 to play that file instead. The track is added after the
peer is connected, the same way as the bundled play_mp3 example.
"""

from __future__ import annotations

import argparse
import array
import asyncio
import math
import os
import sys
import types
import wave
from pathlib import Path


_ROOT = Path(__file__).resolve().parents[1]
_WEBRTC_ROOT = _ROOT / "adapters" / "unitree_go2" / "third_party" / "unitree_webrtc_connect"
_RATE = 48000
_ENV_FILE = Path.home() / ".openrobotsoul-go2.env"


def main() -> None:
    parser = argparse.ArgumentParser(description="用 WebRTC 音频流在 Go2 机身喇叭上播放一段声音")
    parser.add_argument("--wav", type=Path, help="要播放的 wav 或 mp3；省略时播放一段测试音")
    parser.add_argument("--seconds", type=float, default=4.0, help="测试音长度，默认 4 秒")
    parser.add_argument("--warmup", type=float, default=9.0, help="测试音前的静音秒数，默认 9")
    parser.add_argument("--frequency", type=float, default=440.0, help="测试音频率，默认 440 Hz")
    parser.add_argument("--volume", type=int, help="播放前把机身音量设为 0 到 10；省略则不改")
    parser.add_argument("--write-wav", type=Path, help="只把测试音写到这个文件，不连接机器人")
    args = parser.parse_args()
    if args.seconds <= 0 or args.warmup < 0:
        raise SystemExit("时长必须大于 0，预热不能为负")
    if args.volume is not None and not 0 <= args.volume <= 10:
        raise SystemExit("音量必须是 0 到 10")

    source = args.wav
    duration = args.seconds
    if source is None:
        target = args.write_wav or Path("/tmp/go2-webrtc-tone.wav")
        write_tone(target, seconds=args.seconds, warmup=args.warmup, frequency=args.frequency)
        source = target
        duration = args.seconds + args.warmup
        print(f"测试音已写入 {source} ，共 {duration:.1f} 秒")
    elif not source.is_file():
        raise SystemExit(f"找不到音频文件：{source}")
    if args.write_wav is not None and args.wav is None:
        return

    load_env(_ENV_FILE)
    ip = os.environ.get("OPENROBOTSOUL_GO2_WEBRTC_IP", "").strip()
    key = os.environ.get("OPENROBOTSOUL_GO2_AES_KEY", "").strip() or None
    if not ip:
        raise SystemExit("缺少 OPENROBOTSOUL_GO2_WEBRTC_IP")
    asyncio.run(play(ip, key, source, duration, args.volume))


def write_tone(path: Path, *, seconds: float, warmup: float, frequency: float, rate: int = _RATE) -> None:
    """Stereo 48 kHz PCM: silence, then a sine tone on both channels."""
    total = max(1, int(rate * (seconds + warmup)))
    silent = int(rate * warmup)
    pcm = array.array("h")
    for index in range(total):
        sample = 0
        if index >= silent:
            sample = int(16000 * math.sin(2 * math.pi * frequency * (index - silent) / rate))
        pcm.append(sample)
        pcm.append(sample)
    if sys.byteorder != "little":
        pcm.byteswap()
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(pcm.tobytes())


def load_env(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.removeprefix("export").strip()
        os.environ.setdefault(key, value.strip().strip("'\""))


async def play(ip: str, aes_key: str | None, source: Path, duration: float, volume: int | None) -> None:
    _prepare_import()
    from aiortc.contrib.media import MediaPlayer
    from unitree_webrtc_connect.webrtc_driver import UnitreeWebRTCConnection, WebRTCConnectionMethod

    connection = UnitreeWebRTCConnection(WebRTCConnectionMethod.LocalSTA, ip=ip, aes_128_key=aes_key)
    print(f"正在连接 {ip}")
    await connection.connect()
    print("WebRTC 已连接")
    if volume is not None:
        await _set_volume(connection, volume)
    player = MediaPlayer(str(source))
    if player.audio is None:
        raise SystemExit(f"这个文件没有音频轨：{source}")
    connection.pc.addTrack(player.audio)
    print(f"开始通过 WebRTC 音频流播放，大约 {duration:.1f} 秒")
    try:
        await asyncio.sleep(duration + 1.0)
    finally:
        await connection.disconnect()
        print("连接已关闭")


async def _set_volume(connection, volume: int) -> None:
    response = await connection.datachannel.pub_sub.publish_request_new(
        "rt/api/vui/request",
        {"api_id": 1003, "parameter": {"volume": volume}},
    )
    code = _status_code(response)
    if code != 0:
        raise SystemExit(f"设置音量失败 code={code}")
    print(f"机身音量已设为 {volume}/10")


def _status_code(response) -> int | None:
    try:
        return int(response["data"]["header"]["status"]["code"])
    except (KeyError, TypeError, ValueError):
        return None


def _prepare_import() -> None:
    try:
        import sounddevice  # noqa: F401
    except (ImportError, OSError):
        sys.modules["sounddevice"] = types.ModuleType("sounddevice")
    root = str(_WEBRTC_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)


if __name__ == "__main__":
    main()
