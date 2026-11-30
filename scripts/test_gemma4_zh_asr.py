#!/usr/bin/env python3
"""用本地 Gemma 4 E2B（QAT Q4 + mmproj）测中文语音识别效果。

依赖:
  - llama-mtmd-cli（llama.cpp multimodal CLI）
  - gemma-4-E2B_q4_0-it.gguf
  - gemma-4-E2B-it-mmproj.gguf（含 audio encoder）

脚本会:
  1) 用本地 TTS（或 espeak/ffmpeg）生成几条中文测试 wav（16k mono）
  2) 调 Gemma ASR prompt 转写
  3) 用字级近似准确率做简单打分
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import wave
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

DEFAULT_MODEL = Path.home() / "models/gemma-4-E2B-it-qat-q4_0/gemma-4-E2B_q4_0-it.gguf"
DEFAULT_MMPROJ = Path.home() / "models/gemma-4-E2B-it-qat-q4_0/gemma-4-E2B-it-mmproj.gguf"
DEFAULT_MTMD = Path.home() / "WZJCode/third_party/llama.cpp/build/bin/llama-mtmd-cli"

ASR_PROMPT = (
    "Transcribe the following speech segment in Chinese into Chinese text. "
    "Follow these specific instructions for formatting the answer:\n"
    "* Only output the transcription, with no newlines.\n"
    "* When transcribing numbers, write the digits, i.e. write 1.7 and not one point seven, "
    "and write 3 instead of three."
)

# 覆盖：短句、指令、数字、口语、机器人场景
UTTERANCES = [
    ("basic_01", "打开客厅的灯"),
    ("basic_02", "现在几点了"),
    ("cmd_01", "跟我去厨房看看"),
    ("cmd_02", "停止当前动作"),
    ("num_01", "把音量调到30"),
    ("oral_01", "帮我把这个东西拿过来"),
    ("oral_02", "小拉你在吗"),
    ("mix_01", "导航去公司大概要多久"),
]


@dataclass
class AsrCase:
    id: str
    reference: str
    audio: Path
    hypothesis: str
    char_acc: float
    elapsed_sec: float
    raw: str


def _normalize_zh(text: str) -> str:
    text = text.strip().lower()
    text = re.sub(r"\s+", "", text)
    text = re.sub(r"[，。！？、；：,.!?;:\"'“”‘’（）()【】\[\]《》<>…·—\-_/\\]", "", text)
    return text


def char_accuracy(ref: str, hyp: str) -> float:
    a = _normalize_zh(ref)
    b = _normalize_zh(hyp)
    if not a:
        return 1.0 if not b else 0.0
    return SequenceMatcher(None, a, b).ratio()


def synthesize_wav_piper(text: str, out_wav: Path, tts_url: str, voice: str) -> None:
    """优先走项目本地 TTS OpenAI-compatible 接口。"""
    payload = json.dumps(
        {
            "model": voice,
            "input": text,
            "voice": voice,
            "response_format": "wav",
        },
        ensure_ascii=False,
    ).encode("utf-8")
    proc = subprocess.run(
        [
            "curl",
            "-sS",
            "-X",
            "POST",
            f"{tts_url.rstrip('/')}/audio/speech",
            "-H",
            "Content-Type: application/json",
            "--data-binary",
            "@-",
            "-o",
            str(out_wav),
        ],
        input=payload,
        check=False,
    )
    if proc.returncode != 0 or not out_wav.is_file() or out_wav.stat().st_size < 44:
        raise RuntimeError(f"TTS failed for: {text}")


def synthesize_wav_espeak(text: str, out_wav: Path) -> None:
    """无 espeak-ng + ffmpeg 生成 16k mono wav（质量一般，仅冒烟）。"""
    raw = out_wav.with_suffix(".wav.tmp")
    subprocess.run(
        ["espeak-ng", "-v", "zh", "-w", str(raw), text],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(raw),
            "-ac",
            "1",
            "-ar",
            "16000",
            "-sample_fmt",
            "s16",
            str(out_wav),
        ],
        check=True,
        capture_output=True,
    )
    raw.unlink(missing_ok=True)


def ensure_16k_mono(path: Path) -> Path:
    with wave.open(str(path), "rb") as wf:
        ch, rate = wf.getnchannels(), wf.getframerate()
    if ch == 1 and rate == 16000:
        return path
    out = path.with_name(path.stem + "_16k.wav")
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(path),
            "-ac",
            "1",
            "-ar",
            "16000",
            "-sample_fmt",
            "s16",
            str(out),
        ],
        check=True,
        capture_output=True,
    )
    return out


def run_gemma_asr(
    mtmd: Path,
    model: Path,
    mmproj: Path,
    audio: Path,
    *,
    ngl: int,
    ctx: int,
    threads: int,
    n_predict: int,
) -> tuple[str, str, float]:
    cmd = [
        str(mtmd),
        "-m",
        str(model),
        "--mmproj",
        str(mmproj),
        "--audio",
        str(audio),
        "-p",
        ASR_PROMPT,
        "-n",
        str(n_predict),
        "-c",
        str(ctx),
        "-ngl",
        str(ngl),
        "-t",
        str(threads),
        "--temp",
        "1.0",
        "--top-k",
        "64",
        "--top-p",
        "0.95",
        "--jinja",
        "--no-display-prompt",
        "--log-disable",
    ]
    t0 = time.perf_counter()
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    elapsed = time.perf_counter() - t0
    raw = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    if proc.returncode != 0:
        raise RuntimeError(f"llama-mtmd-cli failed ({proc.returncode}):\n{raw[-2500:]}")
    hyp = (proc.stdout or "").strip()
    # 去掉可能的 thinking / 标签噪声
    hyp = re.split(r"<end_of_turn>|<\|", hyp, maxsplit=1)[0].strip()
    hyp = hyp.splitlines()[0].strip() if hyp else ""
    return hyp, raw, elapsed


def main() -> int:
    ap = argparse.ArgumentParser(description="Gemma 4 E2B 中文 ASR 冒烟测试")
    ap.add_argument("--model", type=Path, default=DEFAULT_MODEL)
    ap.add_argument("--mmproj", type=Path, default=DEFAULT_MMPROJ)
    ap.add_argument("--mtmd", type=Path, default=DEFAULT_MTMD)
    ap.add_argument("--audio-dir", type=Path, default=Path("logs/gemma4_zh_asr_audio"))
    ap.add_argument("--out", type=Path, default=Path("logs/gemma4_zh_asr_result.json"))
    ap.add_argument("--tts-url", default="http://127.0.0.1:9100/v1")
    ap.add_argument("--tts-voice", default="xiao_ya")
    ap.add_argument("--synth", choices=["auto", "tts", "espeak", "skip"], default="auto")
    ap.add_argument("--ngl", type=int, default=99)
    ap.add_argument("--ctx", type=int, default=2048)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--n-predict", type=int, default=96)
    ap.add_argument("--only", nargs="*")
    args = ap.parse_args()

    for p, name in [
        (args.model, "model"),
        (args.mmproj, "mmproj"),
        (args.mtmd, "llama-mtmd-cli"),
    ]:
        if not p.is_file():
            print(f"缺少 {name}: {p}", file=sys.stderr)
            return 2

    args.audio_dir.mkdir(parents=True, exist_ok=True)
    cases = UTTERANCES
    if args.only:
        wanted = set(args.only)
        cases = [c for c in UTTERANCES if c[0] in wanted]

    # 准备音频
    prepared: list[tuple[str, str, Path]] = []
    for cid, text in cases:
        wav = args.audio_dir / f"{cid}.wav"
        if args.synth != "skip" or not wav.is_file():
            mode = args.synth
            if mode == "auto":
                # 探测本地 TTS
                probe = subprocess.run(
                    ["curl", "-sS", "-m", "2", f"{args.tts_url.rstrip('/')}/models"],
                    capture_output=True,
                    text=True,
                )
                mode = "tts" if probe.returncode == 0 and probe.stdout.strip() else "espeak"
            if mode == "tts":
                print(f"synth[tts] {cid}: {text}")
                synthesize_wav_piper(text, wav, args.tts_url, args.tts_voice)
            elif mode == "espeak":
                print(f"synth[espeak] {cid}: {text}")
                synthesize_wav_espeak(text, wav)
            else:
                if not wav.is_file():
                    print(f"缺少音频且 synth=skip: {wav}", file=sys.stderr)
                    return 2
        wav = ensure_16k_mono(wav)
        prepared.append((cid, text, wav))

    results: list[AsrCase] = []
    print(f"\nmodel={args.model}")
    print(f"mmproj={args.mmproj}")
    print(f"mtmd={args.mtmd}\n")

    for i, (cid, ref, wav) in enumerate(prepared, 1):
        print(f"[{i}/{len(prepared)}] {cid}")
        print(f"  REF: {ref}")
        print(f"  WAV: {wav}")
        try:
            hyp, raw, elapsed = run_gemma_asr(
                args.mtmd,
                args.model,
                args.mmproj,
                wav,
                ngl=args.ngl,
                ctx=args.ctx,
                threads=args.threads,
                n_predict=args.n_predict,
            )
            acc = char_accuracy(ref, hyp)
            note = "ok"
        except Exception as exc:  # noqa: BLE001
            hyp, raw, elapsed, acc, note = "", str(exc), 0.0, 0.0, f"fail: {exc}"
        print(f"  HYP: {hyp}")
        print(f"  -> char_acc={acc:.1%} | {elapsed:.2f}s | {note}\n")
        results.append(
            AsrCase(
                id=cid,
                reference=ref,
                audio=wav,
                hypothesis=hyp,
                char_acc=round(acc, 4),
                elapsed_sec=round(elapsed, 3),
                raw=raw[-4000:],
            )
        )

    avg = sum(r.char_acc for r in results) / max(len(results), 1)
    summary = {
        "model": str(args.model),
        "mmproj": str(args.mmproj),
        "avg_char_acc": round(avg, 4),
        "cases": [
            {
                "id": r.id,
                "reference": r.reference,
                "audio": str(r.audio),
                "hypothesis": r.hypothesis,
                "char_acc": r.char_acc,
                "elapsed_sec": r.elapsed_sec,
            }
            for r in results
        ],
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("=" * 48)
    print(f"中文 ASR 平均字级近似准确率: {avg:.1%}")
    print(f"结果: {args.out}")
    return 0 if avg >= 0.6 else 1


if __name__ == "__main__":
    raise SystemExit(main())
