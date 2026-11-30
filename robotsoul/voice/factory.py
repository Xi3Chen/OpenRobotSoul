from __future__ import annotations

import inspect
import os
import shutil
from pathlib import Path
from threading import Lock
from typing import Any

from robotsoul.resources import default_root
from robotsoul.runlog import log as runtime_log
from robotsoul.runtime import RobotRuntime
from robotsoul.voice.audio import (
    InterruptibleOutput,
    PulseAudioCapture,
    PulseAudioOutput,
    SoundDeviceCapture,
    SoundDeviceOutput,
    resolve_pulse_sink,
)
from robotsoul.voice.outputs import GO2_OUTPUT, SYSTEM_OUTPUT, get_output, register_output
from robotsoul.robot_config import default_robot_config_path, load_robot_deployment_config, parse_wake_phrases
from robotsoul.voice.config import VoiceConfig, load_voice_config
from robotsoul.voice.commands import match_closed_command
from robotsoul.voice.engine import SherpaVoiceEngine
from robotsoul.voice.local_tts import prepare_local_tts
from robotsoul.voice.speech_api import SpeechClient
from robotsoul.voice.service import VoiceService


PROJECT_ROOT = Path(__file__).resolve().parents[2]
PACKAGED_DATA = Path(__file__).resolve().parents[1] / "data"


def _default_voice_config() -> Path:
    project_config = PROJECT_ROOT / "config" / "voice.json"
    packaged_config = PACKAGED_DATA / "voice.json"
    return project_config if project_config.is_file() else packaged_config


def _device_id(configured: str, environment: str) -> str | int | None:
    override = os.environ.get(environment)
    if override:
        return int(override) if override.isdecimal() else override
    return None if configured == "default" else configured


def resolve_playback_output(configured_output: Any, system: Any) -> Any:
    """Register the host speaker and return the output selected by voice config."""
    register_output(SYSTEM_OUTPUT, system)
    if configured_output != GO2_OUTPUT:
        return system
    speaker = get_output(GO2_OUTPUT)
    if speaker is None:
        raise RuntimeError(
            "unitree-go2 audio output is not registered. "
            "Set OPENROBOTSOUL_GO2_WEBRTC_IP and connect the Go2 adapter before starting voice."
        )
    return speaker


def create_voice_service(
    runtime: RobotRuntime,
    *,
    config_path: str | Path | None = None,
    resource_root: str | Path | None = None,
    wake_callback=None,
    transcript_callback=None,
    run_text=None,
) -> tuple[VoiceService, VoiceConfig]:
    config = load_voice_config(config_path or _default_voice_config())
    robot_config = load_robot_deployment_config(default_robot_config_path())
    wake_phrases = parse_wake_phrases(config.wake_phrase, robot_config.robot_name)
    root = Path(resource_root or os.environ.get("ROBOTSOUL_VOICE_RESOURCE_ROOT") or default_root())
    callback = lambda _samples, _rate: None
    configured_input = _device_id(config.input_device, "ROBOTSOUL_VOICE_INPUT_DEVICE")
    configured_output = _device_id(config.output_device, "ROBOTSOUL_VOICE_OUTPUT_DEVICE")
    if os.name == "posix" and shutil.which("parec") and shutil.which("pacat"):
        capture = PulseAudioCapture(callback, device=None if configured_input is None else str(configured_input))
        pulse_output = None if configured_output in (None, GO2_OUTPUT) else str(configured_output)
        system_backend = PulseAudioOutput(device=pulse_output)
        runtime_log("Voice", "Info", f"音频采集后端已选择 PulseAudio source={capture.device or 'default'}")
    else:
        capture = SoundDeviceCapture(callback, device=configured_input)
        device = None if configured_output == GO2_OUTPUT else configured_output
        system_backend = SoundDeviceOutput(device)
        runtime_log("Voice", "Info", f"音频采集后端已选择 sounddevice input={configured_input or 'default'}")
    speaker = resolve_playback_output(configured_output, InterruptibleOutput(system_backend))
    if configured_output == GO2_OUTPUT:
        selected = GO2_OUTPUT
    elif configured_output == "usb-speaker":
        selected = resolve_pulse_sink("usb-speaker") or "usb-speaker"
    else:
        selected = configured_output or SYSTEM_OUTPUT
    runtime_log("Voice", "Info", f"音频播放出口已选择 {selected}")
    speech, local_tts = prepare_local_tts(
        config.speech,
        resource_root=root,
        script=PROJECT_ROOT / "scripts" / "run_local_tts_server.py",
    )
    aliases: dict[str, str] = {}
    alias_lock = Lock()

    def _delegate(text: str, task_id: str | None, intent: Any, conversation: Any) -> Any:
        if run_text is None:
            return runtime.run_text(text, task_id=task_id, _intent=intent, conversation=conversation)
        try:
            parameters = inspect.signature(run_text).parameters
        except (TypeError, ValueError):
            parameters = {}
        kwargs: dict[str, Any] = {}
        if "task_id" in parameters:
            kwargs["task_id"] = task_id
        if intent is not None and "intent" in parameters:
            kwargs["intent"] = intent
        if "conversation" in parameters:
            kwargs["conversation"] = conversation
        return run_text(text, **kwargs) if kwargs else run_text(text)

    def run_voice_text(text: str, task_id: str | None = None, intent: Any = None, conversation: Any = None):
        conversation = conversation or service.runtime_conversation()
        pending = runtime.pending_input(conversation)
        actual = pending or task_id
        if task_id is not None and actual is not None:
            with alias_lock:
                aliases[task_id] = actual
        try:
            # A closed-set command is a new instruction, never an answer to a
            # pending clarification: keep the pending task open and replace.
            if pending is not None and intent is None:
                runtime.resume_task(pending, text=text, conversation=conversation)
                return runtime.wait_task(pending)
            return _delegate(text, task_id, intent, conversation)
        finally:
            if task_id is not None:
                with alias_lock:
                    aliases.pop(task_id, None)

    def cancel_voice_task(task_id: str):
        with alias_lock:
            actual = aliases.get(task_id, task_id)
        return runtime.preempt_task(actual)

    def conversation_for_voice():
        # Local microphone conversation. Call entry points must inject their own
        # ConversationContext built from the authenticated principal and call id
        # (the dashboard does this); generation numbers are not identities.
        return runtime.conversation("voice", "local-microphone", "local")

    try:
        engine = SherpaVoiceEngine(
            root, wake_phrases, speech=SpeechClient(speech), language=config.language,
        )
        service = VoiceService(
            capture=capture,
            engine=engine,
            run_text=run_voice_text,
            robot_name=robot_config.robot_name,
            speaker=speaker,
            follow_up_seconds=config.follow_up_seconds,
            session_max_seconds=config.session_max_seconds,
            call_reconnect_grace_seconds=config.call_reconnect_grace_seconds,
            wake_callback=wake_callback,
            transcript_callback=transcript_callback,
            command_matcher=lambda text: match_closed_command(
                text, runtime.capabilities, wake_phrase=wake_phrases
            ),
            cancel_task=cancel_voice_task,
            local_tts=local_tts,
        )
    except Exception:
        if local_tts is not None:
            local_tts.stop()
        raise
    service.runtime_conversation = conversation_for_voice
    session = getattr(getattr(runtime, "agent", None), "session", None)
    if session is not None:
        service.bind_speech_session(session)
    return service, config
