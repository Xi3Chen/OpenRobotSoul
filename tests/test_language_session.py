import json
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from robotsoul import RobotRuntime, load_profile
from robotsoul.models import AgentPlan
from robotsoul.language_gateway import handle_request
from robotsoul.language_session import (
    AgentRejected,
    CodingDispatcher,
    LanguageAgent,
    LanguageSafetyReviewer,
    LanguageSession,
    _skill_descriptor,
    report_startup_failure,
)
from robotsoul.models import (
    CapabilitySpec,
    Command,
    ConversationContext,
    Observation,
    ParameterSpec,
    ReviewProposal,
    RiskLevel,
    Task,
    TaskContext,
    utc_now,
)


FAKE_GATEWAY = r"""
import json
import sys

log_path, mode = sys.argv[1], sys.argv[2]
with open(log_path, "a", encoding="utf-8") as log:
    for line in sys.stdin:
        request = json.loads(line)
        log.write(request["type"] + "\n")
        log.flush()
        if request["type"] == "review":
            body = {"verdict": "deny", "rationale": "姿态不适合这个动作"}
        elif mode == "reject":
            body = {"rejected": True, "reason": "没有对应的已注册技能"}
        elif mode == "coding":
            body = {"coding_task": "修复启动失败", "reason": "这是编程请求"}
        elif mode == "high":
            body = {"skill": "test.high", "parameters": {"enable": True}, "rationale": "高危"}
        elif mode == "move":
            body = {
                "skill": "base.move_distance",
                "parameters": {"distance_m": 0.2, "max_speed_mps": 0.1},
                "rationale": "前进",
            }
        else:
            body = {"skill": "head.look", "parameters": {"yaw_deg": 0, "pitch_deg": 10}, "rationale": "抬头"}
        body["id"] = request["id"]
        sys.stdout.write(json.dumps(body, ensure_ascii=False) + "\n")
        sys.stdout.flush()
"""


class LanguageSessionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.script = self.root / "gateway.py"
        self.script.write_text(FAKE_GATEWAY, encoding="utf-8")
        self.log = self.root / "requests.log"
        self.coding = CodingDispatcher(lambda prompt: f"已记录：{prompt}")

    def tearDown(self):
        if getattr(self, "session", None) is not None:
            self.session.close()
        self.temporary.cleanup()

    def start(self, mode: str) -> LanguageSession:
        import sys

        self.session = LanguageSession.start(
            [sys.executable, str(self.script), str(self.log), mode],
            timeout_seconds=5,
        )
        return self.session

    def test_text_selects_registered_skill_without_starting_coding_or_review(self):
        session = self.start("look")
        runtime = RobotRuntime.from_profile(
            load_profile("simulator-basic"),
            agent=LanguageAgent(session, self.coding),
            safety_reviewer=LanguageSafetyReviewer(session),
        )

        result = runtime.run_text("请抬头")

        self.assertEqual(result.task.status, "completed")
        self.assertEqual(runtime.adapter.executed_commands[0].skill, "head.look")
        self.assertEqual(self.coding.calls, [])
        self.assertEqual(self.log.read_text(encoding="utf-8").split(), ["decide"])

    def test_rejection_reason_is_preserved(self):
        session = self.start("reject")
        runtime = RobotRuntime.from_profile(
            load_profile("simulator-basic"),
            agent=LanguageAgent(session, self.coding),
        )

        result = runtime.run_text("请站起来")

        self.assertEqual(result.task.status, "failed")
        self.assertEqual(result.task.error, "没有对应的已注册技能")
        self.assertEqual(runtime.adapter.executed_commands, [])

    def test_confirm_denial_uses_review_rationale_and_does_not_execute(self):
        session = self.start("move")
        runtime = RobotRuntime.from_profile(
            load_profile("simulator-basic"),
            agent=LanguageAgent(session, self.coding),
            safety_reviewer=LanguageSafetyReviewer(session),
        )

        result = runtime.run_text("前进")

        self.assertEqual(result.task.status, "failed")
        self.assertEqual(result.task.error, "姿态不适合这个动作")
        self.assertEqual(runtime.adapter.executed_commands, [])
        self.assertEqual(self.log.read_text(encoding="utf-8").split(), ["decide", "review"])

    def test_high_skill_selected_by_the_language_process_is_not_executed(self):
        session = self.start("high")
        profile = load_profile("simulator-basic")
        high = CapabilitySpec(
            "test.high",
            {"enable": ParameterSpec("boolean")},
            risk_level=RiskLevel.HIGH,
            allowed_callers=("agent", "dashboard"),
            requires_operator_confirmation=True,
        )
        runtime = RobotRuntime.from_profile(
            replace(profile, capabilities=(*profile.capabilities, high)),
            agent=LanguageAgent(session, self.coding),
            safety_reviewer=LanguageSafetyReviewer(session),
        )

        result = runtime.run_text("做危险动作")

        self.assertEqual(result.task.status, "failed")
        self.assertIn("operator confirmation", result.task.error)
        self.assertEqual(runtime.adapter.executed_commands, [])

    def test_coding_task_starts_dispatcher_once_and_does_not_call_a_robot_skill(self):
        session = self.start("coding")
        runtime = RobotRuntime.from_profile(
            load_profile("simulator-basic"),
            agent=LanguageAgent(session, self.coding),
        )

        result = runtime.run_text("请修复测试")

        self.assertEqual(self.coding.calls, ["修复启动失败"])
        self.assertIn("这是编程请求", result.task.error)
        self.assertEqual(runtime.adapter.executed_commands, [])

    def test_startup_failure_dispatches_one_coding_task(self):
        dispatcher = CodingDispatcher(lambda prompt: prompt)

        report_startup_failure(dispatcher, "adapter health failed")

        self.assertEqual(dispatcher.calls, ["模块启动失败：adapter health failed"])

    def test_skill_descriptor_includes_operational_limits(self):
        descriptor = _skill_descriptor(CapabilitySpec(
            name="motion.back_up",
            parameters={"distance_m": ParameterSpec("number", 0.2, 3.0)},
            risk_level=RiskLevel.CONFIRM,
            requires_operator_confirmation=True,
            interruptible=False,
            timeout_ms=12000,
            description="按距离向后平移。",
            estimate_ms=8000,
            completion="measured",
            retry_safe=False,
        ))

        self.assertEqual(descriptor["description"], "按距离向后平移。")
        self.assertEqual(descriptor["parameters"]["distance_m"]["minimum"], 0.2)
        self.assertEqual(descriptor["parameters"]["distance_m"]["maximum"], 3.0)
        self.assertEqual(descriptor["risk_level"], "confirm")
        self.assertTrue(descriptor["requires_operator_confirmation"])
        self.assertFalse(descriptor["interruptible"])
        self.assertEqual(descriptor["timeout_ms"], 12000)
        self.assertFalse(descriptor["retry_safe"])

    def test_language_agent_only_receives_skills_it_may_propose(self):
        captured = []

        class Session:
            def request(self, payload):
                captured.append(payload)
                if payload.get("type") == "decide":
                    return {"kind": "clarify", "reply": "需要补充什么？"}
                return {"rejected": True, "reason": "只检查技能目录"}

        capabilities = {
            "agent.normal": CapabilitySpec("agent.normal", {}),
            "agent.confirm": CapabilitySpec("agent.confirm", {}, risk_level=RiskLevel.CONFIRM),
            "dashboard.only": CapabilitySpec("dashboard.only", {}, allowed_callers=("dashboard",)),
            "maintenance.only": CapabilitySpec("maintenance.only", {}, allowed_callers=("maintenance",)),
            "agent.high": CapabilitySpec("agent.high", {}, risk_level=RiskLevel.HIGH),
        }
        agent = LanguageAgent(Session(), CodingDispatcher(lambda prompt: prompt))
        context = TaskContext(
            Task("task", "trace", "robot", "请执行动作"),
            ConversationContext("robot", "test", "user", "conversation"),
        )

        agent.decide(context, capabilities)
        with self.assertRaises(AgentRejected):
            agent.plan("请执行动作", capabilities)

        expected = {"agent.normal", "agent.confirm"}
        for payload in captured:
            self.assertEqual({item["name"] for item in payload["skills"]}, expected)

    def test_safety_review_receives_registered_skill_description_and_schema(self):
        captured = {}

        class Session:
            def request(self, payload):
                captured.update(payload)
                return {"verdict": "deny", "rationale": "只检查传输内容"}

        now = utc_now()
        proposal = ReviewProposal(
            proposal_id="proposal-1",
            command=Command(
                command_id="command-1",
                task_id="task-1",
                trace_id="trace-1",
                robot_id="robot-1",
                skill="motion.back_up",
                parameters={"distance_m": 1.0},
                deadline=now + timedelta(seconds=12),
                risk_level=RiskLevel.CONFIRM,
            ),
            risk_level=RiskLevel.CONFIRM,
            policy_version="profile-1",
            arguments_digest="digest-1",
            created_at=now,
            expires_at=now + timedelta(seconds=30),
            user_input="向后退一米",
            skill_description="按距离向后平移；后方盲区。",
            parameter_schema={"distance_m": {"type": "number", "minimum": 0.2, "maximum": 3.0}},
        )

        LanguageSafetyReviewer(Session()).review(proposal)

        self.assertEqual(captured["skill_description"], "按距离向后平移；后方盲区。")
        self.assertEqual(captured["parameter_schema"]["distance_m"]["maximum"], 3.0)

    def test_speech_events_arrive_before_the_final_response(self):
        script = self.root / "speech_gateway.py"
        script.write_text(
            "import json, sys\n"
            "request = json.loads(sys.stdin.readline())\n"
            "def emit(event, **extra):\n"
            "    sys.stdout.write(json.dumps({'id': request['id'], 'event': event, **extra}, ensure_ascii=False) + '\\n')\n"
            "    sys.stdout.flush()\n"
            "emit('speech', text='今天天气不错。')\n"
            "emit('speech', text='我们去公园吧。')\n"
            "sys.stdout.write(json.dumps({'id': request['id'], 'reply': '今天天气不错。我们去公园吧。'}) + '\\n')\n"
            "sys.stdout.flush()\n",
            encoding="utf-8",
        )
        import sys
        session = LanguageSession.start([sys.executable, str(script)], timeout_seconds=5)
        self.session = session
        heard = []
        session.set_speech_handlers(heard.append)
        body = session.request({"type": "decide", "text": "天气"})
        self.assertEqual(heard, ["今天天气不错。", "我们去公园吧。"])
        self.assertEqual(body["reply"], "今天天气不错。我们去公园吧。")

    def test_replaced_turn_ignores_late_speech_events(self):
        ready = self.root / "ready"
        flag = self.root / "release"
        script = self.root / "late_speech_gateway.py"
        script.write_text(
            "import json, os, sys, time\n"
            "request = json.loads(sys.stdin.readline())\n"
            "open(sys.argv[1], 'w').close()\n"
            "while not os.path.exists(sys.argv[2]):\n"
            "    time.sleep(0.01)\n"
            "sys.stdout.write(json.dumps({'id': request['id'], 'event': 'speech', 'text': '过期的一句。'}) + '\\n')\n"
            "sys.stdout.flush()\n"
            "sys.stdout.write(json.dumps({'id': request['id'], 'reply': '过期的一句。'}) + '\\n')\n"
            "sys.stdout.flush()\n",
            encoding="utf-8",
        )
        import sys
        from threading import Thread
        session = LanguageSession.start(
            [sys.executable, str(script), str(ready), str(flag)],
            timeout_seconds=5,
        )
        self.session = session
        heard = []
        session.set_speech_handlers(heard.append)
        holder: dict[str, object] = {}

        def ask() -> None:
            holder["body"] = session.request({"type": "decide", "text": "天气"})

        thread = Thread(target=ask)
        thread.start()
        for _ in range(200):
            if ready.exists():
                break
            time.sleep(0.01)
        self.assertTrue(ready.exists())
        session.invalidate_speech()
        flag.write_text("go", encoding="utf-8")
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(heard, [])
        self.assertEqual(holder["body"]["reply"], "过期的一句。")


class LanguageGatewayTests(unittest.TestCase):
    def test_model_json_selects_only_a_registered_skill(self):
        def complete(_messages):
            return """```json
            {"skill":"sport.stand_up","parameters":{},"rationale":"用户要站起来"}
            ```"""

        response = handle_request(
            {
                "id": "1",
                "type": "decide",
                "text": "请站起来",
                "skills": [{"name": "sport.stand_up", "risk_level": "confirm", "parameters": {}}],
            },
            complete,
        )

        self.assertEqual(response["skill"], "sport.stand_up")
        self.assertEqual(response["rationale"], "用户要站起来")

    def test_decide_prompt_includes_the_sdk_description(self):
        seen = {}

        def complete(messages):
            seen["system"] = messages[0]["content"]
            seen["user"] = messages[1]["content"]
            return json.dumps({"rejected": True, "reason": "只检查提示词"})

        handle_request(
            {
                "id": "1b",
                "type": "decide",
                "text": "请站起来",
                "skills": [{
                    "name": "sport.stand_up",
                    "description": "切换到站立锁定",
                    "parameters": {},
                }],
            },
            complete,
        )

        self.assertIn("description", seen["system"])
        self.assertIn("顺序计划", seen["system"])
        self.assertIn("不要填写它们", seen["system"])
        self.assertIn("motion.turn_around", seen["system"])
        self.assertIn("向后转、往后转、掉头", seen["system"])
        self.assertIn("euler 的 yaw 只是扭身姿态", seen["system"])
        self.assertIn("组合动作时先按用户目标拆成前置状态", seen["system"])
        self.assertIn("前一步失败、取消、超时或结果未知时停止后续步骤", seen["system"])
        self.assertIn("先站起来再向右转", seen["system"])
        self.assertIn("nominal 或 timed 的成功可能只是名义保持或计时结束", seen["system"])
        self.assertIn("切换到站立锁定", seen["user"])

    def test_decide_prompt_includes_sensor_readings(self):
        seen = {}

        def complete(messages):
            seen["system"] = messages[0]["content"]
            seen["user"] = messages[1]["content"]
            return json.dumps({"rejected": True, "reason": "只检查传感器"})

        handle_request(
            {
                "id": "sensors",
                "type": "decide",
                "text": "现在电量够吗",
                "skills": [{"name": "sport.stand_up", "parameters": {}}],
                "sensors": [{
                    "event_type": "robot.low_state",
                    "observed_at": "2026-11-14T00:00:00+00:00",
                    "reading": {"bms_soc": 80},
                }],
            },
            complete,
        )

        self.assertIn("传感器摘要", seen["system"])
        self.assertIn("bms_soc", seen["user"])

    def test_language_agent_forwards_compact_sensor_readings(self):
        captured = {}

        class Session:
            def request(self, payload):
                captured["payload"] = payload
                return {"rejected": True, "reason": "只检查传感器"}

        now = utc_now()
        observation = Observation(
            event_id="event-low",
            robot_id="go2",
            device_id="unitree-go2-low-state",
            event_type="robot.low_state",
            observed_at=now,
            received_at=now,
            payload={"bms_soc": 80, "imu_rpy": [0.0, 0.0, 0.0]},
            source="unitree_sdk2",
            ttl_ms=2000,
        )
        agent = LanguageAgent(Session(), CodingDispatcher(lambda prompt: prompt))

        with self.assertRaises(AgentRejected):
            agent.plan("向前走", {}, (observation,))

        reading = captured["payload"]["sensors"][0]["reading"]
        self.assertEqual(reading["bms_soc"], 80)
        self.assertNotIn("motors", json.dumps(captured["payload"]["sensors"]))

    def test_unknown_skill_is_rejected_with_a_reason(self):
        response = handle_request(
            {"id": "2", "type": "decide", "text": "飞起来", "skills": [{"name": "sport.stand_up", "parameters": {}}]},
            lambda _messages: json.dumps({"skill": "sport.fly", "parameters": {}}),
        )

        self.assertTrue(response["rejected"])
        self.assertIn("未注册", response["reason"])

    def test_plan_keeps_registered_steps_and_drops_model_timing(self):
        response = handle_request(
            {
                "id": "plan",
                "type": "decide",
                "text": "先站起来再趴下",
                "skills": [
                    {"name": "sport.stand_up", "parameters": {}, "estimate_ms": 3000, "completion": "nominal"},
                    {
                        "name": "sport.move",
                        "parameters": {"vx": {}, "duration_ms": {}},
                        "estimate_ms": 2000,
                        "completion": "timed",
                    },
                ],
            },
            lambda _messages: json.dumps({
                "plan": [
                    {"skill": "sport.stand_up", "parameters": {"estimate_ms": 1}, "estimate_ms": 9},
                    {"skill": "sport.move", "parameters": {"vx": 0.2, "duration_ms": 500, "completion": "timed"}},
                ],
                "rationale": "按顺序做",
            }),
        )

        self.assertEqual(
            response["plan"],
            [
                {"skill": "sport.stand_up", "parameters": {}},
                {"skill": "sport.move", "parameters": {"vx": 0.2, "duration_ms": 500}},
            ],
        )
        self.assertEqual(response["rationale"], "按顺序做")
        self.assertNotIn("estimate_ms", response)

    def test_unknown_skill_inside_a_plan_rejects_the_whole_plan(self):
        response = handle_request(
            {
                "id": "plan-unknown",
                "type": "decide",
                "text": "站起来再飞",
                "skills": [{"name": "sport.stand_up", "parameters": {}}],
            },
            lambda _messages: json.dumps({
                "plan": [
                    {"skill": "sport.stand_up", "parameters": {}},
                    {"skill": "sport.fly", "parameters": {}},
                ],
            }),
        )

        self.assertTrue(response["rejected"])
        self.assertIn("未注册", response["reason"])
        self.assertNotIn("plan", response)

    def test_repeated_move_steps_collapse_into_one_duration(self):
        response = handle_request(
            {
                "id": "collapse",
                "type": "decide",
                "text": "向前走8秒",
                "skills": [{
                    "name": "sport.move",
                    "parameters": {
                        "vx": {"type": "number", "max": 3.8},
                        "vy": {"type": "number"},
                        "vyaw": {"type": "number"},
                        "duration_ms": {"type": "number", "max": 120000},
                    },
                }],
            },
            lambda _messages: json.dumps({
                "plan": [
                    {"skill": "sport.move", "parameters": {"vx": 0.3, "vy": 0, "vyaw": 0, "duration_ms": 2000}},
                    {"skill": "sport.move", "parameters": {"vx": 0.3, "vy": 0, "vyaw": 0, "duration_ms": 2000}},
                    {"skill": "sport.move", "parameters": {"vx": 0.3, "vy": 0, "vyaw": 0, "duration_ms": 2000}},
                    {"skill": "sport.move", "parameters": {"vx": 0.3, "vy": 0, "vyaw": 0, "duration_ms": 2000}},
                ],
            }),
        )

        self.assertEqual(len(response["plan"]), 1)
        self.assertEqual(response["plan"][0]["parameters"]["duration_ms"], 8000)

    def test_language_agent_returns_an_ordered_plan(self):
        class Session:
            def request(self, _payload):
                return {
                    "plan": [
                        {"skill": "sport.stand_up", "parameters": {}},
                        {"skill": "sport.stand_down", "parameters": {}},
                    ],
                    "rationale": "先站后趴",
                }

        plan = LanguageAgent(Session(), CodingDispatcher(lambda prompt: prompt)).plan("先站起来再趴下", {})

        self.assertIsInstance(plan, AgentPlan)
        self.assertEqual([step.skill for step in plan.steps], ["sport.stand_up", "sport.stand_down"])
        self.assertEqual(plan.rationale, "先站后趴")

    def test_review_keeps_the_model_rationale(self):
        response = handle_request(
            {"id": "3", "type": "review", "skill": "sport.stand_up", "parameters": {}, "user_input": "请站起来"},
            lambda _messages: json.dumps({"verdict": "deny", "rationale": "电量太低"}),
        )

        self.assertEqual(response["verdict"], "deny")
        self.assertEqual(response["rationale"], "电量太低")


class ControlPageTests(unittest.TestCase):
    def test_control_page_is_a_collapsed_conversation(self):
        page = Path("robotsoul/web/index.html").read_text(encoding="utf-8")
        stylesheet = Path("robotsoul/web/dashboard.css").read_text(encoding="utf-8")

        self.assertIn('id="conversation-log"', page)
        self.assertIn("operations-panel is-collapsed", page)
        self.assertIn('id="operations-toggle"', page)
        self.assertIn("overflow-y: auto", stylesheet)
