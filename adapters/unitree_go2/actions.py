"""Go2 SportClient actions exposed through the development profile.

Ranges for Move, Euler, and SpeedLevel follow the parameter bounds published
with Unitree's Go2 SportClient. They are request limits, not a record of
hardware-in-the-loop acceptance. ``duration_ms`` is the whole timed move. One native Move lasts at most about
two seconds, so the driver repeats it for ``move_cycle_count`` cycles and then
calls StopMove. ``sport.move_distance`` is separate: it repeats Move until the
fused sport position and lidar odometry reach ``distance_m``.
Body poses that have no SDK completion signal carry a nominal hold. That hold
is an uncalibrated sequencing budget, not a measured body time. Recalibrate it
on the robot when the firmware changes.

``Damp`` is intentionally absent. That call removes motor torque.

Ordinary posture, gait changes, dances, recovery stand, and timed motion
execute after schema checks. Confirm-tier covers motions that need a large
clear area and that obstacle avoidance cannot make safe (flips, jumps, pounce,
handstand, free bound), plus the obstacle-avoidance mode switch, the joystick
source switch, and the auto-recover switch. High-tier is reserved for switches
that change the robot's own protection service; currently that is
``obstacles.avoid_set`` (ObstaclesAvoidClient::SwitchSet), Dashboard-only with
fresh operator password confirmation.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite, pi, trunc
from typing import Any

from adapters.unitree_go2.motion import BACK_UP_SPEED_MPS, STRAFE_SPEED_MPS
from robotsoul.models import CapabilitySpec, ParameterSpec, RiskLevel


def _number(minimum: float, maximum: float) -> ParameterSpec:
    return ParameterSpec("number", float(minimum), float(maximum))


_EULER = {
    "roll": _number(-0.75, 0.75),
    "pitch": _number(-0.75, 0.75),
    "yaw": _number(-0.6, 0.6),
}
_MOVE = {
    "vx": _number(-2.5, 3.8),
    "vy": _number(-1.0, 1.0),
    "vyaw": _number(-4.0, 4.0),
    "duration_ms": _number(200, 120000),
}
_MOVE_DISTANCE = {
    "vx": _number(-2.5, 3.8),
    "vy": _number(-1.0, 1.0),
    "vyaw": _number(-4.0, 4.0),
    "distance_m": _number(0.2, 20.0),
}
_LEVEL = {"level": _number(-1, 1)}
_VOLUME = {"volume": _number(0, 10)}
_FLAG = {"enabled": ParameterSpec("boolean")}


@dataclass(frozen=True)
class SportAction:
    skill: str
    bridge_name: str
    kind: str
    risk_level: RiskLevel
    description: str
    parameters: dict[str, ParameterSpec]
    timeout_ms: int = 5000
    required: bool = False
    estimate_ms: int = 1500
    completion: str = "accepted"
    retry_safe: bool = False
    target_radians: float | None = None
    move_velocity: tuple[float, float, float] | None = None

    def capability(self) -> CapabilitySpec:
        high = self.risk_level == RiskLevel.HIGH
        return CapabilitySpec(
            name=self.skill,
            parameters=dict(self.parameters),
            risk_level=self.risk_level,
            allowed_callers=("dashboard",) if high else ("agent", "dashboard"),
            requires_operator_confirmation=high,
            interruptible=True,
            timeout_ms=self.timeout_ms,
            required=self.required,
            description=self.description,
            estimate_ms=self.estimate_ms,
            completion=self.completion,
            retry_safe=self.retry_safe,
        )


# Nominal holds are local sequencing budgets. They are not measured body times.
_NOMINAL_MS = {
    "balance_stand": 3000,
    "stand_up": 3000,
    "stand_down": 3000,
    "sit": 3000,
    "rise_sit": 3000,
    "hello": 4000,
    "stretch": 4000,
    "content": 4000,
    "heart": 4000,
    "scrape": 4000,
    "recovery_stand": 4000,
    "front_flip": 3000,
    "front_jump": 3000,
    "front_pounce": 3000,
    "dance1": 8000,
    "dance2": 8000,
    "left_flip": 3000,
    "back_flip": 3000,
    "handstand": 3000,
    "euler": 2000,
    "pose": 2000,
}


def _timing(bridge_name: str) -> tuple[str, int, int]:
    if bridge_name == "move":
        return "timed", 120000, 8000
    estimate_ms = _NOMINAL_MS.get(bridge_name)
    if estimate_ms is not None:
        return "nominal", estimate_ms, estimate_ms + 5000
    return "accepted", 1500, 5000


def _action(
    bridge_name: str,
    kind: str,
    risk_level: RiskLevel,
    parameters: dict[str, ParameterSpec] | None = None,
    required: bool = False,
    prefix: str = "sport",
    *,
    skill: str | None = None,
    description: str | None = None,
    completion: str | None = None,
    estimate_ms: int | None = None,
    timeout_ms: int | None = None,
    retry_safe: bool = False,
    target_radians: float | None = None,
    move_velocity: tuple[float, float, float] | None = None,
) -> SportAction:
    default_completion, default_estimate, default_timeout = _timing(bridge_name)
    return SportAction(
        skill=skill or f"{prefix}.{bridge_name}",
        bridge_name=bridge_name,
        kind=kind,
        risk_level=risk_level,
        description=description if description is not None else _SDK_DESCRIPTION[bridge_name],
        parameters=dict(parameters or {}),
        timeout_ms=default_timeout if timeout_ms is None else timeout_ms,
        required=required,
        estimate_ms=default_estimate if estimate_ms is None else estimate_ms,
        completion=default_completion if completion is None else completion,
        retry_safe=retry_safe,
        target_radians=target_radians,
        move_velocity=move_velocity,
    )


# Meanings taken from adapters/unitree_sdk2 examples/headers, Dashboard labels, and
# observed Go2 behavior. Keep the SDK method name for traceability; always add the
# colloquial Chinese mapping the dialogue agent needs to match user speech.
_SDK_DESCRIPTION = {
    "stop_move": (
        "停止当前高层速度运动。口语：停下、停止、别走了、别动了。"
        "SportClient::StopMove()；SDK 示例注释为「停止运动」，只停速度命令，不是卸力急停。"
        "parameters 为空。"
    ),
    "balance_stand": (
        "进入平衡站立。口语：平衡站立、站稳。"
        "SDK 示例注释为「平衡站立」；go2_sport_client.cpp 写明该姿态可由 roll、pitch、yaw 调整。"
        "调用 sport.euler 保持某个姿态角前先进入此模式。"
        "点头、摇头、歪头请用 expression.nod / expression.shake_head / expression.tilt_head，不要手拼 Euler 序列。"
        "parameters 为空。"
    ),
    "stand_up": (
        "切换到站立锁定。口语：站起来、起立、站立、起来。"
        "SDK 示例 go2w_sport_client.cpp 注释为「站立锁定」，go2_sport_client.cpp 注释为 position stand up，也作为默认站立。"
        "parameters 为空。若用户同时要求转向，先本技能再接 motion.turn_*，不要追问。"
    ),
    "stand_down": (
        "趴下/卧倒。口语：趴下、卧倒、趴着、趴着休息。"
        "SportClient::StandDown()；SDK 示例注释为「趴下」和 position stand down。"
        "parameters 为空。"
    ),
    "sit": (
        "坐下。口语：坐下、坐着、坐一会儿。"
        "SportClient::Sit()；SDK 示例列为特殊动作。parameters 为空。"
    ),
    "rise_sit": (
        "从坐姿起身回到站立。口语：坐着起来、从坐姿起来、起来站好。"
        "SportClient::RiseSit()；SDK 示例列为特殊动作。parameters 为空。"
    ),
    "hello": (
        "打招呼/挥手问好。口语：打招呼、打个招呼、挥手、问好、hello、嗨一下。"
        "SportClient::Hello()；无参数。完成状态为名义估计，不是姿态传感器验证。"
    ),
    "stretch": (
        "伸懒腰/舒展身体。口语：伸懒腰、拉伸一下、舒展一下、活动一下筋骨。"
        "SportClient::Stretch()；无参数。完成状态为名义估计，不是姿态传感器验证。"
    ),
    "content": (
        "表现开心。口语：开心一下、表现开心、高兴一下、开心点。"
        "SportClient::Content()；无参数。完成状态为名义估计，不是姿态传感器验证。"
    ),
    "heart": (
        "比心。口语：比心、做个心、比个心、爱心、heart。"
        "SportClient::Heart()；无参数。完成状态为名义估计，不是姿态传感器验证。"
    ),
    "scrape": (
        "作揖/行礼。口语：作揖、作个揖、行礼、鞠个躬。"
        "SportClient::Scrape()；无参数。完成状态为名义估计，不是姿态传感器验证。"
    ),
    "free_walk": (
        "进入灵动/自由行走步态。口语：灵动行走、自由行走、放开走。"
        "SportClient::FreeWalk()；无参数。这是步态切换，不是按距离或按时间走路；"
        "要走一段距离用 sport.move_distance，要走一段时间用 sport.move。"
    ),
    "static_walk": (
        "进入静步行走步态。口语：静步行走、静态行走、稳一点走。"
        "SportClient::StaticWalk()；无参数。这是步态切换，不是按距离移动命令。"
    ),
    "trot_run": (
        "进入小跑步态。口语：小跑、慢跑、跑起来、小跑前进。"
        "SportClient::TrotRun()；无参数。这是步态切换；具体路程仍需配 sport.move / sport.move_distance。"
    ),
    "economic_gait": (
        "进入节能步态。口语：节能步态、省电走、省电模式走路。"
        "SportClient::EconomicGait()；无参数。这是步态切换，不是立刻开始移动。"
    ),
    "recovery_stand": (
        "摔倒后恢复站立。口语：恢复站立、摔倒站起来、自己站起来。"
        "SportClient::RecoveryStand()；SDK 示例注释为「恢复站立」。parameters 为空。"
    ),
    "front_flip": (
        "前空翻。口语：前空翻、向前翻、翻个跟头。"
        "SportClient::FrontFlip()；无参数。confirm 风险级，需宿主复核；需要较大空地。"
    ),
    "front_jump": (
        "向前跳。口语：向前跳、往前跳、跳一下。"
        "SportClient::FrontJump()；无参数。confirm 风险级，需宿主复核。"
    ),
    "front_pounce": (
        "向前扑。口语：向前扑、往前扑、扑一下。"
        "SportClient::FrontPounce()；无参数。confirm 风险级，需宿主复核。"
    ),
    "dance1": (
        "跳舞蹈动作一。口语：跳舞、跳个舞、舞蹈一、跳第一支舞。"
        "SportClient::Dance1()；无参数。未指定哪支舞时可用本技能；用户明确要另一支舞时用 sport.dance2。"
        "完成状态为名义估计。"
    ),
    "dance2": (
        "跳舞蹈动作二。口语：舞蹈二、换个舞、跳第二支舞。"
        "SportClient::Dance2()；无参数。完成状态为名义估计。"
    ),
    "left_flip": (
        "向左侧翻。口语：侧翻、向左翻、左边翻个跟头。"
        "SportClient::LeftFlip()；无参数。confirm 风险级，需宿主复核。"
    ),
    "back_flip": (
        "后空翻。口语：后空翻、向后翻、往后翻。"
        "SportClient::BackFlip()；无参数。confirm 风险级，需宿主复核。"
    ),
    "switch_avoid_mode": (
        "切换 Sport 层避障相关运动模式。口语：切换避障模式。"
        "SportClient::SwitchAvoidMode()；无参数。confirm 风险级。"
        "这不是避障服务总开关；打开/关闭机身避障服务请用 obstacles.avoid_set。"
    ),
    "pose": (
        "进入或退出摆姿势模式。口语：摆姿势、摆个姿势、退出姿势。"
        "SportClient::Pose(flag)；enabled=true 进入，enabled=false 退出。"
        "头文件未详述具体造型；不要把它当成比心/打招呼/作揖，那些用 sport.heart / sport.hello / sport.scrape。"
    ),
    "classic_walk": (
        "进入或退出经典步态。口语：经典步态、普通走路模式。"
        "SportClient::ClassicWalk(flag)；enabled=true 进入，enabled=false 退出。"
    ),
    "switch_joystick": (
        "切换是否允许手柄控制。口语：打开手柄控制、关闭手柄、允许遥控器。"
        "SportClient::SwitchJoystick(flag)；enabled=true 启用，enabled=false 关闭。"
        "confirm 风险级，可能改变控制源。"
    ),
    "handstand": (
        "进入或退出倒立。口语：倒立、倒过来、取消倒立。"
        "SportClient::HandStand(flag)；enabled=true 进入，enabled=false 退出。"
        "confirm 风险级，需宿主复核。"
    ),
    "free_bound": (
        "进入或退出自由弹跳。口语：弹跳、自由弹跳、蹦蹦跳跳。"
        "SportClient::FreeBound(flag)；enabled=true 进入，enabled=false 退出。"
        "confirm 风险级，需宿主复核。"
    ),
    "free_jump": (
        "进入或退出自由跳跃。口语：自由跳跃、连续跳、开始跳跃。"
        "SportClient::FreeJump(flag)；enabled=true 进入，enabled=false 退出。"
        "confirm 风险级，需宿主复核。"
    ),
    "free_avoid": (
        "进入或退出行走时主动避让。口语：走路避让、边走边躲、打开行走避让。"
        "SportClient::FreeAvoid(flag)；enabled=true 进入，enabled=false 退出。"
        "这不是避障服务总开关；服务级开关用 obstacles.avoid_set。"
    ),
    "walk_upright": (
        "进入或退出直立行走。口语：直立走、立起来走、取消直立走。"
        "SportClient::WalkUpright(flag)；enabled=true 进入，enabled=false 退出。"
    ),
    "cross_step": (
        "进入或退出交叉步。口语：交叉步、交叉着走。"
        "SportClient::CrossStep(flag)；enabled=true 进入，enabled=false 退出。"
    ),
    "auto_recover_set": (
        "设置摔倒后是否自动恢复站立。口语：打开自动恢复、关闭自动恢复、摔倒自己起来。"
        "SportClient::AutoRecoverSet(flag)；enabled=true 开启，enabled=false 关闭。"
        "confirm 风险级。查询当前状态用 sport.auto_recover_get。"
    ),
    "obstacles_avoid_set": (
        "ObstaclesAvoidClient::SwitchSet(enable)，打开或关闭机身避障服务。"
        "口语：打开避障、关闭避障、关掉避障保护。"
        "enabled 为真时开启服务，为假时关闭服务。关闭会去掉机身避障保护，属于高危操作；"
        "仅 Dashboard 操作员可执行，并需重新输入当前账户密码。"
        "这与 sport.switch_avoid_mode / sport.free_avoid 不同：后两者不替代本服务总开关。"
    ),
    "euler": (
        "SportClient::Euler(roll, pitch, yaw)，在平衡站立下设定并保持机身姿态角，不是原地转身，也不是点头/摇头/歪头。"
        "Go2 无独立颈部：pitch 抬头低头，yaw 左右扭身，roll 左右侧倾；单次调用只设一个姿态并保持。"
        "用户要点头用 expression.nod，摇头用 expression.shake_head，歪头用 expression.tilt_head。"
        "用户要左转、右转、转身、调头时不要用本技能，改用 motion.turn_* 或 sport.move 的 vyaw。"
        "SDK 示例写明平衡站立可由这三个值控制，但没有标明单位。"
    ),
    "move": (
        "按时间做速度控制移动。vx 前进/后退，vy 左右平移，vyaw 原地转向角速度。"
        "固定左转/右转约 90° 或向后转 180° 时优先用 motion.turn_left / motion.turn_right / motion.turn_around；"
        "只有任意角度或任意时长原地转才用本技能的 vyaw（vx/vy 可为 0）。不要用 sport.euler 转身。"
        "duration_ms 是整段时长，范围 200 毫秒到 120 秒；SDK 没有标明速度单位。"
        "程序按约 2 秒周期重复发送并在到时请求 StopMove；timed 只证明本地周期结束且 StopMove 被接受，不证明走过指定距离或转到指定角度。"
        "一次连续移动只调用一次，不要拆成多步。"
    ),
    "move_distance": (
        "按距离直线移动；vx/vy/vyaw 含义同 sport.move，必须提供三个速度分量和 distance_m（0.2 到 20 米）。"
        "distance_m 始终是正的水平路程目标；前进/后退/侧移方向由速度分量决定，SDK 未标明速度单位。"
        "纯后退优先用 motion.back_up；纯左右侧移优先用 motion.strafe_left / motion.strafe_right。"
        "只改变朝向用 motion.turn_*；任意角度原地转用 sport.move 的 vyaw。"
        "宿主融合机体位置与雷达里程计，只有读数一致到达目标并成功请求 StopMove 才算完成；传感器缺失/不一致或截止时间到仍未到位都会失败。"
        "驱动层会按约 2 秒周期内部重发 Move，直到融合位移达到目标；上限 20 米是单次技能边界，不是要求调用方分段。"
        "一次移动只调用一次，不要拆成多步。位置按米解释，坐标系未另行换算。"
    ),
    "speed_level": (
        "设置速度档位。口语：走快一点、走慢一点、加速、减速、调速度。"
        "SportClient::SpeedLevel(level)；level 为整数 -1、0 或 1。"
        "通常 1=更快、0=默认、-1=更慢；SDK 未给出每个档位的精确米每秒。"
        "这只改速度档，不会单独开始走路；走路仍用 sport.move / sport.move_distance。"
    ),
    "auto_recover_get": (
        "查询摔倒后自动恢复开关的当前值。口语：自动恢复开了吗、查一下自动恢复。"
        "SportClient::AutoRecoverGet()；无参数。设置请用 sport.auto_recover_set。"
    ),
    "set_volume": (
        "设置机身音量。口语：调音量、声音大一点、声音小一点、静音、音量最大。"
        "VuiClient::SetVolume(level)；volume 为整数 0~10，0 为静音，10 为最大。"
    ),
}


SPORT_ACTIONS: tuple[SportAction, ...] = (
    _action("stop_move", "none", RiskLevel.NORMAL, required=True),
    _action("balance_stand", "none", RiskLevel.NORMAL),
    _action("stand_up", "none", RiskLevel.NORMAL),
    _action("stand_down", "none", RiskLevel.NORMAL),
    _action("sit", "none", RiskLevel.NORMAL),
    _action("rise_sit", "none", RiskLevel.NORMAL),
    _action("hello", "none", RiskLevel.NORMAL),
    _action("stretch", "none", RiskLevel.NORMAL),
    _action("content", "none", RiskLevel.NORMAL),
    _action("heart", "none", RiskLevel.NORMAL),
    _action("scrape", "none", RiskLevel.NORMAL),
    _action("free_walk", "none", RiskLevel.NORMAL),
    _action("static_walk", "none", RiskLevel.NORMAL),
    _action("trot_run", "none", RiskLevel.NORMAL),
    _action("economic_gait", "none", RiskLevel.NORMAL),
    _action("recovery_stand", "none", RiskLevel.NORMAL),
    _action("front_flip", "none", RiskLevel.CONFIRM),
    _action("front_jump", "none", RiskLevel.CONFIRM),
    _action("front_pounce", "none", RiskLevel.CONFIRM),
    _action("dance1", "none", RiskLevel.NORMAL),
    _action("dance2", "none", RiskLevel.NORMAL),
    _action("left_flip", "none", RiskLevel.CONFIRM),
    _action("back_flip", "none", RiskLevel.CONFIRM),
    _action("switch_avoid_mode", "none", RiskLevel.CONFIRM),
    _action("pose", "flag", RiskLevel.NORMAL, _FLAG),
    _action("classic_walk", "flag", RiskLevel.NORMAL, _FLAG),
    _action("switch_joystick", "flag", RiskLevel.CONFIRM, _FLAG),
    _action("handstand", "flag", RiskLevel.CONFIRM, _FLAG),
    _action("free_bound", "flag", RiskLevel.CONFIRM, _FLAG),
    _action("free_jump", "flag", RiskLevel.CONFIRM, _FLAG),
    _action("free_avoid", "flag", RiskLevel.NORMAL, _FLAG),
    _action("walk_upright", "flag", RiskLevel.NORMAL, _FLAG),
    _action("cross_step", "flag", RiskLevel.NORMAL, _FLAG),
    _action("auto_recover_set", "flag", RiskLevel.CONFIRM, _FLAG),
    _action(
        "obstacles_avoid_set",
        "flag",
        RiskLevel.HIGH,
        _FLAG,
        prefix="obstacles",
        skill="obstacles.avoid_set",
        description=_SDK_DESCRIPTION["obstacles_avoid_set"],
        completion="accepted",
        estimate_ms=1500,
        timeout_ms=8000,
    ),
    _action("euler", "euler", RiskLevel.NORMAL, _EULER),
    _action("move", "move", RiskLevel.NORMAL, _MOVE),
    _action(
        "move",
        "move_distance",
        RiskLevel.NORMAL,
        _MOVE_DISTANCE,
        skill="sport.move_distance",
        description=_SDK_DESCRIPTION["move_distance"],
        completion="measured",
        estimate_ms=40000,
        timeout_ms=120000,
    ),
    _action(
        "move", "turn", RiskLevel.NORMAL,
        skill="motion.turn_left",
        description=(
            "原地向左闭环转向固定 90°。口语：左转、向左转、往左转。"
            "parameters 必须为 {}，不要填角度。以 IMU yaw 测量到位；IMU 不可读、取消或超时会失败。"
            "失败后不能假定机器人仍朝原方向；不可自动重试。"
        ),
        completion="measured", estimate_ms=5000, timeout_ms=12000,
        target_radians=pi / 2,
    ),
    _action(
        "move", "turn", RiskLevel.NORMAL,
        skill="motion.turn_right",
        description=(
            "原地向右闭环转向固定 90°。口语：右转、向右转、往右转。"
            "parameters 必须为 {}，不要填角度。以 IMU yaw 测量到位；IMU 不可读、取消或超时会失败。"
            "失败后不能假定机器人仍朝原方向；不可自动重试。"
        ),
        completion="measured", estimate_ms=5000, timeout_ms=12000,
        target_radians=-pi / 2,
    ),
    _action(
        "move", "turn", RiskLevel.NORMAL,
        skill="motion.turn_around",
        description=(
            "原地向左闭环转向固定 180°（掉头）。口语：向后转、往后转、掉头、转过身、转身、转一百八十度。"
            "parameters 必须为 {}；方向固定为向左，不支持选择旋转方向或任意角度，不要追问是否 180° 或面向哪边。"
            "以 IMU yaw 测量到位；IMU 不可读、取消或超时会失败。失败后不能假定机器人仍朝原方向；不可自动重试。"
        ),
        completion="measured", estimate_ms=10000, timeout_ms=25000,
        target_radians=pi,
    ),
    _action(
        "move", "translate", RiskLevel.CONFIRM,
        {"distance_m": _number(0.2, 3.0)},
        skill="motion.back_up",
        description=(
            "按距离向后平移。口语：后退、往后退、向后走一米。"
            "只提供正数 distance_m（0.2–3.0 米），速度由技能固定，不要填 vx/vy。"
            "此技能为 confirm 风险级，须经过宿主复核；使用融合位置与里程计测量，后方盲区或传感器缺失/不一致会阻止或中断动作。"
            "失败后结果可能不确定，不能自动重试或假定未移动。"
        ),
        completion="measured", estimate_ms=8000, timeout_ms=20000,
        move_velocity=(-BACK_UP_SPEED_MPS, 0.0, 0.0),
    ),
    _action(
        "move", "translate", RiskLevel.CONFIRM,
        {"distance_m": _number(0.2, 1.5)},
        skill="motion.strafe_left",
        description=(
            "按距离向左侧移。口语：向左平移、向左侧移、往左横移。"
            "只提供正数 distance_m（0.2–1.5 米），速度由技能固定，不要填 vx/vy。此技能为 confirm 风险级，须经过宿主复核。"
            "位置反馈不可用或到截止时间未到位时会失败；失败后不能假定未移动，也不能自动重试。"
        ),
        completion="measured", estimate_ms=6000, timeout_ms=15000,
        move_velocity=(0.0, STRAFE_SPEED_MPS, 0.0),
    ),
    _action(
        "move", "translate", RiskLevel.CONFIRM,
        {"distance_m": _number(0.2, 1.5)},
        skill="motion.strafe_right",
        description=(
            "按距离向右侧移。口语：向右平移、向右侧移、往右横移。"
            "只提供正数 distance_m（0.2–1.5 米），速度由技能固定，不要填 vx/vy。此技能为 confirm 风险级，须经过宿主复核。"
            "位置反馈不可用或到截止时间未到位时会失败；失败后不能假定未移动，也不能自动重试。"
        ),
        completion="measured", estimate_ms=6000, timeout_ms=15000,
        move_velocity=(0.0, -STRAFE_SPEED_MPS, 0.0),
    ),
    _action(
        "euler", "expression", RiskLevel.NORMAL,
        {"direction": ParameterSpec("string", max_length=5)},
        prefix="expression", skill="expression.tilt_head",
        description=(
            "向指定方向轻微侧倾约 1 秒后恢复中立。口语：歪头、向左歪头、向右歪头。"
            "direction 只能是 left 或 right；不要用 sport.euler 手拼。完成状态为名义估计，不是姿态传感器验证。"
            "仅在宿主明确判定本次失败且允许重试时才重试，避免重复动作。"
        ),
        completion="nominal", estimate_ms=2000, timeout_ms=7000,
        retry_safe=True,
    ),
    _action(
        "euler", "expression", RiskLevel.NORMAL,
        {"count": _number(1, 5)},
        prefix="expression", skill="expression.nod",
        description=(
            "点头 1 到 5 次，每次向下再向上，完成后恢复中立。口语：点头、点个头、点一下头。"
            "count 必须是 1..5 的整数；未说明次数时用 1。不要用 sport.euler 手拼序列。"
            "完成状态为名义估计，不是姿态传感器验证；仅在宿主明确判定本次失败且允许重试时才重试。"
        ),
        completion="nominal", estimate_ms=6000, timeout_ms=11000,
        retry_safe=True,
    ),
    _action(
        "euler", "expression", RiskLevel.NORMAL,
        {"count": _number(1, 5)},
        prefix="expression", skill="expression.shake_head",
        description=(
            "左右摇头 1 到 5 次，每次左摆再右摆，完成后恢复中立。口语：摇头、摇摇头。"
            "count 必须是 1..5 的整数；未说明次数时用 1。不要用 sport.euler 手拼序列。"
            "完成状态为名义估计，不是姿态传感器验证；仅在宿主明确判定本次失败且允许重试时才重试。"
        ),
        completion="nominal", estimate_ms=6000, timeout_ms=11000,
        retry_safe=True,
    ),
    _action("speed_level", "level", RiskLevel.NORMAL, _LEVEL),
    _action("auto_recover_get", "query", RiskLevel.NORMAL),
    _action("set_volume", "volume", RiskLevel.NORMAL, _VOLUME, prefix="vui"),
)

_BY_SKILL = {action.skill: action for action in SPORT_ACTIONS}


def sport_action(skill: str) -> SportAction | None:
    return _BY_SKILL.get(skill)


def sport_capabilities() -> tuple[CapabilitySpec, ...]:
    return tuple(action.capability() for action in SPORT_ACTIONS)


def capability_documents() -> list[dict[str, Any]]:
    documents = []
    for spec in sport_capabilities():
        parameters = {}
        for name, parameter in spec.parameters.items():
            encoded: dict[str, Any] = {"type": parameter.value_type}
            if parameter.minimum is not None:
                encoded["min"] = parameter.minimum
            if parameter.maximum is not None:
                encoded["max"] = parameter.maximum
            if parameter.max_length is not None:
                encoded["max_length"] = parameter.max_length
            parameters[name] = encoded
        documents.append(
            {
                "name": spec.name,
                "risk_level": spec.risk_level.value,
                "allowed_callers": list(spec.allowed_callers),
                "requires_operator_confirmation": spec.requires_operator_confirmation,
                "parameters": parameters,
                "interruptible": spec.interruptible,
                "timeout_ms": spec.timeout_ms,
                "required": spec.required,
                "description": spec.description,
                "estimate_ms": spec.estimate_ms,
                "completion": spec.completion,
                "retry_safe": spec.retry_safe,
            }
        )
    return documents


def validate_parameters(action: SportAction, parameters: dict[str, Any]) -> str | None:
    expected = action.capability().parameters
    if set(parameters) != set(expected):
        return "Command parameters do not match the Go2 sport action"
    for name, parameter in expected.items():
        value = parameters[name]
        if parameter.value_type == "boolean":
            if not isinstance(value, bool):
                return f"Parameter {name} must be boolean"
            continue
        if parameter.value_type == "string":
            if not isinstance(value, str):
                return f"Parameter {name} must be text"
            if parameter.max_length is not None and len(value) > parameter.max_length:
                return f"Parameter {name} is too long"
            if name == "direction" and value not in {"left", "right"}:
                return "Parameter direction must be 'left' or 'right'"
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
            return f"Parameter {name} must be a finite number"
        if parameter.minimum is not None and value < parameter.minimum:
            return f"Parameter {name} is below its verified minimum"
        if parameter.maximum is not None and value > parameter.maximum:
            return f"Parameter {name} exceeds its verified maximum"
        if name in {"level", "duration_ms", "volume", "count"} and float(value) != trunc(float(value)):
            return f"Parameter {name} must be an integer"
    if action.kind == "move_distance" and abs(float(parameters["vx"])) < 0.2:
        return "Parameter vx must be at least 0.2 in magnitude for a distance move"
    return None


def native_arguments(action: SportAction, parameters: dict[str, Any]) -> tuple[list[float], bool | None]:
    if action.kind in {"none", "query"}:
        return [], None
    if action.kind in {"turn", "expression", "translate"}:
        return [], None
    if action.kind == "euler":
        return [float(parameters[name]) for name in ("roll", "pitch", "yaw")], None
    if action.kind in {"move", "move_distance"}:
        return [float(parameters[name]) for name in ("vx", "vy", "vyaw")], None
    if action.kind == "level":
        return [float(int(parameters["level"]))], None
    if action.kind == "volume":
        return [float(int(parameters["volume"]))], None
    if action.kind == "flag":
        return [], bool(parameters["enabled"])
    raise RuntimeError(f"Unsupported Go2 sport action kind: {action.kind}")
