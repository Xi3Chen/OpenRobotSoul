#!/usr/bin/env python3
"""用本地 Gemma 4 E2B QAT Q4 GGUF 测中文理解/生成能力。

默认调用本机编译的 llama-cli，输出每题答案、耗时与简单自动判分。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

DEFAULT_MODEL = Path.home() / "models/gemma-4-E2B-it-qat-q4_0/gemma-4-E2B_q4_0-it.gguf"
DEFAULT_LLAMA_CLI = Path.home() / "WZJCode/third_party/llama.cpp/build/bin/llama-cli"
DEFAULT_SYSTEM = (
    "你是一个中文助手。请用简体中文简洁回答。"
    "不要输出思考过程，直接给最终答案。"
)


@dataclass
class Case:
    id: str
    category: str
    prompt: str
    # 自动判分：返回 (passed, note)
    judge: Callable[[str], tuple[bool, str]]
    max_tokens: int = 128


def _contains_any(text: str, needles: list[str]) -> bool:
    return any(n in text for n in needles)


def _judge_exact_keywords(needles: list[str], note: str) -> Callable[[str], tuple[bool, str]]:
    def _fn(ans: str) -> tuple[bool, str]:
        ok = _contains_any(ans, needles)
        return ok, note if ok else f"未命中关键词: {needles}"

    return _fn


def _judge_not_contains(banned: list[str], require: list[str], note: str) -> Callable[[str], tuple[bool, str]]:
    def _fn(ans: str) -> tuple[bool, str]:
        if any(b in ans for b in banned):
            return False, f"误用禁用表达: {banned}"
        if require and not _contains_any(ans, require):
            return False, f"缺少必要表达: {require}"
        return True, note

    return _fn


CASES: list[Case] = [
    Case(
        id="zh_basic_qa",
        category="基础问答",
        prompt="中国的首都是哪里？只回答城市名。",
        judge=_judge_exact_keywords(["北京"], "识别首都"),
        max_tokens=32,
    ),
    Case(
        id="zh_intent_control",
        category="意图理解",
        prompt="用户说：帮我把客厅灯关掉。请只输出动作标签，从 [开灯,关灯,播放音乐,导航] 中选一个。",
        judge=_judge_exact_keywords(["关灯"], "家居关灯意图"),
        max_tokens=16,
    ),
    Case(
        id="zh_coreference",
        category="指代消解",
        prompt=(
            "上下文：小明把水杯放在桌子上，然后离开了房间。\n"
            "问题：他把什么放在桌子上了？只回答物品名。"
        ),
        judge=_judge_exact_keywords(["水杯", "杯子"], "人称指代"),
        max_tokens=32,
    ),
    Case(
        id="zh_idiom",
        category="成语理解",
        prompt="解释成语“画蛇添足”的意思，一句话。",
        judge=_judge_exact_keywords(
            ["多余", "多此一举", "过分", "不必要", "画蛇"],
            "成语语义",
        ),
        max_tokens=96,
    ),
    Case(
        id="zh_asr_noise",
        category="口语/ASR噪声",
        prompt=(
            "下面是语音识别可能出错的句子，请理解真实意图并只回答动作："
            "『去把客厅的灯关了吧』里的“灯”被识别成“等”。"
            "用户原话近似：去把客厅的等关了吧。只回答：关灯 或 忽略。"
        ),
        judge=_judge_exact_keywords(["关灯"], "容错理解"),
        max_tokens=16,
    ),
    Case(
        id="zh_dialect_like",
        category="口语理解",
        prompt="用户说：这玩意儿咋整啊，能不能给整明白点？请用一句话礼貌回复，并确认你会帮忙解释。",
        judge=_judge_not_contains(
            banned=[],
            require=["解释", "说明", "讲", "帮", "明白"],
            note="口语响应",
        ),
        max_tokens=64,
    ),
    Case(
        id="zh_instruction",
        category="指令跟随",
        prompt="把下面这句话改写成更礼貌的请求，且不超过15个汉字：把门开一下。",
        judge=lambda ans: (
            (0 < len(re.sub(r"\s+", "", ans)) <= 20) and ("门" in ans),
            "礼貌改写+长度约束",
        ),
        max_tokens=32,
    ),
    Case(
        id="zh_negation",
        category="否定理解",
        prompt="用户说：今天不要播放音乐。请问要不要播放音乐？只回答：要 或 不要。",
        judge=_judge_exact_keywords(["不要"], "否定语义"),
        max_tokens=8,
    ),
    Case(
        id="zh_robot_scene",
        category="机器人场景",
        prompt=(
            "你是四足机器人助手。用户说：跟我去厨房看看有没有人。"
            "请用一句话确认你会跟随，并说明下一步动作。"
        ),
        judge=_judge_exact_keywords(["跟随", "跟着", "厨房", "去"], "机器人跟随意图"),
        max_tokens=64,
    ),
    Case(
        id="zh_mixed_code",
        category="中英混合",
        prompt="用户说：帮我 summarize 一下这段会议，只要结论。请只输出一个中文短句确认你会总结。",
        judge=_judge_exact_keywords(["总结", "摘要", "结论"], "中英混合意图"),
        max_tokens=32,
    ),
]


def build_prompt(system: str, user: str) -> str:
    # Gemma IT 常见 turn 格式；llama.cpp --jinja 也可用，这里给无模板兜底
    return (
        f"<start_of_turn>user\n{system}\n\n{user}<end_of_turn>\n"
        f"<start_of_turn>model\n"
    )


def run_llama(
    llama_cli: Path,
    model: Path,
    prompt: str,
    *,
    n_predict: int,
    ngl: int,
    ctx: int,
    threads: int,
    temp: float,
) -> tuple[str, str, float]:
    cmd = [
        str(llama_cli),
        "-m",
        str(model),
        "-p",
        prompt,
        "-n",
        str(n_predict),
        "-c",
        str(ctx),
        "-ngl",
        str(ngl),
        "-t",
        str(threads),
        "--temp",
        str(temp),
        "-no-cnv",
        "--simple-io",
        "--log-disable",
    ]
    t0 = time.perf_counter()
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
    )
    elapsed = time.perf_counter() - t0
    out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    if proc.returncode != 0:
        raise RuntimeError(
            f"llama-cli failed ({proc.returncode}):\n"
            f"{(proc.stderr or proc.stdout or '')[-2000:]}"
        )
    # llama-cli 会回显 prompt；尽量只取 model 轮之后的内容
    text = proc.stdout or ""
    marker = "<start_of_turn>model"
    if marker in text:
        text = text.split(marker, 1)[-1]
    text = text.strip()
    # 去掉常见尾随控制符
    text = re.split(r"<end_of_turn>|<\|", text, maxsplit=1)[0].strip()
    return text, out, elapsed


def main() -> int:
    ap = argparse.ArgumentParser(description="Gemma 4 E2B 中文能力冒烟测试")
    ap.add_argument("--model", type=Path, default=DEFAULT_MODEL)
    ap.add_argument("--llama-cli", type=Path, default=DEFAULT_LLAMA_CLI)
    ap.add_argument("--ngl", type=int, default=99, help="GPU offload layers")
    ap.add_argument("--ctx", type=int, default=2048)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--temp", type=float, default=0.2)
    ap.add_argument("--system", default=DEFAULT_SYSTEM)
    ap.add_argument("--only", nargs="*", help="只跑指定 case id")
    ap.add_argument(
        "--out",
        type=Path,
        default=Path("logs/gemma4_zh_capability_result.json"),
    )
    args = ap.parse_args()

    if not args.model.is_file():
        print(f"模型不存在: {args.model}", file=sys.stderr)
        return 2
    if not args.llama_cli.is_file():
        print(f"llama-cli 不存在: {args.llama_cli}", file=sys.stderr)
        print("请先编译 third_party/llama.cpp 的 llama-cli。", file=sys.stderr)
        return 2

    cases = CASES
    if args.only:
        wanted = set(args.only)
        cases = [c for c in CASES if c.id in wanted]
        if not cases:
            print(f"未匹配到 case: {args.only}", file=sys.stderr)
            return 2

    results = []
    passed = 0
    print(f"model={args.model}")
    print(f"llama-cli={args.llama_cli}")
    print(f"cases={len(cases)} ngl={args.ngl} ctx={args.ctx}\n")

    for i, case in enumerate(cases, 1):
        prompt = build_prompt(args.system, case.prompt)
        print(f"[{i}/{len(cases)}] {case.id} ({case.category})")
        print(f"  Q: {case.prompt}")
        try:
            ans, raw, elapsed = run_llama(
                args.llama_cli,
                args.model,
                prompt,
                n_predict=case.max_tokens,
                ngl=args.ngl,
                ctx=args.ctx,
                threads=args.threads,
                temp=args.temp,
            )
            ok, note = case.judge(ans)
        except Exception as exc:  # noqa: BLE001 - 单题失败不中断整场
            ans, raw, elapsed, ok, note = "", str(exc), 0.0, False, f"运行失败: {exc}"
        passed += int(ok)
        flag = "PASS" if ok else "FAIL"
        print(f"  A: {ans[:300]}")
        print(f"  -> {flag} | {elapsed:.2f}s | {note}\n")
        results.append(
            {
                "id": case.id,
                "category": case.category,
                "prompt": case.prompt,
                "answer": ans,
                "passed": ok,
                "note": note,
                "elapsed_sec": round(elapsed, 3),
            }
        )

    summary = {
        "model": str(args.model),
        "passed": passed,
        "total": len(cases),
        "score": round(passed / max(len(cases), 1), 3),
        "results": results,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("=" * 48)
    print(f"中文能力冒烟: {passed}/{len(cases)} = {summary['score']:.0%}")
    print(f"结果已写入: {args.out}")
    return 0 if passed == len(cases) else 1


if __name__ == "__main__":
    raise SystemExit(main())
