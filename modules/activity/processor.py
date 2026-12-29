"""把一份手机运动传感文件识别成运动片段：取加速度（100 Hz 的文件再加陀螺仪），重采样后切成 10.24 秒的窗，
交给活动识别服务，再把相邻的相同结果合并成一条记录。"""

import bisect
import json
import math
from collections import Counter
from datetime import UTC, datetime, timedelta

INPUT_TYPE = "imu"
INPUT_FORMAT = "earrecorder.imu.v1"
INPUT_MEDIA = "application/x-ndjson"
OUTPUT_FORMAT = "eupho_motion.activity.v1"
MAX_INPUT = 64 * 1024 * 1024  # 业务限额。50 Hz 三种传感器一小时约 30 MiB。
RATE, FULL_RATE = 50, 100  # 服务的两种模式：50 Hz 仅加速度；100 Hz 加速度和陀螺仪。
WINDOW_S = 10.24  # 一窗的时长；步长是它的一半。
FULL_MIN_RATE = 90.0  # 加速度和陀螺仪实测都不低于它才用六轴模式。
MIN_RATE = 45.0  # 实测采样率低于它就不识别：插值补不出没录到的动作细节。
MAX_GAP_S = 0.2  # 相邻加速度采样间隔超过它就断成两段，不跨断点插值。
MAX_SAMPLES = 2_000_000  # 每种传感器的采样数上限，约 11 小时的 50 Hz；超出时打回，不截断。
LIMIT = 200.0  # m/s²，约 20 g。超出的不是手机加速度计的读数。
SENSORS = {"accelerometer", "gyroscope", "magnetometer"}
PLATFORMS = {"ios", "android"}
LABELS = {
    "walk": "步行",
    "upstairs": "上楼",
    "downstairs": "下楼",
    "jog": "慢跑",
    "bike": "骑行",
    "static": "静止",
    "in_vehicle": "乘车",
}
POSITIONS = [
    "pocket", "waist", "jacket_pocket", "hand", "bag", "back_pocket", "off_body",
]  # fmt: skip

DESCRIPTION = {
    "inputs": [
        {"type": INPUT_TYPE, "formats": [INPUT_FORMAT], "media_types": [INPUT_MEDIA]}
    ],
    "outputs": [{"type": "motion", "format": OUTPUT_FORMAT, "evidence": "inferred"}],
    "formats": [
        {
            "name": OUTPUT_FORMAT,
            "template": "{label}",
            "definition": {
                "type": "object",
                "additionalProperties": False,
                "required": ["label", "activity", "confidence", "windows", "model"],
                "properties": {
                    "label": {
                        "type": "string",
                        "title": "显示用的名称",
                        "minLength": 1,
                        "maxLength": 20,
                    },
                    "activity": {
                        "type": "string",
                        "title": "运动状态",
                        "enum": list(LABELS),
                    },
                    "confidence": {
                        "type": "number",
                        "title": "这一段内该状态的平均单窗概率",
                        "minimum": 0,
                        "maximum": 1,
                    },
                    "windows": {
                        "type": "integer",
                        "title": "这一段由多少个 10.24 秒的窗合并而成",
                        "minimum": 1,
                    },
                    "position": {
                        "type": "string",
                        "title": "手机携带位置",
                        "description": "这一段内出现最多的位置；不确定时省略。",
                        "enum": POSITIONS,
                    },
                    "model": {
                        "type": "string",
                        "title": "识别所用的模型版本",
                        "minLength": 1,
                        "maxLength": 120,
                    },
                },
            },
        }
    ],
}


class Rejected(Exception):
    """不适用的输入。只附带可以公开的原因和说明。"""


def check_input(source: dict) -> None:
    if (
        source["type"] != INPUT_TYPE
        or source["format"] != INPUT_FORMAT
        or source["media_type"] != INPUT_MEDIA
    ):
        raise Rejected("invalid-input", "仅支持手机上传的运动传感文件。")
    if source["file_size_bytes"] > MAX_INPUT:
        raise Rejected("input-too-large", "运动传感文件超过 64 MiB 上限。")


def _invalid() -> Rejected:
    return Rejected("invalid-input", "运动传感文件内容不符合约定的格式。")


def _reject_constant(_: str) -> None:
    raise ValueError  # NaN 和 Infinity 不是合法 JSON。


def _load(line: bytes) -> dict:
    try:
        row = json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise _invalid() from None
    if type(row) is not dict:
        raise _invalid()
    return row


def parse(data: bytes) -> tuple[str, list[tuple], list[tuple]]:
    """返回来源系统，以及按时间排序的加速度和陀螺仪采样 (秒, x, y, z)。
    加速度单位 m/s²，已换成安卓符号约定；角速度单位 rad/s。"""
    lines = [line for line in data.split(b"\n") if line.strip()]
    if not lines:
        raise _invalid()
    header = _load(lines[0])
    if (
        header.get("schema") not in (1, 2)
        or header.get("time") != "session_monotonic_ns"
        or header.get("accelerometer") != "m/s2"
    ):
        raise _invalid()
    platform = header.get("platform")
    if platform is None:
        # 旧版文件没写来源系统。iOS 和安卓的加速度符号相反，不猜。
        raise Rejected(
            "unsupported-version", "这份运动文件来自旧版手机应用，无法识别运动状态。"
        )
    if platform not in PLATFORMS or header.get("gyroscope", "rad/s") != "rad/s":
        raise _invalid()
    sign = -1.0 if platform == "ios" else 1.0  # 手机已换成 m/s²，但 iOS 没有改符号。
    accel, gyro = [], []
    for line in lines[1:]:
        row = _load(line)
        stamp = row.get("tNs")
        if (
            set(row) != {"tNs", "sensor", "x", "y", "z"}
            or row["sensor"] not in SENSORS
            or type(stamp) is not int
            or stamp < 0
            or any(
                type(row[k]) not in (int, float) or not math.isfinite(row[k])
                for k in "xyz"
            )
        ):
            raise _invalid()
        if row["sensor"] == "accelerometer":
            if any(abs(row[k]) > LIMIT for k in "xyz"):
                raise _invalid()
            accel.append(
                (stamp / 1e9, sign * row["x"], sign * row["y"], sign * row["z"])
            )
        elif row["sensor"] == "gyroscope":
            if any(abs(row[k]) > LIMIT for k in "xyz"):
                raise _invalid()
            gyro.append((stamp / 1e9, row["x"], row["y"], row["z"]))
        if len(accel) > MAX_SAMPLES or len(gyro) > MAX_SAMPLES:
            raise Rejected("input-too-long", "一份运动文件包含的采样过多，无法识别。")
    accel.sort(key=lambda s: s[0])
    gyro.sort(key=lambda s: s[0])
    return platform, accel, gyro


def _rate(samples: list[tuple]) -> float:
    """实测采样率：相邻间隔的中位数的倒数。不信文件头里的标称值。"""
    if len(samples) < 2:
        return 0.0
    gaps = sorted(b[0] - a[0] for a, b in zip(samples, samples[1:]))
    median = gaps[len(gaps) // 2]
    return 1 / median if median > 0 else 0.0


def _runs(samples: list[tuple]) -> list[list[tuple]]:
    """在间隔过大的地方断开；同一时刻的重复采样只留第一条。"""
    runs, run = [], [samples[0]]
    for prev, cur in zip(samples, samples[1:]):
        if cur[0] - prev[0] > MAX_GAP_S:
            runs.append(run)
            run = []
        if not run or cur[0] > run[-1][0]:
            run.append(cur)
    runs.append(run)
    return runs


def _resample(run: list[tuple], start: float, count: int, rate: int, digits: int):
    """把一段采样线性插值到从 start 起、间隔 1/rate 的等间隔网格上。网格超出两端时沿用端点值。"""
    axes, j = ([], [], []), 0
    for i in range(count):
        t = start + i / rate
        while j + 2 < len(run) and run[j + 1][0] <= t:
            j += 1
        a, b = run[j], run[j + 1]
        w = min(max((t - a[0]) / (b[0] - a[0]), 0.0), 1.0)
        for axis, k in zip(axes, (1, 2, 3)):
            axis.append(round(a[k] + (b[k] - a[k]) * w, digits))
    return axes


def _covering(gyro: list[tuple], start: float, end: float) -> list[tuple] | None:
    """取出覆盖 [start, end] 的陀螺仪采样；两端或中间缺得太多时返回 None。"""
    lo = bisect.bisect_left(gyro, (start - MAX_GAP_S,))
    hi = bisect.bisect_right(gyro, (end + MAX_GAP_S, math.inf))
    (part,) = _runs(gyro[lo:hi]) if hi - lo >= 2 and len(_runs(gyro[lo:hi])) == 1 else (None,)
    if part is None or part[0][0] > start + MAX_GAP_S or part[-1][0] < end - MAX_GAP_S:
        return None
    return part


def windows(accel: list[tuple], gyro: list[tuple] = ()) -> list[list[dict]]:
    """把采样断成连续段，每段重采样并切窗。返回每段的窗口请求对象。

    加速度和陀螺仪实测都在 100 Hz 左右时用服务的六轴模式（100 Hz，每窗 1024 点）；
    否则只用加速度（50 Hz，每窗 512 点）。某一段缺陀螺仪时，那一段退回只用加速度。"""
    if len(accel) < 2:
        return []
    measured = _rate(accel)
    if measured < MIN_RATE:
        raise Rejected(
            "unsupported-rate", "这份运动文件的采样率不足 50 Hz，无法识别运动状态。"
        )
    six = measured >= FULL_MIN_RATE and _rate(list(gyro)) >= FULL_MIN_RATE
    result = []
    for run in _runs(accel):
        start, end = run[0][0], run[-1][0]
        if len(run) < 2:
            continue
        part = _covering(list(gyro), start, end) if six else None
        rate = FULL_RATE if part else RATE
        size = round(WINDOW_S * rate)
        count = int((end - start) * rate) + 1
        if count < size:
            continue
        axes = list(_resample(run, start, count, rate, 4))
        if part:
            axes += _resample(part, start, count, rate, 5)
        result.append(
            [
                {
                    "sample_rate_hz": rate,
                    "has_gyro": bool(part),
                    "acc_convention": "android",
                    "start_s": round(start + first / rate, 3),
                    "imu": [axis[first : first + size] for axis in axes],
                }
                for first in range(0, count - size + 1, size // 2)
            ]
        )
    return result


def _stamp(base: datetime, seconds: float) -> str:
    return (
        (base + timedelta(seconds=seconds))
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def merge(run: list[dict], results: list[dict], model: str, base: datetime) -> list[dict]:
    """把一段连续窗口的结果合并成记录。相邻窗重叠一半：每个窗只负责中间的 5.12 秒，
    段首和段尾的窗各自延伸到边界。「未知」不写记录。"""
    half, quarter = WINDOW_S / 2, WINDOW_S / 4
    spans = []
    for i, (window, result) in enumerate(zip(run, results)):
        start = window["start_s"] + (quarter if i else 0)
        end = window["start_s"] + (2 * half if i == len(run) - 1 else quarter + half)
        activity = result["timeline_activity"]
        if spans and spans[-1]["activity"] == activity:
            spans[-1]["end"] = end
            spans[-1]["results"].append(result)
        else:
            spans.append(
                {"activity": activity, "start": start, "end": end, "results": [result]}
            )
    records = []
    for span in spans:
        activity, items = span["activity"], span["results"]
        if activity not in LABELS:
            continue
        data = {
            "label": LABELS[activity],
            "activity": activity,
            "confidence": round(
                sum(r["probabilities"][activity] for r in items) / len(items), 3
            ),
            "windows": len(items),
            "model": model,
        }
        position = Counter(r["position"] for r in items).most_common(1)[0][0]
        if position in POSITIONS:
            data["position"] = position
        records.append(
            {
                "type": "motion",
                "evidence": "inferred",
                "started_at": _stamp(base, span["start"]),
                "ended_at": _stamp(base, span["end"]),
                "format": OUTPUT_FORMAT,
                "data": data,
            }
        )
    return records


def process(data: bytes, source: dict, service) -> list[dict]:
    """返回按时间排序的运动片段。整份文件有一处不合法就整份打回；服务出错时抛出异常，
    由入口报告任务失败，不写半份结果。"""
    _, accel, gyro = parse(data)
    runs = windows(accel, gyro)
    try:
        base = datetime.fromisoformat(source["started_at"]).astimezone(UTC)
    except (TypeError, ValueError):
        raise _invalid() from None
    if runs and service is None:
        # 不合法的文件在上面已经打回；只有确实要识别时才需要服务。
        raise RuntimeError("recognition service is not configured")
    records = []
    for run in runs:
        model, results = service.timeline(run)
        records.extend(merge(run, results, model, base))
    return records
